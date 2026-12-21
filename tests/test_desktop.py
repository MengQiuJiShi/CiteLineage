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
                library = Library(Path(folder) / first.id)
                library.papers = {first.id: first, second.id: second}
                library._connect({second.id})
                library.save()
                loaded = Library(Path(folder) / first.id)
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

    def test_summary_counts_verified_works_and_completed_negative_results(self):
        from citelineage.desktop.inspector import summarize_edges
        from citelineage.desktop.library import Edge

        edge = Edge("a", "b", [{"claims": [{"relation": "沿用"}]}, {"claims": [{"relation": "沿用"}]}])
        empty = Edge("c", "b", [{"claims": [], "reason": "不足"}])
        flagged = Edge("d", "b", edge.items)
        flagged.review_reason = "待核对"
        self.assertTrue(empty.analyzed)
        self.assertFalse(flagged.analyzed)
        summary = summarize_edges([edge, empty, flagged])
        self.assertIn("1/3", summary)
        self.assertIn("沿用 1", summary)
        self.assertIn("定位 3 处", summary)

    def test_preview_blocks_both_actions_and_upgrades_on_import(self):
        from unittest.mock import patch

        from citelineage.desktop.app import Window
        from citelineage.desktop.library import Edge
        from citelineage.desktop.reading import ReadingDialog

        with tempfile.TemporaryDirectory() as storage:
            lib = Library(Path(storage))
            a = paper("a", "Earlier paper", "Earlier paper. Preview")
            a.paragraphs[0]["section"] = "Online Abstract & Overview"
            b = paper("b", "Later", "As in [1].")
            lib.papers = {"a": a, "b": b}
            edge = Edge("a", "b", [{"paragraph": b.paragraphs[0], "claims": [], "reason": ""}])
            lib.edges = [edge]
            win = Window(lib, env_path=Path(storage) / ".env")
            win.select(("a", "b"))
            self.assertTrue(win.panel.run_btn.isHidden())
            with (
                patch.object(win, "start_task") as task,
                patch("citelineage.desktop.app.QInputDialog.getText") as prompt,
            ):
                win.start_analysis(edge)
                win.start_batch_analysis("b", api_key="test")
                task.assert_not_called()
                prompt.assert_not_called()
            win.close()
            dialog = ReadingDialog(None, a)
            self.assertIn("阅读摘要", dialog.windowTitle())
            self.assertNotIn("Earlier paper.", dialog.left.body.toPlainText())
            dialog.close()
            path = Path(storage) / "test.pdf"
            path.touch()
            parsed = paper("new", "Earlier paper", "Full methods")
            with patch("citelineage.desktop.library._paper_from_pdf", return_value=parsed):
                self.assertEqual(lib.import_pdfs([path]), ["a"])
            self.assertTrue(lib.papers["a"].has_fulltext)
            lib.attach_online_paragraphs("a", a.paragraphs)
            self.assertEqual(lib.papers["a"].paragraphs[0]["text"], "Full methods")

    def test_pdf_page_render_and_search(self):
        import pymupdf

        from citelineage.desktop.reading import ReadingDialog

        with tempfile.TemporaryDirectory() as storage:
            path = Path(storage) / "test.pdf"
            with pymupdf.open() as doc:
                for text in ["Title", "Methods"]:
                    doc.new_page().insert_text((72, 72), text)
                doc.save(path)
            a = paper("a", "Example", "Methods")
            a.path = str(path)
            dialog = ReadingDialog(None, a)
            dialog.show()
            self.app.processEvents()
            pane = dialog.left
            self.assertIs(pane.stack.currentWidget(), pane.pages)
            pane.number.setValue(2)
            self.assertEqual(pane.pages.page, 2)
            self.assertFalse(pane.pages.image.pixmap().isNull())
            pane.search.setText("Methods")
            pane.search_next()
            self.assertIs(pane.stack.currentWidget(), pane.body)
            pane.toggle.click()
            self.assertIs(pane.stack.currentWidget(), pane.pages)
            dialog.close()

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
