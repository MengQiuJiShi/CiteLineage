"""CLI for the citation comparison module."""

import argparse
import json
import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from .client import DEFAULT_MODEL
from .compare import DeepSeek, compare
from .evidence import read_article


def main():
    parser = argparse.ArgumentParser(description="Compare a directed citation using local JATS XML.")
    parser.add_argument("--citing", type=Path, required=True, help="XML of the paper that cites the other")
    parser.add_argument("--cited", type=Path, required=True, help="XML of the cited paper")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument(
        "--evidence-only", action="store_true", help="Retrieve passages without calling a model"
    )
    parser.add_argument("--output", type=Path, help="Write the JSON card to this UTF-8 file")
    args = parser.parse_args()

    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not args.evidence_only and not key:
        parser.error("Set DEEPSEEK_API_KEY or use --evidence-only.")
    try:
        citing = read_article(args.citing, "citing")
        cited = read_article(args.cited, "cited")
        engine = None if args.evidence_only else DeepSeek(key, args.model)
        card = compare(citing, cited, engine, args.evidence_only)
        result = json.dumps(card, ensure_ascii=False, indent=2) + "\n"
        if args.output:
            args.output.write_text(result, encoding="utf-8")
        else:
            sys.stdout.write(result)
    except (OSError, ValueError, RuntimeError, ET.ParseError) as error:
        parser.exit(1, f"citelineage: {error}\n")


if __name__ == "__main__":
    main()
