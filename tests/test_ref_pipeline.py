"""末尾 References 全量解析、内置 API Top-15 评选、主文自动下载解析及缓存引用库的端到端测试。"""

from __future__ import annotations

import json
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request

import pymupdf

from citelineage.academic import AcademicProvider
from citelineage.config import AccountConfig
from citelineage.desktop.library import Library
from citelineage.downloader import DownloadError, PaperDownloader
from citelineage.ref_extractor import (
    parse_paper_references,
    resolve_single_reference,
    select_significant_references,
)
from citelineage.search import Record


def build_paper_with_20_refs_pdf(title: str) -> bytes:
    """构造一篇含正文不同章节引用及末尾 20 条 References 的合成多页 PDF。"""
    with pymupdf.open() as doc:
        p1 = doc.new_page()
        p1.insert_text((50, 48), title, fontsize=19)
        p1.insert_text((50, 90), "Introduction", fontsize=14)
        p1.insert_text(
            (50, 120),
            "Early studies explored general background topics [1, 2, 3, 4, 5, 6].",
            fontsize=11,
        )
        p1.insert_text((50, 165), "Methods", fontsize=14)
        body_y = 195
        # 让第 7..20 共 14 篇文献在 Methods 中被重点单独沿用，外加 [6] 在 Experiments 对比，凑齐核心 15 篇
        for idx in range(7, 21):
            if body_y > 740:
                p1 = doc.new_page()
                body_y = 60
            p1.insert_text(
                (50, body_y),
                f"We directly adapt module {idx} based on the architecture in [{idx}].",
                fontsize=11,
            )
            body_y += 28

        p_exp = doc.new_page()
        p_exp.insert_text((50, 60), "Experiments", fontsize=14)
        p_exp.insert_text(
            (50, 92),
            "We compare our model against the primary baseline [6] on all benchmarks.",
            fontsize=11,
        )

        p_ref = doc.new_page()
        p_ref.insert_text((50, 55), "VII. REFERENCES", fontsize=14)
        ref_y = 85
        for idx in range(1, 21):
            if ref_y > 750:
                p_ref = doc.new_page()
                ref_y = 55
            p_ref.insert_text(
                (50, ref_y),
                f"[{idx}] Author{idx} et al. Core Component Architecture Number {idx}. arXiv:2301.{10000 + idx}, 2023.",
                fontsize=10,
            )
            ref_y += 28
        return doc.tobytes()


