"""The Qt view of the existing App controller and its shared Tk view state."""
import os
import re

from PySide6.QtCore import QEvent, QPoint, QSignalBlocker, Qt
from PySide6.QtGui import QFont, QKeySequence, QShortcut, QTextCursor
from PySide6.QtWidgets import (
    QButtonGroup, QCheckBox, QFrame, QGridLayout, QHeaderView, QLineEdit,
    QMainWindow, QMenu, QPlainTextEdit, QScrollArea, QStackedWidget,
    QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from crops import CHOICES, FRIEND_CROP_CHOICES
from desktop_style import Dropdown, TooltipButton, glyph, icon, row, rule, text
from version import __version__


class DesktopWindow(QMainWindow):
    PAGES = ('好友添加', '自动种植', '好友采集', '抖音 / WOL', '通知与推送', '设备与设置', '运行日志')
    SYMBOLS = ('user', 'plant', 'people', 'window', 'bell', 'settings', 'log')

    def __init__(self, controller, session):
        super().__init__()
        self.controller = controller
        self.session = session
        self.refresh_fields = []
        self.trees = []
        self.list_revision = None
        self.nav = []
        self.setWindowTitle(f'星空好友助手 v{__version__}')
        self.setWindowIcon(icon('star', '#146c66'))
        self.resize(1160, 760)
        self.setMinimumSize(940, 620)
        shell = QWidget(objectName='shell')
        self.setCentralWidget(shell)
        outer = row(0)
        outer.setContentsMargins(0, 0, 0, 0)
        shell.setLayout(outer)
        outer.addWidget(self.sidebar())
        content = QVBoxLayout()
        content.setSpacing(0)
        outer.addLayout(content, 1)
        content.addWidget(self.topbar())
        self.stack = QStackedWidget()
        content.addWidget(self.stack, 1)
        for build in (self.friends, self.farm, self.harvest, self.monitor, self.notifications, self.devices, self.logs):
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setWidget(build())
            self.stack.addWidget(scroll)
        footer = QFrame(objectName='footer')
        footer.setMinimumHeight(36)
        foot = row()
        foot.setContentsMargins(28, 6, 28, 6)
        footer.setLayout(foot)
        self.activity = text('', 'muted')
        self.activity.setWordWrap(True)
        self.activity.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        foot.addWidget(self.activity, 1)
        content.addWidget(footer)
        self.bubble = text('')
        self.bubble.setObjectName('bubble')
        self.bubble.setParent(self)
        self.bubble.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.bubble.hide()
        self.select(1)

    def closeEvent(self, event):
        event.ignore()
        self.session.request_close()

    def show_bubble(self, button):
        bubble = self.bubble
        bubble.setText(button.toolTip())
        bubble.adjustSize()
        anchor = button.mapTo(self, QPoint(0, button.height() + 5))
        left = max(8, min(anchor.x(), self.width() - bubble.width() - 10))
        top = anchor.y()
        if top + bubble.height() > self.height() - 8:
            top = button.mapTo(self, QPoint()).y() - bubble.height() - 5
        bubble.move(left, top)
        bubble.raise_()
        bubble.show()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, 'bubble'):
            self.bubble.hide()

    def button(self, value='', symbol=None, tip=None, kind='', action=None, *, name=None):
        button = TooltipButton(value, objectName=kind)
        button.setFixedHeight(36)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        if symbol:
            color = {'primary': '#fff', 'nav': '#c5d6eb'}.get(kind, '#4a6580')
            button.setIcon(icon(symbol, color, 16 if kind == 'help' else 18))
        if tip:
            button.setToolTip(tip)
        button.setAccessibleName(value.strip() or (tip or '').split('\n')[0])
        if name:
            button.setProperty('actionName', name)
        if kind in ('icon', 'help'):
            side = 28 if kind == 'help' else 36
            button.setFixedSize(side, side)
        if action:
            button.clicked.connect(lambda: action())
        elif kind == 'help':
            button.clicked.connect(button.show_help)
        return button

    def action(self, method, value='', symbol=None, tip=None, kind='', args=()):
        return self.button(value, symbol, tip, kind,
                           action=lambda: self.session.invoke(method, *args), name=method)

    def task_button(self, task, *, kind='primary', tip=None):
        color = '#fff' if kind == 'primary' else '#4a6580'
        stop_symbol = 'stop' if task in ('monitor', 'away') else 'pause'
        icons = {state: icon(symbol, color, 18) for state, symbol in
                 (('idle', 'play'), ('active', stop_symbol), ('stopping', stop_symbol))}
        state = None
        button = self.button(kind=kind, name='toggle_' + task,
                             action=lambda: self.session.invoke('toggle_task', task, state))

        def synchronize():
            nonlocal state
            current = self.controller.task_button_state(task)
            if current == state:
                return
            state = current
            caption = self.controller.task_button_caption(task, state)
            button.setText(caption)
            button.setAccessibleName(caption)
            button.setToolTip(tip if tip and state == 'idle' else caption)
            button.setIcon(icons[state])
            button.setEnabled(state != 'stopping')

        self.refresh_fields.append(synchronize)
        synchronize()
        return button

    def sidebar(self):
        rail = QWidget(objectName='rail')
        rail.setFixedWidth(214)
        box = QVBoxLayout(rail)
        box.setContentsMargins(15, 23, 15, 15)
        box.setSpacing(6)
        brand = row(10)
        brand.setContentsMargins(6, 0, 0, 0)
        brand.addWidget(glyph('star', 'mark', 35))
        brand.addWidget(text('星空好友助手', 'brand'), 1)
        box.addLayout(brand)
        box.addSpacing(22)
        self.nav_group = QButtonGroup(self)
        for index, (name, symbol) in enumerate(zip(self.PAGES, self.SYMBOLS)):
            if index in (0, 4):
                if index == 4:
                    box.addSpacing(13)
                caption = text('任务' if index == 0 else '管理', 'railText')
                caption.setContentsMargins(12, 0, 0, 4)
                box.addWidget(caption)
            if index == 6:
                box.addStretch()
                box.addWidget(rule('railRule'))
            button = self.button(f'  {name}', symbol, kind='nav', action=lambda n=index: self.select(n))
            button.setCheckable(True)
            button.setFixedHeight(42)
            self.nav_group.addButton(button, index)
            self.nav.append(button)
            box.addWidget(button)
        return rail

    def topbar(self):
        bar = QFrame(objectName='bar')
        bar.setFixedHeight(58)
        line = row(10)
        line.setContentsMargins(28, 0, 28, 0)
        bar.setLayout(line)
        self.section = text('', 'muted')
        self.crumb = text('', 'strong')
        line.addWidget(self.section)
        line.addWidget(text('›', 'muted'))
        line.addWidget(self.crumb)
        line.addStretch()
        line.addWidget(glyph('phone', '', 22))
        self.connection_mode = text('', 'muted')
        line.addWidget(self.connection_mode)
        line.addWidget(self.button(symbol='settings', tip='打开设备与设置', kind='icon', action=lambda: self.select(5)))
        self.switch_button = self.button('返回旧版', tip='切换到旧版界面', action=lambda: self.session.request_mode('classic'))
        line.addWidget(self.switch_button)
        return bar

    def select(self, index):
        self.bubble.hide()
        self.stack.setCurrentIndex(index)
        self.nav[index].setChecked(True)
        self.section.setText('任务' if index < 4 else '管理')
        self.crumb.setText(self.PAGES[index])
        if index == 6:
            self.session.enqueue(self.refresh_log)

    def page(self, index, help_text):
        widget = QWidget(objectName='page')
        box = QVBoxLayout(widget)
        box.setContentsMargins(28, 21, 28, 21)
        box.setSpacing(14)
        heading = row(6)
        heading.addWidget(text(self.PAGES[index], 'title'))
        heading.addWidget(self.button(symbol='info', tip=help_text, kind='help'))
        heading.addStretch()
        box.addLayout(heading)
        return widget, box, heading

    def card(self, parent, title, symbol, tip=None):
        card = QFrame(objectName='card')
        box = QVBoxLayout(card)
        box.setContentsMargins(16, 13, 16, 13)
        box.setSpacing(10)
        heading = row(9)
        heading.addWidget(glyph(symbol))
        heading.addWidget(text(title, 'section'))
        if tip:
            heading.addWidget(self.button(symbol='info', tip=tip, kind='help'))
        heading.addStretch()
        box.addLayout(heading)
        parent.addWidget(card)
        return box, heading

    def field(self, title, control, tip=None):
        box = QVBoxLayout()
        box.setSpacing(4)
        heading = row(3)
        caption = text(title, 'muted')
        caption.setMinimumHeight(27)
        heading.addWidget(caption)
        if tip:
            heading.addWidget(self.button(symbol='info', tip=tip, kind='help'))
        heading.addStretch()
        control.setAccessibleName(title)
        control.setMinimumHeight(37)
        box.addLayout(heading)
        box.addWidget(control)
        return box

    def entry(self, name, commit=None, placeholder=''):
        variable = getattr(self.controller, name)
        control = QLineEdit(variable.get())
        control.setObjectName(name)
        control.setPlaceholderText(placeholder)
        control.textEdited.connect(lambda value: self.session.enqueue(lambda: variable.set(value)))
        if commit:
            control.editingFinished.connect(lambda: self.session.enqueue(commit))
        self.refresh_fields.append(lambda: self.update_value(control.text(), variable.get(), control.setText))
        return control

    @staticmethod
    def update_value(current, value, setter):
        if current != value:
            setter(value)

    def combo(self, name, options, commit=None, *, editable=False):
        variable = getattr(self.controller, name)
        control = Dropdown()
        control.setObjectName(name)
        control.setEditable(editable)
        if editable:
            control.lineEdit().setPlaceholderText('USB 连接时留空')
            control.lineEdit().textEdited.connect(lambda value: self.session.enqueue(lambda: variable.set(value)))

        def synchronize():
            values = tuple(options() if callable(options) else options)
            value = variable.get()
            if not editable and value not in values:
                values = (value, *values)
            with QSignalBlocker(control):
                if values != tuple(control.itemText(index) for index in range(control.count())):
                    control.clear()
                    control.addItems(values)
                if control.currentText() != value:
                    control.setCurrentText(value)

        def choose(index):
            value = control.itemText(index)
            self.session.enqueue(lambda: self.set_field(variable, value, commit))

        control.activated.connect(choose)
        self.refresh_fields.append(synchronize)
        synchronize()
        return control

    @staticmethod
    def set_field(variable, value, commit):
        variable.set(value)
        if commit:
            commit()

    def toggle(self, title, tip, name, commit, *, enabled_by=None, help_action=None):
        variable = getattr(self.controller, name)
        line = row(4)
        check = QCheckBox(title)
        check.setObjectName(name)
        check.clicked.connect(lambda checked: self.session.enqueue(lambda: self.set_field(variable, checked, commit)))
        line.addWidget(check)
        line.addWidget(self.button(symbol='info', tip=tip, kind='help', action=help_action))
        line.addStretch()

        def synchronize():
            check.setChecked(variable.get())
            if enabled_by is not None:
                check.setEnabled(not enabled_by.instate(['disabled']))

        self.refresh_fields.append(synchronize)
        return line

    def live_label(self, variable, role='muted'):
        item = text('', role)
        item.setWordWrap(True)
        item.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.refresh_fields.append(lambda: self.update_value(item.text(), variable.get(), item.setText))
        return item

    def friends(self):
        widget, box, header = self.page(0, '从抖音评论或消息页采集账号，也可手动录入，每行一个十位 ID。')
        header.addWidget(self.task_button('comments', kind=''))
        header.addWidget(self.task_button('add'))
        tabs = row(6)
        box.addLayout(tabs)
        controls, heading = self.card(box, '账号列表', 'user', '请先核对采集结果。已处理的账号会自动移出待处理列表。')
        self.count_label = text('', 'tag')
        heading.addWidget(self.count_label)
        self.account_pages = QStackedWidget()
        self.account_pages.setMinimumHeight(270)
        self.accounts = QPlainTextEdit()
        self.accounts.setObjectName('accounts')
        self.accounts.setAccessibleName('待处理账号，每行一个十位 ID')
        self.accounts.setPlaceholderText('每行一个十位 ID')
        self.accounts.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        mono = QFont('Cascadia Mono')
        mono.setPixelSize(16)
        self.accounts.setFont(mono)
        self.accounts.textChanged.connect(self.accounts_edited)
        self.account_pages.addWidget(self.accounts)
        c = self.controller
        self.account_tree(c.error_list, (
            ('retry_failed', '重试选中', (False,)), ('retry_failed', '重试全部', (True,)),
            ('resolve_error', '人工确认已处理', ()), ('correct_error', '修正账号', ()),
            ('show_detail', '查看原因', (c.error_list,)),
        ))
        self.account_tree(c.uncertain_list, (
            ('resolve_uncertain', '确认已处理', (True,)), ('resolve_uncertain', '确认未发送，转为可重试', (False,)),
            ('show_detail', '查看原因和截图', (c.uncertain_list,)),
        ))
        self.account_tree(c.history_list, (('show_detail', '查看详情', (c.history_list,)),))
        self.account_tabs = QButtonGroup(self.account_pages)
        for index in range(4):
            tab = self.button(kind='segment', action=lambda n=index: self.account_pages.setCurrentIndex(n))
            tab.setCheckable(True)
            self.account_tabs.addButton(tab, index)
            tabs.addWidget(tab)
        tabs.addStretch()
        self.account_tabs.button(0).setChecked(True)
        self.account_pages.currentChanged.connect(lambda n: self.count_label.setVisible(n == 0))
        controls.addWidget(self.account_pages)
        box.addStretch()
        return widget

    def account_tree(self, source, actions):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        tree = QTreeWidget()
        tree.setObjectName(str(source).rsplit('.', 1)[-1])
        tree.setHeaderLabels(('账号', '原因 / 状态'))
        tree.setRootIsDecorated(False)
        tree.setAlternatingRowColors(True)
        tree.setSelectionMode(QTreeWidget.SelectionMode.ExtendedSelection)
        tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        tree.setAccessibleName('账号处理记录')
        def select_accounts():
            selected = tuple(item.text(0) for item in tree.selectedItems())

            def apply_selection():
                source.selection_set(*(account for account in selected if source.exists(account)))

            self.session.enqueue(apply_selection)

        tree.itemSelectionChanged.connect(select_accounts)
        layout.addWidget(tree, 1)
        buttons = row()
        for method, caption, args in actions:
            buttons.addWidget(self.action(method, caption, args=args))
        buttons.addStretch()
        layout.addLayout(buttons)
        self.account_pages.addWidget(page)
        self.trees.append((tree, source))

    def accounts_edited(self):
        current = self.accounts.toPlainText()
        self.update_pending_count(current)
        self.session.enqueue(lambda: self.apply_accounts(current))

    def apply_accounts(self, accounts):
        source = self.controller.ids
        if source.get('1.0', 'end-1c') != accounts:
            source.delete('1.0', 'end')
            source.insert('1.0', accounts)
            self.controller.refresh_lists()

    def update_pending_count(self, accounts):
        count = sum(re.fullmatch(r'\d{10}', line.strip()) is not None for line in accounts.splitlines())
        title = f'待处理 ({count})'
        tab = self.account_tabs.button(0)
        self.update_value(tab.text(), title, tab.setText)
        self.update_value(tab.accessibleName(), title, tab.setAccessibleName)
        title = f'{count} 个有效 ID'
        self.update_value(self.count_label.text(), title, self.count_label.setText)

    def refresh_accounts(self):
        controller = self.controller
        changed = self.list_revision != controller.list_revision
        if changed:
            self.list_revision = controller.list_revision
            accounts = controller.ids.get('1.0', 'end-1c')
            if accounts != self.accounts.toPlainText():
                with QSignalBlocker(self.accounts):
                    self.accounts.setPlainText(accounts)
            self.update_pending_count(accounts)
            for index in range(1, 4):
                title = controller.tabs.tab(index, 'text')
                tab = self.account_tabs.button(index)
                self.update_value(tab.text(), title, tab.setText)
                self.update_value(tab.accessibleName(), title, tab.setAccessibleName)
        for tree, source in self.trees:
            selection = frozenset(source.selection())
            rows = getattr(tree, '_rows', ())
            updated = tuple(source.item(account, 'values') for account in source.get_children()) if changed else rows
            if updated == rows and selection == getattr(tree, '_selection', None):
                continue
            with QSignalBlocker(tree):
                if updated != rows:
                    tree.clear()
                    for values in updated:
                        item = QTreeWidgetItem(list(map(str, values)))
                        item.setToolTip(1, str(values[1]))
                        tree.addTopLevelItem(item)
                for index in range(tree.topLevelItemCount()):
                    item = tree.topLevelItem(index)
                    item.setSelected(item.text(0) in selection)
            tree._rows = updated
            tree._selection = selection

    def farm(self):
        widget, box, header = self.page(1, '循环收获与播种。作物和启动模式下次启动时生效。\n运行时请保持手机解锁、画面不被遮挡，避免同时手动操作。')
        header.addWidget(self.action('redetect_farm_grid', symbol='grid', tip='等当前手机任务结束。打开自己的花园并关掉遮挡地块的面板，再重新检测。', kind='icon'))
        header.addWidget(self.action('resume_farm_from_garden', '按当前花园状态继续',
                                     tip='手动处理花园后的待确认批次恢复入口。'))
        header.addWidget(self.task_button('farm', tip='开始循环收获与播种'))
        controls, heading = self.card(box, '种植参数', 'plant')
        heading.addWidget(self.live_label(self.controller.farm_icon_status, 'tag'))
        fields = row(15)
        fields.addLayout(self.field('循环作物', self.combo('farm_crop', CHOICES, self.controller.farm_crop_changed), self.controller.FARM_TIMING['crop']), 2)
        fields.addLayout(self.field('成熟时间（分钟）', self.entry('farm_minutes', self.save('minutes')), '可设 0.1～1440 分钟。' + self.controller.FARM_TIMING['minutes']), 1)
        fields.addLayout(self.field('点击间隔（毫秒）', self.entry('farm_interval_ms', self.save('click_interval_ms')), '可设 50～3000 毫秒。' + self.controller.FARM_TIMING['click_interval_ms'] + '\n低于 200 毫秒时，请先观察手机是否漏点。'), 1)
        controls.addLayout(fields)
        assets = row(15)
        assets.addLayout(self.swipe_speed_field('seedbar_scroll_speed'), 1)
        custom = self.entry('farm_custom_name', self.save('custom_name'), '自定义作物名称')
        assets.addLayout(self.field('自定义作物名称', custom, self.controller.FARM_TIMING['custom_name']), 1)
        assets.addWidget(self.action('capture_farm_crop', symbol='camera', tip='等当前手机任务结束。打开手机作物栏并确保图标可见，再采集图标。', kind='icon'))
        assets.addStretch(1)
        controls.addLayout(assets)
        self.farm_settings_feedback = self.live_label(self.controller.farm_settings_status, 'small')
        controls.addWidget(self.farm_settings_feedback)
        controls, _ = self.card(box, '运行选项', 'settings', '悬停各选项旁的图标查看生效时机。普通循环可在倒计时时调整多数运行参数。')
        grid = QGridLayout()
        grid.setHorizontalSpacing(20)
        grid.setVerticalSpacing(3)
        options = (
            ('设备端批量点击', '一条命令最多点击 24 次。暂停在本组结束后生效。', 'farm_device_batch', 'device_batch', None),
            ('Windows 定时运行', '本轮后关闭窗口，由 Windows 启动下一轮。需保持登录。', 'farm_schedule', 'scheduled', None),
            ('自动打开鸿蒙星空', '检查手机前台并尝试打开星空。手机需要解锁。', 'farm_auto_open', 'auto_open', None),
            ('等待时采集好友', '种植等待期间自动采集。采集间隔在「好友采集」里设置。', 'farm_friend_harvest', 'friend_harvest', None),
            ('异常后自动恢复', '普通循环持续重试，Windows 定时种植最多重试 3 次。', 'farm_auto_recover', 'auto_recover', None),
            ('等待时关闭星空', '下次检查时重新打开，与等待时采集好友互斥。', 'farm_close_star', 'close_star_after_planting', self.controller.close_star_check),
            ('地块视觉补识别（Beta）', '启用视觉模型辅助识别地块。', 'farm_grid_model_beta', 'grid_model_beta', None),
            ('定位失败时使用本地模型', '首轮用于作物栏。', 'farm_local_seedbar_model', 'local_seedbar_model', None),
            ('慢速兼容模式', '适合动画较慢的手机。操作后多次截图，确认画面稳定再继续。', 'farm_slow_mode', 'slow_mode', None),
            ('防烧屏兼容模式', '识别时排除 WOL 悬浮窗。手机需授权屏幕采集，支持普通循环。', 'farm_burn_in_capture', 'burn_in_capture', None),
            ('关闭星空后恢复悬浮窗', '关闭后恢复 WOL 悬浮窗，重开前临时隐藏。抖音监听期间不可用。', 'farm_overlay_when_closed', 'overlay_when_star_closed', self.controller.overlay_check),
        )
        for index, (title, tip, name, key, enabled_by) in enumerate(options):
            grid.addLayout(self.toggle(title, tip + '\n' + self.controller.FARM_TIMING[key], name, self.save(key), enabled_by=enabled_by), index // 2, index % 2)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        controls.addLayout(grid)
        model = row()
        model.addWidget(self.action('download_local_model', '下载本地模型', tip='首次下载约 3.1 GB。下载中再次点击可暂停。'))
        model.addWidget(self.live_label(self.controller.model_download_status), 1)
        controls.addLayout(model)
        controls.addWidget(rule())
        schedule = row()
        schedule.addWidget(self.live_label(self.controller.schedule_status))
        schedule.addStretch()
        self.cancel_schedule = self.action('cancel_farm_schedule', symbol='stop', tip='取消 Windows 定时任务', kind='icon')
        schedule.addWidget(self.cancel_schedule)
        controls.addLayout(schedule)
        controls, heading = self.card(box, '花园订单', 'log', '读取当前花园订单数量。')
        heading.addWidget(self.live_label(self.controller.garden_order_status, 'state'))
        heading.addWidget(self.action('count_garden_orders', '清点订单', 'refresh', '普通循环运行中会排队，作物倒计时继续。'))
        speed = row()
        speed.addLayout(self.swipe_speed_field('order_scroll_speed'), 1)
        speed.addStretch(2)
        controls.addLayout(speed)
        box.addStretch()
        return widget

    def swipe_speed_field(self, key):
        label, default, (minimum, maximum) = self.controller.SWIPE_SETTINGS[key]
        tip = f'可设 {minimum}～{maximum}，默认 {default}。数值越大，手势越快。回车或离开焦点后保存。普通循环的下次滑动生效，作物倒计时继续。'
        return self.field(f'{label}（像素/秒）', self.entry(key, self.save(key)), tip)

    def save(self, setting):
        return lambda: self.controller.save_farm_preference(setting)

    def harvest(self):
        widget, box, header = self.page(2, '可以独立运行或在种植等待期间采集。连续无可采集好友时等待两分钟。')
        header.addWidget(self.task_button('friends'))
        controls, _ = self.card(box, '采集参数', 'people', '指定作物逐株复核。每天最多发送 200 次采集触摸。')
        crops = row(15)
        crops.addLayout(self.field('采集作物', self.combo('farm_friend_crop', FRIEND_CROP_CHOICES,
                                                     self.save('friend_crop')), '选择单一作物时，先录入好友花园里的成熟作物样本。'), 1)
        crops.addWidget(self.button('录入成熟作物样本', 'target', action=lambda: self.session.enqueue(
            self.controller.capture_friend_crop)), alignment=Qt.AlignmentFlag.AlignBottom)
        crops.addStretch(1)
        controls.addLayout(crops)
        mode = row()
        tip = self.controller.FARM_TIMING['friend_fast_mode']
        mode.addLayout(self.toggle('快速模式', tip, 'farm_friend_fast_mode', self.save('friend_fast_mode'),
                                   help_action=lambda: self.session.enqueue(self.controller.show_friend_region_comparison)), 1)
        mode.addWidget(self.action('capture_friend_region', '框选识别范围', 'target'))
        controls.addLayout(mode)
        interval = row(15)
        interval.addLayout(self.field('好友点击间隔（毫秒）', self.entry('farm_friend_interval_ms', self.save('friend_interval_ms')), '可设 50～3000 毫秒。' + self.controller.FARM_TIMING['friend_interval_ms']), 1)
        interval.addLayout(self.swipe_speed_field('friend_refresh_speed'), 1)
        interval.addStretch(1)
        controls.addLayout(interval)
        controls.addWidget(self.live_label(self.controller.farm_settings_status, 'small'))
        _, heading = self.card(box, '采集状态', 'log')
        self.friend_status = text('', 'state')
        heading.addWidget(self.friend_status)
        box.addStretch()
        return widget

    def monitor(self):
        widget, box, header = self.page(3, '先在手机 WOL 手动开启悬浮窗。抖音在前台时解除外部隐藏，离开时临时隐藏。')
        header.addWidget(self.task_button('monitor'))
        controls, _ = self.card(box, '监听设置', 'settings')
        fields = row(15)
        fields.addLayout(self.field('悬浮窗控制方式', text('HDC TCP · 临时透明隐藏', 'state'), '保留窗口实例与手机上的开关。监听期间由监听接管悬浮窗。'), 2)
        fields.addLayout(self.field('检测间隔（秒）', self.combo('monitor_interval', ('1', '2', '3', '4', '5'), self.controller.change_monitor_interval), '选择后保存，后续检测使用新间隔。'), 1)
        self.monitor_target_entry = self.entry('monitor_target', self.controller.change_monitor_settings, '自动选择')
        fields.addLayout(self.field('HDC 设备', self.monitor_target_entry, '留空时选择唯一设备。多台设备时填写序列号。停止监听并完成恢复后可更换。'), 2)
        controls.addLayout(fields)
        controls, heading = self.card(box, '实时状态', 'window')
        values = self.controller.monitor_fields
        heading.addWidget(self.live_label(values['running'], 'state'))
        grid = QGridLayout()
        grid.setVerticalSpacing(11)
        labels = (
            ('device', 'HDC 设备'), ('focus', '焦点窗口'), ('bundle', '当前前台应用'),
            ('state', '抖音前台状态'), ('forward', 'HDC TCP 转发'),
            ('tcp', 'WOL TCP 服务'), ('windows', '用户配置窗口'), ('instances', '实际存活窗口'),
            ('placement', '窗口位置'), ('last_success', '最近成功状态'), ('last_result', '最近控制结果'),
            ('reason', '判断依据'),
        )
        for index, (key, name) in enumerate(labels):
            column = index % 2 * 2
            grid.addWidget(text(name, 'muted'), index // 2, column, Qt.AlignmentFlag.AlignTop)
            grid.addWidget(self.live_label(values[key]), index // 2, column + 1)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        controls.addLayout(grid)
        box.addStretch()
        return widget

    def notifications(self):
        widget, box, _ = self.page(4, '管理 WOL 配对、手机订阅和外出收获提醒。')
        controls, _ = self.card(box, 'WOL 推送', 'phone', '刷新状态只查询配对和订阅，不发送通知，也不占用手机操作。')
        for variable in (self.controller.wol_pair_status, self.controller.wol_sender_status,
                         self.controller.wol_subscription_status, self.controller.wol_operation_status):
            label = self.live_label(variable)
            label.setWordWrap(True)
            controls.addWidget(label)
        line = row()
        self.wol_buttons = {}
        for method, (title, tip) in self.controller.WOL_ACTIONS.items():
            group = row(3)
            button = self.action(method, title, tip=tip)
            self.wol_buttons[method] = button
            group.addWidget(button)
            group.addWidget(self.button(symbol='info', tip=tip, kind='help'))
            line.addLayout(group)
        line.addStretch()
        controls.addLayout(line)
        refresh = row()
        refresh.addWidget(self.button('刷新推送状态', 'refresh', action=lambda: self.session.enqueue(
            lambda: self.controller.refresh_wol_status(query=True))))
        refresh.addStretch()
        controls.addLayout(refresh)
        controls, _ = self.card(box, '外出收获提醒', 'bell', '使用「自动种植」中的作物与成熟时间。开启后由 Windows 计划任务发送提醒。')
        controls.addWidget(self.live_label(self.controller.schedule_status))
        line = row()
        line.addWidget(self.task_button('away', kind=''))
        self.harvest_test = self.action('start_harvest_test', '测试外出推送', tip=self.controller.HARVEST_TEST_HELP)
        line.addWidget(self.harvest_test)
        line.addStretch()
        controls.addLayout(line)
        controls.addWidget(self.live_label(self.controller.harvest_test_status))
        controls, _ = self.card(box, '锁屏暂停推送测试', 'window', self.controller.LOCK_TEST_HELP)
        line = row()
        self.lock_test = self.action('start_lock_pause_test', '测试锁屏任务暂停推送', tip=self.controller.LOCK_TEST_HELP)
        line.addWidget(self.lock_test)
        line.addStretch()
        controls.addLayout(line)
        controls.addWidget(self.live_label(self.controller.lock_pause_test_status))
        box.addStretch()
        return widget

    def devices(self):
        widget, box, header = self.page(5, '配置 HDC、OCR、设备连接与页面识别。')
        header.addWidget(self.action('check', '检查连接', 'phone', '待当前手机任务结束后检查。', kind='primary'))
        controls, _ = self.card(box, '设备连接', 'phone')
        line = row()
        address = self.combo('tcp_address', lambda: self.controller.tcp_box['values'], editable=True)
        address.setInsertPolicy(address.InsertPolicy.NoInsert)

        def check_on_enter():
            value = address.currentText()
            self.session.enqueue(lambda: self.set_field(self.controller.tcp_address, value, self.controller.check))

        check_shortcut = QShortcut(address)
        check_shortcut.setKeys([QKeySequence(Qt.Key.Key_Return), QKeySequence(Qt.Key.Key_Enter)])
        check_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        check_shortcut.setAutoRepeat(False)
        check_shortcut.activated.connect(check_on_enter)
        line.addLayout(self.field('TCP 地址', address, '输入或选择地址后按回车检查连接。USB 留空。'), 1)
        line.addStretch(1)
        controls.addLayout(line)
        locate = self.button('重新识别页面位置', 'target', name='redetect_page')
        menu = QMenu(locate)
        for name in ('星空寻友', '我的花园', '花园订单', '好友花园', '好友列表', '抖音评论或消息'):
            menu.addAction(name, lambda n=name: self.session.invoke('redetect_page', n))
        locate.setMenu(menu)
        line = row()
        line.addWidget(locate)
        self.recover = self.action('recover_hdc', '重启 HDC 后恢复', 'refresh')
        line.addWidget(self.recover)
        line.addStretch()
        controls.addLayout(line)
        controls, _ = self.card(box, '本机工具', 'settings')
        for name, title in (('hdc', 'HDC 路径'), ('ocr', 'OCR 路径')):
            line = row()
            line.addLayout(self.field(title, self.entry(name)), 1)
            line.addWidget(self.action('choose', symbol='folder', tip=f'选择{title}', kind='icon',
                                       args=(getattr(self.controller, name),)), 0, Qt.AlignmentFlag.AlignBottom)
            controls.addLayout(line)
        controls, _ = self.card(box, '屏幕常亮', 'window')
        controls.addLayout(self.toggle('运行时保持屏幕常亮', self.controller.AWAKE_TIMING,
                                       'awake_enabled', self.controller.update_screen_awake))
        line = row()
        line.addLayout(self.field('常亮间隔（秒）', self.entry('awake_interval', self.controller.update_screen_awake),
                                  '可设 1～3600 秒。'), 1)
        line.addStretch(2)
        controls.addLayout(line)
        box.addStretch()
        return widget

    def logs(self):
        widget, box, header = self.page(6, '查看各任务的处理记录。')
        header.addWidget(self.action('clear_log_preview', '清空预览', tip='清空界面日志，保留日志文件'))
        header.addWidget(self.action('open_logs', '打开日志目录', 'folder'))
        controls, _ = self.card(box, '处理记录', 'log')
        self.log_box = QPlainTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setMinimumHeight(300)
        self.log_box.setAccessibleName('处理记录')
        self.log_index = '1.0'
        self.log_preview_revision = self.controller.log_preview_revision
        controls.addWidget(self.log_box, 1)
        box.setStretchFactor(controls.parentWidget(), 1)
        return widget

    def refresh_log(self):
        source = self.controller.logbox
        if self.log_preview_revision != self.controller.log_preview_revision:
            self.log_box.clear()
            self.log_index = '1.0'
            self.log_preview_revision = self.controller.log_preview_revision
        end = source.index('end-1c')
        if end == self.log_index:
            return
        scrollbar = self.log_box.verticalScrollBar()
        scroll_to_latest = scrollbar.value() == scrollbar.maximum()
        cursor = QTextCursor(self.log_box.document())
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertText(source.get(self.log_index, end))
        self.log_index = end
        if scroll_to_latest:
            scrollbar.setValue(scrollbar.maximum())

    def refresh(self, *, allow_switch):
        c = self.controller
        for synchronize in self.refresh_fields:
            synchronize()
        self.refresh_accounts()
        if self.stack.currentIndex() == 6:
            self.refresh_log()
        self.update_value(self.activity.text(), c.status.get(), self.activity.setText)
        mode = 'TCP 连接模式' if c.tcp_address.get().strip() else 'USB 连接模式'
        self.update_value(self.connection_mode.text(), mode, self.connection_mode.setText)
        self.switch_button.setEnabled(allow_switch)
        self.monitor_target_entry.setEnabled(not c.monitor.running)
        self.recover.setVisible(bool(self.controller.hdc_recovery_button.winfo_manager()))
        for method, button in self.wol_buttons.items():
            button.setEnabled(c.wol_actions_enabled[method])
        self.harvest_test.setEnabled(not c.harvest_test_button.instate(['disabled']))
        self.lock_test.setEnabled(not c.lock_pause_test_button.instate(['disabled']))
        self.cancel_schedule.setVisible(not c.harvest_reminder_active)
        friend_status = {'idle': '未运行', 'active': '采集中', 'stopping': '正在暂停'}
        state = c.task_button_state('friends')
        limited = c.garden_control is not None and c.garden_control.friend_limit_reached
        status = '今日已达 200 次，等待次日' if state == 'active' and limited else friend_status[state]
        self.update_value(self.friend_status.text(), status, self.friend_status.setText)
        self.farm_settings_feedback.setVisible(not c.farm_settings_status.get().startswith('参数修改后'))
