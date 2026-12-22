"""PDF 结构解析和引用匹配。全文分析、候选检索与桌面导入共用这套段落编号。"""

# 第一步：导入工具。前三个是 Python 自带的工具，最后一个负责读取 PDF。
import re  # 用正则表达式找章节编号、年份、引用编号等有固定格式的文字
import unicodedata  # 把 PDF 里的特殊字符（例如连在一起的 ﬁ）还原成普通字符

import pymupdf


# 第二步：先整理从 PDF 里读出来的文本。
def clean_text(text):
    """保留原文大小写和标点，只处理 PDF 排版引入的字符与换行。"""
    text = unicodedata.normalize("NFKC", text)
    # 英文单词可能在行末被分开。例如 trans- 换行 former 应拼成 transformer。
    # 这里按“小写字母接在下一行”的规则推测，真正的复合词也可能被误合并。
    text = re.sub(r"(?<=\w)-\s*\n(?=[a-z])|(?<=[A-Z])-\s*\n(?=[A-Z])", "", text)
    # split() 把换行和连续空格都当分隔符，再用一个空格把词连起来。
    return " ".join(text.split())


def matching_key(text):
    """生成专门用来比较的文字。原文仍保留在段落的 text 字段里。"""
    # 标题写成 Attention Is All You Need 或 ATTENTION IS ALL YOU NEED.
    # 都会得到相同的匹配结果，大小写和句号不会干扰比较。
    words = re.findall(r"\w+", text.casefold())
    return " ".join(words)


_BOLD_FONT_RE = re.compile(r"(?i)(?:bold|medi|demi|heavy|black|cmbx|linbiolinumtb)")
_MARGIN_COUNTER_RE = re.compile(r"^(?:\d+:\d+\s*[•·|\-–—]|\S.*?\s[•·|\-–—]\s*\d+:\d+)$")
_MASTHEAD_RE = re.compile(
    r"(?i)^(?:ACM|IEEE)\s+Trans(?:actions)?\.?\s+[A-Za-z. &]+,\s*Vol\.\s*\d+.*?\bPublication\s+date\b"
)
_POST_REF_HEADING_RE = re.compile(
    r"(?i)^(?:[A-Z]\.\s+)?(?:appendix|appendices|supplementary(?:\s+material|\s+information)?|"
    r"acknowledg?ments?|author\s+biograph(?:y|ies)|附录|致谢|补充材料)\b"
)
_LETTER_APPENDIX_RE = re.compile(r"^[A-Z](?:\.\d+)*\s+[A-Z][A-Za-z0-9\s\-:]{3,80}$")
_REF_NOISE_BLOCK_RE = re.compile(
    r"(?i)^(?:(?:Fig\.?|Figure|Table|Tab\.?|Algorithm)\s*\d+[.:)\s]|(?:图|表)\s*\d+\s*[:.： ]|"
    r"©\s*\d{4}|Copyright\s+©?|Permission to make digital or hard copies|"
    r"Received\s+(?:January|February|March|April|May|June|July|August|September|October|November|December)\b)"
)


def _margin_signature(text: str) -> str:
    return re.sub(r"\d+", "#", matching_key(text)).strip()


_REF_HEADING_RE = re.compile(
    r"(?i)^(?:(?:\d+(?:\.\d+)*|[IVXLCDM]+)[.)]?\s+)?"
    r"(?:references(?:\s+and\s+notes)?|bibliography|literature\s+cited|works\s+cited|参\s*考\s*文\s*献)$"
)
_REF_INLINE_RE = re.compile(
    r"(?i)^(?:(?:\d+(?:\.\d+)*|[IVXLCDM]+)[.)]?\s+)?"
    r"(?:references|bibliography|参\s*考\s*文\s*献)\s+(?=\[\d+\]|1[.)]\s)"
)
_DIAGRAM_FRAGMENT_RE = re.compile(
    r"(?i)^(?:\([a-z0-9]{1,2}\)\s*\S.{0,28}|[\d.\s±×%/+\-msdBpsFPSkHzMHzGHz]+)$"
)


def _join_ref_lines(lines: list[str]) -> str:
    if not lines:
        return ""
    merged = lines[0]
    for nxt in lines[1:]:
        if merged.endswith("-") and nxt and nxt[0].islower() and not merged.endswith("--"):
            merged = merged[:-1] + nxt
        else:
            merged = merged + " " + nxt
    return " ".join(merged.split()).strip()


def _is_plausible_ref_entry(text: str) -> bool:
    """剔除浮动插图内的孤立标签词（如 'Ours'、'Ground Truth'、'(a) Input'、纯数值表项）。"""
    cleaned = text.strip()
    if not cleaned or _REF_NOISE_BLOCK_RE.match(cleaned) or _MASTHEAD_RE.match(cleaned):
        return False
    if _DIAGRAM_FRAGMENT_RE.match(cleaned):
        return False
    words = re.findall(r"[A-Za-z\u4e00-\u9fff]{2,}", cleaned)
    has_year = bool(re.search(r"\b(?:18|19|20)\d{2}[a-z]?\b", cleaned))
    has_num_tag = bool(re.match(r"^(?:\[\d{1,3}\]|\d{1,3}[.)])\s+\S", cleaned))
    has_link = bool(re.search(r"(?i)(?:https?://|doi\s*:|10\.\d{4,9}/|arxiv\s*:)", cleaned))
    if len(words) < 3 and not (has_num_tag and len(words) >= 2) and not has_link:
        return False
    if len(cleaned) < 22 and not has_num_tag and not has_year and not has_link:
        return False
    return True


def _bib_anchors(document):
    """Read TeX hyperlink destinations in page coordinates, when available."""
    try:
        anchors = []
        for name, dest in document.resolve_names().items():
            if not name.startswith("cite.") or "to" not in dest:
                continue
            page = dest["page"]
            if not 0 <= page < len(document):
                continue
            x, y = dest["to"]
            anchors.append((page + 1, x, document[page].rect.height - y))
        return anchors
    except (AttributeError, RuntimeError, ValueError, TypeError, KeyError, IndexError):
        return []


