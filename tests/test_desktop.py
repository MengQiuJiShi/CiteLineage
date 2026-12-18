"""Offline regression checks for the desktop collection and the reading pane."""

import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path

from citelineage.desktop.analysis import _locate, _paragraphs
from citelineage.desktop.library import Library, Paper


def paper(key, title, text, refs=None):
    row = {"id": "B:p1:1", "section": "Introduction", "text": text}
    return Paper(key, title, "", "", [row], references=refs or [])


class DesktopLibraryTests(unittest.TestCase):
    def test_arrow_starts_at_cited_work_in_either_import_order(self):
        a = paper("a", "A Test of Sequence Models", "We evaluate a model.")
        b = paper(
            "b", "A Later Paper", "We use the model [3, 7].", ["[7] Smith. A Test of Sequence Models. 2018."]
        )
        with tempfile.TemporaryDirectory() as folder:
            for first, second in [(a, b), (b, a)]:
                library = Library(Path(folder))
                library.papers = {first.id: first, second.id: second}
                library._connect({second.id})
                library.save()
                loaded = Library(Path(folder))
                loaded.load()
                self.assertEqual([(e.source, e.target) for e in loaded.edges], [("a", "b")])
                row = loaded.edges[0].items[0]["paragraph"]
                self.assertEqual(row["citation_marker"], "7")
                self.assertEqual(row["text"], b.paragraphs[0]["text"])

    def test_changing_roles_preserves_the_library(self):
        p = paper("one", "Study", "A paragraph.")
        cited = _paragraphs(p, "A")
        citing = _paragraphs(p, "B")
        self.assertEqual(cited[0]["id"], "A:p1:1")
        self.assertEqual(p.paragraphs[0]["id"], "B:p1:1")
        located = _locate([{"paragraph": cited[0]}], citing)
        self.assertEqual(located[0]["id"], "B:p1:1")


@unittest.skipUnless(find_spec("PySide6"), "Requires the optional desktop dependencies")
class DesktopReaderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])

    def test_table_across_lines_opens_in_original_text(self):
        from citelineage.desktop.reading import ReadingDialog

        a = paper("a", "Earlier", "Methods.")
        b = paper("b", "Later", "📊 Results\nModel | Score\nAlpha [7] | 91")
        dialog = ReadingDialog(None, a, b, {"paragraph": b.paragraphs[0]})
        cursor, _, exact = dialog.right.hits[0]
        self.assertTrue(exact)
        self.assertEqual(cursor.selectedText().replace("\u2029", "\n"), b.paragraphs[0]["text"])
        dialog.close()

    def test_numeric_marker_does_not_highlight_a_year(self):
        from citelineage.desktop.inspector import Quote

        text = "In 2012, we used methods [12, 2]."
        self.assertEqual(Quote(text, "2").highlight_range(), (text.index("2]"), 1))

    def test_upstream_only_and_pending_edge(self):
        from PySide6.QtWidgets import QPushButton

        from citelineage.desktop.app import Window
        from citelineage.search import Record

        with tempfile.TemporaryDirectory() as storage:
            lib = Library(Path(storage))
            (b,) = lib.add_records([Record("Later", "demo:b")])
            (a,) = lib.add_records([Record("Earlier", "demo:a")], "references", b)
            window = Window(lib)
            self.assertFalse(window.online.isEnabled())
            window.select((a, b))
            self.assertTrue(window.panel.run_btn.isHidden())
            self.assertFalse(window.panel.read_btn.isEnabled())
            window.panel.discovery_enabled = True
            window.select((b,))
            buttons = [btn for btn in window.panel.body.findChildren(QPushButton) if btn.text() == "在线查找"]
            self.assertEqual(len(buttons), 1)
            calls = []
            window.panel.discover.connect(lambda mode, seed: calls.append((mode, seed)))
            buttons[0].click()
            self.assertEqual(calls, [("references", b)])
            window.close()
