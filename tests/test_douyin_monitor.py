"""Executable Windows-side monitor tests, including fake HDC and real TCP sockets."""
import json
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from douyin_monitor import (DOUYIN, WOL, DouyinMonitor, HdcClient, State, WolTcp,
                            parse_ams, parse_focus, parse_ps, parse_targets,
                            WolResponseError, placement_label, placement_matches, validate_placement)
from wol_control import WolControlLock


PS = ('UID PID PPID C STIME TTY TIME CMD\n'
      f'user 101 1 0 00:00 ? 00:00 {DOUYIN}\n'
      'user 102 1 0 00:00 ? 00:00 com.tencent.wechat\n'
      f'user 103 1 0 00:00 ? 00:00 {WOL}\n'
      'root 104 1 0 00:00 ? 00:00 com.ohos.sceneboard\n')


def wms(focus='10'):
    return ("WindowName DisplayId Pid WinId Type Mode\n"
            "aweme0 0 101 10 1 1\n"
            "wechat0 0 102 20 1 1\n"
            "wol0 0 103 30 1 1\n"
            "SCBSysDialogDefault7 0 104 40 2104 1\n"
            f"Focus window: {focus}\nAll Focus window:\nDisplayId: 0 WindowId: {focus}\n")


def ams(foreground=False):
    state = 'FOREGROUND' if foreground else 'BACKGROUND'
    return (f'Mission ID #10  mission name #[#{DOUYIN}:entry:MainAbility]\n'
            f' app state #{state}\n'
            'Mission ID #20  mission name #[#com.tencent.wechat:entry:EntryAbility]\n'
            ' app state #FOREGROUND\n')


class FakeHdc:
    def __init__(self, path='hdc', stop=None):
        self.path, self.stop = path, stop
        self.focus = '10'
        self.foreground = None
        self.connected = True
        self.forward_error = False
        self.forward_calls = 0
        self.cgroup = '1:freezer:/Thawed'
        self.commands = []
        self.closed = False

    def target(self, selected=''):
        if not self.connected: raise ConnectionError('设备已断开')
        if selected and selected != 'device1': raise ConnectionError('设备不匹配')
        return 'device1'

    def run(self, *args, target='', timeout=12):
        self.commands.append(args)
        if args[0] != 'shell': return ''
        if 'WindowManagerService' in args[1]: return wms(self.focus)
        if 'ps -ef' in args[1]: return PS
        if args[1].startswith('cat /proc/'): return self.cgroup
        if 'AbilityManagerService' in args[1]:
            if self.foreground is None: return ''
            return ams(self.foreground)
        if args[1].startswith('aa start'): return 'start ability successfully'
        raise AssertionError(args)

    def forward(self, target, *, timeout=12, local_port=18766):
        self.forward_calls += 1
        if self.forward_error: raise RuntimeError('fport bind failed')

    def close(self):
        self.closed = True


def placement_response(placement='offscreen', active=3, total=3, landscape=False, verified=True, shake=False):
    effective = 'offscreen' if landscape else 'transparent' if placement == 'offscreen' or shake else 'restored'
    observations = []
    for i in range(active):
        for j, kind in enumerate(('mask', 'handle')):
            normal = dict(left=i * 100, top=100, width=88, height=88)
            rect = dict(left=1261, top=2845, width=88, height=88) if effective == 'offscreen' else normal.copy()
            observations.append(dict(ownerId=f'window-{i}', kind=kind, id=100+i*2+j,
                                     rect=rect, normalRect=normal, showing=True, focusable=False,
                                     touchable=effective == 'restored', placement=effective))
    return dict(ok=True, op='status', enabled=total > 0 and active == total,
                windowCount=total, enabledCount=active,
                placementStatus=dict(requestedPlacement=placement,
                    effectivePlacement=effective if active else 'noEnabledWindows',
                    suppressionReasons=(['external'] if placement == 'offscreen' else []) + (['landscape'] if landscape else []) + (['shake'] if shake else []),
                    liveMaskCount=active, liveHandleCount=active, expectedHandleCount=active,
                    placementVerified=verified and active > 0, observations=observations, errors=[]))


class FakeTcp:
    def __init__(self, stop=None):
        self.user_count = self.total = 3
        self.placement = 'offscreen'
        self.landscape = False
        self.shake = False
        self.verified = True
        self.available = True
        self.requests = []
        self.closed = False
        self.capabilities = ['setPlacement-v2', 'transparent-hide-v1']

    @property
    def active(self):
        return self.user_count if self.placement == 'restored' and not self.landscape else 0

    @active.setter
    def active(self, value):
        self.placement = 'restored' if value else 'offscreen'
        self.verified = value in (0, self.user_count)

    def request(self, op, enabled=None, *, placement=None, before_write=None):
        self.requests.append((op, placement if op == 'setPlacement' else enabled))
        if not self.available: raise ConnectionRefusedError('WOL TCP 服务未启动')
        if op == 'ping': return dict(ok=True, op=op, protocol=2, capabilities=self.capabilities)
        if op == 'setPlacement':
            if before_write: before_write()
            self.placement = placement
            self.verified = True
        result = placement_response(self.placement, self.user_count, self.total, self.landscape, self.verified, self.shake)
        result['op'] = op
        return result

    def close(self):
        self.closed = True


