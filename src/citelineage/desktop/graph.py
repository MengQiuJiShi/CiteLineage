"""A zoomable, draggable radial citation canvas. All links go from cited to citing."""

from __future__ import annotations

import math
from collections import Counter, deque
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

from ..lineage import headline
from .style import GRAY, GREEN, INK, MINT, PAPER, font


@dataclass
class MapPreset:
    """可选展示布局，所有坐标仅控制绘制。论文和关系始终来自文献库。"""

    center: str = ""
    positions: dict[str, tuple[float, float]] = field(default_factory=dict)
    aliases: dict[str, str] = field(default_factory=dict)
    widths: dict[str, int] = field(default_factory=dict)
    bends: dict[tuple[str, str], tuple[int, int, int, int]] = field(default_factory=dict)


@dataclass
class _NodeVisual:
    pos: QPointF
    radius: float
    side: str  # "bottom" | "top" | "left" | "right"
    card: QRectF
    lines: list[str]
    byline: str
    badge: str
    stem_a: QPointF
    stem_b: QPointF
    hit_area: QPainterPath


def relation(edge):
    if not edge.located:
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
    count = len(edge.items)
    return f"直接引用 · {count}处" if count > 1 else "直接引用"


def authors(paper):
    return " · ".join(filter(None, [paper.author, paper.year])) or paper.content_label


def _wrap_title(text: str, metrics: QFontMetricsF, max_width: float, max_lines: int) -> list[str]:
    """同时兼容英文单词边界与中文字符的多行折行，超出最大行数时在末行省略。"""
    cleaned = " ".join(text.split())
    if not cleaned:
        return ["未命名论文"]
    lines: list[str] = []
    remaining = cleaned
    while remaining and len(lines) < max_lines:
        if len(lines) == max_lines - 1 or metrics.horizontalAdvance(remaining) <= max_width:
            lines.append(metrics.elidedText(remaining, Qt.TextElideMode.ElideRight, int(max_width)))
            break
        lo, hi = 1, len(remaining)
        best = 1
        while lo <= hi:
            mid = (lo + hi) // 2
            if metrics.horizontalAdvance(remaining[:mid]) <= max_width:
                best = mid
                lo = mid + 1
            else:
                hi = mid - 1
        split = best
        # 英文词中间断行时优先回退到最近的空格或连字符
        window = remaining[:best]
        if best < len(remaining) and remaining[best].isalnum() and remaining[best].isascii():
            space_pos = max(window.rfind(" "), window.rfind("-"))
            if space_pos >= max(1, int(best * 0.45)):
                split = space_pos + (1 if window[space_pos] == "-" else 0)
        piece = remaining[:split].strip()
        if not piece:
            piece = remaining[:best]
            split = best
        lines.append(piece)
        remaining = remaining[split:].lstrip()
    return lines or ["未命名论文"]


def _order_sibling_chain(nodes: list[str], edge_pairs: set[tuple[str, str]], papers: dict) -> list[str]:
    """将存在相互引用的同层论文排在相邻角度，减少跨环弦线交叉。"""
    if len(nodes) <= 2:
        return sorted(nodes, key=lambda k: (papers[k].year or "9999", papers[k].title, k))
    node_set = set(nodes)
    local_adj: dict[str, list[str]] = {k: [] for k in nodes}
    for u in nodes:
        for v in nodes:
            if u != v and ((u, v) in edge_pairs or (v, u) in edge_pairs):
                local_adj[u].append(v)
    for k in local_adj:
        local_adj[k].sort(key=lambda n: (len(local_adj[n]), papers[n].year or "9999", papers[n].title, n))

    ordered: list[str] = []
    visited: set[str] = set()
    # 先排列内部度数 <= 1 的链端点，保证引用链按顺序展开
    starts = sorted(
        nodes,
        key=lambda k: (
            0 if len(local_adj[k]) == 1 else (1 if len(local_adj[k]) > 1 else 2),
            papers[k].year or "9999",
            papers[k].title,
            k,
        ),
    )
    for start in starts:
        if start in visited or start not in node_set:
            continue
        cur = start
        while cur and cur not in visited:
            visited.add(cur)
            ordered.append(cur)
            nxt = next((nb for nb in local_adj[cur] if nb not in visited), "")
            cur = nxt
    return ordered


def _unit(vec: QPointF) -> QPointF:
    length = math.hypot(vec.x(), vec.y())
    return vec / length if length > 1e-4 else QPointF(1.0, 0.0)


