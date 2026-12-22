"""One non-modal progress window. Only the main thread interacts with widgets."""

import re
from threading import Event
from time import monotonic

from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
)

from ..client import account_failure
from ..tasks import Cancelled, check_stop, stop_event


class Task(QThread):
    progress = Signal(str)
    review_requested = Signal(object)

    def __init__(self, work, parent):
        super().__init__(parent)
        self.work = work
        self.error = ""
        self.result = None
        self.cancel = Event()
        self.cancelled = False
        self.map_id = parent.active_map

    def review(self, *args):
        check_stop()
        reply = {"args": args, "event": Event()}
        self.review_requested.emit(reply)
        while not reply["event"].wait(0.15):
            check_stop()
        if "error" in reply:
            raise RuntimeError(reply["error"])
        return reply["result"]

    def run(self):
        token = stop_event.set(self.cancel)
        account_token = account_failure.set([])
        try:
            check_stop()
            self.result = self.work(self.progress.emit)
        except Cancelled:
            self.cancelled = True
        except Exception as error:
            self.error = str(error) or type(error).__name__
        finally:
            self.work = None
            account_failure.reset(account_token)
            stop_event.reset(token)


class TaskDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("任务进度")
        self.resize(610, 390)
        self.setStyleSheet("""
        QProgressBar {background:#e6f2ef; color:#142329; border:0; border-radius:5px; text-align:center;}
        QProgressBar::chunk {background:#159883; border-radius:5px;}
        QPlainTextEdit {border:1px solid #dce7e3; background:#f7faf9; border-radius:8px; padding:8px;}
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 16)
        layout.setSpacing(12)
        self.stage = QLabel()
        self.stage.setStyleSheet("font-size:16px; font-weight:600; color:#005f52")
        self.stage.setWordWrap(True)
        self.stage.setTextFormat(Qt.TextFormat.PlainText)
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(10)
        self.elapsed = QLabel()
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(1500)
        for w in (self.stage, self.bar, self.elapsed, self.log):
            layout.addWidget(w)
        row = QHBoxLayout()
        layout.addLayout(row)
        self.resume = QPushButton("继续 / 重试失败项")
        self.resume.setObjectName("primary")
        self.resume.clicked.connect(parent.resume_task)
        self.cancel_btn = QPushButton("取消任务")
        self.cancel_btn.setStyleSheet("color:#ac432c")
        self.cancel_btn.clicked.connect(self.stop)
        self.collapse = QPushButton("后台运行")
        self.collapse.setObjectName("outline")
        self.collapse.clicked.connect(self.hide)
        row.addStretch()
        for w in (self.resume, self.cancel_btn, self.collapse):
            row.addWidget(w)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.task = None

    def begin(self, task, message):
        self.task = task
        self.start = monotonic()
        self.tick()
        self.timer.start(1000)
        self.log.clear()
        self.resume.hide()
        self.cancel_btn.show()
        self.cancel_btn.setEnabled(True)
        self.collapse.setText("后台运行")
        self.update_status(message)

    def tick(self):
        n = int(monotonic() - self.start)
        self.elapsed.setText(f"已用时 {n // 60:02d}:{n % 60:02d}")

    def stop(self):
        if self.task:
            self.task.cancel.set()
            self.cancel_btn.setEnabled(False)
            self.stage.setText("正在取消，等待已发出的请求结束…")

    def update_status(self, text):
        self.log.appendPlainText(text)
        if self.task and self.task.cancel.is_set():
            return
        self.stage.setText(text[:190])
        match = re.search(r"(\d+)\s*/\s*(\d+)", text)
        if match:
            n, total = map(int, match.groups())
            self.bar.setRange(0, total)
            self.bar.setValue(n)
        elif " · " not in text:
            self.bar.setRange(0, 0)

    def end(self, message, success, can_retry):
        self.timer.stop()
        self.task = None
        self.update_status(message)
        self.bar.setRange(0, 1)
        self.bar.setValue(int(success))
        self.cancel_btn.hide()
        self.collapse.setText("关闭")
        self.resume.setVisible(can_retry)
