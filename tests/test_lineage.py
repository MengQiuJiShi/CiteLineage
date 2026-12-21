"""Offline checks for synthesis, route boundaries and navigation."""

import json
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import Mock, patch

import pymupdf

from citelineage.desktop.analysis import summarize
from citelineage.desktop.library import Edge, Library, Paper
from citelineage.lineage import candidate, common_paragraphs, evidence_item, findings, routes, synthesize
from citelineage.tasks import Cancelled


def paper(name):
    return Paper(
        name, name, "", "", [{"id": "B:p1:1", "section": "Methods", "text": name + " uses sparse attention."}]
    )


def edge(a, b, kind="改动"):
    evidence = [
        {"id": role + ":p1:1", "quote": paper(name).paragraphs[0]["text"], "section": "Methods"}
        for role, name in zip("AB", [a, b], strict=False)
    ]
    claim = dict(
        relation=kind, statement=f"{b} 采用了 {a} 的稀疏注意力", attribution="明确陈述", evidence=evidence
    )
    return Edge(a, b, [dict(paragraph=paper(b).paragraphs[0], claims=[claim], reason="")])


def row(kind, *refs):
    return dict(kind=kind, text=kind + "示例", inferred=False, refs=list(refs))


class LineageTests(unittest.TestCase):
    def test_verify_refs_and_distinguish_inferences(self):
        pair = edge("a", "b")
        pair.items += edge("a", "b", "对比").items
        pair.items[1]["claims"][0]["attribution"] = "结合原文推断"
        draft = [
            row("改动", "2.1"),
            row("动机", "1.1", "2.1"),
            row("问题", "7.1"),
            row("改动", "1.1", "2.1"),
            row("原方法", "1.1"),
            row("效果", "1.1"),
        ]
        api = Mock(side_effect=[{"findings": draft}, {"supported": [0, 1]}])
        pair.synthesis = synthesize(pair.items, api, lambda _: None)
        self.assertEqual([r["kind"] for r in findings(pair)], ["原方法", "改动"])
        change = pair.synthesis[1]
        self.assertTrue(change["inferred"])
        self.assertEqual(len(evidence_item(pair, change)["claims"]), 2)

    def test_fallback_and_cancellation(self):
        pair = edge("a", "b")
        with patch("citelineage.desktop.analysis.ChatClient") as client:
            client.return_value.side_effect = [
                {"findings": [row("沿用", "1.1"), row("改动", "1.1")]},
                {"supported": [True]},
            ]
            rows, note = summarize(pair.items, "key", lambda _: None)
            self.assertFalse(rows)
            self.assertIn("已保留", note)
            client.return_value.side_effect = Cancelled()
            with self.assertRaises(Cancelled):
                summarize(pair.items, "key", lambda _: None)
        self.assertEqual(findings(pair)[0]["kind"], "改动")

    def test_route_rejects_cycles_and_comparisons(self):
        ab, bc = edge("a", "b"), edge("b", "c", "沿用")
        edges = [ab, bc, edge("c", "a"), edge("a", "c"), edge("d", "b", "背景"), edge("e", "b", "对比")]
        self.assertEqual(routes(edges, "c"), [[ab, bc]])
        self.assertEqual(common_paragraphs(ab, bc), {"p1:1"})
        ab.items[0]["claims"][0]["evidence"][1]["id"] = "B:p2:2"
        self.assertFalse(common_paragraphs(ab, bc))

    def test_candidate_does_not_create_claims(self):
        source = paper("a")
        item = {"paragraph": paper("b").paragraphs[0], "claims": []}
        self.assertEqual(candidate(source, item)["id"], "A:p1:1")
        self.assertFalse(item["claims"])
        item["paragraph"]["text"] = "无关内容"
        self.assertIsNone(candidate(source, item))

    def test_end_to_end_with_distant_result(self):
        from citelineage.desktop.analysis import analyze

        source, target = paper("a"), paper("b")
        a, b = source.paragraphs[0], target.paragraphs[0]
        b["text"] = "We adapt sparse attention [1]."
        result = {"id": "B:p4:3", "section": "Results", "text": "Sparse attention reduced memory use."}
        target.paragraphs.extend([{**b, "text": "Neighbor", "id": "B:p1:2"}, result])
        claim = edge("a", "b").items[0]["claims"][0]
        claim.update(
            basis="引文指向相同方法",
            limit="仅限此数据集",
            evidence=[
                {"id": "A:p1:1", "quote": a["text"]},
                {"id": b["id"], "quote": b["text"]},
                {"id": result["id"], "quote": result["text"]},
            ],
        )
        replies = [
            {"notes": [{"point": "注意力", "ids": ["A:p1:1"]}]},
            {"items": [{"target": b["id"], "claims": [claim]}]},
            {"supported": [0]},
            {"findings": [row("改动", "1.1"), row("效果", "1.1")]},
            {"supported": [0, 1]},
        ]
        with (
            tempfile.TemporaryDirectory() as folder,
            patch("citelineage.desktop.analysis.ChatClient") as client,
        ):
            api = client.return_value
            api.model = "offline"
            api.side_effect = replies
            items = analyze(
                source,
                target,
                [dict(paragraph={**b, "citation_marker": "1"})],
                "test",
                Path(folder),
                lambda _: None,
            )
            rows, note = summarize(items, "test", lambda _: None)
            self.assertFalse(note)
            self.assertEqual(len(rows), 2)
            self.assertEqual(json.loads(api.call_args_list[1].args[0][-1]["content"])["related_B"], [result])
            pair = Edge("a", "b", items, rows)
            self.assertEqual(
                evidence_item(pair, rows[1])["claims"][0]["evidence"][-1]["quote"], result["text"]
            )

    def test_persistence(self):
        with tempfile.TemporaryDirectory() as folder:
            lib = Library(Path(folder))
            lib.papers = {k: paper(k) for k in "ab"}
            pair = edge("a", "b")
            pair.synthesis = [row("改动", "1.1")]
            lib.edges = [pair]
            lib.save()
            lib.load()
            self.assertEqual(lib.edges, [pair])
            self.assertFalse(lib._invalidate("a", lib.edges)[0].synthesis)
            with lib.db.connect(write=True) as db:
                card = json.loads(db.execute("SELECT card FROM evidence_cards WHERE pos=0").fetchone()[0])
                card["claims"] = []
                db.execute("UPDATE evidence_cards SET card=? WHERE pos=0", (json.dumps(card),))
            lib.load()
            self.assertFalse(lib.edges[0].synthesis)