class CitationMap(QWidget):
    nodeClicked = Signal(str)
    edgeClicked = Signal(str, str)
    focused = Signal(str)
    zoomed = Signal(int)
    positionsEdited = Signal()

    def __init__(self, preset: MapPreset | None = None):
        super().__init__()
        self.preset = preset or MapPreset()
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.papers = {}
        self.edges = []
        self.route = set()
        self.years = {}
        self.positions: dict[str, QPointF] = {}
        self.rings: dict[str, int] = {}
        self.ring_radii: list[tuple[float, float]] = []
        self.focus = ""
        self.seed = ""
        self.center = ""
        self.selected = ()
        self.hover = ()
        self.radii: dict[str, float] = {}
        self.limits: dict[str, QPainterPath] = {}
        self.links: dict[tuple[str, str], QPainterPath] = {}
        self._visuals: dict[str, _NodeVisual] = {}
        self.zoom = 1.0
        self.pan = QPointF()
        self.transform = QTransform()
        self.press = None
        self.anchor = QPointF()
        self.mouse_target = ()
        self.moved = False
        self.show_names = True
        self.overview = False
        self.empty_message = "导入 PDF、在线检索或点击左上角“新建地图”开始探索"
        self.scene_w, self.scene_h = 920.0, 680.0

    def populate(
        self,
        papers: dict,
        edges: list,
        focus: str = "",
        *,
        seed: str = "",
        saved_positions: dict[str, list[float] | tuple[float, float]] | None = None,
    ):
        self.papers = papers
        self.edges = [e for e in edges if e.source in papers and e.target in papers]
        self.focus = focus if focus in papers else ""
        self.seed = seed if seed in papers else ""
        self.arrange(saved_positions=saved_positions if not self.focus else None)

    def arrange(self, saved_positions: dict[str, list[float] | tuple[float, float]] | None = None):
        self.years.clear()
        self.positions.clear()
        self.rings.clear()
        self.ring_radii.clear()
        self.links.clear()
        self.limits.clear()
        self._visuals.clear()
        self.hover = ()
        self.scene_w, self.scene_h = 920.0, 680.0

        self.overview = (
            not self.focus
            and not self.seed
            and self.preset.center in self.papers
            and bool(self.preset.positions)
            and self.preset.positions.keys() <= self.papers.keys()
        )
        if self.overview:
            self.center = self.preset.center
            for key, (x, y) in self.preset.positions.items():
                if key in self.papers:
                    self.positions[key] = QPointF(x * self.scene_w, y * self.scene_h)
            others = [p for p in self.papers if p not in self.positions]
            for i, key in enumerate(others):
                self.positions[key] = QPointF(90 + (i % 3) * 280, 650 + (i // 3) * 105)
            self.scene_h += math.ceil(len(others) / 3) * 105
            self.fit()
            return

        if not self.papers:
            self.center = ""
            self.fit()
            return

        self._compute_radial_topology()
        if saved_positions:
            restored = 0
            for key, coords in saved_positions.items():
                if key in self.papers and isinstance(coords, list | tuple) and len(coords) == 2:
                    self.positions[key] = QPointF(float(coords[0]), float(coords[1]))
                    restored += 1
            self._normalize_scene_bounds(preserve_origin=(restored == len(self.papers)))
        self.fit()

    def timeline(self):
        """Lay out one column per publication year, without overwriting radial coordinates."""
        groups = {}
        for key, paper in self.papers.items():
            year = str(paper.year or "")
            groups.setdefault(year if len(year) == 4 and year.isdigit() else "年份未知", []).append(key)
        if not groups:
            return
        self.overview = False
        self.ring_radii.clear()
        self.years.clear()
        self.scene_w = max(680, 340 * len(groups))
        self.scene_h = max(560, 200 + 230 * max(map(len, groups.values())))
        for col, year in enumerate(sorted(groups)):
            x = self.scene_w * (col + 0.5) / len(groups)
            self.years[year] = x
            keys = sorted(groups[year], key=lambda k: self.papers[k].title)
            for i, k in enumerate(keys):
                self.positions[k] = QPointF(x, self.scene_h / 2 + (i - (len(keys) - 1) / 2) * 230)
        self.fit()

    def _compute_radial_topology(self):
        """构建以核心论文为中心的辐射状发散拓扑，预留中心标题避让扇区并进行包围盒防重叠松弛。"""
        degrees = Counter(k for e in self.edges for k in (e.source, e.target))
        center = (
            self.focus
            or self.seed
            or (self.preset.center if self.preset.center in self.papers else "")
            or max(
                self.papers,
                key=lambda k: (degrees[k], self.papers[k].has_fulltext, self.papers[k].year, k),
            )
        )
        self.center = center
        if len(self.papers) == 1:
            self.rings[center] = 0
            self.positions[center] = QPointF(460.0, 320.0)
            self.scene_w, self.scene_h = 920.0, 680.0
            return

        adj: dict[str, set[str]] = {k: set() for k in self.papers}
        edge_pairs: set[tuple[str, str]] = set()
        for edge in self.edges:
            adj[edge.source].add(edge.target)
            adj[edge.target].add(edge.source)
            edge_pairs.add((edge.source, edge.target))

        # 第一步：从中心节点做广度优先分层，生成无交叉辐射生成树
        ring: dict[str, int] = {center: 0}
        parent: dict[str, str] = {}
        queue = deque([center])
        while queue:
            cur = queue.popleft()
            neighbors = sorted(
                adj[cur],
                key=lambda k: (-degrees[k], self.papers[k].year or "9999", self.papers[k].title, k),
            )
            for nb in neighbors:
                if nb not in ring:
                    ring[nb] = ring[cur] + 1
                    parent[nb] = cur
                    queue.append(nb)

        max_connected_ring = max(ring.values(), default=0)
        unreached = [k for k in self.papers if k not in ring]
        if unreached:
            island_base = 1 if max_connected_ring == 0 else min(max_connected_ring + 1, 2)
            unreached.sort(
                key=lambda k: (-degrees[k], self.papers[k].year or "9999", self.papers[k].title, k)
            )
            for root_candidate in unreached:
                if root_candidate in ring:
                    continue
                ring[root_candidate] = island_base
                parent[root_candidate] = center
                sub_q = deque([root_candidate])
                while sub_q:
                    cur = sub_q.popleft()
                    for nb in sorted(adj[cur], key=lambda k: (-degrees[k], self.papers[k].title, k)):
                        if nb not in ring:
                            ring[nb] = ring[cur] + 1
                            parent[nb] = cur
                            sub_q.append(nb)

        self.rings = ring
        children: dict[str, list[str]] = {k: [] for k in self.papers}
        for node, par in parent.items():
            children[par].append(node)
        for par_key, child_list in children.items():
            if par_key != center and len(child_list) > 1:
                children[par_key] = _order_sibling_chain(child_list, edge_pairs, self.papers)

        weights: dict[str, float] = {}

        def calc_weight(u: str) -> float:
            if not children[u]:
                weights[u] = 1.0
            else:
                weights[u] = max(1.0, sum(calc_weight(c) for c in children[u]))
            return weights[u]

        calc_weight(center)

        # 第二步：一环节点按引用方向分组，并避开中心正下方的核心标题扇区 [69°, 111°]
        ring1 = children[center]
        upstream = _order_sibling_chain(
            [u for u in ring1 if (u, center) in edge_pairs], edge_pairs, self.papers
        )
        downstream = _order_sibling_chain(
            [v for v in ring1 if (center, v) in edge_pairs and v not in upstream],
            edge_pairs,
            self.papers,
        )
        neutral = _order_sibling_chain(
            [w for w in ring1 if w not in upstream and w not in downstream],
            edge_pairs,
            self.papers,
        )

        angles: dict[str, float] = {center: 0.0}
        sectors: dict[str, tuple[float, float]] = {}

        alcove_half = math.radians(22.0)  # 正下方 ±22° 留给核心论文标题胶囊
        arc_start = math.pi / 2.0 + alcove_half
        arc_end = 2.0 * math.pi + math.pi / 2.0 - alcove_half
        full_span = arc_end - arc_start

        def assign_arc(group: list[str], a0: float, a1: float):
            if not group:
                return
            total_w = sum(weights[u] for u in group)
            cursor = a0
            for u in group:
                span = (a1 - a0) * (weights[u] / total_w)
                sectors[u] = (cursor, cursor + span)
                angles[u] = cursor + span * 0.5
                cursor += span

        if upstream and downstream:
            left_group = upstream + neutral[: len(neutral) // 2]
            right_group = downstream + neutral[len(neutral) // 2 :]
            w_left = sum(weights[u] for u in left_group)
            w_right = sum(weights[u] for u in right_group)
            top_gap = math.radians(16.0)
            ratio = max(0.32, min(0.68, w_left / max(1.0, w_left + w_right)))
            usable = full_span - top_gap
            split_angle = arc_start + usable * ratio
            assign_arc(left_group, arc_start, split_angle)
            assign_arc(right_group, split_angle + top_gap, arc_end)
        else:
            combined = upstream + downstream + neutral
            if len(combined) == 1:
                only = combined[0]
                theta = math.pi if only in upstream else (0.0 if only in downstream else -math.pi / 4.0)
                angles[only] = theta
                sectors[only] = (theta - 0.6, theta + 0.6)
            else:
                assign_arc(combined, arc_start, arc_end)

        # 第三步：外环在父节点扇区内向外发散展开，明显偏转避开父节点向外伸出的标题胶囊
        max_ring = max(ring.values(), default=1)
        for d in range(2, max_ring + 1):
            ring_parents = [u for u, r in ring.items() if r == d - 1 and children[u]]
            for par in ring_parents:
                kids = children[par]
                s0, s1 = sectors.get(par, (angles[par] - 0.48, angles[par] + 0.48))
                min_fan = min(math.radians(82.0), 0.30 * len(kids))
                if s1 - s0 < min_fan:
                    mid = angles[par]
                    s0, s1 = mid - min_fan * 0.5, mid + min_fan * 0.5
                if len(kids) == 1:
                    only_child = kids[0]
                    nudge = math.radians(17.0) * (-1.0 if math.sin(angles[par]) >= 0 else 1.0)
                    angles[only_child] = angles[par] + nudge
                    sectors[only_child] = (s0 + nudge, s1 + nudge)
                else:
                    assign_arc(kids, s0, s1)

        # 第四步：计算各环椭圆半径（外环留足父节点标题胶囊宽度，杜绝连线穿卡片）
        ring_counts = Counter(ring.values())
        radii_by_ring: dict[int, tuple[float, float]] = {0: (0.0, 0.0)}
        cur_r = 0.0
        for d in range(1, max_ring + 1):
            cnt = ring_counts[d]
            if d == 1:
                step = max(235.0, 135.0 + 36.0 * cnt)
            else:
                step = max(275.0, 210.0 + 26.0 * cnt)
            cur_r += min(step, 540.0)
            radii_by_ring[d] = (cur_r * 1.22, cur_r * 0.96)
            self.ring_radii.append(radii_by_ring[d])

        raw_pos: dict[str, QPointF] = {center: QPointF(0.0, 0.0)}
        anchors: dict[str, QPointF] = {center: QPointF(0.0, 0.0)}
        for key, d in ring.items():
            if key == center:
                continue
            rx, ry = radii_by_ring[d]
            theta = angles.get(key, 0.0)
            pt = QPointF(rx * math.cos(theta), ry * math.sin(theta))
            raw_pos[key] = QPointF(pt)
            anchors[key] = QPointF(pt)

        # 第五步：带标题胶囊包围盒的防碰撞松弛迭代，消除节点与标题重叠
        non_center = [k for k in self.papers if k != center]
        for _ in range(38):
            moved_any = False
            boxes = {k: self._estimate_footprint(k, raw_pos[k], raw_pos[center]) for k in self.papers}
            for i, u in enumerate(non_center):
                # 保护中心节点及正下方核心标题胶囊不被外围节点侵入
                for guard in [center, *non_center[i + 1 :]]:
                    box_u = boxes[u]
                    box_g = boxes[guard]
                    inter = box_u.intersected(box_g)
                    if inter.isEmpty():
                        continue
                    moved_any = True
                    dx = box_u.center().x() - box_g.center().x()
                    dy = box_u.center().y() - box_g.center().y()
                    if inter.width() < inter.height() * 1.25:
                        push = QPointF((inter.width() * 0.56 + 4.0) * (1.0 if dx >= 0 else -1.0), dy * 0.04)
                    else:
                        push = QPointF(dx * 0.05, (inter.height() * 0.56 + 4.0) * (1.0 if dy >= 0 else -1.0))
                    if guard == center:
                        outward = _unit(raw_pos[u]) * (max(inter.width(), inter.height()) * 0.7 + 8.0)
                        raw_pos[u] += outward
                    else:
                        raw_pos[u] += push
                        raw_pos[guard] -= push
                    boxes[u] = self._estimate_footprint(u, raw_pos[u], raw_pos[center])
                    if guard != center:
                        boxes[guard] = self._estimate_footprint(guard, raw_pos[guard], raw_pos[center])

            for u in non_center:
                # 轻柔拉回理想辐射角，保持整体圆形对称感
                raw_pos[u] += (anchors[u] - raw_pos[u]) * 0.06
            if not moved_any:
                break

        self.positions = raw_pos
        self._normalize_scene_bounds()

    def _label_side(self, key: str, pos: QPointF, center_pos: QPointF) -> str:
        if key == self.center:
            return "bottom"
        delta = pos - center_pos
        dist = math.hypot(delta.x(), delta.y())
        if dist < 1e-3:
            return "right"
        cos_a = delta.x() / dist
        sin_a = delta.y() / dist
        if abs(cos_a) < 0.24:
            return "top" if sin_a < 0 else "bottom"
        return "right" if cos_a > 0 else "left"

    def _estimate_footprint(self, key: str, pos: QPointF, center_pos: QPointF) -> QRectF:
        side = self._label_side(key, pos, center_pos)
        card_w = 228.0 if key == self.center else 196.0
        card_h = 62.0 if self.show_names else 44.0
        pad_x, pad_y = 14.0, 10.0
        if side == "bottom":
            rect = QRectF(pos.x() - card_w * 0.5, pos.y() - 20.0, card_w, card_h + 36.0)
        elif side == "top":
            rect = QRectF(pos.x() - card_w * 0.5, pos.y() - card_h - 18.0, card_w, card_h + 36.0)
        elif side == "left":
            rect = QRectF(pos.x() - card_w - 22.0, pos.y() - card_h * 0.5, card_w + 38.0, card_h)
        else:
            rect = QRectF(pos.x() - 16.0, pos.y() - card_h * 0.5, card_w + 38.0, card_h)
        return rect.adjusted(-pad_x, -pad_y, pad_x, pad_y)

    def _normalize_scene_bounds(self, *, preserve_origin: bool = False):
        if not self.positions:
            return
        center_pos = self.positions.get(self.center, next(iter(self.positions.values())))
        bounds = QRectF()
        for key, pos in self.positions.items():
            foot = self._estimate_footprint(key, pos, center_pos)
            bounds = foot if bounds.isEmpty() else bounds.united(foot)
        margin = 54.0
        if preserve_origin and bounds.left() >= 8.0 and bounds.top() >= 8.0:
            self.scene_w = max(860.0, bounds.right() + margin)
            self.scene_h = max(640.0, bounds.bottom() + margin)
            return
        bounds = bounds.adjusted(-margin, -margin, margin, margin)
        shift = QPointF(-bounds.left(), -bounds.top())
        for key in self.positions:
            self.positions[key] += shift
        self.scene_w = max(860.0, bounds.width())
        self.scene_h = max(640.0, bounds.height())

    def export_positions(self) -> dict[str, list[float]]:
        return {k: [round(pt.x(), 2), round(pt.y(), 2)] for k, pt in self.positions.items()}

    def fit(self):
        self.zoom = 1.0
        self.pan = QPointF()
        self.zoomed.emit(100)
        self.update()

    def scale_by(self, factor, pivot=None):
        pivot = pivot or QPointF(self.rect().center())
        old = self.zoom
        self.zoom = max(0.32, min(4.2, old * factor))
        center = QPointF(self.width() / 2, self.height() / 2)
        self.pan = pivot - center - (pivot - center - self.pan) * (self.zoom / old)
        self.zoomed.emit(round(self.zoom * 100))
        self.update()

    def wheelEvent(self, event):
        self.scale_by(1.16 ** (event.angleDelta().y() / 120), event.position())
        event.accept()

    def pick(self, position):
        pt = self.transform.inverted()[0].map(position)
        # 倒序拾取，确保绘制在最上层的悬停/核心节点优先响应点击与拖拽
        for key in reversed(list(self.limits.keys())):
            if self.limits[key].contains(pt):
                return (key,)
        for key in reversed(list(self.links.keys())):
            if self.links[key].contains(pt):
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
        was_moved = self.moved
        target = self.mouse_target
        self.press = None
        self.unsetCursor()
        if not was_moved:
            if len(target) == 1:
                self.nodeClicked.emit(*target)
            elif target:
                self.edgeClicked.emit(*target)
        elif len(target) == 1:
            self.positionsEdited.emit()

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
                scale = max(1e-4, self.transform.m11())
                self.positions[key] += offset / scale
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
                paper = self.papers[target[0]]
                status = paper.content_label
                tip = f"{paper.title}\n{status} · 单击查看详情，拖拽调整位置，双击聚焦"
            elif target:
                edge = next((e for e in self.edges if (e.source, e.target) == target), None)
                if edge:
                    verb = "被" if edge.located else "待核对 · 可能被"
                    tip = f"{self.papers[target[0]].title}\n{verb} {self.papers[target[1]].title} 引用"
                    if all(self.papers[k].has_fulltext for k in target) and (row := headline(edge)):
                        status = "（推断）" if row["inferred"] else ""
                        tip += f"\n{row['kind']}{status} · {row['text'][:120]}"
            self.setToolTip(tip)
            self.update()

    def leaveEvent(self, event):
        self.hover = ()
        self.press = None
        self.update()

    def _spotlight_context(self) -> tuple[str, set[str], set[tuple[str, str]]]:
        """悬停或选中节点时计算聚光灯邻域，突出直接关联的引用路径并柔化无关背景。"""
        focus_node = ""
        if len(self.hover) == 1 and self.hover[0] in self.papers:
            focus_node = self.hover[0]
        elif len(self.selected) == 1 and self.selected[0] in self.papers:
            focus_node = self.selected[0]
        if not focus_node:
            return "", set(), set()
        neighbors = {focus_node}
        incident_edges: set[tuple[str, str]] = set()
        for e in self.edges:
            if focus_node in (e.source, e.target):
                neighbors.add(e.source)
                neighbors.add(e.target)
                incident_edges.add((e.source, e.target))
        return focus_node, neighbors, incident_edges

    def _build_node_visual(self, key: str, center_pos: QPointF) -> _NodeVisual:
        paper = self.papers[key]
        pos = self.positions[key]
        main = key == self.center
        hovered = self.hover == (key,)
        selected = key in self.selected
        emphasized = main or hovered or selected
        r = self.radii[key]

        side = self._label_side(key, pos, center_pos)
        if self.overview:
            max_w = float(self.preset.widths.get(key, 210 if main else 178))
        else:
            max_w = 232.0 if main else (218.0 if hovered or selected else 184.0)

        title_text = self.preset.aliases.get(key, paper.title)
        title_font = font(16 if main else 14, True)
        title_metrics = QFontMetricsF(title_font)
        max_lines = 3 if (main or hovered or selected) else 2
        lines = _wrap_title(title_text, title_metrics, max_w, max_lines)

        meta_font = font(12)
        meta_metrics = QFontMetricsF(meta_font)
        raw_byline = authors(paper)
        badge = "核心" if main else ("全文" if paper.has_fulltext else paper.content_label)
        badge_w = (QFontMetricsF(font(11, True)).horizontalAdvance(badge) + 14.0) if badge else 0.0
        byline_budget = max(70.0, max_w - (badge_w + 8.0 if badge and self.show_names else 0.0))
        byline = meta_metrics.elidedText(raw_byline, Qt.TextElideMode.ElideRight, int(byline_budget))

        line_h = 19.0 if main else 17.5
        content_w = max(title_metrics.horizontalAdvance(line) for line in lines)
        if self.show_names:
            meta_row_w = meta_metrics.horizontalAdvance(byline) + (badge_w + 8.0 if badge else 0.0)
            content_w = max(content_w, meta_row_w)
        elif badge:
            content_w = max(content_w, badge_w)

        pad_x = 12.0 if emphasized else 10.0
        pad_y = 8.5 if emphasized else 7.0
        card_w = content_w + pad_x * 2
        card_h = len(lines) * line_h + (19.0 if self.show_names else 0.0) + pad_y * 2 - 2.0
        gap = 11.0 if main else 9.0

        if side == "bottom":
            card_x = pos.x() - card_w * 0.5
            card_y = pos.y() + r + gap
            stem_a = QPointF(pos.x(), pos.y() + r + 1.5)
            stem_b = QPointF(pos.x(), card_y)
        elif side == "top":
            card_x = pos.x() - card_w * 0.5
            card_y = pos.y() - r - gap - card_h
            stem_a = QPointF(pos.x(), pos.y() - r - 1.5)
            stem_b = QPointF(pos.x(), card_y + card_h)
        elif side == "left":
            card_x = pos.x() - r - gap - card_w
            card_y = pos.y() - card_h * 0.5
            stem_a = QPointF(pos.x() - r - 1.5, pos.y())
            stem_b = QPointF(card_x + card_w, pos.y())
        else:
            card_x = pos.x() + r + gap
            card_y = pos.y() - card_h * 0.5
            stem_a = QPointF(pos.x() + r + 1.5, pos.y())
            stem_b = QPointF(card_x, pos.y())

        card = QRectF(card_x, card_y, card_w, card_h)
        hit = QPainterPath()
        hit.addEllipse(pos, r + 7.0, r + 7.0)
        card_path = QPainterPath()
        card_path.addRoundedRect(card.adjusted(-3.0, -3.0, 3.0, 3.0), 10.0, 10.0)
        hit = hit.united(card_path)
        return _NodeVisual(pos, r, side, card, lines, byline, badge, stem_a, stem_b, hit)

    def paintEvent(self, event):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(PAPER))
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        pitch = 24
        p.setPen(QPen(QColor("#E1E7E4"), 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawPoints(
            [
                QPointF(x, y)
                for x in range(int(self.pan.x()) % pitch, self.width(), pitch)
                for y in range(int(self.pan.y()) % pitch, self.height(), pitch)
            ]
        )
        self.limits.clear()
        self.links.clear()
        self._visuals.clear()
        if not self.papers:
            p.setFont(font(16))
            p.setPen(QColor(GRAY))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self.empty_message)
            p.end()
            return

        fit_scale = min(self.width() / self.scene_w, self.height() / self.scene_h)
        t = QTransform()
        t.translate(self.width() / 2 + self.pan.x(), self.height() / 2 + self.pan.y())
        t.scale(fit_scale * self.zoom, fit_scale * self.zoom)
        t.translate(-self.scene_w / 2, -self.scene_h / 2)
        self.transform = t
        p.setTransform(t)
        if self.years:
            p.setFont(font(18, True))
            for year, x in self.years.items():
                p.setPen(QColor(GREEN))
                p.drawText(QRectF(x - 100, 18, 200, 36), Qt.AlignmentFlag.AlignCenter, year)
                p.setPen(QPen(QColor("#DCEBE6"), 1.0, Qt.PenStyle.DashLine))
                p.drawLine(QPointF(x, 64), QPointF(x, self.scene_h - 20))

        center_pos = self.positions.get(self.center, next(iter(self.positions.values())))
        if not self.overview and len(self.papers) >= 3 and self.ring_radii:
            ring_pen = QPen(QColor(0, 124, 107, 22), 1.1, Qt.PenStyle.DashLine)
            ring_pen.setDashPattern([4, 6])
            p.setPen(ring_pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            for rx, ry in self.ring_radii:
                p.drawEllipse(center_pos, rx, ry)

        self.radii = {}
        for key in self.papers:
            main = key == self.center
            hovered = self.hover == (key,)
            selected = key in self.selected
            base_r = 16.5 if main else (11.5 if selected else 9.5)
            self.radii[key] = base_r + (2.0 if hovered else 0.0)

        for key in self.papers:
            self._visuals[key] = self._build_node_visual(key, center_pos)

        focus_node, spotlight_nodes, spotlight_edges = self._spotlight_context()

        def edge_layer(e):
            pair = (e.source, e.target)
            if pair == self.selected or pair == self.hover:
                return 3
            if pair in spotlight_edges:
                return 2
            return 1 if e.located else 0

        for edge in sorted(self.edges, key=edge_layer):
            self.draw_link(p, edge, center_pos, focus_node, spotlight_edges)

        def node_layer(k):
            if self.hover == (k,):
                return 4
            if k in self.selected:
                return 3
            if k == self.center:
                return 2
            return 1 if (not focus_node or k in spotlight_nodes) else 0

        for key in sorted(self.papers, key=node_layer):
            self.draw_paper(p, key, focus_node, spotlight_nodes)
        p.end()

    def draw_link(self, p, edge, center_pos: QPointF, focus_node: str, spotlight_edges: set):
        key = (edge.source, edge.target)
        a, b = self.positions[edge.source], self.positions[edge.target]
        delta = b - a
        dist = math.hypot(delta.x(), delta.y())
        if dist < 28:
            return

        selected = self.selected == key
        hovered = self.hover == key
        active = selected or hovered
        highlighted = active or key in spotlight_edges
        dimmed = bool(focus_node) and not highlighted and len(self.hover) == 1

        if active:
            color = QColor(GREEN)
            width = 3.1
        elif highlighted:
            color = QColor("#158574" if edge.located else "#5D8F87")
            width = 2.2
        else:
            color = QColor("#5C8690" if edge.located else "#8BA3AC")
            if dimmed:
                color.setAlpha(85)
            else:
                color.setAlpha(220 if edge.located else 185)
            width = 1.75 if edge.located else 1.45

        if edge.located and not active and any(row["claims"] for row in edge.items):
            colors = {"沿用": "#087D68", "改动": "#2264A6", "对比": "#7751A3", "背景": "#758390"}
            kinds = {c["relation"] for item in edge.items for c in item["claims"]}
            color = QColor(next((colors[k] for k in ("改动", "沿用", "对比", "背景") if k in kinds), GREEN))
            color.setAlpha(80 if dimmed else 255)
            width = 3.0
        if edge.review_reason:
            color = QColor("#B96014")
        if self.route:
            if key in self.route:
                width = 4.5
                color = QColor("#00796B")
            elif not active:
                color.setAlpha(48)
        if self.overview and key in self.preset.bends:
            x1, y1, x2, y2 = self.preset.bends[key]
            c1, c2 = a + QPointF(x1, y1), b + QPointF(x2, y2)
        elif edge.source == self.center or edge.target == self.center:
            # 中心下方有核心论文标题胶囊：连接下半区节点时先从核心圆章左右肩部水平舒展，绝不穿过中心标题卡
            other = b if edge.source == self.center else a
            from_center = other - center_pos
            if from_center.y() > -12.0:
                sign_x = 1.0 if from_center.x() >= 0 else -1.0
                wing_x = sign_x * max(142.0, abs(from_center.x()) * 0.52)
                shoulder = center_pos + QPointF(wing_x, min(-6.0, from_center.y() * 0.08))
                approach = other - QPointF(from_center.x() * 0.28, from_center.y() * 0.36)
                c1, c2 = (shoulder, approach) if edge.source == self.center else (approach, shoulder)
            else:
                reverse_exists = any(e.source == edge.target and e.target == edge.source for e in self.edges)
                perp = QPointF(-delta.y() / dist, delta.x() / dist)
                arch = dist * (0.13 if reverse_exists else 0.055)
                if not reverse_exists and delta.x() < 0:
                    arch = -arch
                c1 = a + delta * 0.34 + perp * arch
                c2 = a + delta * 0.68 + perp * arch
        else:
            # 非中心节点之间的连线沿背离中心方向外拱，并主动绕开起止节点向外展开的标题胶囊
            mid = (a + b) * 0.5
            away = mid - center_pos
            away_len = math.hypot(away.x(), away.y())
            perp = QPointF(-delta.y() / dist, delta.x() / dist)
            if away_len > 12.0:
                out_dir = away / away_len
                if perp.x() * out_dir.x() + perp.y() * out_dir.y() < 0:
                    perp = -perp
            bow = min(135.0, max(36.0, dist * 0.22))
            for endpoint_key in (edge.source, edge.target):
                card = self._visuals[endpoint_key].card
                sample = a + delta * (0.28 if endpoint_key == edge.source else 0.72)
                if card.adjusted(-8, -8, 8, 8).contains(sample):
                    escape_sign = -1.0 if sample.y() <= card.center().y() else 1.0
                    perp = QPointF(0.0, escape_sign)
                    bow = max(bow, card.height() * 0.95 + 24.0)
            to_center = center_pos - a
            proj = max(0.0, min(dist, (to_center.x() * delta.x() + to_center.y() * delta.y()) / dist))
            closest = a + (delta / dist) * proj
            clearance = math.hypot(closest.x() - center_pos.x(), closest.y() - center_pos.y())
            if clearance < 98.0:
                bow = max(bow, 122.0 - clearance * 0.5)
            c1 = a + delta * 0.32 + perp * bow
            c2 = a + delta * 0.68 + perp * bow

        start_dir = _unit(c1 - a)
        end_dir = _unit(b - c2)
        start = a + start_dir * (self.radii[edge.source] + 3.5)
        end = b - end_dir * (self.radii[edge.target] + 4.5)
        arrow_len = 12.5 if (active or highlighted) else 9.5
        arrow_half = 5.4 if (active or highlighted) else 4.1
        base = end - end_dir * arrow_len
        normal = QPointF(-end_dir.y(), end_dir.x()) * arrow_half

        path = QPainterPath(start)
        path.cubicTo(c1, c2, base + end_dir * 2.0)

        pen = QPen(color, width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        if not edge.located:
            pen.setStyle(Qt.PenStyle.CustomDashLine)
            pen.setDashPattern([4.5, 4.0])
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(path)

        # 燕尾式精细箭头，指向引用方论文 B
        notch = end - end_dir * (arrow_len * 0.76)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(color)
        p.drawPolygon(QPolygonF([end, base + normal, notch, base - normal]))

        stroker = QPainterPathStroker()
        stroker.setWidth(20)
        area = stroker.createStroke(path)
        if active:
            center_pt = path.pointAtPercent(0.5)
            name = relation(edge)
            scale = max(1.0, min(3.0, 1.0 / self.transform.m11()))
            p.setFont(font(round(13 * scale), True))
            tag_w = p.fontMetrics().horizontalAdvance(name) + 18 * scale
            tag = QRectF(center_pt.x() - tag_w / 2, center_pt.y() - 12 * scale, tag_w, 24 * scale)
            p.setPen(QPen(QColor(GREEN), 1.2))
            p.setBrush(QColor("#FFFFFF"))
            p.drawRoundedRect(tag, 7, 7)
            p.setPen(QColor("#0F5A4E"))
            p.drawText(tag, Qt.AlignmentFlag.AlignCenter, name)
            tag_area = QPainterPath()
            tag_area.addRoundedRect(tag, 7, 7)
            area = area.united(tag_area)
        self.links[key] = area

    def draw_paper(self, p, key: str, focus_node: str, spotlight_nodes: set[str]):
        paper = self.papers[key]
        vis = self._visuals[key]
        pos, r, card = vis.pos, vis.radius, vis.card
        main = key == self.center
        hovered = self.hover == (key,)
        selected = key in self.selected
        active = main or hovered or selected
        in_spot = not focus_node or key in spotlight_nodes
        dimmed = bool(focus_node) and not in_spot and len(self.hover) == 1
        has_fulltext = paper.has_fulltext

        self.limits[key] = vis.hit_area
        alpha_scale = 0.56 if dimmed else 1.0

        def tone(hex_color: str, alpha: int = 255) -> QColor:
            c = QColor(hex_color)
            c.setAlpha(round(alpha * alpha_scale))
            return c

        # 1. 连接圆点与标题胶囊的微连杆，建立“点与名字一体”的视觉锚定
        stem_color = tone(GREEN if (hovered or selected or main) else "#B7C9C5", 210)
        p.setPen(QPen(stem_color, 1.5 if active else 1.1, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawLine(vis.stem_a, vis.stem_b)

        # 2. 节点圆章（核心节点双环光晕；已导入全文为实心翠绿/深青；仅题录为空心环便于一眼区分）
        p.setPen(Qt.PenStyle.NoPen)
        if main or hovered or selected:
            p.setBrush(tone(GREEN, 26 if not hovered else 38))
            p.drawEllipse(pos, r + 11.0, r + 11.0)
            p.setBrush(tone(GREEN, 46 if not hovered else 64))
            p.drawEllipse(pos, r + 5.5, r + 5.5)

        if main:
            p.setPen(QPen(tone("#FFFFFF"), 2.4))
            p.setBrush(tone(GREEN))
            p.drawEllipse(pos, r, r)
            p.setPen(QPen(tone("#A7E4D8"), 1.3))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(pos, max(3.0, r - 4.8), max(3.0, r - 4.8))
        elif has_fulltext:
            fill = GREEN if (hovered or selected) else ("#2A8C7D" if in_spot and focus_node else "#4E7D86")
            p.setPen(QPen(tone("#FFFFFF"), 2.0))
            p.setBrush(tone(fill))
            p.drawEllipse(pos, r, r)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(tone("#FFFFFF", 210))
            p.drawEllipse(pos, 2.5, 2.5)
        else:
            ring_col = GREEN if (hovered or selected) else "#7A99A4"
            p.setPen(QPen(tone(ring_col), 2.3 if (hovered or selected) else 1.9))
            p.setBrush(tone("#FFFFFF"))
            p.drawEllipse(pos, r, r)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(tone(ring_col, 190))
            p.drawEllipse(pos, 2.6, 2.6)

        # 3. 悬浮磨砂标题胶囊（悬停或选中时浮起阴影与翠绿描边）
        if hovered or selected or main:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(tone("#142329", 18 if hovered else 12))
            p.drawRoundedRect(card.translated(0, 2.4), 9.0, 9.0)

        if hovered:
            bg = tone("#F3FBF8", 252)
            border = QPen(tone(GREEN), 1.55)
        elif selected or main:
            bg = tone("#FFFFFF", 248)
            border = QPen(tone(GREEN if selected else "#7ABCB0"), 1.35)
        else:
            bg = tone("#FFFFFF", 238)
            border = QPen(tone("#CFDAD7", 230), 1.1)

        p.setPen(border)
        p.setBrush(bg)
        p.drawRoundedRect(card, 8.5, 8.5)

        # 4. 胶囊内部标题排版与状态徽标
        pad_x = 12.0 if active else 10.0
        pad_y = 8.5 if active else 7.0
        line_h = 19.0 if main else 17.5
        title_font = font(16 if main else 14, True)
        p.setFont(title_font)
        p.setPen(tone("#0B5347" if hovered else INK))
        text_left = card.left() + pad_x
        text_width = card.width() - pad_x * 2
        align = (
            Qt.AlignmentFlag.AlignHCenter
            if vis.side in ("top", "bottom") and len(vis.lines) == 1
            else Qt.AlignmentFlag.AlignLeft
        )
        for idx, text_line in enumerate(vis.lines):
            line_rect = QRectF(text_left, card.top() + pad_y + idx * line_h - 1.0, text_width, line_h + 2.0)
            p.drawText(line_rect, int(align | Qt.AlignmentFlag.AlignVCenter), text_line)

        if self.show_names:
            meta_top = card.top() + pad_y + len(vis.lines) * line_h + 1.5
            cur_x = text_left
            if vis.badge:
                badge_font = font(11, True)
                p.setFont(badge_font)
                bw = QFontMetricsF(badge_font).horizontalAdvance(vis.badge) + 11.0
                badge_rect = QRectF(cur_x, meta_top + 1.0, bw, 15.5)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(tone(GREEN if main else MINT))
                p.drawRoundedRect(badge_rect, 4.0, 4.0)
                p.setPen(tone("#FFFFFF" if main else "#0A6659"))
                p.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, vis.badge)
                cur_x += bw + 6.0
            p.setFont(font(12))
            p.setPen(tone(GRAY))
            byline_rect = QRectF(cur_x, meta_top, card.right() - pad_x - cur_x, 17.0)
            p.drawText(
                byline_rect, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), vis.byline
            )
