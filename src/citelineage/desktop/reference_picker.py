"""Reference settings, evidence review and manual correction."""

from dataclasses import asdict, replace
from hashlib import sha256

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTextBrowser,
    QVBoxLayout,
)

from ..fulltext import matching_key
from ..ref_extractor import parse_paper_references
from ..reference_pipeline import DIRECTIONS, Options
from ..search import Record


def buttons(dialog, layout, title):
    controls = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    controls.accepted.connect(dialog.accept)
    controls.rejected.connect(dialog.reject)
    ok = controls.button(QDialogButtonBox.StandardButton.Ok)
    ok.setText(title)
    ok.setObjectName("primary")
    ok.setStyleSheet("background:#007969;color:white;padding:8px 16px;font-weight:600")
    controls.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
    layout.addWidget(controls)
    return ok


def configure(parent, defaults):
    opts = Options(**defaults)
    dialog = QDialog(parent)
    dialog.setWindowTitle("查找参考文献")
    layout = QVBoxLayout(dialog)
    layout.setContentsMargins(24, 20, 24, 20)
    layout.setSpacing(14)
    heading = QLabel("选择上图方式")
    heading.setStyleSheet("font-size:19px;font-weight:600;color:#006657")
    layout.addWidget(heading)
    dialog.setStyleSheet(
        "QSpinBox {padding:5px; border:1px solid #ccd6d4;border-radius:5px} QCheckBox{spacing:7px}"
    )
    form = QFormLayout()
    layout.addLayout(form)
    mode = QComboBox()
    mode.addItems(["智能精选", "手动选择", "全部加入", "分析优先"])
    mode.setCurrentText(opts.mode)
    form.addRow("筛选方式", mode)
    count = QSpinBox()
    count.setRange(1, 600)
    count.setValue(opts.count)
    form.addRow("推荐数量", count)
    row = QHBoxLayout()
    interests = []
    for label in DIRECTIONS:
        c = QCheckBox(label)
        c.setChecked(label in opts.interests)
        interests.append(c)
        row.addWidget(c)
    form.addRow("优先关注", row)
    flags = {}
    for field, label in [
        ("download", "自动获取所选论文全文"),
        ("ai", "使用 DeepSeek 校准条目和辅助精选（可能收费）"),
        ("confirm", "加入地图前确认选择"),
        ("prefer_pdf", "有 PDF 下载渠道的论文排在前面"),
    ]:
        c = QCheckBox(label)
        c.setChecked(getattr(opts, field))
        layout.addWidget(c)
        flags[field] = c
    note = QLabel(
        "分析优先会按排名获取全文，失败时自动递补，未入选项保留在候选池。\n此操作会联网匹配题录。若未读到参考文献，将尝试下载主论文。\n开启 AI 后会提交文末条目、论文开头、引用片段和候选摘要。"
    )
    note.setStyleSheet("color:#556d67;background:#eff7f4;padding:10px;border-radius:6px")

    def change_mode():
        priority = mode.currentText() == "分析优先"
        flags["download"].setEnabled(not priority)
        if priority:
            flags["download"].setChecked(True)
        count.setEnabled(mode.currentIndex() != 2)
        flags["confirm"].setEnabled(mode.currentIndex() != 1)

    mode.currentIndexChanged.connect(change_mode)
    change_mode()
    layout.addWidget(note)
    remember = QCheckBox("保存为默认选项")
    layout.addWidget(remember)
    buttons(dialog, layout, "开始查找")
    if not dialog.exec():
        return None
    opts = Options(
        mode=mode.currentText(),
        count=count.value(),
        interests=tuple(c.text() for c in interests if c.isChecked()),
        **{k: c.isChecked() for k, c in flags.items()},
    )
    if remember.isChecked():
        parent.prefs["reference_options"] = asdict(opts)
        parent.save_prefs()
    return opts


def edit_record(parent, rec):
    dialog = QDialog(parent)
    dialog.setWindowTitle("编辑论文信息")
    dialog.resize(540, 200)
    layout = QVBoxLayout(dialog)
    form = QFormLayout()
    layout.addLayout(form)
    fields = []
    for name, value in zip(
        ["标题", "外部 ID（如 doi:10.…）", "作者", "年份"],
        [rec.title, rec.external_id, rec.author, rec.year],
        strict=True,
    ):
        field = QLineEdit(value)
        form.addRow(name, field)
        fields.append(field)
    ok = buttons(dialog, layout, "保存")
    fields[0].textChanged.connect(lambda v: ok.setEnabled(bool(v.strip())))
    if dialog.exec():
        return Record(*(field.text() for field in fields))


