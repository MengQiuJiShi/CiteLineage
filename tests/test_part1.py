"""第一部分（.env 配置、多源题录与参考文献检索、arXiv 优先全文下载及桌面接入）的离线回归测试。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError
from urllib.request import Request

import pymupdf

from citelineage.academic import AcademicProvider, canonical_external_id, extract_arxiv_id, extract_doi
from citelineage.config import (
    AccountConfig,
    load_account_config,
    load_env_values,
    parse_env_file,
    save_env_file,
)
from citelineage.desktop.library import Library
from citelineage.downloader import DownloadError, PaperDownloader
from citelineage.provider import create_provider
from citelineage.search import Record, SearchError, lookup

ARXIV_ATOM_SAMPLE = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
  <entry>
    <id>http://arxiv.org/abs/1706.03762v7</id>
    <published>2017-06-12T17:57:34Z</published>
    <title>Attention Is All You Need</title>
    <author><name>Ashish Vaswani</name></author>
    <author><name>Noam Shazeer</name></author>
    <author><name>Niki Parmar</name></author>
  </entry>
</feed>
"""


def make_pdf_bytes(title: str, lines: list[str]) -> bytes:
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((50, 50), title, fontsize=19)
        for idx, text in enumerate(lines, start=1):
            page.insert_text((50, 50 + idx * 36), text, fontsize=11)
        return doc.tobytes()


