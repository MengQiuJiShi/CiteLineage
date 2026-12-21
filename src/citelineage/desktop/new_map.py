"""新建阅读地图弹窗：支持从文献库已有论文、本地 PDF 或在线检索新论文建立独立专题地图。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import Qt, QThread
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..search import Record, SearchProvider, lookup
from .graph import authors
from .library import Library
from .style import GRAY, GREEN, box, button, font, label, line


@dataclass(frozen=True)
class NewMapChoice:
    name: str
    source: str  # "library" | "local" | "online"
    paper_id: str = ""
    pdf_path: Path | None = None
    record: Record | None = None
    include_neighbors: bool = True
    fetch_references: bool = False


class _SearchWorker(QThread):
    def __init__(self, provider: SearchProvider, query: str, parent: QWidget):
        super().__init__(parent)
        self.provider = provider
        self.query = query
        self.records: list[Record] = []
        self.error = ""

    def run(self):
        try:
            self.records = lookup(self.provider, "search", self.query, limit=20)
        except Exception as err:
            self.error = str(err) or "检索失败，请稍后重试。"


class NewMapDialog(QDialog):
    def __init__(
        self,
        parent: QWidget | None,
        library: Library,
        provider: SearchProvider | None = None,
    ):
        super().__init__(parent)
        self.library = library
        self.provider = provider
        self.worker: _SearchWorker | None = None
        self.online_records: list[Record] = []
        self.chosen_pdf: Path | None = None
        self.name_customized = False
        self._updating_name = False
        self.mode = "library" if library.papers else ("online" if provider is not None else "local")

        self.setWindowTitle("新建阅读地图")
        self.resize(700, 560)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(22, 18, 22, 18)
        outer.setSpacing(11)

        outer.addWidget(label("新建阅读地图", 20, True))
        outer.addWidget(
            label(
                "选定一篇核心种子论文建立辐射地图。每张地图独立保存文献范围、阅读焦点与拖拽布局习惯。",
                13,
                color=GRAY,
                wrap=True,
            )
        )

        tabs_bar, tabs_row = box(gap=8)
        self.tab_buttons: dict[str, object] = {}
        for key, title in [
            ("library", f"文献库已有 ({len(library.papers)})"),
            ("local", "本地 PDF 文件"),
            ("online", "在线检索新论文"),
        ]:
            btn = button(title, style="outline" if key == self.mode else "")
            btn.setCheckable(True)
            btn.setFixedHeight(36)
            btn.clicked.connect(lambda _checked=False, m=key: self.switch_mode(m))
            tabs_row.addWidget(btn)
            self.tab_buttons[key] = btn
        tabs_row.addStretch()
        outer.addWidget(tabs_bar)
        outer.addWidget(line())

        self.stack = QStackedWidget()
        self.stack.addWidget(self._build_library_page())
        self.stack.addWidget(self._build_local_page())
        self.stack.addWidget(self._build_online_page())
        outer.addWidget(self.stack, 1)

        outer.addWidget(line())
        name_box, name_col = box(True, 5)
        name_col.addWidget(label("地图名称", 13, True))
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("例如：Transformer 架构演进")
        self.name_edit.setClearButtonEnabled(True)
        self.name_edit.textEdited.connect(self._mark_custom_name)
        name_col.addWidget(self.name_edit)
        outer.addWidget(name_box)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self.confirm = buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.confirm.setText("创建地图")
        self.confirm.setObjectName("primary")
        self.confirm.setAutoDefault(False)
        self.confirm.setDefault(False)
        cancel = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        cancel.setText("取消")
        cancel.setAutoDefault(False)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        outer.addWidget(buttons)

        self._populate_library_list("")
        self.switch_mode(self.mode)

    def _mark_custom_name(self, text: str):
        if not self._updating_name:
            self.name_customized = bool(text.strip())
        self._refresh_state()

    def _suggest_name(self, title: str):
        cleaned = " ".join(title.split()).strip()
        if not cleaned:
            return
        if not self.name_customized or not self.name_edit.text().strip():
            self._updating_name = True
            self.name_edit.setText(cleaned[:64])
            self._updating_name = False

    def _build_library_page(self) -> QWidget:
        page, col = box(True, 8, (0, 4, 0, 4))
        self.lib_filter = QLineEdit()
        self.lib_filter.setPlaceholderText("搜索文献库中的论文标题或作者…")
        self.lib_filter.setClearButtonEnabled(True)
        self.lib_filter.textChanged.connect(self._populate_library_list)
        col.addWidget(self.lib_filter)

        self.lib_list = QListWidget()
        self.lib_list.setWordWrap(True)
        self.lib_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.lib_list.currentItemChanged.connect(self._on_library_selected)
        col.addWidget(self.lib_list, 1)

        self.include_neighbors = QCheckBox("自动带入文献库内与该论文直接相连的上下游文献")
        self.include_neighbors.setChecked(True)
        col.addWidget(self.include_neighbors)

        self.lib_fetch_refs = QCheckBox(
            "创建后读取论文末尾 References，用内置 API 精选前 15 篇上图（其余缓存至引用库）"
        )
        self.lib_fetch_refs.setChecked(False)
        col.addWidget(self.lib_fetch_refs)
        return page

    def _build_local_page(self) -> QWidget:
        page, col = box(True, 12, (0, 12, 0, 8))
        col.addWidget(
            label(
                "选择一篇本地 PDF 作为新地图的种子论文（导入后自动解析标题、正文与参考文献）：", 14, wrap=True
            )
        )
        pick_row, bar = box(gap=10)
        choose_btn = button("  选择本地 PDF…", "plus", style="outline", color=GREEN)
        choose_btn.setFixedHeight(38)
        choose_btn.clicked.connect(self._pick_pdf)
        bar.addWidget(choose_btn)
        bar.addStretch()
        col.addWidget(pick_row)

        self.pdf_label = label("尚未选择文件", 13, color=GRAY, wrap=True)
        col.addWidget(self.pdf_label)

        self.local_fetch_refs = QCheckBox(
            "导入后自动解析末尾 References，用内置 API 精选前 15 篇上图（其余缓存至引用库）"
        )
        self.local_fetch_refs.setChecked(True)
        col.addWidget(self.local_fetch_refs)
        col.addStretch()
        return page

    def _build_online_page(self) -> QWidget:
        page, col = box(True, 8, (0, 4, 0, 4))
        query_bar, row = box(gap=8)
        self.online_input = QLineEdit()
        self.online_input.setPlaceholderText("输入关键词、论文标题、DOI 或 arXiv 编号…")
        self.online_input.setClearButtonEnabled(True)
        self.online_input.setEnabled(self.provider is not None)
        self.online_input.returnPressed.connect(self._run_online_search)
        row.addWidget(self.online_input, 1)

        self.search_btn = button("检索", "search", style="primary", size=16, color="white")
        self.search_btn.setFixedHeight(36)
        self.search_btn.setEnabled(self.provider is not None)
        self.search_btn.clicked.connect(self._run_online_search)
        row.addWidget(self.search_btn)
        col.addWidget(query_bar)

        hint = (
            "输入条件后点击“检索”，选中一篇论文作为新地图核心"
            if self.provider is not None
            else "当前未配置在线检索服务。请先在主界面左下角设置 (.env) 中启用，或改用本地 PDF / 文献库。"
        )
        self.online_status = label(hint, 13, color=GRAY, wrap=True)
        col.addWidget(self.online_status)

        self.online_list = QListWidget()
        self.online_list.setWordWrap(True)
        self.online_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.online_list.currentItemChanged.connect(self._on_online_selected)
        col.addWidget(self.online_list, 1)

        self.online_fetch_refs = QCheckBox(
            "自动下载该论文 PDF 并解析末尾 References，精选前 15 篇上图（其余缓存至引用库）"
        )
        self.online_fetch_refs.setEnabled(self.provider is not None)
        self.online_fetch_refs.setChecked(self.provider is not None)
        col.addWidget(self.online_fetch_refs)
        return page

    def switch_mode(self, mode: str):
        self.mode = mode
        idx = {"library": 0, "local": 1, "online": 2}[mode]
        self.stack.setCurrentIndex(idx)
        for key, btn in self.tab_buttons.items():
            active = key == mode
            btn.setChecked(active)
            btn.setStyleSheet(
                f"font-weight:{700 if active else 500};"
                f"color:{'#006e5f' if active else '#4c5d66'};"
                f"background:{'#e3f4ef' if active else '#f4f7f6'};"
                f"border:1px solid {'#168376' if active else '#dce3e1'};"
                "border-radius:6px;padding:6px 14px;"
            )
        if mode == "library":
            self._on_library_selected(self.lib_list.currentItem(), None)
        elif mode == "local" and self.chosen_pdf is not None:
            self._suggest_name(self.chosen_pdf.stem)
        elif mode == "online":
            self._on_online_selected(self.online_list.currentItem(), None)
        self._refresh_state()

    def _populate_library_list(self, filter_text: str):
        query = filter_text.strip().casefold()
        self.lib_list.clear()
        for key, paper in self.library.papers.items():
            haystack = f"{paper.title} {authors(paper)} {paper.external_id}".casefold()
            if query and query not in haystack:
                continue
            status = paper.content_label
            item = QListWidgetItem(f"{paper.title}\n{authors(paper)}   ·   {status}")
            item.setData(Qt.ItemDataRole.UserRole, key)
            item.setFont(font(14))
            self.lib_list.addItem(item)
        if self.lib_list.count() > 0:
            self.lib_list.setCurrentRow(0)
        else:
            empty = QListWidgetItem("文献库中暂无匹配的论文")
            empty.setFlags(Qt.ItemFlag.NoItemFlags)
            self.lib_list.addItem(empty)
        self._refresh_state()

    def _on_library_selected(self, current: QListWidgetItem | None, _previous):
        if current is not None:
            pid = current.data(Qt.ItemDataRole.UserRole)
            if pid and pid in self.library.papers:
                self._suggest_name(self.library.papers[pid].title)
        self._refresh_state()

    def _pick_pdf(self):
        path_str, _ = QFileDialog.getOpenFileName(self, "选择种子论文 PDF", "", "论文 PDF (*.pdf)")
        if not path_str:
            return
        self.chosen_pdf = Path(path_str)
        self.pdf_label.setText(f"已选择：{self.chosen_pdf}")
        self._suggest_name(self.chosen_pdf.stem)
        self._refresh_state()

    def _run_online_search(self):
        if self.provider is None or self.worker is not None:
            return
        query = self.online_input.text().strip()
        if not query:
            self.online_status.setText("请输入关键词、标题或标识符后再点击检索。")
            return
        self.search_btn.setEnabled(False)
        self.online_input.setEnabled(False)
        self.online_status.setText("正在在线检索候选论文…")
        self.online_list.clear()
        self.online_records = []
        self._refresh_state()

        worker = self.worker = _SearchWorker(self.provider, query, self)

        def done():
            self.worker = None
            self.search_btn.setEnabled(True)
            self.online_input.setEnabled(True)
            if worker.error:
                self.online_status.setText(worker.error)
            elif not worker.records:
                self.online_status.setText("没有找到匹配的论文，请尝试更换关键词或 DOI / arXiv 编号。")
            else:
                self.online_records = worker.records
                self.online_status.setText(f"找到 {len(worker.records)} 篇候选论文，请点击选择核心种子论文：")
                for idx, rec in enumerate(worker.records):
                    meta = "   ·   ".join(filter(None, [rec.author, rec.year, rec.external_id]))
                    item = QListWidgetItem(f"{rec.title}\n{meta}")
                    item.setData(Qt.ItemDataRole.UserRole, idx)
                    item.setFont(font(14))
                    self.online_list.addItem(item)
                self.online_list.setCurrentRow(0)
            worker.deleteLater()
            self._refresh_state()

        worker.finished.connect(done)
        worker.start()

    def _on_online_selected(self, current: QListWidgetItem | None, _previous):
        if current is not None:
            idx = current.data(Qt.ItemDataRole.UserRole)
            if isinstance(idx, int) and 0 <= idx < len(self.online_records):
                self._suggest_name(self.online_records[idx].title)
        self._refresh_state()

    def _selected_choice(self) -> NewMapChoice | None:
        map_name = " ".join(self.name_edit.text().split()).strip()
        if self.mode == "library":
            item = self.lib_list.currentItem()
            pid = item.data(Qt.ItemDataRole.UserRole) if item else None
            if not pid or pid not in self.library.papers:
                return None
            return NewMapChoice(
                name=map_name or self.library.papers[pid].title[:64],
                source="library",
                paper_id=pid,
                include_neighbors=self.include_neighbors.isChecked(),
                fetch_references=self.lib_fetch_refs.isChecked(),
            )
        if self.mode == "local":
            if self.chosen_pdf is None or not self.chosen_pdf.is_file():
                return None
            return NewMapChoice(
                name=map_name or self.chosen_pdf.stem[:64],
                source="local",
                pdf_path=self.chosen_pdf,
                fetch_references=self.local_fetch_refs.isChecked(),
            )
        if self.mode == "online":
            item = self.online_list.currentItem()
            idx = item.data(Qt.ItemDataRole.UserRole) if item else None
            if not isinstance(idx, int) or not (0 <= idx < len(self.online_records)):
                return None
            rec = self.online_records[idx]
            return NewMapChoice(
                name=map_name or rec.title[:64],
                source="online",
                record=rec,
                fetch_references=self.online_fetch_refs.isChecked(),
            )
        return None

    def _refresh_state(self):
        self.confirm.setEnabled(self._selected_choice() is not None and self.worker is None)

    def reject(self):
        if self.worker is not None and self.worker.isRunning():
            self.worker.wait(1500)
        super().reject()


def choose_new_map(
    parent: QWidget | None,
    library: Library,
    provider: SearchProvider | None = None,
) -> NewMapChoice | None:
    dialog = NewMapDialog(parent, library, provider)
    choice = dialog._selected_choice() if dialog.exec() == QDialog.DialogCode.Accepted else None
    dialog.deleteLater()
    return choice
