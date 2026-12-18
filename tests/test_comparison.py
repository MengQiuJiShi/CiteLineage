import copy
import unittest
from pathlib import Path
from unittest.mock import Mock

from citelineage.compare import compare
from citelineage.evidence import read_article

FIXTURES = Path(__file__).parent / "fixtures"


class CitationComparisonTests(unittest.TestCase):
    def setUp(self):
        self.citing = read_article(FIXTURES / "citing.xml", "citing")
        self.cited = read_article(FIXTURES / "cited.xml", "cited")
        self.claim = {
            "relation": "method_adaptation",
            "statement": "后文替换了前文的线性分类器。",
            "evidence": [
                {"passage_id": "citing:1", "quote": "replaced the linear classifier"},
                {"passage_id": "cited:1", "quote": "We used a linear classifier."},
            ],
        }

    def test_locates_direction_and_target_citation(self):
        card = compare(self.citing, self.cited, evidence_only=True)
        self.assertEqual(card["target_reference_ids"], ["rA"])
        self.assertEqual(card["passages"][0]["id"], "citing:1")
        self.assertEqual(card["passages"][0]["section"], "Methods")
        self.assertEqual(compare(self.cited, self.citing)["reason"], "reference_not_found")

    def test_retains_verified_claim_with_exact_quote(self):
        model = Mock(side_effect=[{"claims": [self.claim]}, {"supported": [0]}])
        card = compare(self.citing, self.cited, model)
        self.assertEqual(card["status"], "supported")
        self.assertEqual(card["attempts"], 1)
        self.assertEqual(card["claims"][0]["evidence"][1]["role"], "cited")

    def test_drops_nonexistent_quote_and_retries(self):
        invalid = copy.deepcopy(self.claim)
        invalid["evidence"][0]["quote"] = "an invented quotation"
        model = Mock(side_effect=[{"claims": [invalid]}, {"claims": [self.claim]}, {"supported": [0]}])
        card = compare(self.citing, self.cited, model)
        self.assertEqual(card["status"], "supported")
        self.assertEqual(card["attempts"], 2)
        self.assertEqual(model.call_count, 3)

    def test_drops_quote_from_unrelated_reference(self):
        self.claim["evidence"][0] = {
            "passage_id": "citing:2",
            "quote": "Other groups used a different recording setup",
        }
        model = Mock(return_value={"claims": [self.claim]})
        card = compare(self.citing, self.cited, model)
        self.assertEqual(card["status"], "insufficient_evidence")
        self.assertEqual(card["claims"], [])
        self.assertEqual(model.call_count, 2)

    def test_abstains_when_semantic_check_rejects_both_attempts(self):
        model = Mock(side_effect=[{"claims": [self.claim]}, {"supported": []}] * 2)
        card = compare(self.citing, self.cited, model)
        self.assertEqual(card["reason"], "no_verified_claim")
        self.assertEqual(card["claims"], [])


if __name__ == "__main__":
    unittest.main()
