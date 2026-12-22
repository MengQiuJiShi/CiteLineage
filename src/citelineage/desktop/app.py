"""CiteLineage desktop application. Launch with python -m citelineage.desktop."""

import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, replace
from hashlib import sha256
from pathlib import Path
from time import time_ns
from urllib.parse import quote

from PySide6.QtCore import QLockFile, QSize, QStandardPaths, Qt, QThread, QTimer, QUrl
from PySide6.QtGui import QDesktopServices, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QInputDialog,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QStackedWidget,
)

from ..academic import AcademicProvider
from ..client import account_failure
from ..config import load_env_values, resolve_env_path, save_env_file
from ..downloader import DownloadError, PaperDownloader
from ..provider import create_provider
from ..ref_extractor import (
    DEFAULT_TOP_K,
    ParsedReference,
    parse_paper_references,
    resolve_single_reference,
    retry_unresolved,
    select_significant_references,
    skim_and_filter_accessible_references,
)
from ..reference_pipeline import Options, prepare_candidates, record, run_references
from ..search import Mode, SearchProvider, lookup
from ..tasks import Cancelled, Journal, check_stop, submit
from .analysis import analyze, summarize
from .discovery import choose_records
from .graph import CitationMap, MapPreset, authors
from .inspector import Inspector
from .library import Library
from .lineage_view import LineageDialog
from .new_map import NewMapChoice, choose_new_map
from .reading import ReadingDialog
from .reference_picker import ReferencePicker, configure, edit_record
from .settings import edit_env_settings
from .style import GRAY, GREEN, INK, STYLE, box, button, font, icon, label, line
from .task_dialog import Task, TaskDialog


def analysis_notice(mode):
    if mode == "仅综合已有证据":
        return "向 DeepSeek 发送已核验的论断和摘录，每对最多两次请求，按用量计费。"
    notice = "向 DeepSeek 发送被引论文正文、引用段落及上下文，必要时回查引用方全文。按用量计费。"
    if mode == "深度分析":
        notice += "每批最多补充五个相关段落，每对另有最多两次综合和复核请求。"
    return notice


def analyze_pair(source, target, edge, key, store, progress, mode):
    if mode == "仅综合已有证据":
        items = edge.items
    else:
        items = analyze(source, target, edge.items, key, store, progress, deep=mode == "深度分析")
    if mode == "标准分析":
        return (items, edge.synthesis, edge.synthesis_note) if items == edge.items else (items, [], "")
    rows, note = summarize(items, key, progress)
    if not rows and items == edge.items and edge.synthesis:
        return items, edge.synthesis, note + " 保留上次综合结果。"
    return items, rows, note


def _clean_saved_maps(raw_maps, valid_papers: dict) -> list[dict]:
    if not isinstance(raw_maps, list):
        return []
    cleaned: list[dict] = []
    seen_ids: set[str] = set()
    for entry in raw_maps:
        if not isinstance(entry, dict):
            continue
        mid = str(entry.get("id") or "").strip()
        name = " ".join(str(entry.get("name") or "").split()).strip()
        if not mid or mid in seen_ids or not name:
            continue
        papers = [
            k
            for k in (entry.get("papers") if isinstance(entry.get("papers"), list) else [])
            if isinstance(k, str) and k in valid_papers
        ]
        papers = list(dict.fromkeys(papers))
        seed = str(entry.get("seed") or "").strip()
        if seed in valid_papers and seed not in papers:
            papers.insert(0, seed)
        if not papers:
            continue
        if seed not in papers:
            seed = papers[0]
        raw_pos = entry.get("positions") if isinstance(entry.get("positions"), dict) else {}
        positions = {
            k: [float(v[0]), float(v[1])]
            for k, v in raw_pos.items()
            if k in papers
            and isinstance(v, list | tuple)
            and len(v) == 2
            and isinstance(v[0], int | float)
            and isinstance(v[1], int | float)
        }
        raw_sel = entry.get("selection") if isinstance(entry.get("selection"), list) else []
        selection = [k for k in raw_sel if isinstance(k, str) and k in papers][:2]
        seen_ids.add(mid)
        cleaned.append(
            {
                "id": mid,
                "name": name,
                "seed": seed,
                "papers": papers,
                "positions": positions,
                "selection": selection,
            }
        )
    return cleaned


