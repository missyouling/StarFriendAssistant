"""Windows HDC foreground monitor and WOL local TCP / aa start controller.

No Tk or ArkTS dependencies: a single worker owns every HDC and TCP operation.
"""
from __future__ import annotations

import json
import re
import shutil
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from wol_control import WolControlLock


DOUYIN = 'com.ss.hm.ugc.aweme'
WOL = 'com.weiv.wol'
PORT = 18766
NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def require_placement_capabilities(response):
    capabilities = response.get('capabilities')
    if (response.get('protocol') != 2 or not isinstance(capabilities, list)
            or not {'setPlacement-v2', 'transparent-hide-v1'}.issubset(
                {item for item in capabilities if isinstance(item, str)})):
        raise RuntimeError('手机端 WOL 版本不兼容：需要 setPlacement-v2 和 transparent-hide-v1，请升级手机端 WOL')


class WolResponseError(RuntimeError):
    def __init__(self, response):
        self.response = response
        super().__init__(f'WOL TCP 响应失败：{response.get("errorCode", "")} {response.get("error", response)}')


def validate_placement(response):
    """Validate real-window evidence, independently of the user's enabled flags."""
    total, active = response.get('windowCount'), response.get('enabledCount')
    if (type(total) is not int or type(active) is not int or not 0 <= active <= total
            or type(response.get('enabled')) is not bool
            or (total > 0 and response['enabled'] != (active == total))):
        raise ValueError('WOL 窗口配置计数无效')
    status = response.get('placementStatus')
    if not isinstance(status, dict):
        raise ValueError('WOL 缺少 placementStatus，请升级手机端 WOL')
    if (status.get('requestedPlacement') not in ('offscreen', 'restored')
            or status.get('effectivePlacement') not in ('offscreen', 'transparent', 'restored', 'partial', 'noEnabledWindows')
            or type(status.get('placementVerified')) is not bool
            or not isinstance(status.get('observations'), list)
            or not isinstance(status.get('errors'), list)
            or not isinstance(status.get('suppressionReasons'), list)
            or any(reason not in ('external', 'landscape', 'shake') for reason in status['suppressionReasons'])):
        raise ValueError('WOL 控制状态字段无效')
    counts = ('liveMaskCount', 'liveHandleCount', 'expectedHandleCount')
    if any(type(status.get(k)) is not int or status[k] < 0 for k in counts):
        raise ValueError('WOL 实例计数无效')
    if status['expectedHandleCount'] > active:
        raise ValueError('WOL 把手配置计数无效')
    if any(not isinstance(item, dict) or item.get('kind') not in ('mask', 'handle', 'panel')
           or not isinstance(item.get('ownerId'), str) for item in status['observations']):
        raise ValueError('WOL 窗口观察记录无效')
    if status['placementVerified']:
        effective = status['effectivePlacement']
        reasons = status['suppressionReasons']
        if (active == 0 or status['errors'] or status['liveMaskCount'] != active
                or status['liveHandleCount'] != status['expectedHandleCount']
                or effective != ('offscreen' if 'landscape' in reasons else
                                 'transparent' if reasons else 'restored')
                or ('external' in reasons) != (status['requestedPlacement'] == 'offscreen')):
            raise ValueError('WOL 验证标志与实际窗口状态不一致')
        seen_ids, owners, found = set(), set(), {'mask': 0, 'handle': 0}
        for item in status['observations']:
            if not isinstance(item, dict) or item.get('kind') not in ('mask', 'handle', 'panel'):
                raise ValueError('WOL 窗口观察记录无效')
            kind, ident = item['kind'], item.get('id')
            owner = (item.get('ownerId'), kind)
            rect = item.get('rect')
            if (type(ident) is not int or ident in seen_ids or not isinstance(item.get('ownerId'), str)
                    or owner in owners or not isinstance(rect, dict)
                    or any(type(rect.get(k)) is not int for k in ('left', 'top', 'width', 'height'))
                    or rect['width'] <= 0 or rect['height'] <= 0
                    or type(item.get('focusable')) is not bool
                    or type(item.get('touchable')) is not bool):
                raise ValueError('WOL 实际窗口矩形或标识无效')
            seen_ids.add(ident)
            owners.add(owner)
            # A user may have opened the settings panel before a status query.
            # WOL allows it to be focusable while restored; placement writes
            # themselves dismiss it without changing the user's mask settings.
            expected = item.get('placement') if kind == 'panel' and effective == 'restored' else effective
            if (expected not in ('offscreen', 'transparent', 'restored') or item.get('placement') != expected
                    or item.get('showing') is not True
                    or (expected in ('offscreen', 'transparent') and item.get('touchable') is not False)
                    or ((kind != 'panel' or expected != 'restored') and item.get('focusable') is not False)
                    or (kind == 'handle' and expected == 'restored' and item['touchable'] is not True)
                    or (expected == 'restored' and rect != item.get('normalRect'))):
                raise ValueError('WOL 窗口矩形/输入回执未达到有效目标')
            if kind in found:
                found[kind] += 1
        if found != {'mask': status['liveMaskCount'], 'handle': status['liveHandleCount']}:
            raise ValueError('WOL 实际窗口记录与实例计数不一致')
    return status


def placement_matches(response, placement):
    status = validate_placement(response)
    # A restored request releases only external suppression; other reasons may remain.
    return status['placementVerified'] and status['requestedPlacement'] == placement


def placement_label(response):
    status = validate_placement(response)
    if not response['enabledCount']:
        return '未开启窗口，请在手机手动开启'
    if not status['placementVerified']:
        return '位置未验证 / 部分失败'
    if status['effectivePlacement'] == 'restored':
        return '已恢复原位'
    if status['requestedPlacement'] == 'restored' and 'landscape' in status['suppressionReasons']:
        return '等待竖屏恢复'
    if status['requestedPlacement'] == 'restored' and 'shake' in status['suppressionReasons']:
        return '外部隐藏已解除，摇动隐藏仍生效'
    if status['effectivePlacement'] == 'offscreen':
        return '横屏隐藏（窗口已移出屏幕）'
    return '已临时隐藏（透明且不可触）'


