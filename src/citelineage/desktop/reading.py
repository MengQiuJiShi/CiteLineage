"""Native side-by-side paper reader. Render PDF pages and searchable text separately."""

import re
import unicodedata
from pathlib import Path

import pymupdf
from PySide6.QtCore import Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QFont,
    QImage,
    QKeySequence,
    QPainter,
    QPixmap,
    QShortcut,
    QTextBlockFormat,
    QTextCharFormat,
    QTextCursor,
    QTextDocument,
)
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

STYLE = """
QDialog#paperReader, QWidget#paperPane { background: white; }
QDialog#paperReader QLabel, QDialog#paperReader QLineEdit, QDialog#paperReader QPushButton {
    font-family: "Microsoft YaHei UI"; font-size: 13px; color: #19242c;
}
QDialog#paperReader QLabel#heading { font-size: 19px; font-weight: 700; }
QDialog#paperReader QLabel#title { font-size: 18px; font-weight: 600; }
QDialog#paperReader QLabel#meta { color: #61707a; font-size: 12px; }
QDialog#paperReader QLabel#role { color: #007568; font-size: 13px; font-weight: 600; }
QDialog#paperReader QFrame#rule, QDialog#paperReader QSplitter::handle { background: #dfe6e6; }
QDialog#paperReader QSplitter::handle:hover { background: #99cec4; }
QDialog#paperReader QPushButton, QDialog#paperReader QLineEdit {
    background: white; border: 1px solid #d7dfe0; border-radius: 5px;
    padding: 4px 10px; min-height: 21px;
}
QDialog#paperReader QPushButton:hover { background: #edf6f4; color: #006f62; }
QDialog#paperReader QPushButton:disabled { color: #95a2a9; }
QDialog#paperReader QPushButton#evidence {
    background: #e6f5f1; border-color: #e6f5f1; color: #006f62; font-weight: 600;
}
QDialog#paperReader QPushButton#evidence:hover { background: #d5ede6; }
QDialog#paperReader QLineEdit:focus { border-color: #00816d; }
QDialog#paperReader QTextEdit {
    color: #263540; background: white; border: none;
    selection-background-color: #b7e3db; selection-color: #102b2a;
}
QDialog#paperReader QScrollBar:vertical {
    background: #f7f9f9; width: 8px; margin: 0;
}
QDialog#paperReader QScrollBar::handle:vertical {
    background: #bccacb; border-radius: 4px; min-height: 28px;
}
QDialog#paperReader QScrollBar::add-line:vertical,
QDialog#paperReader QScrollBar::sub-line:vertical { height: 0; }
"""


def _label(text, name):
    label = QLabel()
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setText(str(text))
    label.setObjectName(name)
    return label


def _button(text, action, tooltip=""):
    button = QPushButton(text)
    button.setAutoDefault(False)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.clicked.connect(action)
    button.setToolTip(tooltip)
    return button


def _rule():
    line = QFrame()
    line.setObjectName("rule")
    line.setFixedHeight(1)
    return line


def _quotes(item, role):
    """Keep evidence order and use the citing paragraph when no claim was made."""
    refs = []
    for claim in item.get("claims", []):
        for ref in claim.get("evidence", []):
            if ref.get("id", "").startswith(role + ":") and ref.get("quote") and ref not in refs:
                refs.append(ref)
    paragraph = item.get("paragraph") or {}
    if role == "B" and not refs and paragraph.get("text"):
        refs.append({**paragraph, "quote": paragraph["text"]})
    return refs