class ParserTests(unittest.TestCase):
    def test_douyin_foreground(self):
        self.assertEqual(parse_focus(wms('10'), PS, ams(True)).state, State.FOREGROUND)

    def test_douyin_process_and_window_present_but_background(self):
        obs = parse_focus(wms('20'), PS, ams(False))
        self.assertEqual(obs.state, State.BACKGROUND)
        self.assertEqual(obs.bundle, 'com.tencent.wechat')

    def test_system_dialog_and_lock_unknown(self):
        self.assertEqual(parse_focus(wms('40'), PS).state, State.UNKNOWN)
        self.assertEqual(parse_focus(wms('999'), PS).state, State.UNKNOWN)
        self.assertEqual(parse_focus(wms('10'), '').state, State.UNKNOWN)

    def test_conflicting_ability(self):
        self.assertEqual(parse_focus(wms('20'), PS, ams(True)).state, State.UNKNOWN)
        self.assertEqual(parse_focus(wms('10'), PS, ams(False)).state, State.UNKNOWN)

    def test_launcher_requires_ams_background(self):
        home = wms('50').replace('Focus window:', 'SCBDesktop8 0 104 50 2001 1\nFocus window:', 1)
        self.assertEqual(parse_focus(home, PS, ams(False)).state, State.BACKGROUND)
        self.assertEqual(parse_focus(home, PS, ams(True)).state, State.UNKNOWN)
        self.assertEqual(parse_focus(home, PS).state, State.UNKNOWN)

    def test_ams_stays_in_mission(self):
        self.assertEqual(parse_ams(ams(False)), State.BACKGROUND)
        self.assertIsNone(parse_ams('Mission ID #20 mission name #[#com.tencent.wechat:entry:Main]\n app state #FOREGROUND'))

    def test_ams_last_mission_does_not_include_extension_records(self):
        dump = (f'User ID #100\n current mission lists:{{\n'
                f' Mission ID #10 mission name #[#{DOUYIN}:entry:MainAbility]\n'
                ' AbilityRecord ID #50\n state #BACKGROUND\n app state #BACKGROUND\n'
                ' }\n ExtensionRecords:\n uri [/com.huawei.service/entry/SomeAbility]\n'
                ' app state #FOREGROUND\n')
        self.assertEqual(parse_ams(dump), State.BACKGROUND)
        self.assertEqual(parse_focus(wms('10'), PS, dump).state, State.UNKNOWN)
        self.assertEqual(parse_focus(wms('20'), PS, dump).state, State.BACKGROUND)

    def test_ams_next_mission_without_name_does_not_leak_state(self):
        dump = (f'Mission ID #10 mission name #[#{DOUYIN}:entry:MainAbility]\n'
                ' app state #FOREGROUND\n'
                ' Mission ID #11  mission affinity #[]\n'
                ' app state #BACKGROUND\n')
        self.assertEqual(parse_ams(dump), State.FOREGROUND)
        self.assertEqual(parse_focus(wms('10'), PS, dump).state, State.FOREGROUND)

    def test_ams_ambiguity_still_blocks_control(self):
        dump = (f'Mission ID #10 mission name #[#{DOUYIN}:entry:MainAbility]\n'
                ' app state #FOREGROUND\n'
                f'Mission ID #12 mission name #[#{DOUYIN}:entry:AnotherAbility]\n'
                ' app state #BACKGROUND\n')
        self.assertEqual(parse_ams(dump), State.UNKNOWN)
        self.assertEqual(parse_focus(wms('10'), PS, dump).state, State.UNKNOWN)

    def test_targets(self):
        self.assertEqual(parse_targets('172.17.120.129:37867\n'), ['172.17.120.129:37867'])
        self.assertEqual(parse_targets('[Empty]\n'), [])

    def test_real_device_dump_format_when_available(self):
        import os
        folder = Path(os.environ.get('TEMP', tempfile.gettempdir()))
        paths = [folder / f'star-{kind}-current.txt' for kind in ('wms', 'ps', 'ams')]
        if not all(p.exists() for p in paths): self.skipTest('本机未保存设备输出')
        obs = parse_focus(*(p.read_text(encoding='utf-8', errors='replace') for p in paths))
        self.assertEqual(obs.state, State.BACKGROUND)
        self.assertEqual(obs.name, 'wechat0')


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.logs, self.reports = [], []
        self.hdc, self.tcp = FakeHdc(), FakeTcp()
        self.monitor = DouyinMonitor(Path(self.temp.name) / 'monitor.json', self.logs.append,
                                     self.reports.append, lambda p, s: self.hdc, lambda s: self.tcp)

    def tearDown(self):
        self.monitor.stop()
        self.temp.cleanup()

    def sample(self, n=1):
        for _ in range(n): self.monitor.step()

    def incomplete(self, placement='restored'):
        response = placement_response(placement, verified=False)
        response.update(ok=False, op='setPlacement', errorCode='PLACEMENT_INCOMPLETE', error='handle:window-2: input mismatch')
        response['placementStatus']['errors'] = ['handle:window-2: input mismatch']
        response['placementStatus']['observations'][-1].update(error='input mismatch', touchable=placement == 'offscreen')
        return response

    def test_partial_native_settling_is_rechecked_without_second_write(self):
        original = self.tcp.request
        def partial(op, enabled=None, **kwargs):
            if op == 'setPlacement':
                self.tcp.requests.append((op, kwargs['placement']))
                self.tcp.placement = kwargs['placement']
                raise WolResponseError(self.incomplete(kwargs['placement']))
            return original(op, enabled, **kwargs)
        self.tcp.request = partial
        self.sample(2)
        self.assertEqual(self.monitor.last_success, 'FOREGROUND')
        self.assertEqual([op for op, _ in self.tcp.requests].count('setPlacement'), 1)
        self.assertTrue(any('未补发控制' in line for line in self.logs))
        evidence = self.monitor.path.parent / 'logs' / 'wol_control_diagnostics.jsonl'
        rows = [json.loads(line) for line in evidence.read_text(encoding='utf-8').splitlines()]
        self.assertEqual([r['event'] for r in rows], ['placement_incomplete', 'placement_recheck'])
        failed = rows[0]['response']['placementStatus']['observations'][-1]
        self.assertEqual(failed['normalRect']['width'], 88)
        self.assertEqual(failed['error'], 'input mismatch')
        self.assertFalse(any(r.get('tcp', '').startswith('错误') for r in self.reports))

    def test_partial_persists_then_one_fresh_command_repairs_it(self):
        original = self.tcp.request
        writes = []
        def partial(op, enabled=None, **kwargs):
            if op == 'setPlacement':
                writes.append(kwargs['placement'])
                if len(writes) == 1:
                    self.tcp.placement = kwargs['placement']
                    self.tcp.verified = False
                    raise WolResponseError(self.incomplete(kwargs['placement']))
            return original(op, enabled, **kwargs)
        self.tcp.request = partial
        self.sample(2)
        self.assertEqual(writes, ['restored', 'restored'])
        self.assertEqual(self.monitor.last_success, 'FOREGROUND')
        self.assertEqual(self.tcp.user_count, 3)
        self.assertTrue(any('一次补偿控制后核验通过' in line for line in self.logs))

    def test_persistent_partial_is_online_and_repair_is_bounded(self):
        original = self.tcp.request
        writes = []
        def partial(op, enabled=None, **kwargs):
            if op == 'setPlacement':
                writes.append(kwargs['placement'])
                self.tcp.verified = False
                self.tcp.placement = kwargs['placement']
                raise WolResponseError(self.incomplete(kwargs['placement']))
            return original(op, enabled, **kwargs)
        self.tcp.request = partial
        self.sample(2)
        self.assertEqual(len(writes), 2)
        self.assertIsNone(self.monitor.last_success)
        self.assertFalse(self.monitor._health_error)
        self.assertEqual(self.reports[-1]['tcp'], '在线')
        self.sample(3)
        self.assertEqual(len(writes), 2)

    def test_partial_recovery_cancels_when_foreground_changes(self):
        original = self.tcp.request
        writes = []
        def partial(op, enabled=None, **kwargs):
            if op == 'setPlacement':
                writes.append(kwargs['placement'])
                self.tcp.verified = False
                self.hdc.focus = '20'
                raise WolResponseError(self.incomplete(kwargs['placement']))
            return original(op, enabled, **kwargs)
        self.tcp.request = partial
        self.sample(2)
        self.assertEqual(writes, ['restored'])
        self.assertIsNone(self.monitor.last_success)
        self.assertIsNone(self.monitor._candidate)

    def test_partial_recovery_does_not_override_another_external_target(self):
        original = self.tcp.request
        writes = []
        def partial(op, enabled=None, **kwargs):
            if op == 'setPlacement':
                writes.append(kwargs['placement'])
                # Another controller leaves the runtime request at offscreen.
                self.tcp.placement = 'offscreen'
                raise WolResponseError(self.incomplete(kwargs['placement']))
            return original(op, enabled, **kwargs)
        self.tcp.request = partial
        self.sample(2)
        self.assertEqual(writes, ['restored'])
        self.assertIsNone(self.monitor.last_success)
        self.assertTrue(any('外部控制目标已变化' in line for line in self.logs))

    def test_partial_recovery_detects_freeze_without_extra_write(self):
        original = self.tcp.request
        pending = []
        def partial(op, enabled=None, **kwargs):
            if op == 'setPlacement':
                pending.append(True)
                self.hdc.cgroup = '1:freezer:/Frozen'
                raise WolResponseError(self.incomplete(kwargs['placement']))
            if op == 'status' and pending:
                raise TimeoutError('TCP status 接收阶段超时')
            return original(op, enabled, **kwargs)
        self.tcp.request = partial
        self.sample(2)
        self.assertEqual(len(pending), 1)
        self.assertTrue(self.monitor._health_error)
        self.assertTrue(any('进程已被系统冻结' in line for line in self.logs))
        self.assertIsNone(self.monitor.last_success)

    def test_partial_recovery_respects_manual_close(self):
        original = self.tcp.request
        writes = []
        def partial(op, enabled=None, **kwargs):
            if op == 'setPlacement':
                writes.append(True)
                self.tcp.user_count = 0
                raise WolResponseError(self.incomplete(kwargs['placement']))
            return original(op, enabled, **kwargs)
        self.tcp.request = partial
        self.sample(2)
        self.assertEqual(len(writes), 1)
        self.assertEqual(self.tcp.user_count, 0)
        self.assertEqual(self.reports[-1]['tcp'], '在线')
        self.assertTrue(any('用户已关闭全部窗口' in line for line in self.logs))

    def test_real_phone_handle_167_delayed_geometry_rechecks_same_instances(self):
        from copy import deepcopy
        fixture = Path(__file__).parent / 'fixtures' / 'wol_incomplete_handle.json'
        failed = json.loads(fixture.read_text(encoding='utf-8'))
        self.assertFalse(validate_placement(failed)['placementVerified'])
        bad = next(i for i in failed['placementStatus']['observations'] if i.get('error'))
        self.assertEqual(bad['id'], 167)
        self.assertEqual(bad['rect'], bad['normalRect'])
        self.assertIs(bad['touchable'], False)
        settled = deepcopy(failed)
        settled.update(ok=True, op='status')
        settled.pop('error', None)
        settled.pop('errorCode', None)
        settled['placementStatus'].update(placementVerified=True, effectivePlacement='transparent', errors=[])
        for item in settled['placementStatus']['observations']:
            item.pop('error', None)
            item['rect'] = item['normalRect'].copy()
            item['placement'] = 'transparent'
        original = self.tcp.request
        writes = []
        def partial(op, enabled=None, **kwargs):
            if op == 'setPlacement':
                writes.append(kwargs['placement'])
                raise WolResponseError(failed)
            if op == 'status' and writes:
                return settled
            return original(op, enabled, **kwargs)
        self.hdc.focus = '20'
        self.tcp.placement = 'restored'
        self.tcp.request = partial
        self.sample(2)
        self.assertEqual(writes, ['offscreen'])
        self.assertEqual(self.monitor.last_success, 'BACKGROUND')
        self.assertEqual([i['id'] for i in settled['placementStatus']['observations']],
                         [i['id'] for i in failed['placementStatus']['observations']])

    def test_restore_offscreen_and_no_duplicate(self):
        self.sample(2)
        self.assertEqual(self.tcp.active, 3)
        self.sample(3)
        self.assertEqual([op for op, _ in self.tcp.requests].count('setPlacement'), 1)
        self.hdc.focus = '20'
        self.sample(2)
        self.assertEqual(self.tcp.active, 0)
        self.assertEqual([op for op, _ in self.tcp.requests].count('setPlacement'), 2)

    def test_known_opposite_state_uses_placement_without_changing_switches(self):
        self.hdc.focus = '20'
        self.sample(2)
        self.assertEqual(self.monitor._applied, 'BACKGROUND')
        self.hdc.focus = '10'
        self.sample(2)
        self.assertEqual(self.tcp.requests[-1], ('setPlacement', 'restored'))
        self.hdc.focus = '20'
        self.sample(2)
        self.assertEqual(self.tcp.requests[-1], ('setPlacement', 'offscreen'))
        self.assertEqual(self.tcp.user_count, 3)
        self.assertFalse(any(op == 'setAll' for op, _ in self.tcp.requests))

    def test_confirmed_transition_precedes_periodic_health_and_skips_status(self):
        self.hdc.focus = '20'
        self.sample(2)
        before = len(self.tcp.requests)
        original = self.tcp.request
        def request(op, enabled=None, **kwargs):
            if op in ('ping', 'status'):
                raise AssertionError('transition must not wait for diagnostic queries')
            return original(op, enabled, **kwargs)
        self.tcp.request = request
        self.monitor._last_health = 0
        self.hdc.focus = '10'
        self.sample(2)
        self.assertEqual(self.tcp.requests[before:], [('setPlacement', 'restored')])
        self.assertEqual(self.tcp.active, 3)

    def test_slow_stable_status_does_not_starve_control_at_one_second_interval(self):
        clock = [100.0]
        self.monitor.interval = 1
        original = self.tcp.request
        def slow_status(op, enabled=None, **kwargs):
            result = original(op, enabled, **kwargs)
            if op == 'status':
                clock[0] += 2.7
            return result
        self.tcp.request = slow_status
        with patch('douyin_monitor.time.monotonic', side_effect=lambda: clock[0]):
            self.sample(2)
        self.assertEqual(self.monitor.last_success, 'FOREGROUND')
        self.assertEqual(self.tcp.placement, 'restored')

    def test_full_focus_check_is_outside_lease_and_desktop_exit_still_moves(self):
        self.sample(2)
        original_run = self.hdc.run
        original_request = self.tcp.request
        inside_lease = []
        def run(*args, **kwargs):
            if inside_lease:
                self.assertIn('WindowManagerService', args[1])
            if args[0] == 'shell' and 'WindowManagerService' in args[1]:
                return ('WindowName DisplayId Pid WinId Type Mode\n'
                        'SCBDesktop8 0 104 50 2001 1\nFocus window: 50\n')
            return original_run(*args, **kwargs)
        def request(op, enabled=None, **kwargs):
            if op == 'setPlacement':
                inside_lease.append(True)
            try:
                return original_request(op, enabled, **kwargs)
            finally:
                inside_lease.clear()
        self.hdc.run = run
        self.hdc.foreground = False
        self.tcp.request = request
        self.sample(2)
        self.assertEqual(self.monitor.last_success, 'BACKGROUND')
        self.assertEqual(self.tcp.placement, 'offscreen')

    def test_same_process_different_focused_window_cancels_old_write(self):
        original = self.tcp.request
        run = self.hdc.run
        def request(op, enabled=None, **kwargs):
            if op == 'setPlacement':
                def changed_window(*args, **kw):
                    result = run(*args, **kw)
                    if args[0] == 'shell' and 'WindowManagerService' in args[1]:
                        result = result.replace('101 10 1', '101 11 1').replace('Focus window: 10', 'Focus window: 11')
                    return result
                self.hdc.run = changed_window
            return original(op, enabled, **kwargs)
        self.tcp.request = request
        self.sample(2)
        self.assertIsNone(self.monitor.last_success)
        self.assertEqual(self.tcp.placement, 'offscreen')

    def test_timeout_reports_frozen_immediately_without_second_ping(self):
        self.hdc.focus = '20'
        self.sample(2)
        self.hdc.cgroup = '1:freezer:/Frozen\n2:cpu:/background'
        original = self.tcp.request
        def timeout_write(op, enabled=None, **kwargs):
            if op == 'setPlacement':
                raise TimeoutError('TCP prepare 接收阶段超时')
            return original(op, enabled, **kwargs)
        self.tcp.request = timeout_write
        self.hdc.focus = '10'
        before = len(self.tcp.requests)
        self.sample(2)
        self.assertTrue(self.monitor._health_error)
        self.assertIsNone(self.monitor._applied)
        self.assertTrue(any('进程已被系统冻结' in line for line in self.logs))
        self.assertFalse(any('tcp 控制失败' in line for line in self.logs))
        self.sample(2)
        self.assertEqual(len(self.tcp.requests), before)

    def test_user_closes_all_between_transition_and_write_is_not_service_failure(self):
        self.hdc.focus = '20'
        self.sample(2)
        original = self.tcp.request
        def close_windows(op, enabled=None, **kwargs):
            if op == 'setPlacement':
                self.tcp.user_count = 0
                response = placement_response(kwargs['placement'], active=0)
                response.update(ok=False, op='setPlacement', errorCode='NO_ENABLED_WINDOWS')
                raise WolResponseError(response)
            return original(op, enabled, **kwargs)
        self.tcp.request = close_windows
        self.hdc.focus = '10'
        self.sample(2)
        self.assertEqual(self.tcp.user_count, 0)
        self.assertIsNone(self.monitor._applied)
        self.assertEqual(self.reports[-1]['tcp'], '在线')
        self.assertTrue(any('用户已关闭全部' in line for line in self.logs))

    def test_confirmation_log_does_not_claim_a_move_was_sent(self):
        self.tcp.placement = 'restored'
        self.sample(2)
        self.assertFalse(any(op == 'setPlacement' for op, _ in self.tcp.requests))
        self.assertTrue(any('状态确认（未发送控制指令）' in line for line in self.logs))

    def test_manual_return_to_wol_probes_and_clears_failure_backoff(self):
        self.sample(2)
        clock = [100.0]
        with patch('douyin_monitor.time.monotonic', side_effect=lambda: clock[0]):
            self.monitor._health_error = True
            self.monitor._last_health = 100
            self.monitor._retry_at = 110
            self.monitor._applied = None
            self.hdc.focus = '30'
            before = len(self.tcp.requests)
            self.sample(2)
        self.assertTrue(any(op == 'ping' for op, _ in self.tcp.requests[before:]))
        self.assertEqual(self.monitor._retry_at, 0)
        self.assertEqual(self.monitor.last_success, 'BACKGROUND')

    def test_failed_placement_does_not_claim_success_and_can_retry(self):
        self.hdc.focus = '20'
        self.sample(2)
        self.tcp.available = False
        self.hdc.focus = '10'
        self.sample(2)
        self.assertEqual(self.monitor.last_success, 'BACKGROUND')
        self.assertIsNone(self.monitor._applied)
        self.assertTrue(any('控制失败' in msg for msg in self.logs))
        self.tcp.available = True
        self.monitor._retry_at = 0
        self.sample()
        self.assertEqual(self.monitor.last_success, 'FOREGROUND')
        self.assertEqual(self.tcp.active, 3)

    def test_frozen_process_reported_once_and_recovery_resyncs(self):
        self.hdc.cgroup = '1:freezer:/Frozen\n2:cpu:/background'
        original = self.tcp.request
        def request(op, enabled=None, **kwargs):
            if not self.tcp.available:
                self.tcp.requests.append((op, enabled))
                raise TimeoutError('TCP ping 接收阶段超时')
            return original(op, enabled, **kwargs)
        self.tcp.request = request
        self.tcp.available = False
        self.sample(2)
        self.monitor._last_health = 0
        self.sample(2)
        self.assertEqual(sum('进程已被系统冻结' in msg for msg in self.logs), 1)
        self.assertFalse(any('控制失败' in msg for msg in self.logs))
        self.tcp.available = True
        self.monitor._last_health = 0
        self.sample()
        self.assertEqual(self.tcp.active, 3)
        self.assertEqual(self.monitor.last_success, 'FOREGROUND')

    def test_slow_health_recovery_discards_old_focus(self):
        clock = [100.0]
        with patch('douyin_monitor.time.monotonic', side_effect=lambda: clock[0]):
            self.sample()  # First foreground observation.
            original = self.tcp.request
            def slow_request(op, enabled=None, **kwargs):
                result = original(op, enabled, **kwargs)
                if op == 'ping':
                    clock[0] += 4.5
                    self.hdc.focus = '30'  # WOL took focus while the request waited.
                return result
            self.tcp.request = slow_request
            self.monitor._last_health = 0
            self.sample()
            self.assertFalse(any(op == 'setPlacement' for op, _ in self.tcp.requests))
            self.assertEqual(self.monitor._candidate, State.BACKGROUND)
            self.assertEqual(self.monitor._count, 1)
            self.sample(2)
            self.assertEqual(self.monitor.last_success, 'BACKGROUND')
            self.assertEqual(self.tcp.active, 0)

    def test_slow_status_never_acts_on_old_focus(self):
        clock = [100.0]
        with patch('douyin_monitor.time.monotonic', side_effect=lambda: clock[0]):
            self.sample()
            original = self.tcp.request
            def slow_request(op, enabled=None, **kwargs):
                result = original(op, enabled, **kwargs)
                if op == 'status':
                    clock[0] += 4.5
                    self.hdc.focus = '30'
                return result
            self.tcp.request = slow_request
            self.sample()
            self.assertFalse(any(op == 'setPlacement' for op, _ in self.tcp.requests))
            self.assertIsNone(self.monitor._candidate)

    def test_timeout_then_old_target_is_reconciled(self):
        self.hdc.focus = '20'
        self.sample(2)
        self.tcp.available = False
        self.hdc.focus = '10'
        self.sample(2)
        self.assertIsNone(self.monitor._applied)
        # A timed-out enable can complete after the foreground has changed.
        self.tcp.available = True
        self.tcp.active = 3
        self.monitor._retry_at = 0
        self.hdc.focus = '20'
        self.sample(2)
        self.assertEqual(self.tcp.active, 0)
        self.assertEqual(self.tcp.requests[-1], ('setPlacement', 'offscreen'))

    def test_transient_popup_does_not_close(self):
        self.sample(2)
        self.hdc.focus = '40'
        self.sample(3)
        self.assertEqual(self.tcp.active, 3)
        self.hdc.focus = '10'
        self.sample(2)
        self.assertEqual([op for op, _ in self.tcp.requests].count('setPlacement'), 1)

    def test_disconnected_and_reconnected_reconciles(self):
        self.sample(2)
        self.hdc.connected = False
        self.sample(2)
        self.assertTrue(any(r.get('state') == State.DISCONNECTED.value for r in self.reports))
        self.hdc.connected = True
        self.tcp.active = 0
        self.sample(2)
        self.assertEqual(self.tcp.active, 3)
        self.assertEqual([op for op, _ in self.tcp.requests].count('setPlacement'), 2)

    def test_tcp_not_running_does_not_fallback(self):
        self.tcp.available = False
        self.sample(2)
        self.assertIsNone(self.monitor.last_success)
        self.assertFalse(any('aa start' in ' '.join(cmd) for cmd in self.hdc.commands))
        self.assertTrue(any('健康检查失败' in msg for msg in self.logs))

    def test_failed_health_check_keeps_probe_backoff(self):
        self.tcp.available = False
        self.sample(2)
        self.assertEqual([op for op, _ in self.tcp.requests].count('ping'), 1)
        self.monitor._retry_at = 0
        self.sample(2)
        self.assertEqual([op for op, _ in self.tcp.requests].count('ping'), 1)

    def test_port_forward_failure(self):
        self.hdc.forward_error = True
        self.sample(2)
        self.assertEqual(self.tcp.requests, [])
        self.assertIsNone(self.monitor.last_success)

    def test_partial_windows_reconciled(self):
        self.tcp.active = 2
        self.hdc.focus = '20'
        self.sample(2)
        self.assertEqual(self.tcp.active, 0)
        self.assertEqual(self.tcp.requests[-1], ('setPlacement', 'offscreen'))

    def test_health_preserves_manually_disabled_windows(self):
        self.sample(2)
        self.tcp.user_count = 1
        self.monitor._last_health = 0
        self.sample()
        self.assertEqual(self.tcp.user_count, 1)
        self.assertEqual(self.tcp.active, 1)
        self.assertEqual([op for op, _ in self.tcp.requests].count('setPlacement'), 1)

    def test_service_restart_revalidates_and_restores(self):
        self.sample(2)
        self.tcp.available = False
        self.monitor._last_health = 0
        self.sample()
        self.assertIsNone(self.monitor._applied)
        self.tcp.available = True
        self.tcp.active = 0
        self.monitor._last_health = 0
        self.monitor._retry_at = 0
        self.sample()
        self.assertEqual(self.tcp.active, 3)

    def test_saved_legacy_mode_is_migrated_to_tcp(self):
        self.monitor.path.write_text(json.dumps({'mode': 'aa', 'interval': 1}), encoding='utf-8')
        self.monitor = DouyinMonitor(self.monitor.path, self.logs.append, report=self.reports.append,
                                     hdc_factory=lambda *_: self.hdc, tcp_factory=lambda *_: self.tcp)
        self.assertEqual(self.monitor.interval, 1)
        self.sample(2)
        self.assertFalse(any('aa start' in ' '.join(cmd) for cmd in self.hdc.commands))
        self.assertEqual(json.loads(self.monitor.path.read_text(encoding='utf-8'))['mode'], 'tcp')
        self.assertEqual(self.monitor.last_success, State.FOREGROUND.value)

    def test_stop_cleans_resources(self):
        self.monitor.start()
        self.monitor.stop()
        self.assertFalse(self.monitor.running)
        self.assertTrue(self.hdc.closed)
        self.assertTrue(self.tcp.closed)

    def test_old_v2_capabilities_never_fall_back_to_toggles(self):
        self.tcp.capabilities = []
        self.sample(3)
        self.assertEqual(self.tcp.requests, [('ping', None)])
        self.assertIsNone(self.monitor.last_success)
        self.assertFalse(any('aa start' in ' '.join(cmd) for cmd in self.hdc.commands))
        self.assertTrue(any('升级手机端' in msg for msg in self.logs))

    def test_zero_enabled_never_opens_windows(self):
        self.tcp.user_count = 0
        self.sample(3)
        self.assertEqual(self.tcp.user_count, 0)
        self.assertFalse(any(op in ('setAll', 'setPlacement') for op, _ in self.tcp.requests))
        self.assertIsNone(self.monitor.last_success)
        self.assertTrue(any('手动开启' in str(row) for row in self.reports))

    def test_landscape_restore_is_reported_as_waiting(self):
        self.tcp.landscape = True
        self.sample(2)
        self.assertEqual(self.tcp.placement, 'restored')
        self.assertEqual(self.tcp.active, 0)
        self.assertEqual(self.monitor.last_success, 'FOREGROUND')
        self.assertTrue(any(row.get('placement') == '等待竖屏恢复' for row in self.reports))
        self.sample(2)
        self.assertEqual([op for op, _ in self.tcp.requests].count('setPlacement'), 1)

    def test_shake_restore_reports_suppression_without_repeated_writes(self):
        self.tcp.shake = True
        self.sample(2)
        self.assertEqual(self.tcp.placement, 'restored')
        self.assertTrue(any(row.get('placement') == '外部隐藏已解除，摇动隐藏仍生效'
                            for row in self.reports))
        self.assertFalse(any('已恢复原位' in str(row) for row in self.reports))
        self.sample(2)
        self.assertEqual([op for op, _ in self.tcp.requests].count('setPlacement'), 1)

    def test_focus_changed_at_write_gate_cancels_old_restore(self):
        original = self.tcp.request
        def request(op, enabled=None, **kwargs):
            if op == 'setPlacement':
                self.hdc.focus = '20'
            return original(op, enabled, **kwargs)
        self.tcp.request = request
        self.sample(2)
        self.assertEqual(self.tcp.placement, 'offscreen')
        self.assertIsNone(self.monitor.last_success)
        self.assertIsNone(self.monitor._candidate)

    def test_stop_restores_without_enabling_or_destroying(self):
        self.hdc.focus = '20'
        self.sample(2)
        self.monitor._restore_on_stop()
        self.assertEqual(self.tcp.requests[-1], ('setPlacement', 'restored'))
        self.assertEqual(self.tcp.user_count, 3)
        self.assertIsNone(self.monitor._restore_device)
        self.assertFalse(any(op == 'setAll' for op, _ in self.tcp.requests))

    def test_stop_disconnected_never_restores_another_device(self):
        self.hdc.focus = '20'
        self.sample(2)
        self.hdc.connected = False
        before = len(self.tcp.requests)
        self.monitor._restore_on_stop()
        self.assertEqual(len(self.tcp.requests), before)
        self.assertTrue(any('恢复未确认' in msg and '手机 WOL' in msg for msg in self.logs))

    def test_stop_failure_does_not_claim_restore_success(self):
        self.hdc.focus = '20'
        self.sample(2)
        self.tcp.available = False
        self.monitor._restore_on_stop()
        self.assertEqual(self.tcp.placement, 'offscreen')
        self.assertEqual(self.reports[-1]['last_result'].split('：')[0], '停止后恢复未确认')

    def test_worker_stop_restores_before_releasing_ownership(self):
        moved = threading.Event()
        original = self.tcp.request
        self.tcp.placement = 'restored'
        self.hdc.focus = '20'
        self.monitor.interval = 1
        def request(op, enabled=None, **kwargs):
            result = original(op, enabled, **kwargs)
            if op == 'setPlacement' and kwargs['placement'] == 'offscreen':
                moved.set()
            return result
        self.tcp.request = request
        self.monitor.start()
        try:
            self.assertTrue(moved.wait(3), self.logs)
            with self.assertRaises(RuntimeError):
                WolControlLock(self.monitor.path.parent).acquire()
        finally:
            self.monitor.stop()
        self.assertFalse(self.monitor.running)
        self.assertEqual(self.tcp.placement, 'restored')
        with WolControlLock(self.monitor.path.parent):
            pass

    def test_running_configuration_allows_interval_but_requires_stop_to_switch_devices(self):
        from unittest.mock import PropertyMock
        with patch.object(DouyinMonitor, 'running', new_callable=PropertyMock, return_value=True):
            self.monitor.configure(interval=3)
            with self.assertRaisesRegex(ValueError, '先停止监听'):
                self.monitor.configure(target='another-device')
        self.assertEqual(self.monitor.interval, 3)


