"""Single-device extreme farming coordinator. Never calls the ordinary planting coordinator.

Caller holds FarmRunLock for the entire lifecycle, including profile binding.
Profiles and write-ahead receipts live under data/extreme_farm, never assets.
"""
from dataclasses import dataclass
from pathlib import Path
from contextlib import contextmanager
import json
import math
import re
from subprocess import SubprocessError
import time

from farm import FarmRunner, FarmStopped
from friend_icons import IconLibrary
from garden_control import close_star_after_planting

BUNDLE = 'com.atomicservice.6917586830203553346'


class ExtremeUnavailable(FarmStopped):
    pass


class ExtremeConfigurationError(ExtremeUnavailable):
    """Requires binding/correct device or reconciliation in the other mode."""
    pass


def _root(data):
    return Path(data) / 'extreme_farm'


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    temporary.replace(path)


def assert_no_extreme_pending(data):
    if (_root(data) / 'pending.json').exists():
        raise ExtremeUnavailable('极限种植有待确认批次；请先用极限种植复查，普通模式不会重发。')


def _normal_clear(data):
    if (Path(data) / 'farm_pending.json').exists():
        raise ExtremeConfigurationError('普通种植有待确认批次；请先在普通种植完成复查。')


def _identity(device):
    fingerprint = device.device_fingerprint()
    size = getattr(device, 'screen_size', None)
    if (not isinstance(fingerprint, str) or not re.fullmatch('[0-9a-f]{64}', fingerprint)
            or not isinstance(size, tuple) or len(size) != 2
            or any(type(n) is not int or n <= 0 for n in size)):
        raise ExtremeConfigurationError('未获得可信的手机身份与屏幕尺寸。')
    device.verified_fingerprint = fingerprint
    return fingerprint, list(size)


def bind_profile(data, device, probe_point=(425, 1179), plot_count=24):
    """Explicit user-approved binding, under FarmRunLock. Does not erase receipts."""
    _normal_clear(data)
    assert_no_extreme_pending(data)
    fingerprint, size = _identity(device)
    if size != [1260, 2844]:
        raise ExtremeConfigurationError('极限种植当前仅支持 1260×2844 竖屏，未保存绑定。')
    if (len(probe_point) != 2 or any(type(n) not in (int, float) or not math.isfinite(n) for n in probe_point)
            or not 0 < probe_point[0] < 852 or not 0 < probe_point[1] < 1920
            or type(plot_count) is not int or not 1 <= plot_count <= 24):
        raise ValueError('固定落点或地块数量无效。')
    profile = dict(version=1, fingerprint=fingerprint, size=size,
                   probe=list(probe_point), plots=plot_count)
    _write(_root(data) / 'profile.json', profile)
    return profile


@dataclass(frozen=True)
class ExtremeResult:
    next_check_seconds: float
    elapsed_seconds: float
    screenshots: int
    state: str
    order_seconds: float | None = None


class _Primitives(FarmRunner):
    """Only narrow input/recognition helpers; all orchestration belongs below."""
    def screenshot(self, **kwargs):
        self.owner._check()
        with self.owner.measure('screenshots'):
            result = None
            # Full-resolution first capture verifies viewport each cycle. Only
            # follow-up frames use the isolated on-wire resize helper.
            if self.owner.captures and not getattr(self.owner, '_compact_failed', False):
                from extreme_capture import capture_extreme_frame
                self.last_capture_started = time.monotonic()
                try:
                    result = capture_extreme_frame(self.device, self.data, **kwargs)
                except (OSError, ValueError, RuntimeError, SubprocessError) as exc:
                    self.owner._compact_failed = True
                    self.owner.log(f'极限种植：压缩截图未成功，本轮回到原尺寸取图：{exc}')
                if result is not None:
                    self.last_image = result
                    self._probe_capture = None
                    self.vision.positions = self.device.page_positions('farm')
                    self.vision.seedbar_positions = self.device.page_positions('farm_seedbar')
                    self.vision.outfit_positions_provider = getattr(self.device, 'farm_outfit_positions', None)
            if result is None:
                result = super().screenshot(**kwargs)
        self.owner._check()
        if result.size != tuple(self.owner.profile['size']):
            raise ExtremeConfigurationError('截图尺寸与极限模式的已绑定手机不一致。')
        self.owner.captures += 1
        timing = getattr(self.device, 'last_screenshot_timing', None)
        if timing:
            self.owner.log(f'极限截图 HDC 分段：{timing}')
        return result

    def popup_countdown_text(self, image):
        with self.owner.measure('countdown_ocr'):
            return super().popup_countdown_text(image)

    def popup_text(self, image):
        with self.owner.measure('countdown_ocr'):
            return super().popup_text(image)


