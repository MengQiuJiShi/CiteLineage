"""Local paper collection. Edges always run from a cited work to its citing paper."""

import json
import re
from dataclasses import asdict, dataclass, field, replace
from hashlib import sha256
from pathlib import Path

import pymupdf

from ..fulltext import find_citation_marker, matching_key, mentions_paper, read_paper
from ..pdf_reader import save_json
from ..search import Mode, Record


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

    def record(self) -> Record:
        # 仅传题录。不得将本地文件路径、全文或模型笔记交给检索提供方。
        return Record(self.title, self.external_id, self.author, self.year)


@dataclass
class Edge:
    source: str
    target: str
    items: list[dict]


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
        lines = [line.strip() for line in front.splitlines() if line.strip()]
        title = ""
        for i in range(min(len(lines), 40)):
            for size in range(1, min(6, len(lines) - i + 1)):
                candidate = " ".join(lines[i : i + size])
                if matching_key(candidate) == title_key:
                    title = candidate
                    break
            if title:
                break
        title = title or (meta.get("title") or "").strip() or title_key or path.stem
        author = (meta.get("author") or "").strip()
        date = re.search(r"arXiv:[^\n]*?\b((?:19|20)\d{2})\b", front)
        year = date[1] if date else ""
    return Paper(digest[:20], title, author, year, paragraphs, str(path), references, digest)


def _marker_text(text, marker):
    if isinstance(marker, re.Pattern):
        match = marker.search(text)
        if not match:
            return ""
        value = match.group()
        if "(" in value and text[match.end() :].startswith(")"):
            value += ")"
        return value
    return marker[0] if marker and mentions_paper(text, marker) else ""


def _citation_items(citing: Paper, marker) -> list[dict]:
    """只保留引用方原文中实际命中的段落。空列表不会产生有原文的连线。"""
    items = []
    for paragraph in citing.paragraphs:
        value = _marker_text(paragraph["text"], marker)
        if value:
            located = {**paragraph, "citation_marker": value}
            items.append({"paragraph": located, "claims": [], "reason": ""})
    return items


class Library:
    def __init__(self, storage: Path):
        self.storage = Path(storage)
        self.file = self.storage / "library.json"
        self.papers: dict[str, Paper] = {}
        self.edges: list[Edge] = []

    def load(self, seed=None):
        if self.file.exists():
            data = json.loads(self.file.read_text(encoding="utf-8-sig"))
            self.papers = {record["id"]: Paper(**record) for record in data["papers"]}
            self.edges = [Edge(**record) for record in data["edges"]]
            if len(self.papers) != len(data["papers"]) or any(
                e.source not in self.papers or e.target not in self.papers or e.source == e.target
                for e in self.edges
            ):
                raise ValueError("文献库含重复题录或无效的引用端点，请检查 library.json。")
            return
        self.papers = {}
        self.edges = []
        if seed is not None:
            seed(self)
        if self.papers:
            self.save()

    def save(self):
        save_json(
            self.file,
            {
                "papers": [asdict(paper) for paper in self.papers.values()],
                "edges": [asdict(edge) for edge in self.edges],
            },
        )

    def _connect(self, imported: set[str]):
        # items 为空的虚线只来自外部题录。补入全文时允许它升级，已有原文和分析保持不变。
        existing = {(e.source, e.target) for e in self.edges if e.items}
        pending = {(e.source, e.target): i for i, e in enumerate(self.edges) if not e.items}
        for citing in self.papers.values():
            if not citing.references:
                continue
            for cited in self.papers.values():
                pair = (cited.id, citing.id)
                if cited is citing or pair in existing:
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
        if mode not in ("search", "references"):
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
                    key = "ref-" + sha256(record.external_id.encode()).hexdigest()[:24]
                    papers[key] = Paper(
                        key, record.title, record.author, record.year, [], external_id=record.external_id
                    )
                by_id[record.external_id] = key
            if key == seed or key in imported:
                continue
            imported.append(key)
            if mode == "search":
                continue
            # 全应用统一按“被引方 → 引用方”保存。种子论文是引用方。
            pair = (key, seed)
            if pair not in pairs:
                edges.append(Edge(*pair, []))
                pairs.add(pair)
        return self._commit(papers, edges, imported)

    def import_pdfs(self, paths: list[Path]) -> list[str]:
        """先解析整批 PDF。已入库的文件按摘要去重，补齐已有题录时保留原 ID 和连线。"""
        papers = self.papers.copy()
        imported = []
        for name in paths:
            path = Path(name).resolve(strict=True)
            if path.suffix.lower() != ".pdf" or not path.is_file():
                raise ValueError("请选择本地 PDF 文件。")
            digest = _digest(path)
            existing = next((p for p in papers.values() if p.digest == digest), None)
            if existing:
                paper = replace(existing, path=str(path))
            else:
                paper = _paper_from_pdf(path, digest)
                title_key = matching_key(paper.title)
                matches = [
                    p
                    for p in papers.values()
                    if not p.digest and title_key and matching_key(p.title) == title_key
                ]
                existing = matches[0] if len(matches) == 1 else None
                if existing:
                    paper.id = existing.id
                    paper.external_id = existing.external_id
                    paper.author = existing.author or paper.author
                    paper.year = existing.year or paper.year
                    paper.paragraphs = existing.paragraphs or paper.paragraphs
            papers[paper.id] = paper
            if paper.id not in imported:
                imported.append(paper.id)
        return self._commit(papers, self.edges.copy(), imported)

    def _commit(self, papers, edges, imported):
        """匹配与落盘必须同时成功。失败时恢复内存快照，下一次导入仍然可用。"""
        if imported:
            old_papers, old_edges = self.papers, self.edges
            self.papers = papers
            self.edges = edges
            try:
                self._connect(set(imported))
                self.save()
            except Exception:
                self.papers, self.edges = old_papers, old_edges
                raise
        return imported