class PlacementProtocolTests(unittest.TestCase):
    def exchange(self, responses, work, fragmented=False):
        listener = socket.socket()
        listener.bind(('127.0.0.1', 0))
        listener.listen(8)
        listener.settimeout(2)
        port = listener.getsockname()[1]
        self.seen, errors = [], []
        def server():
            try:
                with listener:
                    for response in responses:
                        conn, _ = listener.accept()
                        with conn:
                            conn.settimeout(2)
                            data = b''
                            while b'\n' not in data:
                                part = conn.recv(4096)
                                if not part:
                                    raise AssertionError('client closed before request')
                                data += part
                            self.seen.append(json.loads(data))
                            frame = (json.dumps(response) + '\n').encode('utf-8')
                            if fragmented:
                                for start in range(0, len(frame), 127):
                                    conn.sendall(frame[start:start+127])
                            else:
                                conn.sendall(frame)
            except Exception as exc:
                errors.append(exc)
        thread = threading.Thread(target=server, daemon=True)
        thread.start()
        try:
            return work(WolTcp(threading.Event(), port, timeout=2))
        finally:
            thread.join(timeout=3)
            self.assertFalse(thread.is_alive())
            self.assertFalse(errors, errors)

    @staticmethod
    def ping(capabilities=None):
        return dict(ok=True, op='ping', protocol=2,
                    capabilities=['setPlacement-v2', 'transparent-hide-v1'] if capabilities is None else capabilities)

    @staticmethod
    def lease():
        return dict(ok=True, op='prepare', protocol=2, lease='opaque-lease')

    def test_real_socket_lease_placement_and_large_fragmented_evidence(self):
        response = placement_response('restored', 40, 40)
        response['op'] = 'setPlacement'
        result = self.exchange([self.ping(), self.lease(), response],
                               lambda tcp: tcp.request('setPlacement', placement='restored'), fragmented=True)
        self.assertTrue(placement_matches(result, 'restored'))
        self.assertEqual(self.seen, [dict(op='ping'), dict(op='prepare', validForMs=1800),
                                   dict(op='setPlacement', placement='restored', lease='opaque-lease')])

    def test_star_hide_restore_uses_transparent_protocol_and_fresh_leases(self):
        import app
        hidden = dict(placement_response('offscreen', active=2), op='setPlacement')
        restored = dict(placement_response('restored', active=2), op='setPlacement')
        responses = [self.ping(), placement_response('restored', active=2),
                     dict(self.lease(), lease='hide-lease'), hidden,
                     self.ping(), placement_response('offscreen', active=2),
                     dict(self.lease(), lease='restore-lease'), restored]
        def work(tcp):
            with tempfile.TemporaryDirectory() as folder, \
                 patch.object(app, 'DATA', Path(folder)), \
                 patch.object(app, 'HdcClient', side_effect=lambda *args: FakeHdc()), \
                 patch('wol_notifications._require_loopback'), \
                 patch.object(app, 'WolTcp', return_value=tcp):
                device = app.Device('hdc.exe', 'ocr.exe')
                device.device = 'device1'
                with patch.object(device, 'command') as command:
                    hidden_label = device.set_overlay_visibility(False)
                    restored_label = device.set_overlay_visibility(True)
                command.assert_not_called()
                return hidden_label, restored_label
        self.assertEqual(self.exchange(responses, work, fragmented=True),
                         ('已临时隐藏（透明且不可触）', '已恢复原位'))
        self.assertEqual([item['op'] for item in self.seen],
                         ['ping', 'status', 'prepare', 'setPlacement'] * 2)
        self.assertEqual([item['lease'] for item in self.seen if item['op'] == 'setPlacement'],
                         ['hide-lease', 'restore-lease'])

    def test_partial_repair_over_real_tcp_uses_a_new_single_use_lease(self):
        failed = placement_response('restored', verified=False)
        failed.update(ok=False, op='setPlacement', errorCode='PLACEMENT_INCOMPLETE', error='delayed handle')
        failed['placementStatus']['errors'] = ['handle:window-2: delayed position']
        failed['placementStatus']['observations'][-1]['error'] = 'delayed position'
        still_partial = dict(failed, ok=True, op='status')
        success = placement_response('restored')
        success['op'] = 'setPlacement'
        responses = [self.ping(), placement_response(), placement_response(),
                     dict(self.lease(), lease='first-lease'), failed, still_partial,
                     dict(self.lease(), lease='repair-lease'), success]
        def exercise(tcp):
            with tempfile.TemporaryDirectory() as folder:
                monitor = DouyinMonitor(Path(folder) / 'monitor.json', lambda _: None,
                                        hdc_factory=lambda p, s: FakeHdc(), tcp_factory=lambda s: tcp)
                monitor.step()
                monitor.step()
                self.assertEqual(monitor.last_success, 'FOREGROUND')
                monitor.stop()
        self.exchange(responses, exercise, fragmented=True)
        writes = [r for r in self.seen if r['op'] == 'setPlacement']
        self.assertEqual([r['lease'] for r in writes], ['first-lease', 'repair-lease'])
        self.assertFalse(any(r['op'] == 'setAll' for r in self.seen))

    def test_missing_capability_refuses_before_prepare(self):
        with self.assertRaisesRegex(RuntimeError, '升级手机端'):
            self.exchange([self.ping(['setPlacement-v1'])],
                          lambda tcp: tcp.request('setPlacement', placement='offscreen'))
        self.assertEqual(self.seen, [dict(op='ping')])

    def test_each_required_v2_capability_is_checked_before_prepare(self):
        for capabilities in ([], ['setPlacement-v1', 'windowRect-v1'],
                             ['setPlacement-v2'], ['transparent-hide-v1']):
            with self.subTest(capabilities=capabilities):
                with self.assertRaisesRegex(RuntimeError, '版本不兼容'):
                    self.exchange([self.ping(capabilities)],
                                  lambda tcp: tcp.request('setPlacement', placement='offscreen'))
                self.assertEqual(self.seen, [dict(op='ping')])

    def test_portrait_hide_is_transparent_at_normal_coordinates(self):
        response = placement_response('offscreen')
        response['op'] = 'setPlacement'
        result = self.exchange([self.ping(), self.lease(), response],
                               lambda tcp: tcp.request('setPlacement', placement='offscreen'))
        self.assertTrue(placement_matches(result, 'offscreen'))
        self.assertEqual(placement_label(result), '已临时隐藏（透明且不可触）')
        self.assertEqual(result['placementStatus']['observations'][0]['rect'],
                         result['placementStatus']['observations'][0]['normalRect'])

    def test_restore_with_shake_or_landscape_never_claims_visible(self):
        for landscape, shake, expected in ((False, True, 'transparent'),
                                           (True, False, 'offscreen'),
                                           (True, True, 'offscreen')):
            with self.subTest(landscape=landscape, shake=shake):
                response = placement_response('restored', landscape=landscape, shake=shake)
                response['op'] = 'setPlacement'
                result = self.exchange([self.ping(), self.lease(), response],
                                       lambda tcp: tcp.request('setPlacement', placement='restored'))
                self.assertTrue(placement_matches(result, 'restored'))
                self.assertEqual(result['placementStatus']['effectivePlacement'], expected)
                self.assertNotIn('已恢复', placement_label(result))

    def test_contradictory_or_unverified_hide_is_rejected(self):
        for change in ('old_offscreen', 'missing_external', 'touchable', 'unverified', 'observation'):
            with self.subTest(change=change):
                response = placement_response('offscreen')
                status = response['placementStatus']
                if change == 'old_offscreen': status['effectivePlacement'] = 'offscreen'
                elif change == 'missing_external': status['suppressionReasons'] = []
                elif change == 'touchable': status['observations'][0]['touchable'] = True
                elif change == 'unverified': status['placementVerified'] = False
                else: status['observations'][0]['placement'] = 'offscreen'
                if change == 'unverified':
                    self.assertFalse(placement_matches(response, 'offscreen'))
                    self.assertNotIn('已临时隐藏', placement_label(response))
                else:
                    with self.assertRaises(ValueError): validate_placement(response)

    def test_landscape_external_hide_remains_offscreen(self):
        response = placement_response('offscreen', landscape=True)
        self.assertTrue(placement_matches(response, 'offscreen'))
        self.assertEqual(response['placementStatus']['effectivePlacement'], 'offscreen')
        self.assertIn('横屏', placement_label(response))

    def test_new_focus_cancels_after_prepare_before_write(self):
        def cancel():
            raise InterruptedError('new focus')
        with self.assertRaises(InterruptedError):
            self.exchange([self.ping(), self.lease()],
                          lambda tcp: tcp.request('setPlacement', placement='restored', before_write=cancel))
        self.assertEqual([r['op'] for r in self.seen], ['ping', 'prepare'])

    def test_expired_local_lease_budget_never_sends_the_write(self):
        clock = [100.0]
        tcp = WolTcp(threading.Event(), timeout=2)
        tcp._placement_capable = True
        def prepare(*args, **kwargs):
            clock[0] += 0.4
            return self.lease()
        def slow_focus():
            clock[0] += 1.5
        with patch('douyin_monitor.time.monotonic', side_effect=lambda: clock[0]), \
                patch.object(tcp, '_request_once', side_effect=prepare) as exchange:
            with self.assertRaisesRegex(InterruptedError, '超过有效期'):
                tcp.request('setPlacement', placement='restored', before_write=slow_focus)
        self.assertEqual([call.args[0] for call in exchange.call_args_list], ['prepare'])

    def test_expired_lease_response_is_not_retried_or_replayed(self):
        rejected = dict(ok=False, op='setPlacement', errorCode='COMMAND_INVALID', error='expired')
        with self.assertRaises(WolResponseError) as caught:
            self.exchange([self.ping(), self.lease(), rejected],
                          lambda tcp: tcp.request('setPlacement', placement='restored'))
        self.assertEqual(caught.exception.response['errorCode'], 'COMMAND_INVALID')
        self.assertEqual(len(self.seen), 3)

    def test_partial_success_flag_is_rejected(self):
        response = placement_response('restored', verified=False)
        response['op'] = 'setPlacement'
        with self.assertRaises(ValueError):
            self.exchange([self.ping(), self.lease(), response],
                          lambda tcp: tcp.request('setPlacement', placement='restored'))

    def test_landscape_effective_target_is_accepted(self):
        response = placement_response('restored', landscape=True)
        response['op'] = 'setPlacement'
        result = self.exchange([self.ping(), self.lease(), response],
                               lambda tcp: tcp.request('setPlacement', placement='restored'))
        self.assertEqual(result['placementStatus']['effectivePlacement'], 'offscreen')

    def test_false_matrix_or_input_evidence_is_rejected(self):
        for change in ('rect', 'touchable', 'id', 'liveMaskCount'):
            with self.subTest(change=change):
                result = placement_response('restored' if change == 'rect' else 'offscreen')
                status = result['placementStatus']
                if change == 'liveMaskCount':
                    status[change] = 2
                elif change == 'rect':
                    status['observations'][0]['rect']['left'] += 1
                elif change == 'id':
                    status['observations'][1]['id'] = status['observations'][0]['id']
                else:
                    status['observations'][0]['touchable'] = True
                with self.assertRaises(ValueError):
                    validate_placement(result)

    def test_visible_settings_panel_does_not_block_a_status_query(self):
        result = placement_response('restored')
        panel = dict(ownerId='settings-panel', kind='panel', id=500,
                     rect=dict(left=20, top=20, width=200, height=400),
                     normalRect=dict(left=20, top=20, width=200, height=400),
                     placement='restored', showing=True, focusable=True, touchable=True)
        result['placementStatus']['observations'].append(panel)
        self.assertTrue(placement_matches(result, 'restored'))


