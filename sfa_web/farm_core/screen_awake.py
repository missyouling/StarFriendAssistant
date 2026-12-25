"""Periodically wake the selected device while a garden task is running."""
import threading

# 同设备单实例注册表：防止多次启停/异常退出后残留多个唤醒线程，
# 导致任务结束后手机被反复点亮（P0 亮熄屏死循环）。
_REGISTRY_LOCK = threading.Lock()
_REGISTRY = {}
_THREAD_SEQ = 0


class ScreenAwake:
    def __init__(self, log):
        self.log = log
        self.condition = threading.Condition()
        self.enabled = False
        self.interval = 10
        self.generation = 0
        self.stopping = False
        self.thread = None

    def configure(self, enabled, interval):
        with self.condition:
            if (enabled, interval) != (self.enabled, self.interval):
                self.enabled, self.interval = enabled, interval
                self.generation += 1
                self.condition.notify_all()

    def settings(self):
        with self.condition:
            return self.enabled, self.interval

    def start(self, send):
        """启动唤醒线程。已有存活线程时不再创建第二个（返回 False）。"""
        with self.condition:
            if self.thread is not None and self.thread.is_alive():
                return False
            self.stopping = False
            global _THREAD_SEQ
            _THREAD_SEQ += 1
            thread = threading.Thread(target=self._run, args=(send,), daemon=True,
                                      name=f'screen-awake-{_THREAD_SEQ}')
            self.thread = thread
        thread.start()
        return True

    def stop(self, timeout=None):
        """停止并回收唤醒线程。幂等；返回线程是否已退出。"""
        with self.condition:
            self.stopping = True
            self.enabled = False
            self.condition.notify_all()
            thread = self.thread
        if thread is None:
            self.thread = None
            return True
        if thread is not threading.current_thread():
            thread.join(timeout)
        alive = thread.is_alive()
        if not alive:
            with self.condition:
                if self.thread is thread:
                    self.thread = None
        return not alive

    def _run(self, send):
        failed = False
        announced = False
        while True:
            with self.condition:
                while not self.stopping and not self.enabled:
                    self.condition.wait()
                if self.stopping:
                    return
                generation = self.generation
            delay = None
            try:
                # Gate 20A：send 可返回正数，表示本轮之后改用该秒数等待（唤醒失败退避）
                result = send()
                if isinstance(result, (int, float)) and not isinstance(result, bool) and result > 0:
                    delay = float(result)
                if failed:
                    self.log('屏幕唤醒命令已恢复。')
                elif not announced:
                    self.log('已发送屏幕唤醒命令，将按设置的间隔继续发送。')
                    announced = True
                failed = False
            except Exception as exc:
                if not failed:
                    self.log(f'屏幕唤醒失败，将按间隔重试：{exc}')
                failed = True
            timeout = delay if delay is not None else self.interval
            with self.condition:
                if not self.stopping and self.enabled and generation == self.generation:
                    self.condition.wait_for(lambda: self.stopping or not self.enabled or
                                            self.generation != generation, timeout=timeout)


def acquire(device_key, log, *, enabled, interval, send):
    """为某台设备登记唯一的 ScreenAwake 实例。

    同一设备已有旧实例时先停掉再启动新实例，保证任意时刻最多一个唤醒线程。
    """
    key = str(device_key or 'default')
    with _REGISTRY_LOCK:
        previous = _REGISTRY.get(key)
        awake = ScreenAwake(log)
        _REGISTRY[key] = awake
    if previous is not None and previous is not awake:
        try:
            previous.stop(timeout=5)
        except Exception:
            pass
    awake.configure(enabled, interval)
    awake.start(send)
    return awake


def release(device_key, instance):
    """注销并停止实例。只有注册表里登记的正是该实例时才注销。"""
    key = str(device_key or 'default')
    with _REGISTRY_LOCK:
        if _REGISTRY.get(key) is instance:
            _REGISTRY.pop(key, None)
    try:
        return instance.stop(timeout=5)
    except Exception:
        return False


def active_count(device_key=None):
    """当前仍存活的唤醒线程数；传设备键则只看该设备。"""
    with _REGISTRY_LOCK:
        if device_key is None:
            entries = list(_REGISTRY.values())
        else:
            awake = _REGISTRY.get(str(device_key or 'default'))
            entries = [awake] if awake is not None else []
    return sum(1 for awake in entries
               if awake.thread is not None and awake.thread.is_alive())
