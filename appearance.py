from PySide6.QtCore import QByteArray, Qt
from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QVBoxLayout
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtGui import QPainter

PATHS = {
    "phone": '<rect x="7" y="2" width="10" height="20" rx="2"/><path d="M11 18h2"/>',
    "scan": '<path d="M4 8V4h4m8 0h4v4m0 8v4h-4m-8 0H4v-4M3 12h18"/>',
    "check": '<rect x="3" y="3" width="18" height="18" rx="3"/><path d="m7 12 3 3 7-7"/>',
    "clear": '<rect x="3" y="3" width="18" height="18" rx="3"/><path d="M8 12h8"/>',
    "folder": '<path d="M3 7V5a2 2 0 0 1 2-2h5l2 3h7a2 2 0 0 1 2 2v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2Z"/>',
    "camera": '<rect x="3" y="6" width="18" height="14" rx="3"/><path d="m8 6 2-3h4l2 3"/><circle cx="12" cy="13" r="4"/>',
    "image": '<rect x="3" y="3" width="18" height="18" rx="3"/><circle cx="8" cy="8" r="1.5"/><path d="m3 17 6-6 4 4 3-3 5 5"/>',
    "video": '<rect x="3" y="5" width="13" height="14" rx="2"/><path d="m16 10 5-3v10l-5-3"/>',
    "chat": '<path d="M21 11a9 9 0 0 1-9 9H4l2-4a9 9 0 1 1 15-5Z"/><path d="M8 11h8"/>',
    "download": '<path d="M12 3v12m-5-5 5 5 5-5M4 16v4h16v-4"/>',
    "disk": '<rect x="3" y="4" width="18" height="16" rx="3"/><path d="M3 14h18m-14 3h2m3 0h1"/>',
    "shield": '<path d="m12 2 9 4v6c0 5-5 8-9 10-4-2-9-5-9-10V6Z"/><path d="m8 12 3 3 5-6"/>',
    "stop": '<rect x="6" y="6" width="12" height="12" rx="2"/>',
    "search": '<circle cx="10" cy="10" r="6"/><path d="m15 15 6 6"/>',
    "grid": '<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/>',
}

def icon(name, color="#93b9ff", size=24):
    svg = f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" viewBox="0 0 24 24" fill="none" stroke="{color}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">{PATHS[name]}</svg>'
    renderer = QSvgRenderer(QByteArray(svg.encode()))
    pixmap = QPixmap(size * 2, size * 2)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    renderer.render(painter)
    painter.end()
    pixmap.setDevicePixelRatio(2)
    return QIcon(pixmap)

def stat_card(title, symbol):
    card = QFrame()
    card.setObjectName("statCard")
    layout = QVBoxLayout(card)
    layout.setContentsMargins(15, 12, 15, 12)
    header = QHBoxLayout()
    picture = QLabel()
    picture.setPixmap(icon(symbol).pixmap(20, 20))
    header.addWidget(picture)
    label = QLabel(title)
    label.setObjectName("muted")
    header.addWidget(label)
    header.addStretch()
    layout.addLayout(header)
    value = QLabel("0")
    value.setObjectName("statValue")
    layout.addWidget(value)
    return card, value

CATEGORY_ICONS = {
    "Camera": ("camera", "#7ab9ff"),
    "Downloads": ("download", "#b2a1ff"),
    "Instagram": ("camera", "#e7a0d4"),
    "Snapchat": ("image", "#f0d477"),
    "Tumblr": ("image", "#9ab5d9"),
    "WhatsApp": ("chat", "#66d6a5"),
    "Screenshots and recordings": ("video", "#78d5e5"),
    "Other albums": ("folder", "#a9b5ca"),
}

STYLE = """
QWidget { background: #101723; color: #e7edf7; font-family: 'Segoe UI'; font-size: 13px; }
QLabel { background: transparent; }
QLabel#heading { font-size: 25px; font-weight: 700; color: #f5f8ff; }
QLabel#muted { color: #9aaac1; }
QLabel#section { font-size: 15px; font-weight: 650; color: #eaf0fa; }
QLabel#statValue { font-size: 25px; font-weight: 650; color: #f4f7ff; }
QLabel#device { color: #8eddb7; font-weight: 600; }
QFrame#statCard, QFrame#panel { background: #172131; border: 1px solid #29384d; border-radius: 12px; }
QFrame#statCard QLabel, QFrame#panel QLabel { background: transparent; }
QPushButton { background: #223149; border: 1px solid #344760; border-radius: 8px; padding: 9px 14px; font-weight: 600; }
QPushButton:hover { background: #304662; border-color: #638cc8; }
QPushButton:pressed { background: #182b44; }
QPushButton:disabled { color: #68768b; background: #1a2433; border-color: #263345; }
QPushButton#primary { background: #376fd4; border-color: #5487e5; color: white; }
QPushButton#primary:hover { background: #477ee0; }
QPushButton#primary:disabled { background: #24354e; color: #788ca7; border-color: #34445a; }
QPushButton#danger { color: #ffb8b8; }
QLineEdit { background: #101a28; border: 1px solid #30415a; border-radius: 8px; padding: 9px 12px; selection-background-color: #376fd4; }
QLineEdit:focus { border-color: #6b9cf2; }
QTreeWidget { background: #141e2c; alternate-background-color: #192536; border: 1px solid #2b3b51; border-radius: 8px; outline: 0; }
QTreeWidget::item { min-height: 32px; padding: 3px; }
QTreeWidget::item:selected { background: #29466b; color: white; }
QTreeWidget::item:hover { background: #23364e; }
QHeaderView::section { background: #202e41; color: #afbdd1; padding: 10px 8px; border: 0; border-right: 1px solid #30415a; font-weight: 600; }
QPlainTextEdit { background: #0c1420; color: #a9bdd5; border: 1px solid #2a3a50; border-radius: 8px; padding: 8px; font-family: 'Consolas'; font-size: 11px; }
QProgressBar { background: #0f1926; border: 1px solid #2b3d54; border-radius: 7px; min-height: 17px; text-align: center; color: white; }
QProgressBar::chunk { background: #4a8ce8; border-radius: 6px; }
QCheckBox { spacing: 9px; background: transparent; }
QToolTip { background: #23354d; color: white; border: 1px solid #526c90; padding: 5px; }
QScrollBar:vertical { background: #142031; width: 10px; }
QScrollBar::handle:vertical { background: #435570; min-height: 24px; border-radius: 5px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
"""