def _anchored_entries(lines, anchors):
    """Use destinations only if all anchors agree with distinct first lines."""
    if len(anchors) < 3 or len(anchors) > len(lines):
        return []
    by_page = {}
    for i, row in enumerate(lines):
        by_page.setdefault(row["page"], []).append(i)
    starts = set()
    for page, x, y in anchors:
        candidates = [
            i
            for i in by_page.get(page, ())
            if -5 <= lines[i]["x0"] - x <= 50 and -1 <= lines[i]["y0"] - y <= 16
        ]
        if not candidates:
            return []
        starts.add(min(candidates, key=lambda i: lines[i]["y0"]))
    if len(starts) != len(anchors) or 0 not in starts:
        return []
    marks = sorted(starts) + [len(lines)]
    result = []
    for start, end in zip(marks, marks[1:], strict=False):
        rows = lines[start:end]
        if end == len(lines):
            rows = [
                row for row in rows if row["page"] == rows[0]["page"] or row["page"] == rows[0]["page"] + 1
            ]
            for j, row in enumerate(rows[1:], 1):
                if row["size"] > rows[0]["size"] + 1 and len(row["text"]) < 90:
                    rows = rows[:j]
                    break
        text = _join_ref_lines([row["text"] for row in rows])
        if not _is_plausible_ref_entry(text):
            return []
        result.append(text)
    return result


