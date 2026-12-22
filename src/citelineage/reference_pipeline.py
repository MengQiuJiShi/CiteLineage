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


def body_preview(rows, ref):
    """Scan the body, preferring methods, results and passages related to the citation."""
    query = set(matching_key(" ".join(i["paragraph"]["text"] for i in ref.items)).split())
    candidates = []
    for row in rows:
        section = row.get("section", "")
        text = " ".join(row.get("text", "").split())
        if not text or re.search(r"abstract|summary|摘要|概要|references|bibliography", section, re.I):
            continue
        words = {w for w in matching_key(text).split() if len(w) > 3}
        weight = len(words & query) / math.sqrt(1 + len(words))
        if re.search(r"method|experiment|result|approach|方法|实验|结果", section, re.I):
            weight += 1
        candidates.append((weight, section, text))
    candidates.sort(key=lambda row: -row[0])
    passages = []
    seen = set()
    for _, section, text in candidates:
        if section in seen:
            continue
        passages.append(f"[{section}] {text[:330]}")
        seen.add(section)
        if len(passages) == 3:
            break
    return " ".join(passages)


def prepare_candidates(lib, paper, refs, downloader, dest, progress, interests=DIRECTIONS[:3]):
    from .desktop.library import Paper, review_reason

    known = {p.external_id: p for p in lib.papers.values() if p.external_id and p.has_fulltext}
    bodies = {}
    eligible, excluded = [], []
    ignored = {lib.papers[k].external_id for k in paper.ignored_sources if k in lib.papers}
    unique = {}
    for ref in sorted(refs, key=lambda r: (not bool(r.items), r.index)):
        if ref.external_id.startswith("ref:") and not ref.alternatives:
            if ref.arxiv_id:
                ref = replace(ref, external_id="arxiv:" + ref.arxiv_id)
            elif ref.doi:
                ref = replace(ref, external_id="doi:" + ref.doi)
        if not ref.external_id or ref.external_id.startswith("ref:") or ref.alternatives:
            excluded.append(replace(ref, reason=ref.reason or "未可靠匹配，待核对"))
        elif ref.external_id in ignored:
            excluded.append(replace(ref, reason="已手动忽略"))
        elif ref.external_id in unique or ref.external_id == paper.external_id:
            excluded.append(replace(ref, reason="重复题录或主论文"))
        else:
            unique[ref.external_id] = ref

    def fetch(ref):
        check_stop()
        if prior := known.get(ref.external_id):
            return None, prior.paragraphs, [], "本地正文"
        return downloader.fetch_readable_fulltext(
            record(ref), dest, meta=ref.meta, overview_fallback=ref.overview
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {submit(pool, fetch, r): r for r in unique.values()}
        for n, future in enumerate(as_completed(futures), 1):
            check_stop()
            ref = futures[future]
            try:
                result = future.result()
                path, rows, _, src = result
                preview = body_preview(rows, ref)
                if not preview:
                    raise DownloadError("仅摘要或未取得正文")
            except Cancelled:
                raise
            except Exception as exc:
                excluded.append(
                    replace(ref, reason=reason(exc), can_read_online=False, can_download_pdf=False)
                )
            else:
                bodies[ref.external_id] = result
                ref = replace(
                    ref,
                    overview=preview,
                    can_read_online=True,
                    can_download_pdf=bool(path),
                    reason="已获取正文 · " + src,
                )
                issue = review_reason(Paper("", ref.title, ref.author, ref.year, rows), paper, ref.items)
                if issue or not ref.items:
                    excluded.append(replace(ref, reason=issue or "有正文，主文未定位引用"))
                else:
                    eligible.append(score(ref, paper.title, interests))
            progress(f"全文核验 {n}/{len(unique)} · 可读 {len(bodies)} · {ref.title[:48]}")
    eligible.sort(key=lambda r: r.index)
    excluded.sort(key=lambda r: r.index)
    progress(f"提取 N={len(refs)} · 可读 K={len(bodies)} · 引文已定位 {len(eligible)}")
    return eligible, excluded, bodies


def _ready_references(lib, seed, ranked, count, downloader, job, progress):
    """Keep the highest ranked located papers with real full text. Commit one verified set."""
    from .desktop.library import Paper, review_reason

    state = job.data
    known = {p.external_id: p for p in lib.papers.values() if p.external_id}
    target = lib.papers[seed]
    pool = []
    queue = []
    seen = set()
    for r in ranked:
        rec = record(r)
        source = known.get(r.external_id) or Paper("", rec.title, rec.author, rec.year, [])
        issue = review_reason(source, target, r.items)
        if not r.items:
            issue = "尚未定位正文引文"
        elif r.alternatives or r.external_id.startswith("ref:") and not source.has_fulltext:
            issue = "题录待核对"
        elif r.external_id in seen or source.id == seed or source.id in target.ignored_sources:
            issue = "重复或已忽略"
        if issue:
            pool.append(replace(r, reason=issue))
        else:
            queue.append(r)
            seen.add(r.external_id)

    def fetch(r):
        check_stop()
        if r.external_id in known and known[r.external_id].has_fulltext:
            return None, [], ""
        cached = state.get("fetched", {}).get(r.external_id)
        if cached and Paper("", "", "", "", cached).has_fulltext:
            return None, cached, ""
        try:
            path, rows, _, _ = downloader.fetch_readable_fulltext(
                record(r), lib.storage / "Downloads", meta=r.meta, overview_fallback=r.overview
            )
            if Paper("", "", "", "", rows).has_fulltext:
                return path, rows, ""
            return None, [], "仅获得摘要，暂不进入正文分析"
        except (DownloadError, ValueError, OSError) as exc:
            return None, [], reason(exc)

    chosen = []
    cursor = 0
    with ThreadPoolExecutor(max_workers=4) as executor:
        while cursor < len(queue) and len(chosen) < count:
            check_stop()
            wave = queue[cursor : cursor + min(4, count - len(chosen))]
            cursor += len(wave)
            progress(f"正在获取可分析正文 {len(chosen)}/{count} · 已尝试 {cursor} 篇")
            futures = [submit(executor, fetch, r) for r in wave]
            for r, future in zip(wave, futures, strict=True):
                path, rows, error = future.result()
                if error:
                    pool.append(replace(r, reason=error))
                else:
                    if not path and rows and r.external_id not in state.get("fetched", {}):
                        job.checkpoint_item("fetched", r.external_id, rows)
                    chosen.append((r, path, rows))
    check_stop()
    pool.extend(queue[cursor:])
    draft = lib.stage()
    draft.papers[seed] = replace(target, search_log=state["log"] + [f"选中 {len(chosen)} 篇可分析正文"])
    draft.apply_extracted_references(
        seed,
        [(record(r), r.items) for r, _, _ in chosen],
        [r.to_pool_dict() for r in sorted(pool, key=lambda r: r.index)] + state["rest"],
    )
    ids = []
    for r, path, rows in chosen:
        check_stop()
        pid = next(p.id for p in draft.papers.values() if p.external_id == r.external_id)
        if path:
            new = draft.attach_pdf(pid, path)
            if pid != new:
                state.setdefault("merged", {})[pid] = new
            pid = new
        elif rows:
            draft.attach_online_paragraphs(pid, rows)
        if pid not in ids and pid != seed:
            ids.append(pid)
    check_stop()
    state.update(ids=ids, done=ids)
    try:
        draft.publish(job)
    except Exception:
        state.pop("ids", None)
        state["done"] = []
        state.pop("merged", None)
        raise
    lib.papers, lib.edges, lib.revision = draft.papers, draft.edges, draft.revision
    job.finish()
    return f"已选中 {len(ids)}/{count} 篇可分析正文，其他条目保留在候选池。"


def run_references(lib, provider, downloader, job, key, progress, review):
    state = job.data
    opts = Options(**state["options"])
    quick = opts.mode == "快速查找"
    if quick:
        key = ""
    log = state.setdefault("log", [opts.mode])

    def trace(message):
        log.append(message)
        progress(message)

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
        if not quick and paper.path:
            lib.refresh_pdf_content(seed)
            paper = lib.papers[seed]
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
        parsed = parse_paper_references(paper.references, paper.paragraphs, deepseek_key=key, progress=trace)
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
        warning = "" if state.get("online") else quality(paper.references, parsed)
        trace(f"提取 {len(parsed)} 条，正文定位 {sum(bool(r.items) for r in parsed)} 条")
        if quick:
            parsed.sort(key=lambda r: (bool(r.items), bool(r.arxiv_id), r.heuristic_score), reverse=True)
            state["deferred"] = [
                replace(r, reason="快速查找未覆盖").to_pool_dict() for r in parsed[2 * opts.count :]
            ]
            parsed = parsed[: 2 * opts.count]
            warning = ""
        state.update(
            digest=paper.digest,
            parsed=[asdict(r) for r in parsed],
            matched={},
            warning=warning,
        )
        job.save()

    parsed = [unpack(r) for r in state["parsed"]]
    matched = state["matched"]
    progress(f"提取 {len(parsed)} 篇。" + state["warning"])
    if "selected" not in state:
        if not state.get("online"):
            progress(f"匹配题录 {len(matched)}/{len(parsed)}")
        if not key and not state.get("online"):
            for r in parsed:
                if r.arxiv_id and str(r.index) not in matched:
                    job.checkpoint_item(
                        "matched",
                        str(r.index),
                        asdict(
                            replace(
                                r,
                                external_id="arxiv:" + r.arxiv_id,
                                can_download_pdf=True,
                                can_read_online=True,
                            )
                        ),
                    )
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
                job.checkpoint_item("matched", str(raw.index), asdict(ref))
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
        if key and not state.get("online"):
            unresolved = [r for r in refs if not r.meta and not r.alternatives]
            recovered, _ = retry_unresolved(unresolved, acad, key, progress=trace)
            replacements = {r.index: r for _, r in recovered}
            refs = [replacements.get(r.index, r) for r in refs]
        trace("正在评估引用位置、语境与方法相关性…")
        check_stop()
        top, rest = select_significant_references(
            paper.title,
            paper.paragraphs,
            refs,
            top_k=opts.count,
            deepseek_key=key if opts.mode in ("智能精选", "分析优先") else "",
            progress=trace,
            interests=opts.interests,
        )
        ranked = top + sorted(rest, key=lambda r: -r.heuristic_score)
        if opts.prefer_pdf:
            ranked.sort(key=lambda r: not r.can_download_pdf)
        priority = opts.mode == "分析优先" and downloader and paper.has_fulltext and not state.get("online")
        chosen = {r.index for r in (ranked if priority else ranked[: opts.count])}
        if opts.mode == "全部加入":
            chosen = {r.index for r in ranked}
        check_stop()
        if (
            review
            and not quick
            and (
                opts.confirm
                or opts.mode == "手动选择"
                or state["warning"]
                or any(r.alternatives for r in ranked)
            )
        ):
            if priority:
                state["warning"] += f" 分析优先将从勾选范围中按排名递补至 {opts.count} 篇。"
            chosen, ranked = review(ranked, chosen, state["warning"], paper)
        check_stop()
        if not chosen:
            job.finish()
            return "未添加参考文献。"
        selected = [r for r in ranked if r.index in chosen]
        rest = [r.to_pool_dict() for r in ranked if r.index not in chosen]
        trace(
            f"匹配 {sum(not r.external_id.startswith('ref:') for r in refs)} 条，入选范围 {len(selected)} 条"
        )
        state.update(
            selected=[asdict(r) for r in selected],
            rest=rest + state.get("deferred", []),
            priority=bool(priority),
        )
        job.save()
    selected = [unpack(row) for row in state["selected"]]
    if state.get("priority") and "ids" not in state:
        if not downloader:
            raise ValueError("请先配置全文下载服务")
        return _ready_references(lib, seed, selected, opts.count, downloader, job, progress)
    if "ids" not in state:
        check_stop()
        draft = lib.stage()
        draft.papers[seed] = replace(draft.papers[seed], search_log=list(log))
        ids = draft.apply_extracted_references(seed, [(record(r), r.items) for r in selected], state["rest"])
        state["ids"] = ids
        try:
            draft.publish(job)
        except Exception:
            del state["ids"]
            raise
        lib.papers, lib.edges, lib.revision = draft.papers, draft.edges, draft.revision
    by_ext = {r.external_id: r for r in selected}
    ids = state["ids"]
    pending = [pid for pid in ids if pid not in state["done"] and pid in lib.papers]
    state["errors"] = {k: v for k, v in state["errors"].items() if k in pending}
    if job.only:
        pending = [pid for pid in pending if pid == job.only]
    total = len(pending)

    def fetch(p, ref):
        check_stop()
        if p.has_fulltext or not opts.download or not downloader:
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
