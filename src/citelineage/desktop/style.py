"""Visual vocabulary shared by the desktop controls and the map."""

from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

INK = "#142329"
GREEN = "#007C6B"
GRAY = "#607079"
LINE = "#E1E6E5"
PAPER = "#FBFBF9"
MINT = "#E0F2ED"

STYLE = """
QWidget { color:#142329; font-size:14px; }
QMainWindow, QDialog, #header, #rail, #inspector, #library { background:#ffffff; }
#header { border-bottom:1px solid #e1e6e5; }
#rail { border-right:1px solid #e1e6e5; }
#inspector { border-left:1px solid #e1e6e5; }
#canvas, #tabbar { background:#fbfbf9; }
QLabel { background:transparent; }
QPushButton { border:0; padding:5px 9px; border-radius:6px; background:transparent; }
QPushButton:hover { background:#eff3f2; }
QPushButton:pressed { background:#e3ebe9; }
QPushButton:disabled { color:#aeb8b9; }
QPushButton:checked { background:#dff2ed; color:#006f60; }
QPushButton#primary { background:#007969; color:white; padding:7px 15px; font-weight:600; }
QPushButton#primary:hover { background:#006455; }
QPushButton#primary:disabled { background:#9caeab; }
QPushButton#outline { color:#006e5f; background:white; border:1px solid #168376; font-weight:600; padding:9px; }
QPushButton#outline:hover { background:#f1faf7; }
QPushButton#outline:disabled { border-color:#dde2e2; color:#849590; }
QPushButton#tab { font-size:16px; padding:8px 1px; border-radius:0; color:#697780; border-bottom:3px solid transparent; }
QPushButton#tab:checked { background:transparent; color:#162821; border-bottom:3px solid #007969; font-weight:700; }
QPushButton#link { color:#007563; text-align:left; padding:6px 2px; }
QPushButton#row { text-align:left; border-bottom:1px solid #e4e9e8; padding:14px 10px; border-radius:0; }
QLineEdit, QComboBox { border:1px solid #ccd6d4; padding:7px 10px; background:#fff; border-radius:6px; selection-background-color:#007969; }
QLineEdit:focus, QComboBox:focus { border:1px solid #007969; }
#searchbox { border:1px solid #dce2df; border-radius:7px; background:#fafbf9; }
#searchbox QLineEdit { border:none; padding:0; background:transparent; }
#zoom { background:white; border:1px solid #d9dfdc; border-radius:7px; }
#poolcard { background:#f7faf9; border:1px solid #e2eae8; border-radius:7px; }
QScrollArea, QListWidget { background:white; border:0; outline:0; }
QListWidget::item { border-bottom:1px solid #eef0ef; padding:12px; }
QListWidget::item:selected { background:#e8f6f1; color:#006252; }
QListWidget::item:hover { background:#f1f7f6; }
QMenu { background:white; border:1px solid #d5ddda; padding:5px; }
QMenu::item { padding:7px 26px 7px 16px; }
QMenu::item:selected { background:#e9f5f2; color:#006b5b; }
QToolTip { background:#172f33; color:white; border:1px solid #172f33; padding:5px; }
QScrollBar:vertical { width:8px; background:transparent; }
QScrollBar::handle:vertical { background:#cdd7d4; border-radius:4px; min-height:28px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height:0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background:transparent; }
"""


def font(size, bold=False, family="Segoe UI"):
    result = QFont()
    result.setFamilies([family, "Microsoft YaHei UI", "Noto Sans SC"])
    result.setPixelSize(size)
    if bold:
        result.setWeight(QFont.Weight.DemiBold)
    return result


def box(vertical=False, gap=0, margins=(0, 0, 0, 0), name=""):
    widget = QWidget()
    if name:
        widget.setObjectName(name)
    layout = QVBoxLayout(widget) if vertical else QHBoxLayout(widget)
    layout.setContentsMargins(*margins)
    layout.setSpacing(gap)
    return widget, layout


def label(text, size=14, bold=False, color=INK, wrap=False):
    widget = QLabel()
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setText(text)
    widget.setFont(font(size, bold))
    widget.setStyleSheet(f"font-size:{size}px;color:{color};font-weight:{600 if bold else 400};")
    widget.setWordWrap(wrap)
    if wrap:
        widget.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    return widget


def line(vertical=False):
    rule = QWidget()
    rule.setStyleSheet(f"background:{LINE}")
    if vertical:
        rule.setFixedSize(1, 22)
    else:
        rule.setFixedHeight(1)
    return rule