def pdf_highlights(page, quote):
    """Only highlight a unique match. A single quote may span several lines."""
    needle = " ".join(quote.split())
    if not needle:
        return []
    matches = page.search_for(needle)

    def normalize(text):
        return "".join(text.split()).casefold()

    if matches and normalize("".join(page.get_textbox(rect) for rect in matches)) == normalize(needle):
        return matches

    # PDF glyphs may include ligatures and soft line-break hyphens. Avoid
    # expanding a narrow selection into an adjacent column via get_textbox.
    def compact(text):
        return normalize(unicodedata.normalize("NFKC", text)).replace("\u00ad", "")

    target = compact(needle)
    if len(target) < 8:
        return []
    chars = []
    positions = []
    raw = page.get_text("rawdict", flags=pymupdf.TEXTFLAGS_RAWDICT & ~pymupdf.TEXT_PRESERVE_IMAGES)
    for block in raw["blocks"]:
        for line in block.get("lines", []):
            for span in line["spans"]:
                for char in span["chars"]:
                    for token in compact(char["c"]):
                        chars.append(token)
                        positions.append((id(line), char["bbox"]))
    for join in (False, True):
        keep = [
            i
            for i, c in enumerate(chars)
            if not (
                join
                and c in "-‐"
                and 0 < i < len(chars) - 1
                and chars[i - 1].isalpha()
                and chars[i + 1].isalpha()
                and positions[i][0] != positions[i + 1][0]
            )
        ]
        stream = "".join(chars[i] for i in keep)
        start = stream.find(target)
        if start < 0:
            continue
        if stream.find(target, start + 1) >= 0:
            return []
        rects = {}
        for i in keep[start : start + len(target)]:
            key, bbox = positions[i]
            rects[key] = rects.get(key, pymupdf.Rect()) | pymupdf.Rect(bbox)
        return list(rects.values())
    return []


class _PageView(QScrollArea):
    """Rasterize only the current page and never hold a lock on the user's PDF."""

    mark_status = Signal(str)

    def __init__(self, path):
        super().__init__()
        self.path = path
        self.page = 1
        self.mark = None
        self.zoom = 1.0
        self.image = QLabel()
        self.setWidget(self.image)
        self.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self.setStyleSheet("QScrollArea {background: #edf1f2;}")
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.render)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.timer.start(90)

    def change_page(self, page):
        self.page = page
        self.verticalScrollBar().setValue(0)
        self.horizontalScrollBar().setValue(0)
        self.render()

    def magnify(self, factor):
        self.zoom = min(3.0, max(1.0, self.zoom * factor))
        self.render()

    def render(self):
        if not self.isVisible():
            return
        try:
            with pymupdf.open(self.path) as doc:
                page = doc[self.page - 1]
                ratio = max(1.5, self.devicePixelRatioF())
                scale = min(
                    (self.viewport().width() - 2) * self.zoom * ratio / page.rect.width,
                    4500 / max(page.rect.width, page.rect.height),
                )
                pix = page.get_pixmap(
                    matrix=pymupdf.Matrix(scale, scale), colorspace=pymupdf.csRGB, alpha=False
                )
                image = QImage(pix.samples_mv, pix.width, pix.height, pix.stride, QImage.Format.Format_RGB888)
                bitmap = QPixmap.fromImage(image)
                focus = None
                status = ""
                if self.mark and self.mark[0] == self.page:
                    rects = pdf_highlights(page, self.mark[1])
                    status = "原页已高亮" if rects else "原页无法唯一定位，请查看提取文本"
                    if rects:
                        painter = QPainter(bitmap)
                        try:
                            for rect in rects:
                                area = rect * page.rotation_matrix * pymupdf.Matrix(scale, scale)
                                painter.fillRect(
                                    int(area.x0),
                                    int(area.y0),
                                    int(area.width),
                                    int(area.height),
                                    QColor(255, 192, 25, 100),
                                )
                                if focus is None:
                                    focus = (int(area.x0 / ratio), int(area.y0 / ratio))
                        finally:
                            painter.end()
                bitmap.setDevicePixelRatio(ratio)
                self.mark_status.emit(status)
                self.image.setPixmap(bitmap)
                self.image.adjustSize()
                if focus:
                    self.ensureVisible(*focus, 35, 85)
        except (OSError, RuntimeError, ValueError, IndexError, ZeroDivisionError):
            self.image.setText("无法显示此页，请切换到提取文本。")
        self.image.adjustSize()


