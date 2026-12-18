"""A zoomable, draggable native citation canvas. All links go from cited to citing."""

import math
from collections import Counter
from dataclasses import dataclass, field

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QFontMetricsF,
    QPainter,
    QPainterPath,
    QPainterPathStroker,
    QPen,
    QPolygonF,
    QTransform,
)
from PySide6.QtWidgets import QToolTip, QWidget

from .style import GRAY, GREEN, INK, PAPER, font


@dataclass
class MapPreset:
    """可选展示布局，所有坐标仅控制绘制。论文和关系始终来自文献库。"""

    center: str = ""
    positions: dict[str, tuple[float, float]] = field(default_factory=dict)
    aliases: dict[str, str] = field(default_factory=dict)
    widths: dict[str, int] = field(default_factory=dict)
    bends: dict[tuple[str, str], tuple[int, int, int, int]] = field(default_factory=dict)


def relation(edge):
    if not edge.items:
        return "待核对"
    types = list(dict.fromkeys(claim["relation"] for item in edge.items for claim in item["claims"]))
    if len(types) == 1:
        return {"背景": "背景引用", "沿用": "方法沿用", "改动": "方法改动", "对比": "结果对比"}.get(
            types[0], types[0]
        )
    if types:
        return " · ".join(types)
    if any(item.get("reason") for item in edge.items):
        return "证据不足"
    return "直接引用"


def authors(paper):
    return " · ".join(filter(None, [paper.author, paper.year])) or ("本地 PDF" if paper.path else "题录")


