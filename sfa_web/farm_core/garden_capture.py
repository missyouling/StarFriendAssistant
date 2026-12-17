"""Request fresh, window-filtered garden frames via an HDC-only phone session."""
from contextlib import contextmanager
from io import BytesIO
import re
import secrets
import socket
import threading
import time

from PIL import Image

# 这两个模块是 Windows 桌面端专属（WOL / 抖音采集），Web 容器内不存在。
# 与本地既有约定一致：改为惰性导入，只有启用「慢速兼容模式」时才用到，
# 缺失即降级报错，不影响常规自动种植链路。
try:
    from douyin_monitor import (HdcClient, WolTcp, require_placement_capabilities,
                                validate_placement)
    from wol_control import WolControlLock
    WOL_AVAILABLE = True
except ImportError:  # pragma: no cover - 容器内走这条
    HdcClient = WolTcp = WolControlLock = None
    require_placement_capabilities = validate_placement = None
    WOL_AVAILABLE = False

PHONE_BUNDLE = 'com.weiv.starfriendcaptureprobe'
PHONE_PORT = 18767
LOCAL_PORT = 28767
HELPER_PATH = 'tools/phone/StarFriendCapture.hap'
MIN_API = 23
MAX_JPEG_SIZE = 8 * 1024 * 1024


class CaptureUnavailable(RuntimeError):
    """Pause automation when the approved frame or touch placement cannot be verified."""


def covered(points, window):
    """Intersect a touch point or swipe segment with a touchable window rectangle."""
    if window['touchable'] is not True:
        return False
    rect = window['rect']
    first, last = points[0], points[-1]
    entering, leaving = 0.0, 1.0
    for axis, offset, size in ((0, 'left', 'width'), (1, 'top', 'height')):
        origin, delta = first[axis], last[axis] - first[axis]
        low, high = rect[offset], rect[offset] + rect[size] - 1
        if delta == 0:
            if not low <= origin <= high:
                return False
            continue
        bounds = sorted(((low - origin) / delta, (high - origin) / delta))
        entering, leaving = max(entering, bounds[0]), min(leaving, bounds[1])
        if entering > leaving:
            return False
    return True


