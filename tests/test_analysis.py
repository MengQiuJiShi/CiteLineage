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