class ReferenceExtractorUnitTests(unittest.TestCase):
    def test_single_numbered_reference_preserves_original_marker(self):
        for marker, number in [("[3]", "3"), ("12.", "12"), ("7)", "7")]:
            with self.subTest(marker=marker):
                body = [{"id": "B:p1:1", "section": "Methods", "text": f"We use [{number}]."}]
                (ref,) = parse_paper_references([f"{marker} Li. An Example Method for Testing. 2022."], body)
                self.assertEqual(ref.number, number)
                self.assertEqual(ref.items[0]["paragraph"]["citation_marker"], number)

    def test_reselection_keeps_online_fulltext_and_edge(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = Library(Path(tmp))
            (seed,) = lib.add_records([Record("Seed", "demo:b")])
            (prior,) = lib.add_records([Record("Prior", "demo:a")], "references", seed)
            body = [{"id": "B:p1:1", "section": "Methods", "text": "Online method description."}]
            lib.attach_online_paragraphs(prior, body)
            lib.apply_extracted_references(seed, [(Record("New", "demo:c"), [])], [], replace_previous=True)
            lib.load()
            self.assertEqual(lib.papers[prior].paragraphs, body)
            self.assertIn((prior, seed), [(edge.source, edge.target) for edge in lib.edges])

    def test_missing_pmcid_falls_back_to_overview_or_download_error(self):
        downloader = PaperDownloader(AccountConfig())
        seed = Record("Example", "demo:a")
        overview = "This overview contains enough text for an abstract preview."
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(downloader, "download", side_effect=DownloadError),
        ):
            _, rows, _, _ = downloader.fetch_readable_fulltext(seed, Path(tmp), overview_fallback=overview)
            self.assertEqual(rows[0]["text"], overview)
            self.assertEqual(rows[0]["section"], "Online Abstract & Overview")
            with self.assertRaises(DownloadError):
                downloader.fetch_readable_fulltext(seed, Path(tmp))

    def test_parses_mixed_formats_and_ranks_method_citations_over_background_lumps(self):
        paragraphs = [
            {
                "id": "B:p1:1",
                "section": "Introduction",
                "text": "Many prior works exist in literature [1, 2, 3, 4, 5].",
            },
            {
                "id": "B:p2:2",
                "section": "3.2 Methodology",
                "text": "Our attention block is directly adapted from [6] and extends [6].",
            },
        ]
        # 故意测试同一块合并多条、IEEE 双引号标题以及跨块断行
        raw_refs = [
            '[1] A. Alpha, "Background One," in Proc. AAAI, 2018. [2] B. Beta, "Background Two," in ICML, 2019.',
            "[3] C. Gamma. Background Three. NeurIPS, 2020.",
            "[4] D. Delta. Background Four. ICLR,",
            "2021, pp. 10-20.",
            "[5] E. Epsilon (2022). Background Five. ACL.",
            '[6] A. Vaswani, N. Shazeer, and N. Parmar, "Attention Is All You Need," arXiv:1706.03762, 2017.',
        ]
        parsed = parse_paper_references(raw_refs, paragraphs)
        self.assertEqual(len(parsed), 6)
        self.assertEqual(parsed[5].title, "Attention Is All You Need")
        self.assertEqual(parsed[5].arxiv_id, "1706.03762")
        self.assertEqual(parsed[5].year, "2017")
        self.assertEqual(len(parsed[5].items), 1)
        self.assertEqual(parsed[5].items[0]["paragraph"]["citation_marker"], "6")

        top3, cached3 = select_significant_references("Test Paper", paragraphs, parsed, top_k=3)
        self.assertEqual(len(top3), 3)
        self.assertEqual(len(cached3), 3)
        # 在 Methodology 单独沿用的 [6] 必须排在首位
        self.assertEqual(top3[0].number, "6")

    def test_builtin_llm_api_ranking_selects_top_k_with_reasons_and_caches_rest(self):
        paragraphs = [{"id": "B:p1:1", "section": "Methods", "text": f"Cite [{i}]."} for i in range(1, 19)]
        raw_refs = [f"[{i}] Researcher{i}. Paper Title {i}. 2022." for i in range(1, 19)]
        parsed = parse_paper_references(raw_refs, paragraphs)
        self.assertEqual(len(parsed), 18)

        # 模拟内置 API 指定 18..4 共 15 篇为最重要文献，1..3 退入缓存库
        expected_ids = list(range(18, 3, -1))

        def fake_chat_factory(key: str):
            self.assertEqual(key, "sk-test-key")

            def call_api(messages):
                payload = json.loads(messages[-1]["content"])
                self.assertEqual(len(payload["candidates"]), 18)
                return {"selected": [{"id": rid, "reason": f"核心方法依据 #{rid}"} for rid in expected_ids]}

            return call_api

        selected, cached = select_significant_references(
            "Main Study",
            paragraphs,
            parsed,
            top_k=15,
            deepseek_key="sk-test-key",
            chat_factory=fake_chat_factory,
        )
        self.assertEqual([r.index for r in selected], expected_ids)
        self.assertEqual(selected[0].reason, "核心方法依据 #18")
        self.assertEqual([r.index for r in cached], [1, 2, 3])

    def test_crossref_resolves_abbreviated_untitled_reference(self):
        def transport(req: Request, timeout: float):
            if "api.crossref.org/works" in req.full_url:
                body = {
                    "message": {
                        "items": [
                            {
                                "DOI": "10.1038/nature14539",
                                "title": ["Deep learning"],
                                "author": [
                                    {"given": "Yann", "family": "LeCun"},
                                    {"given": "Yoshua", "family": "Bengio"},
                                    {"given": "Geoffrey", "family": "Hinton"},
                                ],
                                "issued": {"date-parts": [[2015, 5, 28]]},
                            }
                        ]
                    }
                }
                return 200, {}, json.dumps(body).encode("utf-8")
            return 200, {}, json.dumps({"results": [], "data": []}).encode("utf-8")

        provider = AcademicProvider(AccountConfig(), transport=transport)
        parsed = parse_paper_references(
            ["1. LeCun, Y., Bengio, Y. & Hinton, G. Nature 521, 436-444 (2015)."], []
        )
        self.assertEqual(len(parsed), 1)
        record, enriched = resolve_single_reference(parsed[0], provider)
        self.assertEqual(record.external_id, "doi:10.1038/nature14539")
        self.assertEqual(record.title, "Deep learning")
        self.assertEqual(enriched.doi, "10.1038/nature14539")

    def test_acm_tog_headers_split_venues_and_figure_captions_are_eliminated(self):
        """复现 ACM Trans. Graph. 双栏论文：斜体期刊分块、每页重复页眉与附录 Fig. 16 / 18 图注绝不混入结果。"""
        from citelineage.fulltext import read_paper

        with tempfile.TemporaryDirectory() as tmp:
            pdf_path = Path(tmp) / "acm_tog_2021.pdf"
            with pymupdf.open() as doc:
                # 第 1 页：标题与正文
                p1 = doc.new_page()
                p1.insert_text((50, 100), "Neural Radiance Rendering in Real Time", fontsize=19)
                p1.insert_text((50, 150), "3 METHOD", fontsize=13)
                p1.insert_text(
                    (50, 185),
                    "We build our generator upon [Karras et al. 2019] and volume rendering [Mildenhall et al. 2020].",
                    fontsize=10.5,
                )
                p1.insert_text(
                    (50, 760),
                    "ACM Trans. Graph., Vol. 40, No. 4, Article 118. Publication date: August 2021.",
                    fontsize=8,
                )

                # 第 2 页：References，模拟斜体期刊名被切成独立块且页脚带重复页眉
                p2 = doc.new_page()
                p2.insert_text((50, 35), "118:2 • Author et al.", fontsize=8)
                p2.insert_text((50, 80), "REFERENCES", fontsize=13)
                p2.insert_text(
                    (50, 115),
                    "Tero Karras, Samuli Laine, and Timo Aila. 2019. A Style-Based Generator Architecture for Generative Adversarial Networks.",
                    fontsize=9.5,
                )
                p2.insert_text(
                    (50, 135),
                    "ACM Trans. Graph., Vol. 38, No. 4, Article 45 (2019), 12 pages.",
                    fontsize=9.5,
                )
                p2.insert_text(
                    (50, 170),
                    "Ben Mildenhall, Pratul P. Srinivasan, Matthew Tancik, Jonathan T. Barron, Ravi Ramamoorthi, and Ren Ng. 2020. NeRF: Representing Scenes as Neural Radiance Fields for View Synthesis.",
                    fontsize=9.5,
                )
                p2.insert_text((50, 190), "In Proc. ECCV. 405-421.", fontsize=9.5)
                p2.insert_text(
                    (50, 760),
                    "ACM Trans. Graph., Vol. 40, No. 4, Article 118. Publication date: August 2021.",
                    fontsize=8,
                )

                # 第 3 页：无粗体标志的附录标题及 Fig. 16 / Fig. 18 图注
                p3 = doc.new_page()
                p3.insert_text((50, 35), "118:3 • Author et al.", fontsize=8)
                p3.insert_text((50, 80), "A IMPLEMENTATION DETAILS", fontsize=12.5)
                p3.insert_text(
                    (50, 120), "Fig. 16. Qualitative comparison with baseline (2011).", fontsize=9.5
                )
                p3.insert_text((50, 155), "Fig. 18. Ablation study on synthetic scenes (2011).", fontsize=9.5)
                p3.insert_text(
                    (50, 760),
                    "ACM Trans. Graph., Vol. 40, No. 4, Article 118. Publication date: August 2021.",
                    fontsize=8,
                )
                doc.save(pdf_path)

            _, paragraphs, raw_refs = read_paper(pdf_path, "B")
            # 1. 验证规则兜底模式也不会产生 [Trans, 2021] 或 [Fig, 2011]
            rule_parsed = parse_paper_references(raw_refs, paragraphs)
            self.assertEqual(len(rule_parsed), 2)
            self.assertEqual(
                rule_parsed[0].title,
                "A Style-Based Generator Architecture for Generative Adversarial Networks",
            )
            self.assertEqual(rule_parsed[0].marker_label, "Karras, 2019")
            self.assertEqual(len(rule_parsed[0].items), 1)
            self.assertTrue(all(r.first_surname not in {"trans", "fig"} for r in rule_parsed))

            # 2. 验证配置 API Key 后由内置大模型完成语义分词抽取并精确回连正文段落
            def fake_llm_parser(key: str):
                self.assertEqual(key, "sk-parse-key")

                def invoke(messages):
                    return {
                        "entries": [
                            {
                                "number": "",
                                "bracketed": False,
                                "title": "A Style-Based Generator Architecture for Generative Adversarial Networks",
                                "author": "Karras et al.",
                                "first_surname": "Karras",
                                "year": "2019",
                                "arxiv_id": "1812.04948",
                                "doi": "",
                            },
                            {
                                "number": "",
                                "bracketed": False,
                                "title": "NeRF: Representing Scenes as Neural Radiance Fields for View Synthesis",
                                "author": "Mildenhall et al.",
                                "first_surname": "Mildenhall",
                                "year": "2020",
                                "arxiv_id": "2003.08934",
                                "doi": "",
                            },
                        ]
                    }

                return invoke

            api_parsed = parse_paper_references(
                raw_refs,
                paragraphs,
                deepseek_key="sk-parse-key",
                chat_factory=fake_llm_parser,
            )
            self.assertEqual(len(api_parsed), 2)
            self.assertEqual(api_parsed[0].arxiv_id, "1812.04948")
            self.assertEqual(len(api_parsed[0].items), 1)
            self.assertEqual(len(api_parsed[1].items), 1)

    def test_two_column_hanging_indent_exact_count_and_floating_diagram_word_rejection(self):
        """实验一前置校验：双栏悬挂缩进 PDF + 插图散落词（Ours / Ground Truth / (a) Input），输出数量与标题须 1:1 完全一致。"""
        from citelineage.fulltext import read_paper

        expected_titles = [
            f"Structured Neural Geometry Representation Number {i} for High Fidelity Synthesis"
            for i in range(1, 9)
        ]
        with tempfile.TemporaryDirectory() as tmp:
            pdf_path = Path(tmp) / "two_col_exact.pdf"
            with pymupdf.open() as doc:
                page = doc.new_page(width=612, height=792)
                # 顶部跨栏浮动插图散落孤立词与图注
                page.insert_text((85, 70), "(a) Input", fontsize=7.5)
                page.insert_text((220, 70), "Ground Truth", fontsize=7.5)
                page.insert_text((390, 70), "Ours", fontsize=7.5)
                page.insert_text((470, 70), "31.4 dB", fontsize=7.5)
                page.insert_text(
                    (50, 105),
                    "Fig. 9. Visual comparison on test scenes showing sharp details.",
                    fontsize=9,
                )
                page.insert_text((50, 145), "REFERENCES", fontsize=13)

                # 左栏 4 篇（x_head=50, 悬挂缩进 x_hang=64），右栏 4 篇（x_head=320, 悬挂缩进 x_hang=334）
                for idx, title in enumerate(expected_titles):
                    col_x = 50 if idx < 4 else 320
                    row_idx = idx if idx < 4 else (idx - 4)
                    base_y = 180 + row_idx * 105
                    year = 2016 + idx
                    split_at = title.find(" ", len(title) // 2)
                    line_a, line_b = title[:split_at], title[split_at + 1 :]
                    page.insert_text(
                        (col_x, base_y), f"Author{idx + 1} Surname, Coauthor Name. {year}.", fontsize=9.5
                    )
                    page.insert_text((col_x + 14, base_y + 14), line_a, fontsize=9.5)
                    page.insert_text((col_x + 14, base_y + 27), f"{line_b}.", fontsize=9.5)
                    page.insert_text(
                        (col_x + 14, base_y + 40),
                        f"ACM Trans. Graph., Vol. {35 + idx}, No. 4, Article {10 + idx} ({year}), 12 pages.",
                        fontsize=9.5,
                    )
                doc.save(pdf_path)

            _, paragraphs, refs = read_paper(pdf_path, "B")
            parsed = parse_paper_references(refs, paragraphs)
            self.assertEqual(len(parsed), 8)
            self.assertEqual([r.title for r in parsed], expected_titles)

    def test_step2_online_skim_and_step3_abstract_section_downweighting(self):
        """验证步骤 ② OpenAlex 倒排摘要还原与不可读过滤，以及步骤 ③ 自动淘汰仅在 Abstract/Overview 提及的泛引。"""
        from citelineage.academic import decode_openalex_abstract
        from citelineage.ref_extractor import skim_and_filter_accessible_references

        abstract_str = decode_openalex_abstract(
            {"We": [0], "propose": [1], "a": [2], "differentiable": [3], "renderer.": [4]}
        )
        self.assertEqual(abstract_str, "We propose a differentiable renderer.")

        paragraphs = [
            {"id": "B:p1:1", "section": "Abstract", "text": "Recent surveys [1] discuss broad applications."},
            {"id": "B:p1:2", "section": "Overview", "text": "General context is given in [2]."},
            {
                "id": "B:p2:3",
                "section": "3.1 Method",
                "text": "We directly adapt the loss formulation from [3].",
            },
            {
                "id": "B:p3:4",
                "section": "4 Experiments",
                "text": "We compare against closed book [4] and baseline [5].",
            },
        ]
        raw_refs = [
            "[1] A. One. Broad Survey in Abstract Only. 2020.",
            "[2] B. Two. General Context in Overview Only. 2020.",
            "[3] C. Three. Core Differentiable Loss Formulation. 2021.",
            "[4] D. Four. Undownloadable Closed Monograph Without Abstract. 1999.",
            "[5] E. Five. Open Source Benchmark Baseline Architecture. 2022.",
        ]
        parsed = parse_paper_references(raw_refs, paragraphs)
        self.assertEqual(len(parsed), 5)

        def transport(req: Request, timeout: float):
            url = req.full_url
            if "Undownloadable" in url or "Monograph" in url:
                # 模拟 [4] 完全搜不到在线全文与摘要
                return 200, {}, json.dumps({"results": [], "data": []}).encode("utf-8")
            if "openalex.org/works" in url:
                # 为 [1], [2], [3], [5] 返回在线倒排摘要与 OA PDF
                for idx, title in [
                    (1, "Broad Survey in Abstract Only"),
                    (2, "General Context in Overview Only"),
                    (3, "Core Differentiable Loss Formulation"),
                    (5, "Open Source Benchmark Baseline Architecture"),
                ]:
                    if title.split()[0] in url:
                        return (
                            200,
                            {},
                            json.dumps(
                                {
                                    "results": [
                                        {
                                            "id": f"https://openalex.org/W{900 + idx}",
                                            "title": title,
                                            "doi": f"https://doi.org/10.48550/arXiv.2201.0000{idx}",
                                            "publication_year": 2021,
                                            "abstract_inverted_index": {
                                                "Detailed": [0],
                                                "technical": [1],
                                                "abstract": [2],
                                                "content": [3],
                                                "for": [4],
                                                "online": [5],
                                                "skimming": [6],
                                                "verification.": [7],
                                            },
                                        }
                                    ]
                                }
                            ).encode("utf-8"),
                        )
            return 200, {}, json.dumps({"results": [], "data": []}).encode("utf-8")

        provider = AcademicProvider(AccountConfig(), transport=transport)
        accessible_k, inaccessible = skim_and_filter_accessible_references(parsed, provider)
        # N=5 -> K=4 可读/可下载，[4] 因不可读被筛入缓存池
        self.assertEqual(len(accessible_k), 4)
        self.assertEqual([r.number for r in inaccessible], ["4"])
        self.assertTrue(all("online skimming" in ref.overview for _, ref in accessible_k))

        # 从 K=4 中选前 2 篇：Method [3] 与 Experiments [5] 必须胜出，仅在 Abstract/Overview 引用的 [1]、[2] 被淘汰
        top2, rest2 = select_significant_references(
            "Main Paper", paragraphs, [ref for _, ref in accessible_k], top_k=2
        )
        self.assertEqual([r.number for r in top2], ["3", "5"])
        self.assertEqual({r.number for r in rest2}, {"1", "2"})


@unittest.skipUnless(find_spec("PySide6"), "Requires the optional desktop dependencies")
class EndToEndDesktopReferencePipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])

    def test_empty_online_references_after_download_failure(self):
        from citelineage.desktop.app import Window

        with tempfile.TemporaryDirectory() as tmp:
            lib = Library(Path(tmp))
            (seed,) = lib.add_records([Record("Seed", "demo:b")])
            provider = AcademicProvider(AccountConfig())
            win = Window(lib, provider)
            with (
                patch("citelineage.desktop.app.load_env_values", return_value={}),
                patch.object(win.downloader, "download", side_effect=DownloadError),
                patch.object(provider, "references", return_value=[]),
                patch("citelineage.desktop.app.QMessageBox.warning") as warning,
            ):
                win.discover("references", seed)
                self.assertTrue(win.worker.wait(5000))
                self.app.processEvents()
                warning.assert_not_called()
                self.assertIsNone(win.worker)
                self.assertEqual(win.message.text(), "未找到该论文的参考文献记录。")
            win.close()

    def test_online_seed_autodownloads_pdf_places_top15_on_map_and_caches_remaining_5(self):
        from citelineage.desktop.app import Window

        main_pdf = build_paper_with_20_refs_pdf("A Unified Study of Neural Architectures")
        ref_pdfs: dict[int, bytes] = {}
        for idx in range(1, 21):
            with pymupdf.open() as rdoc:
                rp = rdoc.new_page()
                rp.insert_text((50, 50), f"Core Component Architecture Number {idx}", fontsize=18)
                rp.insert_text((50, 95), "Methods", fontsize=13)
                rp.insert_text((50, 125), f"Detailed formulation of architecture module {idx}.", fontsize=11)
                ref_pdfs[idx] = rdoc.tobytes()

        def transport(req: Request, timeout: float):
            url = req.full_url
            if "arxiv.org/pdf/2501.99999.pdf" in url:
                return 200, {"content-type": "application/pdf"}, main_pdf
            for idx in range(1, 21):
                aid = f"2301.{10000 + idx}"
                if f"arxiv.org/pdf/{aid}.pdf" in url:
                    return 200, {"content-type": "application/pdf"}, ref_pdfs[idx]
                if aid in url:
                    return (
                        200,
                        {},
                        json.dumps(
                            {
                                "id": f"https://openalex.org/W{80000 + idx}",
                                "title": f"Core Component Architecture Number {idx}",
                                "doi": f"https://doi.org/10.48550/arXiv.{aid}",
                                "publication_year": 2023,
                                "authorships": [{"author": {"display_name": f"Alice Author{idx}"}}],
                                "abstract_inverted_index": {
                                    "We": [0],
                                    "introduce": [1],
                                    "module": [2],
                                    str(idx): [3],
                                    "for": [4],
                                    "neural": [5],
                                    "architectures.": [6],
                                },
                            }
                        ).encode("utf-8"),
                    )
            return 404, {}, b"{}"

        with tempfile.TemporaryDirectory() as tmp:
            storage = Path(tmp)
            lib = Library(storage)
            # 初始仅给一条在线论文标识（尚无本地 PDF）
            (seed_id,) = lib.add_records(
                [Record("A Unified Study of Neural Architectures", "arxiv:2501.99999", "Lin", "2025")]
            )
            provider = AcademicProvider(AccountConfig(), transport=transport)
            downloader = PaperDownloader(AccountConfig(), provider=provider, transport=transport)
            win = Window(lib, provider, downloader=downloader, env_path=storage / ".env")
            win.create_saved_map("核心架构测试图", seed_id, [seed_id])

            # 触发查参考文献：自动下载主文 PDF -> 读取末尾 20 条 References -> 精选前 15 篇上图 + 5 篇进缓存库
            # A missing temporary .env otherwise falls back to the developer's real keys.
            with patch("citelineage.desktop.app.load_env_values", return_value={}):
                win.extract_paper_references(seed_id, top_k=15)
            self.assertIsNotNone(win.worker)
            self.assertTrue(win.worker.wait(30000), "Reference worker timed out")
            self.app.processEvents()

            # 地图上应恰好为 1 篇核心主论文 + 15 篇精选参考文献 = 16 个节点
            self.assertEqual(len(win.graph.papers), 16)
            seed_paper = win.library.papers[seed_id]
            self.assertTrue(seed_paper.paragraphs)
            self.assertEqual(len(seed_paper.reference_pool), 5)

            # 精选的 15 条参考文献均已在主文正文定位到引文（实线），上图允许只获取到摘要
            active_edges = [e for e in win.library.edges if e.target == seed_id]
            self.assertEqual(len(active_edges), 15)
            self.assertTrue(all(len(e.items) >= 1 for e in active_edges))
            self.assertTrue(all(bool(win.library.papers[e.source].paragraphs) for e in active_edges))

            # 被排除在地图外的 5 篇应正是引言里合并泛泛提及的 [1..5]
            pooled_numbers = sorted(int(r["number"]) for r in seed_paper.reference_pool)
            self.assertEqual(pooled_numbers, [1, 2, 3, 4, 5])

            # 测试从右侧缓存引用库点击 "+ 上图" 将第 1 号参考文献补入地图
            win.promote_cached_reference(seed_id, 1)
            self.assertIsNotNone(win.worker)
            self.assertTrue(win.worker.wait(30000), "Reference worker timed out")
            self.app.processEvents()

            self.assertEqual(len(win.graph.papers), 17)
            self.assertEqual(len(win.library.papers[seed_id].reference_pool), 4)
            win.close()
