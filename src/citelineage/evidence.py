"""Read local JATS and retrieve evidence for a specific citation edge."""

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote


def normalize(text):
    return " ".join(text.split())


def words(text):
    return set(re.findall(r"[^\W_]+", text.casefold()))


def title_key(text):
    return re.findall(r"[^\W_]+", text.casefold())


def xml_text(node):
    return normalize("".join(node.itertext())) if node is not None else ""


def identifiers(nodes, attribute):
    result = set()
    for node in nodes:
        kind = node.get(attribute, "").casefold()
        value = xml_text(node).casefold()
        if kind == "doi":
            value = re.sub(r"^(https?://(?:dx\.)?doi\.org/|doi:\s*)", "", value)
        if kind in {"pmc", "pmcid"}:
            kind = "pmc"
            value = value.removeprefix("pmc")
        if kind in {"doi", "pmc", "pmid"} and value:
            result.add((kind, value))
    return result


@dataclass(frozen=True)
class Passage:
    id: str
    role: str
    section: str
    text: str
    url: str | None
    references: tuple[str, ...]
    is_method: bool


@dataclass
class Article:
    title: str
    identifiers: set[tuple[str, str]]
    url: str | None
    references: list[ET.Element]
    passages: list[Passage]


def read_article(path: Path, role: str) -> Article:
    root = ET.parse(path).getroot()
    for element in root.iter():
        element.tag = element.tag.rsplit("}", 1)[-1]
    # Accept either one JATS article or a single article in an OAI envelope.
    articles = [root] if root.tag == "article" else root.findall(".//article")
    if len(articles) != 1:
        raise ValueError(f"{path}: expected one JATS article.")
    article = articles[0]
    meta = article.find("./front/article-meta")
    if meta is None:
        raise ValueError(f"{path}: JATS article metadata is missing.")
    title = xml_text(meta.find("./title-group/article-title"))
    ids = identifiers(meta.findall("article-id"), "pub-id-type")
    if not (title or ids):
        raise ValueError(f"{path}: expected a title or article identifier.")
    by_kind = dict(sorted(ids))
    url = None
    if "pmc" in by_kind:
        url = f"https://pmc.ncbi.nlm.nih.gov/articles/PMC{quote(by_kind['pmc'], safe='')}/"
    elif "doi" in by_kind:
        url = f"https://doi.org/{quote(by_kind['doi'], safe='/')}"
    passages = []

    def visit(container, sections=(), section_anchor=None, is_method=False):
        for child in container:
            if child.tag == "sec":
                heading = xml_text(child.find("title"))
                section_names = (*sections, heading) if heading else sections
                method = is_method or bool(
                    {"methods", "methodology", "method", "materials", "methodologies"}
                    & words(f"{heading} {child.get('sec-type', '')}")
                )
                visit(child, section_names, child.get("id") or section_anchor, method)
            elif child.tag == "p" and (text := xml_text(child)):
                refs = tuple(
                    dict.fromkeys(
                        rid
                        for xref in child.findall(".//xref[@ref-type='bibr']")
                        for rid in xref.get("rid", "").split()
                    )
                )
                anchor = child.get("id") or section_anchor
                location = f"{url}#{quote(anchor, safe='')}" if url and anchor and "pmc" in by_kind else url
                passages.append(
                    Passage(
                        f"{role}:{len(passages) + 1}",
                        role,
                        " / ".join(sections) or "Body",
                        text,
                        location,
                        refs,
                        is_method,
                    )
                )

    body = article.find("body")
    if body is not None:
        visit(body)
    refs = article.findall("./back/ref-list//ref")
    return Article(title, ids, url, refs, passages)


def linked_references(citing: Article, cited: Article):
    # DOI 等标识符优先。标识符冲突或题名不唯一时，拒绝仅靠同名建立引用。
    exact, by_title = [], []
    target_title = title_key(cited.title)
    for ref in citing.references:
        if not ref.get("id"):
            continue
        ids = identifiers(ref.findall(".//pub-id"), "pub-id-type")
        if ids & cited.identifiers:
            exact.append(ref.get("id"))
            continue
        conflicts = any(kind == other_kind for kind, _ in ids for other_kind, _ in cited.identifiers)
        if (
            not conflicts
            and target_title
            and title_key(xml_text(ref.find(".//article-title"))) == target_title
        ):
            by_title.append(ref.get("id"))
    if exact:
        return set(exact), None
    if len(by_title) == 1:
        return set(by_title), None
    return set(), "ambiguous_reference" if by_title else "reference_not_found"


def select_passages(citing: Article, cited: Article, targets: set[str], expanded=False):
    hits = [p for p in citing.passages if targets.intersection(p.references)]
    hits.sort(key=lambda p: (not p.is_method, len(set(p.references) - targets)))
    limit = 10 if expanded else 4
    support_limit = 6 if expanded else 3
    selected = hits[:limit]
    context_words = words(" ".join(p.text for p in selected))
    selected_ids = {p.id for p in selected}

    def rank(passages):
        return sorted(
            (p for p in passages if p.id not in selected_ids),
            key=lambda p: (not p.is_method, -len(context_words & words(p.text))),
        )[:support_limit]

    return [*selected, *rank(citing.passages), *rank(cited.passages)] if hits else []
