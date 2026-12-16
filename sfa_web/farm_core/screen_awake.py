"""Periodically wake the selected device while a garden task is running."""
import threading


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
        with self.condition:
            self.stopping = False
        self.thread = threading.Thread(target=self._run, args=(send,), daemon=True)
        self.thread.start()

    def stop(self):
        with self.condition:
            self.stopping = True
            self.condition.notify_all()
        if self.thread:
            self.thread.join()
            self.thread = None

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
            try:
                send()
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
            with self.condition:
                if not self.stopping and self.enabled and generation == self.generation:
                    self.condition.wait_for(lambda: self.stopping or not self.enabled or
                                            self.generation != generation, timeout=self.interval)
