"""Fresh imports and download identity checks, without credentials or network."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import pymupdf

from citelineage.academic import WorkMeta
from citelineage.config import AccountConfig
from citelineage.desktop.library import Library
from citelineage.downloader import DownloadError, PaperDownloader
from citelineage.ref_extractor import parse_paper_references, skim_and_filter_accessible_references
from citelineage.search import Record


def pdf(title, identifier):
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((60, 60), title, fontsize=16)
        page.insert_text((60, 110), "Methods", fontsize=13)
        page.insert_text((60, 140), "We use Lee et al. (2020) to compare language models.")
        page.insert_text((60, 180), "R EFERENCES", fontsize=14)
        page.insert_text((60, 210), "Alice Lee, Tom Ray, and John Liu. Efficient learning for")
        page.insert_text((76, 225), "language models. arXiv:2012.13255, December 2020.")
        page.insert_text((60, 250), "Ben White and Mike Jones. Another reference on networks, 2019.")
        page.insert_text((25, 680), f"arXiv:{identifier}v2 [cs.CL] 2 Aug 2023", rotate=90)
        return doc.tobytes()


class ColdStart(unittest.TestCase):
    def test_internal_destinations_match_printed_numbers(self):
        from citelineage.fulltext import _numbered_destinations, mentions_paper

        doc = MagicMock()
        doc.__len__.return_value = 1
        doc.resolve_names.return_value = {
            "cite.b": {"page": 0, "to": (50, 400)},
            "cite.a": {"page": 0, "to": (50, 500)},
        }
        page = doc[0]
        page.rect.height = 600
        page.get_text.return_value = [(60, 104, 80, 114, "[1]"), (60, 204, 80, 214, "[2]")]
        self.assertEqual(_numbered_destinations(doc), {"cite.a": "1", "cite.b": "2"})
        p = {"text": "Brown et al. 2020 used this method.", "linked_citations": ["2"]}
        self.assertTrue(mentions_paper(p["text"], ("2", True), p))
        self.assertFalse(mentions_paper(p["text"], ("1", True), p))
        self.assertFalse(mentions_paper("[2, 5, 1]", ("2", True), {"unlinked_numbers": ["2"]}))
        self.assertFalse(mentions_paper("[0, 1]", ("1", True)))
        self.assertTrue(mentions_paper("[1, 2, 3]", ("1", True)))

    def test_anchors_do_not_merge_adjacent_entries(self):
        from citelineage.fulltext import _anchored_entries

        lines = [
            dict(page=1, x0=35, y0=y + 5, size=10, text=f"Lee. Sample work on data {y}. 2022.")
            for y in (50, 90, 130)
        ]
        anchors = [(1, 30, y) for y in (50, 90, 130)]
        self.assertEqual(_anchored_entries(lines, anchors), [row["text"] for row in lines])
        self.assertFalse(_anchored_entries(lines, [anchors[0]] * 3))

    def test_reject_bad_points_without_losing_verified_notes(self):
        from citelineage.pdf_reader import Reader

        good = {"point": "A supported point", "ids": ["A:p1:1"]}
        bad = {"point": "Bad ID", "ids": ["A:p1:1", "A:p1:9"]}
        api = Mock(model="test", return_value={"notes": [good, bad]})
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(Reader([{"id": "A:p1:1", "text": "data"}], api, folder), {"notes": [good]})
            api.return_value = {"notes": [bad]}
            with self.assertRaises(ValueError):
                Reader([{"id": "A:p1:1", "text": "other"}], api, folder)

    def test_transport_limits_slow_and_truncated_downloads(self):
        from citelineage.academic import default_transport

        response = MagicMock(status=200, headers={"Content-Length": "5"})
        with patch("citelineage.academic.make_opener") as opener:
            opener.return_value.open.return_value.__enter__.return_value = response
            send = default_transport()
            response.read1.side_effect = [b"ab", b"cde", b""]
            self.assertEqual(send(Mock(), 1)[2], b"abcde")
            response.read1.side_effect = [b"ab", b""]
            with self.assertRaises(OSError):
                send(Mock(), 1)
            response.read1.side_effect = [b"abc"]
            with (
                patch("citelineage.academic.monotonic", side_effect=[0, 11]),
                self.assertRaises(TimeoutError),
            ):
                send(Mock(), 1)

    def test_uninformative_filename_and_split_heading(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            file = root / "unknown.pdf"
            file.write_bytes(pdf("An Example of Language Modeling", "2106.12345"))
            library = Library(root)
            (key,) = library.import_pdfs([file])
            p = library.papers[key]
            self.assertEqual(p.external_id, "arxiv:2106.12345")
            self.assertEqual(p.title, "An Example of Language Modeling")
            refs = parse_paper_references(p.references, p.paragraphs)
            self.assertEqual(len(refs), 2)
            self.assertEqual((refs[0].year, refs[0].arxiv_id), ("2020", "2012.13255"))
            self.assertEqual(len(refs[0].items), 1)
            self.assertFalse(refs[1].arxiv_id)
            ready, _ = skim_and_filter_accessible_references(refs[:1], None, direct_ids=True)
            self.assertEqual(ready[0][0].external_id, "arxiv:2012.13255")

    def test_known_url_fallback_and_verified_cache(self):
        record = Record("Language Model Experiments", "arxiv:2106.12345")
        wrong = pdf(record.title, "1901.12345")
        good = pdf(record.title, "2106.12345")
        calls = []

        def transport(req, timeout):
            calls.append(req.full_url)
            return 200, {}, wrong if len(calls) == 1 else good

        dl = PaperDownloader(AccountConfig(), transport=transport)
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(dl.provider, "resolve_work", side_effect=AssertionError),
        ):
            first = dl.download(record, Path(folder))
            self.assertEqual(first.path.read_bytes(), good)
            second = dl.download(record, Path(folder))
            self.assertEqual(second.source, "本地缓存")
            self.assertEqual(len(calls), 2)
            first.path.write_bytes(b"corrupted")
            self.assertEqual(dl.download(record, Path(folder)).path.read_bytes(), good)
            self.assertEqual(len(calls), 3)

    def test_model_routes_only_grounded_queries_and_recovers_missing_rows(self):
        from citelineage.academic import AcademicProvider
        from citelineage.ref_extractor import resolve_single_reference

        rows = [
            "[1] A. Lee. Reliable Sequence Model Testing. 2022.",
            "[2] B. Smith. Fallback Paper About Learning. 2018.",
        ]
        response = {
            "entries": [
                {
                    "seq": 1,
                    "number": "1",
                    "title": "Reliable Sequence Model Testing",
                    "tool": "arxiv",
                    "first_surname": "Lee",
                    "year": "2022",
                    "arxiv_id": "2001.99999",
                },
                {"seq": 2, "number": "2", "title": "An invented unrelated document", "tool": "invalid"},
            ]
        }
        progress = []
        refs = parse_paper_references(
            rows,
            [],
            deepseek_key="test",
            chat_factory=lambda k: lambda messages: response,
            progress=progress.append,
        )
        self.assertEqual(len(refs), 2)
        self.assertFalse(refs[0].arxiv_id)
        self.assertEqual(refs[1].title, "Fallback Paper About Learning")
        self.assertTrue(any("补回" in line for line in progress))
        provider = AcademicProvider(AccountConfig())
        rec = Record(refs[0].title, "arxiv:2210.10000", "Lee", "2022")
        with (
            patch.object(
                provider, "search_arxiv", return_value=[WorkMeta(rec, arxiv_id="2210.10000")]
            ) as lookup,
            patch.object(provider, "search_openalex_works", side_effect=AssertionError),
        ):
            result, _ = resolve_single_reference(refs[0], provider)
            self.assertEqual(result, rec)
            lookup.assert_called_once()

    def test_api_failure_visible_and_uses_local_rank(self):
        from citelineage.ref_extractor import select_significant_references

        progress = []

        def fail(messages):
            raise RuntimeError("fake key or auth error")

        refs = parse_paper_references(
            ["[1] Lee. Models for text classification. 2020.", "[2] Ray. Automated feature selection. 2018."],
            [],
            deepseek_key="test",
            chat_factory=lambda k: fail,
            progress=progress.append,
        )
        self.assertEqual(len(refs), 2)
        selected, _ = select_significant_references(
            "Paper",
            [],
            refs,
            top_k=1,
            deepseek_key="test",
            chat_factory=lambda k: fail,
            progress=progress.append,
        )
        self.assertEqual(len(selected), 1)
        self.assertTrue(all("本地" in msg for msg in progress))
        self.assertEqual(len(progress), 2)

    def test_wrong_paper_not_saved(self):
        data = pdf("A Different Paper", "2106.12345")
        record = Record("Language Model Experiments", "doi:10.1234/abcd")
        dl = PaperDownloader(AccountConfig(), transport=lambda req, t: (200, {}, data))
        meta = WorkMeta(record, pdf_urls=["https://example.org/oa.pdf"])
        with tempfile.TemporaryDirectory() as folder, patch.object(dl, "resolve_candidates", return_value=[]):
            with self.assertRaisesRegex(DownloadError, "题名"):
                dl.download(record, Path(folder), meta=meta)
            self.assertEqual(list(Path(folder).iterdir()), [])