class State(str, Enum):
    FOREGROUND = 'FOREGROUND'
    BACKGROUND = 'BACKGROUND'
    UNKNOWN = 'UNKNOWN'
    DISCONNECTED = 'DISCONNECTED'


@dataclass(frozen=True)
class Observation:
    state: State
    name: str = ''
    pid: int | None = None
    bundle: str = ''
    reason: str = ''
    window_id: int | None = None
    window_type: int | None = None


def parse_ps(output: str) -> dict[int, str]:
    """ps -ef: UID PID PPID ... CMD. Extract exact app executable names."""
    result = {}
    for line in output.splitlines():
        parts = line.split()
        if len(parts) < 8 or not parts[1].isdigit():
            continue
        # HarmonyOS app process CMD is normally its bundle name.
        name = parts[7].split(':', 1)[0]
        if re.fullmatch(r'[\w]+(?:\.[\w]+){2,}', name):
            result[int(parts[1])] = name
    return result


def parse_ams(output: str) -> State | None:
    """Read Douyin's mission state without spilling into other mission/extension records."""
    mission_list = re.search(r'(?im)^[ \t]*current mission lists:\s*\{', output)
    if mission_list:
        # The last mission is followed by ExtensionRecords with their own app
        # states. Those service states must not be attributed to Douyin.
        rest = output[mission_list.end():]
        closing = re.search(r'(?m)^[ \t]*\}', rest)
        if closing is None:
            return None  # Incomplete AMS dump, use the reliable WMS/PID sample.
        missions = rest[:closing.start()]
    else:
        # Also support short diagnostic extracts containing only Mission ID rows.
        missions = re.split(r'(?im)^[ \t]*ExtensionRecords\s*:', output, maxsplit=1)[0]

    found = []
    headers = list(re.finditer(r'(?m)^[ \t]*Mission ID\s+#\d+\b[^\r\n]*', missions))
    for index, match in enumerate(headers):
        # Any Mission ID starts a new record, including missions with no name.
        bundle = re.search(r'\bmission name\s+#\[#([^:\]]+)', match.group())
        if bundle is None or bundle.group(1) != DOUYIN:
            continue
        end = headers[index + 1].start() if index + 1 < len(headers) else len(missions)
        segment = missions[match.end():end]
        states = re.findall(r'(?im)^[ \t]*app state\s+#(FOREGROUND|BACKGROUND)\b', segment)
        if not states:
            states = re.findall(r'(?im)^[ \t]*state\s+#(FOREGROUND|BACKGROUND)\b', segment)
        if states:
            found.extend(states)
    if not found:
        return None
    return State(found[0]) if len(set(found)) == 1 else State.UNKNOWN


def parse_focus(wms: str, ps: str, ams: str | None = None) -> Observation:
    """Match the actual focus WinId to a row and then resolve the live PID."""
    matches = re.findall(r'^Focus window:\s*(\d+)\s*$', wms, re.M)
    if len(matches) != 1:
        return Observation(State.UNKNOWN, reason='焦点窗口 ID 缺失或重复')
    focus_id = int(matches[0])
    rows = []
    for line in wms.splitlines():
        # WindowName DisplayId Pid WinId Type ...; never guess from window name alone.
        parts = line.split()
        if len(parts) >= 5 and all(item.isdigit() for item in parts[1:5]):
            if int(parts[3]) == focus_id:
                rows.append((parts[0], int(parts[2]), int(parts[4])))
    if len(rows) != 1:
        return Observation(State.UNKNOWN, reason=f'焦点窗口 {focus_id} 无唯一窗口记录')
    name, pid, win_type = rows[0]
    packages = parse_ps(ps)
    bundle = packages.get(pid, '')
    info = dict(name=name, pid=pid, bundle=bundle, window_id=focus_id, window_type=win_type)
    ams_state = parse_ams(ams) if ams else None
    # A real launcher/home screen is a confirmed exit only when AMS also
    # reports Douyin background. Dialogs, lock-screen and panels stay unknown.
    if name.startswith('SCBDesktop') and win_type == 2001:
        if ams_state == State.BACKGROUND:
            return Observation(State.BACKGROUND, reason='焦点位于系统桌面且 AMS 确认抖音后台', **info)
        return Observation(State.UNKNOWN, reason='系统桌面焦点，AMS 尚未确认抖音离开', **info)
    if (name.lower().startswith(('scb', 'cfwk', 'ark_app_', 'softkeyboard', 'system'))
            or 'dialog' in name.lower() or 'notification' in name.lower()
            or win_type != 1 or not bundle):
        return Observation(State.UNKNOWN, reason='系统窗口、弹窗或进程身份未知', **info)
    state = State.FOREGROUND if bundle == DOUYIN else State.BACKGROUND
    if ams_state is not None and ams_state != state:
        return Observation(State.UNKNOWN, reason=f'WMS={state.value} 与 AMS={ams_state.value} 冲突', **info)
    return Observation(state, reason=f'焦点窗口 {focus_id} 由 PID {pid} ({bundle}) 持有', **info)


def find_hdc(preferred: str = '') -> str:
    if preferred and Path(preferred).is_file():
        return preferred
    found = shutil.which('hdc')
    if found:
        return found
    sdk = Path.home() / 'AppData' / 'Local' / 'OpenHarmony' / 'Sdk'
    candidates = list(sdk.glob('*/toolchains/hdc.exe'))
    if candidates:
        return str(max(candidates, key=lambda p: int(p.parent.parent.name) if p.parent.parent.name.isdigit() else 0))
    raise RuntimeError(f'未找到 HDC 可执行文件：{preferred or sdk}；请在上方选择 hdc.exe')


def parse_targets(output: str) -> list[str]:
    targets = []
    for line in output.splitlines():
        entry = line.strip().split()
        if entry and entry[0] not in ('[Empty]', 'List', 'Targets', 'Target'):
            if re.fullmatch(r'(?:[A-Za-z0-9._-]+:\d+|[A-Za-z0-9._-]{6,})', entry[0]) and not entry[0].startswith('Ver:'):
                targets.append(entry[0])
    return targets