class WolOwnershipTests(unittest.TestCase):
    def test_other_process_cannot_toggle_until_monitor_releases(self):
        import subprocess
        code = ('from wol_control import WolControlLock\nimport sys\n'
                'try:\n lock=WolControlLock(sys.argv[1]).acquire()\n'
                'except RuntimeError:\n print("busy")\n'
                'else:\n print("acquired"); lock.close()\n')
        with tempfile.TemporaryDirectory() as folder:
            with WolControlLock(folder):
                busy = subprocess.run([sys.executable, '-c', code, folder], capture_output=True, text=True, timeout=5)
                self.assertEqual(busy.returncode, 0, busy.stderr)
                self.assertEqual(busy.stdout.strip(), 'busy')
            free = subprocess.run([sys.executable, '-c', code, folder], capture_output=True, text=True, timeout=5)
            self.assertEqual(free.returncode, 0, free.stderr)
            self.assertEqual(free.stdout.strip(), 'acquired')


class TcpProtocolTests(unittest.TestCase):
    def test_connect_timeout_identifies_phase(self):
        class FakeSocket:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def settimeout(self, value): pass
            def connect(self, address): raise TimeoutError('timed out')

        with patch('douyin_monitor.socket.socket', return_value=FakeSocket()):
            with self.assertRaisesRegex(TimeoutError, 'TCP ping 连接阶段超时'):
                WolTcp(threading.Event(), timeout=0.1).request('ping')

    def test_send_failure_identifies_phase(self):
        class FakeSocket:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def settimeout(self, value): pass
            def connect(self, address): pass
            def sendall(self, data): raise BrokenPipeError('closed')

        with patch('douyin_monitor.socket.socket', return_value=FakeSocket()):
            with self.assertRaisesRegex(ConnectionError, 'TCP prepare 发送阶段失败'):
                WolTcp(threading.Event()).request('setAll', True)

    def test_recv_timeout_identifies_background_unresponsive_server(self):
        listener = socket.socket()
        listener.bind(('127.0.0.1', 0)); listener.listen(1)
        port = listener.getsockname()[1]
        seen = threading.Event()
        def server():
            with listener:
                conn, _ = listener.accept()
                with conn:
                    if conn.recv(1024).endswith(b'\n'):
                        seen.set()
                    conn.recv(1024)  # WOL is deliberately not sending a reply.
        thread = threading.Thread(target=server, daemon=True)
        thread.start()
        with self.assertRaisesRegex(TimeoutError, 'TCP status 接收阶段超时') as captured:
            WolTcp(threading.Event(), port, timeout=0.2).request('status')
        self.assertIn('WOL 切入后台', str(captured.exception))
        self.assertTrue(seen.wait(2))
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())

    def test_one_request_per_connection_and_newline(self):
        listener = socket.socket()
        listener.bind(('127.0.0.1', 0)); listener.listen(5)
        port = listener.getsockname()[1]
        seen = []
        def server():
            for _ in range(5):
                conn, _ = listener.accept()
                with conn:
                    data = b''
                    while not data.endswith(b'\n'): data += conn.recv(1000)
                    req = json.loads(data.decode('ascii'))
                    seen.append(req)
                    active = 3 if req.get('enabled') else 0
                    response = {'ok': True, 'op': req['op']}
                    if req['op'] == 'ping':
                        response.update(protocol=2)
                    elif req['op'] == 'prepare':
                        response.update(protocol=2, lease=f'lease-{len(seen)}')
                    elif req['op'] != 'ping':
                        response.update(enabled=active == 3, windowCount=3, enabledCount=active)
                    conn.sendall((json.dumps(response) + '\n').encode('ascii'))
            listener.close()
        thread = threading.Thread(target=server, daemon=True)
        thread.start()
        tcp = WolTcp(threading.Event(), port, timeout=2)
        self.assertTrue(tcp.request('ping')['ok'])
        self.assertEqual(tcp.request('setAll', True)['enabledCount'], 3)
        self.assertEqual(tcp.request('setAll', False)['enabledCount'], 0)
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(seen, [{'op': 'ping'}, {'op': 'prepare', 'validForMs': 1800},
                                 {'op': 'setAll', 'enabled': True, 'lease': 'lease-2'},
                                 {'op': 'prepare', 'validForMs': 1800},
                                 {'op': 'setAll', 'enabled': False, 'lease': 'lease-4'}])

    def test_old_server_never_receives_unsafe_setall(self):
        listener = socket.socket()
        listener.bind(('127.0.0.1', 0)); listener.listen(2)
        port = listener.getsockname()[1]
        requests = []
        def server():
            with listener:
                conn, _ = listener.accept()
                with conn:
                    requests.append(json.loads(conn.recv(1024)))
                    conn.sendall(b'{"ok":true,"op":"prepare"}\n')
                listener.settimeout(0.3)
                try:
                    unexpected, _ = listener.accept()
                    with unexpected:
                        requests.append(json.loads(unexpected.recv(1024)))
                except TimeoutError:
                    pass
        thread = threading.Thread(target=server, daemon=True)
        thread.start()
        with self.assertRaisesRegex(RuntimeError, '升级手机端 WOL'):
            WolTcp(threading.Event(), port, timeout=1).request('setAll', True)
        thread.join(timeout=2)
        self.assertEqual([item['op'] for item in requests], ['prepare'])

    def test_failure_response_is_rejected(self):
        # Response validator must reject TCP success with application-level failure.
        listener = socket.socket()
        listener.bind(('127.0.0.1', 0)); listener.listen(1)
        port = listener.getsockname()[1]
        def server():
            conn, _ = listener.accept()
            with conn:
                conn.recv(1000)
                conn.sendall(b'{"ok":false,"op":"ping"}\n')
            listener.close()
        thread = threading.Thread(target=server, daemon=True); thread.start()
        with self.assertRaises(RuntimeError): WolTcp(threading.Event(), port, 2).request('ping')
        thread.join(timeout=2)

    def test_stop_interrupts_stalled_tcp_response(self):
        listener = socket.socket()
        listener.bind(('127.0.0.1', 0)); listener.listen(1)
        port = listener.getsockname()[1]
        connected, release, stopped = threading.Event(), threading.Event(), threading.Event()
        failures = []

        def server():
            with listener:
                conn, _ = listener.accept()
                with conn:
                    connected.set()
                    release.wait(3)

        server_thread = threading.Thread(target=server, daemon=True)
        server_thread.start()
        client = WolTcp(stopped, port, timeout=35)

        def request():
            try:
                client.request('ping')
            except (OSError, ConnectionError, InterruptedError):
                failures.append('interrupted')

        client_thread = threading.Thread(target=request, daemon=True)
        client_thread.start()
        try:
            self.assertTrue(connected.wait(2), '测试 TCP 连接未建立')
            stopped.set()
            client.close()
            client_thread.join(timeout=2)
            self.assertFalse(client_thread.is_alive(), '停止后仍阻塞等待 TCP 响应')
            self.assertEqual(failures, ['interrupted'])
        finally:
            release.set()
            server_thread.join(timeout=2)


