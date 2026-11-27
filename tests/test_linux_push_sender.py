import base64
import importlib.util
import ipaddress
import json
import ssl
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from wsgiref.simple_server import WSGIRequestHandler, make_server

if importlib.util.find_spec('cryptography') is None:
    raise unittest.SkipTest('Optional Linux sender dependency: cryptography')

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID

from linux_push_sender.sender import AUDIENCE, Delivery, HuaweiPush, Sender
from wol_push import PushSender


class QuietHandler(WSGIRequestHandler):
    def log_message(self, *args):
        pass


class LinuxSenderTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.bearer = 'test-sender-authorization-value'
        self.database = self.folder / 'delivery.sqlite3'
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        credentials = {
            'project_id': '12345', 'key_id': 'test-key', 'sub_account': 'test-account',
            'private_key': self.key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                  serialization.NoEncryption()).decode(),
        }
        self.opener = Mock()
        self.upstream = HuaweiPush(credentials, '12345', opener=self.opener)
        self.delivery = Delivery(self.database, self.upstream)
        self.app = Sender(self.bearer, {'hdc_disconnected'}, self.delivery)
        self.event = SimpleNamespace(id='sample-event', kind='hdc_disconnected', revision=1)
        self.token = 'opaque-phone-token'
        self.reply('80000000')

    def reply(self, code, message=''):
        self.opener.reset_mock()

        def open_mock(request, timeout):
            body = BytesIO(json.dumps({'code': code, 'msg': message}).encode())
            body.code = 200
            return body
        self.opener.open.side_effect = open_mock

    def https_client(self, bearer=None, ca=None):
        if not hasattr(self, 'url'):
            ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'WOL test CA')])
            server_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'WOL sender')])
            now = datetime.now(timezone.utc)

            def certificate(subject, public, is_ca):
                builder = (x509.CertificateBuilder().subject_name(subject).issuer_name(ca_name)
                           .public_key(public).serial_number(x509.random_serial_number())
                           .not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(days=1))
                           .add_extension(x509.BasicConstraints(ca=is_ca, path_length=0 if is_ca else None), True))
                if not is_ca:
                    san = x509.SubjectAlternativeName([x509.IPAddress(ipaddress.IPv4Address('127.0.0.1'))])
                    builder = builder.add_extension(san, False)
                return builder.sign(ca_key, hashes.SHA256())

            self.ca = self.folder / 'ca.crt'
            self.ca.write_bytes(certificate(ca_name, ca_key.public_key(), True).public_bytes(serialization.Encoding.PEM))
            tls_cert = self.folder / 'tls.crt'
            tls_cert.write_bytes(certificate(server_name, self.key.public_key(), False).public_bytes(serialization.Encoding.PEM))
            tls_key = self.folder / 'tls.key'
            tls_key.write_bytes(self.key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                       serialization.NoEncryption()))
            server = make_server('127.0.0.1', 0, self.app, handler_class=QuietHandler)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(tls_cert, tls_key)
            server.socket = context.wrap_socket(server.socket, server_side=True)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True).start()
            self.url = f'https://127.0.0.1:{server.server_port}/wol/notify'
        return PushSender(self.url, bearer or self.bearer, ca_file=None if ca is False else self.ca)

    def send(self, client):
        return client.send(self.token, self.event, 60, lambda: True)

    def test_windows_https_request_maps_to_signed_huawei_notification(self):
        client = self.https_client()
        self.assertEqual(self.send(client), 'accepted')
        outgoing = self.opener.open.call_args.args[0]
        self.assertEqual(outgoing.full_url, 'https://push-api.cloud.huawei.com/v3/12345/messages:send')
        headers = dict(outgoing.header_items())
        self.assertEqual(headers['Push-type'], '0')
        header, claims, signature = headers['Authorization'].removeprefix('Bearer ').split('.')

        def decode(segment):
            return base64.urlsafe_b64decode(segment + '=' * (-len(segment) % 4))

        self.assertEqual(json.loads(decode(header))['kid'], 'test-key')
        self.assertEqual(json.loads(decode(claims))['aud'], AUDIENCE)
        sha = hashes.SHA256()
        self.key.public_key().verify(decode(signature), f'{header}.{claims}'.encode(),
                                     padding.PSS(mgf=padding.MGF1(sha), salt_length=sha.digest_size), sha)
        payload = json.loads(outgoing.data)
        note = payload['payload']['notification']
        self.assertEqual(note['category'], 'DEVICE_REMINDER')
        self.assertEqual(note['appMessageId'], 'wol_sample-event_1')
        self.assertEqual(payload['target'], {'token': [self.token]})
        self.assertEqual(payload['pushOptions'], {'testMessage': True, 'ttl': 60})
        self.assertEqual(self.send(client), 'accepted')
        self.app.delivery = Delivery(self.database, self.upstream)
        self.assertEqual(self.send(client), 'accepted')
        self.opener.open.assert_called_once()
        self.event.revision = 2
        self.assertEqual(self.send(client), 'accepted')
        updated = json.loads(self.opener.open.call_args.args[0].data)['payload']['notification']
        self.assertEqual(updated['notifyId'], note['notifyId'])
        self.assertEqual(updated['appMessageId'], 'wol_sample-event_2')

    def test_wrong_bearer_or_untrusted_certificate_cannot_reach_huawei(self):
        self.assertEqual(self.send(self.https_client(bearer='wrong-bearer')), 'rejected')
        self.assertEqual(self.send(self.https_client(ca=False)), 'unavailable')
        self.event.kind = 'task_paused'
        self.assertEqual(self.send(self.https_client()), 'rejected')
        self.opener.open.assert_not_called()

    def test_rights_failure_keeps_token_and_explicit_format_failure_invalidates(self):
        client = self.https_client()
        self.reply('80300007', json.dumps({'illegalTokens': {'noPushTypeRight': [self.token]}}))
        self.assertEqual(self.send(client), 'rejected')
        self.reply('80300007', json.dumps({'illegalTokens': {'tokenFormatError': [self.token]}}))
        self.assertEqual(self.send(client), 'token_invalid')
        self.reply('80000000')
        self.assertEqual(self.send(client), 'accepted')