class HdcClient:
    def __init__(self, path: str, stop: threading.Event):
        self.path = find_hdc(path)
        self.stop = stop
        self._guard = threading.RLock()
        self._process = None
        self.deadline = None

    def run(self, *args: str, target: str = '', timeout: float = 12) -> str:
        if self.deadline is not None:
            timeout = min(timeout, self.deadline - time.monotonic())
            if timeout <= 0:
                raise TimeoutError('停止恢复检查超时')
        if self.stop.is_set():
            raise InterruptedError('监听已停止')
        cmd = [self.path] + (['-t', target] if target else []) + list(args)
        with self._guard:
            if self.stop.is_set():
                raise InterruptedError('监听已停止')
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    creationflags=NO_WINDOW)
            self._process = proc
        try:
            try:
                stdout, stderr = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                proc.kill()
                proc.communicate()
                raise TimeoutError(f'HDC 命令超时 {timeout}s: {" ".join(args)}') from exc
            output = (stdout + b'\n' + stderr).decode('utf-8', 'replace').strip()
            # `ps -ef` and hidumper can contain ordinary processes/fields named
            # "error"; never scan a whole successful dump for that word.
            command_failure = re.search(
                r'(?im)^\s*(?:\[?(?:error|failed?|fail)\]?\s*[:\s]|not connected\b|need connect\.key\b)',
                output)
            if proc.returncode or command_failure:
                raise RuntimeError(f'HDC 命令失败 {" ".join(args)}: {output[:500]}')
            return output
        finally:
            with self._guard:
                if self._process is proc:
                    self._process = None

    def close(self):
        # Kill before acquiring the lock to interrupt communicate without a long wait.
        with self._guard:
            if self._process and self._process.poll() is None:
                self._process.kill()

    def target(self, selected: str = '') -> str:
        targets = parse_targets(self.run('list', 'targets'))
        if selected:
            if selected not in targets:
                raise ConnectionError(f'指定设备 {selected} 未连接；当前：{targets}')
            return selected
        if not targets:
            raise ConnectionError('HDC 未连接设备')
        if len(targets) != 1:
            raise ConnectionError(f'检测到多台 HDC 设备，请在监听设置中指定：{", ".join(targets)}')
        return targets[0]

    def forward(self, target: str, timeout: float = 12, *, local_port: int = PORT) -> bool:
        """Ensure the target owns the forwarding rule and report whether it was created."""
        rule = [f'tcp:{local_port}', f'tcp:{PORT}']

        def matching(line):
            fields = line.split()
            return '[Reverse]' not in fields and any(fields[i:i + 2] == rule for i in range(len(fields) - 1))
        mapping = self.run('fport', 'ls', target=target, timeout=timeout)
        for line in mapping.splitlines():
            if matching(line):
                if target not in line.split():
                    raise RuntimeError(f'本地 {local_port} 端口已由其他设备占用：{line}')
                return False
        self.run('fport', *rule, target=target, timeout=timeout)
        if not any(matching(line) and target in line.split() for line in
                   self.run('fport', 'ls', target=target, timeout=timeout).splitlines()):
            raise RuntimeError('fport 创建后验证失败，未发现指定设备的转发')
        return True


