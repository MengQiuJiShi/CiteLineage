"""前端优化回归测试：移除前进后退按钮、多来源新建地图与阅读习惯持久化、辐射状无重叠拓扑及点名一体化交互。"""

from __future__ import annotations

import math
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path

from citelineage.desktop.library import Edge, Library, Paper
from citelineage.search import Record


@unittest.skipUnless(find_spec("PySide6"), "Requires the optional desktop dependencies")
class FrontendEnhancementTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])

    def test_header_has_no_back_forward_and_supports_multi_map_persistence(self):
        from citelineage.desktop.app import Window
        from citelineage.desktop.new_map import NewMapChoice

        with tempfile.TemporaryDirectory() as tmp:
            storage = Path(tmp)
            lib = Library(storage)
            (hub,) = lib.add_records(
                [Record("Attention Is All You Need", "arxiv:1706.03762", "Vaswani", "2017")]
            )
            (ref1,) = lib.add_records(
                [
                    Record(
                        "Neural Machine Translation by Jointly Learning to Align",
                        "arxiv:1409.0473",
                        "Bahdanau",
                        "2014",
                    )
                ],
                "references",
                hub,
            )
            (other,) = lib.add_records(
                [Record("Unrelated Vision Backbone", "arxiv:2101.00001", "He", "2021")]
            )

            win = Window(lib, env_path=storage / ".env")
            self.assertFalse(hasattr(win, "back"))
            self.assertFalse(hasattr(win, "forward"))
            self.assertTrue(hasattr(win, "new_map_btn"))
            self.assertEqual(len(win.graph.papers), 3)

            # 1. 从文献库已有论文新建地图（自动带入直接关联文献，排除无关文献）
            win.apply_new_map_choice(
                NewMapChoice(
                    name="Transformer 专题",
                    source="library",
                    paper_id=hub,
                    include_neighbors=True,
                )
            )
            self.assertEqual(set(win.graph.papers.keys()), {hub, ref1})
            self.assertNotIn(other, win.graph.papers)

            # 模拟拖拽节点并选中参考文献，检验阅读习惯持久化
            win.graph.positions[ref1] = win.graph.positions[ref1] + win.graph.positions[ref1] * 0.05
            custom_x = round(win.graph.positions[ref1].x(), 2)
            win._persist_layout()
            win.select((ref1,))
            first_map_id = win.active_map

            # 2. 从在线检索结果新建第二张独立地图
            win.apply_new_map_choice(
                NewMapChoice(
                    name="Mamba 状态空间",
                    source="online",
                    record=Record("Mamba: Linear-Time Sequence Modeling", "arxiv:2312.00752", "Gu", "2023"),
                    fetch_references=False,
                )
            )
            self.assertEqual(len(win.maps), 2)
            self.assertEqual(len(win.graph.papers), 1)
            second_map_id = win.active_map
            self.assertNotEqual(first_map_id, second_map_id)

            # 切回第一张地图并重启窗口，确认上次激活地图、拖拽坐标和最后阅读节点均自动恢复
            win.switch_map(first_map_id)
            win.close()

            reopened = Window(lib, env_path=storage / ".env")
            self.assertEqual(reopened.active_map, first_map_id)
            self.assertEqual(set(reopened.graph.papers.keys()), {hub, ref1})
            self.assertEqual(reopened.selection, (ref1,))
            self.assertAlmostEqual(reopened.graph.positions[ref1].x(), custom_x, places=1)

            # 切回全部文献时完整展示所有入库论文
            reopened.switch_map("")
            self.assertEqual(len(reopened.graph.papers), 4)
            reopened.close()

    def test_radial_divergent_topology_avoids_card_overlaps_and_unifies_node_label_hit(self):
        from PySide6.QtCore import QPointF

        from citelineage.desktop.graph import CitationMap

        papers: dict[str, Paper] = {
            "core": Paper(
                "core",
                "Attention Is All You Need",
                "Vaswani et al.",
                "2017",
                [{"id": "B:p1:1", "section": "Methods", "text": "Self-attention."}],
            )
        }
        edges: list[Edge] = []
        for i in range(8):
            uid = f"up_{i}"
            papers[uid] = Paper(
                uid,
                f"Foundational Sequence Architecture Variant {i + 1} for Neural Translation",
                f"Author{i} et al.",
                str(2012 + i),
                [{"id": "A:p1:1", "section": "Methods", "text": "Prior work."}] if i % 2 == 0 else [],
            )
            edges.append(
                Edge(
                    uid,
                    "core",
                    [
                        {
                            "paragraph": {"id": "B:p1:1", "section": "Intro", "text": "x"},
                            "claims": [],
                            "reason": "",
                        }
                    ]
                    if i % 2 == 0
                    else [],
                )
            )

        for j in range(3):
            did = f"down_{j}"
            papers[did] = Paper(
                did,
                f"Pre-training Bidirectional Transformers Model {j + 1}",
                f"Devlin{j} et al.",
                str(2019 + j),
                [{"id": "B:p1:1", "section": "Methods", "text": "Adapts transformer."}],
            )
            edges.append(Edge("core", did, []))

        # 加入二跳上游与同环互引，检验多环辐射与跨环连线
        papers["hop2_a"] = Paper("hop2_a", "Long Short-Term Memory", "Hochreiter, Schmidhuber", "1997", [])
        papers["hop2_b"] = Paper(
            "hop2_b", "Gradient-Based Learning Applied to Document Recognition", "LeCun et al.", "1998", []
        )
        edges.append(Edge("hop2_a", "up_0", []))
        edges.append(Edge("hop2_b", "up_3", []))
        edges.append(Edge("up_1", "up_2", []))

        canvas = CitationMap()
        canvas.resize(1280, 860)
        canvas.populate(papers, edges, seed="core")
        canvas.grab()  # 触发完整离屏绘制并填充胶囊与圆点拾取区域

        self.assertEqual(canvas.center, "core")
        self.assertEqual(canvas.rings["core"], 0)
        self.assertEqual(canvas.rings["hop2_a"], 2)

        # 验证节点分布在多个象限形成真正的辐射状，而非退化为左右两列固定 X
        distinct_x = {round(pt.x()) for k, pt in canvas.positions.items() if k != "core"}
        self.assertGreaterEqual(len(distinct_x), 8)
        center_pt = canvas.positions["core"]
        quadrants = {
            (pt.x() >= center_pt.x(), pt.y() >= center_pt.y())
            for k, pt in canvas.positions.items()
            if k != "core"
        }
        self.assertGreaterEqual(len(quadrants), 3)

        # 验证外环距离大于一环距离
        r_ring1 = math.hypot(
            canvas.positions["up_0"].x() - center_pt.x(),
            canvas.positions["up_0"].y() - center_pt.y(),
        )
        r_ring2 = math.hypot(
            canvas.positions["hop2_a"].x() - center_pt.x(),
            canvas.positions["hop2_a"].y() - center_pt.y(),
        )
        self.assertGreater(r_ring2, r_ring1)

        # 验证所有标题胶囊两两不重叠，且圆点不落入其他节点的标题胶囊内
        keys = list(canvas._visuals.keys())
        for idx, k1 in enumerate(keys):
            v1 = canvas._visuals[k1]
            for k2 in keys[idx + 1 :]:
                v2 = canvas._visuals[k2]
                overlap = v1.card.intersected(v2.card)
                self.assertTrue(
                    overlap.isEmpty() or min(overlap.width(), overlap.height()) < 2.0,
                    f"{k1} 与 {k2} 的标题胶囊发生重叠: {overlap}",
                )
                self.assertFalse(v1.card.contains(v2.pos))
                self.assertFalse(v2.card.contains(v1.pos))

        # 验证“点与名字一体化交互”：无论点击圆点中心还是点击标题胶囊中心，均精确拾取同一篇论文
        for key, vis in canvas._visuals.items():
            dot_widget_pt = canvas.transform.map(vis.pos)
            card_widget_pt = canvas.transform.map(QPointF(vis.card.center()))
            self.assertEqual(canvas.pick(dot_widget_pt), (key,))
            self.assertEqual(canvas.pick(card_widget_pt), (key,))

        # 验证聚光灯上下文只高亮当前悬停节点的直接邻居与关联引用边
        canvas.hover = ("up_0",)
        focus_key, spot_nodes, spot_edges = canvas._spotlight_context()
        self.assertEqual(focus_key, "up_0")
        self.assertEqual(spot_nodes, {"up_0", "core", "hop2_a"})
        self.assertEqual(spot_edges, {("up_0", "core"), ("hop2_a", "up_0")})