# Simple strokes on a 24-unit grid. Drawing at 3x keeps small icons sharp under Windows scaling.
STROKES = {
    "back": [[(15, 4), (7, 12), (15, 20)]],
    "forward": [[(9, 4), (17, 12), (9, 20)]],
    "down": [[(6, 9), (12, 15), (18, 9)]],
    "arrow": [[(3, 12), (21, 12)], [(15, 6), (21, 12), (15, 18)]],
    "flow": [[(12, 3), (12, 21)], [(6, 15), (12, 21), (18, 15)]],
    "download": [
        [(12, 3), (12, 15)],
        [(7, 10), (12, 15), (17, 10)],
        [(4, 17), (4, 20), (20, 20), (20, 17)],
    ],
    "plus": [[(4, 12), (20, 12)], [(12, 4), (12, 20)]],
    "new_map": [
        [(3, 6), (9, 4), (15, 6), (21, 4), (21, 14)],
        [(15, 19), (9, 17), (3, 19), (3, 6)],
        [(9, 4), (9, 17)],
        [(15, 6), (15, 13)],
        [(16, 18), (22, 18)],
        [(19, 15), (19, 21)],
    ],
    "minus": [[(4, 12), (20, 12)]],
    "close": [[(5, 5), (19, 19)], [(19, 5), (5, 19)]],
    "external": [
        [(10, 5), (4, 5), (4, 20), (19, 20), (19, 14)],
        [(13, 3), (21, 3), (21, 11)],
        [(21, 3), (10, 14)],
    ],
    "fit": [
        [(3, 9), (3, 3), (9, 3)],
        [(15, 3), (21, 3), (21, 9)],
        [(21, 15), (21, 21), (15, 21)],
        [(9, 21), (3, 21), (3, 15)],
    ],
    "filter": [[(2, 4), (22, 4), (14, 13), (14, 19), (10, 21), (10, 13), (2, 4)]],
    "bookmark": [[(5, 21), (5, 4), (6, 3), (18, 3), (19, 4), (19, 21), (12, 16), (5, 21)]],
    "history": [[(12, 6), (12, 12), (16, 14)]],
    "search": [[(15.5, 15.5), (21, 21)]],
    "split": [[(12, 4), (12, 20)]],
    "settings": [
        [(3, 6), (8, 6)],
        [(12, 6), (21, 6)],
        [(3, 12), (14, 12)],
        [(18, 12), (21, 12)],
        [(3, 18), (6, 18)],
        [(10, 18), (21, 18)],
    ],
}


def icon(name, color=INK, size=20):
    pix = QPixmap(size * 3, size * 3)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.scale(size / 8, size / 8)
    ink = QColor(color)
    painter.setPen(QPen(ink, 1.7, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
    for points in STROKES.get(name, []):
        painter.drawPolyline([QPointF(*pt) for pt in points])
    if name in ("graph", "logo"):
        centers = [QPointF(4, 16), QPointF(16, 4), QPointF(20, 19)]
        painter.drawLine(centers[0], centers[1])
        painter.drawLine(centers[0], centers[2])
        painter.setBrush(ink if name == "logo" else QColor("white"))
        for i, point in enumerate(centers):
            r = 3.2 if i == 1 else 2.6
            painter.drawEllipse(point, r, r)
    if name == "history":
        painter.drawEllipse(QPointF(12, 12), 9.3, 9.3)
    if name == "search":
        painter.drawEllipse(QPointF(10, 10), 7.1, 7.1)
    if name == "settings":
        for x, y in [(10, 6), (16, 12), (8, 18)]:
            painter.drawEllipse(QPointF(x, y), 2, 2)
    if name == "split":
        painter.drawRoundedRect(QRectF(2, 4, 20, 16), 2, 2)
    if name == "book":
        for direction in [-1, 1]:
            path = QPainterPath(QPointF(12, 6))
            path.quadTo(12 + direction * 4, 2, 12 + direction * 10, 4)
            path.lineTo(12 + direction * 10, 19)
            path.quadTo(12 + direction * 4, 17, 12, 21)
            path.closeSubpath()
            painter.drawPath(path)
    painter.end()
    pix.setDevicePixelRatio(3)
    return QIcon(pix)


def button(text="", symbol="", tip="", style="", size=18, color=INK):
    control = QPushButton(text)
    if symbol:
        control.setIcon(icon(symbol, color, size))
        control.setIconSize(QSize(size, size))
    if not text:
        control.setFixedSize(34, 34)
        control.setStyleSheet("padding:0;")
    if style:
        control.setObjectName(style)
    control.setToolTip(tip)
    control.setAccessibleName(tip or text)
    control.setCursor(Qt.CursorShape.PointingHandCursor)
    return control