class ConfigEnvTests(unittest.TestCase):
    def test_save_and_parse_preserves_comments_and_excludes_deepseek_from_account(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text("# 用户备注\nCUSTOM_FLAG=keep\nS2_API_KEY=old_key\n", encoding="utf-8")
            save_env_file(
                env_file,
                {
                    "CITELINEAGE_EMAIL": "researcher@edu.cn",
                    "S2_API_KEY": "new_secret_key",
                    "DEEPSEEK_API_KEY": "sk-deepseek-local",
                },
            )
            raw_text = env_file.read_text(encoding="utf-8")
            self.assertIn("# 用户备注", raw_text)
            self.assertIn("CUSTOM_FLAG=keep", raw_text)

            parsed = parse_env_file(env_file)
            self.assertEqual(parsed["CITELINEAGE_EMAIL"], "researcher@edu.cn")
            self.assertEqual(parsed["S2_API_KEY"], "new_secret_key")
            self.assertEqual(parsed["CUSTOM_FLAG"], "keep")

            with patch.dict(os.environ, {"S2_API_KEY": "env_override"}, clear=False):
                default_cfg = load_account_config(env_file)
                self.assertEqual(default_cfg.s2_api_key, "env_override")
                ui_cfg = load_account_config(env_file, prefer_file=True)
                self.assertEqual(ui_cfg.s2_api_key, "new_secret_key")
                self.assertEqual(ui_cfg.email, "researcher@edu.cn")
                self.assertFalse(hasattr(ui_cfg, "deepseek_api_key"))
                all_vals = load_env_values(env_file, prefer_file=True)
                self.assertEqual(all_vals["DEEPSEEK_API_KEY"], "sk-deepseek-local")


class AcademicProviderTests(unittest.TestCase):
    def test_identifier_normalization(self):
        self.assertEqual(extract_arxiv_id("arXiv:1706.03762v5"), "1706.03762")
        self.assertEqual(extract_arxiv_id("https://arxiv.org/pdf/2305.12345v2.pdf"), "2305.12345")
        self.assertEqual(extract_arxiv_id("10.48550/arXiv.1706.03762"), "1706.03762")
        self.assertEqual(extract_doi("https://doi.org/10.1038/Nature14539."), "10.1038/nature14539")
        self.assertEqual(extract_doi("10.48550/arXiv.1706.03762"), "")
        self.assertEqual(
            canonical_external_id(doi="10.48550/arXiv.1706.03762", openalex_id="W12345"),
            "arxiv:1706.03762",
        )
        self.assertEqual(
            canonical_external_id(doi="10.1109/CVPR.2016.90", arxiv_id="1512.03385"),
            "doi:10.1109/cvpr.2016.90",
        )

    def test_factory_makes_no_network_calls_on_init(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            save_env_file(env_file, {"CITELINEAGE_EMAIL": "a@b.edu"})
            with patch(
                "urllib.request.OpenerDirector.open", side_effect=AssertionError("不得在初始化时联网")
            ):
                provider = create_provider(env_file, prefer_file=True)
                self.assertIsNotNone(provider)

    def test_search_missing_fields_and_arxiv_fallback(self):
        calls: list[str] = []

        def transport(req: Request, timeout: float):
            calls.append(req.full_url)
            if "openalex.org" in req.full_url:
                payload = {
                    "results": [
                        {"id": "https://openalex.org/W1", "title": ""},
                        {
                            "id": "https://openalex.org/W2963403868",
                            "title": "Attention Is All You Need",
                            "doi": "https://doi.org/10.48550/arXiv.1706.03762",
                            "publication_year": 2017,
                            "authorships": [
                                {"author": {"display_name": "Ashish Vaswani"}},
                                {"author": {"display_name": "Noam Shazeer"}},
                                {"author": {"display_name": "Niki Parmar"}},
                            ],
                        },
                    ]
                }
                return 200, {}, json.dumps(payload).encode("utf-8")
            return 404, {}, b""

        cfg = AccountConfig(email="user@campus.edu.cn", openalex_api_key="oa_secret_123")
        provider = AcademicProvider(cfg, transport=transport)
        hits = lookup(provider, "search", "Attention Is All You Need", limit=10)
        self.assertEqual(
            hits,
            [Record("Attention Is All You Need", "arxiv:1706.03762", "Vaswani et al.", "2017")],
        )
        self.assertTrue(any("mailto=user%40campus.edu.cn" in url for url in calls))
        self.assertEqual(len(calls), 1)  # Exact title short-circuits secondary requests.

    def test_fallback_to_s2_and_arxiv_when_primary_unavailable(self):
        def transport(req: Request, timeout: float):
            if "openalex.org" in req.full_url:
                raise URLError("connection reset")
            if "semanticscholar.org" in req.full_url:
                self.assertEqual(req.get_header("X-api-key"), "s2_secret_token")
                return 200, {}, json.dumps({"data": []}).encode("utf-8")
            if "export.arxiv.org" in req.full_url:
                return 200, {}, ARXIV_ATOM_SAMPLE
            raise AssertionError(f"未预期请求: {req.full_url}")

        provider = AcademicProvider(AccountConfig(s2_api_key="s2_secret_token"), transport=transport)
        hits = lookup(provider, "search", "transformer", limit=5)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].external_id, "arxiv:1706.03762")
        self.assertEqual(hits[0].author, "Vaswani et al.")

    def test_references_batch_pagination_and_order(self):
        ref_ids = [f"https://openalex.org/W{1000 + i}" for i in range(65)]

        def transport(req: Request, timeout: float):
            url = req.full_url
            if "/works/W9999" in url:
                seed_obj = {
                    "id": "https://openalex.org/W9999",
                    "title": "Seed Paper",
                    "publication_year": 2025,
                    "referenced_works": ref_ids,
                }
                return 200, {}, json.dumps(seed_obj).encode("utf-8")
            if "filter=openalex%3A" in url or "filter=openalex:" in url:
                # 故意逆序返回以验证客户端保持原始参考文献顺序且正确分批
                found = []
                for idx in reversed(range(65)):
                    wid = f"W{1000 + idx}"
                    if wid in url:
                        found.append(
                            {
                                "id": f"https://openalex.org/{wid}",
                                "title": f"Referenced Work {idx}",
                                "doi": f"https://doi.org/10.1000/ref.{idx}",
                                "publication_year": 2020,
                                "authorships": [{"author": {"display_name": "Alice Chen"}}],
                            }
                        )
                return 200, {}, json.dumps({"results": found}).encode("utf-8")
            raise AssertionError(url)

        provider = AcademicProvider(AccountConfig(), transport=transport)
        seed = Record("Seed Paper", "openalex:W9999", "Lin", "2025")
        refs = lookup(provider, "references", seed, limit=60)
        self.assertEqual(len(refs), 60)
        self.assertEqual(refs[0].external_id, "doi:10.1000/ref.0")
        self.assertEqual(refs[59].external_id, "doi:10.1000/ref.59")

    def test_homonymous_seed_disambiguation_and_ambiguity_error(self):
        candidates = {
            "results": [
                {
                    "id": "https://openalex.org/W101",
                    "title": "Graph Neural Networks in Practice",
                    "doi": "https://doi.org/10.1000/gnn.2021",
                    "publication_year": 2021,
                    "authorships": [{"author": {"display_name": "Wei Zhang"}}],
                    "referenced_works": ["https://openalex.org/W500"],
                },
                {
                    "id": "https://openalex.org/W102",
                    "title": "Graph Neural Networks in Practice",
                    "doi": "https://doi.org/10.1000/gnn.2023",
                    "publication_year": 2023,
                    "authorships": [{"author": {"display_name": "Ming Liu"}}],
                    "referenced_works": ["https://openalex.org/W500"],
                },
            ]
        }

        def transport(req: Request, timeout: float):
            if "search=" in req.full_url:
                return 200, {}, json.dumps(candidates).encode("utf-8")
            if "W500" in req.full_url:
                prior = {
                    "results": [
                        {
                            "id": "https://openalex.org/W500",
                            "title": "Spectral Networks",
                            "doi": "https://doi.org/10.1000/spec.2018",
                            "publication_year": 2018,
                        }
                    ]
                }
                return 200, {}, json.dumps(prior).encode("utf-8")
            raise AssertionError(req.full_url)

        provider = AcademicProvider(AccountConfig(), transport=transport)
        # 未提供作者和年份时，同名论文必须报错提示歧义，禁止默认取第一条
        with self.assertRaises(SearchError) as ctx:
            lookup(provider, "references", Record("Graph Neural Networks in Practice"))
        self.assertIn("歧义", str(ctx.exception))

        # 提供年份或作者消歧后可正常返回参考文献
        resolved = lookup(
            provider,
            "references",
            Record("Graph Neural Networks in Practice", "", "Zhang", "2021"),
        )
        self.assertEqual([r.external_id for r in resolved], ["doi:10.1000/spec.2018"])

    def test_timeout_rate_limit_and_no_secret_leak(self):
        secret = "SUPER_SECRET_KEY_999"

        def rate_limited(req: Request, timeout: float):
            return 429, {}, f"Too Many Requests key={secret}".encode()

        provider = AcademicProvider(
            AccountConfig(openalex_api_key=secret, s2_api_key=secret),
            transport=rate_limited,
        )
        with self.assertRaises(SearchError) as ctx:
            lookup(provider, "search", "deep learning")
        self.assertNotIn(secret, str(ctx.exception))
        self.assertNotIn("openalex.org", str(ctx.exception))

        def not_found(req: Request, timeout: float):
            return 404, {}, b"{}"

        empty_provider = AcademicProvider(AccountConfig(), transport=not_found)
        self.assertEqual(lookup(empty_provider, "search", "10.1234/nonexistent.doi"), [])