class WolTcp:
    def __init__(self, stop: threading.Event, port: int = PORT, timeout: float = 5):
        self.stop, self.port, self.timeout = stop, port, timeout
        self._guard = threading.RLock()
        self._socket = None
        self.last_timing = None
        self._placement_capable = False
        self.deadline = None

    def request(self, op: str, enabled: bool | None = None, *, placement=None, before_write=None) -> dict:
        if op in ('setAll', 'setPlacement'):
            if op == 'setAll' and type(enabled) is not bool:
                raise ValueError('setAll 需要布尔 enabled')
            if op == 'setPlacement':
                if placement not in ('offscreen', 'restored'):
                    raise ValueError('setPlacement 需要 offscreen/restored')
                if not self._placement_capable:
                    require_placement_capabilities(self.request('ping'))
            # A phone-issued lease is required: never downgrade to unsafe legacy writes.
            lease_ms = min(4000, max(1, int(self.timeout * 1000) - 200))
            prepare_started = time.monotonic()
            try:
                prepared = self._request_once('prepare', valid_for_ms=lease_ms)
            except RuntimeError as exc:
                raise RuntimeError(f'WOL 不支持安全 TCP 控制协议，请升级手机端 WOL：{exc}') from exc
            lease = prepared.get('lease')
            if prepared.get('protocol') != 2 or not isinstance(lease, str) or not lease:
                raise RuntimeError('WOL 不支持安全 TCP 控制协议，请升级手机端 WOL')
            if before_write:
                before_write()
            if time.monotonic() - prepare_started >= lease_ms / 1000:
                raise InterruptedError('凭证申请和焦点复核耗时超过有效期，未发送旧控制指令')
            return self._request_once(op, enabled, lease, placement=placement)
        response = self._request_once(op, enabled)
        if op == 'ping':
            # Capabilities are required only by the placement controller. Legacy
            # explicit setAll callers keep their existing protocol semantics.
            self._placement_capable = False
            try:
                require_placement_capabilities(response)
                self._placement_capable = True
            except RuntimeError:
                pass
        return response

    def notification_request(self, op, *, before_write=None, **fields):
        if op not in ('ping', 'notify', 'pushRegistration', 'pushPairingBegin',
                      'pushPairingClaim', 'pushPairingAck', 'pushPairingCancel', 'harvestSubscriptionSetup'):
            raise ValueError('未知的 WOL 通知操作')
        return self._request_once(op, notification_fields=fields, notification_guard=before_write)

    def _request_once(self, op: str, enabled: bool | None = None, lease: str | None = None,
                      valid_for_ms: int | None = None, placement=None, notification_fields=None,
                      notification_guard=None) -> dict:
        if self.stop.is_set():
            raise InterruptedError('监听已停止')
        request = {'op': op}
        if notification_fields is not None:
            request.update(notification_fields)
        if op == 'prepare':
            request['validForMs'] = valid_for_ms
        if op == 'setAll':
            request['enabled'] = enabled
            request['lease'] = lease
        if op == 'setPlacement':
            request.update(placement=placement, lease=lease)
        data = (json.dumps(request, separators=(',', ':'), ensure_ascii=True) + '\n').encode('ascii')
        limit = 8192 if op == 'harvestSubscriptionSetup' else 1024
        if notification_fields is not None and len(data) > limit:
            raise ValueError('WOL 通知请求超出大小限制')
        # Register the socket before connect: stop() can then close a stalled
        # connect as well as a stalled send/recv.
        started = time.monotonic()
        deadline = min(started + self.timeout, self.deadline) if self.deadline is not None else started + self.timeout
        phase = '连接'
        connected_at = None
        sent_at = None
        self.last_timing = None
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            with self._guard:
                if self.stop.is_set():
                    raise InterruptedError('监听已停止')
                self._socket = sock
            try:
                try:
                    if deadline <= time.monotonic():
                        raise TimeoutError('请求已过期')
                    sock.settimeout(deadline - time.monotonic())
                    sock.connect(('127.0.0.1', self.port))
                    connected_at = time.monotonic()
                    phase = '发送'
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError('请求已过期')
                    sock.settimeout(remaining)
                    if notification_guard is not None and not notification_guard():
                        raise InterruptedError('WOL 通知已取消')
                    sock.sendall(data)
                    sent_at = time.monotonic()
                    phase = '接收'
                    received = b''
                    while b'\n' not in received:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError('请求已过期')
                        sock.settimeout(remaining)
                        block = sock.recv(4096)
                        if not block:
                            raise ConnectionError('WOL TCP 在返回完整 JSON 行前关闭连接')
                        received += block
                        if len(received) > 262144:
                            raise ValueError('WOL TCP 响应超过 256 KiB')
                except InterruptedError:
                    raise
                except TimeoutError as exc:
                    elapsed = time.monotonic() - started
                    detail = ('；已连接并发送请求，未收到完整回执；'
                              '请检查 WOL 切入后台后 TCP 服务是否仍能响应'
                              if phase == '接收' else '')
                    raise TimeoutError(f'TCP {op} {phase}阶段超时（{elapsed:.2f}s{detail}）') from exc
                except OSError as exc:
                    elapsed = time.monotonic() - started
                    raise ConnectionError(f'TCP {op} {phase}阶段失败（{elapsed:.2f}s）：{exc}') from exc
                self.last_timing = {
                    'op': op,
                    'connect': connected_at - started,
                    'send': sent_at - connected_at,
                    'recv': time.monotonic() - sent_at,
                }
                phase = '响应解析'
                response = json.loads(received.split(b'\n', 1)[0].decode('utf-8'))
                if notification_fields is not None:
                    if not isinstance(response, dict) or response.get('op') != op or type(response.get('ok')) is not bool:
                        raise ValueError('WOL 通知回执格式无效')
                    return response
                if not isinstance(response, dict) or response.get('ok') is not True or response.get('op') != op:
                    if isinstance(response, dict):
                        raise WolResponseError(response)
                    raise RuntimeError('WOL TCP 响应不是 JSON 对象')
                if op == 'ping' and response.get('protocol') != 2:
                    raise RuntimeError('手机端 WOL 协议版本不兼容，请升级手机端 WOL')
                if op in ('status', 'setAll'):
                    total, active = response.get('windowCount'), response.get('enabledCount')
                    if (type(total) is not int or type(active) is not int or total < 0
                            or not 0 <= active <= total or type(response.get('enabled')) is not bool):
                        raise ValueError(f'WOL TCP 窗口计数或 enabled 无效：{response}')
                    if response['enabled'] != (active == total):
                        # Some WOL versions report enabled=false for zero windows.
                        if total > 0:
                            raise ValueError(f'WOL TCP enabled 与计数不一致：{response}')
                    if op == 'setAll' and (response['enabled'] != enabled or
                            (active != total if enabled else active != 0) or (enabled and total == 0)):
                        raise RuntimeError(f'WOL TCP 未达到目标状态：{response}')
                if op == 'setPlacement':
                    if not placement_matches(response, placement):
                        raise ValueError('WOL 控制回执未达到目标位置')
                return response
            finally:
                with self._guard:
                    if self._socket is sock:
                        self._socket = None

    def close(self):
        with self._guard:
            if self._socket:
                try: self._socket.shutdown(socket.SHUT_RDWR)
                except OSError: pass
                try: self._socket.close()
                except OSError: pass


