"""Shared colors, icons and controls for the Qt desktop view and its preview."""
from PySide6.QtCore import QEvent, QPoint, QRect, Qt
from PySide6.QtGui import QFont, QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QApplication, QComboBox, QFrame, QHBoxLayout, QLabel, QPushButton

ICONS = {
    'down': '<path d="M6 9l6 6 6-6"/>',
    'star': '<path d="M12 2l2.6 7.4L22 12l-7.4 2.6L12 22l-2.6-7.4L2 12l7.4-2.6z"/>',
    'user': '<circle cx="9" cy="7" r="3"/><path d="M3 20v-2a4 4 0 014-4h4a4 4 0 014 4v2m4-13v8m-4-4h8"/>',
    'plant': '<path d="M12 22v-9M12 17C5 17 3 13 3 8c6 0 9 2 9 9zm0-3c0-6 3-10 9-10 0 6-3 10-9 10z"/>',
    'people': '<circle cx="9" cy="7" r="3"/><path d="M3 20v-2a4 4 0 014-4h4a4 4 0 014 4v2M16 4a3 3 0 010 6m2 4a4 4 0 013 4v2"/>',
    'window': '<rect x="3" y="4" width="18" height="14" rx="3"/><path d="M8 22h8m-4-4v4m-7-9h4l2-4 3 5 2-3h3"/>',
    'bell': '<path d="M18 8a6 6 0 00-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9m-8 12a2 2 0 004 0"/>',
    'settings': '<path d="M4 6h16M4 12h16M4 18h16m-12-2v4m8-10v4m-6-10v4"/>',
    'log': '<rect x="5" y="3" width="14" height="18" rx="2"/><path d="M8 8h8m-8 4h8m-8 4h5"/>',
    'info': '<circle cx="12" cy="12" r="9"/><path d="M12 11v5m0-8h.01"/>',
    'play': '<path d="M8 5l12 7-12 7z"/>',
    'pause': '<path d="M9 5v14m6-14v14"/>',
    'grid': '<rect x="4" y="4" width="6" height="6" rx="1"/><rect x="14" y="4" width="6" height="6" rx="1"/><rect x="4" y="14" width="6" height="6" rx="1"/><rect x="14" y="14" width="6" height="6" rx="1"/>',
    'camera': '<path d="M3 8h4l2-3h6l2 3h4v11H3z"/><circle cx="12" cy="13" r="3"/>',
    'folder': '<path d="M3 6h7l2 2h9v12H3z"/>',
    'target': '<circle cx="12" cy="12" r="7"/><path d="M12 2v5m0 10v5M2 12h5m10 0h5"/>',
    'phone': '<rect x="7" y="2" width="10" height="20" rx="2"/><path d="M11 18h2"/>',
    'stop': '<rect x="6" y="6" width="12" height="12" rx="2"/>',
    'refresh': '<path d="M20 10a8 8 0 10-1 7m1-12v5h-5"/>',
}

