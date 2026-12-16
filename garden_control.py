"""One device owner coordinates crop deadlines, friends and error recovery."""
import math
import subprocess
import threading
import time

from farm import (FRIEND_REFRESH_SPEED, FarmBatchConflict, FarmDeviceLocked, FarmNeedsReview, PanelRecognitionConflict, FarmRunner, FarmStopped, GardenCalibrationRequired, GardenPositionUnavailable, GardenReturnRequired, PostBatchGardenUnavailable, ProbeLandingUnconfirmed, SeedBarUnavailable, STAR_BUNDLE,
                  runner_next_check_seconds, run_scheduled_cycle)
from crops import ALL_FRIEND_CROPS
from garden_capture import CaptureUnavailable
from garden_alerts import connection_help, failure_help, is_connection_failure
from garden_orders import OrderPanelBlocked, OrderScrollUnconfirmed, OrderViewUnavailable


CONNECTION_CHECK_INTERVAL = 30
CONNECTION_CHECK_TIMEOUT = 5
CONNECTION_CHECK_DEADLINE_MARGIN = 15
OFFLINE_REMINDER_LEAD = 10
RECOVERY_INTERVAL = 60
POST_BATCH_RECOVERY_INTERVAL = 3
PROBE_RECHECK_INTERVAL = 8
RECOVERY_BACKOFF = 300
ORDER_RECHECK_INTERVAL = 10
WIRELESS_ROUND_LIMIT = 3
WIRELESS_ROUND_SECONDS = 15
STAR_CLOSE_MIN_IDLE_SECONDS = 60
MANUAL_PREPARE_SECONDS = 25
MANUAL_QUEUE_TIMEOUT = 60
MANUAL_RESUME_MARGIN = 6
MANUAL_RESTORE_SECONDS = 8
FRIEND_REFRESH_INTERVAL_SECONDS = 120
RUNTIME_KEYS = ('orders_enabled', 'order_interval_ms', 'click_interval_ms', 'device_batch', 'friend_interval_ms', 'grid_model_beta',
                'slow_mode', 'order_scroll_speed', 'seedbar_scroll_speed', 'friend_refresh_speed', 'friend_crop',
                'friend_fast_mode', 'friend_crop_probe', 'local_seedbar_model', 'friend_refresh_interval_seconds',
                'friend_high_record', 'local_model_diagnostics')


def conflict_delay(attempts):
    return (PROBE_RECHECK_INTERVAL, RECOVERY_INTERVAL, RECOVERY_BACKOFF)[min(attempts, 2)]


def high_start_seconds(value):
    if not value:
        return None
    try:
        hour, minute = value.split(':')
        if (len(hour) in (1, 2) and len(minute) == 2 and hour.isdecimal() and minute.isdecimal()
                and int(hour) < 24 and int(minute) < 60):
            return int(hour) * 3600 + int(minute) * 60
    except (AttributeError, ValueError):
        pass
    raise ValueError('请按 24 小时制填写高阶好友开始时间，例如 03:00。')


def high_start_wait(seconds):
    if not seconds:
        return 0
    return max(0, seconds - (time.time() + 8 * 3600) % 86400)


def high_wait_text(snapshot):
    if snapshot.get('limit_from_list'):
        return snapshot['reason']
    due = snapshot.get('next_run_at')
    if due is None:
        return ''
    remaining = max(0, math.ceil(due - time.time()))
    hours, rest = divmod(remaining, 3600)
    minutes, seconds = divmod(rest, 60)
    label = snapshot.get('countdown_label', '下轮采集')
    return f'高阶好友 · {label} {hours:02d}:{minutes:02d}:{seconds:02d}'


def check_time(remaining, wall_now):
    deadline = time.localtime(wall_now + remaining)
    crosses_date = deadline[:3] != time.localtime(wall_now)[:3]
    return time.strftime('%Y-%m-%d %H:%M:%S' if crosses_date else '%H:%M:%S', deadline)


def farm_check_message(remaining, wall_now, orders_enabled=True, *, elapsed, retry=False):
    scheduled = check_time(remaining, wall_now)
    minutes, seconds = divmod(math.ceil(remaining), 60)
    wait = (f'{minutes}分' if minutes else '') + f'{seconds}秒'
    action = '复查' if retry else '检查'
    detail = '' if retry else ('，订单独立计时' if orders_enabled else '，自动订单已关闭')
    return f'下次种植{action} {scheduled}（{wait}后），本次耗时 {elapsed:.1f} 秒{detail}。'


class ManualPhoneRequest:
    def __init__(self, work, report, seconds, prepare=None, restore=None, *, repair_garden=False):
        self.work = work
        self.report = report
        self.seconds = seconds
        self.prepare = prepare
        self.restore = restore
        self.repair_garden = repair_garden
        self.expires = time.monotonic() + MANUAL_QUEUE_TIMEOUT
        self.ready = threading.Event()
        self.confirmed = False

    def answer(self, confirmed):
        self.confirmed = confirmed
        self.ready.set()


