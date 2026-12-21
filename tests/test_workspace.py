"""Migration, transactional edits and bounded search. No live traffic."""

import json
import sqlite3
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import Mock, patch

from citelineage.academic import AcademicProvider, WorkMeta, merge_search_results
from citelineage.desktop.library import Edge, Library, Paper
from citelineage.pdf_reader import Reader
from citelineage.ref_extractor import ParsedReference, retry_unresolved
from citelineage.search import Record


class SQLiteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.library = Library(self.folder)
        self.legacy = self.folder / "library.json"
        p = {"id": "B:p1:1", "text": "Method [2] here", "section": "Methods", "custom": "extra"}
        self.data = {
            "papers": [asdict(Paper("a", "First", "", "", [])), asdict(Paper("b", "Second", "", "", [p]))],
            "edges": [
                asdict(
                    Edge(
                        "a",
                        "b",
                        [
                            {
                                "paragraph": p,
                                "claims": [{"relation": "背景", "statement": "支持背景", "evidence": []}],
                                "reason": "",
                            }
                        ],
                    )
                )
            ],
        }
        self.legacy.write_text(json.dumps(self.data), "utf-8")

    def test_migrate_sql_and_rollback(self):
        prefs = {"favorites": ["a"], "maps": [{"id": "x", "papers": ["a", "b"]}]}
        (self.folder / "desktop.json").write_text(json.dumps(prefs), "utf8")
        library = self.library
        library.load()
        self.assertEqual(library.neighbors("a"), ["b"])
        self.assertEqual(library.neighbors("b"), ["a"])
        self.assertEqual(library.db.preferences(), prefs)
        self.assertEqual(set(library.db.search_text("METHOD [2]")), {"b"})
        self.assertEqual(set(library.db.search_text("支持背景")), {"a", "b"})
        self.assertEqual(library.db.read()[1][0], self.data["papers"])
        before = library.db.read()
        draft = library.stage()
        draft.edges[0].items[0]["reason"] = "draft"
        self.assertEqual(library.edges[0].items[0]["reason"], "")
        draft.add_records([Record("Example", "demo:x")])
        self.assertEqual(library.db.read(), before)
        draft.edges.append(Edge("x", "missing", []))
        with self.assertRaises(sqlite3.IntegrityError):
            draft.publish()
        self.assertEqual(library.db.read(), before)
        self.assertEqual(json.loads(self.legacy.read_text()), self.data)
        other = Library(self.folder)
        other.load()
        library.add_records([Record("New paper", "demo:new")])
        with self.assertRaisesRegex(ValueError, "已更新"):
            other.save()
        library.load()
        self.assertEqual(len(library.papers), 3)

    def test_migration_failure_is_retryable(self):
        with patch("citelineage.desktop.database._read", return_value=([], [])):
            with self.assertRaisesRegex(ValueError, "回读"):
                self.library.load()
        self.assertFalse(self.library.file.exists())
        self.library.load()
        self.assertEqual(len(self.library.edges), 1)

    def test_legacy_modified_after_migration(self):
        self.library.load()
        self.legacy.write_text("{}", "utf8")
        with self.assertRaisesRegex(ValueError, "另一个版本"):
            self.library.load()

    def test_legacy_prevents_premature_creation(self):
        with self.assertRaisesRegex(ValueError, "未迁移"):
            self.library.db.save_preferences({})
        self.assertFalse(self.library.file.exists())
        self.library.load()
        self.legacy.write_text("{}", "utf8")
        with self.assertRaisesRegex(ValueError, "另一个版本"):
            self.library.save()

    def test_sql_notes_reused(self):
        self.library.load()
        api = Mock(model="demo", return_value={"notes": [{"point": "ok", "ids": ["A:p1:1"]}]})
        paragraph = {"id": "A:p1:1", "text": "A sentence.", "section": "Methods"}
        for _ in range(2):
            Reader([paragraph], api, self.library.db)
        api.assert_called_once()


