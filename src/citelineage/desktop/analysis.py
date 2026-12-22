"""Analyze one selected edge. A is the cited paper and B is the citing paper."""

import json
from collections.abc import Callable
from pathlib import Path

from ..client import AccountError, ChatClient, InvalidReply
from ..lineage import claims_by_id, related, synthesize
from ..pdf_compare import Compare, TargetMismatch
from ..pdf_reader import Reader, encode
from ..pdf_verify import Verify
from ..tasks import Cancelled
from .library import review_reason

DETAILS = """
markers 标明 B 的各段落中哪条参考文献指向 A。只讨论该文献在当前引用位置的作用。
每项 claim 还须提供三个字段。basis 用中文解释 A 和 B 的引文如何共同支持 statement，
attribution 取“明确陈述”或“结合原文推断”，limit 说明现有证据无法确认什么，无局限时填空字符串。
优先寻找具体技术对象、A 的局限、B 保留与替换的步骤、作者说明的动机及实验条件和结果。
若有原文支持，给每个关键事实单独的论断并附相关上下文原句。没有证据时禁止补全因果链。
quote 须逐字摘取，保留目标引用标记。多篇合引中若无法将贡献归于 A，请说明缺少的依据。
"""


def _paragraphs(paper, role):
    if not paper.has_fulltext:
        raise ValueError(f"{role}《{paper.title}》目前为{paper.content_label}，请补齐正文后再分析。")
    # 一篇论文在不同连线中的角色可能不同。只对当前分析的副本重编号，保留文献库中的原始 ID。
    result = []
    for row in paper.paragraphs:
        original_id = row["id"]
        suffix = original_id[2:] if original_id.startswith(("A:", "B:")) else original_id
        result.append({"id": f"{role}:{suffix}", "text": row["text"], "section": row["section"]})
    if not any(row["text"].strip() for row in result):
        raise ValueError(f"请先导入《{paper.title}》的全文。")
    if len({row["id"] for row in result}) != len(result):
        raise ValueError(f"《{paper.title}》的段落编号重复，请重新导入。")
    return result


def _locate(items, citing):
    results = []
    for item in items:
        source = item["paragraph"]
        matches = [p for p in citing if p["text"] == source["text"]]
        if len(matches) > 1:
            matches = [p for p in matches if p["id"].partition(":")[2] == source["id"].partition(":")[2]]
        if len(matches) != 1:
            raise ValueError("无法在引用方的当前正文中唯一定位引用段落，请重新导入。")
        results.append({**source, **matches[0]})
    if not results:
        raise ValueError("此引用尚未定位到正文段落。")
    if len({row["id"] for row in results}) != len(results):
        raise ValueError("引用段落重复，请重新导入。")
    return results


def analyze(source, target, items, key: str, memory_dir: Path, progress: Callable[[str], None], *, deep=True):
    try:
        return _analyze(source, target, items, key, memory_dir, progress, deep=deep)
    except InvalidReply:
        progress("模型返回格式异常，复用已有笔记重试一次…")
        return _analyze(source, target, items, key, memory_dir, progress, deep=deep)


def _analyze(
    source, target, items, key: str, memory_dir: Path, progress: Callable[[str], None], *, deep=True
):
    """Return verified records in the original citation order, or raise before committing."""
    cited = _paragraphs(source, "A")
    citing = _paragraphs(target, "B")
    located = _locate(items, citing)
    if issue := review_reason(source, target, items):
        raise ValueError(issue)
    api = ChatClient(key)
    progress("正在读取被引论文与笔记…")
    memory = Reader(cited, api, memory_dir)
    sections = {p["id"]: p["section"] for p in cited + citing}

    def check_batch(batch, expand):
        markers = {row["id"]: row.get("citation_marker") for row in batch}

        def compare_request(messages):
            # 保持通读前缀不变，只在最后一条消息中加入本次引用编号和题名。
            task = json.loads(messages[-1]["content"])
            task.update(
                {
                    "markers": {t: markers[t] for t in task["targets"]},
                    "title_A": source.title,
                    "title_B": target.title,
                }
            )
            if deep and not expand:
                present = {p["id"] for p in task["B"]}
                pool = [p for p in citing if p["id"] not in present and len(p["text"]) <= 2400]
                extra = related(pool, " ".join(p["text"] for p in batch if p["id"] in task["targets"]), 5)
                if extra:
                    task["related_B"] = extra
                    task["task"] += (
                        " related_B 仅为用词相近的远处候选段落。仅当能明确关联同一技术对象时，才可作为补充引文，不可取代目标段。"
                    )
            task["task"] += DETAILS
            return api([*messages[:-1], {"role": "user", "content": encode(task)}])

        try:
            draft = Compare(cited, citing, batch, compare_request, memory, expand=expand)
        except TargetMismatch:
            progress("模型返回的引用位置不完整，逐段重新核对…")
            draft = []
            for paragraph in batch:
                draft.extend(Compare(cited, citing, [paragraph], compare_request, memory, expand=expand))
        for row in draft:
            if not isinstance(row.get("claims"), list):
                raise ValueError("引用分析缺少逐条论断。")
            for claim in row["claims"]:
                if (
                    not isinstance(claim, dict)
                    or not isinstance(claim.get("basis"), str)
                    or not claim["basis"].strip()
                ):
                    raise ValueError("模型未提供完整的归因依据，请重试。")
                if claim.get("attribution") not in ("明确陈述", "结合原文推断"):
                    raise ValueError("模型未说明引用归因的证据类型，请重试。")
                if not isinstance(claim.get("limit"), str):
                    claim["limit"] = ""
        progress("正在核对引文和归因…")

        def verify_request(messages):
            instruction = messages[0]["content"] + "请同时核对 basis、attribution 和 limit。"
            candidates = json.loads(messages[1]["content"])
            for candidate in candidates:
                candidate["citation_marker"] = markers[candidate["target"]]
                candidate["title_A"] = source.title
            return api(
                [{"role": "system", "content": instruction}, {"role": "user", "content": encode(candidates)}]
            )

        return Verify(draft, cited, citing, verify_request)

    # 分批处理并按原始段落顺序汇总，只把证据不足的段落送入第二轮全文回查。
    verified = {}
    for start in range(0, len(located), 4):
        batch = located[start : start + 4]
        progress(f"正在分析引用段落 {start + 1}–{start + len(batch)} / {len(located)}…")
        for row in check_batch(batch, expand=False):
            verified[row["target"]] = row
        missing = [p for p in batch if verified[p["id"]]["reason"]]
        if missing:
            progress("正在回查引用方全文…")
            for row in check_batch(missing, expand=True):
                previous = verified[row["target"]]
                if not previous["claims"] or not row["reason"]:
                    verified[row["target"]] = row

    results = []
    for paragraph in located:
        row = verified[paragraph["id"]]
        for claim in row["claims"]:
            for ref in claim["evidence"]:
                ref["section"] = sections[ref["id"]]
        results.append({"paragraph": paragraph, "claims": row["claims"], "reason": row["reason"]})
    return results


def summarize(items, key, progress):
    if not claims_by_id(items):
        return [], ""
    try:
        rows = synthesize(items, ChatClient(key), progress)
    except Cancelled:
        raise
    except AccountError as exc:
        return [], f"{exc}综合未完成，已保留逐处核验结果。"
    except Exception as exc:
        return [], f"综合分析未完成（{type(exc).__name__}），已保留逐处核验结果。"
    return rows, "" if rows else "没有综合结论通过复核，仅展示逐处核验结果。"
