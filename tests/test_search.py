"""模拟同学的检索实现，检验接口、回滚、去重、引用方向与全文补齐。"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pymupdf

from citelineage.desktop.library import Library
from citelineage.search import Record, SearchError, lookup

A = Record("An Example Method for Testing", "demo:1", "Li", "2022")
B = Record("Evaluating the Method in Practice", "demo:2", "Xu", "2025")


class Provider:
    def search(self, query, *, limit):
        return [B, B, A][:limit]

    def references(self, seed, *, limit):
        return [seed, A][:limit]


def pdf(path, title, lines):
    """用排版可控的文档测试真实 PDF 流程，仓库无需携带论文全文。"""
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((50, 50), title, fontsize=19)
        for n, text in enumerate(lines, start=1):
            page.insert_text((50, 50 + n * 40), text, fontsize=11)
        doc.save(path)
    return path


class SearchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.lib = Library(self.root)
        self.engine = Provider()

    def test_limit_and_duplicates(self):
        self.assertEqual(lookup(self.engine, "search", "model"), [B, A])
        self.assertEqual(lookup(self.engine, "search", "model", limit=2), [B])
        self.assertEqual(lookup(self.engine, "references", B), [A])
        with self.assertRaises(ValueError):
            lookup(self.engine, "search", " ")
        with self.assertRaises(ValueError):
            lookup(self.engine, "references", B, limit=101)
        with self.assertRaises(ValueError):
            lookup(self.engine, "unknown", B)
        self.lib.add_records([A, B])
        self.assertEqual(self.lib.edges, [])

    def test_no_leaking_provider_errors(self):
        with patch.object(self.engine, "search", side_effect=TimeoutError("sensitive request")):
            with self.assertRaises(SearchError) as ctx:
                lookup(self.engine, "search", "model")
        self.assertNotIn("sensitive", str(ctx.exception))
        with patch.object(self.engine, "search", return_value=[Record("Missing ID")]):
            with self.assertRaises(SearchError):
                lookup(self.engine, "search", "model")

    def test_direction_then_verify_against_pdf(self):
        (b,) = self.lib.add_records([B])
        (a,) = self.lib.add_records([A], "references", b)
        self.lib.add_records([A], "references", b)
        self.assertEqual(len(self.lib.edges), 1)
        pending = self.lib.edges[0]
        self.assertEqual((pending.source, pending.target, pending.items), (a, b, []))
        p = pdf(
            self.root / "b.pdf",
            B.title,
            ["Methods", "We use the baseline [3].", "References", f"[3] Li. {A.title}. 2022."],
        )
        q = pdf(self.root / "a.pdf", A.title, ["Methods", "We introduce a baseline."])
        self.assertEqual(self.lib.import_pdfs([p, q, p]), [b, a])
        self.lib.load()
        self.assertEqual(self.lib.papers[a].record(), A)
        self.assertEqual(len(self.lib.edges), 1)
        edge = self.lib.edges[0]
        self.assertEqual((edge.source, edge.target), (a, b))
        self.assertEqual(edge.items[0]["paragraph"]["citation_marker"], "3")
        self.assertFalse(edge.items[0]["claims"])

    def test_cancelled_write_preserves_library(self):
        self.lib.add_records([A])
        before = self.lib.file.read_bytes()
        with patch.object(self.lib, "save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.lib.add_records([B])
        self.assertEqual(len(self.lib.papers), 1)
        self.assertEqual(self.lib.file.read_bytes(), before)

    def test_external_ids_take_priority_over_title(self):
        self.lib.add_records([A, Record(A.title, "demo:different")])
        self.assertEqual(len(self.lib.papers), 2)
        self.assertEqual(len(self.lib.edges), 0)