class GardenControl:
    def __init__(self, stop_all):
        self.stop_all = stop_all
        self.farm_enabled = threading.Event()
        self.friend_enabled = threading.Event()
        self.friend_limit_reached = False
        self.limit_recheck = threading.Event()
        self.friend_limit_from_list = False
        self.high_start = None
        self.pausing_tasks = set()
        self.wake = threading.Event()
        self.lock = threading.Lock()
        self.farm_config = None
        self.farm_generation = 0
        self.friend_generation = 0
        self._high_friend_coordinator = None
        self.runtime = {}
        self.auto_recover = True
        self.closing = False
        self.order_count_requested = threading.Event()
        self.accepts_wireless_reconnect = False
        self.wireless_request = None
        self.accepts_wol_pairing = False
        self.wol_pairing = None
        self.manual_phone_request = None
        self.manual_phone_device = None
        self.position_refresh_requested = threading.Event()
        self.farm_calibration_confirmed = threading.Event()

    def start_farm(self, config):
        with self.lock:
            if self.closing: raise RuntimeError('任务正在停止，请稍后再启动。')
            mode = ('high' if config.get('friend_harvest_high') else
                    'normal' if config.get('friend_harvest') else None)
            if mode and 'friends' in self.pausing_tasks:
                raise RuntimeError('好友采集正在暂停，请稍后再启动。')
            if mode == 'high' and self.friend_enabled.is_set() and self.runtime.get('friend_mode') != 'high':
                raise RuntimeError('请先暂停普通好友采集，再启动等待时采集高阶好友。')
            if mode == 'high':
                self.high_start = high_start_seconds(config.get('high_start_time'))
            elif mode and not self.friend_enabled.is_set():
                self.high_start = None
            self.farm_config = dict(config)
            self.farm_generation += 1
            self.runtime.update({key: config[key] for key in RUNTIME_KEYS if key in config})
            self.auto_recover = bool(config.get('auto_recover', True))
            self.farm_enabled.set()
            if mode:
                if not self.friend_enabled.is_set():
                    self.runtime['friend_mode'] = mode
                    self.friend_generation += 1
                self.friend_enabled.set()
        self.wake.set()

    def start_friends(self, interval_ms=100, auto_recover=True, *, refresh_speed=FRIEND_REFRESH_SPEED,
                      crop=ALL_FRIEND_CROPS, fast_mode=False, crop_probe=False,
                      refresh_interval=FRIEND_REFRESH_INTERVAL_SECONDS, mode='normal', record_high=False):
        if mode not in ('normal', 'high'):
            raise ValueError('无效的好友采集模式。')
        with self.lock:
            if self.closing: raise RuntimeError('任务正在停止，请稍后再启动。')
            current_mode = self.runtime.get('friend_mode', 'normal')
            if 'friends' in self.pausing_tasks and (mode != current_mode or mode == 'high'):
                raise RuntimeError('好友采集正在暂停，请稍后再启动。')
            if self.friend_enabled.is_set() and mode != current_mode:
                raise RuntimeError('请先暂停当前好友采集，再切换模式。')
            if not self.friend_enabled.is_set():
                self.friend_generation += 1
                self.high_start = None
            self.runtime.update(friend_interval_ms=interval_ms, friend_refresh_speed=refresh_speed,
                                friend_crop=crop, friend_fast_mode=fast_mode, friend_crop_probe=crop_probe,
                                friend_refresh_interval_seconds=refresh_interval,
                                friend_mode=mode, friend_high_record=bool(record_high))
            self.auto_recover = auto_recover
            self.friend_enabled.set()
        self.wake.set()

    def runtime_settings(self):
        with self.lock:
            return dict(self.runtime)

    def request_limit_recheck(self):
        if self.friend_limit_reached and self.friend_enabled.is_set():
            self.limit_recheck.set()
            self.wake.set()

    def schedule_text(self):
        worker = self._high_friend_coordinator
        if (not self.farm_enabled.is_set() or self.stop_all.is_set() or worker is None
                or worker.generation != self.farm_generation):
            return ''
        retry = worker.retries.get('种植')
        farm = retry[0] if retry else worker.farm_due
        now, wall = time.monotonic(), time.time()
        return '  ｜  '.join(f'{label} {check_time(due - now, wall)}'
                            for label, due in (('种植复查' if retry else '下次种植', farm),
                                               ('下次订单', worker.order_deadline()))
                            if due is not None and due > now)

    def friend_start_snapshot(self):
        with self.lock:
            return self.friend_generation, self.runtime.get('friend_mode', 'normal')

    def high_friend_runtime_snapshot(self):
        """Local UI projection; no phone I/O and no changes to the queue."""
        with self.lock:
            generation = self.friend_generation
            high = self.runtime.get('friend_mode') == 'high'
            enabled = self.friend_enabled.is_set() and not self.stop_all.is_set()
            pausing = high and 'friends' in self.pausing_tasks
            limited = self.friend_limit_reached
            from_list = self.friend_limit_from_list
            coordinator = self._high_friend_coordinator
            start_wait = high_start_wait(self.high_start) if high else 0
        empty = dict(round_active=False, ordered_pending_ids=(), current_id='', next_run_at=None)
        if not high or not enabled:
            reason = ('高阶好友采集正在暂停' if pausing else
                      '普通好友采集中' if enabled else '高阶好友采集未运行')
            return dict(empty, state='stopped', reason=reason)
        if limited:
            reason = '好友首页无剪刀，按今日满额处理，等待次日' if from_list else '今日采集已达限额，等北京时间零点后再检查'
            return dict(empty, state='waiting', reason=reason, limit_from_list=from_list)
        if start_wait and (coordinator is None or coordinator.friend_generation != generation):
            return dict(empty, state='waiting', reason='等待每日开始时间', countdown_label='距离开始',
                        next_run_at=time.time() + start_wait)
        if coordinator is None or coordinator.friend_generation != generation:
            return dict(empty, state='waiting', reason='等待高阶好友任务建立新一轮队列')
        return coordinator._high_friend_queue_view(empty)

    def configure_runtime(self, changes, crop=None, name=None):
        """Update live parameters without restarting workers or resetting deadlines."""
        with self.lock:
            self.runtime.update({key: changes[key] for key in RUNTIME_KEYS if key in changes})
            if 'auto_recover' in changes:
                self.auto_recover = bool(changes['auto_recover'])
            if ('minutes' in changes and self.farm_config and
                    self.farm_config.get('crop') == crop and self.farm_config.get('name') == name):
                self.farm_config['minutes'] = changes['minutes']
        self.wake.set()

    def task_state(self, task):
        with self.lock:
            enabled = self.farm_enabled if task == 'farm' else self.friend_enabled
            if task in self.pausing_tasks or (enabled.is_set() and self.stop_all.is_set()):
                return 'stopping'
            return 'active' if enabled.is_set() else 'idle'

    def acknowledge_pauses(self):
        with self.lock:
            self.pausing_tasks.clear()

    def pause_farm(self):
        with self.lock:
            if self.farm_enabled.is_set():
                self.pausing_tasks.add('farm')
                self.farm_enabled.clear()
        self.wake.set()

    def pause_friends(self):
        with self.lock:
            if self.friend_enabled.is_set():
                self.pausing_tasks.add('friends')
                self.friend_enabled.clear()
        self.wake.set()

    def orders_enabled(self):
        # Also queried inside close_star_if_idle while the control lock is held.
        return self.runtime.get('orders_enabled', True) is True

    def request_order_count(self):
        with self.lock:
            if self.closing:
                return False
            self.order_count_requested.set()
        self.wake.set()
        return True

    def request_wireless_reconnect(self, address):
        with self.lock:
            if not self.accepts_wireless_reconnect or self.closing or self.stop_all.is_set():
                return False
            self.wireless_request = address
        self.wake.set()
        return True

    def take_wireless_request(self):
        with self.lock:
            address, self.wireless_request = self.wireless_request, None
            return address

    def take_order_count_request(self):
        with self.lock:
            requested = self.order_count_requested.is_set()
            self.order_count_requested.clear()
            return requested

    def can_request_wol_operation(self):
        with self.lock:
            return self._can_request_wol_operation()

    def _can_request_wol_operation(self):
        return self.accepts_wol_pairing and not (self.closing or self.stop_all.is_set() or self.wol_pairing)

    def request_wol_pairing(self, work, cancelled):
        with self.lock:
            if not self._can_request_wol_operation():
                return False
            self.wol_pairing = work, cancelled
        self.wake.set()
        return True

    def take_wol_pairing(self):
        with self.lock:
            pending = self.wol_pairing
            self.wol_pairing = None
            return pending

    def request_manual_phone(self, request):
        with self.lock:
            device = self.manual_phone_device
            if (device is None or not device.device or not device.screen_size or self.closing or
                    self.stop_all.is_set() or self.manual_phone_request is not None):
                return False
            self.manual_phone_request = request
        self.wake.set()
        return True

    def finish_if_idle(self):
        with self.lock:
            if (self.farm_enabled.is_set() or self.friend_enabled.is_set() or
                    self.order_count_requested.is_set() or self.wol_pairing is not None or
                    self.manual_phone_request is not None):
                # The coordinator has finished the previous operation and can accept a new start.
                self.pausing_tasks.clear()
                return False
            self.closing = True
            return True

    def wait(self, seconds):
        if self.stop_all.is_set(): return
        self.wake.wait(max(0, min(seconds, 1)))
        self.wake.clear()


class FarmStop:
    """Stop a farm step when either the user pauses it or the app closes."""
    def __init__(self, control): self.control = control
    def is_set(self): return self.control.stop_all.is_set() or not self.control.farm_enabled.is_set()
    def wait(self, seconds):
        end = time.monotonic() + seconds
        while not self.is_set():
            remaining = end - time.monotonic()
            if remaining <= 0: return False
            self.control.stop_all.wait(min(.2, remaining))
        return True