class ToolTests(unittest.TestCase):
    def test_acl_official_pdf(self):
        from citelineage.downloader import _acl_pdf

        for slug in ("P16-1008", "2024.emnlp-main.1255"):
            self.assertEqual(_acl_pdf("10.18653/v1/" + slug.lower()), f"https://aclanthology.org/{slug}.pdf")
        self.assertFalse(_acl_pdf("10.18653/v1/../paper"))

    def test_merge_sources_without_collapsing_homonyms(self):
        a = WorkMeta(Record("A paper", "openalex:W1"), doi="10.1234/abc")
        b = WorkMeta(Record("A paper", "doi:10.1234/abc"), doi="10.1234/ABC")
        c = WorkMeta(Record("A paper", "doi:10.1234/other"), doi="10.1234/other")
        self.assertEqual(len(merge_search_results([[a, c], [b]], "paper", 10)), 2)

    def test_model_id_needs_online_identity(self):
        raw = "Lee et al. An example of matching. 2023."
        ref = ParsedReference(
            index=1,
            raw_text=raw,
            marker_label="1",
            items=[{}],
            first_surname="lee",
            year="2023",
            title="An example of matching",
        )
        provider = Mock()
        api = Mock(return_value={"queries": [{"id": 1, "tool": "id", "query": "2303.12345"}]})
        for title, author, n in [(ref.title, "Lee", 1), ("Other paper", "Lee", 0), (ref.title, "Smith", 0)]:
            provider.arxiv_page.return_value = WorkMeta(
                Record(title, "arxiv:2303.12345", author, "2023"), arxiv_id="2303.12345"
            )
            matches, left = retry_unresolved([ref], provider, "test", chat_factory=lambda key: api)
            self.assertEqual((len(matches), len(left)), (n, 1 - n))

    def test_arxiv_landing_page(self):
        from citelineage.config import AccountConfig

        raw = b'<meta name="citation_title" content="X &amp; Y"><meta name="citation_author" content="Lee, Kim"><meta name="citation_date" content="2024/01/02"><meta property="og:description" content="Sample text">'
        transport = Mock(return_value=(200, {}, raw))
        provider = AcademicProvider(AccountConfig(), transport=transport)
        self.assertIsNone(provider.arxiv_page("file:///example"))
        hit = provider.arxiv_page("2401.12345")
        self.assertEqual((hit.record.title, hit.record.year, hit.abstract), ("X & Y", "2024", "Sample text"))
        transport.assert_called_once()

    def test_html_fallback_requires_body_and_title(self):
        from citelineage.downloader import _Article

        doc = _Article()
        doc.feed(
            '<article class="ltx_document"><h1>Test paper</h1><h2>Abstract</h2><p class="ltx_p">Preview</p>'
        )
        self.assertFalse(doc.verified("Test paper"))
        for section in ("Methods", "Results"):
            doc.feed(f"<h2>{section}</h2>" + '<p class="ltx_p">A paragraph.</p>' * 5)
        self.assertEqual(len(doc.verified("Test paper")), 10)
        self.assertFalse(doc.verified("Different paper"))

    def test_keyword_fanout_and_exact_title(self):
        provider = Mock()
        a = WorkMeta(Record("An exact paper title", "openalex:W123"))
        b = WorkMeta(Record("Another paper", "arxiv:1234.56789"))
        provider.search_openalex_works.return_value = [a]
        provider.search_s2_works.return_value = []
        provider.search_arxiv.return_value = [b]
        self.assertEqual(AcademicProvider.search(provider, a.record.title), [a.record])
        provider.search_arxiv.assert_not_called()
        self.assertEqual(AcademicProvider.search(provider, "paper"), [a.record, b.record])
        provider.search_s2_works.assert_called_once()
        provider.search_arxiv.assert_called_once()

    def test_repair_only_grounded_unique_matches(self):
        title = "A comparison of learning algorithms"
        raw = "Smith et al. " + title + ". 2021."
        r = ParsedReference(
            index=3,
            raw_text=raw,
            marker_label="3",
            title="incorrect",
            year="2021",
            first_surname="smith",
            items=[{}],
        )
        provider = Mock()
        hit = WorkMeta(Record(title, "doi:10.1234/example", "Smith", "2021"), is_oa=True)
        provider.search_s2_works.return_value = [hit]
        api = Mock(
            return_value={
                "queries": [
                    {"id": 3, "tool": "s2", "query": "invented words about another topic"},
                    {"id": 3, "tool": "s2", "query": title},
                ]
            }
        )
        recovered, left = retry_unresolved([r], provider, "demo", chat_factory=lambda k: api)
        self.assertEqual(left, [])
        self.assertEqual(recovered[0][0], hit.record)
        api.assert_called_once()
        provider.search_s2_works.assert_called_once()
        provider.search_s2_works.return_value.append(WorkMeta(Record(title, "demo:2", "Smith", "2021")))
        self.assertEqual(retry_unresolved([r], provider, "demo", chat_factory=lambda k: api), ([], [r]))
