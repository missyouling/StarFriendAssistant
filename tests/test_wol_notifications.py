import json
import os
import socketserver
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

from douyin_monitor import HdcClient
from wol_notifications import (NOTIFICATION_FORWARD_PORT, PhoneRejected, WolGardenAlerts, WolPhone,
                               _require_loopback, pair_phone)
from wol_push import Pairing, PairingStore, PushSender
from notification_preferences import save_notification_preferences


class WolNotificationTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.key = 'b' * 32
        self.token = 'opaque/push-token'
        self.bearer = 'mock-service-bearer'
        self.target = 'usb123456'
        self.calls, self.cloud, self.logs = [], [], []
        self.notify_result = 'published'
        self.ping_timeout = False
        self.cloud_status = 200
        self.cloud_error = None
        self.cloud_request_id = '179575889211404082000001'
        self.notify_requested = threading.Event()
        self.release_reply = threading.Event()
        self.other_caps = []
        self.registration_error = None
        fixture = self

        class PhoneHandler(socketserver.StreamRequestHandler):
            def handle(self):
                request = json.loads(self.rfile.readline(1025))
                fixture.calls.append(request)
                op = request['op']
                reply = {'op': op, 'ok': True}
                if op == 'ping':
                    if fixture.ping_timeout:
                        fixture.release_reply.wait(2)
                        return
                    reply.update(protocol=2, capabilities=fixture.other_caps or
                                 ['system-notification-v1', 'push-fallback-v1'])
                elif op == 'pushRegistration':
                    if fixture.registration_error:
                        reply.update(ok=False, errorCode=fixture.registration_error)
                    else:
                        reply['pushToken'] = fixture.token
                elif op == 'notify':
                    fixture.notify_requested.set()
                    if fixture.notify_result == 'timeout':
                        fixture.release_reply.wait(2)
                        return
                    reply.update(eventId=request['eventId'], revision=request['revision'])
                    if fixture.notify_result in ('NOTIFICATION_DISABLED', 'PUBLISH_FAILED'):
                        reply.update(ok=False, errorCode=fixture.notify_result)
                    else:
                        reply['result'] = fixture.notify_result
                self.wfile.write(json.dumps(reply).encode() + b'\n')

        class SenderHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                fixture.cloud.append((request, self.headers.get('Authorization')))
                self.send_response(fixture.cloud_status)
                self.end_headers()
                response = ({'errorCode': fixture.cloud_error} if fixture.cloud_error else
                            {'code': '80000000', 'requestId': fixture.cloud_request_id})
                response.update(echo=request['pushToken'])
                self.wfile.write(json.dumps(response).encode())

            def log_message(self, *args):
                pass

        phone = self.serve(socketserver.ThreadingTCPServer, PhoneHandler)
        sender = self.serve(ThreadingHTTPServer, SenderHandler)
        self.url = f'http://127.0.0.1:{sender.server_address[1]}/notify'
        real_phone = WolPhone

        def make_phone(*args):
            instance = real_phone(*args, timeout=.2)
            instance.tcp.port = phone.server_address[1]
            return instance

        self.enterContext(patch('wol_notifications.WolPhone', side_effect=make_phone))
        self.enterContext(patch('wol_notifications._require_loopback'))
        hdc = self.enterContext(patch('wol_notifications.HdcClient')).return_value
        self.hdc = hdc
        hdc.run.return_value = self.target
        save_notification_preferences(directory, {'windows': True, 'phone': True, 'cloud': True})
        self.alerts = WolGardenAlerts(directory, self.logs.append)
        self.alerts.sender = PushSender(self.url, self.bearer, mock=True, timeout=1)
        self.alerts.local = Mock()
        if os.name != 'nt':
            self.enterContext(patch('wol_push._dpapi', side_effect=lambda data, **_: data))
        self.addCleanup(self.alerts.close)
        self.addCleanup(self.release_reply.set)
        pair_phone(directory, sys.executable, self.target, self.key, threading.Event())
        self.tick()

    def serve(self, factory, handler):
        server = factory(('127.0.0.1', 0), handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def tick(self):
        self.alerts.bind(sys.executable, self.target)
        self.assertTrue(self.alerts.flush(4))

    def warn(self, title='种植受阻'):
        self.alerts.warn(title, '请查看花园。')
        self.assertTrue(self.alerts.flush(4))

    def ops(self, op):
        return [req for req in self.calls if req['op'] == op]

    def test_hdc_acceptance_never_calls_cloud(self):
        self.warn()
        self.tick()
        self.assertEqual(len(self.ops('notify')), 1)
        self.assertEqual([call['op'] for call in self.calls[:2]], ['ping', 'pushRegistration'])
        self.assertFalse(self.ops('prepare'))
        self.assertFalse(self.cloud)
        self.alerts.local.warn.assert_not_called()

    def test_notification_phone_uses_dedicated_local_forward(self):
        hdc = HdcClient(sys.executable, threading.Event())
        source = f'tcp:{NOTIFICATION_FORWARD_PORT}'
        self.assertNotEqual(source, 'tcp:18766')
        with patch.object(hdc, 'run', side_effect=['[Empty]', 'Forwardport result:OK',
                                                  f'{self.target} {source} tcp:18766 [Forward]']) as run:
            self.assertTrue(hdc.forward(self.target, local_port=NOTIFICATION_FORWARD_PORT))
        self.assertEqual(run.call_args_list[1].args, ('fport', source, 'tcp:18766'))

    def test_read_timeout_uses_cloud_and_unlock_does_not_repeat_version(self):
        self.notify_result = 'timeout'
        self.warn('种植连接异常')
        local, = self.ops('notify')
        (cloud, authorization), = self.cloud
        self.assertEqual(cloud['appMessageId'], f'wol_{local["eventId"]}_{local["revision"]}')
        self.assertEqual(cloud['eventId'], local['eventId'])
        self.assertEqual(cloud['revision'], local['revision'])
        self.assertEqual(cloud['kind'], local['kind'])
        self.assertEqual(cloud['kind'], 'hdc_disconnected')
        self.assertEqual(cloud['pushToken'], self.token)
        self.assertEqual(authorization, 'Bearer ' + self.bearer)
        self.assertTrue(0 < cloud['ttl'] <= 900)
        self.alerts.local.warn.assert_called_once()
        self.assertTrue(any('WOL 应用未返回完整回执' in line for line in self.logs))
        self.notify_result = 'published'
        self.tick()
        self.assertEqual(len(self.ops('notify')), 1)
        self.assertEqual(len(self.cloud), 1)
        self.assertTrue(any(f'requestId={self.cloud_request_id}' in line for line in self.logs))
        for secret in (self.key, self.token, self.bearer):
            self.assertNotIn(secret, '\n'.join(self.logs))

    def test_cloud_kind_rejection_is_once_per_version_and_keeps_local_delivery_pending(self):
        self.cloud_status, self.cloud_error = 422, 'KIND_NOT_ENABLED'
        for title, kind in (('种植受阻', 'planting_blocked'), ('种植已暂停', 'task_paused')):
            with self.subTest(kind=kind):
                self.notify_result = 'timeout'
                cloud_count = len(self.cloud)
                self.warn(title)
                self.alerts.local.warn.assert_called_with(title, '请查看花园。')
                self.tick()
                # Rebinding the same device via a different HDC path must preserve this version.
                self.alerts.bind('another-hdc.exe', self.target)
                self.assertTrue(self.alerts.flush(4))
                self.tick()
                self.assertEqual(len(self.cloud), cloud_count + 1)
                self.assertEqual(self.cloud[-1][0]['kind'], kind)
                self.assertTrue(any('发送服务未开放此故障类型' in line and kind in line for line in self.logs))
                timed_out = self.ops('notify')[-1]
                self.notify_result = 'published'
                self.tick()
                self.assertEqual(timed_out, self.ops('notify')[-1])
                self.assertTrue(any('WOL 本地通知结果：published' in line and kind in line for line in self.logs))
                self.assertEqual(len(self.cloud), cloud_count + 1)

    def test_resolved_fault_is_not_replayed_after_unaccepted_cloud(self):
        self.notify_result, self.cloud_status = 'timeout', 503
        self.warn()
        self.assertEqual(len(self.cloud), 1)
        self.alerts.clear()
        self.notify_result = 'published'
        self.tick()
        self.assertEqual(len(self.ops('notify')), 1)
        self.assertEqual(len(self.cloud), 1)

    def test_unaccepted_current_version_uses_same_identity_when_hdc_recovers(self):
        self.notify_result, self.cloud_status = 'timeout', 503
        self.warn()
        self.notify_result = 'duplicate'
        self.tick()
        timed_out, retried = self.ops('notify')
        self.assertEqual(timed_out, retried)
        self.assertEqual(len(self.cloud), 1)

    def test_recovery_during_notify_timeout_prevents_cloud_send(self):
        self.notify_result = 'timeout'
        self.alerts.warn('种植受阻', '请查看花园。')
        self.assertTrue(self.notify_requested.wait(2))
        self.alerts.clear()
        self.release_reply.set()
        self.assertTrue(self.alerts.flush(4))
        self.assertFalse(self.cloud)

    def test_frozen_app_ping_timeout_uses_cloud_without_idle_probe_on_unlock(self):
        self.ping_timeout = True
        self.warn()
        self.assertFalse(self.ops('notify'))
        self.assertEqual(len(self.cloud), 1)
        self.ping_timeout = False
        self.token = 'new-opaque-token'
        self.tick()
        self.assertNotEqual(self.alerts.store.load().token, self.token)
        self.assertFalse(self.ops('notify'))
        self.assertEqual(len(self.cloud), 1)
        self.alerts.retry_transport()
        self.warn('种植已暂停')
        self.assertEqual(self.alerts.store.load().token, self.token)
        self.assertEqual(len(self.ops('notify')), 1)

    def test_disabled_notification_blocks_cloud_even_after_disconnect(self):
        self.notify_result = 'NOTIFICATION_DISABLED'
        self.warn()
        self.hdc.run.return_value = '[Empty]'
        self.tick()
        self.assertFalse(self.cloud)
        self.alerts.local.warn.assert_called_with('种植受阻', '请查看花园。')
        self.assertEqual(self.alerts.store.load().token, '')

    def test_explicit_publish_failure_uses_windows(self):
        self.notify_result = 'PUBLISH_FAILED'
        self.warn()
        self.assertFalse(self.cloud)
        self.alerts.local.warn.assert_called_once()

    def test_pause_updates_same_event_and_new_fault_starts_a_new_event(self):
        self.warn()
        self.warn('种植已暂停')
        first, paused = self.ops('notify')
        self.assertEqual(first['eventId'], paused['eventId'])
        self.assertEqual(paused['revision'], first['revision'] + 1)
        self.assertEqual(paused['kind'], 'task_paused')
        self.alerts.clear()
        self.warn()
        restarted = self.ops('notify')[-1]
        self.assertNotEqual(first['eventId'], restarted['eventId'])
        self.assertEqual(restarted['revision'], 1)

    def test_disconnected_hdc_uses_only_matching_registration(self):
        self.hdc.run.return_value = '[Empty]'
        self.warn('种植连接异常')
        self.assertEqual(len(self.cloud), 1)
        self.alerts.clear()
        self.alerts.bind(sys.executable, 'different-phone')
        self.warn('种植已暂停')
        self.assertEqual(len(self.cloud), 1)
        self.assertFalse(self.ops('notify'))

    def test_ping_without_notification_capability_uses_windows(self):
        self.other_caps = ['setPlacement-v2']
        self.warn()
        self.assertFalse(self.ops('notify'))
        self.assertFalse(self.cloud)
        self.alerts.local.warn.assert_called_once()


class WindowsPairingTests(unittest.TestCase):
    @unittest.skipUnless(os.name == 'nt', 'Windows DPAPI')
    def test_pairing_is_encrypted_replaced_and_forgotten(self):
        with tempfile.TemporaryDirectory() as directory:
            record = Pairing('target', 'a' * 32, 'not-in-plaintext')
            store = PairingStore(directory)
            self.assertTrue(store.save(record))
            raw = Path(store.path).read_bytes()
            self.assertNotIn(record.key.encode(), raw)
            self.assertNotIn(record.token.encode(), raw)
            self.assertEqual(store.load(), record)
            store.forget()
            self.assertFalse(store.save(record, previous=record))
            self.assertIsNone(store.load())

    @unittest.skipUnless(os.name == 'nt', 'Windows netstat')
    def test_non_loopback_listener_is_rejected(self):
        with patch('wol_notifications.subprocess.run') as run:
            run.return_value.stdout = ('TCP 127.0.0.1:18766 0.0.0.0:0 LISTENING\n'
                                       'TCP [::]:18766 [::]:0 LISTENING')
            with self.assertRaises(PhoneRejected):
                _require_loopback(18766)