class GardenCapture:
    def __init__(self, device, root, data, stop, log, star_bundle):
        self.device, self.root, self.data = device, root, data
        self.stop, self.log, self.star_bundle = stop, log, star_bundle
        self.target = device.device
        self.size = device.screen_size
        self.token = secrets.token_hex(24)
        self.hdc = HdcClient(device.hdc, threading.Event())
        self.finished = threading.Event()
        self.forward_created = False
        self.launched = False
        self.ready = False
        self.keepalive = None
        self.window_ids = ()
        self.failure = None

    def verify_target(self):
        if not self.target or self.device.device != self.target or self.device.screen_size != self.size:
            raise CaptureUnavailable('防烧屏兼容模式的设备或截图尺寸已变化，请重新连接并启动种植。')

    @contextmanager
    def wol(self, *, exclusive=False):
        from wol_notifications import NOTIFICATION_FORWARD_PORT, ensure_wol_forward

        def connect():
            self.verify_target()
            self.hdc.target(self.target)
            ensure_wol_forward(self.hdc, self.target)
            return WolTcp(threading.Event(), port=NOTIFICATION_FORWARD_PORT)

        if exclusive:
            with WolControlLock(self.data):
                tcp = connect()
                try:
                    yield tcp
                finally:
                    tcp.close()
        else:
            tcp = connect()
            try:
                yield tcp
            finally:
                tcp.close()

    @staticmethod
    def placement(response):
        state = validate_placement(response)
        if response['enabledCount'] == 0 and not state['observations'] and not state['errors']:
            return state
        if not state['placementVerified']:
            raise CaptureUnavailable('WOL 未确认当前悬浮窗位置。请检查 WOL 的防烧屏设置。')
        return state

    @staticmethod
    def filter_ids(state):
        windows = state['observations']
        if any(item['kind'] == 'panel' for item in windows):
            raise CaptureUnavailable('请关闭手机上的 WOL 防烧屏设置浮层，再启动种植。')
        if any(not 0 < item['id'] <= 2147483647 for item in windows) or len(windows) > 64:
            raise CaptureUnavailable('WOL 窗口编号无效，请重新启动种植。')
        return tuple(sorted(item['id'] for item in windows))

    def request(self, operation):
        if operation != 'stop':
            self.verify_target()
        elif self.device.device != self.target:
            raise CaptureUnavailable('采集设备已变化。')
        with socket.create_connection(('127.0.0.1', LOCAL_PORT), timeout=7) as connection:
            connection.sendall(f'{self.token} {operation}\n'.encode('ascii'))
            with connection.makefile('rb') as stream:
                header = stream.readline(90).decode('ascii', errors='replace').rstrip('\r\n')
                if operation != 'frame':
                    if not re.fullmatch('[a-z0-9_]+', header):
                        raise CaptureUnavailable('采集助手未确认当前会话，请重新启动种植。')
                    return header
                match = re.fullmatch(r'jpeg ([0-9]{1,8})', header)
                if not match or not 0 < int(match[1]) <= MAX_JPEG_SIZE:
                    raise CaptureUnavailable('手机端未返回新鲜的过滤画面，请确认鸿蒙星空仍在前台并重新启动种植。')
                length = int(match[1])
                jpeg = stream.read(length)
                if len(jpeg) != length:
                    raise CaptureUnavailable('手机端返回的过滤画面不完整，请重新启动种植。')
        with Image.open(BytesIO(jpeg)) as image:
            if image.format != 'JPEG' or image.size != self.size:
                raise CaptureUnavailable('手机端过滤画面的格式或尺寸已变化，请保持竖屏并重新启动种植。')
            return image.convert('RGB')

    def start(self):
        from wol_notifications import _require_loopback

        if self.ready:
            self.verify_target()
            return
        if self.finished.is_set():
            raise CaptureUnavailable('采集会话已结束，请重新启动种植。')
        try:
            self.verify_target()
            if not isinstance(self.size, tuple):
                raise CaptureUnavailable('请先连接手机并确认竖屏画面。')
            api = self.device.command('shell', 'param', 'get', 'const.ohos.apiversion', timeout=8).strip()
            if not api.isdecimal() or int(api) < MIN_API:
                raise CaptureUnavailable(f'防烧屏兼容模式需要鸿蒙 API {MIN_API} 或以上。')
            with self.wol(exclusive=True) as tcp:
                require_placement_capabilities(tcp.request('ping'))
                self.window_ids = self.filter_ids(self.placement(tcp.request('status')))
            if self.stop.is_set():
                raise CaptureUnavailable('种植已暂停。')
            self.forward_created = self.hdc.forward(self.target, local_port=LOCAL_PORT, remote_port=PHONE_PORT)
            _require_loopback(LOCAL_PORT)
            # Start a new OS-authorized session for this task and pin its token to this target.
            self.device.command('shell', 'aa', 'force-stop', PHONE_BUNDLE, timeout=8, check_output=False)
            if not self.device.command('shell', 'bm', 'dump', '-n', PHONE_BUNDLE, timeout=8, check_output=False).lstrip().startswith(PHONE_BUNDLE):
                helper = self.root / HELPER_PATH
                if not helper.is_file():
                    raise CaptureUnavailable('缺少随包的星空采集助手 HAP。请用包含采集助手的发布包。')
                try:
                    self.device.command('install', str(helper), timeout=50)
                except Exception as exc:
                    raise CaptureUnavailable(f'安装手机采集助手失败。请确认调试授权与 HAP 签名适用于这台手机：{exc}') from exc
            if self.stop.is_set():
                raise CaptureUnavailable('种植已暂停。')
            self.launched = True
            self.device.command('shell', 'aa', 'start', '-a', 'EntryAbility', '-b', PHONE_BUNDLE,
                                '--ps', 'token', self.token, '--ps', 'size', f'{self.size[0]}x{self.size[1]}',
                                '--ps', 'ids', ','.join(map(str, self.window_ids)) or '-', timeout=10)
            self.log(f'正在等待手机授权屏幕采集（{self.size[0]}×{self.size[1]}，排除 {len(self.window_ids)} 个 WOL 窗口）。请点击手机上的「授权屏幕采集」并确认系统提示。')
            deadline = time.monotonic() + 100
            while not self.stop.is_set() and time.monotonic() < deadline:
                try:
                    state = self.request('status')
                except OSError:
                    self.stop.wait(.6)
                    continue
                if state == 'active':
                    self.device.start_star_service()
                    self.ready = True
                    self.keepalive = threading.Thread(target=self.keep_in_background, daemon=True)
                    self.keepalive.start()
                    self.log('防烧屏兼容模式已启动。种植识别使用过滤后的手机画面。')
                    return
                if state not in ('ready', 'permission', 'preparing'):
                    raise CaptureUnavailable(f'手机未启用后台采集（{state}）。请确认系统授权后重新启动种植。')
                self.stop.wait(.5)
            raise CaptureUnavailable('等待手机屏幕采集授权已结束，请重新启动种植。')
        except Exception as exc:
            self.close()
            if isinstance(exc, CaptureUnavailable):
                raise
            raise CaptureUnavailable(f'防烧屏兼容模式启动失败：{exc}') from exc

    def keep_in_background(self):
        while not self.finished.wait(25):
            try:
                state = self.request('status')
                if state != 'active' and not self.finished.is_set():
                    self.failure = CaptureUnavailable(f'手机屏幕采集已结束（{state}），请重新启动种植并授权。')
                    return
            except (OSError, CaptureUnavailable):
                # A transient link failure may recover before the next operation.
                pass

    def verify_foreground(self):
        self.verify_target()
        if self.failure is not None:
            raise self.failure
        if self.stop.is_set():
            raise CaptureUnavailable('种植已暂停。')
        if self.star_bundle not in self.device.foreground_bundles():
            raise CaptureUnavailable('鸿蒙星空未处于前台，请回到花园后重新启动种植。')

    def verify_windows(self, tcp):
        state = self.placement(tcp.request('status'))
        if self.filter_ids(state) != self.window_ids:
            raise CaptureUnavailable('WOL 窗口已变化，请重新启动种植以更新屏幕过滤范围。')
        return state

    def screenshot(self):
        try:
            self.verify_foreground()
            with self.wol() as tcp:
                self.verify_windows(tcp)
                image = self.request('frame')
                self.verify_windows(tcp)
            self.verify_foreground()
            return image
        except CaptureUnavailable as exc:
            self.failure = exc
            raise
        except Exception as exc:
            self.failure = CaptureUnavailable(f'无法验证防烧屏过滤画面：{exc}')
            raise self.failure from exc

    @contextmanager
    def input_guard(self, points):
        sending = False
        try:
            with self.wol(exclusive=True) as tcp:
                state = self.verify_windows(tcp)
                if self.request('status') != 'active':
                    raise CaptureUnavailable('手机屏幕采集已结束，请重新启动种植并授权。')
                self.verify_foreground()
                if any(covered(points, item) for item in state['observations']):
                    if state['requestedPlacement'] != 'restored':
                        raise CaptureUnavailable('悬浮窗位置异常，暂缓点击。')
                    try:
                        # Restore even if the setPlacement request was sent but its reply was lost.
                        hidden = self.placement(tcp.request('setPlacement', placement='offscreen'))
                        if (self.filter_ids(hidden) != self.window_ids or hidden['requestedPlacement'] != 'offscreen'
                                or any(item['touchable'] for item in hidden['observations'])):
                            raise CaptureUnavailable('未确认挡住目标的悬浮窗已让开，取消本次操作。')
                        self.verify_foreground()
                        sending = True
                        yield
                    finally:
                        try:
                            # Reconnect if the first TCP connection was interrupted.
                            restored = self.placement(tcp.request('setPlacement', placement='restored',
                                                                  before_write=self.verify_target))
                            if restored['requestedPlacement'] != 'restored':
                                raise CaptureUnavailable('WOL 未返回恢复回执。')
                        except Exception as exc:
                            raise CaptureUnavailable(f'悬浮窗恢复未确认，请检查手机 WOL，并核对本次操作结果：{exc}') from exc
                else:
                    sending = True
                    yield
        except CaptureUnavailable as exc:
            self.failure = exc
            raise
        except Exception as exc:
            if sending:
                raise
            self.failure = CaptureUnavailable(f'未确认触摸目标的悬浮窗状态，请检查手机后再启动：{exc}')
            raise self.failure from exc

    def close(self, *, replaced=False):
        if self.finished.is_set():
            return
        self.finished.set()
        try:
            if not replaced and self.launched and self.device.device == self.target:
                try:
                    if self.request('stop') != 'stopped':
                        raise CaptureUnavailable('手机未确认结束采集。')
                except (OSError, CaptureUnavailable):
                    self.device.command('shell', 'aa', 'force-stop', PHONE_BUNDLE, timeout=8)
        except Exception as exc:
            self.log(f'采集助手停止未确认，可从手机系统录屏提示主动停止：{exc}')
        finally:
            if self.forward_created and (replaced or self.device.device == self.target):
                try:
                    rule = (f'tcp:{LOCAL_PORT}', f'tcp:{PHONE_PORT}')
                    if replaced:
                        mapping = self.hdc.run('fport', 'ls', target=self.target, timeout=2)
                        owns_forward = any(self.target in fields and '[Reverse]' not in fields and
                                           tuple(field for field in fields if field.startswith('tcp:')) == rule
                                           for line in mapping.splitlines() if (fields := line.split()))
                    else:
                        owns_forward = True
                    if owns_forward:
                        self.hdc.run('fport', 'rm', *rule, target=self.target, timeout=2 if replaced else 8)
                except Exception as exc:
                    self.log(f'清理采集助手端口转发未确认：{exc}')
            self.ready = False
            self.hdc.close()
