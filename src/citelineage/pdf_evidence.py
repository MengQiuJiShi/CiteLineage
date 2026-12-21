"""Evidence(A.pdf, B.pdf) -> list of candidate paragraphs. Requires PyMuPDF."""

import json
import re
from pathlib import Path

from .fulltext import find_citation_marker, mentions_paper, read_paper


def _candidates(source, target):
    _, body, references = source
    title, other_body, _ = target
    pattern = find_citation_marker(references, title)
    if pattern is None:
        return []
    hits = [p for p in body if mentions_paper(p["text"], pattern, p)]
    if not hits:
        return []

    # 词汇重合度只决定哪些段落值得先读，不能用来判定沿用或改进。
    query = set(re.findall(r"[a-z]{4,}", " ".join(p["text"] for p in hits).casefold()))
    query -= set("that this these with from have been more their which using were they than also".split())

    def score(p):
        terms = set(re.findall(r"[a-z]{4,}", p["text"].casefold()))
        method = re.search(r"method|model|approach|architectur|方法|模型", p["section"], re.I)
        return len(terms & query) / max(1, len(terms)) ** 0.5 + (0.8 if method else 0)

    support = [p for p in other_body if p["section"] != "Unknown" or len(p["text"]) >= 80]
    return hits + sorted(support, key=score, reverse=True)[:4]


def Evidence(paper_a: str | Path, paper_b: str | Path) -> list[dict[str, str]]:
    """Return citation contexts followed by candidate supporting paragraphs from the other PDF."""
    a = read_paper(paper_a, "A")
    b = read_paper(paper_b, "B")
    candidates = _candidates(a, b) + _candidates(b, a)
    return list({p["id"]: p for p in candidates}.values())


def main():
    import argparse

    parser = argparse.ArgumentParser(description="Extract candidate paragraphs for a pair of PDFs.")
    parser.add_argument("paper_a", type=Path)
    parser.add_argument("paper_b", type=Path)
    args = parser.parse_args()
    print(json.dumps(Evidence(args.paper_a, args.paper_b), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