class DownloaderAndDesktopTests(unittest.TestCase):
    def test_arxiv_priority_for_doi_paper_and_library_upgrade(self):
        a_record = Record("Baseline Sequence Model", "arxiv:1601.00001", "Li", "2016")
        b_record = Record("Improved Attention Architecture", "doi:10.1109/cvpr.2024.12", "Xu", "2024")

        b_pdf_bytes = make_pdf_bytes(
            "Improved Attention Architecture (Camera Ready)",
            [
                "Methods",
                "We adapt the encoder proposed in [1] with residual scaling.",
                "References",
                f"[1] Li. {a_record.title}. 2016.",
            ],
        )
        a_pdf_bytes = make_pdf_bytes(
            a_record.title,
            ["Methods", "We introduce an encoder architecture for sequences."],
        )
        requested_urls: list[str] = []

        def transport(req: Request, timeout: float):
            url = req.full_url
            requested_urls.append(url)
            if "arxiv.org/pdf/1601.00001.pdf" in url:
                return 200, {"content-type": "application/pdf"}, a_pdf_bytes
            if "arxiv.org/pdf/2401.99999.pdf" in url:
                return 200, {"content-type": "application/pdf"}, b_pdf_bytes
            if "openalex.org/works/https://doi.org/" in url:
                # OpenAlex 未记录 arXiv 链接，测试自动通过 Semantic Scholar 发现 arXiv 预印本并优先下载
                return (
                    200,
                    {},
                    json.dumps(
                        {
                            "id": "https://openalex.org/W7777",
                            "title": b_record.title,
                            "doi": "https://doi.org/10.1109/cvpr.2024.12",
                            "publication_year": 2024,
                        }
                    ).encode("utf-8"),
                )
            if "semanticscholar.org/graph/v1/paper/DOI:" in url:
                return (
                    200,
                    {},
                    json.dumps(
                        {
                            "paperId": "a" * 40,
                            "title": b_record.title,
                            "year": 2024,
                            "externalIds": {"DOI": "10.1109/cvpr.2024.12", "ArXiv": "2401.99999"},
                        }
                    ).encode("utf-8"),
                )
            return 404, {}, b""

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib = Library(root)
            (b_id,) = lib.add_records([b_record])
            (a_id,) = lib.add_records([a_record], "references", b_id)
            self.assertEqual(lib.edges[0].items, [])

            downloader = PaperDownloader(AccountConfig(), transport=transport)
            res_b = downloader.download(lib.papers[b_id].record(), root / "Downloads")
            self.assertEqual(res_b.source, "arXiv")
            # 即使 PDF 首页排版标题带有 (Camera Ready)，attach_pdf 仍直接绑定原节点而不产生重复节点
            self.assertEqual(lib.attach_pdf(b_id, res_b.path), b_id)
            self.assertEqual(len(lib.papers), 2)
            self.assertEqual(len(lib.edges), 1)
            self.assertEqual(lib.edges[0].items[0]["paragraph"]["citation_marker"], "1")

            res_a = downloader.download(lib.papers[a_id].record(), root / "Downloads")
            self.assertEqual(res_a.source, "arXiv")
            self.assertEqual(lib.attach_pdf(a_id, res_a.path), a_id)
            self.assertTrue(lib.papers[a_id].paragraphs)
            self.assertTrue(lib.papers[b_id].paragraphs)

    def test_skips_html_paywall_and_uses_elsevier_api_key(self):
        valid_pdf = make_pdf_bytes("Subscribed Biomedical Study", ["Introduction", "Clinical data."])
        els_secret = "ELS_PERSONAL_KEY_888"

        def transport(req: Request, timeout: float):
            url = req.full_url
            if "openalex.org" in url:
                return (
                    200,
                    {},
                    json.dumps(
                        {
                            "id": "https://openalex.org/W8888",
                            "title": "Subscribed Biomedical Study",
                            "doi": "https://doi.org/10.1016/j.cell.2024.01.001",
                            "open_access": {"oa_url": "https://publisher.example/paywall"},
                        }
                    ).encode("utf-8"),
                )
            if "publisher.example/paywall" in url:
                return 200, {"content-type": "text/html"}, b"<html><body>Sign in to purchase</body></html>"
            if "api.elsevier.com/content/article/doi/" in url:
                self.assertEqual(req.get_header("X-els-apikey"), els_secret)
                return 200, {"content-type": "application/pdf"}, valid_pdf
            return 404, {}, b""

        with tempfile.TemporaryDirectory() as tmp:
            cfg = AccountConfig(elsevier_api_key=els_secret)
            downloader = PaperDownloader(cfg, transport=transport)
            seed = Record("Subscribed Biomedical Study", "doi:10.1016/j.cell.2024.01.001")
            result = downloader.download(seed, Path(tmp))
            self.assertEqual(result.source, "Elsevier API")
            self.assertTrue(result.path.is_file())

    def test_rejects_non_pdf_without_leaking_credentials(self):
        secret = "WILEY_SECRET_TOKEN_777"

        def html_only(req: Request, timeout: float):
            return 200, {"content-type": "text/html"}, b"<html>Access Denied</html>"

        with tempfile.TemporaryDirectory() as tmp:
            downloader = PaperDownloader(AccountConfig(wiley_tdm_token=secret), transport=html_only)
            with self.assertRaises(DownloadError) as ctx:
                downloader.download(Record("Closed Paper", "doi:10.1002/closed.1"), Path(tmp))
            self.assertNotIn(secret, str(ctx.exception))


