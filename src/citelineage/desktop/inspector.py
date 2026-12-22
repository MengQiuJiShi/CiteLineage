"""Right-hand reading pane for an individual paper or a single citation."""

import re
from collections import Counter
from difflib import SequenceMatcher

from PySide6.QtCore import QPointF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QTextCharFormat, QTextLayout, QTextOption
from PySide6.QtWidgets import QScrollArea, QSizePolicy, QVBoxLayout, QWidget

from ..fulltext import mentions_paper
from ..lineage import QUESTIONS, candidate, headline
from .graph import authors, relation
from .style import GRAY, GREEN, INK, MINT, box, button, font, icon, label, line


def summarize_edges(edges):
    """Count each work once per role. Never include claims pending review."""
    roles = Counter()
    located = supported = 0
    for edge in edges:
        if not edge.located:
            continue
        located += len(edge.items)
        kinds = dict.fromkeys(c["relation"] for row in edge.items for c in row["claims"])
        if kinds:
            supported += 1
            roles.update(kinds.keys())
    text = f"正文定位 {located} 处 · {supported}/{len(edges)} 篇有可核验论断"
    if roles:
        text += "\n按论文统计（可重叠）  " + "  ".join(f"{name} {n}" for name, n in roles.most_common())
    return text


def common_phrase(quotes):
    """Prefer a short shared English phrase for highlighting the textual correspondence."""
    left, right = [], []
    for ref in quotes:
        words = re.findall("[A-Za-z0-9-]+", ref["quote"].lower())
        (left if ref["id"].startswith("A:") else right).append(words)
    best = []
    for a in left:
        for b in right:
            match = SequenceMatcher(None, a, b, autojunk=False).find_longest_match()
            words = a[match.a : match.a + match.size]
            if len(words) > len(best) and len(" ".join(words)) > 9:
                best = words[:5]
    return " ".join(best) if len(best) > 1 else ""


class Quote(QWidget):
    """Typeset an excerpt, with selection handled in the full-text reader."""

    def __init__(self, text, highlight):
        super().__init__()
        self.content = text
        self.highlight = str(highlight or "")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def highlight_range(self):
        if not self.highlight.isdecimal():
            return self.content.lower().find(self.highlight.lower()), len(self.highlight)
        # 高亮引用编号时先定位整组标记，避免选中年份里的同一数字。
        for group in re.finditer(r"\[[\d,\s–—-]+\]|\([\d,\s–—-]+\)", self.content):
            if mentions_paper(group.group(), (self.highlight, False)):
                digit = re.search(rf"\b{self.highlight}\b", group.group())
                if digit:
                    return group.start() + digit.start(), len(self.highlight)
                return group.start(), len(group.group())
        return -1, 0

    def typeset(self):
        layout = QTextLayout(self.content, font(16, family="Georgia"))
        option = QTextOption()
        option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        layout.setTextOption(option)
        if self.highlight:
            start, size = self.highlight_range()
            if start >= 0:
                mark = QTextLayout.FormatRange()
                mark.start = len(self.content[:start].encode("utf-16-le")) // 2
                mark.length = len(self.content[start : start + size].encode("utf-16-le")) // 2
                mark.format = QTextCharFormat()
                mark.format.setBackground(QColor("#FFE6A1"))
                layout.setFormats([mark])
        layout.beginLayout()
        y = 0
        while True:
            row = layout.createLine()
            if not row.isValid():
                break
            row.setLineWidth(max(60, self.width() - 19))
            row.setPosition(QPointF(15, y))
            y += row.height() + 4
        layout.endLayout()
        self.layout_text = layout
        self.setFixedHeight(int(y) + 1)

    def resizeEvent(self, event):
        self.typeset()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(0, 1, 3, self.height() - 4, QColor(GREEN))
        painter.setPen(QColor(INK))
        self.layout_text.draw(painter, QPointF())
        painter.end()


def heading(text, symbol=None):
    head, layout = box(gap=8)
    if symbol:
        mark = label("")
        mark.setPixmap(icon(symbol, INK, 20).pixmap(QSize(20, 20)))
        layout.addWidget(mark)
    layout.addWidget(label(text, 17, True))
    layout.addStretch()
    return head


def tag(text):
    chip = label(text, 13, True)
    chip.setStyleSheet(
        f"background:{MINT}; color:#016659; font-weight:600; font-size:13px; border-radius:5px; padding:3px 8px;"
    )
    return chip


