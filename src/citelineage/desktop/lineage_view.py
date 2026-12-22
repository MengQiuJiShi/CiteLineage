"""Explore incoming contributions and inspect the evidence behind each step."""

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QListWidget,
    QMessageBox,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ..lineage import (
    METHODS,
    QUESTIONS,
    common_paragraphs,
    evidence_item,
    findings,
    route_report,
    routes,
    shared_objects,
)
from .graph import relation
from .style import GRAY, GREEN, button, label, line


class LineageDialog(QDialog):
    def __init__(self, parent, papers, edges, target, source=""):
        super().__init__(parent)
        self.setWindowTitle("技术脉络")
        area = self.screen().availableGeometry()
        self.resize(min(1040, int(area.width() * 0.94)), min(740, int(area.height() * 0.9)))
        self.papers = papers
        self.selected = None
        self.route = set()
        root = QVBoxLayout(self)
        root.setContentsMargins(22, 20, 22, 18)
        root.addWidget(label("技术脉络   /   " + papers[target].title, 19, True, wrap=True))
        root.addWidget(
            label(
                "当前地图内，按被引论文 → 引用论文排列。路线只展示沿用或改动，包含推断时会单独标明。",
                14,
                color=GRAY,
                wrap=True,
            )
        )
        split = QHBoxLayout()
        root.addLayout(split, 1)
        self.menu = QListWidget()
        self.menu.setWordWrap(True)
        self.menu.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.menu.setFixedWidth(290)
        self.menu.setStyleSheet(
            "QListWidget{border:1px solid #dde7e6;background:#f7faf9} QListWidget::item{padding:12px;border-bottom:1px solid #dde7e6} QListWidget::item:selected{color:#00695c;background:#d8f2eb}"
        )
        split.addWidget(self.menu)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        split.addWidget(self.scroll, 1)
        eligible = [
            e for e in edges if e.located and papers[e.source].has_fulltext and papers[e.target].has_fulltext
        ]
        self.chains = routes(eligible, target)
        for path in self.chains:
            self.menu.addItem(
                f"上游路线  ·  {len(path)} 步\n" + " → ".join(papers[e.source].title[:22] for e in path)
            )
        direct = [e for e in edges if e.target == target]
        direct.sort(
            key=lambda e: 0 if any(r["kind"] in METHODS for r in findings(e)) else 1 if findings(e) else 2
        )
        initial = 0
        for edge in direct:
            if edge.source == source:
                initial = len(self.chains)
            self.chains.append([edge])
            self.menu.addItem(relation(edge) + "\n" + papers[edge.source].title)
        self.menu.currentRowChanged.connect(self.display)
        if self.chains:
            self.menu.setCurrentRow(initial)
        else:
            self.scroll.setWidget(
                label("当前地图没有这篇论文的参考文献。请先在论文详情中查找或导入。", wrap=True)
            )
        controls = QHBoxLayout()
        root.addLayout(controls)
        export = button("导出当前路线与原文依据", style="outline")
        export.setEnabled(bool(self.chains))
        export.clicked.connect(self.export_report)
        controls.addWidget(export)
        controls.addStretch()
        close = button("关闭", style="outline")
        close.clicked.connect(self.reject)
        controls.addWidget(close)

    def export_report(self):
        name, _ = QFileDialog.getSaveFileName(self, "保存证据报告", "CiteLineage.txt", "文本文件 (*.txt)")
        if name:
            try:
                Path(name).write_text(
                    route_report(self.papers, self.chains[self.menu.currentRow()]), encoding="utf-8-sig"
                )
            except OSError as exc:
                QMessageBox.warning(self, "保存失败", str(exc))

    def display(self, index):
        if index < 0:
            return
        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(20, 16, 20, 20)
        layout.setSpacing(12)
        add = layout.addWidget
        path = self.chains[index]
        if len(path) > 1:
            add(label("方法演进候选 · 逐步核对技术对象", 17, True, GREEN))
            common = shared_objects(path)
            if common:
                add(
                    label(
                        "各步共同技术名称 · " + "、".join(sorted(common)) + "。仍需核实实际传承。",
                        14,
                        True,
                        GREEN,
                        True,
                    )
                )
            highlight = button("在地图上突出显示此路线", style="outline")

            def show_path():
                self.route = {(e.source, e.target) for e in path}
                self.accept()

            highlight.clicked.connect(show_path)
            add(highlight)
            for n, step in enumerate(path, 1):
                changes = [r for r in findings(step) if r["kind"] in METHODS]
                main = min(changes, key=lambda r: r["kind"] != "改动")
                status = " · 推断" if main["inferred"] else ""
                a, b = self.papers[step.source], self.papers[step.target]
                add(
                    label(
                        f"{n}   {a.title[:26]} → {b.title[:26]}   /   {main['kind']}{status}",
                        14,
                        True,
                        GREEN,
                        True,
                    )
                )
                add(label(main["text"], 15, wrap=True))
            add(label("每一步的 A、B 仅指当步的两篇论文。以下可逐项核对。", 14, color=GRAY, wrap=True))
            add(line())
        for i, edge in enumerate(path):
            a, b = self.papers[edge.source], self.papers[edge.target]
            if i:
                add(line())
                shared = common_paragraphs(path[i - 1], edge)
                link = (
                    "中间论文的共同证据段落  ·  "
                    + ", ".join(sorted(shared))
                    + "。同段提及仍需核对是否为同一方法。"
                    if shared
                    else "两步在中间论文中没有共同证据段落，尚不能确认传递的是同一项技术。"
                )
                add(label(link, 14, True, GREEN, True))
            add(
                label(
                    f"第 {i + 1} 步   ·   {relation(edge)}" if len(path) > 1 else relation(edge),
                    14,
                    True,
                    GREEN,
                )
            )
            add(label(f"A   {a.title}\n↓\nB   {b.title}", 17, True, wrap=True))
            rows = findings(edge) if a.has_fulltext and b.has_fulltext else []
            if edge.review_reason:
                add(label(edge.review_reason, 14, color=GRAY, wrap=True))
            elif edge.synthesis_note:
                add(label(edge.synthesis_note, 14, color=GRAY, wrap=True))
            if rows:
                count = sum(bool(item.get("claims")) for item in edge.items)
                mode = "跨段综合复核" if edge.synthesis else "逐处核验"
                add(label(f"{mode}   ·   {count} / {len(edge.items)} 处引用有证据", 14, color=GRAY))
                for row in rows:
                    item = evidence_item(edge, row)
                    add(line())
                    status = "推断" if row["inferred"] else "明确陈述"
                    add(label(QUESTIONS[row["kind"]] + "   ·   " + status, 15, True, GREEN))
                    if row.get("technical_object"):
                        add(label("技术对象 · " + row["technical_object"], 14, color=GREEN, wrap=True))
                    add(label(row["text"], 16, wrap=True))
                    for limit in dict.fromkeys(c.get("limit") for c in item["claims"] if c.get("limit")):
                        add(label("证据限制   " + limit, 14, color=GRAY, wrap=True))
                    read = button(
                        "并排核对原文   ·   " + str(len(item["claims"])) + " 条依据", style="outline"
                    )
                    read.clicked.connect(
                        lambda _, a=a, b=b, item=item: self.parent().open_reading(a, b, item)
                    )
                    add(read)
                kinds = {r["kind"] for r in rows}
                if kinds & METHODS:
                    missing = [key for key in ("原方法", "问题", "动机", "效果") if key not in kinds]
                    if missing:
                        add(
                            label(
                                "尚无通过综合复核的结论   ·   " + "、".join(missing),
                                14,
                                color=GRAY,
                                wrap=True,
                            )
                        )
                else:
                    add(label("现有证据不足以确认方法继承。", 14, color=GRAY))
            elif edge.items:
                add(label("尚无可用结论。请从连线详情补齐全文并运行分析，或核对下面的引文。", wrap=True))
                for item in edge.items:
                    p = item["paragraph"]
                    add(label(p["section"] + "   ·   " + p["text"], 14, wrap=True))
            else:
                add(label("只有题录关系，尚未定位正文引文。", wrap=True))
            jump = button("回到这条连线查看逐处证据或运行分析", style="link")
            jump.clicked.connect(lambda _, edge=edge: self.choose(edge))
            add(jump)
        layout.addStretch()
        self.scroll.setWidget(body)
        self.scroll.verticalScrollBar().setValue(0)

    def choose(self, edge):
        self.selected = (edge.source, edge.target)
        self.accept()