def extract_reference_entries(pdf) -> list[str]:
    """利用双栏坐标排序、图注区域剔除、编号序列与悬挂缩进 x0 几何特征，1:1 还原 PDF 末尾的参考文献条目。"""
    page_records: list[tuple[int, float, float, list[dict], list[tuple[float, float, float, float]]]] = []
    margin_pages: dict[str, set[int]] = {}

    with pymupdf.open(pdf) as document:
        total_pages = document.page_count
        anchors = _bib_anchors(document)
        for page in document:
            page_no = page.number + 1
            page_w = float(page.rect.width or 612.0)
            page_h = float(page.rect.height or 792.0)
            page_data = page.get_text("dict", flags=pymupdf.TEXTFLAGS_TEXT)
            image_boxes: list[tuple[float, float, float, float]] = []
            raw_lines: list[dict] = []

            for block in page_data["blocks"]:
                b_bbox = tuple(float(v) for v in (block.get("bbox") or (0, 0, 0, 0)))
                if block.get("type", 0) != 0:
                    image_boxes.append(b_bbox)
                    continue
                block_first_text = ""
                block_lines_tmp: list[dict] = []
                for line in block.get("lines", []):
                    if line["dir"][0] <= 0.9:
                        continue
                    spans = [s for s in line.get("spans", []) if s.get("text", "").strip()]
                    if not spans:
                        continue
                    # PyMuPDF 会把双栏同基线对齐的左右两栏文字合并进同一个 line["spans"]，按栏间水平跨度拆回独立行
                    span_groups: list[list[dict]] = [[spans[0]]]
                    for sp in spans[1:]:
                        prev_sp = span_groups[-1][-1]
                        prev_x1 = float((prev_sp.get("bbox") or (0, 0, 0, 0))[2])
                        cur_x0 = float((sp.get("bbox") or (0, 0, 0, 0))[0])
                        if cur_x0 >= page_w * 0.44 and prev_x1 <= page_w * 0.52 and (cur_x0 - prev_x1) > 16.0:
                            span_groups.append([sp])
                        else:
                            span_groups[-1].append(sp)

                    for grp in span_groups:
                        raw_txt = unicodedata.normalize("NFKC", " ".join(s["text"].strip() for s in grp))
                        txt = " ".join(raw_txt.split()).strip()
                        if not txt:
                            continue
                        if not block_first_text:
                            block_first_text = txt
                        gx0 = min(float((s.get("bbox") or b_bbox)[0]) for s in grp)
                        gy0 = min(float((s.get("bbox") or b_bbox)[1]) for s in grp)
                        gx1 = max(float((s.get("bbox") or b_bbox)[2]) for s in grp)
                        gy1 = max(float((s.get("bbox") or b_bbox)[3]) for s in grp)
                        in_margin = (
                            total_pages >= 3
                            and len(txt) <= 210
                            and (gy1 <= page_h * 0.115 or gy0 >= page_h * 0.885)
                        )
                        if in_margin:
                            sig = _margin_signature(txt)
                            if sig:
                                margin_pages.setdefault(sig, set()).add(page_no)
                        font_name = str(grp[0].get("font") or "")
                        is_bold = bool(grp[0]["flags"] & pymupdf.TEXT_FONT_BOLD) or bool(
                            _BOLD_FONT_RE.search(font_name)
                        )
                        block_lines_tmp.append(
                            {
                                "page": page_no,
                                "x0": gx0,
                                "y0": gy0,
                                "x1": gx1,
                                "y1": gy1,
                                "text": txt,
                                "size": max(float(s["size"]) for s in grp),
                                "bold": is_bold,
                                "in_margin": in_margin,
                                "is_caption_block": bool(_REF_NOISE_BLOCK_RE.match(block_first_text)),
                            }
                        )
                if block_lines_tmp and block_lines_tmp[0]["is_caption_block"]:
                    # 整个图注/表注块及其上方紧邻的插图框标记为非正文区域
                    cy0 = min(item["y0"] for item in block_lines_tmp)
                    cy1 = max(item["y1"] for item in block_lines_tmp)
                    cx0 = min(item["x0"] for item in block_lines_tmp)
                    cx1 = max(item["x1"] for item in block_lines_tmp)
                    image_boxes.append((cx0, cy0, cx1, cy1))
                    continue
                raw_lines.extend(block_lines_tmp)

            page_records.append((page_no, page_w, page_h, raw_lines, image_boxes))

    repeated_margins = {sig for sig, pages in margin_pages.items() if len(pages) >= 2}
    ordered_lines: list[dict] = []

    for page_no, page_w, _page_h, raw_lines, image_boxes in page_records:
        filtered: list[dict] = []
        for item in raw_lines:
            txt = item["text"]
            if txt == str(page_no):
                continue
            if (
                item["in_margin"]
                and not re.fullmatch(r"\[\d{1,3}\]", txt)
                and (
                    _margin_signature(txt) in repeated_margins
                    or _MARGIN_COUNTER_RE.match(txt)
                    or _MASTHEAD_RE.match(txt)
                )
            ):
                continue
            if _REF_NOISE_BLOCK_RE.match(txt) or _MASTHEAD_RE.match(txt):
                continue
            # 跳过落在图像/图注包围盒内部的插图文字
            ym = (item["y0"] + item["y1"]) * 0.5
            xm = (item["x0"] + item["x1"]) * 0.5
            if any(
                bx0 - 4 <= xm <= bx1 + 4 and by0 - 4 <= ym <= by1 + 4 for bx0, by0, bx1, by1 in image_boxes
            ):
                continue
            filtered.append(item)

        if not filtered:
            continue

        right_starts = [ln for ln in filtered if page_w * 0.45 <= ln["x0"] <= page_w * 0.72]
        left_starts = [ln for ln in filtered if ln["x0"] < page_w * 0.35]
        wide_lines = sum(ln["x0"] < page_w * 0.35 and ln["x1"] > page_w * 0.78 for ln in filtered)
        is_two_col = len(right_starts) >= 3 and len(left_starts) >= 3 and wide_lines < len(filtered) * 0.35

        for ln in filtered:
            has_right_peer = is_two_col and any(
                r is not ln and abs(r["y0"] - ln["y0"]) <= 12.0 for r in right_starts
            )
            if not is_two_col or (
                not has_right_peer and ln["x0"] < page_w * 0.35 and ln["x1"] > page_w * 0.76
            ):
                ln["col"] = 0
            elif (ln["x0"] + ln["x1"]) / 2 >= page_w * 0.5:
                ln["col"] = 2
            else:
                ln["col"] = 1

        # 按跨栏通栏标题分段，在每个双栏区内部严格按“左栏自顶向下 → 右栏自顶向下”排序，仅合并间距 <= 24pt 的同行片段
        def coalesce_column(
            col_lines: list[dict], gap_limit=24.0 if is_two_col else page_w * 0.25
        ) -> list[dict]:
            if not col_lines:
                return []
            col_lines.sort(key=lambda row: (row["y0"], row["x0"]))
            # Mixed fonts on one baseline can differ in y by a fraction of a point.
            start = 0
            while start < len(col_lines):
                end = start + 1
                while end < len(col_lines) and col_lines[end]["y0"] - col_lines[start]["y0"] < 2.0:
                    end += 1
                col_lines[start:end] = sorted(col_lines[start:end], key=lambda row: row["x0"])
                start = end
            merged_rows: list[dict] = [dict(col_lines[0])]
            for cur in col_lines[1:]:
                prev = merged_rows[-1]
                prev_ym = (prev["y0"] + prev["y1"]) * 0.5
                cur_ym = (cur["y0"] + cur["y1"]) * 0.5
                left_item, right_item = (prev, cur) if prev["x0"] <= cur["x0"] else (cur, prev)
                horiz_gap = right_item["x0"] - left_item["x1"]
                if abs(cur_ym - prev_ym) <= 3.2 and horiz_gap <= gap_limit:
                    prev["text"] = f"{left_item['text']} {right_item['text']}".strip()
                    prev["x0"] = min(prev["x0"], cur["x0"])
                    prev["x1"] = max(prev["x1"], cur["x1"])
                    prev["y0"] = min(prev["y0"], cur["y0"])
                    prev["y1"] = max(prev["y1"], cur["y1"])
                    prev["size"] = max(prev["size"], cur["size"])
                    prev["bold"] = prev["bold"] or cur["bold"]
                else:
                    merged_rows.append(dict(cur))
            return merged_rows

        if not is_two_col:
            ordered_lines.extend(coalesce_column(filtered))
        else:
            spanning = sorted([ln for ln in filtered if ln["col"] == 0], key=lambda r: r["y0"])
            band_tops = [-1.0] + [sp["y1"] for sp in spanning]
            band_bots = [sp["y0"] for sp in spanning] + [1e9]
            for idx_band in range(len(band_tops)):
                y_lo, y_hi = band_tops[idx_band], band_bots[idx_band]
                left_band = [
                    ln for ln in filtered if ln["col"] == 1 and y_lo <= (ln["y0"] + ln["y1"]) * 0.5 < y_hi
                ]
                right_band = [
                    ln for ln in filtered if ln["col"] == 2 and y_lo <= (ln["y0"] + ln["y1"]) * 0.5 < y_hi
                ]
                ordered_lines.extend(coalesce_column(left_band))
                ordered_lines.extend(coalesce_column(right_band))
                if idx_band < len(spanning):
                    ordered_lines.append(dict(spanning[idx_band]))

    # 截取 References 起始行至附录/致谢起始行之间的行序列
    ref_lines: list[dict] = []
    in_refs = False
    ref_sizes: list[float] = []
    for ln in ordered_lines:
        text = ln["text"]
        if _REF_HEADING_RE.fullmatch(text) or text.replace(" ", "").casefold() == "references":
            in_refs = True
            continue
        if not in_refs and (inline := _REF_INLINE_RE.match(text)):
            in_refs = True
            tail = text[inline.end() :].strip()
            if tail:
                copied = dict(ln)
                copied["text"] = tail
                ref_lines.append(copied)
                ref_sizes.append(ln["size"])
            continue
        if not in_refs:
            continue

        base_sz = sum(ref_sizes[:10]) / len(ref_sizes[:10]) if ref_sizes else ln["size"]
        is_post_heading = len(text) <= 95 and (
            (
                _POST_REF_HEADING_RE.match(text)
                and (ln["bold"] or ln["size"] >= base_sz + 0.6 or not text.endswith("."))
            )
            or (
                "," not in text
                and not text.endswith(".")
                and _LETTER_APPENDIX_RE.match(text)
                and (ln["bold"] or ln["size"] >= base_sz + 0.8)
            )
        )
        if is_post_heading:
            break
        # 剔除字号明显异常（如插图内微型标注字号）且极短的孤立词
        if ref_sizes and ln["size"] < base_sz - 1.5 and len(text) < 28:
            continue
        if _DIAGRAM_FRAGMENT_RE.match(text) and not re.search(r"(?:19|20)\d{2}|\d{4,5}\.", text):
            continue
        ref_lines.append(ln)
        if len(ref_sizes) < 16 and len(text) >= 30:
            ref_sizes.append(ln["size"])

    if not ref_lines:
        return []

    # 物理切分策略 A：方括号编号 [1]..[N]
    bracket_starters = [i for i, ln in enumerate(ref_lines) if re.match(r"^\[\d{1,3}\]\s*\S", ln["text"])]
    if len(bracket_starters) >= 2 or (
        len(bracket_starters) == 1
        and (bracket_starters[0] == 0 or ref_lines[bracket_starters[0]]["text"].startswith("[1]"))
    ):
        joined_all = "\n".join(ln["text"] for ln in ref_lines)
        hits = list(re.finditer(r"(?:^|(?<=\s)|(?<=[.;]))\[(\d{1,3})\]\s*", joined_all))
        marks: list[tuple[int, int, int]] = []
        last_n = 0
        for m in hits:
            n = int(m.group(1))
            if not (1 <= n <= 600):
                continue
            if not marks and (n <= 3 or m.start() == 0):
                marks.append((n, m.start(), m.end()))
                last_n = n
            elif marks and 0 < n - last_n <= 15:
                marks.append((n, m.start(), m.end()))
                last_n = n
        entries = []
        for idx, (n, _s, c_start) in enumerate(marks):
            c_end = marks[idx + 1][1] if idx + 1 < len(marks) else len(joined_all)
            body = _join_ref_lines(joined_all[c_start:c_end].splitlines())
            if body:
                entries.append(f"[{n}] {body}")
        return [e for e in entries if _is_plausible_ref_entry(e)]

    # 物理切分策略 B：数字点号编号 1. .. N. / 1) .. N)
    dot_marks: list[tuple[int, int]] = []
    last_n = 0
    for i, ln in enumerate(ref_lines):
        m = re.match(r"^(\d{1,3})([.)])\s+(?=[A-Z\u4e00-\u9fff\"“])", ln["text"])
        if not m:
            continue
        n = int(m.group(1))
        if not (1 <= n <= 600):
            continue
        if not dot_marks and (n <= 3 or i == 0):
            dot_marks.append((i, n))
            last_n = n
        elif dot_marks and 0 < n - last_n <= 15:
            dot_marks.append((i, n))
            last_n = n

    if len(dot_marks) >= 2 or (len(dot_marks) == 1 and (dot_marks[0][1] == 1 or dot_marks[0][0] == 0)):
        entries = []
        for idx, (line_idx, _n) in enumerate(dot_marks):
            end_line = dot_marks[idx + 1][0] if idx + 1 < len(dot_marks) else len(ref_lines)
            chunk_text = _join_ref_lines([ln["text"] for ln in ref_lines[line_idx:end_line]])
            if chunk_text:
                entries.append(chunk_text)
        return [e for e in entries if _is_plausible_ref_entry(e)]

    anchored = _anchored_entries(ref_lines, anchors)
    if anchored:
        return anchored

    # 物理切分策略 C：无编号悬挂缩进（x0 几何特征）+ 行距跳变特征
    col_x0s: dict[tuple[int, int], list[float]] = {}
    for ln in ref_lines:
        if len(ln["text"]) >= 18:
            col_x0s.setdefault((ln["page"], ln["col"]), []).append(ln["x0"])

    col_head_x: dict[tuple[int, int], float] = {}
    indented_count = 0
    measured_count = 0
    for key, xs in col_x0s.items():
        xs_sorted = sorted(xs)
        anchor = xs_sorted[max(0, int(len(xs_sorted) * 0.08))]
        head_x = min(x for x in xs_sorted if x >= anchor - 3.0)
        col_head_x[key] = head_x
        for x in xs:
            measured_count += 1
            if x >= head_x + 4.2:
                indented_count += 1

    has_hanging_indent = measured_count >= 4 and (indented_count / measured_count) >= 0.22

    # 统计同栏正常相邻行的垂直行距中位数
    dys = [
        ref_lines[i]["y0"] - ref_lines[i - 1]["y0"]
        for i in range(1, len(ref_lines))
        if ref_lines[i]["page"] == ref_lines[i - 1]["page"]
        and ref_lines[i]["col"] == ref_lines[i - 1]["col"]
        and 4.0 <= (ref_lines[i]["y0"] - ref_lines[i - 1]["y0"]) <= 30.0
    ]
    dys.sort()
    median_dy = dys[len(dys) // 2] if dys else 11.0

    grouped: list[list[str]] = []
    for i, ln in enumerate(ref_lines):
        txt = ln["text"]
        if not grouped:
            grouped.append([txt])
            continue
        prev_ln = ref_lines[i - 1]
        prev_txt = grouped[-1][-1]
        head_x = col_head_x.get((ln["page"], ln["col"]), ln["x0"])
        is_url_cont = bool(re.match(r"(?i)^(?:https?://|doi\s*:|www\.|10\.\d{4,9}/)", txt))
        prev_hyphen = prev_txt.endswith("-")

        if has_hanging_indent:
            is_flush_left = ln["x0"] <= head_x + 3.4
            prev_complete = not prev_hyphen and (
                prev_txt.endswith((".", "!", "?"))
                or bool(re.search(r"(?:\d|pages|pp\.?|[a-f0-9]{6,}|/)\s*$", prev_txt, re.I))
            )
            if is_flush_left and not is_url_cont and prev_complete:
                grouped.append([txt])
            else:
                grouped[-1].append(txt)
        else:
            same_col = ln["page"] == prev_ln["page"] and ln["col"] == prev_ln["col"]
            big_gap = same_col and (ln["y0"] - prev_ln["y0"]) > median_dy * 1.34
            has_prev_year = bool(re.search(r"\b(?:19|20)\d{2}[a-z]?\b", " ".join(grouped[-1])))
            looks_author_start = bool(
                re.match(r"^[A-Z][a-zA-Z'\-]+(?:,\s*|\s+[A-Z])", txt)
                and not re.match(r"(?i)^(?:In\s+|Proc\.|ACM\s+|IEEE\s+|Vol\.|pp\.|Pages\s)", txt)
            )
            if (
                not is_url_cont
                and not prev_hyphen
                and (big_gap or (prev_txt.endswith(".") and has_prev_year and looks_author_start))
            ):
                grouped.append([txt])
            else:
                grouped[-1].append(txt)

    entries = [_join_ref_lines(g) for g in grouped]
    return [e for e in entries if _is_plausible_ref_entry(e)]


# 第三步：把 PDF 拆成文本块。文本块是排版单元，通常对应一个段落。
def _numbered_destinations(document):
    """Join internal link targets to the actual printed [n] at the destination."""
    by_page = {}
    try:
        for key, dest in document.resolve_names().items():
            if key.startswith("cite.") and "to" in dest and 0 <= dest["page"] < len(document):
                by_page.setdefault(dest["page"], []).append((key, *dest["to"]))
    except (RuntimeError, ValueError, KeyError, TypeError, AttributeError, IndexError):
        return {}
    result = {}
    for page_id, destinations in by_page.items():
        page = document[page_id]
        starts = [
            (x, y, m[1])
            for x, y, _, _, word, *_ in page.get_text("words")
            if (m := re.match(r"^\[(\d{1,3})\]", word))
        ]
        for key, x, bottom in destinations:
            y = page.rect.height - bottom
            hits = [(sy - y, num) for sx, sy, num in starts if -3 <= sx - x <= 35 and -1 <= sy - y <= 18]
            if hits:
                result[key] = min(hits)[1]
    return result if len(result) == len(set(result.values())) else {}


def read_blocks(pdf):
    page_groups: list[tuple[int, float, list[dict]]] = []
    margin_pages: dict[str, set[int]] = {}
    # with 会在读取结束后自动关闭 PDF。
    with pymupdf.open(pdf) as document:
        total_pages = document.page_count
        numbers = _numbered_destinations(document)
        for page in document:
            page_no = page.number + 1
            page_w = float(page.rect.width or 612.0)
            page_h = float(page.rect.height or 792.0)
            page_data = page.get_text("dict", flags=pymupdf.TEXTFLAGS_TEXT)
            page_items: list[dict] = []

            for block in page_data["blocks"]:
                if block.get("type", 0) != 0:
                    continue
                b_bbox = block.get("bbox") or (0.0, 0.0, 0.0, 0.0)
                col_buckets: dict[
                    int, tuple[list[str], list[dict], list[float], list[float], list[float], list[float]]
                ] = {}

                for line in block.get("lines", []):
                    # 只保留接近水平、从左向右排版的行，排除页面边缘的竖排水印。
                    if line["dir"][0] <= 0.9:
                        continue
                    # Some PDFs put every word separator in its own span.
                    spans = [s for s in line.get("spans", []) if s.get("text")]
                    if not spans:
                        continue
                    # 拆分 PyMuPDF 在双栏同基线对齐时误合并到同一行的左右栏 spans
                    span_groups: list[list[dict]] = [[spans[0]]]
                    for sp in spans[1:]:
                        prev_sp = span_groups[-1][-1]
                        prev_x1 = float((prev_sp.get("bbox") or (0, 0, 0, 0))[2])
                        cur_x0 = float((sp.get("bbox") or (0, 0, 0, 0))[0])
                        if cur_x0 >= page_w * 0.44 and prev_x1 <= page_w * 0.52 and (cur_x0 - prev_x1) > 16.0:
                            span_groups.append([sp])
                        else:
                            span_groups[-1].append(sp)

                    for grp_idx, grp in enumerate(span_groups):
                        parts = []
                        for span in grp:
                            value = span["text"]
                            if (
                                parts
                                and span.get("flags", 0) & 1
                                and re.fullmatch(r"\d{1,3}(?:[,–-]\d{1,3})*", value.strip())
                                and re.search(r"(?:[.,;。；，]|[a-zA-Z]{4,})$", parts[-1].rstrip())
                            ):
                                value = "[" + value.strip() + "]"
                            parts.append(value)
                        line_txt = "".join(parts)
                        gx0 = min(float((s.get("bbox") or b_bbox)[0]) for s in grp)
                        gy0 = min(float((s.get("bbox") or b_bbox)[1]) for s in grp)
                        gx1 = max(float((s.get("bbox") or b_bbox)[2]) for s in grp)
                        gy1 = max(float((s.get("bbox") or b_bbox)[3]) for s in grp)
                        bucket_key = (
                            2 if (len(span_groups) > 1 and grp_idx > 0) or gx0 >= page_w * 0.47 else 1
                        )
                        entry = col_buckets.setdefault(bucket_key, ([], [], [], [], [], []))
                        entry[0].append(line_txt)
                        entry[1].extend(grp)
                        entry[2].append(gx0)
                        entry[3].append(gy0)
                        entry[4].append(gx1)
                        entry[5].append(gy1)

                for _bkey, (lines_txt, b_spans, xs0, ys0, xs1, ys1) in col_buckets.items():
                    if not b_spans:
                        continue
                    cleaned = clean_text("\n".join(lines_txt))
                    if not cleaned:
                        continue
                    bx0, by0, bx1, by1 = min(xs0), min(ys0), max(xs1), max(ys1)
                    in_margin = (
                        total_pages >= 3
                        and len(cleaned) <= 210
                        and (by1 <= page_h * 0.115 or by0 >= page_h * 0.885)
                    )
                    if in_margin:
                        sig = _margin_signature(cleaned)
                        if sig:
                            margin_pages.setdefault(sig, set()).add(page_no)
                    font_name = str(b_spans[0].get("font") or "")
                    is_bold = bool(b_spans[0]["flags"] & pymupdf.TEXT_FONT_BOLD) or bool(
                        _BOLD_FONT_RE.search(font_name)
                    )
                    page_items.append(
                        {
                            "page": page_no,
                            "text": cleaned,
                            "size": max(float(s["size"]) for s in b_spans),
                            "bold": is_bold,
                            "in_margin": in_margin,
                            "x0": bx0,
                            "y0": by0,
                            "x1": bx1,
                            "y1": by1,
                        }
                    )
            # Some PDFs number their bibliography but link author-year citations to it.
            try:
                links = [
                    link for link in page.get_links() if str(link.get("nameddest", "")).startswith("cite.")
                ]
            except (RuntimeError, ValueError, KeyError):
                links = []
            if links:
                for link in links:
                    key = link["nameddest"]
                    if key not in numbers or "from" not in link:
                        continue
                    rect = link["from"]
                    x, y = (rect.x0 + rect.x1) / 2, (rect.y0 + rect.y1) / 2
                    for item in page_items:
                        if item["x0"] - 1 <= x <= item["x1"] + 1 and item["y0"] - 1 <= y <= item["y1"] + 1:
                            item.setdefault("links", set()).add(numbers[key])
            page_groups.append((page_no, page_w, page_items))

    repeated_margins = {sig for sig, pages in margin_pages.items() if len(pages) >= 2}
    blocks = []
    for _page_no, page_w, page_items in page_groups:
        kept: list[dict] = []
        for item in page_items:
            txt = item["text"]
            if (
                item["in_margin"]
                and not re.fullmatch(r"\[\d{1,3}\]", txt)
                and (
                    _margin_signature(txt) in repeated_margins
                    or _MARGIN_COUNTER_RE.match(txt)
                    or _MASTHEAD_RE.match(txt)
                )
            ):
                continue
            kept.append(item)

        right_cols = [b for b in kept if page_w * 0.45 <= b["x0"] <= page_w * 0.75]
        left_cols = [b for b in kept if b["x0"] < page_w * 0.35]
        is_two_col = len(right_cols) >= 2 and len(left_cols) >= 2

        if is_two_col:
            for b in kept:
                has_right_peer = any(
                    r is not b and not (r["y1"] < b["y0"] - 4.0 or r["y0"] > b["y1"] + 4.0)
                    for r in right_cols
                )
                if not has_right_peer and b["x0"] < page_w * 0.35 and b["x1"] > page_w * 0.72:
                    b["col"] = 0
                elif b["x0"] >= page_w * 0.45:
                    b["col"] = 2
                else:
                    b["col"] = 1

            spanning = sorted([b for b in kept if b["col"] == 0], key=lambda row: row["y0"])
            band_tops = [-1.0] + [sp["y1"] for sp in spanning]
            band_bots = [sp["y0"] for sp in spanning] + [1e9]
            ordered_page: list[dict] = []
            for idx_b in range(len(band_tops)):
                ylo, yhi = band_tops[idx_b], band_bots[idx_b]
                l_band = sorted(
                    [b for b in kept if b["col"] == 1 and ylo <= (b["y0"] + b["y1"]) * 0.5 < yhi],
                    key=lambda row: (row["y0"], row["x0"]),
                )
                r_band = sorted(
                    [b for b in kept if b["col"] == 2 and ylo <= (b["y0"] + b["y1"]) * 0.5 < yhi],
                    key=lambda row: (row["y0"], row["x0"]),
                )
                ordered_page.extend(l_band)
                ordered_page.extend(r_band)
                if idx_b < len(spanning):
                    ordered_page.append(spanning[idx_b])
        else:
            ordered_page = sorted(kept, key=lambda row: (row["y0"], row["x0"]))

        for item in ordered_page:
            blocks.append(
                {
                    "page": item["page"],
                    "text": item["text"],
                    "size": item["size"],
                    "bold": item["bold"],
                    "links": item.get("links", set()),
                }
            )
    if not blocks:
        raise ValueError(f"{pdf} 没有可提取的文字，请先进行 OCR。")
    return blocks


def _is_body_heading(text: str, block: dict, body_size: float, current_section: str) -> bool:
    known_heading = re.fullmatch(
        r"(?i)(?:abstract|introduction|background|related work|preliminaries|methods?|materials and methods|"
        r"methodology|experiments?|evaluation|results|results and discussion|discussion|conclusions?|"
        r"limitations|acknowledg?ments?|摘要|引言|相关工作|方法|实验|结果|讨论|结论|致谢)",
        text,
    )
    if known_heading:
        return True
    if len(text) < 3 or len(text) > 85 or text.endswith((".", "。", ",", ";", ":", "：", "=", "+", "-")):
        return False
    if "|" in text or _REF_NOISE_BLOCK_RE.match(text):
        return False
    letters = re.findall(r"[A-Za-z\u4e00-\u9fff]", text)
    digits = re.findall(r"\d", text)
    if len(letters) < 3 or len(digits) > len(letters):
        return False
    numbered = re.match(r"^(?:\d+(?:\.\d+){0,2}\.?|[IVX]+\.)\s+[A-Z\u4e00-\u9fff]", text)
    if numbered and block["size"] >= body_size - 0.5:
        return True
    # 双栏排序可能把首页右侧作者排到引言中间。首页只接受已知标题或编号标题。
    if block["page"] == 1:
        return False
    return bool(block["bold"] and block["size"] >= body_size - 0.15 and len(text) <= 68)


# 第四步：从一篇论文中提取标题、正文段落、参考文献。
def read_paper(pdf, label):
    blocks = read_blocks(pdf)

    # 常见论文把标题放在第一页，用较大的字。先找最大字号，再拼上相邻的标题行。
    # 这是根据排版做的推测。遇到有封面的期刊，调试时可以先打印 title 核对。
    front = [block for block in blocks if block["page"] == 1 and len(block["text"]) >= 4]
    if len(front) <= 5 and re.search(
        r"personal use of this material is permitted", " ".join(b["text"] for b in front), re.I
    ):
        second = [b for b in blocks if b["page"] == 2 and len(b["text"]) >= 4]
        if second and max(b["size"] for b in second) > max(b["size"] for b in front):
            blocks = [b for b in blocks if b["page"] != 1]
            front = second
    title = ""
    title_block_ids: set[int] = set()
    if front:
        largest = max(block["size"] for block in front)
        for block in front:
            if not title and block["size"] != largest:
                continue
            if block["size"] < largest - 0.5:
                break
            if title.endswith("-") and block["text"].isupper():
                title = title[:-1] + block["text"]
            else:
                title += " " + block["text"]
            title_block_ids.add(id(block))

    long_sizes = sorted(b["size"] for b in blocks if len(b["text"]) >= 60)
    body_size = long_sizes[len(long_sizes) // 2] if long_sizes else 10.0

    paragraphs = []
    references = []
    section = "Unknown"  # 在找到第一个章节标题前，暂时无法确定章节。
    in_references = False
    ref_font_sizes: list[float] = []
    ref_heading = re.compile(
        r"(?i)^(?:(?:\d+(?:\.\d+)*|[IVXLCDM]+)[.)]?\s+)?"
        r"(?:references(?:\s+and\s+notes)?|bibliography|literature\s+cited|works\s+cited|参\s*考\s*文\s*献)$"
    )
    ref_inline = re.compile(
        r"(?i)^(?:(?:\d+(?:\.\d+)*|[IVXLCDM]+)[.)]?\s+)?"
        r"(?:references|bibliography|参\s*考\s*文\s*献)\s+(?=\[\d+\]|1[.)]\s)"
    )
    for block in blocks:
        if id(block) in title_block_ids and len(blocks) > 2:
            continue
        text = block["text"]
        # 读到 References 后，把后面的文本单独存起来，用来找另一篇论文的标题。
        if ref_heading.fullmatch(text):
            in_references = True
            continue
        if not in_references and (inline := ref_inline.match(text)):
            in_references = True
            tail = text[inline.end() :].strip()
            if tail and not _REF_NOISE_BLOCK_RE.match(tail) and not _MASTHEAD_RE.match(tail):
                references.append(tail)
                ref_font_sizes.append(block["size"])
            continue
        if in_references:
            ref_base = sum(ref_font_sizes[:8]) / len(ref_font_sizes[:8]) if ref_font_sizes else block["size"]
            is_appendix_title = len(text) <= 95 and (
                (
                    _POST_REF_HEADING_RE.match(text)
                    and (block["bold"] or block["size"] >= ref_base + 0.6 or not text.endswith("."))
                )
                or (
                    "," not in text
                    and not text.endswith(".")
                    and _LETTER_APPENDIX_RE.match(text)
                    and (block["bold"] or block["size"] >= ref_base + 0.8)
                )
            )
            if is_appendix_title:
                in_references = False
            else:
                if (
                    text
                    and text != str(block["page"])
                    and not _REF_NOISE_BLOCK_RE.match(text)
                    and not _MASTHEAD_RE.match(text)
                ):
                    references.append(text)
                    if len(ref_font_sizes) < 12:
                        ref_font_sizes.append(block["size"])
                continue

        if _is_body_heading(text, block, body_size, section):
            section = text
            continue

        # 保留短句、公式和图注，只跳过空块、独立页码及孤立单字符排版残片。
        if not text or text == str(block["page"]):
            continue
        if len(text) == 1 and not text.isalnum():
            continue

        # 自动缝合双栏跨栏或跨页时在句子中途被硬切断的同一自然段
        if (
            paragraphs
            and paragraphs[-1]["section"] == section
            and len(paragraphs[-1]["text"]) >= 45
            and not paragraphs[-1]["text"].endswith((".", "!", "?", "。", "！", "？", ":", "：", ";"))
            and text[0].islower()
            and len(text) >= 20
        ):
            paragraphs[-1]["links"].update(block.get("links", set()))
            prev_t = paragraphs[-1]["text"]
            if prev_t.endswith("-") and not prev_t.endswith("--"):
                paragraphs[-1]["text"] = prev_t[:-1] + text
            else:
                paragraphs[-1]["text"] = prev_t + " " + text
            continue

        # 例如 B:p3:31 表示第二个输入文件、第 3 页、全文第 31 个保留段落。
        paragraphs.append(
            {
                "id": f"{label}:p{block['page']}:{len(paragraphs) + 1}",
                "text": text,
                "section": section,
                "links": set(block.get("links", set())),
            }
        )

    linked = set().union(*(p["links"] for p in paragraphs))
    # A numbered reference list need not imply numeric inline citations.
    author_year = len(linked) >= 4 and sum(
        bool(re.search(r"\b(?:19|20)\d{2}[a-z]?\b", p["text"])) for p in paragraphs if p["links"]
    ) > 2 * sum(bool(re.search(r"\[\d", p["text"])) for p in paragraphs if p["links"])
    for p in paragraphs:
        present = p.pop("links")
        if author_year:
            p["linked_citations"] = sorted(present)
        elif linked and "[" in p["text"]:
            excluded = (set(re.findall(r"\d+", p["text"])) & linked) - present
            if excluded:
                p["unlinked_numbers"] = sorted(excluded)
    geometric_refs = extract_reference_entries(pdf)
    return matching_key(title), paragraphs, split_numbered_references(geometric_refs or references)


def split_numbered_references(references):
    """A PDF text block can contain multiple numbered entries. Keep the right number with each title."""
    return [
        part.strip()
        for block in references
        for part in re.split(r"(?<=\s)(?=\[\d{1,3}\]\s+[A-ZÀ-ÖØ-Þ])", block)
        if part.strip()
    ]


# 第五步：查论文 B 的参考文献，看看论文 A 是哪一条。反过来也适用。
def year_list_pattern(year):
    """Permit earlier years within the same author group, e.g. Lee et al., 2021, 2023."""
    return r"(?:(?:19|20)\d{2}[a-z]?\s*,\s*){0,8}" + year


def find_citation_marker(references, target_title):
    if not target_title:
        return None
    # 短题名要匹配独立的题名字段，避免 Memory Networks 命中 End-to-End Memory Networks。
    references = split_numbered_references(references)
    short_title = len(target_title.split()) <= 4
    numbered = sum(bool(re.match(r"^\[\d+\]", row)) for row in references) >= 2
    pattern = r"[\W_]+".join(re.escape(w) for w in target_title.split())
    boundary = rf"(?:^|[.!?。]\s+|\]\s+|[“\x22]){pattern}(?=\s*[.!?。”,\x22]|$)"
    for index in range(len(references)):
        # 同一篇文献的题名可能被切成数块，故一次拼接最多 4 块。
        # 若去掉当前块仍然能找到标题，说明还没走到标题所在块，继续往后找。
        parts = [references[index]]
        for continuation in references[index + 1 : index + 4]:
            if re.match(r"^\s*(?:\[\d+\]|\d{1,3}[.)]\s)", continuation):
                break
            parts.append(continuation)
        if numbered and not re.match(r"^\[\d+\]", references[index]):
            continue
        window = " ".join(parts)
        following = "" if numbered else " ".join(parts[1:])
        if short_title:
            matched = re.search(boundary, window, re.I) and not re.search(boundary, following, re.I)
        else:
            title = f" {target_title} "
            matched = title in f" {matching_key(window)} " and title not in f" {matching_key(following)} "
        if not matched:
            continue

        # 找到了标题，再往前找最多 3 块，尝试补齐作者和编号。
        # 例如 BERT 的参考文献把 Vaswani 的作者列表分成了两个文本块。
        start = index
        while start > 0 and index - start < 3:
            if re.match(r"^\s*(?:\[\d+\]|\d{1,3}[.)])\s*", references[start]):
                break
            previous = references[start - 1]
            if (
                re.search(r"\b(?:19|20)\d{2}[a-z]?\b", previous)
                and re.search(r"\b(?:19|20)\d{2}[a-z]?\b", references[start])
                and not re.match(r"^\s*\[\d+\]", previous)
            ):
                break
            if previous.endswith(".") and not re.match(r"^(?:19|20)\d{2}", references[start]):
                break
            start -= 1
        entry = " ".join(references[start : index + 1])

        # 第一种格式用编号，如 [4] Smith ... 或 4. Smith ...。返回字符串 "4"。
        number = re.match(r"^(?:\[(\d+)\]|(\d{1,3})[.)])\s*", entry)
        if number:
            return number.group(1) or number.group(2), bool(number.group(1))

        # 第二种格式用作者和年份。先截取第一位作者，再取姓氏和年份。
        first_author = re.split(r"[,;&]|\s+and\s+|\s+et al\b|\s+\(?\d{4}", entry, maxsplit=1)[0]
        names = [word for word in matching_key(first_author).split() if len(word) > 1]
        year = re.search(r"\b((?:19|20)\d{2}[a-z]?)\b(?!\.\d{4,5})", entry)
        # An isolated year is not an author name.
        if year and year.start() == 0:
            continue
        if names and year:
            years = {year[1]}
            # Identical works can appear twice as e.g. 2019a and 2019b.
            if year[1][-1].isalpha():
                for other in references:
                    if target_title in matching_key(other) and names[-1] in matching_key(other[:90]).split():
                        years.update(re.findall(rf"\b{year[1][:4]}[a-z]\b", other))
            year_pattern = year_list_pattern("(?:" + "|".join(sorted(years)) + ")")
            if entry.split(". ", 1)[0].count(",") >= 2:
                return re.compile(rf"\b{re.escape(names[-1])}\s+et\s+al\.?[,\s(]*{year_pattern}\b", re.I)
            # 姓氏和年份之间允许出现 et al.、逗号、括号等短文本。
            # 这样 Vaswani et al. (2017) 和 (Vaswani et al., 2017) 都能匹配。
            return re.compile(
                rf"\b{re.escape(names[-1])}\b[^.;\d]{{0,45}}(?:\.\s*)?[^.;\d]{{0,15}}\b{year_pattern}\b",
                re.I,
            )
    return None


# 第六步：判断某个正文段落有没有引用目标论文。
def mentions_paper(text, marker, paragraph=None):
    if isinstance(marker, re.Pattern):
        return bool(marker.search(text))

    # 数字引用有时会一起出现。例如目标编号为 4，[1, 4] 和 [3–5] 都应命中。
    # 参考条目为 [2] 时，只匹配方括号，避免把公式编号 (2) 误当作引用。
    number, square_only = marker
    if square_only and paragraph and "linked_citations" in paragraph:
        return number in paragraph["linked_citations"]
    # Some author lists encode institutional superscripts as [1],[2].
    if paragraph and re.search(
        r"\b(?:contributions?|affiliations?|authors?)\b|作者贡献", paragraph.get("section", ""), re.I
    ):
        if re.search(r"(?:^|,\s+)(?:[A-Z][\w’.-]*\s+){1,4}[A-Z][a-z’.-]+(?:\d+,?)?\[\d+\]", text):
            return False
    if square_only and paragraph and number in paragraph.get("unlinked_numbers", ()):
        return False
    brackets = r"\[([\d,\s–—-]+)\]" if square_only else r"[\[(]([\d,\s–—-]+)[\])]"
    for group in re.findall(brackets, text):
        # Nonpositive endpoints and repeated dimensions are mathematical notation.
        values = re.findall(r"\d+", group)
        if "0" in values or len(set(values)) < len(values):
            continue
        for first, last in re.findall(r"(\d+)(?:\s*[-–—]\s*(\d+))?", group):
            # 单独的 [4] 没有范围终点，把起点和终点都视为 4。
            if int(first) <= int(number) <= int(last or first):
                return True
    return False


# 第七步：A 固定为被引论文，B 固定为引用方。段落 ID 在全文和引用列表里完全相同。
def Evidence(A, B):
    title_a, A_full, _ = read_paper(A, "A")
    _, B_full, references_b = read_paper(B, "B")
    marker = find_citation_marker(references_b, title_a)
    B_citations = []
    if marker is not None:
        for paragraph in B_full:
            if mentions_paper(paragraph["text"], marker, paragraph):
                B_citations.append(paragraph)
    # 没有命中时仍返回两份全文，方便检查标题和引用格式。
    return A_full, B_full, B_citations