class ReferencePicker(QDialog):
    def __init__(self, parent, refs, chosen, warning, paper, manual):
        super().__init__(parent)
        self.setWindowTitle("核对并选择参考文献")
        self.resize(
            min(960, self.screen().availableGeometry().width() - 40),
            min(700, self.screen().availableGeometry().height() - 48),
        )
        self.setStyleSheet("""
        QTableWidget,QTextBrowser {border:1px solid #dae6e2; border-radius:6px; background:white;
            selection-background-color:#dff2ed; selection-color:#005a4e; alternate-background-color:#f7faf9}
        QHeaderView::section {background:#edf5f2;color:#30554e;border:none;padding:7px;font-weight:600}
        QTextBrowser {background:#f7faf9;padding:8px}
        """)
        self.paper = paper
        self.refs = {r.index: r for r in refs}
        self.recommended = chosen
        self.selected = set() if manual else set(chosen)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 14)
        layout.setSpacing(10)
        head = QLabel("参考文献核对  ·  " + paper.title[:54])
        head.setTextFormat(Qt.TextFormat.PlainText)
        head.setStyleSheet("font-size:17px;font-weight:600;color:#006657")
        layout.addWidget(head)
        if warning:
            hint = QLabel(warning)
            hint.setWordWrap(True)
            hint.setStyleSheet("color:#965310")
            layout.addWidget(hint)
        self.search = QLineEdit()
        self.search.setPlaceholderText("查找标题、作者或原始条目 · 点击列名排序")
        self.search.textChanged.connect(self.filter_rows)
        layout.addWidget(self.search)
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["选择", "编号", "论文标题", "引用段", "分数", "获取状态"])
        self.table.horizontalHeaderItem(4).setToolTip(
            "规则参考分，满分 100。位置 30、语境 25、频次 15、主题词 20、独立引用 10。AI 推荐顺序可能不同。"
        )
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().hide()
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setDefaultSectionSize(36)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table.itemChanged.connect(self.changed)
        self.table.currentCellChanged.connect(self.details)
        layout.addWidget(self.table, 3)
        self.detail = QTextBrowser()
        layout.addWidget(self.detail, 2)
        row = QHBoxLayout()
        layout.addLayout(row)
        for label, fn in [
            ("全选", lambda: self.choose(set(self.refs))),
            ("清空", lambda: self.choose(set())),
            ("恢复推荐", lambda: self.choose(self.recommended)),
            ("原始条目", self.raw),
            ("重新解析", self.reparse),
            ("补充 / 修正", self.correct),
            ("选择匹配", self.match),
        ]:
            btn = QPushButton(label)
            btn.clicked.connect(fn)
            row.addWidget(btn)
        self.ok = buttons(self, layout, "加入地图")
        self.ok.setDefault(True)
        self.fill()

    def fill(self):
        t = self.table
        t.blockSignals(True)
        t.setSortingEnabled(False)
        t.setRowCount(len(self.refs))
        for i, r in enumerate(self.refs.values()):
            status = (
                "待核对"
                if r.alternatives or r.external_id.startswith("ref:")
                else ("PDF 候选" if r.can_download_pdf else ("有摘要" if r.overview else "待获取"))
            )
            for j, v in enumerate(
                ["", r.number or r.marker_label, r.title, len(r.items), round(r.heuristic_score, 1), status]
            ):
                item = QTableWidgetItem()
                item.setData(Qt.ItemDataRole.DisplayRole, v)
                item.setData(Qt.ItemDataRole.UserRole, r.index)
                if not j:
                    item.setCheckState(
                        Qt.CheckState.Checked if r.index in self.selected else Qt.CheckState.Unchecked
                    )
                t.setItem(i, j, item)
        t.horizontalHeader().setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        t.setSortingEnabled(True)
        t.blockSignals(False)
        self.filter_rows()
        self.update_count()
        t.setCurrentCell(0, 2)
        self.details()

    def filter_rows(self):
        q = self.search.text().casefold().strip()
        for i in range(self.table.rowCount()):
            ref = self.refs[self.table.item(i, 0).data(Qt.ItemDataRole.UserRole)]
            self.table.setRowHidden(
                i, q not in (ref.title + " " + ref.author + " " + ref.raw_text).casefold()
            )

    def update_count(self):
        self.ok.setText(f"加入地图（{len(self.selected)} / {len(self.refs)}）")
        self.ok.setEnabled(bool(self.selected))
        self.ok.setStyleSheet(
            "background:"
            + ("#007969" if self.selected else "#94aaa6")
            + ";color:white;padding:8px 16px;font-weight:600"
        )

    def changed(self, item):
        key = item.data(Qt.ItemDataRole.UserRole)
        if item.checkState() == Qt.CheckState.Checked:
            self.selected.add(key)
        else:
            self.selected.discard(key)
        self.update_count()

    def choose(self, ids):
        self.selected = set(ids)
        self.fill()

    def current(self):
        item = self.table.currentItem()
        return self.refs.get(item.data(Qt.ItemDataRole.UserRole)) if item else None

    def details(self, *args):
        ref = self.current()
        if ref:
            excerpts = [p["paragraph"]["section"] + " · " + p["paragraph"]["text"] for p in ref.items]
            self.detail.setPlainText(
                "\n\n".join(
                    [
                        ref.title + " · " + ref.author + " " + ref.year,
                        ref.external_id
                        + (" · 仍未匹配，请点击“选择匹配”核对" if ref.external_id.startswith("ref:") else ""),
                        "获取渠道  "
                        + (
                            "、".join(
                                filter(
                                    None,
                                    [
                                        "arXiv" if ref.arxiv_id else "",
                                        "Europe PMC" if ref.meta and ref.meta.pmcid else "",
                                        "开放链接" if ref.meta and ref.meta.pdf_urls else "",
                                        "DOI" if ref.doi else "",
                                    ],
                                )
                            )
                            or "待查"
                        ),
                        ref.reason,
                        "原始条目  " + ref.raw_text,
                        "摘要  " + (ref.overview or "暂无"),
                        *excerpts,
                    ]
                )
            )

    def raw(self):
        self.detail.setPlainText("\n\n".join(self.paper.references) or "此来源仅提供在线题录。")

    def reparse(self):
        text, ok = QInputDialog.getMultiLineText(
            self,
            "重新解析",
            "校对文末原文后重新分条。将重置本次勾选，请重新选择。",
            "\n".join(self.paper.references),
        )
        if not ok:
            return
        parsed = parse_paper_references(text.splitlines(), self.paper.paragraphs)
        if not parsed:
            QMessageBox.warning(self, "未识别", "未找到可识别的条目，原选择已保留。")
            return
        old = {matching_key(r.title): r for r in self.refs.values()}
        self.refs = {}
        for ref in parsed:
            previous = old.get(matching_key(ref.title))
            if previous and previous.year == ref.year and previous.author == ref.author:
                ref = replace(
                    previous,
                    index=ref.index,
                    raw_text=ref.raw_text,
                    number=ref.number,
                    marker_label=ref.marker_label,
                    items=ref.items,
                    sections=ref.sections,
                    heuristic_score=ref.heuristic_score,
                )
            self.refs[ref.index] = replace(
                ref, external_id=ref.external_id or "ref:" + sha256(ref.raw_text.encode()).hexdigest()[:16]
            )
        self.search.blockSignals(True)
        self.search.clear()
        self.search.blockSignals(False)
        self.recommended = set()
        self.choose(set())
        self.detail.setPlainText("重新解析得到 " + str(len(parsed)) + " 条。请勾选要加入地图的论文。")

    def correct(self):
        r = self.current()
        choices = ["补充缺失条目", "替换当前条目"]
        mode, ok = QInputDialog.getItem(self, "修正参考文献", "操作", choices, 0, False)
        if not ok:
            return
        original = (
            ((("[" + r.number + "] " if r.square_only else r.number + ". ") if r.number else "") + r.raw_text)
            if r and mode == choices[1]
            else ""
        )
        text, ok = QInputDialog.getMultiLineText(
            self, "校正条目", "请输入一条完整参考文献，保留原编号", original
        )
        if not ok:
            return
        parsed = parse_paper_references([text], self.paper.paragraphs)
        if len(parsed) != 1:
            QMessageBox.warning(self, "未识别", "请填写一条包含标题和作者的完整参考文献。")
            return
        idx = r.index if r and mode == choices[1] else max(self.refs, default=0) + 1
        ref = parsed[0]
        self.refs[idx] = replace(ref, index=idx, external_id="ref:" + sha256(text.encode()).hexdigest()[:16])
        self.selected.add(idx)
        self.fill()

    def match(self):
        r = self.current()
        if not r:
            return
        if not r.alternatives:
            rec = edit_record(self, Record(r.title, r.external_id, r.author, r.year))
        else:
            choices = [f"{v.title} · {v.author} {v.year} · {v.external_id}" for v in r.alternatives]
            choice, ok = QInputDialog.getItem(self, "核对匹配", "选择正确的论文", choices, 0, False)
            rec = r.alternatives[choices.index(choice)] if ok else None
        if rec:
            self.refs[r.index] = replace(
                r,
                title=rec.title,
                author=rec.author,
                year=rec.year,
                external_id=rec.external_id or "ref:" + sha256(rec.title.encode()).hexdigest()[:16],
                alternatives=[],
                meta=None,
                overview="",
                can_download_pdf=False,
                reason="已手动核对",
            )
            self.fill()