@unittest.skipUnless(find_spec("PySide6"), "Requires the optional desktop dependencies")
class DesktopPart1UITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])

    def test_online_download_button_enabled_for_academic_provider_only(self):
        from PySide6.QtWidgets import QPushButton

        from citelineage.desktop.app import Window

        with tempfile.TemporaryDirectory() as tmp:
            storage = Path(tmp)
            lib = Library(storage)
            (pid,) = lib.add_records([Record("Attention Is All You Need", "arxiv:1706.03762")])

            # 自定义离线 Provider（如 DemoProvider）默认不启用联网下载按钮
            class OfflineDemo:
                def search(self, query, *, limit):
                    return []

                def references(self, seed, *, limit):
                    return []

            demo_win = Window(lib, OfflineDemo(), env_path=storage / ".env")
            demo_win.select((pid,))
            dl_buttons = [
                b for b in demo_win.panel.body.findChildren(QPushButton) if "在线下载全文" in b.text()
            ]
            self.assertEqual(dl_buttons, [])
            demo_win.close()

            # 真实 AcademicProvider 自动启用顶部在线检索、参考文献查找与在线下载全文按钮
            real_provider = create_provider(storage / ".env", storage=storage)
            win = Window(lib, real_provider, env_path=storage / ".env")
            self.assertTrue(win.online.isEnabled())
            self.assertTrue(win.panel.discovery_enabled)
            self.assertTrue(win.panel.download_enabled)
            win.select((pid,))
            dl_buttons = [b for b in win.panel.body.findChildren(QPushButton) if "在线下载全文" in b.text()]
            self.assertEqual(len(dl_buttons), 1)
            triggered: list[str] = []
            win.panel.downloadPaper.disconnect()
            win.panel.downloadPaper.connect(triggered.append)
            dl_buttons[0].click()
            self.assertEqual(triggered, [pid])
            win.close()
