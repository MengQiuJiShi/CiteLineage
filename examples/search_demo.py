"""在临时库演示检索接入。题录均为虚构，关闭窗口后不会写入日常文献库。"""

import tempfile
from pathlib import Path

from PySide6.QtWidgets import QApplication

from citelineage.desktop.app import Window
from citelineage.desktop.library import Library
from citelineage.desktop.style import STYLE, font
from citelineage.search import Record

SEED = Record("A Study of Example Models", "demo:study", "Lin", "2025")
PRIOR = Record("An Earlier Example Method", "demo:method", "Chen", "2022")


class DemoProvider:
    def search(self, query: str, *, limit: int):
        return [p for p in (SEED, PRIOR) if query.casefold() in p.title.casefold()][:limit]

    def references(self, seed: Record, *, limit: int):
        # 查 B 的参考文献，返回 A。由文献库构造 A → B。
        return [PRIOR][:limit] if seed.external_id == SEED.external_id else []


def main():
    app = QApplication([])
    app.setStyle("Fusion")
    app.setFont(font(14))
    app.setStyleSheet(STYLE)
    with tempfile.TemporaryDirectory() as temp:
        library = Library(Path(temp))
        library.add_records([SEED])
        window = Window(library, DemoProvider())
        window.setWindowTitle("CiteLineage · 离线检索示例（临时文献库）")
        window.show()
        return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
