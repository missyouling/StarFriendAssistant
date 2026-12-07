"""One device owner coordinates crop deadlines, friends and error recovery."""
import threading
import time

from farm import (FRIEND_REFRESH_SPEED, FarmBatchConflict, FarmDeviceLocked, FarmStopped, GardenPositionUnavailable, PostBatchGardenUnavailable, SeedBarUnavailable, STAR_BUNDLE,
                  runner_next_check_seconds, run_scheduled_cycle)
from crops import ALL_FRIEND_CROPS
from garden_capture import CaptureUnavailable
from garden_alerts import connection_help, failure_help, is_connection_failure
from garden_orders import OrderPanelBlocked, OrderScrollUnconfirmed, OrderViewUnavailable


CONNECTION_CHECK_INTERVAL = 30
CONNECTION_CHECK_TIMEOUT = 5
CONNECTION_CHECK_DEADLINE_MARGIN = 15
RECOVERY_INTERVAL = 60
POST_BATCH_RECOVERY_INTERVAL = 3
RECOVERY_BACKOFF = 300
ORDER_RECHECK_INTERVAL = 10
STAR_CLOSE_MIN_IDLE_SECONDS = 60
RUNTIME_KEYS = ('click_interval_ms', 'device_batch', 'friend_interval_ms', 'grid_model_beta',
                'slow_mode', 'order_scroll_speed', 'seedbar_scroll_speed', 'friend_refresh_speed', 'friend_crop',
                'friend_fast_mode', 'local_seedbar_model')


def farm_check_message(remaining, wall_now):
    deadline = time.localtime(wall_now + remaining)
    crosses_date = deadline[:3] != time.localtime(wall_now)[:3]
    scheduled = time.strftime('%Y-%m-%d %H:%M:%S' if crosses_date else '%H:%M:%S', deadline)
    return f'种植将在 {remaining:.2f} 秒后（{scheduled}）再次检查，订单按独立倒计时检查。'


class GardenControl:
    def __init__(self, stop_all):
        self.stop_all = stop_all
        self.farm_enabled = threading.Event()
        self.friend_enabled = threading.Event()
        self.friend_limit_reached = False
        self.pausing_tasks = set()
        self.wake = threading.Event()
        self.lock = threading.Lock()
        self.farm_config = None
        self.farm_generation = 0
        self.runtime = {}
        self.auto_recover = True
        self.closing = False
        self.order_count_requested = threading.Event()
        self.accepts_wol_pairing = False
        self.wol_pairing = None

    def start_farm(self, config):
        with self.lock:
            if self.closing: raise RuntimeError('任务正在停止，请稍后再启动。')
            if config.get('friend_harvest') and 'friends' in self.pausing_tasks:
                raise RuntimeError('好友采集正在暂停，请稍后再启动。')
            if config.get('close_star_after_planting') and (config.get('friend_harvest') or self.friend_enabled.is_set()):
                raise RuntimeError('关闭元服务不能与好友采集同时运行，请先暂停好友采集。')
            self.farm_config = dict(config)
            self.farm_generation += 1
            self.runtime.update({key: config[key] for key in RUNTIME_KEYS if key in config})
            self.auto_recover = bool(config.get('auto_recover', True))
            self.farm_enabled.set()
            if config.get('friend_harvest'):
                self.friend_enabled.set()
        self.wake.set()

    def start_friends(self, interval_ms=100, auto_recover=True, *, refresh_speed=FRIEND_REFRESH_SPEED,
                      crop=ALL_FRIEND_CROPS, fast_mode=False):
        with self.lock:
            if self.closing: raise RuntimeError('任务正在停止，请稍后再启动。')
            if self.farm_enabled.is_set() and (self.farm_config or {}).get('close_star_after_planting'):
                raise RuntimeError('种植已启用等待期间关闭元服务，请先暂停种植。')
            self.runtime.update(friend_interval_ms=interval_ms, friend_refresh_speed=refresh_speed,
                                friend_crop=crop, friend_fast_mode=fast_mode)
            self.auto_recover = auto_recover
            self.friend_enabled.set()
        self.wake.set()

    def runtime_settings(self):
        with self.lock:
            return dict(self.runtime)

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

    def request_order_count(self):
        with self.lock:
            if self.closing:
                return False
            self.order_count_requested.set()
        self.wake.set()
        return True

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

    def finish_if_idle(self):
        with self.lock:
            if (self.farm_enabled.is_set() or self.friend_enabled.is_set() or
                    self.order_count_requested.is_set() or self.wol_pairing is not None):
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


