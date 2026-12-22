"""Local paper collection. Edges always run from a cited work to its citing paper."""

import json
import os
import re
from copy import deepcopy
from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

import pymupdf

from ..fulltext import find_citation_marker, matching_key, mentions_paper, read_paper
from ..search import Mode, Record
from ..tasks import check_stop
from .database import Workspace


@dataclass
class Paper:
    id: str
    title: str
    author: str
    year: str
    paragraphs: list[dict]
    path: str = ""
    references: list[str] = field(default_factory=list)
    digest: str = ""
    external_id: str = ""
    reference_pool: list[dict] = field(default_factory=list)
    search_log: list[str] = field(default_factory=list)
    ignored_sources: list[str] = field(default_factory=list)

    @property
    def has_fulltext(self) -> bool:
        # Older libraries store previews in paragraphs, sometimes even alongside a PDF path.
        for row in self.paragraphs:
            section = str(row.get("section", "")).strip().casefold()
            if (
                section not in {"online abstract & overview", "abstract", "summary", "摘要", "概要"}
                and row.get("text", "").strip()
            ):
                return True
        return False

    @property
    def content_label(self) -> str:
        if not self.has_fulltext:
            return "仅摘要" if self.paragraphs else "题录"
        if self.paragraphs[0].get("id", "").startswith(("A:html:", "B:html:")):
            return "HTML 正文"
        if self.paragraphs[0].get("pmcid"):
            return "PMC 正文"
        return "PDF 正文" if self.path else "在线正文"

    @property
    def read_label(self) -> str:
        return "阅读原文" if self.has_fulltext else ("阅读摘要" if self.paragraphs else "暂无正文")

    def record(self) -> Record:
        # 仅传题录。不得将本地文件路径、全文或模型笔记交给检索提供方。
        return Record(self.title, self.external_id, self.author, self.year)


@dataclass
class Edge:
    source: str
    target: str
    items: list[dict]
    synthesis: list[dict] = field(default_factory=list)
    synthesis_note: str = ""

    _summary_key = ""

    def validate_summary(self):
        from ..lineage import valid_findings

        if not (self.synthesis or self.synthesis_note):
            self._summary_key = ""
            return
        key = _evidence_key(self)
        if (self._summary_key and key != self._summary_key) or not valid_findings(self.items, self.synthesis):
            self.synthesis = []
            self.synthesis_note = "原证据已变化或综合引用无效，请重新综合。"
        self._summary_key = key

    # Derived on load and whenever the underlying papers change. Never discard the old evidence.
    review_reason = ""

    @property
    def analyzed(self):
        return self.located and all(row.get("claims") or row.get("reason") for row in self.items)

    @property
    def located(self):
        return bool(self.items) and not self.review_reason


def _evidence_key(edge):
    payload = json.dumps([edge.source, edge.target, edge.items], ensure_ascii=False, sort_keys=True)
    return sha256(payload.encode()).hexdigest()


def _new_id(papers, base):
    # An edited external ID or a replaced PDF must not free its original local key.
    key = base
    i = 1
    while key in papers:
        i += 1
        key = f"{base}-{i}"
    return key


def review_reason(source, target, items):
    if not items:
        return ""
    body = {p["text"] for p in target.paragraphs}
    if any(item["paragraph"]["text"] not in body for item in items):
        return "引用段落与当前正文不一致。请重新检索引用方参考文献，旧结果保留待核对。"
    marker = (
        find_citation_marker(target.references, matching_key(source.title)) if target.references else None
    )
    if marker is not None:
        for item in items:
            row = item["paragraph"]
            if not mentions_paper(row["text"], marker, row) or (
                isinstance(marker, tuple)
                and str(row.get("citation_marker", "")).isdigit()
                and str(row["citation_marker"]) != marker[0]
            ):
                return "原引用标记与按题名匹配的参考条目冲突。请核对编号、作者和年份，旧结果暂不用于分析。"
    for item in items:
        for claim in item.get("claims", []):
            for ref in claim.get("evidence", []):
                role, _, suffix = ref["id"].partition(":")
                paper = source if role == "A" else target
                hits = [p for p in paper.paragraphs if ref["quote"] in p["text"]]
                if len(hits) != 1 and not any(p["id"].partition(":")[2] == suffix for p in hits):
                    return "旧证据无法在当前段落中定位，请核对论文版本。"
    return ""