class _PaperPane(QWidget):
    def __init__(self, paper, role, item, parent=None):
        super().__init__(parent)
        self.setObjectName("paperPane")
        self.setMinimumWidth(350)
        self.candidate = role == "A" and item.get("candidate")
        self.paper = paper
        self.hits = []
        self.active = 0
        self.search_hit = None
        self.body = QTextEdit()
        self.body.setReadOnly(True)
        self.body.setAcceptRichText(False)
        self.body.setFrameShape(QFrame.Shape.NoFrame)
        self.body.document().setDocumentMargin(0)
        self.body.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.body.setPlaceholderText("这篇论文暂时只有题录。导入全文后可查看正文。")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(25, 18, 18, 12)
        layout.setSpacing(10)
        info = QHBoxLayout()
        info.setSpacing(12)
        role_text = {"A": "被引方 · ", "B": "引用方 · ", "": ""}[role]
        info.addWidget(_label(role_text + paper.content_label, "role"))
        details = " · ".join(str(v) for v in (paper.author, paper.year) if v)
        if paper.paragraphs and paper.paragraphs[0].get("pmcid"):
            row = paper.paragraphs[0]
            details = " · ".join(filter(None, [row["pmcid"], row.get("source"), row.get("license"), details]))
        meta = _label(details, "meta")
        meta.setToolTip(details)
        meta.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        info.addWidget(meta, 1)
        self.pages = None
        self.stack = QStackedWidget()
        self.stack.addWidget(self.body)
        count = 0
        if paper.path and Path(paper.path).is_file():
            try:
                with pymupdf.open(paper.path) as doc:
                    count = len(doc) if doc.is_pdf and not doc.needs_pass else 0
            except (OSError, RuntimeError, ValueError):
                pass
            info.addWidget(_button("打开 PDF  ↗", self.open_pdf, str(paper.path)))
        layout.addLayout(info)
        title = _label(paper.title, "title")
        title.setWordWrap(True)
        title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        title.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(title)

        if count:
            self.pages = _PageView(paper.path)
            self.stack.addWidget(self.pages)
            controls = QHBoxLayout()
            controls.setSpacing(4)
            self.toggle = _button("提取文本", self.toggle_view)
            controls.addWidget(self.toggle)
            controls.addStretch()
            self.number = QSpinBox()
            self.number.setRange(1, count)
            self.number.setSuffix(f" / {count}")
            self.number.setKeyboardTracking(False)
            self.number.valueChanged.connect(self.pages.change_page)
            controls.addWidget(_button("‹", self.number.stepDown, "上一页"))
            controls.addWidget(self.number)
            controls.addWidget(_button("›", self.number.stepUp, "下一页"))
            controls.addWidget(_button("−", lambda: self.pages.magnify(0.8), "缩小至适合宽度"))
            controls.addWidget(_button("+", lambda: self.pages.magnify(1.25), "放大"))
            layout.addLayout(controls)
            self.stack.setCurrentWidget(self.pages)
        tools = QHBoxLayout()
        tools.setSpacing(6)
        self.search = QLineEdit()
        self.search.setClearButtonEnabled(True)
        self.search.setPlaceholderText("查找提取文本" if paper.has_fulltext else "查找摘要")
        self.search.setMinimumWidth(80)
        self.search.returnPressed.connect(self.search_next)
        self.search.textChanged.connect(self.clear_search)
        tools.addWidget(self.search, 1)
        self.previous = _button("↑", lambda: self.search_next(True), "上一个匹配项")
        self.next = _button("↓", self.search_next, "下一个匹配项  ·  Enter")
        tools.addWidget(self.previous)
        tools.addWidget(self.next)
        self.jump = _button("", self.next_evidence, "跳转到原文证据")
        self.jump.setObjectName("evidence")
        tools.addWidget(self.jump)
        layout.addLayout(tools)
        layout.addWidget(_rule())
        layout.addWidget(self.stack, 1)
        self.status = _label("", "meta")
        self.location = ""
        if self.pages:
            self.pages.mark_status.connect(self.pdf_status)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.clear_search()
        self.populate(_quotes(item, role))

    def pdf_status(self, status):
        self.status.setText("  ·  ".join(filter(None, [self.location, status])) if status else "")

    def text_view(self):
        self.stack.setCurrentWidget(self.body)
        if self.pages:
            self.toggle.setText("PDF 原页")
            self.status.setText(self.location)

    def toggle_view(self):
        if self.stack.currentWidget() is self.pages:
            self.text_view()
        else:
            self.toggle.setText("提取文本")
            self.stack.setCurrentWidget(self.pages)
            self.pages.render()

    def open_pdf(self):
        url = QUrl.fromLocalFile(str(Path(self.paper.path).resolve()))
        if not QDesktopServices.openUrl(url):
            QMessageBox.warning(self, "打开 PDF", "系统无法打开此 PDF，请检查文件路径和默认阅读器。")

    def populate(self, refs):
        """Preserve Unicode text and use Qt cursor offsets, including for supplementary characters."""
        cursor = QTextCursor(self.body.document())
        cursor.beginEditBlock()
        heading = QTextCharFormat()
        heading.setFont(QFont("Microsoft YaHei UI", 11, QFont.Weight.DemiBold))
        heading.setForeground(QColor("#006f62"))
        normal = QTextCharFormat()
        normal.setFont(QFont("Georgia", 12))
        block = QTextBlockFormat()
        block.setBottomMargin(13)
        block.setLineHeight(145, QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)
        ranges = {}
        last_section = None

        def append(text, style):
            if cursor.position():
                cursor.insertBlock(block)
            else:
                cursor.setBlockFormat(block)
            start = cursor.position()
            cursor.insertText(text, style)
            return start, cursor.position()

        preview = not self.paper.has_fulltext
        for paragraph in self.paper.paragraphs:
            text = paragraph.get("text", "")
            if not text:
                continue
            section = paragraph.get("section")
            if preview:
                section = "摘要 · 未获取正文"
                text = text.removeprefix(self.paper.title + ". ")
            if section and section != "Unknown" and section != last_section:
                append(section, heading)
                last_section = section
            pid = paragraph.get("id", "")
            start, _ = append(text, normal)
            ranges[pid.partition(":")[2]] = (start, text)
        cursor.endEditBlock()

        for ref in refs:
            quote = ref["quote"].strip()
            if not quote:
                continue
            pid = ref.get("id", "")
            start, text = ranges.get(pid.partition(":")[2], (0, ""))
            if quote not in text:
                matches = [p for p in self.paper.paragraphs if quote in p["text"]]
                if len(matches) == 1:
                    ref = {**ref, **matches[0]}
                    start, text = ranges.get(ref["id"].partition(":")[2], (0, ""))
            offset = text.find(quote)
            if offset >= 0:
                # 表格的一段可能包含多行。Qt 的查找无法跨块，改用 UTF-16 偏移量选中原文。
                start += len(text[:offset].encode("utf-16-le")) // 2
                end = start + len(quote.encode("utf-16-le")) // 2
                found = QTextCursor(self.body.document())
                found.setPosition(start)
                found.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
            else:
                # The same PDF can be indexed once as A, then as B, or re-imported as Markdown.
                found = self.body.document().find(quote, 0, QTextDocument.FindFlag.FindCaseSensitively)
            exact = not found.isNull()
            if not exact:
                # A supplied excerpt may have no corresponding full text. Label it explicitly.
                if not any(not full for _, _, full in self.hits):
                    append("分析记录中的摘录", heading)
                start, end = append(quote, normal)
                found = QTextCursor(self.body.document())
                found.setPosition(start)
                found.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
            self.hits.append((found, ref, exact))
        self.jump.setVisible(bool(self.hits))
        if self.hits:
            self.show_evidence()
            QTimer.singleShot(0, self, self.show_evidence)
        else:
            self.body.moveCursor(QTextCursor.MoveOperation.Start)

    def highlight(self):
        selections = []
        for i, (cursor, _, _) in enumerate(self.hits):
            mark = QTextEdit.ExtraSelection()
            mark.cursor = cursor
            mark.format.setBackground(QColor("#ffe29a" if self.active == i else "#fff0ca"))
            selections.append(mark)
        if self.search_hit is not None:
            mark = QTextEdit.ExtraSelection()
            mark.cursor = self.search_hit
            mark.format.setBackground(QColor("#9fddd1"))
            selections.append(mark)
        self.body.setExtraSelections(selections)

    def reveal(self, cursor):
        point = QTextCursor(cursor)
        point.setPosition(cursor.selectionStart())
        self.body.setTextCursor(point)
        bar = self.body.verticalScrollBar()
        rect = self.body.cursorRect(point)
        bar.setValue(bar.value() + rect.y() - self.body.viewport().height() // 4)

    def next_evidence(self):
        if self.hits:
            self.active = (self.active + 1) % len(self.hits)
            self.show_evidence()

    def show_evidence(self):
        pdf_mode = self.pages and self.stack.currentWidget() is self.pages and self.jump.text()
        if not pdf_mode:
            self.text_view()
        cursor, ref, exact = self.hits[self.active]
        page = re.search(r":p(\d+):", ref.get("id", ""))
        if self.pages:
            self.pages.mark = None
            if page and exact:
                self.pages.mark = (int(page[1]), ref["quote"])
                self.number.setValue(int(page[1]))

        self.search_hit = None
        self.jump.setText(f"证据  {self.active + 1} / {len(self.hits)}")
        location = ref.get("section") or ref.get("id", "")
        if self.candidate:
            location = "用词匹配候选，待核实  ·  " + location
        self.location = location if exact else f"仅有摘录，未定位到全文  ·  {location}"
        self.status.setText(self.location)
        if pdf_mode:
            self.pages.render()
        self.highlight()
        self.reveal(cursor)

    def clear_search(self):
        self.search_hit = None
        self.status.clear()
        for button in (self.previous, self.next):
            button.setEnabled(bool(self.search.text().strip()))
        self.highlight()

    def search_next(self, backward=False):
        query = self.search.text().strip()
        if not query:
            return
        self.text_view()
        doc = self.body.document()
        edge = doc.characterCount() - 1 if backward else 0
        start = edge
        if self.search_hit is not None:
            start = self.search_hit.selectionStart() if backward else self.search_hit.selectionEnd()
        flags = QTextDocument.FindFlag.FindBackward if backward else QTextDocument.FindFlag(0)
        hit = doc.find(query, start, flags)
        if hit.isNull() and start != edge:
            hit = doc.find(query, edge, flags)
        if hit.isNull():
            self.status.setText("未找到匹配的文字")
            return
        self.search_hit = hit
        self.status.clear()
        self.highlight()
        self.reveal(hit)


class ReadingDialog(QDialog):
    """Present the cited work on the left and the citing work on the right."""

    def __init__(self, parent, source, target=None, item=None):
        super().__init__(parent)
        self.setObjectName("paperReader")
        self.setStyleSheet(STYLE)
        context_only = target is not None and not source.paragraphs
        title = (
            "查看引用上下文"
            if context_only
            else (
                ("并排查看原文" if source.has_fulltext and target.has_fulltext else "摘要与引用上下文")
                if target
                else source.read_label
            )
        )
        self.setWindowTitle(f"{title} · CiteLineage")
        area = self.screen().availableGeometry()
        self.resize(
            min(1340 if target and not context_only else 810, int(area.width() * 0.92)),
            min(900, int(area.height() * 0.87)),
        )
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        toolbar = QHBoxLayout()
        toolbar.setContentsMargins(24, 15, 24, 15)
        toolbar.addWidget(_label(title, "heading"))
        toolbar.addStretch()
        toolbar.addWidget(_label("Ctrl + F   查找", "meta"))
        toolbar.addSpacing(12)
        toolbar.addWidget(_button("完成", self.accept))
        layout.addLayout(toolbar)
        layout.addWidget(_rule())
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setHandleWidth(2)
        splitter.setChildrenCollapsible(False)
        if context_only:
            self.left = _PaperPane(target, "B", item or {})
        else:
            self.left = _PaperPane(source, "A" if target else "", item or {})
        self.right = None
        splitter.addWidget(self.left)
        if target and not context_only:
            self.right = _PaperPane(target, "B", item or {})
            splitter.addWidget(self.right)
            splitter.setSizes([1, 1])
        layout.addWidget(splitter, 1)
        shortcut = QShortcut(QKeySequence.StandardKey.Find, self)
        shortcut.activated.connect(self.focus_search)

    def focus_search(self):
        pane = self.left
        if self.right and self.focusWidget() and self.right.isAncestorOf(self.focusWidget()):
            pane = self.right
        pane.search.setFocus()
        pane.search.selectAll()
