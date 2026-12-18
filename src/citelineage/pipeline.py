"""CiteLineage 主流程。输入被引方 A 和引用方 B，返回本地预览或核验后的证据卡。"""

import os
from pathlib import Path

from .fulltext import Evidence
from .pdf_compare import Compare
from .pdf_reader import DeepSeek, Reader, save_json
from .pdf_verify import Verify


def Main(A, B, api=None, output_dir=None):
    # 输出默认放在调用者的工作目录。不同文献对如有同名文件，请使用独立的 output_dir。
    root = Path(output_dir) if output_dir else Path.cwd()
    folder = root / "Results" / (Path(B).stem + "_cites_" + Path(A).stem)
    A_full, B_full, B_citations = Evidence(A, B)
    save_json(folder / "evidence.json", {"A": A_full, "B": B_full, "citations": B_citations})
    print("提取完成。A、B 的文本块数及命中引用段落数", len(A_full), len(B_full), len(B_citations))

    # 没找到引用时先检查输入顺序，不让模型凭空推断两篇文章的关系。
    if not B_citations:
        return {"status": "no_citation", "evidence": str(folder / "evidence.json")}
    if api is None:
        if not os.environ.get("DEEPSEEK_API_KEY", "").strip():
            return {
                "status": "preview",
                "evidence": str(folder / "evidence.json"),
                "message": "已保存原文。设置 DEEPSEEK_API_KEY 后重新运行即可继续通读。",
            }
        api = DeepSeek()

    # 通读只依赖 A。同一篇 A 面对不同的后续论文时可以复用笔记。
    memory = Reader(A_full, api, root / "Memory")
    print("通读笔记条数", len(memory["notes"]))

    # 首轮比较只看 B 的引用及相邻段落。Verify 逐条查验原句和论断。
    draft = Compare(A_full, B_full, B_citations, api, memory)
    checked = Verify(draft, A_full, B_full, api)
    save_json(folder / "first_pass.json", {"draft": draft, "checked": checked})

    # 只对没有结论或有部分结论被驳回的位置，带上 B 的完整正文再查一次。
    missing = {row["target"] for row in checked if row["reason"]}
    if missing:
        print("扩大到 B 全文补查，涉及引用段落数", len(missing))
        retry_targets = [p for p in B_citations if p["id"] in missing]
        retry = Compare(A_full, B_full, retry_targets, api, memory, expand=True)
        retry_checked = Verify(retry, A_full, B_full, api)
        by_id = {row["target"]: row for row in retry_checked}
        for index, row in enumerate(checked):
            replacement = by_id.get(row["target"])
            if replacement and (not row["claims"] or not replacement["reason"]):
                checked[index] = replacement

    # 最终卡片中只放通过核验的论断。界面可按 ID 从 evidence.json 取回正文与章节。
    card = {
        "status": "completed",
        "citing": Path(B).name,
        "cited": Path(A).name,
        "model": api.model,
        "retried": sorted(missing),
        "items": checked,
    }
    save_json(folder / "card.json", card)
    print("证据卡已保存到", folder / "card.json")
    return card