class WirelessGardenRecovery:
    def __init__(self, device, control, history, log, on_restored):
        self.device, self.control = device, control
        self.history, self.log, self.on_restored = history, log, on_restored
        self.next_round = None
        self.tried = set()
        self.requested = ''
        self.fingerprint = None
        try:
            self.fingerprint = device.device_fingerprint()
            log(f'无线重连｜任务目标 {device.address}｜原手机 UDID 指纹 {self.fingerprint[:16]}')
        except (OSError, RuntimeError) as exc:
            log(f'无线重连｜任务目标 {device.address}｜{exc}｜断联后请重新检查连接并启动任务')

    def active(self):
        c = self.control
        return not c.stop_all.is_set() and (c.farm_enabled.is_set() or c.friend_enabled.is_set())

    def request(self, address=''):
        self.requested = address
        self.tried.clear()
        self.next_round = time.monotonic()

    def disconnect(self, error):
        if self.next_round is None:
            self.log(f'无线重连｜检测到断联 {self.device.address}｜{error}')
            self.request()

    def ready(self):
        return self.next_round is not None and self.fingerprint and time.monotonic() >= self.next_round

    def attempt(self, handoff, *, manual=False, until=None):
        started = time.monotonic()
        deadline = started + WIRELESS_ROUND_SECONDS
        if until is not None:
            deadline = min(deadline, until)
        try:
            connected = self.device.connected_tcp_targets(timeout=2)
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            self.log(f'无线重连｜读取 HDC 列表失败｜{exc}')
            connected = set()
        history = self.history()
        candidates = tuple(dict.fromkeys(filter(None, (self.requested, self.device.address, *history))))
        # A manual address wins. Otherwise prefer candidates already connected to HDC.
        ordered = sorted(candidates, key=lambda address: (address != self.requested, address not in connected))
        pending = [address for address in ordered if address not in self.tried]
        shown = '、'.join(pending) or '无'
        self.log(f'无线重连｜本轮最多 {WIRELESS_ROUND_LIMIT} 个地址、{WIRELESS_ROUND_SECONDS} 秒｜待试 {shown}')

        def cancelled():
            return not self.active() or not (manual or self.control.auto_recover)

        for address in pending[:WIRELESS_ROUND_LIMIT]:
            minimum = 3 if address in connected else 5.5
            if cancelled() or deadline - time.monotonic() < minimum:
                break
            self.tried.add(address)
            attempt_started = time.monotonic()

            def progress(message):
                self.log(f'无线重连｜{address}｜{time.monotonic() - attempt_started:.2f} 秒｜{message}')

            progress('开始验证')
            try:
                probe = self.device.probe_wireless_target(address, address in connected, self.fingerprint,
                                                          deadline, cancelled, progress)
            except (InterruptedError, OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                progress(f'未接回：{exc}')
                continue
            if cancelled():
                return False
            old = self.device.address
            handoff(probe)
            self.tried.clear()
            self.next_round = None
            self.requested = ''
            width, height = probe.screen_size
            progress(f'已接回 {old} → {address}｜截图 {width}×{height}｜UDID 指纹 {self.fingerprint[:16]}')
            self.on_restored(old, address)
            return True
        if cancelled():
            return False
        remaining = sum(address not in self.tried for address in ordered)
        delay = ORDER_RECHECK_INTERVAL if remaining else RECOVERY_BACKOFF
        self.next_round = time.monotonic() + delay
        if not remaining:
            self.tried.clear()
        self.log(f'无线重连｜本轮未接回｜{time.monotonic() - started:.2f} 秒｜未尝试 {remaining} 个｜{delay} 秒后重试，可点击立即重连')
        return False


class GardenCoordinator:
    def __init__(self, device, control, make_farm, make_friend, log, alerts=None, make_orders=None, make_capture=None,
                 *, wireless=None, offline_reminder=None, connection_restored=None, limit_data=None):
        self.limit_data = limit_data
        self.device, self.control = device, control
        self.make_farm, self.make_friend, self.log = make_farm, make_friend, log
        self.make_orders = make_orders
        self.make_capture = make_capture
        self.capture = None
        self.capture_requested = False
        self.orders = None
        self.orders_need_open = False
        self.order_retry = None
        self.order_failures = 0
        self.order_failure_stages = set()
        self.seedbar_failure_reported = False
        self.farm = None
        self.friend = None
        self.friend_needs_home = False
        self.friend_surface_mode = 'normal'
        self.high_friend_round = None
        self._high_friend_worker_active = False
        self._high_friend_phone_owner = ''
        self.friend_generation = 0
        self.generation = -1
        self.farm_due = None
        self.friend_due = 0
        self.navigation_failures = 0
        self.expected_device = getattr(device, 'device', None)
        self.wireless = wireless
        self.alerts = alerts
        self.offline_reminder = offline_reminder
        self.connection_restored = connection_restored
        self.offline_reminder_attempted = False
        self.connection_disconnected = False
        self.reminder_final_probe = False
        self.connection_check_due = None
        self.connection_failures = 0
        self.failures = {'种植': 0, '好友采集': 0}
        self.recovery_attempts = {'种植': 0, '好友采集': 0}
        self.retries = {}

    def set_farm(self):
        with self.control.lock:
            generation = self.control.farm_generation
            config = dict(self.control.farm_config or {})
        if generation != self.generation:
            self.end_capture()
            self.capture_requested = config.get('burn_in_capture', False)
            self.farm = self.make_farm(config, FarmStop(self.control))
            self.generation = generation
            self.farm_due = None
            self.connection_check_due = None
            self.connection_failures = 0
            self.retries.pop('种植', None)
            self.recovery_attempts['种植'] = 0
            self.seedbar_failure_reported = False

    def start_capture(self):
        if self.capture is not None or not self.capture_requested:
            return
        capture = self.make_capture(FarmStop(self.control))
        capture.start()
        self.capture = self.device.garden_capture = capture

    def end_capture(self, *, replaced=False):
        if self.capture is not None:
            capture, self.capture = self.capture, None
            self.device.garden_capture = None
            if replaced:
                capture.close(replaced=True)
            else:
                capture.close()

    def pause_for_capture(self, error):
        self.control.pause_farm()
        self.control.pause_friends()
        self.end_capture()
        self.order_retry = None
        self.orders = None
        self.friend = None
        self.log(f'防烧屏兼容模式已暂停花园任务。{error}')
        if self.alerts:
            self.alerts.warn('种植已暂停', str(error))

    def waiting_for_garden_position(self):
        retry = self.retries.get('种植')
        return retry is not None and isinstance(retry[1], GardenPositionUnavailable)

    @staticmethod
    def waiting_for_calibration(error):
        return (isinstance(error, GardenCalibrationRequired)
                or (isinstance(error, PostBatchGardenUnavailable)
                    and isinstance(error.__cause__, GardenCalibrationRequired)))

    @staticmethod
    def needs_manual_return(error):
        return (isinstance(error, GardenReturnRequired)
                or (isinstance(error, PostBatchGardenUnavailable)
                    and isinstance(error.__cause__, GardenReturnRequired)))

    def retry_without_touching(self, error):
        return (isinstance(error, (FarmBatchConflict, PanelRecognitionConflict, FarmDeviceLocked))
                or self.waiting_for_calibration(error) or self.needs_manual_return(error))

    def refresh_garden_positions(self):
        c = self.control
        with c.lock:
            if not (c.position_refresh_requested.is_set() or c.farm_calibration_confirmed.is_set()):
                return
            changed_pages = self.device.reload_page_positions()
            confirmed = c.farm_calibration_confirmed.is_set()
            if self.farm is not None and ('farm' in changed_pages or confirmed):
                self.farm.vision.calibrated_board = None
                self.farm.vision.last_adaptive_image = None
                self.farm.vision.verified_garden_frame = None
                self.farm.vision.rimless_reference = None
            c.position_refresh_requested.clear()
            c.farm_calibration_confirmed.clear()
            retry = self.retries.get('种植')
            if confirmed and retry is not None and self.waiting_for_calibration(retry[1]):
                self.retries.pop('种植')
                self.farm_due = time.monotonic()
                self.log('已保存地块校准，继续检查花园。')

    def order_deadline(self):
        if not self.control.orders_enabled():
            return None
        retry, orders = self.order_retry, self.orders
        if retry is not None:
            return retry[0]
        return orders.due if orders is not None else None

    def close_star_if_idle(self, *, explain=False):
        c = self.control
        with c.lock:
            config = c.farm_config or {}
            if (not config.get('close_star_after_planting') or self.orders_need_open or
                    c.farm_generation != self.generation or not c.farm_enabled.is_set() or
                    self.friend is not None or c.stop_all.is_set() or c.order_count_requested.is_set() or
                    c.manual_phone_request is not None or self.farm_due is None or
                    '种植' in self.retries):
                return
            if c.orders_enabled() and self.order_retry is not None:
                if explain:
                    self.log('等待订单复查，暂不关闭鸿蒙星空。')
                return
            deadline, task = self.farm_due, '种植'
            if self.make_orders is not None and c.orders_enabled():
                order_due = self.order_deadline()
                if order_due is None:
                    if explain:
                        self.log('尚未确认首次订单时间，暂不关闭鸿蒙星空。')
                    return
                if order_due < deadline:
                    deadline, task = order_due, '订单'
            if c.friend_enabled.is_set() and not c.friend_limit_reached:
                friend_retry = self.retries.get('好友采集')
                friend_deadline = friend_retry[0] if friend_retry else self.friend_due
                if c.high_start:
                    friend_deadline = max(friend_deadline, time.monotonic() + high_start_wait(c.high_start))
                if friend_deadline < deadline:
                    deadline, task = friend_deadline, '好友采集'
            remaining = deadline - time.monotonic()
            if remaining <= STAR_CLOSE_MIN_IDLE_SECONDS:
                if explain:
                    timing = '已到期' if remaining <= 0 else f'还有 {math.ceil(remaining)} 秒'
                    self.log(f'下次{task}检查{timing}，不超过 1 分钟，暂不关闭鸿蒙星空。')
                return
            # A timed-out HDC command may still have closed the service.
            self.orders_need_open = True
            try:
                scheduled = time.strftime('%H:%M:%S', time.localtime(time.time() + remaining))
                self.log(f'下次花园检查 {scheduled}（还有 {remaining:.0f} 秒），准备关闭鸿蒙星空。')
                close_star_after_planting(self.device, self.log, config.get('overlay_when_star_closed', False))
                return True
            except Exception as exc:
                self.log(f'关闭鸿蒙星空未确认：{exc}；将按原倒计时检查。')

    def finish_farm_cycle(self):
        self.orders_need_open = False
        if isinstance(self.farm, FarmRunner) and self.farm.deferred_countdown_frame is not None:
            image = self.farm.deferred_countdown_frame
            self.farm.deferred_countdown_frame = None
            if self.close_star_if_idle() or self.orders_need_open:
                self.log('倒计时已记录，本轮不再取图关闭倒计时面板。')
                return
            self.farm.close_overlay(image, force=True, page_only=True)
        self.service_orders(getattr(self.farm, 'last_image', None),
                            getattr(self.farm, 'last_capture_started', None))
        self.close_star_if_idle(explain=True)

    def friend_preemption_reason(self):
        c = self.control
        if not c.friend_enabled.is_set():
            return '好友采集已暂停'
        if high_start_wait(c.high_start):
            return '等待高阶好友每日开始时间'
        if c.order_count_requested.is_set():
            return '收到手动清点订单请求'
        if c.manual_phone_request is not None:
            return '收到手动手机操作请求'
        if c.farm_enabled.is_set() and c.farm_generation != self.generation:
            return '种植已重新启动'
        return None

    def ensure_friend_home(self):
        from friend_harvest import FriendHarvester

        helper = FriendHarvester(self.friend)
        if self.friend_surface_mode in ('high', 'record'):
            from friend_search import HighFriendNavigator

            HighFriendNavigator(helper).return_home()
        else:
            helper.ensure_home()

    def reopen_for_friends(self):
        if not self.orders_need_open:
            return
        self.friend.auto_open = True
        self.friend.overlay_when_star_closed = bool((self.control.farm_config or {}).get('overlay_when_star_closed'))
        try:
            self.friend.prepare_garden()
        except Exception:
            self.friend = None
            raise
        self.orders_need_open = False

    def offline_reminder_deadline(self):
        if (not self.offline_reminder or not self.connection_disconnected or
                self.offline_reminder_attempted or not self.control.farm_enabled.is_set()):
            return None
        due = min((value for value in (self.farm_due, self.order_deadline())
                   if value is not None and value > 0), default=None)
        return None if due is None else due - OFFLINE_REMINDER_LEAD

    def service_offline_reminder(self):
        deadline = self.offline_reminder_deadline()
        if deadline is None or time.monotonic() < deadline or self.control.stop_all.is_set():
            return
        self.offline_reminder_attempted = True
        with self.control.lock:
            minutes = (self.control.farm_config or {}).get('minutes')
        self.offline_reminder(self.expected_device, minutes)

    def note_connection_restored(self):
        self.connection_disconnected = False
        self.reminder_final_probe = False
        self.offline_reminder_attempted = False
        if self.connection_restored:
            self.connection_restored(self.expected_device)

    def check_wireless_connection(self):
        now = time.monotonic()
        if self.connection_check_due is not None and now < self.connection_check_due:
            return
        if any(0 <= due - now <= CONNECTION_CHECK_DEADLINE_MARGIN
               for due in (self.farm_due, self.order_deadline()) if due is not None):
            return
        self.connection_check_due = now + CONNECTION_CHECK_INTERVAL
        try:
            self.device.check_connection(self.expected_device, timeout=CONNECTION_CHECK_TIMEOUT)
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
            self.connection_failures += 1
            if self.connection_failures >= 2:
                self.note_wireless_disconnect(exc)
        else:
            self.connection_failures = 0

    def note_wireless_disconnect(self, error):
        if self.wireless is None or self.wireless.next_round is not None or not self.wireless.active():
            return
        self.connection_disconnected = True
        self.wireless.disconnect(error)
        if self.alerts and self.control.farm_enabled.is_set():
            self.alerts.warn('种植连接异常', connection_help(self.device.address))

    def defer_wireless_error(self, error):
        if self.wireless is None:
            return False
        source = error
        while source is not None:
            if is_connection_failure(source):
                self.note_wireless_disconnect(source)
                return self.wireless.next_round is not None
            source = source.__cause__
        return False

    def adopt_wireless(self, probe):
        address_changed = self.expected_device != probe.device
        size_changed = self.device.screen_size != probe.screen_size
        self.device.adopt_wireless_target(probe)
        if self.capture is not None and (address_changed or size_changed or self.capture.failure is not None):
            self.end_capture(replaced=address_changed)
        self.expected_device = probe.device
        self.friend_needs_home = self.friend is not None
        for runner in (self.farm, self.friend):
            if runner is not None:
                runner.last_image = runner.last_capture_started = None
        if self.farm is not None:
            self.farm.verify_pending_after_reconnect = True
        self.retries = {task: retry for task, retry in self.retries.items() if not is_connection_failure(retry[1])}
        if self.order_retry is not None and is_connection_failure(self.order_retry[1]):
            self.order_retry = None
        self.orders_need_open = self.orders_need_open or self.orders is not None
        self.connection_check_due = time.monotonic() + CONNECTION_CHECK_INTERVAL
        self.connection_failures = 0

    def service_wireless(self):
        recovery = self.wireless
        c = self.control
        if recovery is None:
            return False
        if not recovery.active():
            if recovery.next_round is not None:
                c.take_order_count_request()
                pairing = c.take_wol_pairing()
                if pairing is not None:
                    pairing[1]()
                return True
            return False
        requested = c.take_wireless_request()
        if requested is not None:
            recovery.request(requested)
        if recovery.next_round is None:
            self.check_wireless_connection()
        if recovery.next_round is None:
            return False
        if (not c.auto_recover and requested is None) or not recovery.fingerprint:
            self.service_offline_reminder()
            reminder_at = self.offline_reminder_deadline()
            if reminder_at is not None:
                c.wait(max(0, min(1, reminder_at - time.monotonic())))
                return True
            reason = ('自动恢复已关闭' if not c.auto_recover else '原手机 UDID 不可用，请检查连接后重新启动')
            self.log(f'无线重连｜{reason}｜花园任务已暂停')
            c.pause_farm()
            c.pause_friends()
            return True
        self.service_offline_reminder()
        reminder_at = self.offline_reminder_deadline()
        if reminder_at is not None:
            remaining = reminder_at - time.monotonic()
            if 6 <= remaining <= 15 and not self.reminder_final_probe:
                # Backoff must not hide a recovered connection near the deadline.
                self.reminder_final_probe = True
                # A manual request has already bypassed backoff.
                if requested is None:
                    recovery.request(self.device.address)
        if recovery.ready() and (reminder_at is None or reminder_at - time.monotonic() >= 6):
            had_capture = self.capture is not None
            if recovery.attempt(self.adopt_wireless, manual=requested is not None, until=reminder_at):
                self.note_connection_restored()
                if had_capture and self.capture is None and c.farm_enabled.is_set() and not c.stop_all.is_set():
                    try:
                        self.start_capture()
                    except CaptureUnavailable as exc:
                        self.pause_for_capture(exc)
                        return True
                return False
        self.service_offline_reminder()
        reminder_at = self.offline_reminder_deadline()
        c.wait(1 if reminder_at is None else max(0, min(1, reminder_at - time.monotonic())))
        return True

    def check_waiting_connection(self):
        now = time.monotonic()
        reminder_at = self.offline_reminder_deadline()
        final_probe = (reminder_at is not None and not self.reminder_final_probe and
                       CONNECTION_CHECK_TIMEOUT < reminder_at - now <= 15)
        if final_probe:
            self.reminder_final_probe = True
        else:
            if self.connection_check_due is None or now < self.connection_check_due:
                return
            order_due = self.order_deadline()
            deadline = self.farm_due if order_due is None or order_due <= 0 else min(self.farm_due, order_due)
            if deadline - now <= CONNECTION_CHECK_DEADLINE_MARGIN:
                return
        self.connection_check_due = now + CONNECTION_CHECK_INTERVAL
        try:
            self.device.check_connection(self.expected_device, timeout=CONNECTION_CHECK_TIMEOUT)
        except Exception as exc:
            self.connection_failures += 1
            if (self.connection_failures == 2 and self.control.farm_enabled.is_set() and
                    not self.control.stop_all.is_set()):
                self.connection_disconnected = True
                self.log(f'种植倒计时期间 HDC 连续两次检查失败：{exc}')
                self.alerts.warn('种植连接异常', connection_help(self.device.address))
        else:
            if self.connection_failures >= 2:
                self.note_connection_restored()
                self.log('种植倒计时期间 HDC 通信已恢复。')
                self.alerts.clear()
            self.connection_failures = 0

    def pause_failed(self, failed, error):
        if isinstance(error, FarmDeviceLocked):
            self.log(f'{failed}已暂停。请手动解锁手机后重新启动该任务。')
        if failed == '种植':
            self.control.pause_farm()
            if self.alerts:
                help_text = failure_help(error, self.device.address)
                if not isinstance(error, FarmBatchConflict):
                    help_text += ' 处理后请重新启动种植。'
                self.alerts.warn('种植已暂停', help_text)
        else:
            self.control.pause_friends()

    def restore_garden(self, failed, *, force_restart=False):
        c = self.control
        enabled = c.farm_enabled if failed in ('种植', '订单') else c.friend_enabled
        if self.wireless is None and self.expected_device and hasattr(self.device, 'reconnect_expected'):
            self.device.reconnect_expected(self.expected_device)
        if c.stop_all.is_set() or not enabled.is_set() or not c.auto_recover:
            return False
        try:
            self.device.foreground_bundles()
        except FarmDeviceLocked:
            raise
        except Exception as exc:
            if is_connection_failure(exc):
                raise
        # The garden may have recovered while the retry timer was running.
        if not force_restart and failed == '好友采集' and self.friend is not None:
            try:
                from friend_harvest import FriendHarvester
                helper = FriendHarvester(self.friend)
                if helper.match(helper.frame(), 'friends_button')[0] >= .78:
                    self.log('恢复计时期间已回到自己的花园，继续检查。')
                    self.friend = None
                    return True
            except FarmDeviceLocked:
                raise
            except Exception:
                pass
        self.log('正在退出并重新打开手机上的鸿蒙星空。')
        self.device.command('shell', 'aa', 'force-stop', STAR_BUNDLE)
        if c.stop_all.wait(1) or not enabled.is_set() or not c.auto_recover:
            return False
        if (c.farm_config or {}).get('overlay_when_star_closed'):
            try:
                state = self.device.set_overlay_visibility(False)
                self.log(f'异常恢复：星空打开前悬浮窗：{state}。')
            except Exception as overlay_exc:
                self.log(f'异常恢复：悬浮窗临时隐藏未确认：{overlay_exc}；继续重新打开星空。')
        if c.stop_all.is_set() or not enabled.is_set() or not c.auto_recover:
            return False
        self.device.start_star_service()
        checker = self.farm if self.farm is not None and c.farm_enabled.is_set() else self.make_friend()
        old_auto = checker.auto_open
        try:
            checker.auto_open = True
            if failed == '订单':
                checker.prepare_order_garden()
            else:
                checker.prepare_garden()
        finally:
            checker.auto_open = old_auto
        self.friend = None
        self.orders_need_open = False
        self.log('已重新打开鸿蒙星空并确认花园；将重新检查实际状态。')
        return True

    def warn_recovery(self, title, body):
        if not self.alerts:
            return
        try:
            self.alerts.warn(title, body)
        except Exception as exc:
            self.log(f'种植提醒发送失败，已排定的复查不受影响：{exc}')

    def defer_recovery(self, failed, error):
        if self.defer_wireless_error(error):
            return
        capture_error = error if isinstance(error, CaptureUnavailable) else getattr(self.capture, 'failure', None)
        if capture_error is not None and self.control.farm_enabled.is_set():
            self.pause_for_capture(capture_error)
            return
        self.log(f'{failed}异常：{error}')
        self.retries.pop(failed, None)
        runner = self.farm if failed == '种植' else self.friend
        post_batch = isinstance(error, PostBatchGardenUnavailable)
        # A new batch can fail during the same cycle as an earlier recovery.
        field_selection = failed == '种植' and isinstance(error, SeedBarUnavailable)
        if runner is not None:
            if field_selection and not self.seedbar_failure_reported:
                runner.diagnostic(str(error))
                self.seedbar_failure_reported = True
            elif not field_selection and (post_batch or not self.recovery_attempts[failed]):
                runner.diagnostic(str(error))
        if failed == '种植' and self.control.auto_recover and self.retry_without_touching(error):
            if isinstance(error, (FarmBatchConflict, PanelRecognitionConflict)):
                delay = conflict_delay(self.recovery_attempts[failed])
            elif isinstance(error, ProbeLandingUnconfirmed) and self.recovery_attempts[failed] < 3:
                delay = PROBE_RECHECK_INTERVAL
            else:
                delay = RECOVERY_INTERVAL if isinstance(error, FarmDeviceLocked) else RECOVERY_BACKOFF
            self.retries[failed] = time.monotonic() + delay, error
            self.log(f'种植保持启用，{delay} 秒后重新检查；不强制重启，不重发旧批次。')
            if self.alerts and not self.recovery_attempts[failed]:
                self.warn_recovery('种植受阻', failure_help(error, self.device.address) + f' {delay} 秒后自动复查。')
            return
        if (not self.control.auto_recover or isinstance(error, (FarmBatchConflict, FarmDeviceLocked))
                or (failed == '种植' and self.needs_manual_return(error))):
            self.pause_failed(failed, error)
            return
        backed_off = self.recovery_attempts[failed] >= 3
        delay = POST_BATCH_RECOVERY_INTERVAL if post_batch else RECOVERY_INTERVAL
        if backed_off:
            delay = RECOVERY_BACKOFF
        self.retries[failed] = time.monotonic() + delay, error
        action = '重启鸿蒙星空并复查' if backed_off or failed == '种植' else '自动恢复'
        self.log(f'{failed}将在 {delay} 秒后{action}；可随时暂停。')
        if failed == '种植' and self.alerts:
            title = '种植连接异常' if is_connection_failure(error) else '种植受阻'
            self.warn_recovery(title, failure_help(error, self.device.address) + f' {delay} 秒后自动重试。')

    def retry_ready(self, failed, enabled):
        retry = self.retries.get(failed)
        if not enabled.is_set():
            self.retries.pop(failed, None)
            self.recovery_attempts[failed] = 0
            return False
        if retry is None:
            return True
        if not self.control.auto_recover:
            self.retries.pop(failed, None)
            self.pause_failed(failed, retry[1])
        elif time.monotonic() >= retry[0]:
            force_restart = self.recovery_attempts[failed] >= 3
            self.recovery_attempts[failed] += 1
            if failed == '种植' and self.retry_without_touching(retry[1]):
                self.retries.pop(failed, None)
                self.farm_due = time.monotonic()
                return True
            try:
                if self.restore_garden(failed, force_restart=force_restart):
                    self.retries.pop(failed, None)
                    if failed == '种植':
                        self.farm_due = time.monotonic()
                    else:
                        self.friend_due = time.monotonic()
                    return True
            except Exception as exc:
                self.defer_recovery(failed, exc)
                if self.wireless is not None and self.wireless.next_round is not None:
                    self.retries.pop(failed, None)
        return False

    def recover(self, failed, error):
        """Return a lock-screen error for the scheduled caller when recovery must stop."""
        c = self.control
        self.log(f'{failed}异常：{error}')
        failed_runner = self.farm if failed == '种植' else self.friend
        if failed_runner is not None:
            failed_runner.diagnostic(str(error))
        if (isinstance(error, (FarmBatchConflict, PanelRecognitionConflict, FarmDeviceLocked))
                or (failed == '种植' and (self.waiting_for_calibration(error) or self.needs_manual_return(error)))):
            self.pause_failed(failed, error)
            return error
        self.failures[failed] += 1
        if self.failures[failed] > 3:
            self.log(f'{failed}连续恢复后仍失败，已暂停，请检查手机。')
            self.pause_failed(failed, error)
            return
        if not c.auto_recover:
            self.pause_failed(failed, error)
            return
        if failed == '种植' and self.alerts:
            help_text = failure_help(error, self.device.address)
            title = '种植连接异常' if is_connection_failure(error) else '种植受阻'
            self.alerts.warn(title, help_text + ' 助手将自动重试。')
        for attempt in range(1, 4):
            if self.recovery_attempts[failed] >= 3:
                self.log(f'{failed}自动恢复已尝试 3 次，已暂停，请检查手机。')
                self.pause_failed(failed, error)
                return
            attempt = self.recovery_attempts[failed] + 1
            delay = POST_BATCH_RECOVERY_INTERVAL if isinstance(error, PostBatchGardenUnavailable) else RECOVERY_INTERVAL
            recovery_at = time.monotonic() + delay
            self.log(f'异常恢复将在 {delay} 秒后尝试（{attempt}/3）；种植到期时优先恢复。')
            while not c.stop_all.is_set() and (c.farm_enabled.is_set() or c.friend_enabled.is_set()):
                now = time.monotonic()
                if failed == '好友采集' and not c.friend_enabled.is_set():
                    self.log('用户已暂停好友采集，取消该任务的自动重启。')
                    return
                if not c.auto_recover:
                    self.log('已关闭自动恢复，暂停异常任务。')
                    self.pause_failed(failed, error)
                    return
                if failed == '种植' and not c.farm_enabled.is_set():
                    self.log('用户已暂停种植，取消该任务的自动重启。')
                    return
                if now >= recovery_at or (failed == '好友采集' and c.farm_enabled.is_set() and self.farm_due is not None and now + 25 >= self.farm_due):
                    break
                c.wait(recovery_at - now)
            if c.stop_all.is_set() or not (c.farm_enabled.is_set() or c.friend_enabled.is_set()): return
            self.recovery_attempts[failed] += 1
            try:
                self.restore_garden(failed)
                return
            except Exception as exc:
                error = exc
                self.log(f'第 {attempt} 次自动恢复失败：{exc}')
                enabled = c.farm_enabled if failed == '种植' else c.friend_enabled
                if c.stop_all.is_set() or not enabled.is_set():
                    return
                if (isinstance(exc, (FarmDeviceLocked, PanelRecognitionConflict))
                        or (failed == '种植' and (self.waiting_for_calibration(exc) or self.needs_manual_return(exc)))):
                    self.pause_failed(failed, exc)
                    return exc
                if failed == '种植' and self.alerts and is_connection_failure(exc):
                    self.alerts.warn('种植连接异常', connection_help(self.device.address))
        self.log(f'{failed}自动恢复连续失败 3 次，已暂停该任务，请检查手机与连接。')
        self.pause_failed(failed, error)

    def service_orders(self, image=None, started=None):
        c = self.control
        if self.make_orders is None or c.stop_all.is_set():
            return
        manual = c.take_order_count_request()
        if not c.orders_enabled():
            self.order_retry = None
            self.order_failures = 0
            self.order_failure_stages.clear()
            if not manual:
                return
        if not manual and not c.farm_enabled.is_set():
            return
        retry = self.order_retry
        if not manual and retry is not None and time.monotonic() < retry[0]:
            return
        diagnostic = None
        previous_owner = self._high_friend_phone_owner
        try:
            if self.orders is None:
                self.orders = self.make_orders()
            if not manual and retry is None:
                due = self.orders.due
                if (due is None and image is None) or (due is not None and due > time.monotonic()):
                    return
            self._high_friend_phone_owner = '订单检查'
            if retry is not None:
                # Always start from a current frame after an unconfirmed order action.
                image = None
                error = retry[1]
                needs_restart = not isinstance(error, (OrderViewUnavailable, GardenPositionUnavailable)) and (
                    self.order_failures > 3 or
                    (isinstance(error, OrderPanelBlocked) and self.order_failures == 3)
                )
                if (needs_restart and not isinstance(error, FarmDeviceLocked) and
                        c.auto_recover and c.farm_enabled.is_set()):
                    if self.farm is not None:
                        diagnostic = self.farm.diagnostic
                    if not self.restore_garden('订单'):
                        return
                    image = getattr(self.farm, 'last_image', None)
                    started = getattr(self.farm, 'last_capture_started', None)
                elif (self.wireless is None and self.expected_device and
                      (is_connection_failure(error) or is_connection_failure(error.__cause__))):
                    self.device.reconnect_expected(self.expected_device)
            if self.friend is not None:
                self.ensure_friend_home()
                self.friend = None
                image = None
            if self.orders_need_open or (retry is None and self.waiting_for_garden_position()):
                if image is None and self.farm is not None:
                    # If confirmation fails, require it again on the next retry.
                    self.orders_need_open = True
                    self.log('花园订单到期或收到清点请求，准备重新进入花园。')
                    diagnostic = self.farm.diagnostic
                    image = self.farm.prepare_order_garden()
                    started = self.farm.last_capture_started
                self.orders_need_open = False
            diagnostic = self.orders.diagnostic
            timer_confirmed = self.orders.step(image, started, manual=manual,
                                               can_submit=lambda: c.orders_enabled() and c.farm_enabled.is_set()
                                               and not c.stop_all.is_set())
        except Exception as exc:
            if c.stop_all.is_set():
                return
            if self.defer_wireless_error(exc):
                if manual:
                    c.order_count_requested.set()
                return
            capture_error = exc if isinstance(exc, CaptureUnavailable) else getattr(self.capture, 'failure', None)
            if capture_error is not None and c.farm_enabled.is_set():
                if self.orders is not None:
                    self.orders.status('清点未完成')
                self.pause_for_capture(capture_error)
                return
            self.log(f'花园订单：{exc}')
            stage = 'scroll' if isinstance(exc, OrderScrollUnconfirmed) else 'view_or_submission'
            if diagnostic is not None and (manual or stage not in self.order_failure_stages):
                diagnostic(str(exc))
                self.order_failure_stages.add(stage)
            if not c.farm_enabled.is_set() or not c.orders_enabled():
                if self.orders is not None:
                    self.orders.status('清点未完成')
                return
            self.order_failures += 1
            delay = (ORDER_RECHECK_INTERVAL if self.order_failures == 1 else
                     RECOVERY_INTERVAL if self.order_failures <= 3 else RECOVERY_BACKOFF)
            self.order_retry = time.monotonic() + delay, exc
            if self.orders is not None:
                self.orders.status(f'{delay} 秒后复查')
            self.log(f'花园订单将在 {delay} 秒后自动复查。')
        else:
            self.order_retry = None
            self.order_failures = 0
            self.order_failure_stages.clear()
            return timer_confirmed
        finally:
            self._high_friend_phone_owner = previous_owner

    def manual_phone_deadline(self):
        if not self.control.farm_enabled.is_set():
            return float('inf'), ''
        if self.generation != self.control.farm_generation:
            return time.monotonic(), '种植'
        retry = self.retries.get('种植')
        farm_due = retry[0] if retry is not None else self.farm_due
        request = self.control.manual_phone_request
        if request is not None and request.repair_garden and self.waiting_for_garden_position():
            # A recovery attempt can wait while the user repairs the missing position.
            farm_due = self.farm_due
            if farm_due is not None and farm_due <= time.monotonic():
                farm_due = None
        # A retry is not a new order deadline. Give a bounded, user-requested
        # calibration an idle slot; the scheduler resumes the retry afterwards.
        order_due = self.order_deadline()
        if request is not None and request.repair_garden and self.control.orders_enabled() and self.order_retry is not None:
            # A manual recount may have failed before an independently scheduled
            # refresh. Still protect that future refresh, not the retry timer.
            scheduled = self.orders.due if self.orders is not None else None
            order_due = scheduled if scheduled is not None and scheduled > time.monotonic() else None
        return min(((due, name) for due, name in ((farm_due, '种植'), (order_due, '订单'))
                    if due is not None), default=(float('inf'), ''))

    def service_manual_phone(self):
        c = self.control
        request = c.manual_phone_request
        if request is None:
            return False
        prepared = False
        operation_deadline = None
        try:
            now = time.monotonic()
            due, name = self.manual_phone_deadline()
            start_limit = due - request.seconds - MANUAL_RESUME_MARGIN
            if now >= request.expires:
                request.report('等待手机空档超时，请重试。')
            elif start_limit < now + (5 if request.prepare else 0):
                request.report(f'{name}将在 {max(0, due - now):.0f} 秒内检查，请在检查结束后重试。')
            else:
                if request.prepare:
                    prepare_until = min(start_limit, now + MANUAL_PREPARE_SECONDS)
                    request.prepare(request, prepare_until)
                    prepared = True
                    while (not request.ready.is_set() and time.monotonic() < prepare_until and
                           not c.stop_all.is_set() and not c.order_count_requested.is_set() and
                           c.wireless_request is None and self.manual_phone_deadline()[0] > time.monotonic()):
                        c.wait(.2)
                    if not request.ready.is_set() or time.monotonic() >= prepare_until:
                        request.answer(False)
                        request.report('准备窗口已结束，请等手机交回自动调度后重试。')
                    if not request.confirmed:
                        return True
                due, name = self.manual_phone_deadline()
                now = time.monotonic()
                if c.stop_all.is_set() or c.order_count_requested.is_set() or c.wireless_request is not None:
                    request.report('手机操作已取消，请稍后重试。')
                elif now + request.seconds + MANUAL_RESUME_MARGIN > due:
                    request.report(f'{name}即将检查，请稍后重试。')
                else:
                    operation_deadline = now + request.seconds
                    saved = request.work(self.device, operation_deadline)
                    if saved and request.repair_garden and self.waiting_for_garden_position():
                        self.retries.pop('种植')
                        self.log('花园位置已更新，将使用新位置继续种植检查。')
        except subprocess.TimeoutExpired:
            request.report('手机操作超时，自动调度将继续，请重试。')
        except Exception as exc:
            request.report(str(exc))
        finally:
            if prepared and request.restore and not c.stop_all.is_set() and c.wireless_request is None:
                now = time.monotonic()
                due = self.manual_phone_deadline()[0]
                # Keep any remaining operation budget, but allow a short cleanup
                # even if the operation used it all. Never use the scheduler margin.
                restore_until = min(max(operation_deadline or now, now + MANUAL_RESTORE_SECONDS),
                                    due - MANUAL_RESUME_MARGIN)
                if restore_until > now:
                    try:
                        request.restore(self.device, restore_until)
                    except Exception as exc:
                        self.log(f'未能确认回到自己的花园，请在手机检查。{exc}')
                else:
                    self.log('因自动检查即将开始，未尝试返回自己的花园，请在手机检查。')
            with c.lock:
                c.manual_phone_request = None
        return True

    def run(self):
        control = self.control
        with control.lock:
            control.accepts_wol_pairing = True
            control.manual_phone_device = self.device
            control.accepts_wireless_reconnect = self.wireless is not None
            control._high_friend_coordinator = self
        try:
            self._run_tasks()
        finally:
            unverified = self.wireless is not None and self.wireless.next_round is not None
            self.end_capture(replaced=unverified)
            with control.lock:
                control.accepts_wol_pairing = False
                control.accepts_wireless_reconnect = False
                control.manual_phone_device = None
                control._high_friend_coordinator = None
                manual, control.manual_phone_request = control.manual_phone_request, None
            if manual is not None:
                manual.answer(False)
                manual.report('花园任务已结束，请重新打开此操作。')
            pending = control.take_wol_pairing()
            if pending is not None:
                pending[1]()

    def refresh_friend_round(self):
        """Newly enabled high collection starts a fresh queue; yields do not."""
        generation, mode = self.control.friend_start_snapshot()
        if generation == self.friend_generation:
            return
        self.friend_generation = generation
        if self.navigation_failures:
            self.navigation_failures = 0
            self.friend_due = 0
        if mode == 'high':
            if self.high_friend_round is not None:
                self.high_friend_round.reset()
                self.log('高阶好友：本次重新启动，按当前名单和优先复访设置重新排序。')
            self.friend_due = 0

    def retry_high_navigation(self, error):
        # Keep the cursor and require fresh page confirmation before another visit.
        self.friend_needs_home = self.friend is not None
        self.navigation_failures = min(self.navigation_failures + 1, 4)
        delay = min(RECOVERY_INTERVAL * 2 ** (self.navigation_failures - 1), RECOVERY_BACKOFF)
        self.friend_due = time.monotonic() + delay
        self.log(f'{error} 高阶好友采集保持启用，{delay} 秒后重新确认页面并继续。')

    def _high_friend_queue_view(self, empty):
        state = self.high_friend_round
        ids = state.ids if state is not None else None
        cursor = state.cursor if ids is not None else 0
        running = self._high_friend_worker_active
        pending = ids[cursor:] if ids is not None else ()
        current = getattr(state, 'current_id', '') if running and pending else ''
        if current and current == pending[0]:
            pending = pending[1:]
        else:
            current = ''
        retry = self.retries.get('好友采集')
        due = time.monotonic()
        remaining = max(self.friend_due, retry[0] if retry else 0) - due
        start_wait = high_start_wait(self.control.high_start)
        gated = start_wait > 0 and start_wait >= remaining
        remaining = max(remaining, start_wait)
        next_run_at = time.time() + remaining if not running and remaining > 0 else None
        if running:
            phase, reason = 'running', '本轮正在执行' if current else '正在准备或检查下一位'
        elif gated:
            phase, reason = 'waiting', '等待每日开始时间（北京时间）'
        elif self.navigation_failures:
            phase, reason = 'yielded', '导航未确认，将重试并继续原队列'
        elif ids is not None:
            phase = 'yielded'
            reason = '本轮暂待恢复，将从原进度继续' if retry else '等待手机空档，随后继续本轮'
            if self._high_friend_phone_owner:
                reason = f'手机正在执行{self._high_friend_phone_owner}，随后继续本轮'
        else:
            phase = 'waiting'
            reason = ('等待自动恢复' if retry else '等待下一轮启动' if next_run_at else '等待手机空档建立队列')
        return dict(empty, state=phase, reason=reason, round_active=ids is not None,
                    ordered_pending_ids=pending, current_id=current, next_run_at=next_run_at,
                    countdown_label='距离开始' if gated else '下次重试' if self.navigation_failures or retry else '下轮采集')

    def restore_limit(self, day):
        from friend_harvest import FriendLimitState
        if self.limit_data is None:
            return None
        try:
            fingerprint = getattr(self.device, 'verified_fingerprint', None) or self.device.device_fingerprint()
            self.limit_state = FriendLimitState(self.limit_data, fingerprint)
            record = self.limit_state.load(day)
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
            self.log(f'好友采集：无法恢复今日限额，将按游戏画面核实。{exc}')
            return None
        if not record:
            return None
        c = self.control
        c.friend_limit_from_list = record['source'] == 'friend_list'
        c.friend_limit_reached = True
        reason = '首页无剪刀，按满额处理' if c.friend_limit_from_list else '游戏已确认满额'
        start = c.high_start or 0
        self.log(f'好友采集：今日 {record["time"]} {reason}，跳过今日采集。'
                 f'北京时间明日 {start // 3600:02d}:{start % 3600 // 60:02d} 起按设置恢复。')
        return day

    def remember_limit(self, day, *, from_list):
        self.control.friend_limit_from_list = from_list
        self.control.friend_limit_reached = True
        if self.limit_state:
            try:
                self.limit_state.save(day, from_list)
            except OSError as exc:
                self.log(f'好友采集：今日停采状态未保存，重启后需重新核实。{exc}')
        return day

    def _run_tasks(self):
        from friend_search import HighFriendNavigationError
        from friend_harvest import FriendHarvester, FriendHarvestNeedsReview, FriendListLimit, HighFriendRound, game_day
        c = self.control
        limited_day = None
        self.limit_state = None
        limit_checked = False

        def confirm_game_limit():
            nonlocal limited_day
            if limited_day is None:
                limited_day = self.remember_limit(game_day(), from_list=False)
                self.log('游戏界面显示今日采集已达限额，暂停至北京时间次日零点。')

        while not c.stop_all.is_set():
            if c.friend_enabled.is_set() and not limit_checked:
                limited_day = self.restore_limit(game_day())
                limit_checked = True
            recheck = c.limit_recheck.is_set()
            if recheck:
                c.limit_recheck.clear()
                if self.limit_state:
                    try:
                        self.limit_state.path.unlink(missing_ok=True)
                    except OSError as exc:
                        self.log(f'好友采集：无法清除停采记录，重启后可能仍需手动重查。{exc}')
                self.log('已请求重新核实好友额度，将按任务时间和优先级检查。')
            if limited_day is not None and (recheck or limited_day != game_day()):
                limited_day = None
                c.friend_limit_reached = False
                c.friend_limit_from_list = False
                if not self.navigation_failures:
                    self.friend_due = 0
                if self.high_friend_round is not None:
                    self.high_friend_round.reset()
            if c.finish_if_idle():
                return
            pending = c.manual_phone_request
            if pending is not None and time.monotonic() >= pending.expires:
                with c.lock:
                    c.manual_phone_request = None
                pending.report('等待手机空档超时，请重试。')
            if self.service_wireless():
                continue
            self.refresh_garden_positions()
            if c.farm_enabled.is_set():
                self.set_farm()
                if self.capture is not None and self.capture.failure is not None:
                    self.pause_for_capture(self.capture.failure)
                    continue
            else:
                self.end_capture()
            if self.wireless is None and self.alerts and self.expected_device and self.farm_due is not None:
                self.check_waiting_connection()
                self.service_offline_reminder()
            pending = c.manual_phone_request
            if pending is not None and pending.repair_garden and self.waiting_for_garden_position():
                if self.service_manual_phone():
                    continue
            if self.retry_ready('种植', c.farm_enabled):
                if self.farm_due is None or time.monotonic() >= self.farm_due:
                    cycle_started = time.perf_counter()
                    scheduled = False
                    self._high_friend_phone_owner = '种植'
                    try:
                        if self.friend is not None:
                            self.ensure_friend_home()
                            self.friend = None
                        with c.lock:
                            if c.farm_config and 'minutes' in c.farm_config:
                                self.farm.minutes = c.farm_config['minutes']
                        self.start_capture()
                        if isinstance(self.farm, FarmRunner):
                            self.farm.defer_countdown_cleanup = True
                        _, planted = self.farm.run_cycle()
                        self.recovery_attempts['种植'] = 0
                        self.seedbar_failure_reported = False
                        if not c.farm_enabled.is_set(): continue
                        if self.alerts: self.alerts.clear()
                        if self.connection_disconnected:
                            self.note_connection_restored()
                        self.connection_failures = 0
                        if self.farm.retry_soon:
                            seconds = 2
                        else:
                            seconds = runner_next_check_seconds(self.farm, planted)
                        self.farm_due = time.monotonic() + seconds
                        self.finish_farm_cycle()
                        self.connection_check_due = time.monotonic() + CONNECTION_CHECK_INTERVAL
                        scheduled = True
                    except Exception as exc:
                        if c.stop_all.is_set(): break
                        if not c.farm_enabled.is_set():
                            self.log('自动种植已由用户暂停。'); continue
                        self.defer_recovery('种植', exc)
                    finally:
                        self._high_friend_phone_owner = ''
                        elapsed = time.perf_counter() - cycle_started
                        retry = self.retries.get('种植')
                        if (scheduled or retry) and c.farm_enabled.is_set() and not c.stop_all.is_set():
                            due = retry[0] if retry else self.farm_due
                            self.log(farm_check_message(max(0, due - time.monotonic()), time.time(),
                                                        c.orders_enabled(), elapsed=elapsed, retry=bool(retry)))
                    continue
            if self.wireless is not None and self.wireless.next_round is not None and self.wireless.active():
                continue
            if self.service_orders():
                self.close_star_if_idle()
            if self.wireless is not None and self.wireless.next_round is not None and self.wireless.active():
                continue
            # Complete due crop and order work before processing WOL requests.
            pairing = c.take_wol_pairing()
            if pairing is not None:
                work, cancelled = pairing
                if c.stop_all.is_set():
                    cancelled()
                else:
                    work(self.device)
                continue
            if self.service_manual_phone():
                continue
            if not c.friend_enabled.is_set():
                self.retry_ready('好友采集', c.friend_enabled)
            self.refresh_friend_round()
            if (c.friend_enabled.is_set() and limited_day is None and not high_start_wait(c.high_start)
                    and time.monotonic() >= self.friend_due):
                deadlines = []
                if c.farm_enabled.is_set():
                    farm_retry = self.retries.get('种植')
                    farm_deadline = farm_retry[0] if farm_retry is not None else self.farm_due
                    order_deadline = self.order_deadline()
                    deadlines.extend(due for due in (farm_deadline, order_deadline) if due is not None)
                deadline = min(deadlines, default=float('inf'))
                if deadline - time.monotonic() < 30:
                    c.wait(max(0, deadline - time.monotonic())); continue
                if not self.retry_ready('好友采集', c.friend_enabled):
                    c.wait(1)
                    continue
                try:
                    if self.friend_needs_home and self.friend is not None:
                        self.ensure_friend_home()
                    self.friend_needs_home = False
                    self.friend = self.make_friend()
                    self.reopen_for_friends()
                    friend_options = c.runtime_settings()
                    high = friend_options.get('friend_mode') == 'high'
                    self.friend_surface_mode = ('high' if high else
                                                'record' if friend_options.get('friend_high_record') else 'normal')
                    helper = FriendHarvester(self.friend)
                    helper.on_game_limit = confirm_game_limit
                    if high:
                        if self.high_friend_round is None:
                            self.high_friend_round = HighFriendRound()
                        self._high_friend_worker_active = True
                        try:
                            result = helper.run_high(deadline, self.friend_preemption_reason, self.high_friend_round)
                        finally:
                            self._high_friend_worker_active = False
                    else:
                        result = helper.run(deadline, should_stop=self.friend_preemption_reason)
                    self.navigation_failures = 0
                    self.recovery_attempts['好友采集'] = 0
                    if result is True:
                        confirm_game_limit()
                        if high:
                            # High collection only returns True after verifying home.
                            # Ordinary collection can return True after failed cleanup.
                            self.friend = None
                        continue
                    if result is False:
                        # A finished round has confirmed that it is back in our garden.
                        self.friend = None
                        interval = c.runtime_settings().get('friend_refresh_interval_seconds',
                                                            FRIEND_REFRESH_INTERVAL_SECONDS)
                        self.friend_due = time.monotonic() + interval
                        if high:
                            self.high_friend_round.reset()
                            self.log(f'高阶好友名单本轮结束，{interval:g} 秒后重新搜索名单。')
                        else:
                            self.log(f'好友列表本轮检查结束，{interval:g} 秒后刷新。')
                    else:
                        self.friend_due = time.monotonic()
                except FriendListLimit:
                    # Latch before cleanup: an unconfirmed return must not start navigation retries.
                    limited_day = self.remember_limit(game_day(), from_list=True)
                    self.navigation_failures = 0
                    self.friend_due = 0
                    self.log('好友列表第一页连续两帧未见小剪刀，按今日满额处理。今天不再搜索或重试，次日按设置恢复。')
                    try:
                        self.ensure_friend_home()
                        self.friend = None
                    except Exception as exc:
                        self.log(f'今日已停止好友采集，暂未确认回家。{exc}')
                except Exception as exc:
                    if c.stop_all.is_set(): break
                    if limited_day is not None:
                        self.friend_needs_home = True
                        self.log(f'今日已停止好友采集，暂未确认回家。{exc}')
                        continue
                    if (isinstance(exc, HighFriendNavigationError) and c.friend_enabled.is_set()
                            and c.friend_start_snapshot()[1] == 'high'):
                        self.retry_high_navigation(exc)
                        continue
                    if isinstance(exc, FriendHarvestNeedsReview) or not c.friend_enabled.is_set():
                        if isinstance(exc, FriendHarvestNeedsReview):
                            self.log(str(exc))
                            c.pause_friends()
                        else:
                            self.log('好友采集已由用户暂停。')
                        if isinstance(exc, FriendHarvestNeedsReview) and exc.cleanup_attempted:
                            self.friend_needs_home = self.friend is not None
                            self.log('已保留好友采集现场，不重复返回；种植检查时重新确认。')
                            continue
                        try:
                            if self.friend is not None:
                                self.ensure_friend_home()
                                self.friend = None
                        except Exception as home_exc:
                            self.log(f'暂停后暂未确认回家：{home_exc}；种植检查时会再确认。')
                        continue
                    self.defer_recovery('好友采集', exc)
                continue
            self.close_star_if_idle()
            c.wait(1)


def close_star_after_planting(device, log, overlay_when_star_closed=False):
    device.command('shell', 'aa', 'force-stop', STAR_BUNDLE)
    log('已发送关闭鸿蒙星空命令；下次检查花园时将按需重新打开。')
    if overlay_when_star_closed:
        try:
            state = device.set_overlay_visibility(True)
            log(f'星空关闭后悬浮窗：{state}。')
        except Exception as exc:
            log(f'悬浮窗恢复未确认：{exc}；种植任务仍会继续。')


def finish_scheduled_star(runner, planted, log, overlay_when_star_closed=False):
    """Close after a verified timer or sowing without blocking the next wake."""
    retry = getattr(runner, 'batch_retry_seconds', None)
    stop = getattr(runner, 'stop', None)
    if (stop is not None and stop.is_set() is True or getattr(runner, 'retry_soon', None) is True
            or type(retry) is int and retry > 0):
        return
    maturity = getattr(runner, 'observed_maturity_at', None)
    timer_confirmed = (getattr(runner, 'confirmed_countdown_frame', None) is not None
                       and type(maturity) in (int, float) and math.isfinite(maturity)
                       and maturity > time.time())
    if not planted and not timer_confirmed:
        return
    try:
        close_star_after_planting(runner.device, log, overlay_when_star_closed)
    except Exception as exc:
        log(f'定时种植未确认关闭鸿蒙星空：{exc}；仍安排下一轮。')


def run_scheduled_with_recovery(runner, enabled, alerts=None):
    """Run one scheduled crop cycle, checking state after each recovery."""
    if not enabled:
        return run_scheduled_cycle(runner)
    control = GardenControl(runner.stop)
    control.start_farm({'auto_recover': True,
                        'overlay_when_star_closed': bool(getattr(runner, 'overlay_when_star_closed', False))})
    coordinator = GardenCoordinator(runner.device, control, lambda *args: runner,
                                    lambda: runner, runner.log, alerts)
    coordinator.farm = runner
    while control.farm_enabled.is_set() and not control.stop_all.is_set():
        try:
            return run_scheduled_cycle(runner)
        except Exception as exc:
            if runner.stop.is_set():
                raise
            uncertain_batch = (isinstance(exc, (FarmNeedsReview, GardenPositionUnavailable))
                               and isinstance(runner, FarmRunner)
                               and (runner.data / 'farm_pending.json').is_file())
            if isinstance(exc, (FarmBatchConflict, PanelRecognitionConflict)) or uncertain_batch:
                # Re-arm through the normal scheduler and release FarmRunLock.
                runner.diagnostic(str(exc))
                runner.batch_retry_seconds = RECOVERY_BACKOFF
                runner.log(f'种植复查：{exc} 将在 {RECOVERY_BACKOFF} 秒后由定时任务重新检查。')
                return 0, 0
            recovery_error = coordinator.recover('种植', exc)
            if not control.farm_enabled.is_set() or control.stop_all.is_set():
                if recovery_error is not None and recovery_error is not exc:
                    raise recovery_error
                raise
    raise FarmStopped('定时种植已暂停。')