class DouyinMonitor:
    """Serial polling controller. `step` is public to permit isolated integration tests."""
    def __init__(self, settings_path: Path, log, report=None, hdc_factory=HdcClient, tcp_factory=WolTcp):
        self.path, self.log, self.report = Path(settings_path), log, report or (lambda _: None)
        self.hdc_factory, self.tcp_factory = hdc_factory, tcp_factory
        try:
            saved = json.loads(self.path.read_text(encoding='utf-8'))
            if not isinstance(saved, dict): saved = {}
        except (OSError, ValueError):
            saved = {}
        self.mode = saved.get('mode') if saved.get('mode') in ('tcp', 'aa') else 'tcp'
        self.interval = saved.get('interval') if saved.get('interval') in (1, 2, 3, 4, 5) else 2
        self.selected = str(saved.get('target', ''))
        self.hdc_path = str(saved.get('hdc', ''))
        self.last_success = saved.get('last_success') if saved.get('last_success') in ('FOREGROUND', 'BACKGROUND') else None
        self.stop_event = threading.Event()
        self.wakeup = threading.Event()
        self._config = threading.RLock()
        self._thread = None
        self._hdc = None
        self._active_hdc_setting = None
        self._tcp = None
        self._device = None
        self._candidate = None
        self._count = 0
        self._applied = None  # Verify again after process restart / device reconnect.
        self._wol_focus_hold = False
        self._retry_at = 0.0
        self._last_health = 0.0
        self._health_error = False
        self._health_last_message = ''
        self._last_report = None
        self._last_log_observation = None
        self._runtime_version = 0
        self._ownership = None
        self._restore_device = None
        self._restore_hdc_path = None
        self._session_device = None

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        record = dict(mode=self.mode, interval=self.interval, target=self.selected, hdc=self.hdc_path,
                      last_success=self.last_success)
        temporary = self.path.with_suffix('.tmp')
        temporary.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding='utf-8')
        temporary.replace(self.path)

    def configure(self, *, mode=None, interval=None, target=None, hdc=None):
        with self._config:
            if self.running and ((mode is not None and mode != self.mode)
                    or (target is not None and target.strip() != self.selected)
                    or (hdc is not None and hdc != self.hdc_path)):
                raise ValueError('请先停止监听并完成恢复，再切换方式、设备或 HDC 路径')
            changed = False
            if mode is not None:
                if mode not in ('tcp', 'aa'): raise ValueError('控制方式无效')
                if mode != self.mode: self.mode = mode; changed = True
            if interval is not None:
                interval = int(interval)
                if not 1 <= interval <= 5: raise ValueError('检测间隔必须为 1～5 秒')
                self.interval = interval
            if target is not None and target.strip() != self.selected:
                self.selected = target.strip(); changed = True
            if hdc is not None and hdc != self.hdc_path:
                self.hdc_path = hdc; changed = True
            if changed:
                self._runtime_version += 1
                self._candidate, self._count, self._applied = None, 0, None
                self._wol_focus_hold = False
                self._retry_at = 0
                self._last_health = 0
                self._health_error = False
                self._health_last_message = ''
                self.log(f'监听配置生效：{self.mode} / 设备 {self.selected or "自动"}')
            self._save()
        self.wakeup.set()

    def start(self):
        with self._config:
            if self._thread and self._thread.is_alive(): return False
            self._ownership = WolControlLock(self.path.parent).acquire()
            try:
                self.stop_event.clear(); self.wakeup.clear()
                self._device, self._applied = None, None
                self._restore_device = self._restore_hdc_path = None
                self._session_device = None
                self._candidate, self._count = None, 0
                self._last_health, self._retry_at = 0, 0
                self._health_error = False
                self._health_last_message = ''
                self._wol_focus_hold = False
                self._hdc = self.hdc_factory(self.hdc_path, self.stop_event)
                self._active_hdc_setting = self.hdc_path
                self._tcp = self.tcp_factory(self.stop_event)
                self._thread = threading.Thread(target=self._loop, daemon=True, name='Douyin-WOL-monitor')
                self._thread.start()
            except Exception:
                self._ownership.close()
                self._ownership = None
                raise
            return True

    def stop(self, wait=True):
        self.stop_event.set(); self.wakeup.set()
        if self._hdc: self._hdc.close()
        if self._tcp: self._tcp.close()
        if wait and self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=5)

    @property
    def running(self):
        return bool(self._thread and self._thread.is_alive())

    def _loop(self):
        self.log('抖音监听已启动')
        try:
            while not self.stop_event.is_set():
                start = time.monotonic()
                try:
                    self.step()
                except InterruptedError:
                    break
                except (OSError, RuntimeError, ValueError, TimeoutError, ConnectionError) as exc:
                    self._candidate, self._count = None, 0
                    self._report_observation(Observation(State.UNKNOWN, reason=str(exc)))
                    self._limited_log('error:' + str(exc), '监听错误：' + str(exc))
                with self._config:
                    interval = self.interval
                # Never immediately hammer HDC after a slow/failed probe.
                self.wakeup.wait(max(0.5, interval - (time.monotonic() - start)))
                self.wakeup.clear()
        finally:
            if self._hdc: self._hdc.close()
            if self._tcp: self._tcp.close()
            try:
                self._restore_on_stop()
            finally:
                if self._ownership:
                    self._ownership.close()
                    self._ownership = None
            self.report({'running': False})
            self.log('抖音监听已停止')

    def _restore_on_stop(self):
        if not self._restore_device:
            return
        self.report({'last_result': '停止中，正在请求恢复原位'})
        cancel = threading.Event()
        hdc, tcp = None, None
        deadline = time.monotonic() + 3
        try:
            hdc = self.hdc_factory(self._restore_hdc_path, cancel)
            hdc.deadline = deadline
            hdc.target(self._restore_device)
            hdc.forward(self._restore_device)
            tcp = self.tcp_factory(cancel)
            tcp.timeout = max(0.1, min(0.8, deadline - time.monotonic()))
            tcp.deadline = deadline
            require_placement_capabilities(tcp.request('ping'))
            def current():
                if time.monotonic() >= deadline:
                    raise TimeoutError('停止恢复超时')
            current()
            response = tcp.request('setPlacement', placement='restored', before_write=current)
            self._report_placement(response)
            result = '停止监听：' + placement_label(response)
        except (OSError, RuntimeError, ValueError) as exc:
            result = f'停止后恢复未确认：{exc}；请在手机 WOL 点击“解除外部控制 / 恢复原位”'
            self.report({'placement': '恢复未确认'})
        finally:
            if tcp: tcp.close()
            if hdc: hdc.close()
            self._restore_device = self._restore_hdc_path = None
        self.log(result)
        self.report({'last_result': result})

    def _report_placement(self, response):
        status = validate_placement(response)
        self.report({'windows': f'{response["enabledCount"]}/{response["windowCount"]}',
                     'instances': f'{status["liveMaskCount"]} 遮罩 / {status["liveHandleCount"]} 把手',
                     'placement': placement_label(response)})

    def _record_placement_evidence(self, event, target, response):
        """Keep native failure details; a short error string cannot identify the failed property."""
        record = {'timeUtc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                  'event': event, 'device': target,
                  'response': {key: response[key] for key in (
                      'ok', 'op', 'errorCode', 'error', 'windowCount', 'enabledCount',
                      'enabled', 'placementStatus') if key in response}}
        try:
            path = self.path.parent / 'logs' / 'wol_control_diagnostics.jsonl'
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open('a', encoding='utf-8') as stream:
                stream.write(json.dumps(record, ensure_ascii=False) + '\n')
        except OSError as exc:
            self.log(f'WOL 详细诊断保存失败：{exc}')

    def _report_application_error(self, exc, target):
        """A valid application rejection is evidence of an online TCP service."""
        self._record_placement_evidence('application_error', target, exc.response)
        self._applied = None
        self._health_error = False
        self._last_health = time.monotonic()
        self._retry_at = self._last_health + 6
        if isinstance(exc.response.get('placementStatus'), dict):
            self._report_placement(exc.response)
        else:
            self.report({'placement': '位置未确认（手机拒绝控制）'})
        code = exc.response.get('errorCode', 'UNKNOWN')
        if code == 'NO_ENABLED_WINDOWS':
            result = '用户已关闭全部窗口，不再控制；需要时请在手机手动开启'
        else:
            result = f'WOL 在线，控制未完成（{code}）：{exc.response.get("error", "请查看详细诊断")}；6 秒后按最新焦点重试'
        self.log(result)
        self.report({'tcp': '在线', 'last_result': result})

    def _recover_incomplete(self, response, target, obs, placement, version):
        """Re-read after native settling, then allow at most one fresh-lease repair."""
        self._record_placement_evidence('placement_incomplete', target, response)
        self._report_placement(response)
        self._health_error = False
        self._last_health = time.monotonic()
        self.report({'tcp': '在线', 'last_result': '原生窗口未全部就绪，正在复核实际矩形和输入状态'})
        for item in response['placementStatus']['observations']:
            if item.get('error') or item.get('placement') in ('mismatch', 'missing', 'unknown'):
                self.log(f'窗口未就绪 {item.get("kind")}:{item.get("ownerId")} ID={item.get("id")} '
                         f'矩形={item.get("rect")} 原位={item.get("normalRect")} '
                         f'showing={item.get("showing")} touchable={item.get("touchable")} '
                         f'focusable={item.get("focusable")}；{item.get("error", "位置不符")}')
        if self.stop_event.wait(0.15) or version != self._runtime_version:
            raise InterruptedError('复核期间监听停止或配置变化，取消旧控制')
        status = self._tcp.request('status')
        self._record_placement_evidence('placement_recheck', target, status)
        self._report_placement(status)
        before_write, _ = self._check_write_focus(target, obs, version)
        if placement_matches(status, placement):
            return status, False
        if not status['enabledCount']:
            raise WolResponseError(dict(status, ok=False, op='setPlacement',
                                        errorCode='NO_ENABLED_WINDOWS', error='no user-enabled windows'))
        if status['placementStatus']['requestedPlacement'] != placement:
            raise InterruptedError('外部控制目标已变化，取消旧目标补偿；请检查是否有其他控制端')
        self.log('窗口复核仍未完成，仅用新凭证补偿一次；不会创建、销毁或重新开启窗口')
        try:
            repaired = self._tcp.request('setPlacement', placement=placement, before_write=before_write)
        except WolResponseError as exc:
            self._record_placement_evidence('placement_repair_failed', target, exc.response)
            raise
        if not placement_matches(repaired, placement):
            raise ValueError('补偿后的窗口位置仍未通过核验')
        self._record_placement_evidence('placement_repair_success', target, repaired)
        return repaired, True

    def _observe(self, target):
        wms = self._hdc.run('shell', "hidumper -s WindowManagerService -a '-a'", target=target)
        ps = self._hdc.run('shell', 'ps -ef', target=target)
        try:
            ams = self._hdc.run('shell', "hidumper -s AbilityManagerService -a '-a'", target=target)
        except (OSError, RuntimeError, TimeoutError) as exc:
            ams = None
            self._limited_log('ams:' + str(exc), 'AMS 辅助检测不可用：' + str(exc))
        return parse_focus(wms, ps, ams), ps

    def _check_write_focus(self, target, expected, version):
        """Do expensive identity/AMS checks before acquiring the short-lived lease."""
        if self.stop_event.is_set() or version != self._runtime_version:
            raise InterruptedError('监听停止或配置已变化')
        fresh, ps = self._observe(target)
        self._report_observation(fresh)
        if fresh.state != expected.state:
            raise InterruptedError('写入前焦点已变化，重新采样后再控制')

        def after_prepare():
            if self.stop_event.is_set() or version != self._runtime_version:
                raise InterruptedError('监听停止或配置已变化')
            # Only WMS runs inside the lease. Check the exact window identity
            # already resolved via ps/AMS; never infer an app from its name.
            wms = self._hdc.run('shell', "hidumper -s WindowManagerService -a '-a'", target=target)
            latest = parse_focus(wms, ps)
            if (latest.pid != fresh.pid or latest.name != fresh.name or latest.bundle != fresh.bundle
                    or latest.window_id != fresh.window_id or latest.window_type != fresh.window_type):
                self._report_observation(latest)
                raise InterruptedError('申请凭证后焦点已变化，未发送旧控制指令')
        return after_prepare, ps

    def _record_frozen_control(self, exc, target, ps):
        if not isinstance(exc, TimeoutError) or not self._wol_frozen(target, ps):
            return False
        self._health_error = True
        self._last_health = time.monotonic()
        self._retry_at = self._last_health + 10
        detail = f'WOL 进程已被系统冻结，TCP 无法响应（{exc}）；10 秒后检查，恢复后台运行后再同步'
        if self._health_last_message != 'error:frozen':
            self.log(detail)
        self._health_last_message = 'error:frozen'
        self.report({'tcp': '错误：WOL 进程已被冻结', 'placement': '未确认（WOL 冻结）',
                     'last_result': detail})
        return True

    def _limited_log(self, key, message):
        if key != self._last_log_observation:
            self._last_log_observation = key
            self.log(message)

    def _report_observation(self, obs):
        result = dict(state=obs.state.value, focus=obs.name, pid=obs.pid,
                      bundle=obs.bundle, reason=obs.reason, device=self._device,
                      mode=self.mode)
        if result != self._last_report:
            self._last_report = result
            self.report(result)
        key = f'{obs.state.value}:{obs.name}:{obs.pid}:{obs.bundle}:{obs.reason}'
        self._limited_log(key, f'抖音 {obs.state.value}：窗口={obs.name or "?"} PID={obs.pid or "?"} '
                               f'包名={obs.bundle or "?"}；{obs.reason}')

    def _wol_frozen(self, target, ps):
        """Return True only when the device explicitly reports a frozen WOL process."""
        pids = [pid for pid, bundle in parse_ps(ps).items() if bundle == WOL]
        if len(pids) != 1:
            return False
        try:
            cgroup = self._hdc.run('shell', f'cat /proc/{pids[0]}/cgroup', target=target, timeout=3)
        except (OSError, RuntimeError, TimeoutError):
            return False
        return bool(re.search(r'(?im)^\d+:freezer:/Frozen\s*$', cgroup))

    def step(self):
        """One full sample and at most one control. The worker is the sole caller."""
        with self._config:
            version, mode, selected, configured_path, interval = (self._runtime_version, self.mode,
                                                                  self.selected, self.hdc_path, self.interval)
            if self._hdc is None or self._tcp is None:
                self._hdc = self.hdc_factory(configured_path, self.stop_event)
                self._active_hdc_setting = configured_path
                self._tcp = self.tcp_factory(self.stop_event)
            if self._active_hdc_setting != configured_path:
                self._hdc.close()
                self._hdc = self.hdc_factory(configured_path, self.stop_event)
                self._active_hdc_setting = configured_path
                self._device = None
        try:
            target = self._hdc.target(selected or self._session_device or '')
            self._session_device = target
        except (ConnectionError, RuntimeError, OSError, TimeoutError) as exc:
            if self._device is not None:
                self.log(f'HDC 设备断开：{self._device}，{exc}')
            self._device = None
            self._applied, self._candidate, self._count = None, None, 0
            self._wol_focus_hold = False
            self.report({'placement': '未确认（设备断开）', 'tcp': '未连接'})
            self._report_observation(Observation(State.DISCONNECTED, reason=str(exc)))
            return
        if target != self._device:
            self.log(f'HDC 设备已连接/重连：{target}')
            self._device = target
            self._applied, self._candidate, self._count = None, None, 0
            self._last_health = 0
            self._health_error = False
            self._health_last_message = ''
            self._wol_focus_hold = False
        try:
            obs, ps = self._observe(target)
        except (OSError, RuntimeError, TimeoutError) as exc:
            self._candidate, self._count = None, 0
            self._report_observation(Observation(State.UNKNOWN, reason=f'HDC 检测失败：{exc}'))
            return
        if self.stop_event.is_set() or version != self._runtime_version:
            return
        if mode == 'aa' and self._wol_focus_hold and obs.bundle == WOL:
            obs = Observation(State.UNKNOWN, obs.name, obs.pid, obs.bundle,
                              'aa start 唤起 WOL，暂缓焦点判定')
        if (self._health_error and obs.bundle == WOL
                and (not self._last_report or self._last_report.get('bundle') != WOL)):
            self._last_health = 0  # A manual return to WOL may have thawed it.
        self._report_observation(obs)
        health_status = None
        transition_pending = (obs.state in (State.FOREGROUND, State.BACKGROUND)
                              and self._applied is not None and self._applied != obs.state.value
                              and not self._health_error and time.monotonic() >= self._retry_at)
        if mode == 'tcp' and not transition_pending and (not self._last_health or
                              time.monotonic() - self._last_health >= (10 if self._health_error else 30)):
            health_check_started = time.monotonic()
            self._last_health = time.monotonic()
            try:
                self._hdc.forward(target)
                self.report({'forward': '已建立'})
            except (OSError, RuntimeError, TimeoutError) as exc:
                self._health_error = True
                self._health_last_message = ''
                self._applied = None
                self.report({'forward': f'错误：{exc}', 'tcp': '转发不可用'})
                self._limited_log('fport:' + str(exc), 'TCP 转发检测失败：' + str(exc))
            else:
                try:
                    health_start = time.monotonic()
                    require_placement_capabilities(self._tcp.request('ping'))
                    status = self._tcp.request('status')
                    self._report_placement(status)
                    health_status = status
                    self.report({'tcp': '在线'})
                    health_message = f'{target} {status["enabledCount"]}/{status["windowCount"]} {placement_label(status)}'
                    if health_message != self._health_last_message:
                        self.log(f'TCP ping/status 回执 ok=true，设备={target}，悬浮窗='
                                 f'{status["enabledCount"]}/{status["windowCount"]}，'
                                 f'耗时 {time.monotonic() - health_start:.2f}s')
                        self._health_last_message = health_message
                    if self._applied is not None:
                        expected = placement_matches(status, 'restored' if self._applied == State.FOREGROUND.value else 'offscreen')
                        if not expected:
                            self._applied = None
                            self.log('WOL 实际位置与上次目标不同，等待确认后重新同步；保留用户开关')
                    if self._health_error:
                        self._retry_at = 0
                    self._health_error = False
                except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
                    self._health_error = True
                    self._last_health = time.monotonic()
                    self._applied = None
                    frozen = isinstance(exc, TimeoutError) and self._wol_frozen(target, ps)
                    error_key = 'error:frozen' if frozen else f'error:{type(exc).__name__}'
                    detail = ('WOL 进程已被系统冻结，TCP 无法响应；恢复后台运行后将自动重试'
                              if frozen else f'WOL TCP 服务健康检查失败：{exc}')
                    self.report({'tcp': f'错误：{detail}', 'last_result': detail,
                                 'placement': '未确认（WOL 冻结）' if frozen else '未确认（服务不可用）'})
                    if error_key != self._health_last_message:
                        self.log(detail)
                        self._health_last_message = error_key
            if self.stop_event.is_set() or version != self._runtime_version:
                return
            if time.monotonic() - health_check_started >= interval:
                if self._health_error:
                    self._candidate, self._count = None, 0
                    return
                self.log('TCP 检查耗时较长，重新读取当前焦点后再判断。')
                try:
                    obs, ps = self._observe(target)
                except (OSError, RuntimeError) as exc:
                    self._candidate, self._count = None, 0
                    self._report_observation(Observation(State.UNKNOWN, reason=f'HDC 复核失败：{exc}'))
                    return
                self._report_observation(obs)
        if obs.state not in (State.FOREGROUND, State.BACKGROUND):
            self._candidate, self._count = None, 0
            return
        if obs.bundle != WOL:
            self._wol_focus_hold = False
        if obs.state != self._candidate:
            self._candidate, self._count = obs.state, 1
            self.log(f'状态去抖：{obs.state.value} 1/2（{obs.reason}）')
            return
        self._count += 1
        if self._count < 2:
            return
        if mode == 'tcp' and self._health_error:
            # No control was sent; wait for the next health probe instead of
            # reporting an additional control failure on every sample.
            return
        desired = obs.state == State.FOREGROUND
        if self._applied == obs.state.value:
            return
        if time.monotonic() < self._retry_at:
            return
        try:
            started = time.monotonic()
            if mode == 'tcp':
                placement = 'restored' if desired else 'offscreen'
                moved = False
                known_opposite = self._applied is not None and self._applied != obs.state.value
                status = health_status
                if known_opposite:
                    # The last verified opposite target requires a write. A
                    # status round-trip adds no evidence needed for setPlacement,
                    # which never enables windows and returns real geometry.
                    self.log(f'TCP 状态切换，跳过重复 status（目标={placement}）')
                elif status is None:
                    self.log(f'TCP 开始查询 status（目标={obs.state.value} / {placement}）')
                    status = self._tcp.request('status')
                    self._report_placement(status)
                if self.stop_event.is_set() or version != self._runtime_version:
                    return
                if not known_opposite and not status['enabledCount']:
                    self._applied = None
                    self._retry_at = time.monotonic() + 6
                    self.report({'last_result': '没有用户开启的窗口，请先在手机 WOL 手动开启；不会自动打开'})
                    self._limited_log('no-enabled-windows', '没有用户开启的窗口，请先在手机 WOL 手动开启。')
                    return
                match = not known_opposite and placement_matches(status, placement)
                if known_opposite or not match:
                    before_write, ps = self._check_write_focus(target, obs, version)
                    # Remember even a failed write: its actual outcome is unknown.
                    self._restore_device, self._restore_hdc_path = target, configured_path
                    self.log(f'TCP 准备 setPlacement placement={placement}（凭证与焦点复核通过后才发送）')
                    status = self._tcp.request('setPlacement', placement=placement, before_write=before_write)
                    if not placement_matches(status, placement):
                        raise ValueError('WOL 控制未达到经过验证的有效目标')
                    moved = True
                else:
                    if time.monotonic() - started >= interval:
                        # A slow status response cannot certify the old foreground.
                        # Refresh once; do not restart debounce forever on a slow link.
                        fresh, ps = self._observe(target)
                        self._report_observation(fresh)
                        if fresh.state != obs.state:
                            raise InterruptedError('状态查询期间焦点已变化，重新采样后再控制')
                    if placement == 'offscreen':
                        self._restore_device, self._restore_hdc_path = target, configured_path
                self._report_placement(status)
                action = '控制完成' if moved else '状态确认（未发送控制指令）'
                result = f'TCP {action}：{placement_label(status)}，用户开启 {status["enabledCount"]}/{status["windowCount"]}'
            else:
                command = f'aa start -a EntryAbility -b {WOL} --pb burnInAll {str(desired).lower()}'
                self.log(f'HDC 指令：{command}')
                output = self._hdc.run('shell', command, target=target, timeout=35)
                result = f'aa start 已发送：{output[:160]}'
                if desired: self._wol_focus_hold = True
            with self._config:
                if version != self._runtime_version or self.stop_event.is_set():
                    self.log('控制完成但配置已变更/监听已停止，结果不计入当前配置')
                    return
                self._applied = obs.state.value
                self.last_success = obs.state.value
                self._save()
            duration = time.monotonic() - started
            self.log(f'{result}，耗时 {duration:.2f}s')
            self.report({'last_result': result, 'tcp': '在线' if mode == 'tcp' else '未使用',
                         'windows': (f'{status["enabledCount"]}/{status["windowCount"]}' if mode == 'tcp' else '未知'),
                         'last_success': self.last_success})
            self._retry_at = 0
        except InterruptedError as exc:
            self._applied, self._candidate, self._count = None, None, 0
            self.log(str(exc))
            self.report({'last_result': str(exc)})
        except (OSError, RuntimeError, ValueError, TimeoutError, ConnectionError) as exc:
            # A request can take effect after the client has timed out.  The
            # previous applied state is therefore no longer trustworthy, even
            # if the next observed target happens to be that old state.
            if mode == 'tcp':
                self._applied = None
                if (isinstance(exc, WolResponseError) and exc.response.get('op') == 'setPlacement'
                        and exc.response.get('errorCode') == 'PLACEMENT_INCOMPLETE'):
                    try:
                        status, repaired = self._recover_incomplete(exc.response, target, obs, placement, version)
                    except InterruptedError as cancelled:
                        self._candidate, self._count = None, 0
                        self.log(str(cancelled))
                        self.report({'last_result': str(cancelled)})
                        return
                    except (OSError, RuntimeError, ValueError) as recovery_error:
                        exc = recovery_error
                    else:
                        with self._config:
                            if self.stop_event.is_set() or version != self._runtime_version:
                                return
                            self._applied = self.last_success = obs.state.value
                            self._save()
                        self._retry_at = 0
                        self._report_placement(status)
                        result = ('一次补偿控制后核验通过：' if repaired else '重新读取实际状态后核验通过（未补发控制）：') + placement_label(status)
                        self.log(result)
                        self.report({'tcp': '在线', 'last_result': result, 'last_success': self.last_success})
                        return
                if isinstance(exc, WolResponseError) and exc.response.get('op') == 'setPlacement':
                    self._report_application_error(exc, target)
                    return
                if self._record_frozen_control(exc, target, ps):
                    return
                # Recheck promptly after a control request fails, but preserve
                # the health-check backoff when the service is already down.
                if not self._health_error:
                    self._last_health = 0
            self._retry_at = time.monotonic() + 6
            self.log(f'{mode} 控制失败（耗时 {time.monotonic() - started:.2f}s）：{exc}；'
                     '6 秒后才允许重试（不会回退 aa start）')
            self.report({'last_result': f'失败：{exc}', 'tcp': f'错误：{exc}' if mode == 'tcp' else '未使用',
                         'placement': '未确认，请等待重新核对'})
