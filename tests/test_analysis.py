"""模型请求、核验与文件缓存都可离线测试。"""

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from citelineage.client import ChatClient
from citelineage.desktop.analysis import analyze
from citelineage.desktop.library import Paper
from citelineage.fulltext import find_citation_marker, mentions_paper
from citelineage.pdf_reader import save_json


def response(data, reason="stop"):
    choice = {"finish_reason": reason, "message": {"content": json.dumps(data)}}
    return io.BytesIO(json.dumps({"choices": [choice]}).encode())


class AnalysisTests(unittest.TestCase):
    def test_preview_never_reaches_model(self):
        preview = Paper("a", "Preview", "", "", [], path="legacy.pdf")
        body = Paper("b", "Body", "", "", [{"id": "B:p1:1", "section": "Methods", "text": "Body"}])
        with patch("citelineage.desktop.analysis.ChatClient") as api:
            for section in ("Online Abstract & Overview", "Abstract", "摘要"):
                preview.paragraphs = [{"id": "B:p1:1", "section": section, "text": "Preview only"}]
                for source, target in [(preview, body), (body, preview)]:
                    with self.assertRaisesRegex(ValueError, "仅摘要"):
                        analyze(source, target, [], "test", Path("."), lambda msg: None)
            api.assert_not_called()

    def test_prevent_cross_reference_and_cross_year_matches(self):
        refs = ["[1] A. Smith. Earlier work. [2] A. Lee. Model of sequence learning. 2018."]
        self.assertEqual(find_citation_marker(refs, "model of sequence learning"), ("2", True))
        self.assertIsNone(
            find_citation_marker(
                ["[4] A. Long short-term memory-networks for reading."], "long short term memory"
            )
        )
        refs = [
            "B. McMahan and D. Ramage. Another paper. 2017. https://example.org/",
            "H. B. McMahan, E. Moore, et al. Communication-efficient learning of deep networks. 2016.",
        ]
        marker = find_citation_marker(refs, "communication efficient learning of deep networks")
        self.assertTrue(mentions_paper("McMahan et al., 2016", marker))
        self.assertFalse(mentions_paper("McMahan and Ramage, 2017, Smith, 2016", marker))

    def test_marker_conflict_stops_before_network(self):
        a = Paper(
            "a",
            "Model of sequence learning",
            "",
            "",
            [{"id": "A:p1:1", "text": "Methods", "section": "Methods"}],
        )
        b = Paper(
            "b",
            "Study",
            "",
            "",
            [{"id": "B:p2:1", "text": "Prior work [1,2].", "section": "Intro"}],
            references=["[1] Other. [2] Lee. Model of sequence learning."],
        )
        items = [{"paragraph": {**b.paragraphs[0], "citation_marker": "1"}, "claims": [], "reason": ""}]
        with patch("citelineage.desktop.analysis.ChatClient") as api:
            with self.assertRaisesRegex(ValueError, "冲突"):
                analyze(a, b, items, "test", Path("."), lambda msg: None)
            api.assert_not_called()

    def test_no_pmc_preserves_preview_without_faking_fulltext(self):
        from citelineage.config import AccountConfig
        from citelineage.downloader import DownloadError, PaperDownloader
        from citelineage.search import Record

        dl = PaperDownloader(AccountConfig())
        with patch.object(dl, "download", side_effect=DownloadError("no PDF")):
            seed = Record("Review", "demo:1")
            result = dl.fetch_readable_fulltext(seed, Path("."), overview_fallback="Only abstract. " * 8)
            self.assertFalse(Paper("a", "Review", "", "", result[1]).has_fulltext)
            with self.assertRaises(DownloadError):
                dl.fetch_readable_fulltext(seed, Path("."))

    def test_pmc_identity_and_license(self):
        from citelineage.academic import AcademicProvider
        from citelineage.config import AccountConfig

        xml = b"""<article xmlns:xlink="http://www.w3.org/1999/xlink"><front><article-meta>
        <article-id pub-id-type="pmcid">PMC3257301</article-id>
        <permissions><license xlink:href="https://creativecommons.org/licenses/by/4.0/"/></permissions>
        </article-meta></front><body><sec><title>Methods</title><p>We compare the two published methods.</p></sec></body></article>"""
        provider = AcademicProvider(AccountConfig(), transport=lambda req, t: (200, {}, xml))
        data, _ = provider.fetch_pmc_text("PMC3257301")
        self.assertEqual(data[0]["section"], "Methods")
        self.assertFalse(provider.fetch_pmc_text("PMC3257302")[0])
        xml = xml.replace(b"/by/", b"/unknown/")
        self.assertFalse(provider.fetch_pmc_text("PMC3257301")[0])

    def test_two_failures_report_insufficient_evidence(self):
        a = {"id": "A:p1:1", "text": "Method A.", "section": "Methods"}
        b = {"id": "B:p1:1", "text": "Previous work [1].", "section": "Introduction"}
        source = Paper("a", "Source", "", "", [a])
        target = Paper("b", "Target", "", "", [b])
        notes = {"notes": [{"point": "Method", "ids": [a["id"]]}]}
        missing = {"items": [{"target": b["id"], "claims": [], "reason": "无法确认具体沿用"}]}
        with (
            tempfile.TemporaryDirectory() as folder,
            patch(
                "citelineage.client.urlopen", side_effect=[response(v) for v in (notes, missing, missing)]
            ) as api,
        ):
            result = analyze(
                source, target, [{"paragraph": b, "claims": []}], "temporary", Path(folder), lambda msg: None
            )
            self.assertEqual(api.call_count, 3)
            self.assertFalse(result[0]["claims"])
            self.assertEqual(result[0]["reason"], "无法确认具体沿用")

    def test_pdf_separator_spans(self):
        from unittest.mock import MagicMock

        from citelineage.fulltext import read_blocks

        page = MagicMock(number=0)
        page.rect.width = 600
        page.rect.height = 800
        spans = [
            {"text": word, "bbox": (i * 30 + 30, 70, i * 30 + 60, 85), "size": 11, "flags": 0}
            for i, word in enumerate(["Vaswani", " ", "et", " ", "al.", " ", "(2017)"])
        ]
        page.get_text.return_value = {"blocks": [{"type": 0, "lines": [{"dir": [1, 0], "spans": spans}]}]}
        with patch("citelineage.fulltext.pymupdf.open") as opened:
            doc = opened.return_value.__enter__.return_value
            doc.page_count = 1
            doc.__iter__.return_value = iter([page])
            self.assertEqual(read_blocks("example.pdf")[0]["text"], "Vaswani et al. (2017)")

    def test_marker_and_equation(self):
        marker = find_citation_marker(["[4] Smith. A model of reading. 2019."], "a model of reading")
        self.assertFalse(mentions_paper("See equation (4).", marker))
        self.assertTrue(mentions_paper("Other work [2, 3–5].", marker))
        self.assertIsNone(find_citation_marker(["[5] Li. End-to-End Memory Networks."], "memory networks"))

    def test_atomic_write_failure_removes_temp(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "test.json"
            save_json(target, [1])
            with self.assertRaises(TypeError):
                save_json(target, [object()])
            self.assertEqual(json.loads(target.read_text()), [1])
            self.assertEqual(list(Path(folder).iterdir()), [target])

    def test_shared_author_year_list_stays_in_one_group(self):
        marker = find_citation_marker(
            ["X. Lee, Y. Zee. Work on sparse models. 2024."], "work on sparse models"
        )
        self.assertTrue(mentions_paper("Lee et al., 2023, 2024", marker))
        self.assertFalse(mentions_paper("Lee et al., 2023; Sun et al., 2024", marker))

    def test_target_mismatch_is_rechecked_one_paragraph_at_a_time(self):
        a = {"id": "B:p1:1", "text": "Our method.", "section": "Methods"}
        bs = [{"id": f"B:p2:{i}", "text": f"Step {i} in [1].", "section": "Methods"} for i in (1, 2)]
        source = Paper("a", "Original", "", "", [a])
        target = Paper("b", "Next", "", "", bs)
        notes = {"notes": [{"point": "Method", "ids": ["A:p1:1"]}]}

        def reply(p):
            return {"items": [{"target": p["id"], "claims": [], "reason": "insufficient"}]}

        replies = [
            notes,
            reply(bs[0]),
            reply(bs[0]),
            reply(bs[1]),
            {"items": [reply(p)["items"][0] for p in bs]},
        ]
        with (
            tempfile.TemporaryDirectory() as folder,
            patch("citelineage.client.urlopen", side_effect=[response(r) for r in replies]) as api,
        ):
            results = analyze(
                source, target, [{"paragraph": b} for b in bs], "temporary", Path(folder), lambda msg: None
            )
            self.assertEqual([r["paragraph"]["id"] for r in results], [b["id"] for b in bs])
            self.assertEqual(api.call_count, 5)

    def test_invalid_model_output(self):
        client = ChatClient("temporary")
        for obj in (response({}, "length"), response([]), io.BytesIO(b"not json")):
            with patch("citelineage.client.urlopen", return_value=obj):
                with self.assertRaises((ValueError, RuntimeError)):
                    client([])

    def test_analysis_retries_and_reuses_notes(self):
        a = {"id": "B:p1:1", "text": "We proposed the method.", "section": "Methods"}
        b = {"id": "B:p3:1", "text": "We use their method [2].", "section": "Experiment"}
        source = Paper("a", "Original", "", "", [a])
        target = Paper("b", "Follow up", "", "", [b])
        source.paragraphs.append({**a, "id": "B:p2:2", "text": "Source appendix sentinel"})
        target.paragraphs.extend(
            [
                {**b, "id": "B:p4:2", "text": "Neighbor sentinel"},
                {**b, "id": "B:p5:3", "text": "Distant sentinel"},
            ]
        )
        items = [{"paragraph": {**b, "citation_marker": "2"}, "claims": [], "reason": ""}]
        notes = {"notes": [{"point": "方法", "ids": ["A:p1:1"]}]}
        missing = {"items": [{"target": b["id"], "claims": [], "reason": "补查"}]}
        claim = {
            "relation": "沿用",
            "statement": "沿用方法",
            "basis": "两段均说明方法",
            "attribution": "明确陈述",
            "limit": "",
            "evidence": [{"id": "A:p1:1", "quote": a["text"]}, {"id": b["id"], "quote": b["text"]}],
        }
        found = {"items": [{"target": b["id"], "claims": [claim]}]}
        ok = {"supported": [0]}
        replies = [response(r) for r in (notes, missing, found, ok, found, ok)]
        with (
            tempfile.TemporaryDirectory() as folder,
            patch("citelineage.client.urlopen", side_effect=replies) as api,
        ):
            for _ in range(2):
                result = analyze(source, target, items, "temporary", Path(folder), lambda msg: None)
                self.assertEqual(result[0]["claims"][0]["evidence"][0]["section"], "Methods")
            self.assertEqual(api.call_count, 6)
            first, expanded = [call.args[0].data.decode() for call in api.call_args_list[1:3]]
            self.assertIn("Source appendix sentinel", first)
            self.assertIn("Neighbor sentinel", first)
            self.assertNotIn("Distant sentinel", first)
            self.assertIn("Distant sentinel", expanded)
            self.assertEqual(a["id"], "B:p1:1")
            self.assertNotIn("temporary", next(Path(folder).glob("*.json")).read_text(encoding="utf-8"))
