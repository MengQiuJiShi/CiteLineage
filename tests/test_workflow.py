"""Regression checks for restart, review, metadata management and downstream discovery."""

import json
import tempfile
import unittest
from dataclasses import asdict, replace
from importlib.util import find_spec
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

import pymupdf

from citelineage.academic import AcademicProvider, WorkMeta
from citelineage.config import AccountConfig
from citelineage.desktop.library import Edge, Library, Paper
from citelineage.downloader import DownloadError, PaperDownloader
from citelineage.ref_extractor import (
    parse_paper_references,
    resolve_single_reference,
    select_significant_references,
)
from citelineage.reference_pipeline import Options, quality, run_references
from citelineage.search import Record, lookup
from citelineage.tasks import Cancelled, Journal, stop_event


def sample():
    body = [dict(id="B:p1:1", section="Methods", text="We adapt the baseline [1].")]
    return Paper(
        "b",
        "Seed Paper",
        "",
        "",
        body,
        references=["[1] Smith. First Example Method. 2019.", "[2] Chen. Second Example Method. 2020."],
    )


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.lib = Library(self.root)
        self.lib.papers["b"] = sample()
        self.lib.save()
        self.job = Journal(self.root, "refs", "b")
        self.job.data.update(options=asdict(Options(confirm=False)), map_id="")
        self.provider = AcademicProvider(AccountConfig(), transport=lambda *_: (404, {}, b""))

    def test_full_title_beats_papers_mentioning_it(self):
        title = "Attention Is All You Need"
        related = WorkMeta(Record("When Attention Is All You Need for Training", "demo:similar"))
        with (
            patch.object(self.provider, "search_openalex_works", return_value=[related]),
            patch.object(self.provider, "search_s2_works", return_value=[]),
            patch.object(self.provider, "search_arxiv", return_value=[]),
            patch.object(
                self.provider,
                "_request_json",
                return_value={"results": [{"id": "https://openalex.org/W9999", "title": title}]},
            ) as call,
        ):
            self.assertEqual(self.provider.search(title, limit=1)[0].title, title)
            self.assertIn("title.search", call.call_args.args[0])

    def test_merge_and_downstream(self):
        rec = Record("Example", "doi:10.1234/main")
        work = WorkMeta(rec, doi="10.1234/main", arxiv_id="2301.12345")
        alias = WorkMeta(Record("Example", "arxiv:2301.12345"), arxiv_id="2301.12345")
        other = WorkMeta(Record("Example dataset", "openalex:W123"))
        with (
            patch.object(self.provider, "search_openalex_works", return_value=[other, work]),
            patch.object(self.provider, "search_s2_works", return_value=[work]),
            patch.object(self.provider, "search_arxiv", return_value=[alias]),
        ):
            self.assertEqual(self.provider.search("Example"), [rec, other.record])
        with (
            patch.object(self.provider, "resolve_work", return_value=WorkMeta(rec, openalex_id="W100")),
            patch.object(
                self.provider,
                "_request_json",
                return_value={"results": [{"id": "https://openalex.org/W333", "title": "Later paper"}]},
            ) as api,
        ):
            found = lookup(self.provider, "citations", rec, limit=2)
            self.assertIn("cites%3AW100", api.call_args.args[0])
        (later,) = self.lib.add_records(found, "citations", "b")
        self.assertEqual(self.lib.edges, [Edge("b", later, [])])
        self.lib.remove("b", later)
        self.lib.load()
        self.lib.add_records(found, "citations", "b")
        self.assertFalse(self.lib.edges)

    def test_rank_and_quality(self):
        seed = sample()
        a, b = parse_paper_references(seed.references, seed.paragraphs)
        top, _ = select_significant_references(
            seed.title, seed.paragraphs, [replace(b, can_download_pdf=True), a], top_k=1
        )
        self.assertEqual(top, [a])
        warning = quality(["[1] X", "[3] Y", "[3] Z"], [a, replace(b, number="3")])
        self.assertIn("缺失 2", warning)
        self.assertIn("重复编号 3", warning)

    def test_ambiguous_match(self):
        seed = sample()
        ref = parse_paper_references(seed.references, seed.paragraphs)[0]
        results = [WorkMeta(Record(ref.title, "demo:" + str(i), "Smith", "2019")) for i in range(2)]
        with patch.object(self.provider, "search_openalex_works", return_value=results):
            rec, result = resolve_single_reference(ref, self.provider)
        self.assertTrue(rec.external_id.startswith("ref:"))
        self.assertEqual(len(result.alternatives), 2)

    def test_reject_wrong_pdf(self):
        with pymupdf.open() as doc:
            page = doc.new_page()
            page.insert_text((50, 50), "Unrelated marine dataset")
            data = doc.tobytes()
        dl = PaperDownloader(AccountConfig(), transport=lambda *_: (200, {}, data))
        with patch.object(dl, "resolve_candidates", return_value=[("example", "https://example.org", {})]):
            with self.assertRaisesRegex(DownloadError, "标题不符"):
                dl.download(Record("Learning image segmentation"), self.root)
        self.assertEqual(list(self.root.glob("*.pdf")), [])

    def test_restart_after_cancel_then_retry_only_failed(self):
        seed = self.lib.papers["b"]
        seed.references = []
        self.lib.save()
        provider = Mock()
        provider.references.return_value = [
            Record("A", "demo:a"),
            Record("C", "demo:c"),
            Record("D", "demo:d"),
        ]
        dl = Mock()
        dl.download.side_effect = DownloadError("offline")
        calls = []
        event = Event()

        def fetch(rec, *args, **kwargs):
            if event.is_set():
                raise Cancelled()
            calls.append(rec.title)
            if len(calls) == 1:
                event.set()
            if rec.title == "C" and calls.count("C") == 1:
                raise DownloadError("denied")
            return None, seed.paragraphs, [], "online"

        dl.fetch_readable_fulltext.side_effect = fetch

        def run(job):
            return run_references(self.lib, provider, dl, job, "", lambda _: None, None)

        token = stop_event.set(event)
        try:
            with self.assertRaises(Cancelled):
                run(self.job)
        finally:
            stop_event.reset(token)
            event.clear()
        self.lib.load()
        self.assertEqual(calls, ["A"])
        (job,) = Journal.pending(self.root)
        self.assertEqual(len(job.data["done"]), 1)
        run(job)
        self.assertCountEqual(calls, ["A", "C", "D"])
        (job,) = Journal.pending(self.root)
        run(job)
        self.assertCountEqual(calls, ["A", "C", "D", "C"])
        self.assertFalse(Journal.pending(self.root))
        provider.references.assert_called_once()

    def test_edit_does_not_overwrite_paper_when_old_id_is_added_again(self):
        old = Record("Example", "demo:x")
        (first,) = self.lib.add_records([old])
        self.lib.edit_record(first, Record("Correction", "demo:y"))
        (second,) = self.lib.add_records([old])
        self.assertNotEqual(first, second)
        self.assertEqual(self.lib.papers[first].external_id, "demo:y")

    def test_retry_only_one_failure(self):
        self.lib.papers["b"].references = []
        self.lib.save()
        provider = Mock()
        provider.references.return_value = [Record("A", "demo:a"), Record("C", "demo:c")]
        dl = Mock()
        dl.download.side_effect = DownloadError("offline")
        dl.fetch_readable_fulltext.side_effect = DownloadError("denied")
        run_references(self.lib, provider, dl, self.job, "", lambda _: None, None)
        (job,) = Journal.pending(self.root)
        self.assertEqual(len(job.data["errors"]), 2)
        job.only = next(iter(job.data["errors"]))
        dl.fetch_readable_fulltext.side_effect = None
        dl.fetch_readable_fulltext.return_value = (None, sample().paragraphs, [], "online")
        run_references(self.lib, provider, dl, job, "", lambda _: None, None)
        self.assertEqual(dl.fetch_readable_fulltext.call_count, 3)
        self.assertEqual(len(job.data["errors"]), 1)
        self.assertTrue(self.lib.papers[job.only].has_fulltext)

    def test_old_library_edit_delete(self):
        self.lib = Library(self.root / "legacy")
        self.lib.storage.mkdir()
        data = {"papers": [asdict(sample())], "edges": []}
        data["papers"][0].pop("ignored_sources")
        self.lib.db.legacy.write_text(json.dumps(data), encoding="utf8")
        self.lib.load()
        self.lib.edit_record("b", Record("Edited", "demo:edited"))
        (pid,) = self.lib.add_records([Record("Earlier", "demo:a")], "references", "b")
        self.lib.remove(pid)
        self.lib.load()
        self.assertFalse(self.lib.edges)
        self.assertEqual(self.lib.papers["b"].title, "Edited")