class HdcForwardTests(unittest.TestCase):
    def test_port_bind_failure_with_bracketed_prefix_and_success_exit_is_reported(self):
        client = HdcClient(sys.executable, threading.Event())
        with patch('douyin_monitor.subprocess.Popen') as popen:
            process = popen.return_value
            process.returncode = 0
            process.communicate.return_value = (b'[Fail]TCP Port listen failed at 28766', b'')
            with self.assertRaisesRegex(RuntimeError, 'TCP Port listen failed at 28766'):
                client.run('fport', 'tcp:28766', 'tcp:18766', target='device1')

    def test_forward_does_not_replace_a_mapping_to_another_device_or_destination(self):
        client = HdcClient(sys.executable, threading.Event())
        for entry in ('device2 tcp:28766 tcp:18766 [Forward]',
                      'device1 tcp:28766 tcp:12345 [Forward]'):
            with self.subTest(entry=entry), patch.object(client, 'run', return_value=entry) as run:
                with self.assertRaisesRegex(RuntimeError, '本地 28766 端口已被其他 HDC 转发占用'):
                    client.forward('device1', local_port=28766)
                run.assert_called_once_with('fport', 'ls', target='device1', timeout=12)


class ProcessCleanupTests(unittest.TestCase):
    def test_stop_kills_live_subprocess(self):
        stop = threading.Event()
        client = HdcClient(sys.executable, stop)
        errors = []
        def run():
            try:
                client.run('-c', 'import time; time.sleep(10)', timeout=11)
            except (RuntimeError, InterruptedError):
                return
            except Exception as exc:
                errors.append(exc)
        thread = threading.Thread(target=run)
        thread.start()
        time.sleep(0.2)
        stop.set()
        client.close()
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive(), '子进程未在 stop 后退出')
        self.assertFalse(errors)


if __name__ == '__main__': unittest.main()