def _digest(path: Path) -> str:
    digest = sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _paper_from_pdf(path: Path, digest: str) -> Paper:
    title_key, paragraphs, references = read_paper(path, "B")
    with pymupdf.open(path) as doc:
        meta = doc.metadata or {}
        front = doc[0].get_text()
        # Prefer the exact case and punctuation of the typeset title.
        title_page = front
        if len(doc) > 1 and "personal use of this material is permitted" in " ".join(front.lower().split()):
            title_page = doc[1].get_text()
        lines = [line.strip() for line in title_page.splitlines() if line.strip()]
        title = ""
        for i in range(min(len(lines), 40)):
            for size in range(1, min(6, len(lines) - i + 1)):
                candidate = re.sub(r"(?<=[A-Z])- (?=[A-Z])", "", " ".join(lines[i : i + size]))
                if matching_key(candidate) == title_key:
                    title = candidate
                    break
            if title:
                break
        title = title or (meta.get("title") or "").strip() or title_key or path.stem
        author = (meta.get("author") or "").strip()
        date = re.search(r"arXiv:[^\n]*?\b((?:19|20)\d{2})\b", front)
        # The date next to an arXiv watermark can be years after the initial preprint.
        preprint = re.search(r"arXiv:\s*(\d{2})(?:0[1-9]|1[012])\.\d{4,5}", front, re.I)
        year = "20" + preprint[1] if preprint else (date[1] if date else "")
        identifier = re.search(r"(?im)^\s*arXiv:\s*(\d{4}\.\d{4,5})(?:v\d+)?\s+\[", front)
        external_id = "arxiv:" + identifier[1] if identifier else ""
    return Paper(digest[:20], title, author, year, paragraphs, str(path), references, digest, external_id)


def _marker_text(text, marker, paragraph=None):
    if isinstance(marker, re.Pattern):
        match = marker.search(text)
        if not match:
            return ""
        value = match.group()
        if "(" in value and text[match.end() :].startswith(")"):
            value += ")"
        return value
    return marker[0] if marker and mentions_paper(text, marker, paragraph) else ""


def _citation_items(citing: Paper, marker) -> list[dict]:
    """只保留引用方原文中实际命中的段落。空列表不会产生有原文的连线。"""
    items = []
    for paragraph in citing.paragraphs:
        value = _marker_text(paragraph["text"], marker, paragraph)
        if value:
            located = {**paragraph, "citation_marker": value}
            items.append({"paragraph": located, "claims": [], "reason": ""})
    return items