STYLE = """
QWidget#shell, QWidget#page, QScrollArea { background:#f2f5f9; border:none; }
QWidget#rail { background:#172238; }
QFrame#bar { background:#fff; border-bottom:1px solid #e0e7ef; }
QFrame#footer { background:#fff; border-top:1px solid #e0e7ef; }
QFrame#card { background:#fff; border:1px solid #dce5ef; border-radius:13px; }
QFrame#rule { background:#e7edf4; }
QFrame#railRule { background:#33415b; }
QLabel { color:#203048; background:transparent; }
QLabel[role='title'] { font-size:31px; font-weight:700; color:#142238; }
QLabel[role='section'] { font-size:17px; font-weight:700; }
QLabel[role='strong'] { font-weight:700; }
QLabel[role='muted'] { color:#50627b; }
QLabel[role='small'] { color:#53657c; font-size:12px; }
QLabel[role='brand'] { color:#fff; font-size:17px; font-weight:700; }
QLabel[role='railText'] { color:#aab9d0; font-size:12px; }
QLabel[role='mark'] { background:#cfe9e8; border-radius:9px; }
QLabel[role='sectionIcon'] { background:#e6f2f1; border-radius:8px; }
QLabel[role='tag'] { color:#17645f; background:#e9f4f1; border-radius:6px; padding:3px 8px; font-size:12px; }
QLabel[role='state'] { color:#465a74; background:#edf1f6; border-radius:6px; padding:3px 8px; font-size:12px; }
QLabel[role='green'] { color:#167466; font-size:12px; }
QPushButton { border:1px solid #d8e2ec; border-radius:8px; background:#fff; color:#263b56; padding:0 13px; }
QPushButton:hover { background:#edf5f6; border-color:#a7bfc9; }
QPushButton:pressed { background:#dcecec; }
QPushButton:focus { border-color:#137a76; }
QPushButton#nav { text-align:left; background:transparent; border:1px solid transparent; padding:0 11px; color:#c0cee3; }
QPushButton#nav:hover, QPushButton#nav:focus { background:#25344e; border-color:#455d7b; color:#fff; }
QPushButton#nav:checked { background:#2b425a; border-color:#46637e; font-weight:700; color:#fff; }
QPushButton#primary { background:#136c66; border-color:#136c66; color:#fff; font-weight:700; }
QPushButton#primary:hover { background:#0e5954; }
QPushButton#primary:focus { border:2px solid #9ad9cf; }
QPushButton#icon, QPushButton#help { padding:0; }
QPushButton#help { background:transparent; border-color:transparent; }
QPushButton#help:hover, QPushButton#help:focus { background:#e2f1f1; border-color:#9fbfc5; }
QPushButton#segment { background:#edf2f7; border-color:#edf2f7; }
QPushButton#segment:checked { background:#e5f2ee; border-color:#a7ccc4; color:#105f57; font-weight:700; }
QPushButton#segment:focus { border-color:#137a76; }
QLineEdit, QComboBox, QPlainTextEdit { background:#fbfcfe; border:1px solid #dce5ef; border-radius:8px; padding:0 10px; color:#21344e; selection-background-color:#146c66; }
QLineEdit:focus, QComboBox:focus, QPlainTextEdit:focus { border-color:#137a76; }
QComboBox::drop-down { width:27px; border:none; }
QPlainTextEdit { padding:8px 10px; }
QCheckBox { spacing:8px; color:#253650; }
QCheckBox:disabled { color:#758396; }
QCheckBox::indicator { width:16px; height:16px; }
QLabel#bubble { background:#17283e; color:#fff; border:1px solid #314962; border-radius:8px; padding:9px 12px; font-size:13px; }
QMenu { background:#fff; color:#253650; border:1px solid #dce5ef; padding:4px; }
QMenu::item { padding:6px 16px; }
QMenu::item:selected { background:#e5f2ee; }
"""


def icon(name, color='#4a6580', size=18):
    source = f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><g fill="none" stroke="{color}" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">{ICONS[name]}</g></svg>'
    pixmap = QPixmap(size * 2, size * 2)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    QSvgRenderer(source.encode()).render(painter)
    painter.end()
    pixmap.setDevicePixelRatio(2)
    return QIcon(pixmap)


def text(value, role=''):
    label = QLabel(value)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setProperty('role', role)
    return label


def glyph(name, role='sectionIcon', size=32):
    label = text('', role)
    label.setAlignment(Qt.AlignmentFlag.AlignCenter)
    label.setFixedSize(size, size)
    label.setPixmap(icon(name, '#237471').pixmap(18, 18))
    return label


def row(spacing=8):
    layout = QHBoxLayout()
    layout.setSpacing(spacing)
    return layout


def rule(name='rule'):
    line = QFrame(objectName=name)
    line.setFixedHeight(1)
    return line


class TooltipButton(QPushButton):
    def show_help(self):
        self.window().show_bubble(self)

    def event(self, event):
        if event.type() == QEvent.Type.ToolTip and self.toolTip():
            self.show_help()
            return True
        if event.type() in (QEvent.Type.Leave, QEvent.Type.FocusOut) and hasattr(self.window(), 'bubble'):
            self.window().bubble.hide()
        return super().event(event)


class Dropdown(QComboBox):
    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        arrow = QRect(self.width() - 26, (self.height() - 17) // 2, 17, 17)
        icon('down').paint(painter, arrow)
        painter.end()


def qt_application(*, platform_args=()):
    app = QApplication.instance()
    if app is None:
        app = QApplication(['StarFriendAssistant', *platform_args])
        app.setStyle('Fusion')
        font = QFont('Microsoft YaHei UI')
        font.setPixelSize(14)
        app.setFont(font)
        app.setStyleSheet(STYLE)
    return app
