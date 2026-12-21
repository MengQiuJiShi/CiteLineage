"""Restartable reference selection. A worker owns a private Library snapshot."""

import math
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, replace

from .academic import AcademicProvider, WorkMeta
from .downloader import _MUPDF_LOCK, DownloadError
from .fulltext import matching_key
from .ref_extractor import (
    ParsedReference,
    parse_paper_references,
    resolve_single_reference,
    retry_unresolved,
    select_significant_references,
)
from .search import Record, SearchError, lookup
from .tasks import Cancelled, check_stop, submit

DIRECTIONS = ("方法沿用", "方法改进", "实验对比", "背景介绍")


@dataclass
class Options:
    mode: str = "智能精选"
    count: int = 15
    download: bool = True
    ai: bool = False
    confirm: bool = True
    interests: tuple = DIRECTIONS[:3]
    prefer_pdf: bool = False


def quality(raw, refs):
    numbers = [int(n) for line in raw for n in re.findall(r"(?:^|\s)(?:\[(\d{1,3})\])", line)]
    parsed = [int(r.number) for r in refs if r.number.isdigit()]
    if not numbers:
        numbers = [int(n) for line in raw for n in re.findall(r"^\s*(\d{1,3})[.)]\s", line)]
    counts = Counter(numbers) | Counter(parsed)
    notes = []
    if counts:
        missing = sorted(set(range(1, max(counts) + 1)) - set(parsed))
        duplicates = sorted(n for n, c in counts.items() if c > 1)
        for label, ids in (("可能缺失", missing), ("重复编号", duplicates)):
            if ids:
                notes.append(label + " " + ", ".join(map(str, ids[:25])) + ("…" if len(ids) > 25 else ""))
    if len(raw) != len(refs):
        notes.append(f"原始文本块 {len(raw)} 个，解析 {len(refs)} 条，请核对断行或合并")
    return " · ".join(notes)


def score(ref, title, interests):
    # Position, cue, frequency and focus contribute 80. Topic overlap contributes 20.
    def terms(text):
        return {
            w
            for w in matching_key(text).split()
            if len(w) > 3 and w not in {"with", "from", "this", "that", "using", "their"}
        }

    text = " ".join(i["paragraph"]["text"] for i in ref.items)
    a = terms(title + " " + text)
    b = terms(ref.title + " " + ref.overview[:360])
    related = len(a & b) / max(1, math.sqrt(len(a) * len(b)))
    clues = (" ".join(ref.sections) + " " + text).casefold()
    patterns = (
        r"method|adopt|follow|use|方法|采用",
        r"adapt|modif|extend|improv|改进|修改",
        r"experiment|compar|baseline|实验|对比",
        r"intro|background|related|背景|引言",
    )
    tags = [d for d, p in zip(DIRECTIONS, patterns, strict=True) if re.search(p, clues)]
    factor = 0.55 if tags and interests and not set(tags).intersection(interests) else 1.0
    return replace(ref, heuristic_score=round((ref.heuristic_score + 20 * related) * factor, 1))


def unpack(data):
    row = dict(data)
    row["alternatives"] = [Record(**v) for v in row.get("alternatives", [])]
    if row.get("meta"):
        meta = dict(row["meta"])
        meta["record"] = Record(**meta["record"])
        row["meta"] = WorkMeta(**meta)
    return ParsedReference(**row)


def record(ref):
    return Record(ref.title, ref.external_id, ref.author, ref.year)


def reason(exc):
    if isinstance(exc, DownloadError | SearchError):
        return str(exc)
    return "处理失败（" + type(exc).__name__ + "），请核对文献后重试"