class Inspector(QWidget):
    lineage = Signal(str, str)
    dismissed = Signal()
    select = Signal(tuple)
    openReading = Signal(object, object, object)
    runAnalysis = Signal(object)
    bookmark = Signal(str)
    focusPaper = Signal(str)
    importFile = Signal()
    discover = Signal(str, str)
    downloadPaper = Signal(str)
    promoteReference = Signal(str, int)
    batchAnalyze = Signal(str)
    downstream_enabled = False
    discovery_enabled = False
    download_enabled = False

    def __init__(self):
        super().__init__()
        self.setObjectName("inspector")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(1, 0, 0, 0)
        outer.setSpacing(0)
        head, bar = box(margins=(21, 0, 14, 0), gap=5)
        head.setFixedHeight(60)
        self.title = label("引用分析", 19, True)
        bar.addWidget(self.title)
        bar.addStretch()
        self.expand = button(symbol="split", tip="查看原文", size=20)
        self.close_btn = button(symbol="close", tip="收起详情", size=18)
        self.close_btn.clicked.connect(self.dismissed)
        self.expand.clicked.connect(self.read)
        bar.addWidget(self.expand)
        bar.addWidget(self.close_btn)
        outer.addWidget(head)
        outer.addWidget(line())
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        outer.addWidget(self.scroll, 1)
        foot, footer = box(True, 8, (21, 13, 21, 17))
        self.read_btn = button("  并排查看原文", "book", style="outline", size=20, color=GREEN)
        self.read_btn.setMinimumHeight(42)
        self.read_btn.clicked.connect(self.read)
        self.run_btn = button("分析引用关系", style="primary")
        self.run_btn.setMinimumHeight(39)
        self.run_btn.clicked.connect(self.run)
        footer.addWidget(self.run_btn)
        footer.addWidget(self.read_btn)
        outer.addWidget(line())
        outer.addWidget(foot)
        self.edge = self.paper = self.item = None
        self.busy = False

    def new_body(self):
        self.body, self.rows = box(True, 0, (21, 18, 21, 18))
        self.body.setObjectName("inspectorBody")
        self.body.setStyleSheet("#inspectorBody { background:white; }")
        self.scroll.setWidget(self.body)
        self.scroll.verticalScrollBar().setValue(0)

    def add(self, widget, after=0):
        self.rows.addWidget(widget)
        if after:
            self.rows.addSpacing(after)

    def read(self):
        if self.edge:
            self.openReading.emit(self.source, self.target, self.item)
        elif self.paper:
            self.openReading.emit(self.paper, None, None)

    def run(self):
        if self.edge:
            self.runAnalysis.emit(self.edge)
        elif self.paper:
            self.focusPaper.emit(self.paper.id)

    def lineage_button(self, target, source=""):
        view = button("查看技术脉络与证据", style="outline", color=GREEN)
        view.clicked.connect(lambda: self.lineage.emit(target, source))
        self.add(view, 14)

    def show_edge(self, library, edge, index=0):
        self.paper = None
        self.edge = edge
        self.source = library.papers[edge.source]
        self.target = library.papers[edge.target]
        self.history_store = library.db
        if not edge.located:
            self.show_pending()
            return
        self.item = edge.items[index]
        self.title.setText("引用分析")
        self.new_body()
        row, bar = box(gap=4)
        kind = "证据不足" if self.item.get("reason") else "直接引用"
        if self.item["claims"]:
            kind = " · ".join(
                dict.fromkeys(
                    {"背景": "背景引用", "改动": "方法改动", "沿用": "方法沿用", "对比": "结果对比"}.get(
                        c["relation"], c["relation"]
                    )
                    for c in self.item["claims"]
                )
            )
        bar.addWidget(tag(kind))
        bar.addStretch()
        if len(edge.items) > 1:
            prev = button(symbol="back", tip="上一处引用", size=14)
            nxt = button(symbol="forward", tip="下一处引用", size=14)
            prev.setFixedSize(26, 26)
            nxt.setFixedSize(26, 26)
            bar.addWidget(prev)
            bar.addWidget(label(f"第 {index + 1} / {len(edge.items)} 处", 13, color=GRAY))
            bar.addWidget(nxt)
            prev.clicked.connect(lambda: self.show_edge(library, edge, (index - 1) % len(edge.items)))
            nxt.clicked.connect(lambda: self.show_edge(library, edge, (index + 1) % len(edge.items)))
        self.add(row, 10)

        def paper_title(role, title):
            row, inner = box(gap=9)
            marker = tag(role)
            marker.setFixedSize(24, 24)
            marker.setAlignment(Qt.AlignmentFlag.AlignCenter)
            marker.setStyleSheet(f"color:{GREEN}; background:{MINT}; font-weight:600; border-radius:6px;")
            inner.addWidget(marker, 0, Qt.AlignmentFlag.AlignTop)
            inner.addWidget(label(title, 18, True, wrap=True), 1)
            return row

        self.add(paper_title("A", self.source.title), 4)
        arrow, flow = box(gap=12, margins=(3, 0, 0, 0))
        pic = label("")
        pic.setPixmap(icon("flow", GREEN, 18).pixmap(QSize(18, 18)))
        flow.addWidget(pic)
        flow.addWidget(label("B 引用了 A", 13, True, GREEN))
        flow.addStretch()
        self.add(arrow, 4)
        self.add(paper_title("B", self.target.title), 8)
        self.add(
            label(f"A · {self.source.content_label}    B · {self.target.content_label}", 14, True, GREEN), 12
        )
        available = self.source.has_fulltext and self.target.has_fulltext
        row = headline(edge) if available else None
        if row:
            title = QUESTIONS[row["kind"]] + ("  ·  推断" if row["inferred"] else "")
            self.add(label(title, 15, True, GREEN, True), 5)
            self.add(label(row["text"], 15, wrap=True), 10)
        if edge.synthesis_note:
            self.add(label(edge.synthesis_note, 14, color=GRAY, wrap=True), 8)
        self.lineage_button(edge.target, edge.source)
        self.expand.setToolTip("查看引用材料")
        if self.item["claims"] and not (self.source.has_fulltext and self.target.has_fulltext):
            self.add(label("历史结果缺少正文支持，请补齐正文后重新分析。", wrap=True), 12)
        self.add(line(), 18)
        if self.item["claims"]:
            for claim in self.item["claims"]:
                self.render_claim(claim)
        else:
            p = self.item["paragraph"]
            self.add(heading("引用原文", "book"), 12)
            self.add(label(p["section"], 14, True, GRAY, True), 7)
            self.add(Quote(p["text"], p.get("citation_marker", "")), 14)
            match = candidate(self.source, self.item) if available else None
            if match:
                self.add(label("A 的候选段落  ·  仅按用词匹配，待核实", 14, True, GREEN, True), 6)
                self.add(
                    label(match["quote"][:220] + ("…" if len(match["quote"]) > 220 else ""), 14, wrap=True), 8
                )
                preview = button("并排查看候选段落与引文", style="outline")
                sample = {**self.item, "claims": [{"evidence": [match]}], "candidate": True}
                preview.clicked.connect(lambda: self.openReading.emit(self.source, self.target, sample))
                self.add(preview, 12)
            if not self.source.has_fulltext:
                self.add(
                    label(
                        "请下载或导入被引论文正文。仅有摘要或题录时无法分析引用关系。",
                        14,
                        color=GRAY,
                        wrap=True,
                    ),
                    12,
                )
                if self.download_enabled:
                    dl = button("  在线下载被引论文", "download", style="primary", color="white")
                    dl.setEnabled(not self.busy)
                    dl.clicked.connect(lambda: self.downloadPaper.emit(self.source.id))
                    self.add(dl, 8)
                upload = button("  导入被引论文", "plus", style="outline", color=GREEN)
                upload.clicked.connect(self.importFile)
                self.add(upload, 10)
        if self.item.get("reason"):
            self.add(label(self.item["reason"], color=GRAY, wrap=True), 10)
        available = self.source.has_fulltext and self.target.has_fulltext
        if available and self.item["claims"]:
            again = button("重新分析或仅综合已有证据", style="link")
            again.clicked.connect(self.run)
            self.add(again)
        self.history_button()
        self.rows.addStretch()
        self.read_btn.setText(
            "  并排查看原文"
            if available
            else ("  查看摘要与引文" if self.source.paragraphs else "  查看引用上下文")
        )
        self.read_btn.setEnabled(True)
        self.expand.setEnabled(True)
        self.run_btn.setVisible(available and not self.item["claims"])
        self.run_btn.setText("分析引用关系")
        self.run_btn.setEnabled(not self.busy)

    def history_button(self):
        entries = self.history_store.previous_analyses(self.edge.source, self.edge.target)
        if not entries:
            return
        history = button(f"查看历史分析（{len(entries)}）", style="link")
        text = ["以下历史记录可能与当前原文不符，不用于技术路线。"]
        for date, cards, rows, note in entries:
            text.append(date + " UTC")
            text.extend(r["text"] for r in rows)
            if note:
                text.append(note)
            for item in cards:
                for claim in item["claims"]:
                    text.append(claim["statement"])
                    text.extend(f"{ev['id']}  {ev['quote']}" for ev in claim.get("evidence", []))
                if item.get("reason"):
                    text.append(item["reason"])
        details = label("\n\n".join(text), 14, color=GRAY, wrap=True)
        details.hide()
        history.setCheckable(True)
        history.toggled.connect(details.setVisible)
        self.add(history, 6)
        self.add(details, 10)

    def show_pending(self):
        """题录提示的方向尚无原文支持。禁止把空段落交给模型。"""
        self.item = None
        self.title.setText("待核对的引用")
        self.new_body()
        self.add(heading("A  ·  被引方"), 6)
        self.add(label(self.source.title, 17, True, wrap=True), 18)
        self.add(heading("B  ·  引用方"), 6)
        self.add(label(self.target.title, 17, True, wrap=True), 18)
        self.add(line(), 16)
        self.add(
            label(
                self.edge.review_reason
                or "这条虚线来自检索结果。尚未在 B 的正文中定位到对应引文，暂时无法分析。请补充 PDF 或核对参考文献。",
                15,
                wrap=True,
            ),
            16,
        )
        if self.download_enabled:
            if not self.target.has_fulltext:
                dl_b = button("  在线下载引用方 (B) 全文", "download", style="primary", color="white")
                dl_b.setEnabled(not self.busy)
                dl_b.clicked.connect(lambda: self.downloadPaper.emit(self.target.id))
                self.add(dl_b, 8)
            if not self.source.has_fulltext:
                dl_a = button("  在线下载被引方 (A) 全文", "download", style="outline", color=GREEN)
                dl_a.setEnabled(not self.busy)
                dl_a.clicked.connect(lambda: self.downloadPaper.emit(self.source.id))
                self.add(dl_a, 8)
        upload = button("导入 PDF", "plus", style="outline", color=GREEN)
        upload.clicked.connect(self.importFile)
        self.add(upload)
        self.history_button()
        self.rows.addStretch()
        self.run_btn.hide()
        self.read_btn.setText("  并排查看原文")
        available = self.source.has_fulltext and self.target.has_fulltext
        self.read_btn.setEnabled(available)
        self.expand.setEnabled(available)

    def render_claim(self, claim):
        self.add(heading("被引论文提供了什么？"), 9)
        statement = claim["statement"]
        first, _, rest = statement.partition("：" if "：" in statement.partition("。")[0] else "。")
        split = bool(rest.strip()) and len(statement) > 85
        self.add(label(first + "。" if split else statement, 15, wrap=True), 6)
        details = []
        if split:
            details.append(rest.strip())
        if claim.get("basis"):
            details.append(claim["basis"])
        if claim.get("limit"):
            details.append("归因边界  ·  " + claim["limit"])
        if details:
            more = button("查看判断依据", "down", style="link", size=15, color=GREEN)
            detail = label("\n\n".join(details), 14, color=GRAY, wrap=True)
            detail.hide()

            def toggle():
                detail.setVisible(detail.isHidden())
                more.setText("查看判断依据" if detail.isHidden() else "收起判断依据")

            more.clicked.connect(toggle)
            self.add(more, 4)
            self.add(detail, 6)
        self.rows.addSpacing(7)
        self.add(heading("原文依据", "book"), 12)
        quotes = claim["evidence"]
        phrase = common_phrase(quotes)
        # Present both sides of a matching phrase together, leaving all excerpts accessible.
        refs = sorted(
            quotes, key=lambda ref: (ref["id"].startswith("A:"), phrase not in ref["quote"].lower())
        )
        for ref in refs:
            role = "A  被引方" if ref["id"].startswith("A:") else "B  引用方"
            paper = self.source if ref["id"].startswith("A:") else self.target
            matches = [p for p in paper.paragraphs if ref["quote"] in p["text"]]
            position = matches[0] if len(matches) == 1 else ref
            role += " · " + position["id"].partition(":")[2]
            row, bar = box(gap=5)
            bar.addWidget(label(role + "  ·  " + position.get("section", ref["id"]), 13, True, GRAY, True), 1)
            jump = button(symbol="external", tip="在原文中定位此证据", size=16)
            jump.setFixedSize(24, 24)
            jump.clicked.connect(lambda checked, selected=ref: self.read_evidence(selected))
            bar.addWidget(jump)
            self.add(row, 6)
            self.add(Quote(ref["quote"], phrase), 15)
        if claim.get("attribution"):
            self.add(label(claim["attribution"], 13, color=GRAY), 12)

    def read_evidence(self, selected):
        # Put the requested passage first so the native reader opens at that exact quote.
        refs = [selected] + [
            ref for claim in self.item["claims"] for ref in claim["evidence"] if ref != selected
        ]
        self.openReading.emit(self.source, self.target, {**self.item, "claims": [{"evidence": refs}]})

    def show_paper(self, library, paper, favorite):
        self.paper = paper
        self.edge = self.item = None
        self.title.setText("论文详情")
        self.new_body()
        row, bar = box()
        status_tag = paper.content_label
        bar.addWidget(tag(status_tag))
        bar.addStretch()
        star = button("已收藏" if favorite else "收藏", "bookmark", size=16, color=GREEN)
        star.setCheckable(True)
        star.setChecked(favorite)
        star.clicked.connect(lambda: self.bookmark.emit(paper.id))
        bar.addWidget(star)
        self.add(row, 10)
        self.add(label(paper.title, 20, True, wrap=True), 9)
        meta_line = "   ·   ".join(filter(None, [authors(paper), paper.external_id]))
        self.add(label(meta_line, color=GRAY, wrap=True), 18)
        if any(e.target == paper.id for e in library.edges):
            self.lineage_button(paper.id)
        if not paper.has_fulltext:
            if self.download_enabled:
                dl = button(
                    "  在线下载全文",
                    "download",
                    "优先从 arXiv 与开放获取库下载 PDF 并自动入库",
                    "primary",
                    color="white",
                )
                dl.setEnabled(not self.busy)
                dl.clicked.connect(lambda: self.downloadPaper.emit(paper.id))
                self.add(dl, 8)
            upload = button("  导入全文 PDF", "plus", style="outline", color=GREEN)
            upload.clicked.connect(self.importFile)
            self.add(upload, 18)
        for upstream, title in [(True, "参考文献"), (False, "引用本文的本地论文")]:
            edges = [e for e in library.edges if (e.target if upstream else e.source) == paper.id]
            self.add(line(), 13)
            group = heading(f"{title}  ·  {len(edges)}")
            if upstream and (self.discovery_enabled or bool(paper.references)):
                more = button(
                    "在线查找",
                    tip="配置密钥后，DeepSeek 校准题录、选择检索工具并结合引文和摘要筛选。无密钥时使用本地规则。",
                    style="link",
                )
                more.setEnabled(not self.busy)
                more.clicked.connect(lambda: self.discover.emit("references", paper.id))
                group.layout().addWidget(more)
            if not upstream and self.downstream_enabled:
                more = button("查下游", tip="查找引用本文的后续论文", style="link")
                more.setEnabled(not self.busy)
                more.clicked.connect(lambda: self.discover.emit("citations", paper.id))
                group.layout().addWidget(more)
            self.add(group, 10)
            if upstream and edges:
                self.add(label(summarize_edges(edges), 14, True, color=GREEN, wrap=True), 10)
            if upstream and paper.search_log:
                details = label("\n".join(paper.search_log), 13, color=GRAY, wrap=True)
                details.hide()
                toggle = button("查看检索过程", style="link")
                toggle.setCheckable(True)
                toggle.toggled.connect(details.setVisible)
                toggle.toggled.connect(
                    lambda on, b=toggle: b.setText("收起检索过程" if on else "查看检索过程")
                )
                self.add(toggle, 4)
                self.add(details, 6)
            if upstream and self.download_enabled and paper.references:
                self.add(
                    label(
                        "自动获取会尝试下载全部匹配项，可选 DeepSeek 筛选。按需下载和断点续传请用在线查找。",
                        13,
                        color=GRAY,
                        wrap=True,
                    ),
                    8,
                )
                auto = button("自动获取全文 · 最多 15 篇", style="outline", color=GREEN)
                auto.setEnabled(not self.busy)
                auto.clicked.connect(lambda: self.discover.emit("fulltexts", paper.id))
                self.add(auto, 8)
                quick = button(
                    "快速查找 3 篇 · 不调用模型",
                    tip="优先查找有正文引文和直接编号的文献。其余保留在引用库，不调用大模型。",
                    style="outline",
                    color=GREEN,
                )
                quick.setEnabled(not self.busy)
                quick.clicked.connect(lambda: self.discover.emit("quick", paper.id))
                self.add(quick, 10)
            if upstream and paper.has_fulltext:
                ready_edges = [
                    e
                    for e in edges
                    if e.located and e.source in library.papers and library.papers[e.source].has_fulltext
                ]
                pending_analysis = [e for e in ready_edges if not e.analyzed]
                target_count = len(pending_analysis) or len(ready_edges)
                if ready_edges:
                    btn_label = (
                        f"  批量分析引用 ({len(pending_analysis)} 篇待分析)"
                        if pending_analysis
                        else f"  重新批量分析全部就绪引用 ({target_count} 篇)"
                    )
                    batch_btn = button(
                        btn_label,
                        tip="通读被引论文正文并回查主论文，更新证据卡与地图。仅摘要和题录会跳过。",
                        style="primary",
                        color="white",
                    )
                    batch_btn.setEnabled(not self.busy)
                    batch_btn.clicked.connect(lambda: self.batchAnalyze.emit(paper.id))
                    self.add(batch_btn, 12)
            for edge in edges:
                other = library.papers[edge.source if upstream else edge.target]
                row, bar = box(gap=5)
                bar.addWidget(
                    label(
                        ("" if edge.located else "待核对 · ") + other.content_label + " · " + other.title,
                        15,
                        True,
                        wrap=True,
                    ),
                    1,
                )
                link = button(symbol="forward", tip="查看引用关系", color=GREEN)
                link.clicked.connect(lambda checked, e=edge: self.select.emit((e.source, e.target)))
                bar.addWidget(link)
                self.add(row, 2)
                self.add(label(relation(edge) + "  ·  " + authors(other), 13, color=GRAY, wrap=True), 6)
                if upstream and edge.located:
                    first = next((c for item in edge.items for c in item["claims"]), None)
                    if first:
                        self.add(label(first["statement"], 14, wrap=True), 12)
            if not edges:
                self.add(label("本地文献库暂无记录", 13, color=GRAY), 13)
            if upstream and paper.reference_pool:
                self._render_reference_pool(paper)
        self.rows.addStretch()
        self.read_btn.setText("  " + paper.read_label)
        self.expand.setToolTip(paper.read_label)
        self.read_btn.setEnabled(bool(paper.paragraphs))
        self.expand.setEnabled(bool(paper.paragraphs))
        self.run_btn.show()
        self.run_btn.setEnabled(True)
        self.run_btn.setText("聚焦这篇论文")

    def _render_reference_pool(self, paper):
        pool = paper.reference_pool
        pool_head = heading(f"缓存引用库（未上图）  ·  {len(pool)}")
        toggle = button("展开", style="link", color=GREEN)
        pool_head.layout().addWidget(toggle)
        self.add(pool_head, 6)

        container, col = box(True, 8, (0, 2, 0, 8))
        col.addWidget(
            label(
                "以下为本文末尾 References 中其余已缓存文献，暂不放入地图以保持拓扑清晰；点击“+ 上图”可按需加入地图。",
                12,
                color=GRAY,
                wrap=True,
            )
        )
        for entry in pool:
            item_box, item_col = box(True, 3, (10, 8, 10, 8), name="poolcard")
            top_row, top_bar = box(gap=6)
            marker = str(entry.get("marker_label") or entry.get("index") or "")
            prefix_tag = f"[{marker}] " if marker else ""
            title_txt = prefix_tag + str(entry.get("title") or entry.get("raw_text") or "未命名参考文献")
            top_bar.addWidget(label(title_txt, 13, True, wrap=True), 1)
            idx_val = int(entry.get("index") or 0)
            add_btn = button(
                "+ 上图", tip="将该参考文献移入当前地图并建立引用连线", style="link", color=GREEN
            )
            add_btn.setEnabled(not self.busy)
            add_btn.clicked.connect(
                lambda _checked=False, pid=paper.id, r_idx=idx_val: self.promoteReference.emit(pid, r_idx)
            )
            top_bar.addWidget(add_btn)
            item_col.addWidget(top_row)

            sub_parts = [
                str(entry.get("author") or ""),
                str(entry.get("year") or ""),
                str(entry.get("reason") or ""),
            ]
            sub_text = " · ".join(p for p in sub_parts if p)
            if sub_text:
                item_col.addWidget(label(sub_text, 12, color=GRAY, wrap=True))
            col.addWidget(item_box)

        container.hide()

        def flip():
            hidden = container.isHidden()
            container.setVisible(hidden)
            toggle.setText("收起" if hidden else "展开")

        toggle.clicked.connect(flip)
        self.add(container, 10)
