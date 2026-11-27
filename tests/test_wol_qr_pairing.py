import hashlib
import json
import os
import socketserver
import tempfile
import threading
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from douyin_monitor import WolTcp
from wol_notifications import PhoneRejected
from wol_push import Pairing, PairingStore
from wol_qr_pairing import CAPABILITY, TTL_SECONDS, pair_phone_with_qr, qr_image


class QrPairingTests(unittest.TestCase):
    def setUp(self):
        self.data = self.enterContext(tempfile.TemporaryDirectory())
        self.stop = threading.Event()
        self.calls = []
        self.qr = None
        self.capabilities = ['system-notification-v1', 'push-fallback-v1', CAPABILITY]
        self.claims = []
        self.pairing_seen_at_ack = None
        self.key, self.token = '9' * 32, 'new-test-token'
        if os.name != 'nt':
            self.enterContext(patch('wol_push._dpapi', side_effect=lambda data, **_: data))
        self.store = PairingStore(self.data)
        self.old = Pairing('previous-device', '8' * 32, 'old-test-token')
        self.store.save(self.old)
        fixture = self

        class WOLHandler(socketserver.StreamRequestHandler):
            def handle(self):
                request = json.loads(self.rfile.readline())
                fixture.calls.append(request)
                op = request['op']
                reply = {'op': op, 'ok': True, 'sessionId': request.get('sessionId')}
                if op == 'ping':
                    reply['capabilities'] = fixture.capabilities
                elif op == 'pushPairingAck':
                    fixture.pairing_seen_at_ack = fixture.store.load()
                elif op == 'pushPairingClaim':
                    state = fixture.claims.pop(0) if fixture.claims else 'approved'
                    if state == 'eof':
                        return
                    if state == 'denied':
                        reply.update(ok=False, errorCode='PAIRING_DENIED')
                    elif state == 'pending':
                        reply['state'] = state
                    else:
                        reply.update(state='approved', pairingKey=fixture.key, pushToken=fixture.token)
                        if state == 'cancelled':
                            fixture.stop.set()
                        if state == 'wrong_session':
                            reply['sessionId'] = 'a' * 32
                self.wfile.write(json.dumps(reply).encode() + b'\n')

        server = socketserver.ThreadingTCPServer(('127.0.0.1', 0), WOLHandler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        class TestPhone:
            def __init__(self, hdc, selected, stop, timeout):
                self.target = selected or 'original-device'
                self.tcp = WolTcp(stop, port=server.server_address[1], timeout=timeout)

            def connect(self):
                return self.request('ping')['capabilities']

            def request(self, *args, **kwargs):
                from wol_notifications import PhoneUnavailable

                try:
                    return self.tcp.notification_request(*args, **kwargs)
                except ConnectionError as exc:
                    raise PhoneUnavailable('WOL test transport closed') from exc

        self.enterContext(patch('wol_qr_pairing.WolPhone', TestPhone))

    def pairing(self, ready=None):
        return pair_phone_with_qr(self.data, 'hdc', '', self.stop, ready or self.on_ready)

    def on_ready(self, payload, deadline):
        self.qr = payload
        self.assertEqual(self.store.load(), self.old)

    def test_qr_claim_is_protected_and_acknowledged_after_save(self):
        self.claims = ['pending', 'eof', 'approved']
        self.pairing()
        result = self.store.load()
        self.assertEqual(result, Pairing('original-device', self.key, self.token))
        self.assertEqual(self.pairing_seen_at_ack, result)
        operations = [request['op'] for request in self.calls]
        self.assertEqual(operations, ['ping', 'pushPairingBegin', 'pushPairingClaim', 'pushPairingClaim',
                                      'ping', 'pushPairingClaim', 'pushPairingAck'])
        qr_code = np.asarray(qr_image(self.qr))
        self.assertEqual(cv2.QRCodeDetector().detectAndDecode(qr_code)[0], self.qr)
        purpose, version, session, scan_code = self.qr.split(':')
        self.assertEqual((purpose, version), ('wol-push-pair', 'v1'))
        begin = self.calls[1]
        claim = self.calls[2]
        self.assertEqual((begin['sessionId'], begin['ttlSeconds']), (session, TTL_SECONDS))
        self.assertEqual(begin['scanHash'], hashlib.sha256(scan_code.encode('ascii')).hexdigest())
        self.assertEqual(begin['claimHash'], hashlib.sha256(claim['claimSecret'].encode('ascii')).hexdigest())
        for private_value in (claim['claimSecret'], self.key, self.token):
            self.assertNotIn(private_value, self.qr)
        self.assertEqual(self.calls[-1]['claimSecret'], claim['claimSecret'])

    def test_old_wol_can_use_manual_entry_without_starting_a_session(self):
        self.capabilities.remove(CAPABILITY)
        with self.assertRaisesRegex(PhoneRejected, '手动输入'):
            self.pairing()
        self.assertEqual([call['op'] for call in self.calls], ['ping'])
        self.assertIsNone(self.qr)
        self.assertEqual(self.store.load(), self.old)

    def test_denied_or_mismatched_session_leaves_old_pairing_in_place(self):
        for reply, message in (('denied', '拒绝'), ('wrong_session', '不匹配')):
            with self.subTest(reply=reply):
                self.claims = [reply]
                with self.assertRaisesRegex(PhoneRejected, message):
                    self.pairing()
                self.assertEqual(self.calls[-1]['op'], 'pushPairingCancel')
                self.assertEqual(self.store.load(), self.old)

    def test_cancel_during_claim_cannot_replace_pairing(self):
        self.claims = ['cancelled']
        with self.assertRaises(InterruptedError):
            self.pairing()
        self.assertEqual(self.calls[-1]['op'], 'pushPairingCancel')
        self.assertEqual(self.store.load(), self.old)

    def test_expiry_stops_claiming_and_preserves_old_pairing(self):
        with patch('wol_qr_pairing.TTL_SECONDS', .25):
            self.claims = ['pending']
            with self.assertRaisesRegex(PhoneRejected, '已过期'):
                self.pairing()
        self.assertEqual([request['op'] for request in self.calls][-1], 'pushPairingClaim')
        self.assertEqual(self.store.load(), self.old)
