"""One modeless Tk monitor shared by the classic and Qt front ends."""
from dataclasses import replace
from queue import Empty, SimpleQueue
import threading
import time
import tkinter as tk
from tkinter import ttk, filedialog

from PIL import Image, ImageTk

import recognition_monitor as live

NAVY = '#102637'
PANEL = '#173547'
SUBTLE = '#a7c5d7'
TEXT = '#f2f8fc'
MINT = '#70eed0'


def show_monitor(controller, assets, data):
    previous = getattr(controller, 'recognition_monitor', None)
    if previous is not None and previous.window.winfo_exists():
        previous.window.deiconify()
        previous.window.lift()
        return previous
    controller.recognition_monitor = Monitor(controller, assets, data)
    return controller.recognition_monitor


def capture_once(device, data, stop):
    """Idle, explicit, one-shot only. No game navigation, no data capture on the desktop."""
    from farm import STAR_BUNDLE
    from scheduling import FarmRunLock
    with FarmRunLock(data):
        if stop.is_set():
            return
        device.connect(verify_screenshot=False)
        if stop.is_set():
            return
        if device.foreground_bundles() != {STAR_BUNDLE}:
            raise ValueError('请解锁手机并让鸿蒙星空独占前台。')
        image = device.screenshot('monitor', raw=True, timeout_for=lambda seconds: seconds)
        if stop.is_set():
            return
        if device.foreground_bundles() != {STAR_BUNDLE} or image.width >= image.height:
            raise ValueError('未保持鸿蒙星空竖屏独占前台，已丢弃本帧。')
        return image


