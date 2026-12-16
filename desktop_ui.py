"""The Qt view of the existing App controller and its shared Tk view state."""
import io
import os
import re
import sys
import time
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Thread

from PySide6.QtCore import QEvent, QPoint, QSignalBlocker, Qt, QTimer, QUrl
from PySide6.QtGui import QFont, QKeySequence, QPixmap, QShortcut, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import (
    QApplication, QBoxLayout, QButtonGroup, QCheckBox, QDialog, QFrame, QGridLayout, QHeaderView, QLineEdit,
    QMainWindow, QMenu, QMessageBox, QPlainTextEdit, QScrollArea, QStackedWidget,
    QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from desktop_style import Dropdown, TooltipButton, glyph, icon, row, rule, text
from desktop_support import PUBLIC_UI_SECONDS, SupportRoll, load_public_supporters, supporter_entries
from version import __version__
from notification_preferences import DOWNLOAD_HELP, DOWNLOAD_URL
from wol_qr_pairing import qr_image


SUPPORT_CODES = (
    ('微信赞赏码', '微信赞赏码PixPin_2026-12-02_10-44-44.png'),
    ('支付宝收款码', '支付宝PixPin_2026-12-02_10-45-29.png'),
)
def support_docs_dir():
    root = Path(sys.executable).resolve().parent if getattr(sys, 'frozen', False) else Path(__file__).resolve().parent
    return root / 'docs'


class LogPreview(QPlainTextEdit):
    def __init__(self, directory):
        super().__init__()
        self.setReadOnly(True)
        self.viewport().setMouseTracking(True)
        self.directory = Path(directory).resolve()
        self.image_paths = re.compile(
            rf'{re.escape(str(self.directory))}[\\/][^\r\n<>:"|?*]+?\.(?:jpe?g|png)(?=$|[\s；（），。！？;(),])',
            re.IGNORECASE,
        )
        self.pressed_link = None

    def append_log(self, text):
        cursor = QTextCursor(self.document())
        cursor.movePosition(QTextCursor.MoveOperation.End)
        plain = QTextCharFormat()
        link = QTextCharFormat()
        link.setAnchor(True)
        link.setFontUnderline(True)
        link.setForeground(self.palette().link())
        end = 0
        for match in self.image_paths.finditer(text):
            cursor.insertText(text[end:match.start()], plain)
            path = match.group()
            link.setAnchorHref(QUrl.fromLocalFile(path).toString())
            cursor.insertText(path, link)
            end = match.end()
        cursor.insertText(text[end:], plain)

    def mousePressEvent(self, event):
        self.pressed_link = None
        if event.button() == Qt.MouseButton.LeftButton and event.modifiers() == Qt.KeyboardModifier.NoModifier:
            position = event.position().toPoint()
            if href := self.anchorAt(position):
                self.pressed_link = (position, href)
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        position = event.position().toPoint()
        self.viewport().setCursor(Qt.CursorShape.PointingHandCursor if self.anchorAt(position)
                                  else Qt.CursorShape.IBeamCursor)
        if self.pressed_link and (position - self.pressed_link[0]).manhattanLength() >= QApplication.startDragDistance():
            self.pressed_link = None
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        pressed = self.pressed_link
        self.pressed_link = None
        super().mouseReleaseEvent(event)
        if (pressed and event.button() == Qt.MouseButton.LeftButton and
                event.modifiers() == Qt.KeyboardModifier.NoModifier and not self.textCursor().hasSelection()):
            position = event.position().toPoint()
            if ((position - pressed[0]).manhattanLength() < QApplication.startDragDistance() and
                    self.anchorAt(position) == pressed[1]):
                self.open_image(pressed[1])

    def open_image(self, href):
        url = QUrl(href)
        if not url.isLocalFile():
            return
        try:
            path = Path(url.toLocalFile()).resolve(strict=True)
            if not path.is_relative_to(self.directory) or path.suffix.lower() not in ('.jpg', '.jpeg', '.png'):
                return
            if not path.is_file():
                raise FileNotFoundError(path)
            os.startfile(str(path))
        except FileNotFoundError:
            QMessageBox.warning(self, '无法打开日志图片', '图片文件已找不到，可能已被移动或删除。')
        except OSError as exc:
            QMessageBox.warning(self, '无法打开日志图片', str(exc))


class DesktopWindow(QMainWindow):
    PAGES = ('好友添加', '自动种植', '极限种植', '好友采集', '抖音 / WOL', '通知与推送', '设备与设置', '运行日志', '支持作者')
    SYMBOLS = ('user', 'plant', 'plant', 'people', 'window', 'bell', 'settings', 'log', 'heart')
    SUMMARIES = (
        '管理待处理账号、失败重试和处理历史。',
        '设置收获与播种循环，查看订单和 Windows 定时任务。',
        '仅绑定本机的独立极速实验流程，查看真实耗时。',
        '选择采集作物，设置识别方式和刷新频率。',
        '查看前台应用和手机悬浮窗的实时状态。',
        '管理手机配对、推送订阅和外出收获提醒。',
        '检查连接、重新识别页面位置，设置本机工具。',
        '查看任务记录，点击日志中的图片路径打开诊断图。',
        '如果助手帮上了忙，欢迎用你喜欢的方式支持这个开源项目。',
    )

    def __init__(self, controller, session):
        super().__init__()
        self.controller = controller
        self.session = session
        self.refresh_fields = []
        self.trees = []
        self.list_revision = None
        self.nav = []
        self.page_intros = []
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
        for build in (self.friends, self.farm, self.extreme, self.harvest, self.monitor, self.notifications, self.devices, self.logs,
                      self.support):
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.Shape.NoFrame)
            scroll.setWidget(build())
            self.stack.addWidget(scroll)
        footer = QFrame(objectName='footer')
        footer.setMinimumHeight(40)
        foot = row()
        foot.setContentsMargins(28, 6, 28, 6)
        footer.setLayout(foot)
        foot.addWidget(text('运行动态', 'footerTitle'), 0, Qt.AlignmentFlag.AlignTop)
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
        direction = self.page_intro_direction(event.size().width())
        for layout in self.page_intros:
            if layout.direction() != direction:
                layout.setDirection(direction)
        if hasattr(self, 'bubble'):
            self.bubble.hide()

    @staticmethod
    def page_intro_direction(width):
        return (QBoxLayout.Direction.TopToBottom if width < 1080
                else QBoxLayout.Direction.LeftToRight)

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
                 (('idle', 'play'), ('blocked', 'play'), ('active', stop_symbol), ('stopping', stop_symbol))}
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
            button.setEnabled(state not in ('stopping', 'blocked'))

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
        caption = text('桌面工作台', 'railText')
        caption.setContentsMargins(12, 3, 0, 0)
        box.addWidget(caption)
        box.addSpacing(15)
        self.nav_group = QButtonGroup(self)
        for index, (name, symbol) in enumerate(zip(self.PAGES, self.SYMBOLS)):
            if index in (0, 5):
                if index == 5:
                    box.addSpacing(13)
                caption = text('任务' if index == 0 else '管理', 'railText')
                caption.setContentsMargins(12, 0, 0, 4)
                box.addWidget(caption)
            if index == 7:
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
        self.connection_mode = text('', 'muted')
        connection = QFrame(objectName='connectionChip')
        connection_row = row(4)
        connection_row.setContentsMargins(7, 2, 10, 2)
        connection_row.addWidget(glyph('phone', '', 22))
        connection_row.addWidget(self.connection_mode)
        connection.setLayout(connection_row)
        line.addWidget(connection)
        line.addWidget(self.action('show_saved_previews', '查看已保存样本与框选', 'target',
                                   tip='只读打开本机样本和框选，不连接手机。'))
        line.addWidget(self.button(symbol='settings', tip='打开设备与设置', kind='icon', action=lambda: self.select(6)))
        self.switch_button = self.button('返回旧版', tip='切换到旧版界面', action=lambda: self.session.request_mode('classic'))
        line.addWidget(self.switch_button)
        return bar

    def select(self, index):
        self.bubble.hide()
        self.stack.setCurrentIndex(index)
        self.nav[index].setChecked(True)
        self.section.setText('关于' if index == 8 else '任务' if index < 5 else '管理')
        self.crumb.setText(self.PAGES[index])
        if index == 8 and not self.support_request_started:
            self.refresh_public_supporters()
        if index == 7:
            self.session.enqueue(self.refresh_log)

    def page(self, index, help_text):
        widget = QWidget(objectName='page')
        box = QVBoxLayout(widget)
        box.setContentsMargins(24, 18, 24, 22)
        box.setSpacing(12)
        intro = QFrame(objectName='pageIntro')
        intro_layout = QBoxLayout(self.page_intro_direction(self.width()), intro)
        intro_layout.setContentsMargins(17, 13, 17, 13)
        intro_layout.setSpacing(8)
        titles = QVBoxLayout()
        titles.setSpacing(5)
        heading = row(7)
        heading.addWidget(glyph(self.SYMBOLS[index], 'pageIcon', 36))
        heading.addWidget(text(self.PAGES[index], 'title'))
        heading.addWidget(self.button(symbol='info', tip=help_text, kind='help'))
        heading.addStretch()
        titles.addLayout(heading)
        description = text(self.SUMMARIES[index], 'pageSummary')
        description.setWordWrap(True)
        titles.addWidget(description)
        intro_layout.addLayout(titles, 1)
        actions = row(7)
        actions.addStretch()
        intro_layout.addLayout(actions)
        self.page_intros.append(intro_layout)
        box.addWidget(intro)
        return widget, box, actions

    def card(self, parent, title, symbol, tip=None):
        card = QFrame(objectName='card')
        box = QVBoxLayout(card)
        box.setContentsMargins(16, 12, 16, 13)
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
        variable = getattr(self.controller, name) if isinstance(name, str) else name
        line = row(4)
        check = QCheckBox(title)
        check.setObjectName(name if isinstance(name, str) else f'notification_{title}')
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

    def crop_preview(self, kind):
        line = row(6)
        preview = text('', 'muted')
        preview.setObjectName(f'{kind}_crop_preview')
        preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        preview.setFixedSize(72, 56)
        caption = text('', 'small')
        caption.setWordWrap(True)
        line.addWidget(preview)
        line.addWidget(caption)
        open_sample = self.action('show_current_crop_preview', '查看', tip='放大当前样本', args=(kind,))
        line.addWidget(open_sample)
        previous = None

        def synchronize():
            nonlocal previous
            state = self.controller.crop_preview_state(kind)
            if state == previous:
                return
            previous = state
            path, label, _ = state
            image = QPixmap()
            if path is not None:
                try:
                    image.loadFromData(path.read_bytes())
                except OSError:
                    pass
                if image.isNull():
                    label = '识别图片无法读取'
            preview.setPixmap(image.scaled(72, 56, Qt.AspectRatioMode.KeepAspectRatio) if not image.isNull() else image)
            preview.setAccessibleName(label)
            caption.setText(label)
            open_sample.setEnabled(not image.isNull())

        self.refresh_fields.append(synchronize)
        synchronize()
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
        return self.normal_farm_page()

    def extreme(self):
        widget, box, header = self.page(2, '独立极速实验流程，仅用于绑定的手机和默认布局。\n与普通种植、好友采集互斥；运行时不要手动操作手机。')
        header.addWidget(self.action('bind_extreme_phone', '绑定当前手机', 'settings'))
        header.addWidget(self.action('count_extreme_orders', '只读清点订单', 'log'))
        header.addWidget(self.task_button('extreme', tip='自动收获、播种并读取订单，停止在当前触摸组结束后生效。'))
        controls, _ = self.card(box, '极限参数', 'plant', '参数仅影响极限种植，下次启动生效。')
        fields = row(15)
        from crops import PRESETS
        fields.addLayout(self.field('循环作物', self.combo('extreme_crop', tuple(PRESETS))), 2)
        fields.addLayout(self.field('点击间隔（毫秒）', self.entry('extreme_interval_ms'), '50～3000 毫秒；暂不宣称未验证的更低间隔，以游戏回执为准。'), 1)
        controls.addLayout(fields)
        note = text('首次绑定前：自己的花园、24 块地、默认居中视角。绑定只保存在本机，不随发布包分发。', 'muted')
        note.setWordWrap(True)
        controls.addWidget(note)
        metrics, _ = self.card(box, '本轮结果与测速', 'log')
        metrics.addWidget(self.live_label(self.controller.extreme_status, 'state'))
        note = text('日志拆分 HDC、截图、识别和触摸耗时。正常路径复用固定点，异常才恢复，不盲目重发已派发的收种。', 'muted')
        note.setWordWrap(True)
        metrics.addWidget(note)
        box.addStretch()
        return widget

    def normal_farm_page(self):
        widget, box, header = self.page(1, '循环收获与播种。作物和启动模式下次启动时生效。\n运行时请保持手机解锁、画面不被遮挡，避免同时手动操作。')
        header.addWidget(self.action('redetect_farm_grid', '重新检测地块', 'grid',
                                     tip='可在花园倒计时空档执行。打开自己的花园并关掉遮挡地块的面板。'))
        header.addWidget(self.task_button('farm', tip='按当前花园状态接续收获与播种，自动复查未完成的批次'))
        controls, heading = self.card(box, '种植参数', 'plant')
        heading.addWidget(self.action('show_recognition_monitor', '实时识别监视器',
                                      tip='查看真实种植画面，暂停预览不影响任务。可单帧分析、同图对比。'))
        heading.addWidget(self.live_label(self.controller.farm_icon_status, 'tag'))
        fields = row(15)
        fields.addLayout(self.field('循环作物', self.combo('farm_crop', self.controller.farm_crop_choices, self.controller.farm_crop_changed), self.controller.FARM_TIMING['crop']), 2)
        fields.addLayout(self.field('成熟时间（分钟）', self.entry('farm_minutes', self.save('minutes')), '可设 0.1～1440 分钟。' + self.controller.FARM_TIMING['minutes']), 1)
        fields.addLayout(self.field('点击间隔（毫秒）', self.entry('farm_interval_ms', self.save('click_interval_ms')), '可设 50～3000 毫秒。' + self.controller.FARM_TIMING['click_interval_ms'] + '\n低于 200 毫秒时，请先观察手机是否漏点。'), 1)
        fields.addLayout(self.crop_preview('farm'))
        controls.addLayout(fields)
        controls.addWidget(rule())
        assets = row(15)
        assets.addLayout(self.swipe_speed_field('seedbar_scroll_speed'), 1)
        custom = self.entry('farm_custom_name', self.save('custom_name'), '自定义作物名称')
        assets.addLayout(self.field('自定义作物名称', custom, self.controller.FARM_TIMING['custom_name']), 1)
        add_crop = self.action('add_farm_crop', '新增品种', tip='填写名称和成熟时间，保存后采集播种图标。')
        def sync_new_crop():
            custom.setEnabled(not self.controller.farm_name_entry.instate(['disabled']))
            self.update_value(add_crop.text(), self.controller.farm_add_label.get(), add_crop.setText)
        self.refresh_fields.append(sync_new_crop)
        assets.addWidget(add_crop, 0, Qt.AlignmentFlag.AlignBottom)
        assets.addWidget(self.action('capture_farm_crop', '采集播种图标', 'camera',
                                     tip='可在花园倒计时空档执行。打开手机作物栏并确保图标可见。'),
                         0, Qt.AlignmentFlag.AlignBottom)
        controls.addLayout(assets)
        self.farm_settings_feedback = self.live_label(self.controller.farm_settings_status, 'small')
        controls.addWidget(self.farm_settings_feedback)
        controls, heading = self.card(box, '花园订单', 'log', '读取当前花园订单数量。')
        heading.addWidget(self.live_label(self.controller.garden_order_status, 'state'))
        heading.addWidget(self.action('count_garden_orders', '清点订单', 'refresh', '普通循环运行中会排队，作物倒计时继续。'))
        speed = row()
        speed.addLayout(self.toggle('自动提交订单', self.controller.FARM_TIMING['orders_enabled'],
                                    'orders_enabled', self.save('orders_enabled')))
        speed.addLayout(self.field('订单点击间隔（毫秒）', self.entry('order_interval_ms', self.save('order_interval_ms')),
                                   self.controller.FARM_TIMING['order_interval_ms']), 1)
        speed.addLayout(self.swipe_speed_field('order_scroll_speed'), 1)
        controls.addLayout(speed)
        controls, _ = self.card(box, '运行选项', 'settings', '悬停各选项旁的图标查看生效时机。普通循环可在倒计时时调整多数运行参数。')
        grid = QGridLayout()
        grid.setHorizontalSpacing(20)
        grid.setVerticalSpacing(3)
        options = (
            ('设备端批量点击', '一条命令最多点击 24 次。暂停在本组结束后生效。', 'farm_device_batch', 'device_batch', None),
            ('Windows 定时运行', '本轮后关闭窗口，由 Windows 启动下一轮。需保持登录。', 'farm_schedule', 'scheduled', None),
            ('自动打开鸿蒙星空', '检查手机前台并尝试打开星空。手机需要解锁。', 'farm_auto_open', 'auto_open', None),
            ('等待时采集好友', '种植等待期间自动采集。刷新间隔在「好友采集」里设置。', 'farm_friend_harvest', 'friend_harvest', None),
            ('异常后自动恢复', '普通循环和定时种植的批次冲突持续复查。定时种植其他异常最多恢复 3 次。', 'farm_auto_recover', 'auto_recover', None),
            ('等待时采集高阶好友', '种植等待期间按高阶好友名单搜索。刷新间隔在「好友采集」里设置。', 'farm_friend_harvest_high', 'friend_harvest_high', None),
            ('等待时关闭星空', '最早的作物、订单或好友任务还有超过 1 分钟时关闭，到期自动打开。', 'farm_close_star', 'close_star_after_planting', self.controller.close_star_check),
            ('地块视觉补识别（Beta）', '启用视觉模型辅助识别地块。', 'farm_grid_model_beta', 'grid_model_beta', None),
            ('本地模型辅助定位', '用于作物栏定位和「重新检测地块」校准。', 'farm_local_seedbar_model', 'local_seedbar_model', None),
            ('保存本地模型诊断', '默认关闭。只保存实际模型调用的裁图、候选框和复核结果，不上传。', 'farm_local_model_diagnostics', 'local_model_diagnostics', None),
            ('慢速兼容模式', '适合动画较慢的手机。操作后多次截图，确认画面稳定再继续。', 'farm_slow_mode', 'slow_mode', None),
            ('防烧屏兼容模式', '识别时排除 WOL 悬浮窗。手机需授权屏幕采集，支持普通循环。', 'farm_burn_in_capture', 'burn_in_capture', None),
            ('关闭星空后恢复悬浮窗', '关闭后恢复 WOL 悬浮窗，重开前临时隐藏。抖音监听期间不可用。', 'farm_overlay_when_closed', 'overlay_when_star_closed', self.controller.overlay_check),
        )
        for index, (title, tip, name, key, enabled_by) in enumerate(options):
            grid.addLayout(self.toggle(title, tip + '\n' + self.controller.FARM_TIMING[key], name, self.save(key), enabled_by=enabled_by), index // 2, index % 2)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        controls.addLayout(grid)
        start = row()
        start.addLayout(self.toggle('高阶好友每日开始（北京时间）', self.controller.FARM_TIMING['high_start_time'],
                                    'farm_high_start_enabled', self.save('high_start_time')))
        clock = self.entry('farm_high_start_time', self.save('high_start_time'), '03:00')
        clock.setMaximumWidth(95)
        start.addWidget(clock)
        start.addWidget(self.live_label(self.controller.high_wait_status, 'state'), 1)
        controls.addLayout(start)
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
        box.addStretch()
        return widget

    def swipe_speed_field(self, key):
        label, default, (minimum, maximum) = self.controller.SWIPE_SETTINGS[key]
        tip = f'可设 {minimum}～{maximum}，默认 {default}。数值越大，手势越快。回车或离开焦点后保存。普通循环的下次滑动生效，作物倒计时继续。'
        return self.field(f'{label}（像素/秒）', self.entry(key, self.save(key)), tip)

    def save(self, setting):
        return lambda: self.controller.save_farm_preference(setting)

    def harvest(self):
        widget, box, header = self.page(3, '可以独立运行或在种植等待期间采集。连续无可采集好友时等待两分钟。')
        header.addWidget(self.task_button('friends'))
        header.addWidget(self.task_button('high_friends', kind=''))
        controls, heading = self.card(box, '作物与样本', 'people', '整园同品种时，命中一株就按剪刀数采集。额度以游戏界面为准。')
        self.friend_status = text('', 'state')
        heading.addWidget(self.friend_status)
        self.recheck_limit = self.button('重查额度', tip='切换游戏账号后，按任务设置重新检查好友采集额度',
                                         action=lambda: self.controller.garden_control and
                                         self.controller.garden_control.request_limit_recheck())
        self.recheck_limit.hide()
        heading.addWidget(self.recheck_limit)
        crops = row(15)
        crops.addLayout(self.field('采集作物', self.combo('farm_friend_crop', self.controller.friend_crop_choices,
                                                     self.save('friend_crop')), '指定品种前先录入成熟样本。此方式假设好友整园种植同一种作物。'), 1)
        crops.addLayout(self.crop_preview('friend'))
        controls.addLayout(crops)
        samples = row()
        samples.addWidget(self.action('capture_friend_crop', '录入成熟作物样本', 'target'))
        samples.addWidget(self.action('add_friend_crop', '新增采集作物'))
        samples.addStretch()
        controls.addLayout(samples)
        controls, _ = self.card(box, '识别方式', 'target')
        mode = row()
        tip = self.controller.FARM_TIMING['friend_fast_mode']
        mode.addLayout(self.toggle('快速模式', tip, 'farm_friend_fast_mode', self.save('friend_fast_mode'),
                                   help_action=lambda: self.session.enqueue(self.controller.show_friend_region_comparison)), 1)
        mode.addWidget(self.action('capture_friend_region', '框选识别范围', 'target'))
        controls.addLayout(mode)
        probe = row()
        probe.addLayout(self.toggle('固定一株预筛', self.controller.FARM_TIMING['friend_crop_probe'],
                                    'farm_friend_crop_probe', self.save('friend_crop_probe')), 1)
        probe.addWidget(self.action('capture_friend_probe', '设置预筛位置', 'target'))
        controls.addLayout(probe)
        controls, _ = self.card(box, '高阶好友', 'people', '只将确认的专属 ID 保存在本机，名称可留空。')
        high = row()
        high.addLayout(self.toggle('拜访过程中记录高阶用户ID', '仅在星球样式匹配时打开资料页确认 ID。',
                                   'farm_friend_high_record', self.save('friend_high_record')), 1)
        high.addWidget(self.action('capture_high_planet', '框选星球样式', 'target'))
        high.addWidget(self.action('show_high_friends', '管理高阶好友名单'))
        controls.addLayout(high)
        regions = row()
        regions.addWidget(self.action('capture_profile_regions', '框选资料识别区域', 'target'))
        hint = text('可选校准：ID 必选，用户名可留空；未校准仍自动识别。', 'small')
        hint.setWordWrap(True)
        regions.addWidget(hint, 1)
        controls.addLayout(regions)
        manual_profile = row()
        manual_profile.addWidget(self.action('capture_current_friend_profile', '录入当前好友资料'))
        manual_hint = text('先打开好友个人资料页；只读取 ID 和名称，不点击或退出页面。', 'small')
        manual_hint.setWordWrap(True)
        manual_profile.addWidget(manual_hint, 1)
        controls.addLayout(manual_profile)
        cooldown = row()
        cooldown.addWidget(self.action('configure_high_friend_cooldown', '设置采后复访间隔'))
        cooldown_hint = text('按选定作物设置。仅确认采满 24 次且无剩余剪刀才暂缓拜访；不是游戏倒计时。', 'small')
        cooldown_hint.setWordWrap(True)
        cooldown.addWidget(cooldown_hint, 1)
        controls.addLayout(cooldown)
        controls, _ = self.card(box, '点击与刷新', 'refresh')
        interval = row(15)
        interval.addLayout(self.field('好友点击间隔（毫秒）', self.entry('farm_friend_interval_ms', self.save('friend_interval_ms')), '可设 50～3000 毫秒。' + self.controller.FARM_TIMING['friend_interval_ms']), 1)
        refresh = QWidget()
        refresh_fields = row()
        refresh.setLayout(refresh_fields)
        refresh_fields.setContentsMargins(0, 0, 0, 0)
        save_refresh = self.save('friend_refresh_interval_seconds')
        refresh_fields.addWidget(self.entry('farm_friend_refresh_value', save_refresh), 1)
        refresh_fields.addWidget(self.combo('farm_friend_refresh_unit', ('秒', '分钟'), save_refresh))
        interval.addLayout(self.field('刷新好友间隔', refresh,
                                      self.controller.FARM_TIMING['friend_refresh_interval_seconds']), 1)
        interval.addLayout(self.swipe_speed_field('friend_refresh_speed'), 1)
        controls.addLayout(interval)
        controls.addWidget(self.live_label(self.controller.farm_settings_status, 'small'))
        box.addStretch()
        return widget

    def monitor(self):
        widget, box, header = self.page(4, '先在手机 WOL 手动开启悬浮窗。抖音在前台时解除外部隐藏，离开时临时隐藏。')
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
            value = self.live_label(values[key])
            value.setWordWrap(True)
            grid.addWidget(value, index // 2, column + 1)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        controls.addLayout(grid)
        box.addStretch()
        return widget

    def notifications(self):
        widget, box, _ = self.page(5, '管理 WOL 配对、手机订阅和外出收获提醒。')
        controls, _ = self.card(box, '通知渠道与配套应用', 'phone', DOWNLOAD_HELP)
        controls.addWidget(self.action('open_wol_download', '华为应用市场下载「电脑唤醒」'))
        download = text('下载二维码（不是配对码）', 'muted')
        with io.BytesIO() as buffer:
            qr_image(DOWNLOAD_URL).save(buffer, format='PNG')
            pixmap = QPixmap()
            pixmap.loadFromData(buffer.getvalue())
        download.setPixmap(pixmap)
        download.setAccessibleName('电脑唤醒下载二维码')
        controls.addWidget(download)
        for key, label in (('windows', 'Windows 本机提醒'), ('phone', '手机本地通知'), ('cloud', '华为云推送')):
            controls.addLayout(self.toggle(label, DOWNLOAD_HELP, self.controller.notification_options[key],
                                           self.controller.save_notification_options))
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
            self.controller.refresh_notifications_explicitly)))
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
        widget, box, header = self.page(6, '配置 HDC、OCR、设备连接与页面识别。')
        header.addWidget(self.action('check', '检查连接', 'phone', '花园循环中检查当前任务绑定的手机。', kind='primary'))
        header.addWidget(self.action('device_preflight', '新设备体检', 'phone', '只读检查，不执行收种。'))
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
        line.addWidget(self.action('reconnect_garden', '立即重连',
                                   tip='运行无线花园任务时，优先验证输入框中的地址。'))
        line.addWidget(self.action('delete_tcp_history', '删除 TCP 历史',
                                   tip='删除所选的历史记录，当前连接继续使用。'))
        controls.addLayout(line)
        locate = self.button('重新识别页面位置', 'target', name='redetect_page')
        menu = QMenu(locate)
        menu.addAction('识别范围图文说明…', lambda: self.session.invoke('show_page_redetect_guide'))
        menu.addAction('查看已保存位置与框选…', lambda: self.session.invoke('show_saved_previews'))
        menu.addAction('识别与定位管理（图标模板管理）…', lambda: self.session.invoke('show_friend_icons'))
        menu.addSeparator()
        for name in self.controller.PAGE_REDETECT_GUIDE:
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
        widget, box, header = self.page(7, '查看各任务的处理记录。')
        header.addWidget(self.action('clear_log_preview', '清空预览', tip='清空界面日志，保留日志文件'))
        header.addWidget(self.action('open_logs', '打开日志目录', 'folder'))
        controls, _ = self.card(box, '处理记录', 'log')
        self.log_box = LogPreview(self.session.directory)
        self.log_box.setMinimumHeight(300)
        self.log_box.setAccessibleName('处理记录')
        self.log_index = '1.0'
        self.log_preview_revision = self.controller.log_preview_revision
        controls.addWidget(self.log_box, 1)
        box.setStretchFactor(controls.parentWidget(), 1)
        return widget

    def support(self):
        widget, box, _ = self.page(8, '打赏完全自愿，不影响功能使用。可以扫码，也可以通过反馈和文档帮助项目。')
        controls, _ = self.card(box, '请作者喝杯咖啡', 'heart')
        note = text('给作者一点鼓励，或分享一次使用反馈，都很有帮助。打赏自愿，不影响任何功能。', 'muted')
        note.setWordWrap(True)
        controls.addWidget(note)
        codes = row(12)
        for title, filename in SUPPORT_CODES:
            codes.addWidget(self.support_code(title, support_docs_dir() / filename), 1)
        controls.addLayout(codes)

        self.support_controls, self.support_heading = self.card(box, '支持榜单', 'star')
        self.support_status = text('', 'muted')
        self.support_status.setWordWrap(True)
        self.support_status.hide()
        self.support_controls.addWidget(self.support_status)
        self.support_refresh = self.button('刷新榜单', kind='secondary', action=self.refresh_public_supporters)
        self.support_refresh.hide()
        self.support_heading.addWidget(self.support_refresh)
        self.support_content = None
        self.support_toggle = None
        self.support_local_entries = supporter_entries(self.session.directory)
        self.support_request_started = False
        self.support_request = None
        self.support_thread = None
        self.support_deadline = 0
        self.support_poll = QTimer(self, interval=100)
        self.support_poll.timeout.connect(self.poll_public_supporters)
        self.render_supporters(self.support_local_entries)

        controls, _ = self.card(box, '鸣谢', 'people')
        for note in (
            '谢谢每一位帮忙试用、提交问题、提供复现截图和改进建议的朋友。',
            '也感谢 PySide6、OpenCV、Tesseract 等开源项目及其维护者。',
        ):
            label = text(note, 'muted')
            label.setWordWrap(True)
            controls.addWidget(label)
        box.addStretch()
        return widget

    def render_supporters(self, entries):
        paused = isinstance(self.support_content, SupportRoll) and self.support_content.paused
        for widget in (self.support_content, self.support_toggle):
            if widget is not None:
                widget.hide()
                widget.deleteLater()
        self.support_toggle = None
        if not entries:
            self.support_content = text('谢谢已经支持项目的朋友，公开名单整理中。', 'muted')
        else:
            roll = self.support_content = SupportRoll(entries)
            if roll.rotates:
                def toggle_roll():
                    roll.set_paused(not roll.paused)
                    toggle.setText('继续轮动' if roll.paused else '暂停轮动')
                    toggle.setAccessibleName(toggle.text())

                roll.set_paused(paused)
                toggle = self.support_toggle = self.button(
                    '继续轮动' if paused else '暂停轮动', tip='鼠标停在榜单上也会暂停', action=toggle_roll)
                self.support_heading.addWidget(toggle)
        self.support_controls.addWidget(self.support_content)

    def refresh_public_supporters(self):
        if self.support_request is not None:
            return
        if self.support_thread is not None and self.support_thread.is_alive():
            self.support_status.setText('上一次连接尚未结束，请稍后刷新。')
            return
        self.support_request_started = True
        self.support_refresh.setEnabled(False)
        if self.support_status.isVisible():
            self.support_status.setText('正在刷新公开榜单…')
        self.support_request = SimpleQueue()
        self.support_deadline = time.monotonic() + PUBLIC_UI_SECONDS
        self.support_thread = Thread(target=load_public_supporters,
                                     args=(support_docs_dir().parent, self.support_request), daemon=True)
        self.support_thread.start()
        self.support_poll.start()

    def poll_public_supporters(self):
        if self.support_request is None:
            self.support_poll.stop()
            return
        try:
            state, entries = self.support_request.get_nowait()
        except Empty:
            if time.monotonic() < self.support_deadline:
                return
            state, entries = 'offline', None
        else:
            self.support_thread = None
        self.support_poll.stop()
        self.support_request = None
        self.support_refresh.setVisible(state != 'unconfigured')
        self.support_refresh.setEnabled(True)
        if state == 'online':
            self.support_status.setText('来自公开在线名单')
            self.render_supporters(entries)
        elif state == 'offline':
            self.support_status.setText('在线名单暂不可用，显示本机名单。' if self.support_local_entries
                                        else '在线名单暂不可用，可稍后刷新。')
            self.render_supporters(self.support_local_entries)
        self.support_status.setVisible(state != 'unconfigured')

    def support_code(self, title, path):
        card = QFrame(objectName='supportOption')
        layout = QVBoxLayout(card)
        layout.setContentsMargins(12, 9, 12, 10)
        layout.setSpacing(7)
        layout.addWidget(text(title, 'strong'), 0, Qt.AlignmentFlag.AlignHCenter)
        pixmap = QPixmap(str(path))
        preview = text('', 'supportCode')
        preview.setAccessibleName(title)
        preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        preview.setFixedSize(210, 194)
        layout.addWidget(preview, 0, Qt.AlignmentFlag.AlignHCenter)
        if pixmap.isNull():
            preview.setText('二维码暂不可用')
        else:
            preview.setPixmap(pixmap.scaled(202, 186, Qt.AspectRatioMode.KeepAspectRatio,
                                           Qt.TransformationMode.SmoothTransformation))
            enlarge = self.button('放大查看', tip=f'放大{title}',
                                  action=lambda: self.open_support_code(title, pixmap))
            enlarge.setAccessibleName(f'放大{title}')
            layout.addWidget(enlarge, 0, Qt.AlignmentFlag.AlignHCenter)
        return card

    def open_support_code(self, title, pixmap):
        dialog = QDialog(self, objectName='supportCodeDialog')
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setWindowTitle(title)
        layout = QVBoxLayout(dialog)
        code = text('', 'supportCode')
        code.setAccessibleName(title)
        code.setAlignment(Qt.AlignmentFlag.AlignCenter)
        screen = self.screen().availableGeometry()
        code.setPixmap(pixmap.scaled(min(560, screen.width() - 64), min(560, screen.height() - 110),
                                     Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))
        layout.addWidget(code)
        layout.addWidget(self.button('关闭', action=dialog.accept), 0, Qt.AlignmentFlag.AlignHCenter)
        dialog.open()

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
        self.log_box.append_log(source.get(self.log_index, end))
        self.log_index = end
        if scroll_to_latest:
            scrollbar.setValue(scrollbar.maximum())

    def refresh(self, *, allow_switch):
        c = self.controller
        for synchronize in self.refresh_fields:
            synchronize()
        self.refresh_accounts()
        if self.stack.currentIndex() == 7:
            self.refresh_log()
        schedule = c.garden_control.schedule_text() if c.garden_control else ''
        activity = '\n'.join(filter(None, (schedule, c.status.get())))
        self.update_value(self.activity.text(), activity, self.activity.setText)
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
        high_mode = c.garden_control is not None and c.garden_control.runtime_settings().get('friend_mode') == 'high'
        friend_status = {'idle': '未运行', 'active': '高阶好友采集中' if high_mode else '普通好友采集中', 'stopping': '正在暂停'}
        state = c.garden_control.task_state('friends') if c.garden_control is not None else 'idle'
        limited = c.garden_control is not None and c.garden_control.friend_limit_reached
        self.recheck_limit.setVisible(state == 'active' and limited)
        status = '今日采集已达限额，等待次日' if state == 'active' and limited else friend_status[state]
        if state == 'active' and limited and c.garden_control.friend_limit_from_list:
            status = '首页无剪刀，按今日满额处理'
        if high_mode and state == 'active' and not limited:
            status = c.high_wait_status.get() or status
        self.update_value(self.friend_status.text(), status, self.friend_status.setText)
        self.farm_settings_feedback.setVisible(not c.farm_settings_status.get().startswith('参数修改后'))