class ExtremeFarmEngine:
    def __init__(self, device, assets, data, crop_name, minutes, seed_template, stop, log,
                 *, seedbar_scroll_speed=800, click_interval=.05, on_metrics=None):
        self.device, self.data, self.stop, self.log = device, Path(data), stop, log
        self.on_metrics = on_metrics
        self.home = _root(data)
        self.pending = self.home / 'pending.json'
        self.metrics = {}
        self.captures = 0
        self.runner = _Primitives(device, assets, self.home, crop_name, minutes,
                                  seed_template, stop, log, device_batch=True,
                                  click_interval=click_interval,
                                  seedbar_scroll_speed=seedbar_scroll_speed)
        self.runner.owner = self
        self.order_assets = Path(assets).parent / 'orders'

    @contextmanager
    def measure(self, stage):
        begin = time.perf_counter()
        try:
            yield
        finally:
            self.metrics[stage] = self.metrics.get(stage, 0.) + time.perf_counter() - begin

    def _check(self):
        if self.stop.is_set():
            raise FarmStopped('已暂停极限种植。')
        if self.device.screen_size != tuple(self.profile['size']):
            raise ExtremeConfigurationError('屏幕尺寸变化；不使用极限模式固定点。')
        if self.device.device != self.target:
            raise ExtremeConfigurationError('HDC 目标变化；不使用极限模式固定点。')

    def _foreground(self):
        self._check()
        if set(self.device.foreground_bundles()) != {BUNDLE}:
            raise ExtremeUnavailable('未确认鸿蒙星空独占前台，不发送触摸。')

    def _profile(self):
        _normal_clear(self.data)
        try:
            profile = json.loads((self.home / 'profile.json').read_text(encoding='utf-8'))
            fingerprint, size = _identity(self.device)
            if profile['version'] != 1 or profile['fingerprint'] != fingerprint or profile['size'] != size:
                raise ValueError('identity')
            point = profile['probe']
            if (len(point) != 2 or any(type(n) not in (int, float) or not math.isfinite(n) for n in point)
                    or not 0 < point[0] < 852 or not 0 < point[1] < 1920
                    or type(profile['plots']) is not int or not 1 <= profile['plots'] <= 24):
                raise ValueError('geometry')
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ExtremeConfigurationError('请先明确绑定本机的极限种植配置；身份或尺寸不匹配。') from exc
        self.profile = profile
        self.target = self.device.device

    def _fast_home(self, frame):
        """Check the two navigation badges in their known bands, not the plots."""
        vision = self.runner.vision
        icons = getattr(vision, 'icons', None)
        if isinstance(icons, IconLibrary) and (icons.versions('go_space') or icons.versions('return_garden')):
            # Let the usual garden_page check resolve and cross-check live versions.
            return False
        home, _ = vision.match(frame[265:1010, 80:772], vision.go_space)
        space, _ = vision.match(frame[1390:1880, 175:677], vision.return_garden)
        return home >= .88 and space < .88

    def _probe(self, image):
        self._check()
        if image.size != tuple(self.profile['size']):
            raise ExtremeUnavailable('当前截图尺寸不匹配绑定配置。')
        with self.measure('page_guard'):
            proof = getattr(self, '_opening_frame', None)
            cached = proof is not None and proof[0] is image
            frame = proof[1] if cached else self.runner.vision.bgr(image)
            if ((not cached and not self._fast_home(frame)
                 and self.runner.garden_page(image, normalized_frame=frame)[0] != 'garden')
                    or not self.runner.vision.clear_garden_frame(image, frame, anchor_confirmed=True)
                    or self.runner.is_reward_popup(image)):
                raise ExtremeUnavailable('当前不是无遮挡的自己花园，退出后自动复查，不盲点。')
        # The bound interior point is independent of crop colour and soil.
        # A single tap is reversible; only the resulting game panel can
        # authorize a batch. Never guess another tap through an unknown panel.
        with self.measure('probe_touch'):
            self.runner.click(tuple(self.profile['probe']))
        self.runner.wait(.25)
        try:
            return self.runner.read_plot_response(max_frames=2)
        except FarmStopped as exc:
            if self.stop.is_set():
                raise
            raise ExtremeUnavailable(f'极限抽查的游戏回执未确认：{exc}') from exc

    def _batch(self, phase, point):
        self._foreground()
        if self.pending.exists():
            raise ExtremeUnavailable('存在未确认批次，不重发。')
        record = dict(version=1, fingerprint=self.profile['fingerprint'], size=self.profile['size'],
                      crop=self.runner.crop_name, phase=phase, count=self.profile['plots'], sent_at=time.time())
        _write(self.pending, record)  # Durable before any dispatch, including ambiguous transport failure.
        self.runner.phase = 'sow' if phase == 'sow' else 'harvest'
        with self.measure('hdc_batch'):
            try:
                self.runner.click_batch_on_device(point, self.profile['plots'])
            except FarmStopped as exc:
                if self.stop.is_set():
                    raise
                raise ExtremeUnavailable(f'批量触摸结果未确认，保留记录，不重发：{exc}') from exc
        record['receipt'] = 'complete-touch-events-not-game-result'
        _write(self.pending, record)

    def _resolve(self, state):
        if not self.pending.exists():
            return
        try:
            record = json.loads(self.pending.read_text(encoding='utf-8'))
            if not isinstance(record, dict):
                raise ValueError('not an object')
        except (OSError, ValueError) as exc:
            raise ExtremeConfigurationError('极限种植待确认记录损坏，保留文件，不重发。') from exc
        if (record.get('fingerprint') != self.profile['fingerprint'] or record.get('size') != self.profile['size']
                or record.get('crop') != self.runner.crop_name or record.get('count') != self.profile['plots']):
            raise ExtremeConfigurationError('待确认批次的设备或作物不一致，不重放。')
        expected = {'harvest': {'empty'}, 'sow': {'growing'}}.get(record.get('phase'), set())
        sent = record.get('sent_at')
        if (state == 'mature' and record.get('phase') == 'sow' and type(sent) in (int, float)
                and math.isfinite(sent) and time.time() - sent >= self.runner.minutes * 60):
            expected.add('mature')
        if record.get('receipt') != 'complete-touch-events-not-game-result' or state not in expected:
            raise ExtremeUnavailable('上批结果仍不确定，保留记录，只退出后复查，不补发触摸。')
        self.pending.unlink()
        self.log('极限种植：当前抽查符合上批预期；这不是逐地块验收，不重发原批次。')

    def _orders(self, image, observed_at=None):
        # No step()/recount(): those APIs may navigate or submit. Timer only.
        cache = self.home / 'order_timer.json'
        try:
            saved = json.loads(cache.read_text(encoding='utf-8'))
            remaining = saved['due'] - time.time()
            if (saved.get('fingerprint') == self.profile['fingerprint']
                    and 0 < remaining < 86400):
                self.log(f'极限种植：沿用已读取订单倒计时，剩余 {remaining:.0f} 秒。')
                return remaining
        except (OSError, ValueError, TypeError, KeyError):
            pass
        try:
            from garden_orders import GardenOrders
            with self.measure('orders_readonly'):
                orders = GardenOrders(self.runner, self.order_assets, lambda *args: None)
                frame = orders.vision.frame(image)
                state, crop = orders.read_bubble(frame)
                if state == 'timer':
                    seconds = orders.read_timer(crop)
                    due = (time.time() if observed_at is None else observed_at) + seconds
                    _write(cache, dict(fingerprint=self.profile['fingerprint'], due=due))
                    self.log(f'极限种植：订单剩余 {seconds} 秒（只读，不提交）。')
                    return max(0., due-time.time())
                self.log(f'极限种植：订单状态 {state}（只读，不提交）。')
        except FarmStopped as exc:
            if self.stop.is_set():
                raise
            self.log(f'极限种植：订单未确认，不阻塞已确认的作物计时：{exc}')
        except Exception as exc:
            self.log(f'极限种植：本轮订单未读清，不阻塞收种：{exc}')
        return None

    def _open_game(self):
        self._check()
        bundles = set(self.device.foreground_bundles())
        if bundles == {BUNDLE}:
            return False
        if BUNDLE in bundles:
            raise ExtremeUnavailable('鸿蒙星空不是独占前台，不操作。')
        self.device.start_star_service()
        self.runner.wait(.8)
        return True

    def _ready_garden_frame(self, cold):
        self._opening_frame = None
        with self.measure('startup_page'):
            attempts = 6 if cold else 3
            for attempt in range(attempts):
                image = self.runner.screenshot()
                frame = self.runner.vision.bgr(image)
                if (self._fast_home(frame)
                        or (attempt == attempts - 1 and self.runner.garden_page(
                            image, normalized_frame=frame)[0] == 'garden')):
                    if cold:
                        # Never query the expensive control tree on animation
                        # frames; verify exclusive focus before any touch.
                        self._foreground()
                    self._opening_frame = (image, frame)
                    return image
                if attempt + 1 < attempts:
                    self.runner.wait(.65 if cold else .4)
        raise ExtremeUnavailable('启动后未确认自己的花园，未点击。')

    def check_orders(self, publish=None):
        """Explicit read-only quantity scan, not on the fast crop path.

        Caller owns the same FarmRunLock. This may open/scroll/close the orders
        panel, but manual=True and can_submit=False forbid submission.
        """
        from garden_orders import GardenOrders
        self.metrics, self.captures = {}, 0
        self._compact_failed = False
        self._profile()
        cold = self._open_game()
        try:
            image = self._ready_garden_frame(cold)
            orders = GardenOrders(self.runner, self.order_assets, publish or self.log)
            with self.measure('orders_count'):
                orders.step(image, self.runner.last_capture_started, manual=True, can_submit=lambda: False)
        finally:
            if cold:
                close_star_after_planting(self.device, self.log, False)
        count = orders.count
        if count is None:
            raise ExtremeUnavailable('订单数量尚未确认，不能用缓存猜测。')
        return dict(total=count.total, ready=count.ready, refreshing=count.refreshing,
                    next_check_seconds=max(0., orders.due-time.monotonic()))

    def run_cycle(self):
        started = time.perf_counter()
        self.metrics, self.captures = {}, 0
        self._compact_failed = False
        opened = False
        try:
            with self.measure('identity'):
                self._profile()
            with self.measure('open'):
                cold = self._open_game()
                opened = True
            image = self._ready_garden_frame(cold)
            # Delay optional order work until after input; don't age click evidence
            # while doing broad bubble recognition on a previously captured image.
            order_image, order_observed_at = image, time.time()
            state, image, basket = self._probe(image)
            self._resolve(state)
            if state == 'mature':
                self._batch('harvest', basket)
                self.runner.wait(.25)
                state, image, _ = self._probe(self.runner.screenshot())
                self._resolve(state)
            if state == 'empty':
                with self.measure('seed_selection'):
                    point, image = self.runner.crop_position(image)
                self._batch('sow', point)
                self.runner.wait(.25)
                state, image, _ = self._probe(self.runner.screenshot())
                self._resolve(state)
            if state != 'growing' or self.runner.observed_maturity_at is None:
                raise ExtremeUnavailable('尚未读到有效作物倒计时，退出后复查。')
            order_seconds = self._orders(order_image, order_observed_at)
            remaining = max(1., self.runner.observed_maturity_at - time.time())
            _write(self.home / 'state.json', dict(crop=self.runner.crop_name,
                   maturity_at=self.runner.observed_maturity_at, updated_at=time.time()))
        finally:
            if opened:
                with self.measure('close'):
                    close_star_after_planting(self.device, self.log, False)
            elapsed = time.perf_counter() - started
            payload = dict(self.metrics, total=elapsed, screenshots_count=self.captures)
            self.log(f'极限种植本轮耗时 {elapsed:.2f} 秒，截图 {self.captures} 张；分段 {self.metrics}')
            if self.on_metrics:
                self.on_metrics(payload)
        return ExtremeResult(max(1., self.runner.observed_maturity_at-time.time()), elapsed,
                             self.captures, state, order_seconds)