class Library:
    def __init__(self, storage: Path):
        self.storage = Path(storage)
        self.db = Workspace(self.storage)
        self.file = self.db.path
        self.revision = 0
        self._staged = False
        self.papers: dict[str, Paper] = {}
        self.edges: list[Edge] = []

    def load(self, seed=None):
        migrating = not self.file.exists() and self.db.legacy.is_file()
        if self.file.exists():
            self.revision, (papers, edges) = self.db.read()
        elif migrating:
            raw = self.db.legacy.read_bytes()
            data = json.loads(raw.decode("utf-8-sig"))
            papers, edges = data["papers"], data["edges"]
        else:
            self.papers = {}
            self.edges = []
            if seed is not None:
                seed(self)
            self.save()
            return
        self.papers = {record["id"]: Paper(**record) for record in papers}
        self.edges = [Edge(**record) for record in edges]
        if migrating:
            for edge in self.edges:
                summary = data.get("syntheses", {}).get(_evidence_key(edge), {})
                edge.synthesis = summary.get("rows", [])
                edge.synthesis_note = summary.get("note", "")
        if len(self.papers) != len(papers) or any(
            e.source not in self.papers or e.target not in self.papers or e.source == e.target
            for e in self.edges
        ):
            raise ValueError("文献库含重复题录或无效的引用端点。")
        self._review_edges()
        if migrating:
            # Publish only a verified, closed database. Never replace another writer's database.
            with TemporaryDirectory(dir=self.storage) as temp:
                draft = Workspace(self.storage)
                draft.path = Path(temp) / self.file.name
                revision = draft.save(self.papers, self.edges, 0, legacy_hash=sha256(raw).hexdigest())
                os.link(draft.path, self.file)
                self.revision = revision

    def stage(self, *, checkpoint=False):
        draft = Library(self.storage)
        draft.papers, draft.edges = deepcopy((self.papers, self.edges))
        draft.revision = self.revision
        draft._staged = not checkpoint
        return draft

    def publish(self, checkpoint=None):
        if not self._staged:
            raise ValueError("当前文献库不是待提交的工作副本。")
        self.save(checkpoint)
        self._staged = False
        return self

    def neighbors(self, key):
        if self._staged or not self.revision:
            return [
                e.source if e.target == key else e.target for e in self.edges if key in (e.source, e.target)
            ]
        return self.db.neighbors(key)

    def _review_edges(self):
        for edge in self.edges:
            edge.validate_summary()
            edge.review_reason = review_reason(self.papers[edge.source], self.papers[edge.target], edge.items)

    def save(self, checkpoint=None):
        for edge in self.edges:
            edge.validate_summary()
        self.revision = self.db.save(self.papers, self.edges, self.revision, checkpoint=checkpoint)

    def _connect(self, imported: set[str]):
        # items 为空的虚线只来自外部题录。补入全文时允许它升级，已有原文和分析保持不变。
        existing = {(e.source, e.target) for e in self.edges if e.items}
        pending = {(e.source, e.target): i for i, e in enumerate(self.edges) if not e.items}
        for citing in self.papers.values():
            if not citing.references:
                continue
            for cited in self.papers.values():
                pair = (cited.id, citing.id)
                if cited is citing or pair in existing or cited.id in citing.ignored_sources:
                    continue
                if imported and imported.isdisjoint(pair):
                    continue
                if not imported and not cited.paragraphs:
                    continue
                title = matching_key(cited.title)
                if not title:
                    continue
                marker = find_citation_marker(citing.references, title)
                if marker is not None:
                    items = _citation_items(citing, marker)
                    if items:
                        if pair in pending:
                            self.edges[pending[pair]] = Edge(*pair, items)
                        else:
                            self.edges.append(Edge(*pair, items))
                        existing.add(pair)

    def add_records(self, records: list[Record], mode: Mode = "search", seed: str = "") -> list[str]:
        """将用户勾选的题录和待核对的关系写入文献库。seed 为本地 ID。"""
        if mode not in ("search", "references", "citations"):
            raise ValueError("未知检索类型")
        if (mode == "search" and seed) or (mode != "search" and seed not in self.papers):
            raise ValueError("请检查种子论文及检索类型")
        papers = self.papers.copy()
        edges = self.edges.copy()
        pairs = {(e.source, e.target) for e in edges}
        by_id = {p.external_id: p.id for p in papers.values() if p.external_id}
        imported = []
        for record in records:
            if not record.external_id:
                raise ValueError("检索结果需要稳定的外部 ID")
            key = by_id.get(record.external_id)
            if key is None:
                # 只有唯一匹配且尚未绑定的本地论文才可按题名合并。两个不同 ID 不能仅因同名合并。
                title = matching_key(record.title)
                matches = [
                    p
                    for p in papers.values()
                    if not p.external_id
                    and title
                    and matching_key(p.title) == title
                    and not (record.year and p.year and record.year != p.year)
                ]
                if len(matches) == 1:
                    old = matches[0]
                    key = old.id
                    papers[key] = replace(
                        old,
                        external_id=record.external_id,
                        author=old.author or record.author,
                        year=old.year or record.year,
                    )
                else:
                    key = _new_id(papers, "ref-" + sha256(record.external_id.encode()).hexdigest()[:24])
                    papers[key] = Paper(
                        key, record.title, record.author, record.year, [], external_id=record.external_id
                    )
                by_id[record.external_id] = key
            if key == seed or key in imported:
                continue
            imported.append(key)
            if mode == "search":
                continue
            # 全应用统一按“被引方 → 引用方”保存。下游查询中种子论文是被引方。
            pair = (seed, key) if mode == "citations" else (key, seed)
            if pair[0] in papers[pair[1]].ignored_sources:
                continue
            if pair not in pairs:
                edges.append(Edge(*pair, []))
                pairs.add(pair)
        return self._commit(papers, edges, imported)

    def import_pdfs(self, paths: list[Path]) -> list[str]:
        """先解析整批 PDF。已入库的文件按摘要去重，补齐已有题录时保留原 ID 和连线。"""
        papers = self.papers.copy()
        imported = []
        for name in paths:
            check_stop()
            path = Path(name).resolve(strict=True)
            if path.suffix.lower() != ".pdf" or not path.is_file():
                raise ValueError("请选择本地 PDF 文件。")
            digest = _digest(path)
            existing = next((p for p in papers.values() if p.digest == digest), None)
            if existing and existing.has_fulltext:
                paper = replace(existing, path=str(path))
            else:
                paper = _paper_from_pdf(path, digest)
                title_key = matching_key(paper.title)
                matches = [
                    p
                    for p in papers.values()
                    if not p.digest
                    and title_key
                    and matching_key(p.title) == title_key
                    and not (p.year and paper.year and p.year != paper.year)
                ]
                existing = existing or (matches[0] if len(matches) == 1 else None)
                if existing:
                    paper.id = existing.id
                    paper.external_id = existing.external_id or paper.external_id
                    paper.author = existing.author or paper.author
                    paper.year = existing.year or paper.year
                    paper.reference_pool = existing.reference_pool or paper.reference_pool
                    paper.search_log = existing.search_log
                    paper.ignored_sources = existing.ignored_sources
                else:
                    paper.id = _new_id(papers, paper.id)
            papers[paper.id] = paper
            if paper.id not in imported:
                imported.append(paper.id)
        check_stop()
        edges = self.edges.copy()
        for pid in imported:
            old = self.papers.get(pid)
            if old and old.has_fulltext and old.paragraphs != papers[pid].paragraphs:
                edges = self._invalidate(pid, edges)
        return self._commit(papers, edges, imported)

    def attach_pdf(self, paper_id: str, path: Path) -> str:
        """将下载的全文 PDF 直接绑定到指定题录节点，自动补齐正文并升级待核对的虚线引用。"""
        if paper_id not in self.papers:
            raise ValueError("未找到待关联的论文题录。")
        resolved = Path(path).resolve(strict=True)
        if resolved.suffix.lower() != ".pdf" or not resolved.is_file():
            raise ValueError("下载的文件不是有效的本地 PDF。")
        digest = _digest(resolved)
        papers = self.papers.copy()
        edges = self.edges.copy()
        target = papers[paper_id]
        existing = next((p for p in papers.values() if p.digest == digest), None)

        if existing and existing.id != paper_id:
            papers[existing.id] = replace(
                existing,
                path=str(resolved),
                ignored_sources=list(dict.fromkeys([*existing.ignored_sources, *target.ignored_sources])),
                external_id=existing.external_id or target.external_id,
                author=existing.author or target.author,
                year=existing.year or target.year,
            )
            del papers[paper_id]
            for k, p in list(papers.items()):
                if paper_id in p.ignored_sources:
                    papers[k] = replace(
                        p,
                        ignored_sources=list(
                            dict.fromkeys(existing.id if i == paper_id else i for i in p.ignored_sources)
                        ),
                    )
            merged_edges: dict[tuple[str, str], Edge] = {}
            for edge in edges:
                src = existing.id if edge.source == paper_id else edge.source
                dst = existing.id if edge.target == paper_id else edge.target
                if src == dst or src in papers[dst].ignored_sources:
                    continue
                pair = (src, dst)
                prev = merged_edges.get(pair)
                if prev is None or (edge.analyzed, bool(edge.items)) > (prev.analyzed, bool(prev.items)):
                    merged_edges[pair] = replace(edge, source=src, target=dst)
            self._commit(papers, list(merged_edges.values()), [existing.id])
            return existing.id

        parsed = _paper_from_pdf(resolved, digest)
        if not parsed.paragraphs:
            raise ValueError("未提取到文字，请先进行 OCR。原记录已保留。")
        if target.paragraphs and (
            target.paragraphs != parsed.paragraphs or target.references != parsed.references
        ):
            edges = self._invalidate(paper_id, edges)
        papers[paper_id] = replace(
            target,
            title=target.title or parsed.title,
            author=target.author or parsed.author,
            year=target.year or parsed.year,
            paragraphs=parsed.paragraphs,
            path=str(resolved),
            references=parsed.references,
            digest=digest,
        )
        self._commit(papers, edges, [paper_id])
        return paper_id

    @staticmethod
    def _invalidate(pid, edges):
        # Changing the citing text breaks paragraph links. Changing A invalidates claims only.
        result = []
        for e in edges:
            if e.target == pid:
                result.append(Edge(e.source, e.target, []))
            elif e.source == pid:
                result.append(
                    Edge(e.source, e.target, [{**row, "claims": [], "reason": ""} for row in e.items])
                )
            else:
                result.append(e)
        return result

    def edit_record(self, pid, rec):
        if rec.external_id and any(
            p.id != pid and p.external_id == rec.external_id for p in self.papers.values()
        ):
            raise ValueError("该标识已属于另一篇论文，请先核对已有节点。")
        old = self.papers[pid]
        papers = self.papers.copy()
        papers[pid] = replace(
            old, title=rec.title, external_id=rec.external_id, author=rec.author, year=rec.year
        )
        edges = self.edges.copy()
        if matching_key(old.title) != matching_key(rec.title):
            edges = [Edge(e.source, e.target, []) if e.source == pid else e for e in edges]
        self._commit(papers, edges, [pid])

    def remove(self, pid, target=None):
        papers = self.papers.copy()
        if target is None:
            del papers[pid]
            for k, p in list(papers.items()):
                if pid in p.ignored_sources:
                    papers[k] = replace(p, ignored_sources=[i for i in p.ignored_sources if i != pid])
            edges = [e for e in self.edges if pid not in (e.source, e.target)]
        else:
            paper = papers[target]
            papers[target] = replace(
                paper, ignored_sources=list(dict.fromkeys([*paper.ignored_sources, pid]))
            )
            edges = [e for e in self.edges if (e.source, e.target) != (pid, target)]
        old = self.papers, self.edges
        self.papers, self.edges = papers, edges
        try:
            self.save()
        except Exception:
            self.papers, self.edges = old
            raise

    def refresh_pdf_content(self, paper_id: str) -> None:
        """当本地原 PDF 仍存在时，按最新版面去噪规则重新提取正文与末尾 References。"""
        if paper_id not in self.papers:
            return
        paper = self.papers[paper_id]
        if not paper.path:
            return
        pdf_path = Path(paper.path)
        if not pdf_path.is_file():
            return
        _, paragraphs, references = read_paper(pdf_path, "B")
        if paragraphs != paper.paragraphs or references != paper.references:
            if not paragraphs:
                raise ValueError("无法提取正文，原记录已保留。")
            papers = self.papers.copy()
            papers[paper_id] = replace(
                paper, paragraphs=paragraphs, references=references, digest=_digest(pdf_path)
            )
            self._commit(papers, self._invalidate(paper_id, self.edges), [paper_id])

    def apply_extracted_references(
        self,
        seed_id: str,
        selected: list[tuple[Record, list[dict]]],
        cached_pool: list[dict],
        *,
        replace_previous: bool = False,
    ) -> list[str]:
        """将精选的 Top-K 参考文献（连同原文已定位的引用段落）直接入库上图，其余条目写入该论文的缓存引用库。"""
        if seed_id not in self.papers:
            raise ValueError("未找到种子论文。")
        papers = self.papers.copy()
        edges = self.edges.copy()

        if replace_previous:
            keep_ext = {rec.external_id for rec, _ in selected if rec.external_id}

            kept_edges: list[Edge] = []
            for edge in edges:
                if edge.target != seed_id:
                    kept_edges.append(edge)
                    continue
                src_paper = papers.get(edge.source)
                has_claims = any(row.get("claims") for row in edge.items)
                if (
                    src_paper is not None
                    and not src_paper.digest
                    and not src_paper.has_fulltext
                    and not has_claims
                    and src_paper.external_id not in keep_ext
                ):
                    continue
                else:
                    kept_edges.append(edge)
            edges = kept_edges

        edge_index = {(e.source, e.target): idx for idx, e in enumerate(edges)}
        by_id = {p.external_id: p.id for p in papers.values() if p.external_id}
        imported: list[str] = []

        for record, items in selected:
            if not record.external_id:
                raise ValueError("参考文献记录缺少外部 ID。")
            key = by_id.get(record.external_id)
            if key is None:
                title = matching_key(record.title)
                matches = [
                    p
                    for p in papers.values()
                    if not p.external_id
                    and title
                    and matching_key(p.title) == title
                    and not (record.year and p.year and record.year != p.year)
                ]
                if len(matches) == 1:
                    old = matches[0]
                    key = old.id
                    papers[key] = replace(
                        old,
                        external_id=record.external_id,
                        author=old.author or record.author,
                        year=old.year or record.year,
                    )
                else:
                    key = _new_id(papers, "ref-" + sha256(record.external_id.encode()).hexdigest()[:24])
                    papers[key] = Paper(
                        key, record.title, record.author, record.year, [], external_id=record.external_id
                    )
                by_id[record.external_id] = key

            if key == seed_id:
                continue
            if key in papers[seed_id].ignored_sources:
                continue
            if key not in imported:
                imported.append(key)
            pair = (key, seed_id)
            if pair in edge_index:
                prev = edges[edge_index[pair]]
                has_claims = any(row.get("claims") for row in prev.items)
                if (
                    items
                    and (not prev.located or review_reason(papers[key], papers[seed_id], prev.items))
                    and (not has_claims or not review_reason(papers[key], papers[seed_id], items))
                ):
                    edges[edge_index[pair]] = Edge(key, seed_id, items)
            else:
                edge_index[pair] = len(edges)
                edges.append(Edge(key, seed_id, items))

        linked_ids = {e.source for e in edges if e.target == seed_id}
        linked_ext = {papers[k].external_id for k in linked_ids if k in papers and papers[k].external_id}
        linked_titles = {matching_key(papers[k].title) for k in linked_ids if k in papers and papers[k].title}
        clean_pool = [
            row
            for row in cached_pool
            if isinstance(row, dict)
            and not (row.get("external_id") and row["external_id"] in linked_ext)
            and not (row.get("title") and matching_key(str(row["title"])) in linked_titles)
        ]
        papers[seed_id] = replace(papers[seed_id], reference_pool=clean_pool)
        self._commit(papers, edges, [seed_id, *imported])
        return imported

    def attach_online_paragraphs(self, paper_id: str, paragraphs: list[dict]) -> None:
        """为可在线阅读但暂未落地本地 PDF 的文献写入在线全文或通览段落，摘要仅供预览。"""
        if paper_id not in self.papers or not paragraphs:
            return
        cur = self.papers[paper_id]
        if cur.has_fulltext:
            return
        papers = self.papers.copy()
        papers[paper_id] = replace(cur, paragraphs=paragraphs)
        self._commit(papers, self.edges.copy(), [paper_id])

    def _commit(self, papers, edges, imported):
        """匹配与落盘必须同时成功。失败时恢复内存快照，下一次导入仍然可用。"""
        if imported:
            old_papers, old_edges = self.papers, self.edges
            self.papers = papers
            self.edges = edges
            try:
                self._connect(set(imported))
                self.edges = [replace(e) for e in self.edges]
                self._review_edges()
                if not self._staged:
                    self.save()
            except Exception:
                self.papers, self.edges = old_papers, old_edges
                raise
        return imported
