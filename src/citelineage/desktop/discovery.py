"""检索结果只有在用户勾选并确认以后才写入本地库。"""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QListWidget, QListWidgetItem, QVBoxLayout, QWidget

from ..search import Record
from .style import label


def choose_records(parent: QWidget, records: list[Record], title: str) -> list[Record]:
    dialog = QDialog(parent)
    dialog.setWindowTitle(title)
    dialog.resize(680, 480)
    layout = QVBoxLayout(dialog)
    layout.addWidget(label(f"找到 {len(records)} 条题录，请勾选需要的论文", 17, True))
    results = QListWidget()
    results.setWordWrap(True)
    results.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    layout.addWidget(results)
    for record in records:
        details = "   ·   ".join(filter(None, [record.author, record.year, record.external_id]))
        item = QListWidgetItem(record.title + "\n" + details)
        item.setCheckState(Qt.CheckState.Unchecked)
        results.addItem(item)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    confirm = buttons.button(QDialogButtonBox.StandardButton.Ok)
    confirm.setText("加入地图")
    confirm.setEnabled(False)
    buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)

    def selected():
        return [r for i, r in enumerate(records) if results.item(i).checkState() == Qt.CheckState.Checked]

    results.itemChanged.connect(lambda: confirm.setEnabled(bool(selected())))
    picked = selected() if dialog.exec() == QDialog.DialogCode.Accepted else []
    dialog.deleteLater()
    return picked
