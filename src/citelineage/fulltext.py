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
    text = re.sub(r"(?<=\w)-\s*\n(?=[a-z])", "", text)
    # split() 把换行和连续空格都当分隔符，再用一个空格把词连起来。
    return " ".join(text.split())


def matching_key(text):
    """生成专门用来比较的文字。原文仍保留在段落的 text 字段里。"""
    # 标题写成 Attention Is All You Need 或 ATTENTION IS ALL YOU NEED.
    # 都会得到相同的匹配结果，大小写和句号不会干扰比较。
    words = re.findall(r"\w+", text.casefold())
    return " ".join(words)


# 第三步：把 PDF 拆成文本块。文本块是排版单元，通常对应一个段落。
def read_blocks(pdf):
    blocks = []
    # with 会在读取结束后自动关闭 PDF。
    with pymupdf.open(pdf) as document:
        for page in document:
            # 按页面原有的文本顺序读取。一个块有多行，一行可能含多段不同字体的字。
            page_data = page.get_text("dict", flags=pymupdf.TEXTFLAGS_TEXT)
            for block in page_data["blocks"]:
                lines = []
                spans = []
                for line in block.get("lines", []):
                    # 只保留接近水平、从左向右排版的行，排除页面边缘的竖排水印。
                    if line["dir"][0] <= 0.9:
                        continue
                    line_text = ""
                    for span in line["spans"]:
                        line_text += span["text"]
                        if span["text"].strip():
                            spans.append(span)
                    lines.append(line_text)
                if not spans:
                    continue

                # 收集字号和粗体信息，下一步用它们识别论文标题和章节。
                # PyMuPDF 页码从 0 开始，所以存入段落 ID 前先加 1。
                blocks.append(
                    {
                        "page": page.number + 1,
                        "text": clean_text("\n".join(lines)),
                        "size": max(span["size"] for span in spans),
                        "bold": bool(spans[0]["flags"] & pymupdf.TEXT_FONT_BOLD),
                    }
                )
    if not blocks:
        raise ValueError(f"{pdf} 没有可提取的文字，请先进行 OCR。")
    return blocks


# 第四步：从一篇论文中提取标题、正文段落、参考文献。
def read_paper(pdf, label):
    blocks = read_blocks(pdf)

    # 常见论文把标题放在第一页，用较大的字。先找最大字号，再拼上相邻的标题行。
    # 这是根据排版做的推测。遇到有封面的期刊，调试时可以先打印 title 核对。
    front = [block for block in blocks if block["page"] == 1 and len(block["text"]) >= 4]
    title = ""
    if front:
        largest = max(block["size"] for block in front)
        for block in front:
            if not title and block["size"] != largest:
                continue
            if block["size"] < largest - 0.5:
                break
            title += " " + block["text"]

    paragraphs = []
    references = []
    section = "Unknown"  # 在找到第一个章节标题前，暂时无法确定章节。
    in_references = False
    for block in blocks:
        text = block["text"]
        # 读到 References 后，把后面的文本单独存起来，用来找另一篇论文的标题。
        if re.fullmatch(r"(?i)(?:\d+\.?\s+)?(?:references|bibliography|参考文献)", text):
            in_references = True
            continue
        # 论文的附录可能排在参考文献之后，恢复正文提取。
        if in_references and re.match(r"^(?:Appendix\b|附录|[A-Z]\s+[A-Z])", text) and block["bold"]:
            in_references = False
        if in_references:
            references.append(text)
            continue

        # 章节可能是独立的 Methods，也可能写成 3.2 Attention 或 II. Methods。
        known_heading = re.fullmatch(
            r"(?i)(?:abstract|introduction|background|related work|methods?|materials and methods|"
            r"methodology|results|discussion|conclusions?|摘要|引言|方法|结果|讨论|结论)",
            text,
        )
        numbered = re.match(r"^(?:\d+(?:\.\d+)*\.?|[IVX]+\.)\s+[^\W\d_]", text)
        short_heading = len(text) <= 100 and not text.endswith((".", "。"))
        if known_heading or (short_heading and (numbered or block["bold"])):
            section = text
            continue

        # 保留短句、公式和图注，避免通读时漏掉方法细节。只跳过空块和独立页码。
        if not text or text == str(block["page"]):
            continue
        # 例如 B:p3:31 表示第二个输入文件、第 3 页、全文第 31 个保留段落。
        paragraphs.append(
            {
                "id": f"{label}:p{block['page']}:{len(paragraphs) + 1}",
                "text": text,
                "section": section,
            }
        )

    return matching_key(title), paragraphs, references


# 第五步：查论文 B 的参考文献，看看论文 A 是哪一条。反过来也适用。
def find_citation_marker(references, target_title):
    if not target_title:
        return None
    # 短题名要匹配独立的题名字段，避免 Memory Networks 命中 End-to-End Memory Networks。
    short_title = len(target_title.split()) < 4
    pattern = r"[\W_]+".join(re.escape(w) for w in target_title.split())
    boundary = rf"(?:^|[.!?。]\s+|\]\s+){pattern}(?=\s*[.!?。]|$)"
    for index in range(len(references)):
        # 同一篇文献的题名可能被切成数块，故一次拼接最多 4 块。
        # 若去掉当前块仍然能找到标题，说明还没走到标题所在块，继续往后找。
        window = " ".join(references[index : index + 4])
        following = " ".join(references[index + 1 : index + 4])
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
            if re.match(r"^\s*(?:\[\d+\]|\d+[.)])\s*", references[start]):
                break
            previous = references[start - 1]
            if previous.endswith(".") and not re.match(r"^(?:19|20)\d{2}", references[start]):
                break
            start -= 1
        entry = " ".join(references[start : index + 1])

        # 第一种格式用编号，如 [4] Smith ... 或 4. Smith ...。返回字符串 "4"。
        number = re.match(r"^(?:\[(\d+)\]|(\d+)[.)])\s*", entry)
        if number:
            return number.group(1) or number.group(2), bool(number.group(1))

        # 第二种格式用作者和年份。先截取第一位作者，再取姓氏和年份。
        first_author = re.split(r"[,;&]|\s+and\s+|\s+et al\b|\s+\(?\d{4}", entry, maxsplit=1)[0]
        names = [word for word in matching_key(first_author).split() if len(word) > 1]
        year = re.search(r"\b((?:19|20)\d{2}[a-z]?)\b", entry)
        if names and year:
            # 姓氏和年份之间允许出现 et al.、逗号、括号等短文本。
            # 这样 Vaswani et al. (2017) 和 (Vaswani et al., 2017) 都能匹配。
            return re.compile(
                rf"\b{re.escape(names[-1])}\b[^.;]{{0,45}}(?:\.\s*)?[^.;]{{0,15}}\b{year[1]}\b",
                re.I,
            )
    return None


# 第六步：判断某个正文段落有没有引用目标论文。
def mentions_paper(text, marker):
    if isinstance(marker, re.Pattern):
        return bool(marker.search(text))

    # 数字引用有时会一起出现。例如目标编号为 4，[1, 4] 和 [3–5] 都应命中。
    # 参考条目为 [2] 时，只匹配方括号，避免把公式编号 (2) 误当作引用。
    number, square_only = marker
    brackets = r"\[([\d,\s–—-]+)\]" if square_only else r"[\[(]([\d,\s–—-]+)[\])]"
    for group in re.findall(brackets, text):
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
            if mentions_paper(paragraph["text"], marker):
                B_citations.append(paragraph)
    # 没有命中时仍返回两份全文，方便检查标题和引用格式。
    return A_full, B_full, B_citations
