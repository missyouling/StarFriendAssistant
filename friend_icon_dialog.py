"""Offline editor for a pair of screenshots obtained by the normal phone queue."""
import tkinter as tk
from tkinter import messagebox, ttk

import cv2
from PIL import Image, ImageTk

from friend_icons import IconError, LABELS, REGIONS, builtin, preview
from farm import FarmStopped


def photo(widget, image, scale=1):
    image = image.resize(tuple(round(n * scale) for n in image.size), Image.Resampling.LANCZOS)
    widget.image = ImageTk.PhotoImage(image, master=widget)
    return widget.image


def picture(patch):
    return Image.fromarray(cv2.cvtColor(patch, cv2.COLOR_BGR2RGB))


def show_recognition(app, report=None):
    """Same modeless entry from both desktops. Opening it never touches the phone."""
    from recognition_tools import NAMES, PAGES, TOOLS
    win = app.dialog_window('识别与定位管理')
    panel = ttk.Frame(win, padding=14)
    panel.pack(fill='both', expand=True)
    ttk.Label(panel, text='当前页面检测 · 只读，不点击手机').pack(anchor='w')
    bar = ttk.Frame(panel)
    bar.pack(fill='x', pady=(6, 4))
    page = ttk.Combobox(bar, state='readonly', values=PAGES, width=16)
    page.current(PAGES.index(report.page) if report and report.page in PAGES else 0)
    page.pack(side='left')

    def inspect():
        if app.inspect_current_page(page.get()):
            win.destroy()

    ttk.Button(bar, text='检测当前页面', command=inspect).pack(side='left', padx=8)
    ttk.Button(bar, text='新设备体检', command=lambda: app.device_preflight() and win.destroy()).pack(side='right')
    ttk.Label(panel, text='手动打开目标页面。自动判断不准时，选定实际页面后再测。').pack(anchor='w')
    keys = tuple(LABELS) + tuple(TOOLS)
    if report:
        table = ttk.Treeview(panel, columns=('status', 'name', 'result'), show='headings',
                             height=min(4, len(report.checks)), selectmode='browse')
        for col, label, width in (('status', '结果', 64), ('name', '识别项', 174), ('result', '检查结果', 288)):
            table.heading(col, text=label)
            table.column(col, width=width, stretch=col == 'result', anchor='w')
        table.tag_configure('failed', foreground='#b03321')
        table.pack(fill='x', pady=(7, 3))
        for item in report.checks:
            table.insert('', 'end', iid=item.key,
                         values=('通过' if item.passed else '未通过', item.title, item.detail),
                         tags=() if item.passed else ('failed',))
        explanation = ttk.Label(panel, wraplength=510, justify='left')
        explanation.pack(anchor='w')
    ttk.Separator(panel).pack(fill='x', pady=9)
    ttk.Label(panel, text='模板与专项校准 · 选择识别项').pack(anchor='w')
    choice = ttk.Combobox(panel, state='readonly', values=[NAMES[key] for key in keys], width=44, height=15)
    choice.pack(fill='x', pady=5)
    choice.current(0)
    hint = ttk.Label(panel, wraplength=510, justify='left')
    hint.pack(anchor='w')

    def key():
        return keys[choice.current()]

    def open_tool():
        selected = key()
        if selected in LABELS:
            if app.capture_friend_icon(selected):
                win.destroy()
        else:
            getattr(app, TOOLS[selected][2])()

    action = ttk.Button(panel, command=open_tool)
    action.pack(fill='x', pady=(8, 6))
    ttk.Button(panel, text='清除当前设备作物栏缓存', command=app.clear_runtime_tray).pack(fill='x', pady=(0, 6))
    ttk.Label(panel, text='管理模板时将获取两张截图，验证唯一匹配后手动保存。支持删除版本、恢复默认。'
              '运行中请等准备窗口出现后再切换页面。', wraplength=510).pack(anchor='w')

    def explain(event=None):
        action.configure(state='normal')
        selected = key()
        if selected in LABELS:
            hint.configure(text=app.ICON_GUIDE[selected][1] + ' 若样式已变化，请重新框选并复测。')
            action.configure(text='获取截图并管理模板')
        else:
            hint.configure(text=TOOLS[selected][1])
            action.configure(text='打开校准：' + NAMES[selected])

    choice.bind('<<ComboboxSelected>>', explain)
    explain()
    if report:
        def select(event=None):
            if not table.selection():
                return
            selected = table.selection()[0]
            item = next(check for check in report.checks if check.key == selected)
            explanation.configure(text=f'{report.page} · {item.title}：{item.detail}')
            if selected in keys:
                choice.current(keys.index(selected))
                explain()
            else:
                choice.set('')
                hint.configure(text='请先按上方提示处理，再重新检测。此问题不必更换模板。')
                action.configure(text='未选择校准项', state='disabled')

        table.bind('<<TreeviewSelect>>', select)
        table.selection_set(report.target or report.checks[0].key)
        select()
    return win