class Monitor:
    def __init__(self, controller, assets, data):
        self.controller, self.assets, self.data = controller, assets, data
        self.feed = live.Feed()
        self.replies = SimpleQueue()
        self.frozen = self.sample = self.comparison = None
        self.busy = False
        self.last_draw = self.last_crop = self.last_list = None
        self.notice = '自动种植时跟随任务取帧；空闲时可取一帧，或载入本机截图。'
        w = self.window = controller.dialog_window('实时识别监视器')
        w.configure(bg=NAVY)
        w.geometry(f'{min(960, w.winfo_screenwidth()-50)}x{min(830, w.winfo_screenheight()-95)}')
        w.minsize(710, 540)
        w.bind('<Destroy>', self.destroy, add='+')
        self.timer = None
        self.pin = tk.BooleanVar(w)
        self.subject = tk.StringVar(w, value='作物栏')
        bar = tk.Frame(w, bg=NAVY)
        bar.pack(side='top', fill='x', padx=14, pady=(12, 8))
        self.status = self.label(bar, font=('Microsoft YaHei UI', 11, 'bold'), fg=MINT)
        self.status.pack(side='left')
        tk.Checkbutton(bar, text='置顶', variable=self.pin, bg=NAVY, fg=TEXT,
                       activebackground=NAVY, activeforeground=MINT, selectcolor=PANEL,
                       command=lambda: w.attributes('-topmost', self.pin.get())).pack(side='right')
        # Keep controls visible even on a small desktop or with high DPI.
        footer = tk.Frame(w, bg=NAVY)
        footer.pack(side='bottom', fill='x', padx=12, pady=(4, 9))
        self.pause_button = ttk.Button(footer, text='暂停画面', command=self.pause)
        self.pause_button.pack(side='left', padx=3)
        self.buttons = []
        for title, fn in [('取一帧', self.take), ('载入截图', self.load)]:
            button = ttk.Button(footer, text=title, width=9, command=fn)
            button.pack(side='left', padx=2)
            self.buttons.append(button)
        self.choice = ttk.Combobox(footer, textvariable=self.subject, state='readonly', width=7,
                                   values=('作物栏', '地块'))
        self.choice.pack(side='left', padx=(10, 3))
        for title, fn in [('单帧分析', self.inspect), ('同图模型对比', lambda: self.inspect(True))]:
            button = ttk.Button(footer, text=title, command=fn)
            button.pack(side='left', padx=2)
            self.buttons.append(button)
        ttk.Button(footer, text='关闭', width=6, command=w.destroy).pack(side='right')
        self.banner = self.label(w, fg='#ffda89', wraplength=680)
        self.banner.pack(side='bottom', anchor='w', padx=16, pady=(4, 3))
        self.legend = self.label(w, fg=SUBTLE, text='绿：通过    蓝：搜索 / OCR    黄：缓存    紫：模型候选    红：未通过    橙：待复核    粉十字：触摸')
        self.legend.pack(side='bottom', anchor='w', padx=16, pady=(4, 0))
        body = tk.Frame(w, bg=NAVY)
        body.pack(fill='both', expand=True, padx=14)
        body.columnconfigure(0, weight=9, uniform='body')
        body.columnconfigure(1, weight=11, uniform='body')
        body.rowconfigure(0, weight=1)
        self.canvas = tk.Canvas(body, bg='#071b29', highlightthickness=0, width=1, height=1)
        self.canvas.grid(row=0, column=0, sticky='nsew', padx=(0, 10))
        self.canvas.create_text(10, 10, text='等待种植截图', tags='waiting', anchor='nw', fill=SUBTLE)
        self.tabs = ttk.Notebook(body)
        self.tabs.grid(row=0, column=1, sticky='nsew')
        current, history, stats = [tk.Frame(self.tabs, bg=PANEL) for _ in range(3)]
        for panel, name in [(current, '识别过程'), (history, '任务时间线'), (stats, '模型贡献')]:
            self.tabs.add(panel, text=name)
        self.headline = self.label(current, fg=MINT)
        self.headline.pack(fill='x', padx=10, pady=(8, 3))
        self.info = self.label(current)
        self.info.pack(fill='x', padx=10)
        self.model_title = self.label(current, fg='#cfb5ff')
        self.model_title.pack(fill='x', padx=10, pady=(10, 2))
        self.model_text = self.label(current)
        self.model_text.pack(fill='x', padx=10, pady=(0, 4))
        self.crop = tk.Canvas(current, bg='#112736', height=1, width=1, highlightthickness=0)
        self.crop.pack(fill='both', expand=True, padx=10, pady=(0, 8))
        self.history = self.text_area(history)
        self.numbers = self.text_area(stats)
        current.bind('<Configure>', self.reflow)
        self.feed.start()
        self.refresh()

    @staticmethod
    def label(parent, **opts):
        return tk.Label(parent, bg=parent['bg'], anchor='w', justify='left',
                        fg=opts.pop('fg', TEXT), font=opts.pop('font', ('Microsoft YaHei UI', 10)), **opts)

    def reflow(self, event):
        for label in (self.headline, self.info, self.model_title, self.model_text):
            label.configure(wraplength=max(220, event.width-24))

    @staticmethod
    def text_area(parent):
        bar = ttk.Scrollbar(parent)
        bar.pack(side='right', fill='y')
        view = tk.Text(parent, bg=PANEL, fg=TEXT, width=1, height=1, wrap='char', state='disabled',
                       font=('Microsoft YaHei UI', 10), spacing3=5, borderwidth=0, padx=10, pady=8,
                       yscrollcommand=bar.set)
        bar.configure(command=view.yview)
        view.pack(fill='both', expand=True)
        return view

    @staticmethod
    def put(view, lines):
        view.configure(state='normal')
        view.delete('1.0', 'end')
        view.insert('1.0', lines)
        view.configure(state='disabled')

    def destroy(self, event):
        if event.widget is self.window:
            if self.timer is not None:
                self.window.after_cancel(self.timer)
            self.feed.close()
            self.frozen = self.sample = self.comparison = None
            self.controller.recognition_monitor = None

    def pause(self):
        if self.frozen is not None:
            self.frozen = self.sample = self.comparison = None
            self.notice = '已恢复跟随。仅预览普通种植与手动校准的任务帧。'
        else:
            self.frozen = self.feed.read()[0]
            self.notice = ('仅暂停画面，手机任务继续。' if self.frozen else '还没有画面，请取一帧或载入截图。')

    def take(self):
        if self.busy or self.controller.running or self.controller.garden_control is not None:
            self.notice = '手机任务运行中，不额外取图。请直接暂停画面或对实况做单帧分析。'
            return

        data, stop, replies = self.data, self.feed.closed, self.replies

        def work(device):
            try:
                image = capture_once(device, data, stop)
                if image is not None:
                    replies.put(('still', (image, '手动取帧')))
            except Exception as exc:
                replies.put(('error', str(exc)))

        if self.controller.launch(work):
            self.busy = True
            self.notice = '正在核对前台并取一张游戏截图…'

    def load(self):
        path = filedialog.askopenfilename(parent=self.window, title='选择本机竖屏游戏截图',
                                          filetypes=[('游戏截图', '*.png *.jpg *.jpeg')])
        if not path:
            return
        try:
            with Image.open(path) as image:
                if image.width >= image.height or image.width*image.height > 24000000:
                    raise ValueError('请使用 2400 万像素以内的竖屏截图。')
                self.still(image.convert('RGB'), '本机截图')
        except (OSError, ValueError, Image.DecompressionBombError) as exc:
            self.notice = str(exc)

    def still(self, image, label):
        self.frozen = live.Frame(0, image, time.monotonic(), label)
        self.sample = self.comparison = None
        self.notice = '已冻结单帧。请选择与画面相符的目标，再点「单帧分析」或「同图模型对比」。'
        self.tabs.select(0)

    def inspect(self, compare=False):
        if self.busy:
            return
        shot = self.frozen or self.feed.read()[0]
        if not shot:
            self.notice = '没有画面。请先取一帧，或载入本机游戏截图。'
            return
        subject = 'seed_tray' if self.subject.get() == '作物栏' else 'garden_board'
        self.frozen, self.sample, self.comparison = shot, None, None
        self.busy = True
        self.tabs.select(0)
        self.notice = '正在分析冻结画面 · 不点击、不保存、不写入校准。'

        assets, data, stop, replies = self.assets, self.data, self.feed.closed, self.replies

        def worker():
            try:
                sample, ok = live.baseline(shot, assets, subject)
                replies.put(('sample', sample))
                if compare and not stop.is_set():
                    live.compare(shot, assets, data, subject, stop,
                                 lambda result, event: replies.put(('model', result)))
                replies.put(('done', ('常规已定位' if ok else '常规未确认') +
                             ('。对比仅检查同一帧，不计入任务贡献。' if compare else '。仅使用内置规则，不读设备缓存。')))
            except Exception as exc:
                replies.put(('error', str(exc)))
        # The comparison service owns a child process; on close wait for its cleanup on this worker only.
        try:
            threading.Thread(target=worker, daemon=False, name='recognition-monitor-still').start()
        except RuntimeError as exc:
            replies.put(('error', str(exc)))

    def receive(self):
        while True:
            try:
                kind, value = self.replies.get_nowait()
            except Empty:
                return
            if kind == 'sample':
                self.sample = value
            elif kind == 'model':
                self.comparison = value
                self.notice = '独立对比 · 不参与任务，不写校准。'
            else:
                self.busy = False
                if kind == 'still':
                    self.still(*value)
                else:
                    self.notice = value if kind == 'done' else '未完成：' + value

    @staticmethod
    def draw(canvas, image):
        canvas.delete('all')
        canvas.photo = ImageTk.PhotoImage(image, master=canvas)
        canvas.create_image(canvas.winfo_width()//2, canvas.winfo_height()//2, image=canvas.photo)

    def refresh(self):
        self.timer = None
        try:
            self.update()
        finally:
            if not self.feed.closed.is_set():
                self.timer = self.window.after(160, self.refresh)

    def update(self):
        self.receive()
        revision = self.feed.revision
        shot, model, stats, history, fps = self.feed.read()
        for b in self.buttons + [self.pause_button]:
            b.state(['disabled' if self.busy else '!disabled'])
        self.choice.configure(state='disabled' if self.busy else 'readonly')
        frozen = self.frozen is not None
        self.pause_button.configure(text='恢复实况' if frozen else '暂停画面')
        frame = self.sample or self.frozen or shot
        state = '冻结 · 任务不暂停' if frozen else '跟随普通种植'
        if frame:
            age = time.monotonic()-frame.captured
            tag = f'#{frame.number}' if frame.number else '单帧'
            state += f'   {tag} · {frame.image.width}×{frame.image.height} · {age:.0f} 秒前'
            width, height = self.canvas.winfo_width(), self.canvas.winfo_height()
            key = (id(frame), frame.captured, frame.marks, width, height)
            if key != self.last_draw:
                self.draw(self.canvas, live.render(frame, width, height))
                self.last_draw = key
            self.headline.configure(text=frame.caption)
            self.info.configure(text='\n'.join(frame.details[-4:]) or '本帧暂无识别结果。')
        else:
            self.headline.configure(text='等待下一张任务截图')
            self.info.configure(text='监视器不会主动轮询手机。')
        self.status.configure(text=state + ('' if frozen else f'   任务取帧 {fps:.1f} FPS'))
        self.banner.configure(text=self.notice[:130])
        if self.sample or self.comparison:
            model = self.comparison
        elif frozen and (not frame.number or model and model.frame != frame.number):
            model = None
        title = '本地模型 · 暂无调用' if self.controller.farm_local_seedbar_model.get() else '本地模型 · 辅助定位未开启'
        detail = '紫框只表示候选；实际采纳以复核结果为准。'
        if model:
            kind = '同图对比' if self.comparison else f'任务 #{model.frame}'
            duration = (f'请求 {model.elapsed:.0f} ms' if model.elapsed else
                        f'等待 {time.monotonic()-model.began:.1f} 秒' if model.status == 'pending' else '未请求')
            title = f'{kind} · {model.label} · {duration}'
            labels = {'accepted': '已采纳', 'rejected': '未采纳', 'pending': '进行中',
                      'compared': '仅对比', 'cancelled': '已取消', 'error': '异常'}
            detail = f'{labels.get(model.status, model.status)} · {model.reason}'
        self.model_title.configure(text=title)
        self.model_text.configure(text=detail)
        size = self.crop.winfo_width(), self.crop.winfo_height()
        key = ((model.frame, model.began, model.box, bool(model.png)) if model else None, size)
        if self.last_crop != key:
            self.crop.delete('all')
            if model and model.png:
                self.draw(self.crop, live.render_crop(model, *size))
            self.last_crop = key
        if self.last_list != revision:
            self.put(self.history, '\n'.join(history) or '等待种植任务开始…')
            count = stats['responses']
            average = f"{stats['ms']/count:.0f} ms" if count else '—'
            self.put(self.numbers, (
                f"本次打开期间 · 实际任务\n\n观察帧数    {self.feed.frames}\n"
                f"识别判断    {stats['decisions']}（同帧同状态去重）\n"
                f"缓存复核通过    {stats['cache']}\n常规识别通过    {stats['normal']}\n\n"
                f"大模型请求    {stats['requests']}\n返回候选框    {stats['candidates']}\n"
                f"最终采纳    {stats['accepted']}\n独立补救成功    {stats['rescued']}\n"
                f"平均请求耗时    {average}\n累计请求耗时    {stats['ms']/1000:.2f} 秒\n\n"
                "独立补救 = 常规定位失败后，模型候选通过业务复核并被保存。"
                "请求耗时不含模型启动与业务复核。暂停画面不暂停统计，关闭后清空。"
                "手动单帧和模型对比不计入。"))
            self.last_list = revision
