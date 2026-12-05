import base64
import hashlib
import importlib.util
import ipaddress
import json
import sqlite3
import ssl
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.request import Request
from wsgiref.simple_server import WSGIRequestHandler, make_server

if importlib.util.find_spec('cryptography') is None:
    raise unittest.SkipTest('Optional Linux sender dependency: cryptography')

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID

from linux_push_sender.sender import (AUDIENCE, DEFAULT_CATEGORIES, ENROLLMENT_PEER_LIMIT, ENROLLMENT_TTL,
                                      Delivery, HuaweiPush, Sender, enabled_categories)
from wol_push import EnrollmentRequired, Pairing, PublicPushConfig, PushSender, public_device_id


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
        self.app = Sender(self.bearer, {'hdc_disconnected': 'DEVICE_REMINDER'}, self.delivery)
        self.event = SimpleNamespace(id='sample-event', kind='hdc_disconnected', revision=1)
        self.token = 'opaque-phone-token'
        self.request_id = '179575889211404082000001'
        self.reply('80000000')

    def reply(self, code, message=''):
        self.opener.reset_mock()

        def open_mock(request, timeout):
            body = BytesIO(json.dumps({'code': code, 'msg': message, 'requestId': self.request_id}).encode())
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
        first = self.send(client)
        self.assertEqual((first.outcome, first.huawei_code, first.request_id),
                         ('accepted', '80000000', self.request_id))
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
        self.assertEqual(self.send(client), first)
        self.app.delivery = Delivery(self.database, self.upstream)
        self.assertEqual(self.send(client), first)
        self.opener.open.assert_called_once()
        self.event.revision = 2
        self.assertEqual(self.send(client).outcome, 'accepted')
        updated = json.loads(self.opener.open.call_args.args[0].data)['payload']['notification']
        self.assertEqual(updated['notifyId'], note['notifyId'])
        self.assertEqual(updated['appMessageId'], 'wol_sample-event_2')

    def test_wrong_bearer_or_untrusted_certificate_cannot_reach_huawei(self):
        self.assertEqual(self.send(self.https_client(bearer='wrong-bearer')).reason, 'UNAUTHORIZED')
        self.assertEqual(self.send(self.https_client(ca=False)).outcome, 'unavailable')
        for kind in ('planting_blocked', 'task_paused'):
            self.event.kind = kind
            self.assertEqual(self.send(self.https_client()).outcome, 'kind_not_enabled')
        self.opener.open.assert_not_called()

    def test_harvest_push_requires_opt_in_and_uses_its_own_notification(self):
        self.event.kind = 'harvest_reminder'
        client = self.https_client()
        self.assertEqual(self.send(client).outcome, 'kind_not_enabled')
        self.app.categories = enabled_categories('hdc_disconnected,harvest_reminder',
                                                 f'{DEFAULT_CATEGORIES},harvest_reminder:SUBSCRIPTION')
        self.assertFalse(client.harvest_subscription_enabled(self.token))
        self.assertEqual(self.send(client).reason, 'SUBSCRIPTION_REQUIRED')
        self.opener.open.assert_not_called()
        config = client.harvest_subscription_config(self.token)

        def set_subscription(device, enabled):
            request = Request(config['url'], json.dumps({'device': device, 'enabled': enabled}).encode(),
                              headers={'Authorization': 'Bearer ' + config['credential'], 'Content-Type': 'application/json'})
            with client.opener.open(request) as response:
                return json.loads(response.read())['enabled']

        with self.assertRaises(HTTPError) as denied:
            set_subscription('a' * 64, True)
        self.assertEqual(denied.exception.code, 401)
        denied.exception.close()
        self.assertTrue(set_subscription(config['device'], True))
        self.assertTrue(client.harvest_subscription_enabled(self.token))
        self.assertEqual(self.send(client).outcome, 'accepted')
        note = json.loads(self.opener.open.call_args.args[0].data)['payload']['notification']
        self.assertEqual(note['category'], 'SUBSCRIPTION')
        self.assertEqual(note['title'], '【预约提醒】花园收获提醒')
        self.assertIn('手动收取', note['body'])
        self.assertFalse(set_subscription(config['device'], False))
        self.app.delivery = Delivery(self.database, self.upstream)
        self.assertEqual(self.send(client).reason, 'SUBSCRIPTION_REQUIRED')
        self.opener.open.assert_called_once()

    def test_public_registration_over_https_limits_scope_and_preserves_phone_opt_in(self):
        self.app.public_limit = 1
        self.app.categories['harvest_reminder'] = 'SUBSCRIPTION'
        self.https_client()
        self.event.kind = 'harvest_reminder'
        public = PublicPushConfig(self.url, self.ca)
        pairing = Pairing('device', 'a' * 32, self.token)
        device = public_device_id(self.token)
        self.delivery.subscription(device, True)  # A legacy opt-in must not enable a new public enrollment.
        code = self.delivery.issue_enrollment(device, int(time.time()))
        with self.assertRaises(EnrollmentRequired):
            public.register(pairing, None)
        with self.assertRaises(EnrollmentRequired):
            public.register(pairing.with_token('other-token'), code)
        registered, write = public.register(pairing, code)
        with self.assertRaises(EnrollmentRequired):
            public.register(pairing, code)
        client = public.sender_for(registered)
        self.assertIsNone(public.sender_for(registered.with_token('rotated-token')))
        self.assertNotEqual(registered.public_send, self.bearer)
        self.assertNotEqual(registered.public_subscription, registered.public_send)
        self.assertFalse(client.harvest_subscription_enabled(self.token))
        self.assertEqual(self.send(client).reason, 'SUBSCRIPTION_REQUIRED')
        self.opener.open.assert_not_called()

        def subscribe(sender, token, enabled, credential):
            config = sender.harvest_subscription_config(token)
            request = Request(config['url'], json.dumps({'device': config['device'], 'enabled': enabled}).encode(),
                              headers={'Authorization': 'Bearer ' + credential, 'Content-Type': 'application/json'})
            with sender.opener.open(request) as response:
                self.assertEqual(json.loads(response.read()), {'enabled': enabled})

        with self.assertRaises(HTTPError) as caught:
            subscribe(client, self.token, True, registered.public_subscription)
        self.assertEqual(caught.exception.code, 401)
        with self.assertRaises(HTTPError) as caught:
            subscribe(client, self.token, True, registered.public_send)
        self.assertEqual(caught.exception.code, 401)
        self.assertTrue(self.delivery.subscription(device))
        subscribe(client, self.token, True, write)
        forged = PushSender(self.url, registered.public_send, ca_file=self.ca)
        self.assertEqual(forged.send('other-token', self.event, 60, lambda: True).reason, 'UNAUTHORIZED')
        self.event.kind = 'hdc_disconnected'
        self.assertEqual(self.send(forged).reason, 'UNAUTHORIZED')
        self.event.kind = 'harvest_reminder'
        self.opener.open.assert_not_called()
        self.assertEqual(self.send(client).outcome, 'accepted')
        self.app.delivery = Delivery(self.database, self.upstream)
        self.assertEqual(self.send(client).outcome, 'accepted')
        second_code = self.delivery.issue_enrollment(public_device_id('other-token'), int(time.time()))
        second_pairing, second_write = public.register(pairing.with_token('other-token'), second_code)
        second = public.sender_for(second_pairing)
        with self.assertRaises(HTTPError) as caught:
            subscribe(second, 'other-token', True, write)
        self.assertEqual(caught.exception.code, 401)
        subscribe(second, 'other-token', True, second_write)
        self.assertEqual(second.send('other-token', self.event, 60, lambda: True).reason, 'RATE_LIMITED')
        subscribe(client, self.token, False, write)
        self.assertEqual(self.send(client).reason, 'SUBSCRIPTION_REQUIRED')
        self.opener.open.assert_called_once()
        self.app.public_limit = 0
        with self.assertRaisesRegex(RuntimeError, '登记失败'):
            public.register(pairing, code)
        self.assertEqual(self.send(client).reason, 'UNAUTHORIZED')

    def test_enrollment_rejects_expiration_and_serializes_concurrent_redemption(self):
        now = 3600
        device = public_device_id(self.token)
        expired = self.delivery.issue_enrollment(device, now - ENROLLMENT_TTL)
        self.assertEqual(self.delivery.redeem_enrollment(device, expired, 'test', now), 'unauthorized')
        code = self.delivery.issue_enrollment(device, now)
        with ThreadPoolExecutor(2) as pool:
            outcomes = list(pool.map(lambda _: self.delivery.redeem_enrollment(device, code, 'test', now), range(2)))
        self.assertCountEqual(outcomes, ['approved', 'unauthorized'])

    def test_enrollment_quota_counts_wrong_codes_by_socket_ip(self):
        self.app.public_limit = 100
        self.app.categories['harvest_reminder'] = 'SUBSCRIPTION'
        payload = json.dumps({'pushToken': self.token, 'enrollmentCode': 'a' * 32}).encode()
        env = {'REQUEST_METHOD': 'POST', 'PATH_INFO': '/wol/register-device', 'CONTENT_TYPE': 'application/json',
               'CONTENT_LENGTH': str(len(payload)), 'REMOTE_ADDR': '192.0.2.1'}
        for index in range(ENROLLMENT_PEER_LIMIT):
            self.assertEqual(self.app.dispatch(dict(env, HTTP_X_FORWARDED_FOR=f'192.0.2.{index}',
                                                    **{'wsgi.input': BytesIO(payload)}))[0], 401)
        self.assertEqual(self.app.dispatch(dict(env, **{'wsgi.input': BytesIO(payload)})),
                         (429, {'errorCode': 'ENROLLMENT_RATE_LIMITED'}))
        self.assertEqual(self.app.dispatch(dict(env, REMOTE_ADDR='192.0.2.2',
                                                **{'wsgi.input': BytesIO(payload)}))[0], 401)

    def test_phone_lock_pause_uses_only_the_approved_work_copy(self):
        kind = 'phone_locked_task_paused'
        self.event.kind = kind
        client = self.https_client()
        self.assertEqual(self.send(client).outcome, 'kind_not_enabled')
        with self.assertRaises(ValueError):
            enabled_categories(kind, f'{kind}:MARKETING')
        self.app.categories = enabled_categories(kind, f'{kind}:WORK')
        self.assertEqual(self.send(client).outcome, 'accepted')
        note = json.loads(self.opener.open.call_args.args[0].data)['payload']['notification']
        self.assertEqual(note['category'], 'WORK')
        self.assertEqual(note['title'], '手机锁屏，任务已暂停')
        self.assertEqual(note['body'], '请手动解锁手机，然后在电脑端星友助手中重新启动任务。')

    def test_rights_failure_keeps_token_and_explicit_format_failure_invalidates(self):
        client = self.https_client()
        self.reply('80300007', json.dumps({'illegalTokens': {'noPushTypeRight': [self.token]}}))
        failure = self.send(client)
        self.assertEqual((failure.outcome, failure.reason, failure.huawei_code, failure.request_id),
                         ('rejected', 'PUSH_REJECTED', '80300007', self.request_id))
        self.reply('80300007', json.dumps({'illegalTokens': {'tokenFormatError': [self.token]}}))
        self.assertEqual(self.send(client).outcome, 'token_invalid')
        self.reply('80000000')
        self.assertEqual(self.send(client).outcome, 'accepted')

    def test_kinds_must_be_enabled_and_mapped_independently(self):
        self.assertEqual(enabled_categories('hdc_disconnected', DEFAULT_CATEGORIES),
                         {'hdc_disconnected': 'DEVICE_REMINDER'})
        with self.assertRaisesRegex(ValueError, 'requires an explicit category'):
            enabled_categories('hdc_disconnected,planting_blocked', DEFAULT_CATEGORIES)
        mapping = f'{DEFAULT_CATEGORIES},planting_blocked:WORK,task_paused:WORK'
        self.assertNotIn('task_paused', enabled_categories('hdc_disconnected', mapping))
        self.app.categories = enabled_categories('hdc_disconnected,planting_blocked,task_paused', mapping)
        client = self.https_client()
        for revision, kind in enumerate(('planting_blocked', 'task_paused'), 1):
            self.event.kind, self.event.revision = kind, revision
            self.assertEqual(self.send(client).outcome, 'accepted')
            payload = json.loads(self.opener.open.call_args.args[0].data)
            self.assertEqual(payload['payload']['notification']['category'], 'WORK')
        self.assertEqual(self.opener.open.call_count, 2)

    def test_deduplication_survives_migration_from_existing_database(self):
        with closing(sqlite3.connect(self.database)) as conn, conn:
            conn.execute('DROP TABLE deliveries')
            conn.execute('CREATE TABLE deliveries (notify_id INTEGER, device TEXT, highest_revision INTEGER, '
                         'PRIMARY KEY(notify_id, device))')
            notify_id = conn.execute("INSERT INTO events(event_id, touched_at) VALUES(?, strftime('%s','now'))",
                                     (self.event.id,)).lastrowid
            conn.execute('INSERT INTO deliveries VALUES (?, ?, 1)',
                         (notify_id, hashlib.sha256(self.token.encode()).hexdigest()))
        self.app.delivery = Delivery(self.database, self.upstream)
        client = self.https_client()
        first = self.send(client)
        self.assertEqual((first.outcome, first.request_id), ('accepted', ''))
        self.opener.open.assert_not_called()
        self.event.revision = 2
        self.assertEqual(self.send(client).request_id, self.request_id)
        self.assertEqual(self.send(client).request_id, self.request_id)
        self.opener.open.assert_called_once()

    def test_unsafe_request_id_and_raw_huawei_response_are_not_logged(self):
        self.request_id = self.token
        self.reply('80300007', {'error': 'do-not-log-this-upstream-content', 'token': self.token})
        with self.assertLogs('wol-push', level='INFO') as journal:
            result = self.send(self.https_client())
        self.assertEqual(result.request_id, '')
        log = '\n'.join(journal.output)
        self.assertIn('Huawei rejected', log)
        self.assertIn('80300007', log)
        self.assertNotIn(self.token, log)
        self.assertNotIn(self.bearer, log)
        self.assertNotIn('do-not-log-this-upstream-content', log)