class CitationMap(QWidget):
    nodeClicked = Signal(str)
    edgeClicked = Signal(str, str)
    focused = Signal(str)
    zoomed = Signal(int)

    def __init__(self, preset: MapPreset | None = None):
        super().__init__()
        self.preset = preset or MapPreset()
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.papers = {}
        self.edges = []
        self.positions = {}
        self.focus = ""
        self.selected = ()
        self.hover = ()
        self.radii = {}
        self.limits = {}
        self.links = {}
        self.zoom = 1.0
        self.pan = QPointF()
        self.transform = QTransform()
        self.press = None
        self.mouse_target = ()
        self.moved = False
        self.show_names = True
        self.empty_message = "导入 PDF 或拖放论文到此处"
        self.scene_w, self.scene_h = 820, 635

    def populate(self, papers, edges, focus=""):
        self.papers = papers
        self.edges = edges
        self.focus = focus
        self.arrange()

    def arrange(self):
        self.positions.clear()
        self.links.clear()
        self.limits.clear()
        self.hover = ()
        self.left_labels = set()
        self.center = self.focus or self.preset.center
        self.scene_w, self.scene_h = 820, 635
        self.overview = (
            not self.focus
            and self.preset.center in self.papers
            and self.preset.positions.keys() <= self.papers.keys()
        )
        if self.overview:
            for key, (x, y) in self.preset.positions.items():
                if key in self.papers:
                    self.positions[key] = QPointF(x * self.scene_w, y * self.scene_h)
            others = [p for p in self.papers if p not in self.positions]
            for i, key in enumerate(others):
                self.positions[key] = QPointF(60 + (i % 3) * 260, 640 + (i // 3) * 97)
            self.scene_h += math.ceil(len(others) / 3) * 97
        elif self.papers:
            # 每条边只统计一次，避免按节点反复扫描全部连线。

            degrees = Counter(k for e in self.edges for k in (e.source, e.target))
            center = self.focus or max(self.papers, key=lambda k: degrees[k])
            self.center = center
            left = [e.source for e in self.edges if e.target == center]
            right = [e.target for e in self.edges if e.source == center and e.target not in left]
            for key in self.papers:
                if key != center and key not in left and key not in right:
                    (left if len(left) <= len(right) else right).append(key)
            self.scene_h = max(self.scene_h, max(len(left), len(right)) * 100)
            self.left_labels = set(left)
            self.positions[center] = QPointF(350, self.scene_h * 0.47)
            for column, x in [(left, 198), (right, 603)]:
                for i, key in enumerate(column):
                    self.positions[key] = QPointF(x, self.scene_h * (i + 0.5) / len(column) - 12)
        self.fit()

    def fit(self):
        self.zoom = 1.0
        self.pan = QPointF()
        self.zoomed.emit(100)
        self.update()

    def scale_by(self, factor, pivot=None):
        pivot = pivot or QPointF(self.rect().center())
        old = self.zoom
        self.zoom = max(0.35, min(4.0, old * factor))
        center = QPointF(self.width() / 2, self.height() / 2)
        self.pan = pivot - center - (pivot - center - self.pan) * (self.zoom / old)
        self.zoomed.emit(round(self.zoom * 100))
        self.update()

    def wheelEvent(self, event):
        self.scale_by(1.16 ** (event.angleDelta().y() / 120), event.position())
        event.accept()

    def pick(self, position):
        pt = self.transform.inverted()[0].map(position)
        for key, area in self.limits.items():
            if area.contains(pt):
                return (key,)
        for key, area in self.links.items():
            if area.contains(pt):
                return key
        return ()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.press = event.position()
            self.anchor = self.press
            self.mouse_target = self.pick(self.press)
            self.moved = False

    def mouseReleaseEvent(self, event):
        if self.press is None:
            return
        self.press = None
        self.unsetCursor()
        if not self.moved:
            if len(self.mouse_target) == 1:
                self.nodeClicked.emit(*self.mouse_target)
            elif self.mouse_target:
                self.edgeClicked.emit(*self.mouse_target)

    def mouseDoubleClickEvent(self, event):
        target = self.pick(event.position())
        if len(target) == 1:
            self.focused.emit(*target)
        elif not target:
            self.fit()

    def mouseMoveEvent(self, event):
        pt = event.position()
        if self.press is not None:
            if not self.moved and (pt - self.anchor).manhattanLength() < 4:
                return
            self.moved = True
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            offset = pt - self.press
            if len(self.mouse_target) == 1:
                key = self.mouse_target[0]
                self.positions[key] += offset / self.transform.m11()
            else:
                self.pan += offset
            self.press = pt
            self.update()
            return
        target = self.pick(pt)
        if target != self.hover:
            self.hover = target
            self.setCursor(Qt.CursorShape.PointingHandCursor if target else Qt.CursorShape.OpenHandCursor)
            QToolTip.hideText()
            tip = ""
            if len(target) == 1:
                tip = self.papers[target[0]].title + "\n双击聚焦这篇论文"
            elif target:
                edge = next(e for e in self.edges if (e.source, e.target) == target)
                verb = "被" if edge.items else "待核对 · 可能被"
                tip = f"{self.papers[target[0]].title}\n{verb} {self.papers[target[1]].title} 引用"
            self.setToolTip(tip)
            self.update()

    def leaveEvent(self, event):
        self.hover = ()
        self.press = None
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(PAPER))
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        pitch = 23
        p.setPen(QPen(QColor("#DDE2DF"), 1.55, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawPoints(
            [
                QPointF(x, y)
                for x in range(int(self.pan.x()) % pitch, self.width(), pitch)
                for y in range(int(self.pan.y()) % pitch, self.height(), pitch)
            ]
        )
        self.limits.clear()
        self.links.clear()
        if not self.papers:
            p.setFont(font(17))
            p.setPen(QColor(GRAY))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self.empty_message)
            p.end()
            return

        scale = min(self.width() / self.scene_w, self.height() / self.scene_h)
        t = QTransform()
        t.translate(self.width() / 2 + self.pan.x(), self.height() / 2 + self.pan.y())
        t.scale(scale * self.zoom, scale * self.zoom)
        t.translate(-self.scene_w / 2, -self.scene_h / 2)
        self.transform = t
        p.setTransform(t)
        self.radii = {}
        for key in self.papers:
            main = key == self.center
            self.radii[key] = 16 if main else (12 if key in self.selected else 9)
        # Paint the selected edge last, leaving the arrowhead at the citing node.
        for edge in sorted(self.edges, key=lambda e: (e.source, e.target) == self.selected):
            self.draw_link(p, edge)
        for key in self.papers:
            self.draw_paper(p, key)
        p.end()

    def draw_link(self, p, edge):
        key = (edge.source, edge.target)
        a, b = [self.positions[k] for k in key]
        delta = b - a
        if math.hypot(delta.x(), delta.y()) < 40:
            return
        selected = self.selected == key
        active = selected or key == self.hover
        color = QColor(GREEN if active else "#90AEBB")
        # The curve joins two circles at their perimeters, not their centres.
        sign = 1 if delta.y() >= 0 else -1
        bend = max(44, abs(delta.y()) * 0.46)
        x = delta.x() * 0.20
        if abs(delta.y()) < 70:
            bend = 52
            x = delta.x() * 0.32
        c1 = a + QPointF(x, sign * bend)
        c2 = b - QPointF(x, sign * bend)
        if abs(delta.y()) < 70:
            c1, c2 = a + QPointF(0, -109), b + QPointF(0, -109)
        elif delta.x() > 0:
            c1.setX(a.x() - 12)
            if delta.y() > 0:
                c1.setY(a.y() + max(100, bend))
        if self.overview and key in self.preset.bends:
            x1, y1, x2, y2 = self.preset.bends[key]
            c1, c2 = a + QPointF(x1, y1), b + QPointF(x2, y2)
        if not self.overview and edge.source in self.left_labels and edge.target == self.center:
            # Upstream titles sit outside the curve, keeping the arrow and label unobstructed.
            c1 = a + QPointF(delta.x() * 0.48, 0)
            c2 = b - QPointF(delta.x() * 0.35, delta.y() * 0.35)

        def unit(vector):
            return vector / max(0.001, math.hypot(vector.x(), vector.y()))

        start = a + unit(c1 - a) * (self.radii[edge.source] + 4)
        direction = unit(b - c2)
        end = b - direction * (self.radii[edge.target] + 5)
        base = end - direction * (14 if active else 10)
        normal = QPointF(-direction.y(), direction.x()) * (6.5 if active else 4.5)
        path = QPainterPath(start)
        path.cubicTo(c1, c2, base + direction * 2)
        # 外部题录给出的关系尚未在引用方的原文中定位，虚线和悬停标签均明确提示。
        stroke = Qt.PenStyle.SolidLine if edge.items else Qt.PenStyle.DashLine
        p.setPen(QPen(color, 3.7 if active else 1.5, stroke, Qt.PenCapStyle.RoundCap))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(path)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(color)
        p.drawPolygon(QPolygonF([end, base + normal, base - normal]))
        stroker = QPainterPathStroker()
        stroker.setWidth(22)
        area = stroker.createStroke(path)
        if active:
            center = path.pointAtPercent(0.5)
            name = relation(edge)
            p.setFont(font(14, True))
            width = p.fontMetrics().horizontalAdvance(name) + 20
            tag = QRectF(center.x() - width / 2, center.y() - 13, width, 26)
            p.setPen(QPen(QColor("#9BC2B8"), 1))
            p.setBrush(QColor("#FFFFFF"))
            p.drawRoundedRect(tag, 6, 6)
            p.setPen(QColor("#16564D"))
            p.drawText(tag, Qt.AlignmentFlag.AlignCenter, name)
            tag_area = QPainterPath()
            tag_area.addRect(tag)
            area = area.united(tag_area)
        self.links[key] = area

    def draw_paper(self, p, key):
        paper = self.papers[key]
        pos = self.positions[key]
        main = key == self.center
        active = key in self.selected or self.hover == (key,) or main
        r = self.radii[key]
        text_x = pos.x() + r + 9
        available = 219 if main else 178
        if self.overview:
            available = self.preset.widths.get(key, available)
        title = self.preset.aliases.get(key, paper.title)
        title_font = font(20 if main else 17, True)
        metrics = QFontMetricsF(title_font)
        if key in self.left_labels:
            available = 165
        if not self.overview and main:
            available = 195
        lines = []
        for part in title.splitlines():
            while metrics.horizontalAdvance(part) > available and len(lines) < 1:
                split = part.rfind(" ", 0, int(len(part) * available / metrics.horizontalAdvance(part)) + 1)
                if split <= 0:
                    break
                lines.append(part[:split])
                part = part[split + 1 :]
            lines.append(metrics.elidedText(part, Qt.TextElideMode.ElideRight, available))
        if not lines:
            lines = ["未命名论文"]
        byline = QFontMetricsF(font(14)).elidedText(authors(paper), Qt.TextElideMode.ElideRight, available)
        width = max(
            [metrics.horizontalAdvance(t) for t in lines]
            + [QFontMetricsF(font(14)).horizontalAdvance(byline)]
        )
        if key in self.left_labels or text_x + width > self.scene_w - 6:
            text_x = pos.x() - r - 9 - width
        top = pos.y() - 13
        height = len(lines) * 21 + (23 if self.show_names else 1)
        text_box = QRectF(text_x - 4, top - 2, width + 8, height + 4)
        self.limits[key] = text_box.united(QRectF(pos.x() - r - 5, pos.y() - r - 5, r * 2 + 10, r * 2 + 10))
        p.setPen(Qt.PenStyle.NoPen)
        if main or self.hover == (key,):
            for extra, color in [(20, "#16007C6B"), (11, "#21007C6B")]:
                p.setBrush(QColor(color))
                p.drawEllipse(pos, r + extra, r + extra)
        if active and not main:
            p.setBrush(QColor(GREEN))
            p.drawEllipse(pos, r + 2, r + 2)
        p.setPen(QPen(QColor("white"), 2))
        p.setBrush(QColor(GREEN if active else "#92AAB7"))
        p.drawEllipse(pos, r, r)
        p.fillRect(text_box, QColor(PAPER))
        p.setFont(title_font)
        p.setPen(QColor(INK))
        for i, text in enumerate(lines):
            p.drawText(QPointF(text_x, top + 18 + 21 * i), text)
        if self.show_names:
            p.setPen(QColor(GRAY))
            p.setFont(font(14))
            p.drawText(QPointF(text_x, top + 17 + len(lines) * 21), byline)
