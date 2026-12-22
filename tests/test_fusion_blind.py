import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from citelineage.academic import WorkMeta
from citelineage.client import AccountError, ChatClient, account_failure
from citelineage.downloader import _isca_pdf, _matches_front
from citelineage.fulltext import mentions_paper
from citelineage.ref_extractor import ParsedReference, _verified_versions
from citelineage.search import Record


class FusionTests(unittest.TestCase):
    def test_account_failure_is_scoped_to_current_task(self):
        token = account_failure.set([])
        try:
            with patch("citelineage.client.urlopen", side_effect=HTTPError("x", 402, "", {}, None)) as send:
                for _ in range(3):
                    with self.assertRaises(AccountError):
                        ChatClient("fake")([])
                self.assertEqual(send.call_count, 1)
        finally:
            account_failure.reset(token)

    def test_version_in_title(self):
        from citelineage.ref_extractor import parse_paper_references

        refs = parse_paper_references(
            [
                "[11] Research Team, Ana Li, et al. Model k1. 5: Learning compact representations. arXiv preprint arXiv:2501.12345, 2025."
            ],
            [],
        )
        self.assertEqual(refs[0].title, "Model k1.5: Learning compact representations")

    def test_author_list(self):
        p = {"section": "Author Contributions"}
        self.assertFalse(mentions_paper("Jane Fox1, John Doe[2],[4]", ("4", True), p))
        self.assertTrue(mentions_paper("We follow prior work [4].", ("4", True), p))

    def test_identical_titles_require_corroboration(self):
        title = "Speech encoder for low resource learning"
        r = ParsedReference(
            1, "Fox, Kim, and Smith. " + title, "", title=title, first_surname="fox", year="2022"
        )
        paper = WorkMeta(Record(title, "doi:x", "Fox", "2022"), all_authors="Fox Kim Smith")
        pre = WorkMeta(
            Record(title, "arxiv:2101.12345", "Fox", "2021"),
            arxiv_id="2101.12345",
            all_authors="Fox Kim Smith",
        )
        self.assertEqual(_verified_versions(r, {1: paper, 2: pre}), [pre])
        pre.all_authors = "Fox Jones Lee"
        self.assertEqual(len(_verified_versions(r, {1: paper, 2: pre})), 2)

    def test_accented_title_and_archive(self):
        self.assertTrue(
            _matches_front("Tülu 3: Open Language Models", Record("Tulu 3: Open Language Models"))
        )
        self.assertFalse(
            _matches_front("Tülu 2: Open Language Models", Record("Tulu 3: Open Language Models"))
        )
        self.assertTrue(
            _isca_pdf("10.21437/interspeech.2021-703", "Pepino et al.").endswith("/pepino21_interspeech.pdf")
        )