class IconEditor:
    def __init__(self, app, helper, store, frames, source):
        self.app, self.helper, self.store = app, helper, store
        self.frames, self.source, self.name = frames, source, store.name
        self.pending = self.start = None
        self.reported = set()
        self.context = f'{LABELS[self.name]}（{store.size[0]}×{store.size[1]}）'
        win = self.window = app.dialog_window('图标模板管理 · ' + self.context)
        panel = ttk.Frame(win, padding=12)
        panel.pack(fill='both', expand=True)
        ttk.Label(panel, text='在虚线内拖框选中完整图标和文字，松开后用第二张截图验证。').pack(anchor='w')
        x, y, r, b = REGIONS[self.name]
        h, w = frames[0].shape[:2]
        self.area = (max(0, x-30), max(0, y-36), min(w, r+30), min(h, b+36))
        width, height = self.area[2]-self.area[0], self.area[3]-self.area[1]
        self.scale = min(1.65, max(300, win.winfo_screenheight()-235)/height,
                         max(280, win.winfo_screenwidth()-410)/width)
        body = ttk.Frame(panel)
        body.pack(pady=10)
        self.canvas = tk.Canvas(body, width=round(width*self.scale), height=round(height*self.scale),
                                highlightthickness=0, cursor='crosshair')
        self.canvas.pack(side='left')
        side = ttk.Frame(body, padding=(14, 0, 0, 0))
        side.pack(side='left', fill='y')
        ttk.Label(side, text='当前设备 · 已有版本').pack(anchor='w')
        self.choice = ttk.Combobox(side, state='readonly', width=23)
        self.choice.pack(fill='x', pady=5)
        self.choice.bind('<<ComboboxSelected>>', self.select)
        self.thumb = ttk.Label(side, anchor='center')
        self.thumb.pack(pady=6)
        self.delete = ttk.Button(side, text='删除所选版本', command=self.remove)
        self.delete.pack(fill='x')
        ttk.Button(side, text='恢复此图标默认设置', command=lambda: self.remove(True)).pack(fill='x', pady=5)
        ttk.Separator(side).pack(fill='x', pady=8)
        self.status = ttk.Label(side, text='等待框选。验证不点击手机。', wraplength=216, justify='left')
        self.status.pack(anchor='w', pady=5)
        self.save = ttk.Button(side, text='保存为新版本', command=self.commit, state='disabled')
        self.save.pack(fill='x', side='bottom')
        bar = ttk.Frame(panel)
        bar.pack(fill='x')
        ttk.Button(bar, text='重新截图', command=self.recapture).pack(side='left')
        ttk.Button(bar, text='重新框选', command=self.reset).pack(side='left', padx=6)
        ttk.Button(bar, text='关闭', command=win.destroy).pack(side='right')
        self.canvas.bind('<ButtonPress-1>', self.press)
        self.canvas.bind('<B1-Motion>', self.drag)
        self.canvas.bind('<ButtonRelease-1>', self.release)
        self.draw(0)
        self.refresh()

    def refresh(self):
        names = ['return_home', 'return_home_v2'] if self.name == 'return_home' else [self.name]
        self.defaults = [builtin(self.helper, key) for key in names]
        self.stamp = None
        try:
            self.stamp = self.store.revision()
            self.versions = self.store.load()
        except (IconError, OSError) as exc:
            self.versions = []
            self.status.configure(text=str(exc))
        self.choice['values'] = ([f'内置 {i+1}' for i in range(len(names))] +
                                 [f'自定义 {i+1}' for i in range(len(self.versions))])
        self.choice.current(len(names)+len(self.versions)-1)
        self.select()

    def select(self, event=None):
        index = self.choice.current()
        image = picture((self.defaults+self.versions)[index])
        self.thumb.configure(image=photo(self.thumb, image, min(2, 205/image.width, 116/image.height)))
        self.delete.configure(state='normal' if index >= len(self.defaults) else 'disabled')

    def rect(self, box, **kwargs):
        coords = [(v-self.area[i%2])*self.scale for i, v in enumerate(box)]
        self.canvas.create_rectangle(*coords, width=2, **kwargs)

    def draw(self, index):
        self.canvas.delete('all')
        image = picture(self.frames[index]).crop(self.area)
        self.canvas.create_image(0, 0, anchor='nw', image=photo(self.canvas, image, self.scale))
        self.rect(REGIONS[self.name], outline='#ffe078', dash=(5, 4))

    def reset(self):
        self.pending = self.start = None
        self.save.configure(state='disabled')
        self.status.configure(text='请在第一张截图上框选。')
        self.draw(0)

    def press(self, event):
        self.reset()
        self.start = event.x, event.y

    def drag(self, event):
        if self.start:
            self.canvas.delete('drag')
            self.canvas.create_rectangle(*self.start, event.x, event.y, outline='#68eaff', width=2, tags='drag')

    def release(self, event):
        if not self.start:
            return
        x, y = self.start
        self.start = None
        box = tuple(round(v/self.scale)+self.area[i%2] for i, v in enumerate(
            (min(x, event.x), min(y, event.y), max(x, event.x), max(y, event.y))))
        try:
            patch, (score, found) = preview(self.helper, self.frames, self.name, box, self.versions)
        except (IconError, OSError) as exc:
            self.status.configure(text=f'{exc} 可直接重新框选。')
            if str(exc) not in self.reported:
                self.reported.add(str(exc))
                self.app.log(f'{self.context} 验证失败：{exc} 请重新框选或重新截图。')
                self.helper.save_icon_diagnostic(self.frames[1], self.name)
            return
        self.draw(1)
        self.rect(found, outline='#38ff9e')
        self.pending = patch
        self.status.configure(text=f'第二张截图唯一匹配，分数 {score:.3f}。请确认绿框中心指向「{LABELS[self.name]}」。')
        self.save.configure(state='normal')

    def write(self, versions, action):
        try:
            with self.app.save_garden_selection(self.source):
                if self.stamp != self.store.revision():
                    raise IconError('版本已变化，请重新截图。')
                if versions:
                    self.store.load()
                self.store.replace(versions)
        except (IconError, FarmStopped, RuntimeError, OSError) as exc:
            self.status.configure(text=str(exc))
            return
        self.reset()
        self.refresh()
        self.status.configure(text=action)
        self.app.log(f'{self.context}：{action}')

    def commit(self):
        if self.pending is not None:
            self.write([*self.versions, self.pending], '已保存新图标，下次定位时生效。')

    def remove(self, all_versions=False):
        index = self.choice.current()-len(self.defaults)
        if not all_versions and index < 0:
            return
        prompt = '删除此设备当前尺寸下该图标的所有自定义版本？' if all_versions else '删除所选的自定义版本？'
        if messagebox.askyesno('图标模板管理', prompt, parent=self.window):
            remaining = [] if all_versions else self.versions[:index]+self.versions[index+1:]
            self.write(remaining, '已恢复内置模板。' if not remaining else '已删除所选版本。')

    def recapture(self):
        if self.app.capture_friend_icon(self.name):
            self.window.destroy()