class GardenCoordinator:
    def __init__(self, device, control, make_farm, make_friend, log, alerts=None, make_orders=None, make_capture=None):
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
        self.generation = -1
        self.farm_due = None
        self.friend_due = 0
        self.expected_device = getattr(device, 'device', None)
        self.alerts = alerts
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

    def end_capture(self):
        if self.capture is not None:
            capture, self.capture = self.capture, None
            self.device.garden_capture = None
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

    def order_deadline(self):
        if self.waiting_for_garden_position():
            return None
        if self.order_retry is not None:
            return self.order_retry[0]
        return self.orders.due if self.orders is not None else None

    def close_star_if_idle(self):
        c = self.control
        with c.lock:
            config = c.farm_config or {}
            if (not config.get('close_star_after_planting') or self.orders_need_open or
                    c.farm_generation != self.generation or not c.farm_enabled.is_set() or
                    c.friend_enabled.is_set() or c.stop_all.is_set() or c.order_count_requested.is_set() or
                    self.farm_due is None or '种植' in self.retries or self.order_retry is not None):
                return
            deadline = self.farm_due
            if self.make_orders is not None:
                order_due = self.order_deadline()
                if order_due is None:
                    return
                deadline = min(deadline, order_due)
            remaining = deadline - time.monotonic()
            if remaining <= STAR_CLOSE_MIN_IDLE_SECONDS:
                return
            # A timed-out HDC command may still have closed the service.
            self.orders_need_open = True
            try:
                scheduled = time.strftime('%H:%M:%S', time.localtime(time.time() + remaining))
                self.log(f'下次花园检查 {scheduled}（还有 {remaining:.0f} 秒），准备关闭鸿蒙星空。')
                close_star_after_planting(self.device, self.log, config.get('overlay_when_star_closed', False))
            except Exception as exc:
                self.log(f'关闭鸿蒙星空未确认：{exc}；将按原倒计时检查。')

    def check_waiting_connection(self):
        now = time.monotonic()
        if self.connection_check_due is None or now < self.connection_check_due:
            return
        order_due = self.order_deadline()
        deadline = self.farm_due if order_due is None else min(self.farm_due, order_due)
        if deadline - now <= CONNECTION_CHECK_DEADLINE_MARGIN:
            return
        self.connection_check_due = now + CONNECTION_CHECK_INTERVAL
        try:
            self.device.check_connection(self.expected_device, timeout=CONNECTION_CHECK_TIMEOUT)
        except Exception as exc:
            self.connection_failures += 1
            if (self.connection_failures == 2 and self.control.farm_enabled.is_set() and
                    not self.control.stop_all.is_set()):
                self.log(f'种植倒计时期间 HDC 连续两次检查失败：{exc}')
                self.alerts.warn('种植连接异常', connection_help(self.device.address))
        else:
            if self.connection_failures >= 2:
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
        enabled = c.farm_enabled if failed == '种植' else c.friend_enabled
        if self.expected_device and hasattr(self.device, 'reconnect_expected'):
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
            checker.prepare_garden()
        finally:
            checker.auto_open = old_auto
        self.friend = None
        self.orders_need_open = False
        self.log('已重新打开鸿蒙星空并确认花园；将重新检查实际状态。')
        return True

    def defer_recovery(self, failed, error):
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
        if not self.control.auto_recover or isinstance(error, (FarmBatchConflict, FarmDeviceLocked)):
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
            self.alerts.warn(title, failure_help(error, self.device.address) + f' {delay} 秒后自动重试。')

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
        return False

    def recover(self, failed, error):
        """Return a lock-screen error for the scheduled caller when recovery must stop."""
        c = self.control
        self.log(f'{failed}异常：{error}')
        failed_runner = self.farm if failed == '种植' else self.friend
        if failed_runner is not None:
            failed_runner.diagnostic(str(error))
        if isinstance(error, (FarmBatchConflict, FarmDeviceLocked)):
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
                if isinstance(exc, FarmDeviceLocked):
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
        if not manual and (not c.farm_enabled.is_set() or self.waiting_for_garden_position()):
            return
        retry = self.order_retry
        if not manual and retry is not None and time.monotonic() < retry[0]:
            return
        diagnostic = None
        try:
            if self.orders is None:
                self.orders = self.make_orders()
            if not manual and retry is None:
                due = self.orders.due
                if (due is None and image is None) or (due is not None and due > time.monotonic()):
                    return
            if retry is not None:
                # Always start from a current frame after an unconfirmed order action.
                image = None
                error = retry[1]
                needs_restart = not isinstance(error, OrderViewUnavailable) and (
                    self.order_failures > 3 or
                    (isinstance(error, OrderPanelBlocked) and self.order_failures == 3)
                )
                if (needs_restart and not isinstance(error, FarmDeviceLocked) and
                        c.auto_recover and c.farm_enabled.is_set()):
                    if self.farm is not None:
                        diagnostic = self.farm.diagnostic
                    if not self.restore_garden('种植'):
                        return
                    image = getattr(self.farm, 'last_image', None)
                    started = getattr(self.farm, 'last_capture_started', None)
                elif (is_connection_failure(error) or
                      is_connection_failure(error.__cause__)) and self.expected_device:
                    self.device.reconnect_expected(self.expected_device)
            if self.friend is not None:
                from friend_harvest import FriendHarvester
                FriendHarvester(self.friend).ensure_home()
                self.friend = None
                image = None
            if self.orders_need_open:
                if image is None and self.farm is not None:
                    self.log('花园订单到期或收到清点请求，准备重新进入花园。')
                    diagnostic = self.farm.diagnostic
                    image = self.farm.prepare_garden()
                    started = self.farm.last_capture_started
                self.orders_need_open = False
            diagnostic = self.orders.diagnostic
            timer_confirmed = self.orders.step(image, started, manual=manual,
                                               can_submit=lambda: c.farm_enabled.is_set() and not c.stop_all.is_set())
        except Exception as exc:
            if c.stop_all.is_set():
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
            if not c.farm_enabled.is_set():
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

    def run(self):
        control = self.control
        with control.lock:
            control.accepts_wol_pairing = True
        try:
            self._run_tasks()
        finally:
            self.end_capture()
            with control.lock:
                control.accepts_wol_pairing = False
            pending = control.take_wol_pairing()
            if pending is not None:
                pending[1]()

    def _run_tasks(self):
        from friend_harvest import FriendHarvester, FriendHarvestNeedsReview, game_day
        c = self.control
        limited_day = None
        while not c.stop_all.is_set():
            if limited_day is not None and limited_day != game_day():
                limited_day = None
                c.friend_limit_reached = False
                self.friend_due = 0
            if c.finish_if_idle():
                return
            if c.farm_enabled.is_set():
                self.set_farm()
                if self.capture is not None and self.capture.failure is not None:
                    self.pause_for_capture(self.capture.failure)
                    continue
            else:
                self.end_capture()
            if self.retry_ready('种植', c.farm_enabled):
                if self.farm_due is None or time.monotonic() >= self.farm_due:
                    try:
                        if self.friend is not None:
                            FriendHarvester(self.friend).ensure_home()
                            self.friend = None
                        with c.lock:
                            if c.farm_config and 'minutes' in c.farm_config:
                                self.farm.minutes = c.farm_config['minutes']
                        self.start_capture()
                        _, planted = self.farm.run_cycle()
                        self.recovery_attempts['种植'] = 0
                        self.seedbar_failure_reported = False
                        if not c.farm_enabled.is_set(): continue
                        if self.alerts: self.alerts.clear()
                        self.connection_failures = 0
                        if self.farm.retry_soon:
                            seconds = 2
                        else:
                            seconds = runner_next_check_seconds(self.farm, planted)
                        self.farm_due = time.monotonic() + seconds
                        self.orders_need_open = False
                        self.service_orders(getattr(self.farm, 'last_image', None),
                                            getattr(self.farm, 'last_capture_started', None))
                        self.close_star_if_idle()
                        self.connection_check_due = time.monotonic() + CONNECTION_CHECK_INTERVAL
                        remaining = max(0, self.farm_due - time.monotonic())
                        self.log(farm_check_message(remaining, time.time()))
                    except Exception as exc:
                        if c.stop_all.is_set(): break
                        if not c.farm_enabled.is_set():
                            self.log('自动种植已由用户暂停。'); continue
                        self.defer_recovery('种植', exc)
                    continue
                if self.alerts and self.expected_device:
                    self.check_waiting_connection()
            if self.service_orders():
                self.close_star_if_idle()
            # Complete due crop and order work before processing WOL requests.
            pairing = c.take_wol_pairing()
            if pairing is not None:
                work, cancelled = pairing
                if c.stop_all.is_set():
                    cancelled()
                else:
                    work(self.device)
                continue
            if not c.friend_enabled.is_set():
                self.retry_ready('好友采集', c.friend_enabled)
            if c.friend_enabled.is_set() and limited_day is None and time.monotonic() >= self.friend_due:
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
                    self.friend = self.make_friend()
                    limited = FriendHarvester(self.friend).run(
                        deadline, should_stop=lambda: c.order_count_requested.is_set() or
                        not c.friend_enabled.is_set() or (c.farm_enabled.is_set() and
                        c.farm_generation != self.generation))
                    self.recovery_attempts['好友采集'] = 0
                    if limited is True:
                        limited_day = game_day()
                        c.friend_limit_reached = True
                        self.log('好友采集今日已达 200 次上限，暂停至北京时间次日零点。')
                        continue
                    farm_request_pending = c.farm_enabled.is_set() and c.farm_generation != self.generation
                    if (c.friend_enabled.is_set() and not farm_request_pending and
                            not c.order_count_requested.is_set() and deadline - time.monotonic() > 30):
                        self.friend_due = time.monotonic() + 120
                        self.log('好友列表本轮检查结束，2 分钟后重查；种植倒计时继续。')
                    else:
                        self.friend_due = time.monotonic()
                except Exception as exc:
                    if c.stop_all.is_set(): break
                    if isinstance(exc, FriendHarvestNeedsReview) or not c.friend_enabled.is_set():
                        if isinstance(exc, FriendHarvestNeedsReview):
                            self.log(str(exc))
                            c.pause_friends()
                        else:
                            self.log('好友采集已由用户暂停。')
                        try:
                            FriendHarvester(self.friend).ensure_home()
                            self.friend = None
                        except Exception as home_exc:
                            self.log(f'暂停后暂未确认回家：{home_exc}；种植检查时会再确认。')
                        continue
                    self.defer_recovery('好友采集', exc)
                continue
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
            recovery_error = coordinator.recover('种植', exc)
            if not control.farm_enabled.is_set() or control.stop_all.is_set():
                if recovery_error is not None and recovery_error is not exc:
                    raise recovery_error
                raise
    raise FarmStopped('定时种植已暂停。')
