"""Standalone Qt preview using demonstration data."""
import sys
from pathlib import Path

from PySide6.QtCore import QEvent, QPoint, Qt, QTimer
from PySide6.QtGui import QFont, QHelpEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (QApplication, QButtonGroup, QCheckBox,
    QFrame, QGridLayout, QLineEdit, QMainWindow, QMenu,
    QPlainTextEdit, QPushButton, QScrollArea, QStackedWidget, QVBoxLayout, QWidget)

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from desktop_style import Dropdown, TooltipButton, glyph, icon, qt_application, row, rule, text


class Preview(QMainWindow):
    PAGES = ('好友添加', '自动种植', '好友采集', '抖音 / WOL', '通知与推送', '设备与设置', '运行日志')
    SYMBOLS = ('user', 'plant', 'people', 'window', 'bell', 'settings', 'log')

    def __init__(self):
        super().__init__()
        self.setWindowTitle('星空好友助手 · 界面预览')
        self.setWindowIcon(icon('star', '#146c66'))
        self.resize(1160, 760)
        self.setMinimumSize(1000, 650)
        shell = QWidget(objectName='shell')
        self.setCentralWidget(shell)
        outer = row(0)
        outer.setContentsMargins(0, 0, 0, 0)
        shell.setLayout(outer)
        self.nav = []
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
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            scroll.setWidget(build())
            self.stack.addWidget(scroll)
        footer = QFrame(objectName='footer')
        footer.setFixedHeight(36)
        foot = row()
        foot.setContentsMargins(28, 0, 28, 0)
        footer.setLayout(foot)
        self.status = text('就绪', 'muted')
        foot.addWidget(text('●', 'green'))
        foot.addWidget(self.status, 1)
        foot.addWidget(text('演示数据', 'small'))
        content.addWidget(footer)
        self.bubble = text('')
        self.bubble.setObjectName('bubble')
        self.bubble.setParent(self)
        self.bubble.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.bubble.hide()
        self.select(1)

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

    def button(self, value='', symbol=None, tip=None, kind='', action=None):
        button = TooltipButton(value, objectName=kind)
        button.setFixedHeight(36)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        if symbol:
            color = {'primary': '#fff', 'nav': '#c5d6eb'}.get(kind, '#4a6580')
            button.setIcon(icon(symbol, color, 16 if kind == 'help' else 18))
        if tip:
            button.setToolTip(tip)
        button.setAccessibleName(value.strip() or (tip or '').split('\n')[0])
        if kind in ('icon', 'help'):
            side = 28 if kind == 'help' else 36
            button.setFixedSize(side, side)
        if action:
            button.clicked.connect(action)
        elif kind == 'help':
            button.clicked.connect(button.show_help)
        else:
            button.clicked.connect(lambda: self.record(button.accessibleName()))
        return button

    def record(self, action):
        self.status.setText(f'预览操作 · {action}')
        self.log_box.appendPlainText(f'[预览] {action}')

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
            button = self.button(f'  {name}', symbol, kind='nav', action=lambda checked=False, n=index: self.select(n))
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
        line.addWidget(text('USB · 已连接', 'green'))
        line.addWidget(self.button(symbol='settings', tip='打开设备与设置', kind='icon', action=lambda: self.select(5)))
        return bar

    def select(self, index):
        self.bubble.hide()
        self.stack.setCurrentIndex(index)
        self.nav[index].setChecked(True)
        self.section.setText('任务' if index < 4 else '管理')
        self.crumb.setText(self.PAGES[index])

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

    @staticmethod
    def entry(value='', placeholder=''):
        entry = QLineEdit(value)
        entry.setPlaceholderText(placeholder)
        return entry

    @staticmethod
    def combo(*values):
        combo = Dropdown()
        combo.addItems(values)
        return combo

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

    def toggle(self, title, tip, checked=False):
        line = row(4)
        check = QCheckBox(title)
        check.setChecked(checked)
        line.addWidget(check)
        line.addWidget(self.button(symbol='info', tip=tip, kind='help'))
        line.addStretch()
        return line, check

    def farm(self):
        widget, box, header = self.page(1, '循环收获与播种。作物和启动模式在下次启动时生效。')
        header.addWidget(self.button(symbol='grid', tip='重新检测地块', kind='icon'))
        header.addWidget(self.button(symbol='pause', tip='暂停种植\n当前操作组结束后停止。', kind='icon'))
        header.addWidget(self.button('开始种植', 'play', '开始循环收获与播种', 'primary'))
        controls, heading = self.card(box, '种植参数', 'plant')
        heading.addWidget(text('作物图标可用', 'tag'))
        fields = row(15)
        maturity = {
            '黄色向日葵': '1', '彩色向日葵': '3', '白色初心蕊': '15', '粉色初心蕊': '15',
            '粉色筑梦花': '30', '蓝色筑梦花': '30', '紫色听海铃': '60', '蓝色听海铃': '60',
            '珊瑚星云球': '120', '彩色星云球': '120', '自定义作物': '',
        }
        crop = self.combo(*maturity)
        minutes = self.entry(maturity[crop.currentText()])
        crop.currentTextChanged.connect(lambda name: minutes.setText(maturity[name]))
        fields.addLayout(self.field('循环作物', crop), 2)
        fields.addLayout(self.field('成熟时间（分钟）', minutes, '成熟时间在下一轮检查时生效。'), 1)
        self.interval_tip = '可设 50～3000 毫秒。\n低于 200 毫秒时，请先观察手机是否漏点。'
        fields.addLayout(self.field('点击间隔（毫秒）', self.entry('600'), self.interval_tip), 1)
        controls.addLayout(fields)
        assets = row()
        custom = self.entry(placeholder='自定义作物名称')
        custom.setAccessibleName('自定义作物名称')
        custom.setMinimumHeight(36)
        assets.addWidget(custom, 1)
        assets.addWidget(self.button(symbol='camera', tip='从手机作物栏采集图标\n请先打开作物栏，并确保图标可见。', kind='icon'))
        assets.addStretch(1)
        controls.addLayout(assets)

        controls, _ = self.card(box, '运行选项', 'settings')
        grid = QGridLayout()
        grid.setHorizontalSpacing(20)
        grid.setVerticalSpacing(3)
        options = (
            ('设备端批量点击', '一条命令最多点击 24 次。暂停在本组结束后生效。', True),
            ('Windows 定时运行', '本轮后关闭窗口，由 Windows 启动下一轮。需保持登录。', False),
            ('自动打开鸿蒙星空', '检查前台并尝试打开星空。手机需要解锁。', True),
            ('等待时采集好友', '种植等待时自动采集好友。采集间隔在「好友采集」中设置。', False),
            ('异常后自动恢复', '普通循环持续重试，Windows 定时种植最多重试 3 次。', True),
            ('等待时关闭星空', '下次检查时重新打开。与等待时采集好友互斥。', False),
            ('地块视觉补识别（Beta）', '启用视觉模型辅助识别地块。', False),
            ('关闭星空后恢复悬浮窗', '关闭星空后恢复 WOL 悬浮窗，重开前临时隐藏。', False),
        )
        checks = []
        for i, (title, tip, enabled) in enumerate(options):
            toggle, check = self.toggle(title, tip, enabled)
            grid.addLayout(toggle, i // 2, i % 2)
            checks.append(check)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        close_star, overlay, collect_friends = checks[5], checks[7], checks[3]
        overlay.setEnabled(False)
        close_star.toggled.connect(overlay.setEnabled)

        def sync_actions(collecting):
            if collecting:
                close_star.setChecked(False)
            close_star.setDisabled(collecting)

        collect_friends.toggled.connect(sync_actions)
        controls.addLayout(grid)
        controls.addWidget(rule())
        schedule = row()
        schedule.addWidget(text('定时任务', 'muted'))
        schedule.addWidget(text('未安排', 'state'))
        schedule.addStretch()
        schedule.addWidget(self.button(symbol='stop', tip='取消本安装目录的 Windows 定时任务', kind='icon'))
        controls.addLayout(schedule)
        _, heading = self.card(box, '花园订单', 'log', '读取当前花园订单数量。')
        heading.addWidget(text('尚未清点', 'state'))
        heading.addWidget(self.button('清点订单', 'refresh'))
        box.addStretch()
        self.interval_help = next(button for button in widget.findChildren(QPushButton) if button.toolTip() == self.interval_tip)
        return widget

    def friends(self):
        widget, box, header = self.page(0, '从抖音评论采集账号，或手动录入。每行一个十位 ID。')
        header.addWidget(self.button('采集评论', 'target', '从手机当前抖音评论或消息页面采集 ID'))
        header.addWidget(self.button(symbol='pause', tip='暂停评论采集或好友添加', kind='icon'))
        header.addWidget(self.button('开始添加', 'play', '按列表依次添加好友', 'primary'))
        tabs = row(6)
        box.addLayout(tabs)
        controls, heading = self.card(box, '账号列表', 'user', '先核对采集结果。已处理的账号会自动移出待处理列表。')
        count_label = text('3 个有效 ID', 'tag')
        heading.addWidget(count_label)
        sections = QStackedWidget()
        editor = QPlainTextEdit('1000000123\n1000000456\n1000000789')
        editor.setAccessibleName('待处理账号，每行一个十位 ID')
        editor.setPlaceholderText('每行一个十位 ID')
        mono = QFont('Cascadia Mono')
        mono.setPixelSize(16)
        editor.setFont(mono)
        editor.setMinimumHeight(270)
        sections.addWidget(editor)
        for account, status, actions in (
            ('1000000321', '搜索结果未识别', ('重试选中', '重试全部', '人工确认已处理', '修正账号', '查看原因')),
            ('1000000654', '等待确认发送结果', ('确认已处理', '确认未发送并转为可重试', '查看原因和截图')),
            ('1000000987', '已完成', ('查看详情',)),
        ):
            detail = QWidget()
            detail_box = QVBoxLayout(detail)
            detail_box.setContentsMargins(0, 0, 0, 0)
            item = QPushButton(f'{account}     {status}')
            item.setCheckable(True)
            item.setFixedHeight(40)
            detail_box.addWidget(item)
            detail_box.addStretch()
            action_row = row()
            for action in actions:
                action_row.addWidget(self.button(action))
            action_row.addStretch()
            detail_box.addLayout(action_row)
            sections.addWidget(detail)
        group = QButtonGroup(sections)
        for index, title in enumerate(('待处理  3', '异常待重试  1', '结果待确认  1', '处理历史  1')):
            tab = self.button(title, kind='segment', action=lambda checked=False, n=index: sections.setCurrentIndex(n))
            tab.setCheckable(True)
            group.addButton(tab, index)
            tabs.addWidget(tab)
        tabs.addStretch()
        group.button(0).setChecked(True)
        sections.currentChanged.connect(lambda n: count_label.setVisible(n == 0))

        def update_count():
            lines = (line.strip() for line in editor.toPlainText().splitlines())
            count = sum(len(line) == 10 and line.isascii() and line.isdigit() for line in lines)
            count_label.setText(f'{count} 个有效 ID')
            group.button(0).setText(f'待处理  {count}')

        editor.textChanged.connect(update_count)
        controls.addWidget(sections)
        box.addStretch()
        return widget

    def harvest(self):
        widget, box, header = self.page(2, '可单独运行，也可在自动种植等待期间采集。')
        header.addWidget(self.button(symbol='pause', tip='暂停好友采集', kind='icon'))
        header.addWidget(self.button('开始采集', 'play', '开始循环采集好友', 'primary'))
        controls, heading = self.card(box, '采集参数', 'people', '先单点确认剪刀，再按其余数量连点。')
        heading.addWidget(text('自动识别数量', 'tag'))
        interval = row()
        interval.addLayout(self.field('好友点击间隔（毫秒）', self.entry('100'), '范围 50～3000 毫秒。每组截图核验，请先观察实机。'), 1)
        interval.addStretch(2)
        controls.addLayout(interval)
        _, heading = self.card(box, '采集状态', 'log')
        heading.addWidget(text('未运行', 'state'))
        box.addStretch()
        return widget

    def monitor(self):
        widget, box, header = self.page(3, '监听抖音前台状态，按当前方式控制 WOL 防烧屏悬浮窗。')
        header.addWidget(self.button(symbol='stop', tip='停止监听', kind='icon'))
        header.addWidget(self.button('开始监听', 'play', kind='primary'))
        controls, _ = self.card(box, '监听设置', 'settings')
        fields = row(15)
        fields.addLayout(self.field('悬浮窗控制方式', self.combo('HDC TCP · 临时隐藏', 'HDC aa start · 旧版开关'), '旧版开关可能拉起 WOL。停止监听后手动切换。'), 2)
        fields.addLayout(self.field('检测间隔（秒）', self.combo('1', '2', '3', '4', '5')), 1)
        fields.addLayout(self.field('HDC 设备', self.entry(placeholder='自动选择'), '留空自动选唯一设备。多设备时填写序列号。'), 2)
        controls.addLayout(fields)
        controls, heading = self.card(box, '实时状态', 'window')
        heading.addWidget(text('未启动', 'state'))
        grid = QGridLayout()
        grid.setVerticalSpacing(11)
        for i, name in enumerate(('HDC 设备', '焦点窗口', '当前前台应用', '抖音前台状态', '控制方式', 'HDC TCP 转发', 'WOL TCP 服务', '用户配置窗口', '实际存活窗口', '窗口位置', '最近成功状态', '最近控制结果', '判断依据')):
            column = i % 2 * 2
            grid.addWidget(text(name, 'muted'), i // 2, column)
            grid.addWidget(text('HDC TCP' if i == 4 else '—'), i // 2, column + 1)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        controls.addLayout(grid)
        box.addStretch()
        return widget

    def notifications(self):
        widget, box, _ = self.page(4, '管理 WOL 配对、手机订阅和外出收获提醒。')
        for title, symbol, status, actions in (
            ('WOL 推送', 'phone', '尚未配对', ('配对 WOL 推送', '连接手机收获订阅', '清除配对')),
            ('外出收获提醒', 'bell', '未开启', ('开启外出提醒', '结束外出模式', '测试外出推送')),
            ('锁屏暂停提醒', 'window', '未测试', ('测试锁屏任务暂停推送',)),
        ):
            controls, heading = self.card(box, title, symbol)
            heading.addWidget(text(status, 'state'))
            line = row()
            for action in actions:
                tip = '测试会发送真实通知，并占用一次推送额度。' if '测试' in action else None
                line.addWidget(self.button(action, tip=tip))
            line.addStretch()
            controls.addLayout(line)
        box.addStretch()
        return widget

    def devices(self):
        widget, box, header = self.page(5, '配置 HDC、OCR、设备连接与页面识别。')
        header.addWidget(self.button('检查连接', 'phone', kind='primary'))
        controls, _ = self.card(box, '设备连接', 'phone')
        address = self.combo('', '192.0.2.10:5555')
        address.setEditable(True)
        address.lineEdit().setPlaceholderText('USB 连接时留空')
        line = row()
        line.addLayout(self.field('TCP 地址', address, 'USB 留空。无线连接可输入地址或选择连接历史。'), 1)
        line.addStretch(1)
        controls.addLayout(line)
        locate = self.button('重新识别页面位置', 'target')
        menu = QMenu(locate)
        for name in ('星空寻友', '我的花园', '好友花园', '好友列表', '抖音评论或消息'):
            menu.addAction(name, lambda n=name: self.record(f'重新识别 · {n}'))
        locate.setMenu(menu)
        line = row()
        line.addWidget(locate)
        line.addWidget(self.button('重启 HDC 后恢复', 'refresh'))
        line.addStretch()
        controls.addLayout(line)
        controls, _ = self.card(box, '本机工具', 'settings')
        for name, value in (('HDC 路径', 'C:/Tools/HDC/hdc.exe'), ('OCR 路径', 'C:/Tools/Tesseract/tesseract.exe')):
            line = row()
            line.addLayout(self.field(name, self.entry(value)), 1)
            line.addWidget(self.button(symbol='folder', tip=f'选择{name}', kind='icon'), 0, Qt.AlignmentFlag.AlignBottom)
            controls.addLayout(line)
        keep_on, _ = self.toggle('运行时保持屏幕常亮', '任务运行期间保持 Windows 屏幕常亮。')
        controls.addLayout(keep_on)
        box.addStretch()
        return widget

    def logs(self):
        widget, box, header = self.page(6, '查看各任务的处理记录。')
        header.addWidget(self.button('打开日志目录', 'folder'))
        controls, _ = self.card(box, '处理记录', 'log')
        self.log_box = QPlainTextEdit('[预览] 等待操作。')
        self.log_box.setReadOnly(True)
        self.log_box.setMinimumHeight(300)
        controls.addWidget(self.log_box)
        box.addStretch()
        return widget


def capture(window):
    directory = Path(__file__).resolve().parent
    names = ('friend-add', 'auto-farm', 'friend-harvest', 'douyin-wol', 'notifications', 'device-settings', 'activity-log')
    for index, name in enumerate(names):
        QTest.mouseClick(window.nav[index], Qt.MouseButton.LeftButton)
        window.nav[index].clearFocus()
        QApplication.processEvents()
        assert window.stack.currentIndex() == index
        assert window.grab().save(str(directory / f'{name}.png'))
    window.select(1)
    tip = window.interval_help
    QApplication.processEvents()
    center = tip.rect().center()
    hover = QHelpEvent(QEvent.Type.ToolTip, center, tip.mapToGlobal(center))
    QApplication.sendEvent(tip, hover)
    assert window.bubble.isVisible() and window.bubble.text() == window.interval_tip
    assert window.rect().contains(window.bubble.geometry())
    image = window.grab()
    assert image.save(str(directory / 'hover-help.png'))
    QApplication.sendEvent(tip, QEvent(QEvent.Type.Leave))
    assert not window.bubble.isVisible()
    window.select(0)
    friend_page = window.stack.currentWidget()
    account_tabs = friend_page.findChildren(QPushButton, 'segment')
    for tab in account_tabs:
        QTest.mouseClick(tab, Qt.MouseButton.LeftButton)
        assert tab.isChecked()
    editor = friend_page.findChild(QPlainTextEdit)
    editor.appendPlainText('1000000000')
    assert account_tabs[0].text() == '待处理  4'
    window.resize(window.minimumSize())
    for index in range(window.stack.count()):
        window.select(index)
        QApplication.processEvents()
        scroll = window.stack.currentWidget()
        assert scroll.widget().sizeHint().width() <= scroll.viewport().width()
    print(f'CAPTURE_OK={image.width()}x{image.height()} at {window.devicePixelRatioF()}x, tabs, hover and minimum-width checks passed')
    window.close()
    QApplication.quit()


def main():
    app = qt_application()
    window = Preview()
    window.show()
    if '--capture' in sys.argv[1:]:
        def run_capture():
            try:
                capture(window)
            except Exception:
                import traceback
                traceback.print_exc()
                app.exit(1)

        QTimer.singleShot(200, run_capture)
    return app.exec()


if __name__ == '__main__':
    sys.exit(main())