class Window(QMainWindow):
    def __init__(
        self,
        library: Library,
        provider: SearchProvider | None = None,
        *,
        preset: MapPreset | None = None,
        downloader: PaperDownloader | None = None,
        env_path: Path | None = None,
    ):
        super().__init__()
        self.library = library
        self.provider = provider
        self.env_path = Path(env_path) if env_path is not None else resolve_env_path(library.storage)
        if downloader is not None:
            self.downloader = downloader
        elif isinstance(provider, AcademicProvider):
            self.downloader = PaperDownloader(provider.config, provider=provider)
        else:
            self.downloader = None
        self.preset = preset or MapPreset()
        self.prefs = library.db.preferences()
        for name in ("favorites", "recent"):
            values = self.prefs.get(name, [])
            self.prefs[name] = (
                [k for k in values if isinstance(k, str) and k in library.papers]
                if isinstance(values, list)
                else []
            )
        self.favorites = self.prefs.setdefault("favorites", [])
        self.recent = self.prefs.setdefault("recent", [])
        self.maps = _clean_saved_maps(self.prefs.get("maps"), library.papers)
        self.prefs["maps"] = self.maps
        saved_active = str(self.prefs.get("active_map") or "")
        self.active_map = saved_active if any(m["id"] == saved_active for m in self.maps) else ""
        self.prefs["active_map"] = self.active_map

        self.selection = ()
        self.focus = ""
        self.mode = "graph"
        self.filter = "all"
        self.worker = None
        self.task_dialog = TaskDialog(self)
        self.setAcceptDrops(True)
        self.setWindowTitle("CiteLineage")
        self.setWindowIcon(icon("logo", GREEN, 48))
        self.setMinimumSize(960, 620)
        screen = self.screen().availableGeometry()
        self.resize(min(1510, int(screen.width() * 0.94)), min(950, int(screen.height() * 0.9)))
        self.move(screen.center() - self.rect().center())
        main, shell = box(True)
        self.setCentralWidget(main)
        shell.addWidget(self.build_header())
        content, row = box()
        shell.addWidget(content, 1)
        row.addWidget(self.build_rail())
        row.addWidget(self.build_center(), 1)
        self.panel = Inspector()
        self.panel.discovery_enabled = self.provider is not None
        self.panel.downstream_enabled = callable(getattr(self.provider, "citations", None))
        self.panel.download_enabled = self.downloader is not None
        self.panel.discover.connect(self.discover)
        self.panel.downloadPaper.connect(self.download_paper)
        self.panel.promoteReference.connect(self.promote_cached_reference)
        self.panel.batchAnalyze.connect(self.start_batch_analysis)
        row.addWidget(self.panel)
        self.panel.dismissed.connect(self.clear_selection)
        self.panel.select.connect(self.select)
        self.panel.openReading.connect(self.open_reading)
        self.panel.bookmark.connect(self.bookmark)
        self.panel.lineage.connect(self.open_lineage)
        self.panel.runAnalysis.connect(self.start_analysis)
        self.panel.focusPaper.connect(self.focus_paper)
        self.panel.importFile.connect(self.choose_pdfs)
        self.set_panel_width()
        self.message = label("", 13, True, "#226255")
        self.message.setStyleSheet("background:#e3f5ed;padding:7px 20px;color:#165c50;")
        self.message.setWordWrap(True)
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.hide()
        shell.addWidget(self.message)
        self.clear_msg = QTimer(self)
        self.clear_msg.setSingleShot(True)
        self.clear_msg.timeout.connect(self.message.hide)
        QShortcut(QKeySequence("Ctrl+K"), self, activated=self.search.setFocus)
        QShortcut(QKeySequence("Ctrl+O"), self, activated=self.choose_pdfs)
        QShortcut(QKeySequence("Ctrl+N"), self, activated=self.open_new_map_dialog)
        QShortcut(QKeySequence("Esc"), self, activated=self.escape)
        self.rebuild()
        self.restore_start()
        if self.pending_jobs():
            self.notify("有未完成的任务，点击「任务」继续。", 0)

    def build_header(self):
        head, row = box(gap=9, margins=(18, 0, 18, 0), name="header")
        head.setFixedHeight(64)
        logo = label("")
        logo.setPixmap(icon("logo", GREEN, 32).pixmap(QSize(32, 32)))
        row.addWidget(logo)
        row.addWidget(label("CiteLineage", 24, True))
        row.addSpacing(12)
        row.addWidget(line(True))
        row.addSpacing(4)
        self.scope = button("全部文献", "down", tip="切换阅读地图或视图范围", size=14)
        self.scope.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        self.scope.setStyleSheet("font-size:15px;font-weight:600;padding:6px 11px;")
        self.scope.clicked.connect(self.scope_menu)
        row.addWidget(self.scope)
        self.new_map_btn = button(
            " 新建地图",
            "new_map",
            "选定本地、文献库或在线论文创建独立阅读地图  Ctrl+N",
            "outline",
            16,
            GREEN,
        )
        self.new_map_btn.setFixedHeight(35)
        self.new_map_btn.setStyleSheet("padding:5px 12px;font-weight:600;")
        self.new_map_btn.clicked.connect(self.open_new_map_dialog)
        row.addWidget(self.new_map_btn)
        row.addStretch(1)
        search, field = box(gap=8, margins=(11, 0, 9, 0), name="searchbox")
        search.setMinimumWidth(200)
        search.setMaximumWidth(390)
        search.setFixedHeight(37)
        search_icon = label("")
        search_icon.setPixmap(icon("search", GRAY, 18).pixmap(QSize(18, 18)))
        field.addWidget(search_icon)
        self.search = QLineEdit()
        self.search.setClearButtonEnabled(True)
        self.search.setPlaceholderText("题名、作者、编号或 正文:关键词")
        self.search.textChanged.connect(self.search_changed)
        self.search.returnPressed.connect(self.open_match)
        field.addWidget(self.search, 1)
        field.addWidget(label("Ctrl K", 12, color=GRAY))
        row.addWidget(search, 4)
        row.addStretch(1)
        self.online = button("在线检索", "search", size=16)
        self.online.setEnabled(self.provider is not None)
        self.online.setToolTip("检索外部文献库" if self.provider is not None else "尚未接入在线检索服务")
        self.online.clicked.connect(lambda: self.discover("search"))
        row.addWidget(self.online)
        self.upload = button(" 导入论文", "plus", "导入一个或多个 PDF  Ctrl+O", "primary", 18, "white")
        self.upload.setFixedHeight(37)
        self.upload.clicked.connect(self.choose_pdfs)
        row.addWidget(self.upload)
        return head

    def build_rail(self):
        rail, column = box(True, 12, (9, 16, 9, 16), "rail")
        rail.setFixedWidth(65)
        self.nav = {}
        for mode, symbol, title in [
            ("graph", "graph", "文献地图"),
            ("library", "book", "文献库"),
            ("favorites", "bookmark", "收藏"),
            ("recent", "history", "最近浏览"),
        ]:
            control = button(symbol=symbol, tip=title, size=23)
            control.setFixedSize(46, 44)
            control.setCheckable(True)
            control.clicked.connect(lambda checked, m=mode: self.switch(m))
            column.addWidget(control)
            self.nav[mode] = (control, symbol)
        column.addStretch()
        self.settings_btn = button(symbol="settings", tip="显示与账户设置", size=22)
        self.settings_btn.setFixedSize(46, 44)
        self.settings_btn.clicked.connect(self.preferences)
        column.addWidget(self.settings_btn)
        return rail

    def build_center(self):
        center, column = box(True, name="canvas")
        bar, row = box(gap=23, margins=(24, 0, 15, 0), name="tabbar")
        bar.setFixedHeight(60)
        self.map_tab = button("文献地图", style="tab")
        self.list_tab = button("列表", style="tab")
        for tab in (self.map_tab, self.list_tab):
            tab.setCheckable(True)
            tab.setFixedHeight(59)
            row.addWidget(tab)
        self.map_tab.clicked.connect(lambda: self.switch("graph"))
        self.list_tab.clicked.connect(lambda: self.switch("library"))
        self.list_title = label("", 17, True)
        row.addWidget(self.list_title)
        row.addStretch()
        self.all_papers = button("显示全部", style="link")
        self.all_papers.clicked.connect(self.reset_view)
        row.addWidget(self.all_papers)
        self.tasks_btn = button("任务", tip="查看进度、继续任务或重试失败项")
        self.tasks_btn.clicked.connect(self.show_tasks)
        row.addWidget(self.tasks_btn)
        self.funnel = button(symbol="filter", tip="筛选文献", size=19)
        self.funnel.clicked.connect(self.filter_menu)
        row.addWidget(self.funnel)
        column.addWidget(bar)
        column.addWidget(line())
        self.stack = QStackedWidget()
        column.addWidget(self.stack, 1)
        self.graph = CitationMap(self.preset)
        self.graph.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.graph.customContextMenuRequested.connect(self.graph_menu)
        self.graph.show_names = self.prefs.get("show_names", True)
        self.graph.nodeClicked.connect(lambda key: self.select((key,)))
        self.graph.edgeClicked.connect(lambda a, b: self.select((a, b)))
        self.graph.focused.connect(self.focus_paper)
        self.graph.positionsEdited.connect(self._persist_layout)
        self.stack.addWidget(self.graph)
        self.listing = QListWidget()
        self.listing.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.listing.customContextMenuRequested.connect(self.list_menu)
        self.listing.setWordWrap(True)
        self.listing.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.listing.itemClicked.connect(self.activate_item)
        self.listing.itemActivated.connect(self.activate_item)
        self.listing.itemDoubleClicked.connect(
            lambda item: self.focus_paper(item.data(Qt.ItemDataRole.UserRole))
        )
        self.stack.addWidget(self.listing)

        self.footer, tools = box(margins=(20, 8, 22, 16))
        zoom, controls = box(gap=2, margins=(3, 2, 3, 2), name="zoom")
        self.zoom_value = button("100%", tip="恢复默认视图")
        self.zoom_value.setFixedWidth(66)
        self.zoom_value.clicked.connect(self.graph.fit)
        self.graph.zoomed.connect(lambda n: self.zoom_value.setText(f"{n}%"))
        for symbol, tip, factor in [("minus", "缩小", 1 / 1.2), ("plus", "放大", 1.2)]:
            control = button(symbol=symbol, tip=tip, size=17)
            control.clicked.connect(lambda checked, f=factor: self.graph.scale_by(f))
            controls.addWidget(control)
            if symbol == "minus":
                controls.addWidget(self.zoom_value)
        controls.addWidget(line(True))
        fit = button(symbol="fit", tip="按辐射状拓扑重新排列并适应窗口", size=18)
        fit.clicked.connect(self.rearrange_layout)
        controls.addWidget(fit)
        tools.addWidget(zoom)
        tools.addStretch()
        tools.addWidget(label("被引方", 14, color=GRAY))
        arrow = label("")
        arrow.setPixmap(icon("arrow", GRAY, 21).pixmap(QSize(21, 21)))
        tools.addSpacing(7)
        tools.addWidget(arrow)
        tools.addSpacing(7)
        tools.addWidget(label("引用方", 14, color=GRAY))
        column.addWidget(self.footer)
        return center

    def _current_map(self) -> dict | None:
        if not self.active_map:
            return None
        return next((m for m in self.maps if m["id"] == self.active_map), None)

    def _persist_layout(self):
        if self.focus or self.filter != "all":
            return
        exported = self.graph.export_positions()
        current = self._current_map()
        if current is not None:
            current["positions"] = exported
        else:
            self.prefs["global_positions"] = exported
        self.save_prefs()

    def rearrange_layout(self):
        current = self._current_map()
        if not self.focus and self.filter == "all":
            if current is not None:
                current["positions"] = {}
            else:
                self.prefs.pop("global_positions", None)
            self.save_prefs()
        if self.filter == "演进":
            self.graph.timeline()
        else:
            self.graph.arrange()

    def _register_in_active_map(self, paper_ids: list[str], *, reset_positions: bool = True, map_id=None):
        if map_id is None:
            map_id = getattr(self, "completion_map", self.active_map)
        current = next((m for m in self.maps if m["id"] == map_id), None)
        if current is None:
            if reset_positions:
                self.prefs.pop("global_positions", None)
            return
        changed = False
        for pid in paper_ids:
            if pid in self.library.papers and pid not in current["papers"]:
                current["papers"].append(pid)
                changed = True
        if changed and reset_positions:
            current["positions"] = {}
        if changed:
            self.save_prefs()

    def register_references(self, origin, seed, ids):
        # Only replace nodes added by this seed on this map. Never remove a shared paper.
        current = next((m for m in self.maps if m["id"] == origin), None)
        if current is not None:
            history = self.prefs.setdefault("reference_groups", {}).setdefault(origin, {})
            previous = set(history.get(seed, []))
            owned = {k for group in history.values() for k in group}
            manual = set(current["papers"]) - owned
            history[seed] = [k for k in ids if k not in manual]
            keep = {current["seed"], seed, *self.favorites, *history}
            keep.update(k for group in history.values() for k in group)
            for k in previous - keep:
                if k in current["papers"]:
                    current["papers"].remove(k)
                    current["positions"].pop(k, None)
            self.save_prefs()
        self._register_in_active_map([seed, *ids], map_id=origin)

    def _replace_paper_id_in_maps(self, old_id: str, new_id: str):
        if old_id == new_id:
            return
        for groups in self.prefs.get("reference_groups", {}).values():
            if old_id in groups:
                groups.setdefault(new_id, []).extend(groups.pop(old_id))
            for seed, members in groups.items():
                groups[seed] = [new_id if k == old_id else k for k in members]
        for entry in self.maps:
            if entry["seed"] == old_id:
                entry["seed"] = new_id
            updated: list[str] = []
            for k in entry["papers"]:
                mapped = new_id if k == old_id else k
                if mapped not in updated:
                    updated.append(mapped)
            entry["papers"] = updated
            if old_id in entry["positions"]:
                coords = entry["positions"].pop(old_id)
                entry["positions"].setdefault(new_id, coords)
            entry["selection"] = [new_id if k == old_id else k for k in entry.get("selection", [])]

    def create_saved_map(self, name: str, seed_id: str, paper_ids: list[str]) -> dict:
        ordered = [seed_id, *[k for k in paper_ids if k != seed_id and k in self.library.papers]]
        map_id = "map-" + sha256(f"{name}:{seed_id}:{time_ns()}".encode()).hexdigest()[:16]
        record = {
            "id": map_id,
            "name": " ".join(name.split()).strip() or self.library.papers[seed_id].title[:64],
            "seed": seed_id,
            "papers": ordered,
            "positions": {},
            "selection": [seed_id],
        }
        self.maps.insert(0, record)
        self.active_map = map_id
        self.focus = ""
        self.filter = "all"
        self.save_prefs()
        self.switch("graph")
        self.rebuild()
        self.select((seed_id,))
        return record

    def switch_map(self, map_id: str):
        if map_id and not any(m["id"] == map_id for m in self.maps):
            return
        self.active_map = map_id
        self.focus = ""
        self.filter = "all"
        self.save_prefs()
        self.switch("graph")
        self.rebuild()
        self.restore_start()

    def open_new_map_dialog(self):
        if self.worker:
            self.notify("请等待当前任务完成后再新建地图。")
            return
        choice = choose_new_map(self, self.library, self.provider)
        if choice is None:
            return
        self.apply_new_map_choice(choice)

    def apply_new_map_choice(self, choice: NewMapChoice):
        if choice.source == "library":
            seed_id = choice.paper_id
            if seed_id not in self.library.papers:
                return
            members = [seed_id]
            if choice.include_neighbors:
                members.extend(self.library.neighbors(seed_id))
            created = self.create_saved_map(choice.name, seed_id, members)
            self.notify(f"已创建阅读地图「{created['name']}」（共 {len(members)} 篇论文）。")
            if choice.fetch_references:
                self.discover("references", seed_id)
            return

        if choice.source == "online" and choice.record is not None:
            (seed_id,) = self.library.add_records([choice.record])
            created = self.create_saved_map(choice.name, seed_id, [seed_id])
            self.notify(f"已以《{choice.record.title}》为核心创建地图「{created['name']}」。")
            if choice.fetch_references and self.provider is not None:
                self.discover("references", seed_id)
            return

        if choice.source == "local" and choice.pdf_path is not None:
            incoming = self.library.stage()
            pdf_path = choice.pdf_path

            def complete(ids):
                self.library = incoming.publish()
                seed_id = ids[-1]
                paper = self.library.papers[seed_id]
                final_name = (
                    paper.title[:64] if choice.name == pdf_path.stem[:64] and paper.title else choice.name
                )
                members = [seed_id]
                members.extend(self.library.neighbors(seed_id))
                created = self.create_saved_map(final_name, seed_id, members)
                self.notify(f"已导入种子论文并创建地图「{created['name']}」。")
                if choice.fetch_references:
                    self.discover("references", seed_id)

            self.start_task(
                "正在导入种子 PDF 并构建地图…",
                lambda progress: incoming.import_pdfs([pdf_path]),
                complete,
            )

    def rename_active_map(self):
        current = self._current_map()
        if current is None:
            return
        name, ok = QInputDialog.getText(self, "重命名阅读地图", "输入新的地图名称", text=current["name"])
        if ok and name.strip():
            current["name"] = " ".join(name.split()).strip()[:64]
            self.save_prefs()
            self.rebuild()

    def delete_active_map(self):
        current = self._current_map()
        if current is None:
            return
        self.prefs.get("reference_groups", {}).pop(current["id"], None)
        removed_name = current["name"]
        self.maps = [m for m in self.maps if m["id"] != current["id"]]
        self.prefs["maps"] = self.maps
        self.active_map = ""
        self.focus = ""
        self.save_prefs()
        self.rebuild()
        self.restore_start()
        self.notify(f"已移除地图视图「{removed_name}」（论文与分析记录仍保留在文献库中）。")

    def set_panel_width(self):
        self.panel.setFixedWidth(max(346, min(482, round(self.width() * 0.342))))

    def resizeEvent(self, event):
        if hasattr(self, "panel"):
            self.set_panel_width()
        super().resizeEvent(event)

    def notify(self, message, duration=5000):
        self.clear_msg.stop()
        self.message.setText(message)
        self.message.show()
        if duration:
            self.clear_msg.start(duration)

    def _valid_saved_selection(self, raw_sel) -> tuple:
        if not isinstance(raw_sel, list) or not raw_sel:
            return ()
        if len(raw_sel) == 1 and raw_sel[0] in self.graph.papers:
            return (raw_sel[0],)
        if len(raw_sel) == 2 and all(k in self.graph.papers for k in raw_sel):
            pair = (raw_sel[0], raw_sel[1])
            if any((e.source, e.target) == pair for e in self.graph.edges):
                return pair
        return ()

    def restore_start(self):
        current = self._current_map()
        if current is not None:
            saved_sel = self._valid_saved_selection(current.get("selection"))
            if saved_sel:
                self.select(saved_sel, remember=False)
                return
            if current["seed"] in self.graph.papers:
                self.select((current["seed"],), remember=False)
                return
        else:
            saved_global = self._valid_saved_selection(self.prefs.get("global_selection"))
            if saved_global:
                self.select(saved_global, remember=False)
                return

        edge = next((e for e in self.graph.edges if e.located and any(i["claims"] for i in e.items)), None)
        if edge:
            self.select((edge.source, edge.target), remember=False)
        elif self.graph.papers:
            self.select((next(iter(self.graph.papers)),), remember=False)
        else:
            self.clear_selection()

    def save_prefs(self):
        self.prefs["show_names"] = self.graph.show_names
        self.prefs["maps"] = self.maps
        self.prefs["active_map"] = self.active_map
        self.library.db.save_preferences(self.prefs)

    def preferences(self):
        menu = QMenu(self)
        account = menu.addAction("检索与账户设置 (.env)…")
        menu.addSeparator()
        action = menu.addAction("显示作者与年份")
        action.setCheckable(True)
        action.setChecked(self.graph.show_names)
        reset = menu.addAction("重置当前地图辐射布局")
        clear = menu.addAction("清空浏览记录")
        anchor = self.sender() or self.settings_btn
        result = menu.exec(anchor.mapToGlobal(anchor.rect().topRight()))
        if result == account:
            self.open_account_settings()
            return
        if result == action:
            self.graph.show_names = action.isChecked()
            self.graph.update()
        elif result == reset:
            self.rearrange_layout()
            return
        elif result == clear:
            self.recent.clear()
            if self.mode == "recent":
                self.render_list()
        self.save_prefs()

    def open_account_settings(self):
        if self.worker:
            self.notify("请等待当前任务完成后再修改设置。")
            return
        if not edit_env_settings(self, self.env_path, self.library.storage):
            return
        self.provider = create_provider(self.env_path, storage=self.library.storage, prefer_file=True)
        if isinstance(self.provider, AcademicProvider):
            self.downloader = PaperDownloader(self.provider.config, provider=self.provider)
        else:
            self.downloader = PaperDownloader(
                env_path=self.env_path, storage=self.library.storage, prefer_file=True
            )
        self.online.setEnabled(self.provider is not None)
        self.online.setToolTip("检索外部文献库" if self.provider is not None else "尚未接入在线检索服务")
        self.panel.discovery_enabled = self.provider is not None
        self.panel.downstream_enabled = callable(getattr(self.provider, "citations", None))
        self.panel.download_enabled = self.downloader is not None
        if self.selection:
            self.select(self.selection, remember=False)
        self.notify(f"账户与检索配置已保存至 {self.env_path.name}。")

    def filter_menu(self):
        menu = QMenu(self)
        options = {"all": "当前范围全部", "full": "仅有全文", "analyzed": "仅已分析的引用", "saved": "仅收藏"}
        options.update(
            {"演进": "技术演进 · 沿用与改动", "沿用": "沿用", "改动": "改动", "对比": "对比", "背景": "背景"}
        )
        for key, text in options.items():
            action = menu.addAction(text)
            action.setData(key)
            action.setCheckable(True)
            action.setChecked(self.filter == key)
        result = menu.exec(self.funnel.mapToGlobal(self.funnel.rect().bottomLeft()))
        if result:
            self.filter = result.data()
            self.focus = ""
            self.rebuild()

    def scope_menu(self):
        menu = QMenu(self)
        all_act = menu.addAction(f"全部文献  ({len(self.library.papers)} 篇)")
        all_act.setCheckable(True)
        all_act.setChecked(not self.active_map and not self.focus)
        all_act.setData(("map", ""))

        if self.maps:
            menu.addSeparator()
            for entry in self.maps:
                act = menu.addAction(f"{entry['name']}  ({len(entry['papers'])} 篇)")
                act.setCheckable(True)
                act.setChecked(entry["id"] == self.active_map and not self.focus)
                act.setData(("map", entry["id"]))

        menu.addSeparator()
        create_act = menu.addAction("新建阅读地图…")
        create_act.setData(("new", ""))
        current = self._current_map()
        if current is not None:
            rename_act = menu.addAction("重命名当前地图…")
            rename_act.setData(("rename", ""))
            delete_act = menu.addAction("移除当前地图（保留文献）")
            delete_act.setData(("delete", ""))

        visible_papers = list(self.graph.papers.items())[:14]
        if visible_papers:
            menu.addSeparator()
            for key, paper in visible_papers:
                title = self.preset.aliases.get(key, paper.title).replace("\n", " ")[:42]
                menu.addAction(f"聚焦 · {title}").setData(("focus", key))

        selected = menu.exec(self.scope.mapToGlobal(self.scope.rect().bottomLeft()))
        if not selected or not selected.data():
            return
        kind, payload = selected.data()
        if kind == "map":
            self.switch_map(payload)
        elif kind == "new":
            self.open_new_map_dialog()
        elif kind == "rename":
            self.rename_active_map()
        elif kind == "delete":
            self.delete_active_map()
        elif kind == "focus" and payload:
            self.focus_paper(payload)

    def reset_view(self):
        self.filter = "all"
        self.focus = ""
        self.switch("graph")
        self.rebuild()

    def rebuild(self):
        self.graph.route = set()
        papers = self.library.papers.copy()
        edges = self.library.edges
        current = self._current_map()
        seed_id = ""
        saved_positions = None

        if current is not None:
            valid = [k for k in current["papers"] if k in papers]
            current["papers"] = valid
            allowed = set(valid)
            papers = {k: v for k, v in papers.items() if k in allowed}
            seed_id = current["seed"] if current["seed"] in papers else (valid[0] if valid else "")
            saved_positions = current.get("positions") or None
        else:
            saved_positions = self.prefs.get("global_positions") or None

        edges = [e for e in edges if e.source in papers and e.target in papers]
        if self.filter in ("沿用", "改动", "对比", "背景", "演进"):
            types = {"沿用", "改动"} if self.filter == "演进" else {self.filter}
            edges = [
                e
                for e in edges
                if e.located
                and papers[e.source].has_fulltext
                and papers[e.target].has_fulltext
                and any(c["relation"] in types for item in e.items for c in item["claims"])
            ]
            keep = {key for e in edges for key in (e.source, e.target)}
            papers = {k: v for k, v in papers.items() if k in keep}
        if self.filter == "analyzed":
            edges = [e for e in edges if e.located and any(row["claims"] for row in e.items)]
            keep = {key for e in edges for key in (e.source, e.target)}
            papers = {k: v for k, v in papers.items() if k in keep}
        if self.filter == "full":
            papers = {k: v for k, v in papers.items() if v.has_fulltext}
        if self.filter == "saved":
            papers = {k: v for k, v in papers.items() if k in self.favorites}
        if self.focus and self.focus in papers:
            keep = {self.focus}
            for e in edges:
                if self.focus in (e.source, e.target) and e.source in papers and e.target in papers:
                    keep.update((e.source, e.target))
            papers = {k: v for k, v in papers.items() if k in keep}
        else:
            self.focus = ""

        edges = [e for e in edges if e.source in papers and e.target in papers]
        use_saved = saved_positions if (not self.focus and self.filter == "all") else None
        self.graph.populate(papers, edges, self.focus, seed=seed_id, saved_positions=use_saved)
        if self.filter == "演进":
            self.graph.timeline()
        self.graph.empty_message = (
            "此范围内暂无论文" if self.library.papers else "导入 PDF、在线检索或点击左上角“新建地图”开始探索"
        )

        if self.focus:
            raw_title = "聚焦 · " + self.preset.aliases.get(self.focus, self.library.papers[self.focus].title)
        elif current is not None:
            raw_title = current["name"]
        else:
            raw_title = "全部文献"
        raw_title = raw_title.replace("\n", " ")
        self.scope.setText(self.scope.fontMetrics().elidedText(raw_title, Qt.TextElideMode.ElideRight, 210))
        self.funnel.setIcon(icon("filter", GREEN if self.filter != "all" else INK, 19))
        self.all_papers.setText("返回当前地图" if current is not None else "显示全部")
        self.all_papers.setVisible(bool(self.focus or self.filter != "all"))
        if any(key not in papers for key in self.selection):
            self.clear_selection()
        self.switch(self.mode, clear_search=False)

    def switch(self, mode, clear_search=True):
        if clear_search and self.search.text():
            self.search.blockSignals(True)
            self.search.clear()
            self.search.blockSignals(False)
        self.mode = mode
        is_graph = mode == "graph"
        self.stack.setCurrentIndex(0 if is_graph else 1)
        self.footer.setVisible(is_graph)
        for key, (control, symbol) in self.nav.items():
            control.setChecked(key == mode)
            control.setIcon(icon(symbol, GREEN if key == mode else INK, 23))
        self.map_tab.setChecked(is_graph)
        self.list_tab.setChecked(mode != "graph")
        self.list_title.setText(
            {"favorites": "收藏", "recent": "最近浏览", "search": "搜索结果"}.get(mode, "")
        )
        self.list_title.setVisible(mode in {"favorites", "recent", "search"})
        if not is_graph:
            self.render_list()

    def search_changed(self, text):
        self.switch("search" if text.strip() else "graph", False)

    def render_list(self):
        self.listing.clear()
        papers = self.graph.papers
        keys = list(papers)
        if self.mode == "favorites":
            keys = [k for k in self.favorites if k in papers]
        if self.mode == "recent":
            keys = [k for k in self.recent if k in papers]
        query = self.search.text().strip().casefold()
        text_mode = query.startswith(("正文:", "正文："))
        hits = self.library.db.search_text(query[3:]) if text_mode else {}
        for key in keys:
            if text_mode and key not in hits:
                continue
            paper = papers[key]
            if (
                not text_mode
                and query
                and query
                not in (
                    paper.title
                    + " "
                    + authors(paper)
                    + " "
                    + paper.external_id
                    + " "
                    + self.preset.aliases.get(key, "")
                ).casefold()
            ):
                continue
            detail = paper.content_label
            if key in self.favorites:
                detail += "   ·   已收藏"
            item = QListWidgetItem(paper.title + "\n" + authors(paper) + "     ·     " + detail)
            item.setData(Qt.ItemDataRole.UserRole, key)
            item.setFont(font(15))
            item.setToolTip(hits.get(key, paper.title))
            self.listing.addItem(item)
        if not self.listing.count():
            empty = QListWidgetItem(
                {
                    "favorites": "还没有收藏的论文",
                    "recent": "暂无浏览记录",
                    "search": "当前视图没有匹配结果",
                }.get(self.mode, "此范围内暂无文献")
            )
            empty.setFlags(Qt.ItemFlag.NoItemFlags)
            self.listing.addItem(empty)

    def open_match(self):
        if self.listing.count():
            self.activate_item(self.listing.item(0))

    def activate_item(self, item):
        key = item.data(Qt.ItemDataRole.UserRole)
        if key:
            self.select((key,))

    def focus_paper(self, key):
        if key not in self.library.papers:
            return
        current = self._current_map()
        if current is not None and key not in current["papers"]:
            self.active_map = ""
        self.focus = key
        self.filter = "all"
        self.switch("graph")
        self.rebuild()
        self.select((key,))

    def bookmark(self, key):
        if key in self.favorites:
            self.favorites.remove(key)
        else:
            self.favorites.insert(0, key)
        self.save_prefs()
        self.select((key,), remember=False)
        if self.filter == "saved":
            self.rebuild()
        elif self.mode != "graph":
            self.render_list()

    def select(self, selection, remember=True):
        if not selection or any(k not in self.library.papers for k in selection):
            return
        if any(k not in self.graph.papers for k in selection):
            current = self._current_map()
            if current is not None and any(k not in current["papers"] for k in selection):
                self.active_map = ""
            self.reset_view()
        if len(selection) == 1:
            key = selection[0]
            self.panel.show_paper(self.library, self.library.papers[key], key in self.favorites)
        else:
            edge = next((e for e in self.library.edges if (e.source, e.target) == selection), None)
            if not edge:
                return
            self.panel.show_edge(self.library, edge)
        if remember:
            for key in selection:
                if key in self.recent:
                    self.recent.remove(key)
                self.recent.insert(0, key)
            del self.recent[40:]
            current = self._current_map()
            if current is not None:
                current["selection"] = list(selection)
            else:
                self.prefs["global_selection"] = list(selection)
            self.save_prefs()
        self.selection = selection
        self.graph.selected = selection
        self.graph.update()
        self.panel.show()

    def clear_selection(self):
        self.selection = self.graph.selected = ()
        self.panel.hide()
        self.graph.update()

    def escape(self):
        if self.graph.route:
            self.graph.route = set()
            self.graph.update()
            return
        if self.search.text():
            self.search.clear()
        elif self.panel.isVisible():
            self.clear_selection()
        else:
            self.reset_view()

    def open_lineage(self, target, source):
        if target not in self.graph.papers:
            self.notify("该论文不在当前地图范围中。")
            return
        dialog = LineageDialog(self, self.graph.papers, self.graph.edges, target, source)
        accepted = dialog.exec()
        if accepted and dialog.route:
            self.switch("graph")
            self.graph.route = dialog.route
            self.graph.update()
            self.notify("已突出显示所选技术路线，按 Esc 取消高亮。")
        if accepted and dialog.selected:
            self.select(dialog.selected)
        dialog.deleteLater()

    def open_reading(self, source, target, item):
        dialog = ReadingDialog(self, source, target, item)
        dialog.exec()
        dialog.deleteLater()

    def graph_menu(self, pos):
        picked = self.graph.pick(pos)
        if picked:
            self.paper_menu(picked, self.graph.mapToGlobal(pos))

    def list_menu(self, pos):
        item = self.listing.itemAt(pos)
        if item and item.data(Qt.ItemDataRole.UserRole):
            self.paper_menu((item.data(Qt.ItemDataRole.UserRole),), self.listing.viewport().mapToGlobal(pos))

    def paper_menu(self, picked, where):
        if self.worker:
            self.notify("后台任务进行中，仍可单击查看论文。")
            return
        pid = picked[0]
        paper = self.library.papers[pid]
        menu = QMenu(self)
        actions = {}

        def add(text, fn, enabled=True):
            act = menu.addAction(text)
            act.setEnabled(enabled)
            actions[act] = fn

        if len(picked) == 2:
            add("查看引用依据", lambda: self.select(picked))
            add("删除引用关系", lambda: self.remove_item(*picked))
        else:
            add("查看论文信息", lambda: self.select((pid,)))
            add(
                "阅读原文", lambda: self.open_reading(paper, None, None), bool(paper.paragraphs or paper.path)
            )
            add("打开网络来源", lambda: self.open_source(paper))
            add("取消收藏" if pid in self.favorites else "加入收藏", lambda: self.bookmark(pid))
            menu.addSeparator()
            add(
                "查找参考文献",
                lambda: self.discover("references", pid),
                bool(self.provider or paper.references),
            )
            add(
                "查找引用本文的论文",
                lambda: self.discover("citations", pid),
                callable(getattr(self.provider, "citations", None)),
            )
            add("下载全文", lambda: self.download_paper(pid), self.downloader is not None)
            add("重新匹配在线论文", lambda: self.match_paper(pid), self.provider is not None)
            add("编辑论文信息", lambda: self.change_record(pid, edit_record(self, paper.record())))
            add("关联本地 PDF", lambda: self.bind_pdf(pid))
            add("重新解析 PDF", lambda: self.bind_pdf(pid, True), bool(paper.path))
            menu.addSeparator()
            add("从当前地图移除", lambda: self.remove_from_map(pid), bool(self.active_map))
            add("从文献库删除", lambda: self.remove_item(pid))
        chosen = menu.exec(where)
        if chosen in actions:
            try:
                actions[chosen]()
            except Exception as exc:
                QMessageBox.warning(self, "操作未完成", str(exc))

    def open_source(self, paper):
        kind, _, value = paper.external_id.partition(":")
        urls = {
            "arxiv": "https://arxiv.org/abs/",
            "doi": "https://doi.org/",
            "pmid": "https://pubmed.ncbi.nlm.nih.gov/",
            "pmcid": "https://pmc.ncbi.nlm.nih.gov/articles/",
            "openalex": "https://openalex.org/",
            "s2": "https://www.semanticscholar.org/paper/",
        }
        url = (
            urls[kind] + quote(value)
            if kind in urls
            else "https://openalex.org/works?search=" + quote(paper.title)
        )
        QDesktopServices.openUrl(QUrl(url))

    def change_record(self, pid, rec):
        if not rec:
            return
        if (
            self.library.papers[pid].title != rec.title
            and QMessageBox.question(
                self, "更新标题", "标题变化将重新定位指向该论文的引文，原有相关分析可能失效。继续？"
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        self.library.edit_record(pid, rec)
        self.rebuild()
        self.select((pid,))

    def match_paper(self, pid):
        query, ok = QInputDialog.getText(
            self, "重新匹配", "输入标题或标识符", text=self.library.papers[pid].title
        )
        if not ok or not query.strip():
            return

        def complete(records):
            if not records:
                self.notify("没有匹配结果。")
                return
            choices = [f"{r.title} · {r.author} {r.year} · {r.external_id}" for r in records]
            name, ok = QInputDialog.getItem(
                self, "重新匹配", "选择正确的题录，保留已关联的 PDF", choices, 0, False
            )
            if ok:
                self.change_record(pid, records[choices.index(name)])

        self.start_task(
            "正在匹配论文…",
            lambda progress: lookup(self.provider, "search", query),
            complete,
            discard_on_cancel=True,
        )

    def bind_pdf(self, pid, refresh=False):
        p = self.library.papers[pid]
        path = p.path if refresh else QFileDialog.getOpenFileName(self, "关联本地 PDF", "", "PDF (*.pdf)")[0]
        if not path:
            return
        if not Path(path).is_file():
            raise ValueError("文件已移动，请重新关联。")
        if (
            QMessageBox.question(
                self,
                "核对文件",
                f"《{p.title}》\n{path}\n请确认文件对应此论文。正文变化后会重新定位引文并清除相关旧分析。",
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        incoming = self.library.stage()

        def complete(new):
            self.library = incoming.publish()
            self.remap(pid, new)
            self.reset_view()
            self.select((new,))
            self.notify("已更新论文正文。")

        self.start_task("正在解析 PDF…", lambda progress: incoming.attach_pdf(pid, Path(path)), complete)

    def remove_from_map(self, pid):
        current = self._current_map()
        if not current:
            return
        if len(current["papers"]) == 1:
            if (
                QMessageBox.question(self, "移除最后一篇", "同时移除此地图视图？文献库保留。")
                == QMessageBox.StandardButton.Yes
            ):
                self.delete_active_map()
            return
        current["papers"].remove(pid)
        for members in self.prefs.get("reference_groups", {}).get(current["id"], {}).values():
            if pid in members:
                members.remove(pid)
        if current["seed"] == pid:
            current["seed"] = current["papers"][0]
        current["positions"].pop(pid, None)
        current["selection"] = []
        self.clear_selection()
        self.save_prefs()
        self.reset_view()

    def remove_item(self, pid, target=None):
        msg = (
            (
                "从共享文献库和所有地图删除《"
                + self.library.papers[pid].title
                + "》及其连线和分析？保留 PDF 文件。"
            )
            if target is None
            else "删除这条引用及分析？所有地图均受影响，自动匹配也将忽略此关系。"
        )
        if (
            QMessageBox.question(
                self,
                "确认删除",
                msg,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        self.library.remove(pid, target)
        if target is None:
            for group in (self.favorites, self.recent, self.prefs.get("global_selection", [])):
                if pid in group:
                    group.remove(pid)
            for groups in self.prefs.get("reference_groups", {}).values():
                groups.pop(pid, None)
                for members in groups.values():
                    if pid in members:
                        members.remove(pid)
            self.maps = _clean_saved_maps(self.maps, self.library.papers)
            if not self._current_map():
                self.active_map = ""
        self.clear_selection()
        self.save_prefs()
        self.reset_view()

    def discover(self, mode: Mode, seed: str = ""):
        """关键词检索走候选勾选；参考文献可手动或按规则筛选，下游查询返回直接引用种子的论文。"""
        if self.worker:
            self.notify("已有任务正在运行，请稍候。")
            return
        if mode in ("quick", "fulltexts"):
            self.collect_fulltexts(seed, top_k=3 if mode == "quick" else DEFAULT_TOP_K, quick=mode == "quick")
            return
        if mode == "references" and seed in self.library.papers:
            paper = self.library.papers[seed]
            if paper.references or self.downloader is not None:
                self.extract_paper_references(seed)
                return
        if self.provider is None:
            self.notify("检索服务未配置。")
            return
        if mode == "search":
            query, ok = QInputDialog.getText(
                self, "在线检索", "输入关键词、论文标题或 DOI", text=self.search.text().strip()
            )
            if not ok or not query.strip():
                return
        else:
            query = self.library.papers[seed].record()
        titles = {"search": "在线检索", "references": "查找参考文献", "citations": "引用本文的论文（下游）"}
        limit = 20
        if mode == "citations":
            limit, ok = QInputDialog.getInt(self, "查找引用本文的论文", "最多返回篇数", 20, 1, 100)
            if not ok:
                return

        def complete(records):
            self.message.hide()
            if not records:
                self.notify("没有找到符合条件的论文。")
                return
            chosen = choose_records(self, records, titles[mode])
            if not chosen:
                return
            ids = self.library.add_records(chosen, mode, seed)
            if not ids:
                self.notify("已跳过种子论文本身。")
                return
            self._register_in_active_map([*([seed] if seed else []), *ids])
            if self.active_map == self.completion_map:
                self.reset_view()
                self.select((seed or ids[0],))
            else:
                self.rebuild()
            self.notify("已加入所选题录。虚线表示尚未从原文核对的引用。")

        self.start_task(
            "正在检索文献…",
            lambda progress: lookup(self.provider, mode, query, limit=limit),
            complete,
            discard_on_cancel=True,
        )

    def collect_fulltexts(self, seed_id: str, *, top_k: int = DEFAULT_TOP_K, quick: bool = False):
        """若主论文尚无 PDF 则先自动下载全文，随后解析末尾全部 References，用内置 API 选前 15 篇上图，其余缓存。"""
        if self.worker or seed_id not in self.library.papers:
            return
        orig_seed_id = seed_id
        dest_dir = self.library.storage / "Downloads"
        incoming = self.library.stage()
        deepseek_key = (
            ""
            if quick
            else load_env_values(self.env_path, storage=self.library.storage, prefer_file=True).get(
                "DEEPSEEK_API_KEY", ""
            )
        )
        if deepseek_key and self.isVisible():
            choice = QMessageBox.question(
                self,
                "自动获取全文",
                "是否使用 DeepSeek 校准与筛选？将发送题录、引文和候选正文节选，按用量收费。选择“否”仅使用本地规则和在线检索。",
                QMessageBox.StandardButton.Yes
                | QMessageBox.StandardButton.No
                | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.No,
            )
            if choice == QMessageBox.StandardButton.Cancel:
                return
            if choice == QMessageBox.StandardButton.No:
                deepseek_key = ""
        elif not quick and self.isVisible():
            typed_key, ok = QInputDialog.getText(
                self,
                "智能解析末尾 References",
                "填写 DeepSeek API Key 可由大模型精准完成参考文献语义切分与前 15 篇重要性评选\n"
                "（填写后自动保存至本地 .env；若留空点击确定则使用本地去噪规则解析）：",
                QLineEdit.EchoMode.Password,
            )
            if not ok:
                return
            if typed_key.strip():
                deepseek_key = typed_key.strip()
                save_env_file(self.env_path, {"DEEPSEEK_API_KEY": deepseek_key})
        acad = self.provider if isinstance(self.provider, AcademicProvider) else None

        def work(progress):
            cur_seed = orig_seed_id
            if not quick:
                incoming.refresh_pdf_content(cur_seed)
            paper = incoming.papers[cur_seed]

            if not paper.references and self.downloader is not None:
                progress("正在自动下载主论文 PDF 以读取末尾 References…")
                try:
                    dl_res = self.downloader.download(paper.record(), dest_dir, progress=progress)
                    progress("正在解析主论文 PDF 正文与末尾 References…")
                    cur_seed = incoming.attach_pdf(cur_seed, dl_res.path)
                    paper = incoming.papers[cur_seed]
                except DownloadError:
                    if self.provider is None:
                        raise
                    progress("主论文 PDF 暂无法直接下载，正在从在线学术库拉取参考文献列表…")
                    online_refs = lookup(self.provider, "references", paper.record(), limit=80)
                    if not online_refs:
                        return cur_seed, [], 0, 0, 0, True
                    top_online = online_refs[:top_k]
                    rest_online = online_refs[top_k:]
                    selected_pairs = [(rec, []) for rec in top_online]
                    cached_pool = [
                        {
                            "index": idx,
                            "marker_label": str(idx),
                            "title": rec.title,
                            "author": rec.author,
                            "year": rec.year,
                            "external_id": rec.external_id,
                            "raw_text": f"{rec.author}. {rec.title}. {rec.year}".strip(". "),
                            "reason": "在线题录缓存（导入主文 PDF 后可定位引用段落）",
                        }
                        for idx, rec in enumerate(rest_online, start=top_k + 1)
                    ]
                    added = incoming.apply_extracted_references(
                        cur_seed, selected_pairs, cached_pool, replace_previous=False
                    )
                    return (
                        cur_seed,
                        added,
                        len(online_refs),
                        len(online_refs),
                        len(incoming.papers[cur_seed].reference_pool),
                        True,
                    )

            history = [
                "快速查找 · 不调用模型"
                if quick
                else ("完整查找 · DeepSeek 辅助" if deepseek_key else "完整查找 · 本地规则")
            ]

            def trace(message):
                history.append(message)
                progress(message)

            mode_tip = (
                "步骤 ①：正在结合几何排版与内置 API 精确提取论文末尾全部 References…"
                if deepseek_key
                else "步骤 ①：正在按双栏几何与悬挂缩进精确提取论文末尾全部 References…"
            )
            progress(mode_tip)
            all_parsed = parse_paper_references(
                paper.references,
                paper.paragraphs,
                deepseek_key=deepseek_key,
                progress=trace,
            )
            if not all_parsed:
                raise RuntimeError(
                    "未能从该论文末尾提取到可识别的 References 列表，请检查 PDF 是否为可复制文本。"
                )
            total_n = len(all_parsed)
            trace(f"共 {total_n} 条参考文献，{sum(bool(r.items) for r in all_parsed)} 条定位到正文引文")
            if deepseek_key:
                trace(
                    f"DeepSeek 指定检索工具 {sum(bool(r.tool) for r in all_parsed)}/{total_n} 条，其余使用默认检索顺序"
                )
            deferred = []
            if quick:
                ordered = sorted(
                    all_parsed,
                    key=lambda r: (bool(r.items), bool(r.arxiv_id), r.heuristic_score),
                    reverse=True,
                )
                all_parsed = ordered[: 2 * top_k]
                deferred = [replace(r, reason="快速查找未覆盖，可单独检索") for r in ordered[2 * top_k :]]

            accessible_pairs, inaccessible_refs = skim_and_filter_accessible_references(
                all_parsed,
                acad,
                downloader=self.downloader,
                progress=progress,
                direct_ids=not deepseek_key,
            )
            if deepseek_key and inaccessible_refs:
                recovered, _ = retry_unresolved(
                    [r for r in inaccessible_refs if not r.alternatives], acad, deepseek_key, progress=trace
                )
                recovered_ids = {r.index for _, r in recovered}
                inaccessible_refs = [r for r in inaccessible_refs if r.index not in recovered_ids]
                accessible_pairs.extend(recovered)
            candidates = [r for _, r in accessible_pairs] + inaccessible_refs
            candidate_pool, excluded, bodies = prepare_candidates(
                incoming, paper, candidates, self.downloader, dest_dir, trace
            )
            accessible_k = len(bodies)
            ranked_top, ranked_rest = select_significant_references(
                paper.title,
                paper.paragraphs,
                candidate_pool,
                top_k=top_k,
                deepseek_key=deepseek_key,
                progress=trace,
            )
            final_selected = [(record(r), r, *bodies[r.external_id][:2]) for r in ranked_top]
            cached_all = ranked_rest + excluded
            cached_all.extend(deferred)
            cached_all.sort(key=lambda r: r.index)
            selected_pairs = [(rec, ref.items) for rec, ref, _path, _paras in final_selected]
            cached_pool = [r.to_pool_dict() for r in cached_all]
            history.append(f"确认可读 {accessible_k} 篇，选中 {len(selected_pairs)} 篇")
            incoming.papers[cur_seed] = replace(incoming.papers[cur_seed], search_log=history)
            added = incoming.apply_extracted_references(
                cur_seed, selected_pairs, cached_pool, replace_previous=False
            )

            ext_to_local = {p.external_id: p.id for p in incoming.papers.values() if p.external_id}
            final_added: list[str] = []
            for rec, _ref, pdf_path, online_paras in final_selected:
                pid = ext_to_local.get(rec.external_id)
                if not pid or pid not in incoming.papers or pid == cur_seed:
                    continue
                if pdf_path is not None and pdf_path.is_file():
                    pid = incoming.attach_pdf(pid, pdf_path)
                elif online_paras:
                    incoming.attach_online_paragraphs(pid, online_paras)
                if pid not in final_added:
                    final_added.append(pid)

            return (
                cur_seed,
                final_added or added,
                total_n,
                accessible_k,
                len(incoming.papers[cur_seed].reference_pool),
                False,
            )

        def complete(outcome):
            final_seed, added_ids, total_count, accessible_k, cached_count, used_fallback = outcome
            self.library = incoming.publish()
            self.favorites[:] = [k for k in self.favorites if k in self.library.papers]
            self.recent[:] = [k for k in self.recent if k in self.library.papers]
            if orig_seed_id != final_seed:
                for group in (self.favorites, self.recent):
                    while orig_seed_id in group:
                        idx = group.index(orig_seed_id)
                        if final_seed in group:
                            group.pop(idx)
                        else:
                            group[idx] = final_seed
                self._replace_paper_id_in_maps(orig_seed_id, final_seed)
                self.save_prefs()

            if not added_ids and total_count == 0:
                self.notify("未找到该论文的参考文献记录。")
                return

            if quick or not added_ids:
                self._register_in_active_map([final_seed, *added_ids])
            else:
                self.register_references(self.completion_map, final_seed, added_ids)
            self.reset_view()
            self.select((final_seed,))
            if used_fallback:
                self.notify(
                    f"主论文 PDF 受权限限制暂未下载；已从在线库选取前 {len(added_ids)} 篇上图，其余 {cached_count} 篇存入引用库。"
                )
            else:
                self.notify(
                    f"提取 {total_count} 篇，可读 {accessible_k} 篇，精选 {len(added_ids)} 篇上图，其中 {sum(incoming.papers[k].has_fulltext for k in added_ids)} 篇有正文。引用库另存 {cached_count} 篇。"
                )

        self.start_task("正在解析论文末尾 References 并筛选核心引用…", work, complete, discard_on_cancel=True)

    def pending_jobs(self):
        return [
            j
            for j in Journal.pending(self.library.storage)
            if j.data.get("current", j.data["seed"]) in self.library.papers
        ]

    def show_tasks(self):
        if not self.worker and self.pending_jobs():
            self.task_dialog.resume.show()
            if not self.task_dialog.log.toPlainText():
                self.task_dialog.end("发现未完成的任务，请选择继续或重试。", False, True)
        elif not self.worker and not self.task_dialog.log.toPlainText():
            self.notify("暂无任务。")
            return
        if not self.worker:
            self.task_dialog.resume.setVisible(bool(self.pending_jobs()))
        self.task_dialog.show()
        self.task_dialog.raise_()

    def resume_task(self):
        if self.worker:
            return
        jobs = self.pending_jobs()
        if not jobs:
            self.task_dialog.resume.hide()
            return
        labels = []
        for j in jobs:
            d = j.data
            p = self.library.papers[d.get("current", d["seed"])]
            labels.append(
                ("参考文献" if d["kind"] == "refs" else "批量分析")
                + f" · {p.title[:48]} · 已完成 {len(d['done'])} · 失败 {len(d['errors'])}"
            )
        labels = [f"{i}. {v}" for i, v in enumerate(labels, 1)]
        name, ok = QInputDialog.getItem(self, "恢复任务", "继续未完成的工作或仅重试失败项", labels, 0, False)
        if not ok:
            return
        job = jobs[labels.index(name)]
        d = job.data
        pid = d.get("current", d["seed"])
        if d["errors"] and not d["active"]:
            failures = [k for k in d["errors"] if k in self.library.papers]
            choices = ["全部失败项"] + [
                f"{i} · {self.library.papers[k].title[:48]} · {d['errors'][k]}"
                for i, k in enumerate(failures, 1)
            ]
            choice, ok = QInputDialog.getItem(self, "选择重试范围", "已成功的项目会跳过", choices, 0, False)
            if not ok:
                return
            if choice != choices[0]:
                job.only = failures[choices.index(choice) - 1]
        if d["kind"] == "refs":
            self.extract_paper_references(pid, job=job)
        else:
            self.start_batch_analysis(pid, job=job)

    def review_candidates(self, reply):
        refs, chosen, warning, paper = reply["args"]
        try:
            picker = ReferencePicker(self, refs, chosen, warning, paper, self.manual_selection)
            ok = picker.exec()
            reply["result"] = (picker.selected if ok else set(), list(picker.refs.values()))
            picker.deleteLater()
        except Exception as exc:
            reply["error"] = str(exc)
        finally:
            reply["event"].set()

    def remap(self, old, new):
        if old == new:
            return
        for group in (self.favorites, self.recent, self.prefs.get("global_selection", [])):
            group[:] = list(dict.fromkeys(new if k == old else k for k in group))
        self._replace_paper_id_in_maps(old, new)
        self.save_prefs()

    def extract_paper_references(self, seed_id, *, top_k=DEFAULT_TOP_K, job=None, quick=False):
        if self.worker or seed_id not in self.library.papers:
            return
        visible = self.isVisible()
        resuming = job is not None
        if job is None:
            previous = next(
                (
                    j
                    for j in self.pending_jobs()
                    if j.data["kind"] == "refs" and j.data.get("current", j.data["seed"]) == seed_id
                ),
                None,
            )
            if previous and visible:
                reply = QMessageBox.question(
                    self,
                    "已有未完成的任务",
                    "继续上次任务？选择“否”将重新筛选并替换上次任务的进度。",
                    QMessageBox.StandardButton.Yes
                    | QMessageBox.StandardButton.No
                    | QMessageBox.StandardButton.Cancel,
                )
                if reply == QMessageBox.StandardButton.Cancel:
                    return
                if reply == QMessageBox.StandardButton.Yes:
                    job = previous
                    resuming = True
        if job is None:
            opts = (
                Options(mode="快速查找", count=top_k, confirm=False)
                if quick
                else (
                    configure(self, self.prefs.get("reference_options", {}))
                    if visible
                    else Options(count=top_k, confirm=False)
                )
            )
            if opts is None:
                return
            job = Journal(self.library.storage, "refs", seed_id)
            job.data.update(options=asdict(opts), map_id=self.active_map)
        else:
            opts = Options(**job.data["options"])
        key = ""
        if opts.ai and "selected" not in job.data:
            key = load_env_values(self.env_path, storage=self.library.storage, prefer_file=True).get(
                "DEEPSEEK_API_KEY", ""
            )
            if not key:
                key, ok = QInputDialog.getText(
                    self,
                    "AI 辅助筛选",
                    "输入本次使用的 DeepSeek Key，留空使用规则筛选",
                    QLineEdit.EchoMode.Password,
                )
                if not ok:
                    return
        self.manual_selection = opts.mode == "手动选择"
        incoming = self.library.stage(checkpoint=True)  # Persist resumable work item by item.

        def work(progress):
            def review(refs, chosen, warning, paper):
                return (
                    QThread.currentThread().review(refs, chosen, warning, paper)
                    if visible
                    else (chosen, refs)
                )

            return run_references(incoming, self.provider, self.downloader, job, key, progress, review)

        def sync():
            self.library = incoming
            state = job.data
            seed = state.get("current", seed_id)
            self.remap(state["seed"], seed)
            mapping = state.get("merged", {})
            for old, new in mapping.items():
                self.remap(old, new)
            ids = [mapping.get(k, k) for k in state.get("ids", [])]
            origin = state["map_id"]
            if ids and not (resuming and state.get("registered")):
                if opts.mode == "快速查找":
                    self._register_in_active_map([seed, *ids], map_id=origin)
                else:
                    self.register_references(origin, seed, ids)
                state["registered"] = True
                job.save()
            self.rebuild()
            if ids and origin == self.active_map:
                self.reset_view()
                self.select((seed,))
            elif self.selection:
                self.select(self.selection, remember=False)

        self.start_task("正在准备参考文献…", work, self.notify, settle=sync)

    def promote_cached_reference(self, seed_id: str, ref_index: int):
        """将某篇缓存引用库中的参考文献移入当前地图，并建立与主论文的引用连线。"""
        if self.worker or seed_id not in self.library.papers:
            return
        paper = self.library.papers[seed_id]
        target_row = next((r for r in paper.reference_pool if int(r.get("index") or 0) == ref_index), None)
        if target_row is None:
            return
        remaining_pool = [r for r in paper.reference_pool if int(r.get("index") or 0) != ref_index]
        incoming = self.library.stage()
        acad = self.provider if isinstance(self.provider, AcademicProvider) else None

        def work(progress):
            progress("正在在线对齐该参考文献题录并尝试获取全文…")
            parsed = ParsedReference.from_pool_dict(target_row, paper.paragraphs)
            rec, updated = resolve_single_reference(parsed, acad, downloader=self.downloader)
            added = incoming.apply_extracted_references(seed_id, [(rec, updated.items)], remaining_pool)
            if added and self.downloader is not None:
                pid = added[0]
                try:
                    p_path, p_paras, _r, _s = self.downloader.fetch_readable_fulltext(
                        rec,
                        self.library.storage / "Downloads",
                        meta=updated.meta,
                        overview_fallback=updated.overview,
                    )
                    if p_path is not None and p_path.is_file():
                        pid = incoming.attach_pdf(pid, p_path)
                    elif p_paras:
                        incoming.attach_online_paragraphs(pid, p_paras)
                    added = [pid]
                except (DownloadError, Cancelled) as exc:
                    progress(str(exc))
            return added, rec.title

        def complete(outcome):
            added_ids, title_text = outcome
            self.library = incoming.publish()
            self._register_in_active_map([seed_id, *added_ids])
            if self.completion_map != self.active_map:
                self.rebuild()
                self.notify("已加入发起任务的地图。")
                return
            self.reset_view()
            self.select((added_ids[0],) if added_ids else (seed_id,))
            self.notify(f"已将《{title_text[:40]}》从缓存引用库加入当前地图。")

        self.start_task("正在从缓存引用库加入地图…", work, complete)

    def download_paper(self, paper_id: str):
        if self.downloader is None or self.worker or paper_id not in self.library.papers:
            self.notify("全文下载服务未就绪或已有任务在运行。")
            return
        record = self.library.papers[paper_id].record()
        dest_dir = self.library.storage / "Downloads"
        incoming = self.library.stage()

        def work(progress):
            path, paragraphs, _, source = self.downloader.fetch_readable_fulltext(
                record, dest_dir, progress=progress
            )
            if path is not None:
                progress("正在解析 PDF 原文并匹配引文…")
                merged_id = incoming.attach_pdf(paper_id, path)
            else:
                incoming.attach_online_paragraphs(paper_id, paragraphs)
                merged_id = paper_id
            return merged_id, source

        def complete(outcome):
            merged_id, source = outcome
            self.library = incoming.publish()
            self.remap(paper_id, merged_id)
            next_sel = self.selection
            if next_sel:
                mapped = tuple(merged_id if k == paper_id else k for k in next_sel)
                next_sel = (merged_id,) if len(mapped) == 2 and mapped[0] == mapped[1] else mapped
            else:
                next_sel = (merged_id,)
            self.reset_view()
            self.select(next_sel)
            paper = incoming.papers[merged_id]
            self.notify(
                f"已获取 {source} · {paper.content_label}"
                if paper.has_fulltext
                else "仅获取到摘要，暂时不能分析引用关系。"
            )

        self.start_task("正在在线查找并下载全文 PDF…", work, complete)

    def choose_pdfs(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "导入论文", "", "论文 PDF (*.pdf)")
        if paths:
            self.import_pdfs([Path(path) for path in paths])

    def dragEnterEvent(self, event):
        if any(url.toLocalFile().lower().endswith(".pdf") for url in event.mimeData().urls()):
            event.acceptProposedAction()

    def dropEvent(self, event):
        paths = [
            Path(u.toLocalFile()) for u in event.mimeData().urls() if u.toLocalFile().lower().endswith(".pdf")
        ]
        if paths:
            self.import_pdfs(paths)
            event.acceptProposedAction()

    def import_pdfs(self, paths):
        # 后台构造新快照，整批导入成功后再替换前端正在使用的文献库。
        incoming = self.library.stage()

        def complete(ids):
            self.library = incoming.publish()
            self._register_in_active_map(ids)
            if self.completion_map != self.active_map:
                self.rebuild()
                self.notify("已将论文导入原地图。")
                return
            self.reset_view()
            self.select((ids[-1],))
            self.notify(f"已载入 {len(ids)} 篇论文，文献库共 {len(incoming.papers)} 篇。")

        self.start_task("正在解析论文并匹配引文…", lambda progress: incoming.import_pdfs(paths), complete)

    def analysis_mode(self, can_summarize):
        modes = ["标准分析", "深度分析"]
        if can_summarize:
            modes.append("仅综合已有证据")
        mode, ok = QInputDialog.getItem(
            self,
            "分析方式",
            "标准分析逐处核验。深度分析额外查找远处段落并综合复核。\n仅综合会复用已有论断，每对最多增加两次请求。",
            modes,
            0,
            False,
        )
        return mode if ok else ""

    def start_analysis(self, edge):
        if self.worker:
            self.notify("当前任务运行中，请稍后再试。")
            return
        source = self.library.papers[edge.source]
        target = self.library.papers[edge.target]
        if not edge.located or not source.has_fulltext or not target.has_fulltext:
            self.notify("请先补齐全文并定位引用。")
            return
        mode = self.analysis_mode(edge.analyzed and any(i["claims"] for i in edge.items))
        if not mode:
            return
        saved_key = load_env_values(self.env_path, storage=self.library.storage, prefer_file=True).get(
            "DEEPSEEK_API_KEY", ""
        )
        key, ok = QInputDialog.getText(
            self,
            "分析引用关系",
            f"{mode} · {source.content_label} → {target.content_label}\n{analysis_notice(mode)}\n输入 API Key",
            QLineEdit.EchoMode.Password,
            text=saved_key,
        )
        if not ok or not key.strip():
            return

        def compute(progress):
            return analyze_pair(source, target, edge, key, self.library.db, progress, mode)

        def complete(result):
            updated = replace(edge, items=result[0], synthesis=result[1], synthesis_note=result[2])
            idx = self.library.edges.index(edge)
            self.library.edges[idx] = updated
            try:
                self.library.save()
            except Exception:
                self.library.edges[idx] = edge
                raise
            if self.selection == (edge.source, edge.target):
                self.select(self.selection, remember=False)
            self.rebuild()
            self.notify(updated.synthesis_note or "分析已保存，可在技术脉络中查看结论和原文。")

        self.start_task("正在准备引用分析…", compute, complete, discard_on_cancel=True)

    def start_batch_analysis(self, target_id: str, *, api_key: str = "", job=None):
        """进入 Part 2：并行分析已就绪的核心文献，逐篇提交结果和任务进度。"""
        if self.worker or target_id not in self.library.papers:
            self.notify("当前已有任务运行或未找到目标论文。")
            return
        target = self.library.papers[target_id]
        if not target.has_fulltext:
            self.notify("请先导入或下载主论文全文。")
            return
        ready_edges = [
            e
            for e in self.library.edges
            if e.target == target_id
            and e.located
            and e.source in self.library.papers
            and self.library.papers[e.source].has_fulltext
        ]
        if not ready_edges:
            self.notify("当前暂无已就绪的可分析引用，请先完成参考文献检索与全文准备。")
            return
        mode = (
            job.data.get("mode", "深度分析")
            if job
            else (
                self.analysis_mode(any(e.analyzed and any(i["claims"] for i in e.items) for e in ready_edges))
                if self.isVisible() and not api_key
                else "标准分析"
            )
        )
        if not mode:
            return
        if mode == "仅综合已有证据":
            ready_edges = [e for e in ready_edges if e.analyzed and any(i["claims"] for i in e.items)]
        if job:
            edges_to_run = [
                e
                for e in ready_edges
                if e.source in job.data["ids"]
                and e.source not in job.data["done"]
                and (not job.only or job.only == e.source)
            ]
        else:
            pending = [
                e
                for e in ready_edges
                if not e.analyzed
                or (mode != "标准分析" and not e.synthesis and any(i["claims"] for i in e.items))
            ]
            edges_to_run = pending or ready_edges
            job = Journal(self.library.storage, "batch", target_id)
            job.data.update(ids=[e.source for e in edges_to_run], mode=mode)
        if not edges_to_run:
            self.notify("没有可处理的引用，请核对正文、引文和分析结果。")
            return

        key = api_key.strip() or load_env_values(
            self.env_path, storage=self.library.storage, prefer_file=True
        ).get("DEEPSEEK_API_KEY", "")
        if self.isVisible() and not api_key:
            typed, ok = QInputDialog.getText(
                self,
                "批量通读与引用关系深度分析 (Part 2)",
                f"{mode} · {len(edges_to_run)} 篇。{analysis_notice(mode)}\n确认或输入 API Key",
                QLineEdit.EchoMode.Password,
                text=key,
            )
            if not ok or not typed.strip():
                return
            key = typed.strip()
            save_env_file(self.env_path, {"DEEPSEEK_API_KEY": key})
        if not key:
            self.notify("请先配置 DeepSeek API Key 再启动引用分析。")
            return

        incoming = self.library.stage(checkpoint=True)

        def compute(progress):
            job.data["active"] = True
            job.save()

            def process(edge):
                check_stop()
                source = incoming.papers[edge.source]

                def report(message):
                    check_stop()
                    progress(f"《{source.title[:32]}》 · {message}")

                failed = account_failure.get()
                if failed:
                    raise Cancelled()
                retry_summary = job.data.get("summary_pending", {}).get(edge.source)
                use_summary = (
                    retry_summary
                    and retry_summary == edge.synthesis_note
                    and edge.analyzed
                    and any(row["claims"] for row in edge.items)
                )
                return analyze_pair(
                    source, target, edge, key, incoming.db, report, "仅综合已有证据" if use_summary else mode
                )

            with ThreadPoolExecutor(max_workers=min(3, len(edges_to_run))) as pool:
                futures = {submit(pool, process, e): e for e in edges_to_run}
                for future in as_completed(futures):
                    edge = futures[future]
                    try:
                        items, rows, note = future.result()
                    except Cancelled:
                        continue
                    except Exception as exc:
                        error = (
                            str(exc).replace(key, "***")
                            if isinstance(exc, ValueError | RuntimeError)
                            else type(exc).__name__
                        )
                        job.record(edge.source, error)
                        progress(f"分析失败 · {error}")
                        continue
                    idx = incoming.edges.index(edge)
                    updated = replace(edge, items=items, synthesis=rows, synthesis_note=note)
                    updated.validate_summary()
                    failed = account_failure.get()
                    pending_summary = failed[0] if failed and note.startswith(failed[0]) else ""
                    incoming.revision = incoming.db.save_analysis(
                        updated, incoming.revision, job, pending_summary=pending_summary
                    )
                    incoming.edges[idx] = updated
                    progress(f"分析 {len(job.data['done'])}/{len(job.data['ids'])} · {note or '已保存'}")
            check_stop()
            if failed := account_failure.get():
                return f"{failed[0]}批量任务已暂停，已完成 {len(job.data['done'])} 篇。可从任务面板继续。"
            job.finish()
            return f"已保存 {len(job.data['done'])} 篇分析 · 失败 {len(job.data['errors'])} 篇"

        def sync():
            self.library = incoming
            self.rebuild()
            if self.selection:
                self.select(self.selection, remember=False)

        self.start_task("正在批量分析…", compute, self.notify, settle=sync)

    def start_task(self, message, work, complete, *, settle=None, discard_on_cancel=False):
        if self.worker:
            self.notify("请等待当前任务完成。")
            return
        self.notify(message, 0)
        for btn in (self.upload, self.online, self.new_map_btn):
            btn.setEnabled(False)
        self.panel.busy = True
        self.panel.run_btn.setEnabled(False)
        task = self.worker = Task(work, self)
        self.tasks_btn.setText("进度")
        self.task_dialog.begin(task, message)
        if self.isVisible() and settle:
            self.task_dialog.show()
        task.progress.connect(self.report_progress)
        task.review_requested.connect(self.review_candidates)
        task.finished.connect(self.finish_task)
        task.discard_on_cancel = discard_on_cancel
        task.complete = complete
        task.settle = settle
        task.start()

    def finish_task(self):
        task = self.worker
        self.worker = None
        self.panel.busy = False
        if self.selection and self._valid_saved_selection(list(self.selection)):
            self.select(self.selection, remember=False)
        else:
            self.panel.run_btn.setEnabled(True)
        self.upload.setEnabled(True)
        self.new_map_btn.setEnabled(True)
        self.online.setEnabled(self.provider is not None)
        self.tasks_btn.setText("任务")
        self.completion_map = task.map_id
        success = False
        try:
            if task.settle:
                task.settle()
            if task.error:
                raise RuntimeError(task.error)
            if task.cancelled or (task.cancel.is_set() and task.discard_on_cancel):
                self.notify("已取消，已完成的工作已保留。")
            else:
                task.complete(task.result)
                success = True
        except Exception as exc:
            self.notify(str(exc))
            QMessageBox.warning(self, "操作未完成", str(exc))
        finally:
            del self.completion_map
            if not self.worker:
                self.task_dialog.end(self.message.text(), success, bool(self.pending_jobs()))
            task.deleteLater()

    def report_progress(self, message):
        self.task_dialog.update_status(message)
        self.notify(message[:85], 0)

    def closeEvent(self, event):
        if self.worker:
            self.show_tasks()
            self.notify("任务仍在运行，可先取消并等待当前请求结束。")
            event.ignore()
            return
        event.accept()


def launch(*, seed=None, preset=None):
    app = QApplication(sys.argv)
    app.setApplicationName("CiteLineage")
    app.setStyle("Fusion")
    app.setFont(font(14))
    app.setStyleSheet(STYLE)
    storage = Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation))
    storage.mkdir(parents=True, exist_ok=True)
    lock = QLockFile(str(storage / "workspace.lock"))
    lock.setStaleLockTime(0)
    if not lock.tryLock(100):
        QMessageBox.information(None, "CiteLineage", "文献库已在另一个 CiteLineage 窗口打开。")
        return 0
    library = Library(storage)
    try:
        library.load(seed)
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as error:
        QMessageBox.warning(None, "无法打开文献库", str(error))
        return 1
    env_path = resolve_env_path(storage)
    window = Window(
        library,
        create_provider(env_path, storage=storage),
        preset=preset,
        env_path=env_path,
    )
    window.show()
    return app.exec()
