"""Offline integration between the SQLite workspace, analysis and desktop workflows."""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import asdict, replace
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import Mock, patch

from citelineage.desktop.database import SCHEMA
from citelineage.desktop.library import Edge, Library, Paper, _evidence_key
from citelineage.lineage import findings, route_report, routes, shared_objects, synthesize
from citelineage.ref_extractor import ParsedReference
from citelineage.reference_pipeline import Options, run_references
from citelineage.tasks import Journal


def paper(k):
    return Paper(
        k,
        k.upper(),
        "",
        str(2010 + ord(k) - 97),
        [dict(id="B:p1:1", section="Methods", text=f"{k} uses sparse attention.")],
        external_id="demo:" + k,
    )


def link(a, b):
    evidence = [
        {"id": role + ":p1:1", "quote": paper(k).paragraphs[0]["text"]} for role, k in (("A", a), ("B", b))
    ]
    claim = dict(relation="沿用", statement="沿用稀疏注意力", attribution="明确陈述", evidence=evidence)
    return Edge(
        a,
        b,
        [dict(paragraph=paper(b).paragraphs[0], claims=[claim], reason="")],
        [dict(kind="沿用", text="沿用了注意力机制", refs=["1.1"], inferred=False)],
    )


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.lib = Library(self.folder)
        self.lib.papers = {k: paper(k) for k in "abc"}
        self.lib.edges = [link("a", "b"), link("b", "c")]

    def test_local_fusion_v1_preserves_extra_data(self):
        self.lib.save()
        with self.lib.db.connect(write=True) as db:
            db.execute(
                "CREATE TABLE edge_summaries AS SELECT source,target,findings AS rows_json,note,evidence_hash AS digest FROM edge_syntheses"
            )
            db.execute("CREATE TABLE ignored_sources(paper TEXT,ids TEXT)")
            db.execute("INSERT INTO ignored_sources VALUES('c',?)", (json.dumps(["a"]),))
            for table in (
                "job_items",
                "analysis_jobs",
                "edge_syntheses",
                "analysis_history",
                "dismissed_edges",
            ):
                db.execute("DROP TABLE " + table)
            db.execute("PRAGMA user_version=1")
        self.lib.load()
        self.lib.save()
        self.lib.load()
        self.assertEqual(self.lib.papers["c"].ignored_sources, ["a"])
        self.assertEqual(self.lib.edges[0].synthesis, link("a", "b").synthesis)

    def test_replace_summary_history_and_no_duplicate(self):
        self.lib.save()
        self.lib.edges[0].synthesis[0]["text"] = "新的综合结论"
        self.lib.save()
        self.lib.save()
        (archived,) = self.lib.db.previous_analyses("a", "b")
        self.assertEqual(archived[2], link("a", "b").synthesis)
        self.lib.load()
        self.assertEqual(self.lib.edges[0].synthesis[0]["text"], "新的综合结论")

    @unittest.skipUnless(find_spec("PySide6"), "Desktop required")
    def test_account_error_resumes_only_synthesis(self):
        from PySide6.QtWidgets import QApplication

        from citelineage.client import account_failure
        from citelineage.desktop.app import Window

        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        self.lib.save()
        win = Window(self.lib)
        self.addCleanup(win.close)
        job = Journal(self.folder, "batch", "b")
        job.data.update(ids=["a"], mode="深度分析")

        def fail(*args):
            account_failure.get().append("余额不足")
            return [], "余额不足，综合未完成"

        with (
            patch("citelineage.desktop.app.analyze", return_value=link("a", "b").items),
            patch("citelineage.desktop.app.summarize", side_effect=fail),
        ):
            win.start_batch_analysis("b", api_key="mock", job=job)
            self.assertTrue(win.worker.wait(5000))
            app.processEvents()
        (pending,) = win.pending_jobs()
        self.assertNotIn("a", pending.data["done"])
        with (
            patch("citelineage.desktop.app.analyze") as full,
            patch(
                "citelineage.desktop.app.summarize", return_value=(link("a", "b").synthesis, "")
            ) as summary,
        ):
            win.start_batch_analysis("b", api_key="mock", job=pending)
            self.assertTrue(win.worker.wait(5000))
            app.processEvents()
            full.assert_not_called()
            summary.assert_called_once()
        self.assertFalse(win.pending_jobs())

    def test_v1_upgrade_in_place(self):
        with closing(sqlite3.connect(self.lib.file)) as db, db:
            db.executescript(SCHEMA)
            db.execute("PRAGMA user_version=1")
            db.execute("INSERT INTO workspace VALUES(1,7,'')")
            db.execute("INSERT INTO papers VALUES('a',0,'Paper A','','','','','','[]','old')")
            db.execute("INSERT INTO notes VALUES('test','[1]')")
        self.lib.load()
        self.assertEqual(self.lib.revision, 7)
        self.assertEqual(self.lib.papers["a"].title, "Paper A")
        self.assertEqual(self.lib.db.note("test"), [1])
        self.lib.save()
        with self.lib.db.connect() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (2,))
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_feature_json_and_tasks_upgrade(self):
        self.lib.papers["c"].ignored_sources = ["a"]
        papers = [asdict(p) for p in self.lib.papers.values()]
        for p in papers:
            del p["search_log"]
        data = dict(
            papers=papers,
            edges=[dict(source=e.source, target=e.target, items=e.items) for e in self.lib.edges],
            syntheses={_evidence_key(e): dict(rows=e.synthesis, note="旧综合") for e in self.lib.edges},
        )
        self.lib.db.legacy.write_text(json.dumps(data), encoding="utf8")
        j = Journal(self.folder, "batch", "b")
        j.data.update(ids=["a"])
        j.path.parent.mkdir()
        j.path.write_text(json.dumps(j.data), encoding="utf8")
        self.lib.load()
        self.lib.papers["b"].search_log = ["updated"]
        self.lib.save()
        self.lib.load()
        self.assertEqual(self.lib.papers["c"].ignored_sources, ["a"])
        self.assertEqual(self.lib.edges[0].synthesis_note, "旧综合")
        self.assertEqual(len(routes(self.lib.edges, "c")), 1)
        self.assertEqual(json.loads(self.lib.db.legacy.read_text()), data)
        (job,) = Journal.pending(self.folder)
        job.finish()
        self.lib.load()
        self.assertFalse(Journal.pending(self.folder))

    def test_archive_and_stale_results(self):
        self.lib.save()
        self.lib.edges = self.lib._invalidate("a", self.lib.edges)
        self.lib.save()
        self.lib.load()
        self.assertFalse(routes(self.lib.edges, "c"))
        self.assertFalse(self.lib.edges[0].synthesis)
        self.assertTrue(self.lib.edges[1].synthesis)
        with self.lib.db.connect() as db:
            (old,) = db.execute("SELECT findings FROM analysis_history").fetchone()
            self.assertEqual(json.loads(old), link("a", "b").synthesis)
        self.lib.edges[1].review_reason = "stale"
        self.assertFalse(findings(self.lib.edges[1]))
        self.assertNotIn("沿用了注意力机制", route_report(self.lib.papers, self.lib.edges))

    def test_checkpoint_rolls_back_together(self):
        self.lib.save()
        job = Journal(self.folder, "batch", "b")
        job.save()
        updated = replace(self.lib.edges[0], synthesis=[], synthesis_note="changed")
        with patch.object(job, "save", side_effect=RuntimeError("stop")), self.assertRaises(RuntimeError):
            self.lib.db.save_analysis(updated, self.lib.revision, job)
        self.lib.load()
        self.assertTrue(self.lib.edges[0].synthesis)
        self.assertFalse(Journal.pending(self.folder)[0].data["done"])

    def test_unverified_or_invalid_summary_not_used(self):
        edge = self.lib.edges[0]
        edge.synthesis[0]["refs"] = ["99.1"]
        self.lib.save()
        self.assertFalse(edge.synthesis)
        edge.items[0]["claims"][0]["evidence"].pop()
        self.assertFalse(routes(self.lib.edges, "c"))

    def test_shared_term_requires_both_sides_and_review(self):
        for e in self.lib.edges:
            draft = [
                dict(e.synthesis[0], technical_object="sparse attention"),
                dict(e.synthesis[0], technical_object="invented"),
            ]
            api = Mock(side_effect=[{"findings": draft}, {"supported": [0, 1]}])
            e.synthesis = synthesize(e.items, api, lambda _: None)
            self.assertNotIn("technical_object", e.synthesis[1])
        self.assertEqual(shared_objects(self.lib.edges), {"sparse attention"})
        report = route_report(self.lib.papers, self.lib.edges)
        self.assertIn("a uses sparse attention.", report)
        self.assertIn("c uses sparse attention.", report)

    def test_resume_match_and_clear_items(self):
        self.lib.save()
        job = Journal(self.folder, "refs", "a")
        job.data.update(matched={})
        job.save()
        job.checkpoint_item("matched", "1", {"title": "first"})
        job.checkpoint_item("matched", "2", {"title": "second"})
        job.checkpoint_item("fetched", "demo:b", paper("b").paragraphs)
        job.save()
        (restored,) = Journal.pending(self.folder)
        self.assertEqual(restored.data, job.data)
        restored.finish()
        with self.lib.db.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM job_items").fetchone(), (0,))

    def test_synthesis_search_and_history(self):
        self.lib.save()
        self.assertEqual(set(self.lib.db.search_text("沿用了注意力机制")), set("abc"))
        self.lib.edges = self.lib._invalidate("b", self.lib.edges)
        self.lib.save()
        self.assertEqual(self.lib.db.search_text("沿用了注意力机制"), {})
        (archived,) = self.lib.db.previous_analyses("a", "b")
        self.assertEqual(archived[2], link("a", "b").synthesis)

    def test_priority_replaces_abstract(self):
        self.lib.papers = {"b": paper("b")}
        self.lib.edges = []
        self.lib.save()
        refs = [
            ParsedReference(
                i,
                "Candidate",
                "",
                title=k,
                external_id="demo:" + k,
                items=[dict(paragraph=paper("b").paragraphs[0], claims=[], reason="")],
            )
            for i, k in enumerate("ad", 1)
        ]
        j = Journal(self.folder, "refs", "b")
        j.data.update(
            options=asdict(Options(mode="分析优先", count=1)),
            parsed=[asdict(r) for r in refs],
            matched={},
            warning="",
            selected=[asdict(r) for r in refs],
            rest=[],
            priority=True,
        )
        dl = Mock()
        dl.fetch_readable_fulltext.side_effect = [
            (None, [dict(id="1", section="Abstract", text="preview")], [], "preview"),
            (None, paper("d").paragraphs, [], "online"),
        ]
        run_references(self.lib, None, dl, j, "", lambda _: None, None)
        self.lib.load()
        self.assertEqual(len(self.lib.edges), 1)
        self.assertEqual(self.lib.papers[self.lib.edges[0].source].external_id, "demo:d")
        self.assertEqual(self.lib.papers["b"].reference_pool[0]["external_id"], "demo:a")
        self.assertFalse(Journal.pending(self.folder))

    @unittest.skipUnless(find_spec("PySide6"), "Desktop required")
    def test_timeline_and_summary_only(self):
        from PySide6.QtWidgets import QApplication

        from citelineage.desktop.app import Window, analyze_pair

        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        self.lib.save()
        win = Window(self.lib)
        self.addCleanup(win.close)
        win.filter = "演进"
        win.rebuild()
        win.show()
        app.processEvents()
        self.assertLess(win.graph.positions["a"].x(), win.graph.positions["c"].x())
        self.assertFalse(win.graph.grab().isNull())
        e = self.lib.edges[0]
        with (
            patch("citelineage.desktop.app.analyze") as analyze,
            patch("citelineage.desktop.app.summarize", return_value=(e.synthesis, "")) as summary,
        ):
            analyze_pair(paper("a"), paper("b"), e, "key", self.lib.db, lambda _: None, "仅综合已有证据")
            analyze.assert_not_called()
            summary.assert_called_once()
