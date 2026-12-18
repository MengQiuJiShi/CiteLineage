"""CiteLineage desktop application. Launch with python -m citelineage.desktop."""

import json
import sys
from pathlib import Path

from PySide6.QtCore import QLockFile, QSize, QStandardPaths, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QKeySequence, QShortcut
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

from ..pdf_reader import save_json
from ..provider import create_provider
from ..search import Mode, SearchProvider, lookup
from .analysis import analyze
from .discovery import choose_records
from .graph import CitationMap, MapPreset, authors
from .inspector import Inspector
from .library import Library
from .reading import ReadingDialog
from .style import GRAY, GREEN, INK, STYLE, box, button, font, icon, label, line


class Task(QThread):
    """耗时任务不访问界面，统一通过信号传递进度并在主线程处理结果。"""

    progress = Signal(str)

    def __init__(self, work, parent):
        super().__init__(parent)
        self.work = work
        self.error = ""
        self.result = None

    def run(self):
        try:
            self.result = self.work(self.progress.emit)
        except Exception as error:
            self.error = str(error) or type(error).__name__
        finally:
            self.work = None


class Window(QMainWindow):
    def __init__(
        self, library: Library, provider: SearchProvider | None = None, *, preset: MapPreset | None = None
    ):
        super().__init__()
        self.library = library
        self.provider = provider
        self.preset = preset or MapPreset()
        self.prefs_path = library.storage / "desktop.json"
        self.prefs = {}
        if self.prefs_path.exists():
            try:
                saved = json.loads(self.prefs_path.read_text(encoding="utf-8"))
                if isinstance(saved, dict):
                    self.prefs = saved
                    for name in ("favorites", "recent"):
                        if not isinstance(saved.get(name), list):
                            saved[name] = []
                        saved[name] = [k for k in saved[name] if isinstance(k, str) and k in library.papers]
            except (OSError, ValueError):
                pass
        self.favorites = self.prefs.setdefault("favorites", [])
        self.recent = self.prefs.setdefault("recent", [])
        self.route = []
        self.index = -1
        self.selection = ()
        self.focus = ""
        self.mode = "graph"
        self.filter = "all"
        self.worker = None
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
        self.panel.discover.connect(self.discover)
        row.addWidget(self.panel)
        self.panel.dismissed.connect(self.clear_selection)
        self.panel.select.connect(self.select)
        self.panel.openReading.connect(self.open_reading)
        self.panel.bookmark.connect(self.bookmark)
        self.panel.runAnalysis.connect(self.start_analysis)
        self.panel.focusPaper.connect(self.focus_paper)
        self.panel.importFile.connect(self.choose_pdfs)
        self.set_panel_width()
        self.message = label("", 13, True, "#226255")
        self.message.setStyleSheet("background:#e3f5ed;padding:7px 20px;color:#165c50;")
        self.message.hide()
        shell.addWidget(self.message)
        self.clear_msg = QTimer(self)
        self.clear_msg.setSingleShot(True)
        self.clear_msg.timeout.connect(self.message.hide)
        QShortcut(QKeySequence("Ctrl+K"), self, activated=self.search.setFocus)
        QShortcut(QKeySequence("Ctrl+O"), self, activated=self.choose_pdfs)
        QShortcut(QKeySequence("Esc"), self, activated=self.escape)
        QShortcut(QKeySequence("Alt+Left"), self, activated=lambda: self.navigate(-1))
        QShortcut(QKeySequence("Alt+Right"), self, activated=lambda: self.navigate(1))
        self.rebuild()
        self.restore_start()

    def build_header(self):
        head, row = box(gap=8, margins=(18, 0, 18, 0), name="header")
        head.setFixedHeight(64)
        logo = label("")
        logo.setPixmap(icon("logo", GREEN, 32).pixmap(QSize(32, 32)))
        row.addWidget(logo)
        row.addWidget(label("CiteLineage", 24, True))
        row.addSpacing(14)
        row.addWidget(line(True))
        self.back = button(symbol="back", tip="后退  Alt+←", size=17)
        self.forward = button(symbol="forward", tip="前进  Alt+→", size=17)
        self.back.clicked.connect(lambda: self.navigate(-1))
        self.forward.clicked.connect(lambda: self.navigate(1))
        row.addWidget(self.back)
        row.addWidget(self.forward)
        self.scope = button("全部文献", "down", tip="切换地图中心", size=14)
        self.scope.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        self.scope.setStyleSheet("font-size:15px;font-weight:600;")
        self.scope.clicked.connect(self.scope_menu)
        row.addWidget(self.scope)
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
        self.search.setPlaceholderText("搜索论文")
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
        preferences = button(symbol="settings", tip="显示设置", size=22)
        preferences.setFixedSize(46, 44)
        preferences.clicked.connect(self.preferences)
        column.addWidget(preferences)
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
        self.funnel = button(symbol="filter", tip="筛选文献", size=19)
        self.funnel.clicked.connect(self.filter_menu)
        row.addWidget(self.funnel)
        column.addWidget(bar)
        column.addWidget(line())
        self.stack = QStackedWidget()
        column.addWidget(self.stack, 1)
        self.graph = CitationMap(self.preset)
        self.graph.show_names = self.prefs.get("show_names", True)
        self.graph.nodeClicked.connect(lambda key: self.select((key,)))
        self.graph.edgeClicked.connect(lambda a, b: self.select((a, b)))
        self.graph.focused.connect(self.focus_paper)
        self.stack.addWidget(self.graph)
        self.listing = QListWidget()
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
        fit = button(symbol="fit", tip="重新排列并适应窗口", size=18)
        fit.clicked.connect(self.graph.arrange)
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

    def restore_start(self):
        edge = next((e for e in self.library.edges if any(i["claims"] for i in e.items)), None)
        if edge:
            self.select((edge.source, edge.target))
        elif self.library.papers:
            self.select((next(iter(self.library.papers)),))
        else:
            self.clear_selection()

    def save_prefs(self):
        self.prefs["show_names"] = self.graph.show_names
        save_json(self.prefs_path, self.prefs)

    def preferences(self):
        menu = QMenu(self)
        action = menu.addAction("显示作者与年份")
        action.setCheckable(True)
        action.setChecked(self.graph.show_names)
        reset = menu.addAction("重置地图布局")
        clear = menu.addAction("清空浏览记录")
        result = menu.exec(self.sender().mapToGlobal(self.sender().rect().topRight()))
        if result == action:
            self.graph.show_names = action.isChecked()
            self.graph.update()
        elif result == reset:
            self.reset_view()
        elif result == clear:
            self.recent.clear()
            if self.mode == "recent":
                self.render_list()
        self.save_prefs()

    def filter_menu(self):
        menu = QMenu(self)
        options = {"all": "全部文献", "full": "仅有全文", "analyzed": "仅已分析的引用", "saved": "仅收藏"}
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
        menu.addAction("全部文献").setData("")
        menu.addSeparator()
        for key, paper in list(self.library.papers.items())[:18]:
            menu.addAction(self.preset.aliases.get(key, paper.title).replace("\n", " ")[:45]).setData(key)
        selected = menu.exec(self.scope.mapToGlobal(self.scope.rect().bottomLeft()))
        if selected:
            if selected.data():
                self.focus_paper(selected.data())
            else:
                self.reset_view()

    def reset_view(self):
        self.filter = "all"
        self.focus = ""
        self.switch("graph")
        self.rebuild()

    def rebuild(self):
        papers = self.library.papers.copy()
        edges = self.library.edges
        if self.filter == "analyzed":
            edges = [e for e in edges if any(row["claims"] for row in e.items)]
            keep = {key for e in edges for key in (e.source, e.target)}
            papers = {k: v for k, v in papers.items() if k in keep}
        if self.filter == "full":
            papers = {k: v for k, v in papers.items() if v.paragraphs}
        if self.filter == "saved":
            papers = {k: v for k, v in papers.items() if k in self.favorites}
        if self.focus:
            keep = {self.focus}
            for e in edges:
                if self.focus in (e.source, e.target):
                    keep.update((e.source, e.target))
            papers = {k: v for k, v in papers.items() if k in keep}
        edges = [e for e in edges if e.source in papers and e.target in papers]
        self.graph.populate(papers, edges, self.focus)
        self.graph.empty_message = "此范围内暂无论文" if self.library.papers else "导入 PDF 或拖放论文到此处"
        title = self.library.papers[self.focus].title if self.focus else "全部文献"
        title = self.preset.aliases.get(self.focus, title).replace("\n", " ")
        self.scope.setText(self.scope.fontMetrics().elidedText(title, Qt.TextElideMode.ElideRight, 195))
        self.funnel.setIcon(icon("filter", GREEN if self.filter != "all" else INK, 19))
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
        for key in keys:
            paper = papers[key]
            if (
                query
                and query
                not in (
                    paper.title + " " + authors(paper) + " " + self.preset.aliases.get(key, "")
                ).casefold()
            ):
                continue
            detail = "全文" if paper.paragraphs else "题录"
            if key in self.favorites:
                detail += "   ·   已收藏"
            item = QListWidgetItem(paper.title + "\n" + authors(paper) + "     ·     " + detail)
            item.setData(Qt.ItemDataRole.UserRole, key)
            item.setFont(font(15))
            item.setToolTip(paper.title)
            self.listing.addItem(item)
        if not self.listing.count():
            empty = QListWidgetItem(
                {
                    "favorites": "还没有收藏的论文",
                    "recent": "暂无浏览记录",
                    "search": "未找到匹配的标题或作者",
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
            self.reset_view()
        if len(selection) == 1:
            key = selection[0]
            self.panel.show_paper(self.library, self.library.papers[key], key in self.favorites)
        else:
            edge = next((e for e in self.library.edges if (e.source, e.target) == selection), None)
            if not edge:
                return
            self.panel.show_edge(self.library, edge)
        if remember and (self.index < 0 or self.route[self.index] != selection):
            self.route = self.route[: self.index + 1] + [selection]
            self.index = len(self.route) - 1
            for key in selection:
                if key in self.recent:
                    self.recent.remove(key)
                self.recent.insert(0, key)
            del self.recent[40:]
            self.save_prefs()
        self.selection = selection
        self.graph.selected = selection
        self.graph.update()
        self.panel.show()
        self.nav_state()

    def nav_state(self):
        self.back.setEnabled(self.index > 0)
        self.forward.setEnabled(self.index + 1 < len(self.route))

    def navigate(self, delta):
        if 0 <= self.index + delta < len(self.route):
            self.index += delta
            self.select(self.route[self.index], remember=False)

    def clear_selection(self):
        self.selection = self.graph.selected = ()
        self.panel.hide()
        self.graph.update()
        self.nav_state()

    def escape(self):
        if self.search.text():
            self.search.clear()
        elif self.panel.isVisible():
            self.clear_selection()
        else:
            self.reset_view()

    def open_reading(self, source, target, item):
        dialog = ReadingDialog(self, source, target, item)
        dialog.exec()
        dialog.deleteLater()

    def discover(self, mode: Mode, seed: str = ""):
        """线程中只获取题录。选择结果后由主线程提交，取消时文献库保持不变。"""
        if self.provider is None or self.worker:
            self.notify("检索服务未配置或已有任务在运行。")
            return
        if mode == "search":
            query, ok = QInputDialog.getText(
                self, "在线检索", "输入关键词、论文标题或 DOI", text=self.search.text().strip()
            )
            if not ok or not query.strip():
                return
        else:
            query = self.library.papers[seed].record()
        titles = {"search": "在线检索", "references": "查找参考文献"}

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
            self.reset_view()
            self.select((seed or ids[0],))
            self.notify("已加入所选题录。虚线表示尚未从原文核对的引用。")

        self.start_task("正在检索文献…", lambda progress: lookup(self.provider, mode, query), complete)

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
        incoming = Library(self.library.storage)
        incoming.papers = self.library.papers.copy()
        incoming.edges = self.library.edges.copy()

        def complete(ids):
            self.library = incoming
            self.reset_view()
            self.select((ids[-1],))
            self.notify(f"已载入 {len(ids)} 篇论文，文献库共 {len(incoming.papers)} 篇。")

        self.start_task("正在解析论文并匹配引文…", lambda progress: incoming.import_pdfs(paths), complete)

    def start_analysis(self, edge):
        if self.worker:
            self.notify("当前任务运行中，请稍后再试。")
            return
        source = self.library.papers[edge.source]
        target = self.library.papers[edge.target]
        if not edge.items or not source.paragraphs or not target.paragraphs:
            self.notify("请先补齐全文并定位引用。")
            return
        key, ok = QInputDialog.getText(
            self,
            "分析引用关系",
            "本次分析会向 DeepSeek 发送被引论文全文，补查时还会发送引用论文全文。\n输入本次使用的 API Key",
            QLineEdit.EchoMode.Password,
        )
        if not ok or not key.strip():
            return

        def compute(progress):
            return analyze(source, target, edge.items, key, self.library.storage / "Memory", progress)

        def complete(items):
            old = edge.items
            edge.items = items
            try:
                self.library.save()
            except Exception:
                edge.items = old
                raise
            if self.selection == (edge.source, edge.target):
                self.select(self.selection, remember=False)
            self.rebuild()
            self.notify("分析已保存，可在引用分析栏查看各处证据。")

        self.start_task("正在准备引用分析…", compute, complete)

    def start_task(self, message, work, complete):
        if self.worker:
            self.notify("请等待当前导入或分析完成。")
            return
        self.notify(message, 0)
        self.upload.setEnabled(False)
        self.online.setEnabled(False)
        self.panel.busy = True
        self.panel.run_btn.setEnabled(self.panel.edge is None)
        task = self.worker = Task(work, self)
        task.progress.connect(self.report_progress)

        def finish():
            self.worker = None
            self.panel.busy = False
            self.panel.run_btn.setEnabled(True)
            self.upload.setEnabled(True)
            self.online.setEnabled(self.provider is not None)
            try:
                if task.error:
                    raise RuntimeError(task.error)
                complete(task.result)
            except Exception as error:
                self.message.hide()
                QMessageBox.warning(self, "操作未完成", str(error))
            finally:
                task.deleteLater()

        task.finished.connect(finish)
        task.start()

    def report_progress(self, message):
        self.notify(message, 0)

    def closeEvent(self, event):
        if self.worker:
            self.notify("正在保存论文或分析结果，请等待任务完成再关闭。")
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
    except (OSError, ValueError, TypeError, KeyError) as error:
        QMessageBox.warning(None, "无法打开文献库", str(error))
        return 1
    window = Window(library, create_provider(), preset=preset)
    window.show()
    return app.exec()