@unittest.skipUnless(find_spec("PySide6"), "Desktop required")
class DesktopWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])

    def setUp(self):
        from citelineage.desktop.app import Window

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.lib = Library(Path(tmp.name))
        self.lib.papers["b"] = sample()
        self.lib.save()
        self.win = Window(self.lib)
        self.addCleanup(self.win.close)

    def test_fulltext_buttons_skip_abstract_and_persist(self):
        from PySide6.QtWidgets import QPushButton

        from citelineage.ref_extractor import ParsedReference

        w = self.win
        w.downloader = Mock()
        w.panel.download_enabled = True
        w.select(("b",))
        pairs = []
        for i in range(2):
            rec = Record("Test paper " + str(i), "demo:" + str(i))
            r = ParsedReference(
                i,
                rec.title,
                str(i),
                title=rec.title,
                external_id=rec.external_id,
                items=[dict(paragraph=sample().paragraphs[0], claims=[], reason="")],
            )
            pairs.append((rec, r))

        def fetch(rec, *args, **kwargs):
            section = "Abstract" if rec.external_id == "demo:0" else "Methods"
            return None, [dict(id="B:p1:1", section=section, text="paper text")], [], section

        w.downloader.fetch_readable_fulltext.side_effect = fetch
        for prefix in ["快速查找", "自动获取全文"]:
            button = next(b for b in w.panel.body.findChildren(QPushButton) if b.text().startswith(prefix))
            with (
                patch(
                    "citelineage.desktop.app.skim_and_filter_accessible_references", return_value=(pairs, [])
                ),
                patch("citelineage.desktop.app.load_env_values", return_value={}),
                patch("citelineage.desktop.app.QMessageBox.warning") as warning,
            ):
                button.click()
                self.assertTrue(w.worker.wait(5000))
                self.app.processEvents()
                warning.assert_not_called()
            self.lib.load()
            self.assertEqual(len(self.lib.edges), 1)
            self.assertEqual(self.lib.papers[self.lib.edges[0].source].external_id, "demo:1")
            self.assertTrue(self.lib.papers["b"].search_log)
            self.assertEqual(len(self.lib.papers["b"].reference_pool), 1)

    def test_batch_failure_and_restart(self):
        w = self.win
        for pid in ["a", "c"]:
            p = sample()
            p.id = pid
            self.lib.papers[pid] = p
            self.lib.edges.append(Edge(pid, "b", [dict(paragraph=p.paragraphs[0], claims=[], reason="")]))
        self.lib.save()
        good = [dict(paragraph=sample().paragraphs[0], claims=[], reason="checked")]
        attempts = []

        def simulate(source, *args, **kwargs):
            attempts.append(source.id)
            if source.id == "c" and attempts.count("c") == 1:
                raise RuntimeError("offline")
            return good

        with patch("citelineage.desktop.app.analyze", side_effect=simulate) as api:
            w.start_batch_analysis("b", api_key="fake-key")
            self.assertTrue(w.worker.wait(5000))
            self.app.processEvents()
            self.lib.load()
            self.assertEqual(self.lib.edges[0].items, good)
            (job,) = w.pending_jobs()
            self.assertNotIn("fake-key", json.dumps(job.data))
            w.start_batch_analysis("b", api_key="fake-key", job=job)
            self.assertTrue(w.worker.wait(5000))
            self.app.processEvents()
            self.assertEqual(api.call_count, 3)
            self.assertFalse(w.pending_jobs())

    def test_reselection_is_local_to_one_map(self):
        a, c, manual = self.lib.add_records([Record(n, "demo:" + n) for n in ("A", "C", "Manual")])
        w = self.win
        first = w.create_saved_map("One", "b", ["b", manual])
        second = w.create_saved_map("Two", "b", ["b", a])
        w.register_references(first["id"], "b", [a, manual])
        w.register_references(first["id"], "b", [c])
        self.assertEqual(set(first["papers"]), {"b", manual, c})
        self.assertIn(a, second["papers"])
        self.assertIn(a, self.lib.papers)

    def test_cancel_from_progress_dialog(self):
        from citelineage.tasks import check_stop

        started = Event()
        wait = Event()

        def work(progress):
            started.set()
            wait.wait(3)
            check_stop()
            return "not cancelled"

        complete = Mock()
        self.win.start_task("测试取消", work, complete)
        self.assertTrue(started.wait(3))
        self.win.task_dialog.cancel_btn.click()
        wait.set()
        self.assertTrue(self.win.worker.wait(3000))
        self.app.processEvents()
        complete.assert_not_called()
        self.assertIsNone(self.win.worker)
        self.assertIn("已取消", self.win.message.text())
        self.assertTrue(self.win.upload.isEnabled())

    def test_review_in_real_event_loop(self):
        from PySide6.QtCore import QEventLoop, Qt, QTimer

        from citelineage.desktop.reference_picker import ReferencePicker

        w = self.win
        w.show()
        self.app.processEvents()
        first = w.create_saved_map("First", "b", ["b"])
        second = w.create_saved_map("Second", "b", ["b"])
        w.switch_map(first["id"])
        visited = []
        loop = QEventLoop()

        def tick():
            if w.worker is None:
                loop.quit()
                return
            dialog = self.app.activeModalWidget()
            if isinstance(dialog, ReferencePicker):
                visited.append(len(dialog.selected))
                dialog.table.sortItems(2, Qt.SortOrder.DescendingOrder)
                dialog.search.setText("Second")
                dialog.table.item(0, 0).setCheckState(Qt.CheckState.Checked)
                dialog.accept()

        timer = QTimer()
        timer.timeout.connect(tick)
        timer.start(20)
        with (
            patch("citelineage.desktop.app.configure", return_value=Options(mode="手动选择", download=False)),
            patch("citelineage.desktop.app.QMessageBox.warning") as warn,
        ):
            w.discover("references", "b")
            w.switch_map(second["id"])
            QTimer.singleShot(5000, loop.quit)
            loop.exec()
            timer.stop()
            warn.assert_not_called()
        self.assertEqual(visited, [0])
        self.assertIsNone(w.worker)
        self.assertEqual(len(second["papers"]), 1)
        self.assertEqual(len(first["papers"]), 2)
        self.assertIn("Second", w.library.papers[first["papers"][1]].title)
        self.assertEqual(len(w.library.papers["b"].reference_pool), 1)
        w.switch_map(first["id"])
        pid = first["papers"][1]
        w.remove_from_map(pid)
        self.assertIn(pid, w.library.papers)
        self.assertNotIn(pid, first["papers"])
