"""桌面端本地账户与密钥配置弹窗，统一读写本地 .env 文件。"""

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLineEdit,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ..config import ACCOUNT_FIELDS, EXTRA_ENV_FIELDS, FieldSpec, load_env_values, save_env_file
from .style import GRAY, GREEN, box, button, label, line


def edit_env_settings(parent: QWidget | None, env_path: Path, storage: Path | None = None) -> bool:
    """打开账户与密钥配置窗口。点击保存后原子写入 env_path 并返回 True。"""
    dialog = QDialog(parent)
    dialog.setWindowTitle("检索与个人账户设置 (.env)")
    dialog.resize(660, 580)
    outer = QVBoxLayout(dialog)
    outer.setContentsMargins(22, 18, 22, 18)
    outer.setSpacing(10)

    outer.addWidget(label("检索与个人账户凭证", 19, True))
    outer.addWidget(
        label(
            f"保存位置：{env_path}\n所有密钥仅保存在本地 .env 文件（已被 .gitignore 忽略，不会上传至代码仓库）。",
            13,
            color=GRAY,
            wrap=True,
        )
    )
    outer.addWidget(line())

    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    form_widget, form = box(True, 12, (4, 8, 10, 8))
    scroll.setWidget(form_widget)
    outer.addWidget(scroll, 1)

    current = load_env_values(env_path, storage=storage, prefer_file=True)
    inputs: dict[str, QLineEdit] = {}

    def add_section(heading_text: str, specs: tuple[FieldSpec, ...]):
        form.addWidget(label(heading_text, 15, True, GREEN))
        for spec in specs:
            cell, col = box(True, 4)
            title_row, title_bar = box(gap=8)
            title_bar.addWidget(label(f"{spec.label}  ({spec.key})", 13, True))
            title_bar.addStretch()
            editor = QLineEdit(current.get(spec.key, ""))
            editor.setPlaceholderText(spec.placeholder)
            editor.setClearButtonEnabled(True)
            if spec.secret:
                editor.setEchoMode(QLineEdit.EchoMode.Password)
                toggle = button("显示", style="link")

                def switch_echo(_checked=False, field=editor, btn=toggle):
                    hidden = field.echoMode() == QLineEdit.EchoMode.Password
                    field.setEchoMode(QLineEdit.EchoMode.Normal if hidden else QLineEdit.EchoMode.Password)
                    btn.setText("隐藏" if hidden else "显示")

                toggle.clicked.connect(switch_echo)
                title_bar.addWidget(toggle)
            col.addWidget(title_row)
            col.addWidget(editor)
            form.addWidget(cell)
            inputs[spec.key] = editor

    add_section("第一部分 · 论文检索与全文下载凭证（优先使用 arXiv 与开放获取）", ACCOUNT_FIELDS)
    form.addWidget(line())
    add_section("第二部分 · 引用关系模型分析凭证（可选预填）", EXTRA_ENV_FIELDS)
    form.addStretch()

    outer.addWidget(line())
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
    save_btn = buttons.button(QDialogButtonBox.StandardButton.Save)
    save_btn.setText("保存至 .env")
    save_btn.setObjectName("primary")
    cancel_btn = buttons.button(QDialogButtonBox.StandardButton.Cancel)
    cancel_btn.setText("取消")
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    outer.addWidget(buttons)

    saved = False
    if dialog.exec() == QDialog.DialogCode.Accepted:
        updates = {key: editor.text().strip() for key, editor in inputs.items()}
        save_env_file(env_path, updates)
        saved = True
    dialog.deleteLater()
    return saved