@unittest.skipUnless(find_spec("PySide6"), "Optional Qt")
class ViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])

    def test_navigate(self):
        from PySide6.QtWidgets import QPushButton, QWidget

        from citelineage.desktop.lineage_view import LineageDialog

        host = QWidget()
        host.open_reading = Mock()
        papers = {k: paper(k) for k in "abc"}
        edges = [edge("a", "b"), edge("b", "c")]
        view = LineageDialog(host, papers, edges, "c")
        view.show()
        self.app.processEvents()
        self.assertEqual(view.menu.count(), 2)
        buttons = view.scroll.widget().findChildren(QPushButton)
        next(b for b in buttons if "并排" in b.text()).click()
        self.assertEqual(host.open_reading.call_args.args[:2], (papers["a"], papers["b"]))
        view.menu.setCurrentRow(1)
        view.close()

    def test_pdf_highlight_and_ambiguity(self):
        from citelineage.desktop.reading import ReadingDialog, pdf_highlights

        with tempfile.TemporaryDirectory() as folder:
            source = paper("a")
            source.path = str(Path(folder) / "sample.pdf")
            quote = source.paragraphs[0]["text"]
            with pymupdf.open() as doc:
                page = doc.new_page()
                page.insert_text((50, 90), quote)
                self.assertTrue(pdf_highlights(page, quote))
                doc.save(source.path)
                page.insert_text((50, 160), quote)
                self.assertFalse(pdf_highlights(page, quote))
            dialog = ReadingDialog(None, source, paper("b"), edge("a", "b").items[0])
            dialog.show()
            self.app.processEvents()
            pane = dialog.left
            pane.toggle.click()
            self.assertIn("原页已高亮", pane.status.text())
            pane.next_evidence()
            self.assertIs(pane.stack.currentWidget(), pane.pages)
            dialog.close()