def run_references(lib, provider, downloader, job, key, progress, review):
    state = job.data
    opts = Options(**state["options"])
    seed = state.get("current", state["seed"])
    dest = lib.storage / "Downloads"
    acad = provider if isinstance(provider, AcademicProvider) else None
    signature = lib.papers[seed].digest
    if state.get("digest", signature) != signature:
        raise ValueError("主论文文件已变化，请重新筛选。")
    state["active"] = True
    job.save()
    paper = lib.papers[seed]
    if "parsed" not in state:
        progress("正在读取论文正文和参考文献…")
        if not paper.references and downloader and not paper.has_fulltext:
            try:
                dl = downloader.download(paper.record(), dest, progress=progress)
                seed = lib.attach_pdf(seed, dl.path)
                state["current"] = seed
                paper = lib.papers[seed]
                job.save()
            except DownloadError as exc:
                progress(str(exc))
        check_stop()
        parsed = parse_paper_references(paper.references, paper.paragraphs, deepseek_key=key)
        if not parsed and provider:
            progress("未解析出文末条目，查询在线参考文献…")
            online = lookup(provider, "references", paper.record(), limit=100)
            parsed = [
                ParsedReference(
                    i,
                    r.title,
                    str(i),
                    title=r.title,
                    author=r.author,
                    year=r.year,
                    external_id=r.external_id,
                    reason="在线题录，待核对",
                )
                for i, r in enumerate(online, 1)
            ]
            state["online"] = True
        check_stop()
        if not parsed:
            job.finish()
            return "未找到该论文的参考文献记录。"
        state.update(
            digest=paper.digest,
            parsed=[asdict(r) for r in parsed],
            matched={},
            warning="" if state.get("online") else quality(paper.references, parsed),
        )
        job.save()

    parsed = [unpack(r) for r in state["parsed"]]
    matched = state["matched"]
    progress(f"提取 {len(parsed)} 篇。" + state["warning"])
    if "selected" not in state:
        if not state.get("online"):
            progress(f"匹配题录 {len(matched)}/{len(parsed)}")
        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = {
                submit(pool, resolve_single_reference, r, acad, downloader=downloader): r
                for r in parsed
                if str(r.index) not in matched and not state.get("online")
            }
            for fut in as_completed(futures):
                check_stop()
                raw = futures[fut]
                try:
                    _, ref = fut.result()
                except Cancelled:
                    raise
                except Exception as exc:
                    _, ref = resolve_single_reference(raw, None)
                    ref.reason = reason(exc)
                matched[str(raw.index)] = asdict(ref)
                job.save()
                label = (
                    "待核对"
                    if ref.alternatives
                    else ("未匹配" if ref.external_id.startswith("ref:") else "已匹配")
                )
                progress(f"匹配题录 {len(matched)}/{len(parsed)} · {label} · {ref.title[:48]}")
        refs = [
            score(
                unpack(matched[str(r.index)]) if not state.get("online") else r, paper.title, opts.interests
            )
            for r in parsed
        ]
        if key and not state.get("online") and not state.get("retried"):
            recovered, _ = retry_unresolved(
                [r for r in refs if not r.alternatives], acad, key, progress=progress
            )
            repaired = {r.index: r for _, r in recovered}
            refs = [repaired.get(r.index, r) for r in refs]
            matched.update({str(i): asdict(r) for i, r in repaired.items()})
            state["retried"] = True
            job.save()
        progress("正在评估引用位置、语境与方法相关性…")
        check_stop()
        top, rest = select_significant_references(
            paper.title,
            paper.paragraphs,
            refs,
            top_k=opts.count,
            deepseek_key=key if opts.mode == "智能精选" else "",
            interests=opts.interests,
        )
        ranked = top + sorted(rest, key=lambda r: -r.heuristic_score)
        if opts.prefer_pdf:
            ranked.sort(key=lambda r: not r.can_download_pdf)
        chosen = {r.index for r in ranked[: opts.count]}
        if opts.mode == "全部加入":
            chosen = {r.index for r in ranked}
        check_stop()
        if opts.confirm or opts.mode == "手动选择" or state["warning"] or any(r.alternatives for r in ranked):
            chosen, ranked = review(ranked, chosen, state["warning"], paper)
        check_stop()
        if not chosen:
            job.finish()
            return "未添加参考文献。"
        selected = [r for r in ranked if r.index in chosen]
        rest = [r.to_pool_dict() for r in ranked if r.index not in chosen]
        state.update(selected=[asdict(r) for r in selected], rest=rest)
        job.save()
    selected = [unpack(row) for row in state["selected"]]
    if "ids" not in state:
        check_stop()
        ids = lib.apply_extracted_references(seed, [(record(r), r.items) for r in selected], state["rest"])
        state["ids"] = ids
        job.save()
    by_ext = {r.external_id: r for r in selected}
    ids = state["ids"]
    pending = [pid for pid in ids if pid not in state["done"] and pid in lib.papers]
    state["errors"] = {k: v for k, v in state["errors"].items() if k in pending}
    if job.only:
        pending = [pid for pid in pending if pid == job.only]
    total = len(pending)

    def fetch(p, ref):
        check_stop()
        if p.has_fulltext:
            return None, None
        rec = p.record()
        if ref.alternatives and p.external_id.startswith("ref:"):
            raise SearchError("匹配有歧义，请右键重新匹配")
        if p.external_id.startswith("ref:") and acad:
            if (
                p.id not in state["errors"]
                and str(ref.index) in matched
                and matched[str(ref.index)]["external_id"] == p.external_id
            ):
                raise SearchError("未匹配到可靠题录，可重试或右键重新匹配")
            rec, ref = resolve_single_reference(ref, acad, downloader=downloader)
            if rec.external_id.startswith("ref:"):
                raise SearchError("未匹配，请右键重新匹配")
        check_stop()
        if not opts.download or not downloader:
            return rec, None
        result = downloader.fetch_readable_fulltext(rec, dest, meta=ref.meta, overview_fallback=ref.overview)
        return rec, result

    # Parallel network I/O in bounded waves. Only this thread updates the snapshot and journal.
    completed = 0
    with ThreadPoolExecutor(max_workers=4) as pool:
        for start in range(0, total, 4):
            check_stop()
            futures = {}
            for pid in pending[start : start + 4]:
                if pid not in lib.papers:
                    continue
                p = lib.papers[pid]
                ref = by_ext.get(p.external_id) or ParsedReference(
                    0, p.title, "", title=p.title, external_id=p.external_id
                )
                progress(f"获取文献 {completed}/{total} · {p.title[:48]}")
                futures[submit(pool, fetch, p, ref)] = p
            for future in as_completed(futures):
                p = futures[future]
                pid = p.id
                error = ""
                try:
                    rec, result = future.result()
                    if rec and rec.external_id != p.external_id:
                        lib.edit_record(pid, rec)
                    if result:
                        path, rows, _, src = result
                        if path:
                            with _MUPDF_LOCK:
                                new_id = lib.attach_pdf(pid, path)
                            if new_id != pid:
                                state.setdefault("merged", {})[pid] = new_id
                        elif rows:
                            lib.attach_online_paragraphs(pid, rows)
                            if not lib.papers[pid].has_fulltext:
                                error = "仅获得摘要，可重试全文 · " + src
                        else:
                            error = "未获取正文"
                except Cancelled:
                    continue
                except Exception as exc:
                    error = reason(exc)
                job.record(pid, error)
                completed += 1
                label = error or lib.papers[state.get("merged", {}).get(pid, pid)].content_label
                progress(f"获取文献 {completed}/{total} · {p.title[:50]} · {label}")
            check_stop()
    job.finish()
    papers = [lib.papers[k] for i in ids if (k := state.get("merged", {}).get(i, i)) in lib.papers]
    matched_n = (
        sum(not r.get("external_id", "").startswith("ref:") for r in matched.values())
        if matched
        else len(parsed)
    )
    return (
        f"提取 {len(parsed)} 篇 · 初次匹配 {matched_n} · 未匹配 {len(parsed) - matched_n} · 上图 {len(papers)} · PDF {sum(bool(p.path) for p in papers)} · "
        f"在线正文 {sum(p.has_fulltext and not p.path for p in papers)} · 仅摘要 {sum(bool(p.paragraphs) and not p.has_fulltext for p in papers)} · 待重试 {len(state['errors'])}"
    )
