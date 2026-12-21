# CiteLineage 源码导读与排错手册

对应 `main` 的 `bc6a497`，项目版本 0.2.0。以下行号指这次检查的版本。源码链接相对于本文件，命令均在仓库根目录用 PowerShell 执行。

想先跑通一次，读第 1、2 节。找漏引和错引，读第 3、4 节。查下载、精选和模型，读第 5、6 节。查界面状态与配置，读第 7、8 节。第 9 节列出已复现的问题，第 10 节给出回归方法。

## 1. 从一条边理解整个程序

设论文 A 提出一种方法，论文 B 在 Methods 写了 “We use the baseline [3].”，B 文末第 3 条是 A。程序需要依次回答三个不同的问题。

| 问题 | 程序查什么 | 你在界面看到什么 |
| --- | --- | --- |
| B 的参考文献里有没有 A？ | 在线题录关系，或从 B 文末解析出的条目 | 候选边 A → B，未定位时是虚线 |
| B 在哪里提到了 A？ | 把条目映射为编号或作者年份，再扫描 B 正文 | 实线，右侧可切换命中的段落 |
| B 具体借用了什么？ | 比较 A、B 的原文，核对引句和归因 | 沿用、改动、对比、背景，或证据不足 |

**箭头按知识来源画，A 是被引方，B 是引用方。** 从 B 向上游找参考文献时，沿着箭头反向查找。程序能展示已经入库的下游论文，在线扩展目前只查上游。图上的位置也不代表发布时间或相关程度。

```mermaid
flowchart TD
    P["本地 PDF"] --> T["fulltext.read_paper 拆正文与参考文献"]
    Q["关键词或 DOI"] --> S["lookup + AcademicProvider"]
    S --> R["Record 题录"]
    R --> L["Library 共享文献库"]
    T --> L
    L --> X["选 B 查参考文献"]
    X --> F["ref_extractor 解析、对齐和排序"]
    F --> D["PaperDownloader 尝试取得 PDF、正文或摘要"]
    D --> L
    L --> E["Edge 保存 A → B 和 B 中的命中位置"]
    E --> G["Window.rebuild 与 CitationMap 显示当前视图"]
    E --> C["双方有正文且已命中，用户发起分析"]
    C --> V["Reader → Compare → Verify → 必要时补查一次"]
    V --> L
```

这是一套在同一 Python 进程中执行的固定流程。PySide6 管界面，PyMuPDF 读文件，正则和版面规则找引用，外部题录服务补数据，DeepSeek 做可选的语义判断。主程序不需要另起 Web 后端。当前以 JSON 保存数据。[开题书](../proposal.md)中的 SQLite、双向在线扩展和盲测目标属于设计计划。[检索交接](search.md)主要讲基础接口，实际桌面流程还包含自动下载、精选和缓存。

## 2. 如何运行与观察

### 环境

[pyproject.toml](../pyproject.toml) 声明 Python ≥ 3.10，README 推荐 3.12。核心依赖 PyMuPDF ≥ 1.24.3，桌面额外需要 PySide6-Essentials ≥ 6.8，开发工具有 Ruff 和 build。源码放在 `src/` 下，使用可编辑安装后，改 Python 文件并重启即可看到变化。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[desktop,dev]"
.\.venv\Scripts\python.exe -m citelineage.desktop
```

如果当前 Python 已能导入 `pymupdf` 和 `PySide6`，也可在当前终端用下面的办法直接运行。下文的 `python` 都指装好依赖的解释器。

```powershell
$env:PYTHONPATH = "src"
python -m citelineage.desktop
```

### 第一次使用，建议分三次验证

1. **只看题录。** 运行 `python examples/search_demo.py`。在右侧「参考文献」点「在线查找」，勾选早期论文。应出现虚线，无法分析。此示例用临时库和 [DemoProvider](../examples/search_demo.py)，这条操作路径不联网。关闭后示例库消失。
2. **只看 PDF 匹配。** 正常启动桌面程序，按 Ctrl+O 导入两篇可复制文字、引用关系已知的论文。单击边切换引文，双击节点聚焦。若使用 Ctrl+N 从本地 PDF 建图，注意默认勾选查参考文献。想隔离网络影响时取消勾选。Ctrl+K 搜索当前可见范围的标题、作者等，先回到「全部文献」并清除筛选再判断是否丢失。
3. **再试在线和模型。** 顶部「在线检索」查题名、DOI 等，手动勾选入库。选中 B 后右侧「在线查找」会走更长的自动流程。选中有正文依据的边才可做单条分析。并排阅读左侧为 A、右侧为 B。对公式、表格和图注，切回 PDF 原页核实。

### 不用自己的 PDF，观察虚线如何变成实线

下面的实验复用 [test_search.py](../tests/test_search.py) 的造样本函数，只在临时目录生成两份单页 PDF 和一个文献库，不调用模型或网络。

```powershell
$env:PYTHONPATH = "src"
@'
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
sys.path.insert(0, "tests")
from test_search import A, B, pdf
from citelineage.desktop.library import Library

with TemporaryDirectory() as tmp:
    d = Path(tmp)
    pa = pdf(d / "A.pdf", A.title, ["Methods", "We introduce a baseline."])
    pb = pdf(d / "B.pdf", B.title, [
        "Methods", "We use the baseline [3].",
        "References", f"[3] Li. {A.title}. 2022."
    ])
    lib = Library(d)
    b, = lib.add_records([B])
    a, = lib.add_records([A], "references", b)
    for path in (None, pb, pa):
        if path:
            lib.import_pdfs([path])
        lib.load()
        edge, = lib.edges
        assert (edge.source, edge.target) == (a, b)
        print(path.name if path else "records", len(edge.items),
              lib.papers[a].has_fulltext, lib.papers[b].has_fulltext)
    print(edge.items[0])
'@ | python -B -
```

输出的三列依次是命中段落数、A 有无正文、B 有无正文。

```text
records 0 False False
B.pdf 1 False True
A.pdf 1 True True
```

第二步最关键。B 的正文已经足以证明这里出现了引用标记，所以能画实线。读者还无法从 A 验证 B 用了什么，分析按钮仍受限制。第三步补齐 A 后才满足分析前提。

## 3. 核心数据和持久化

先读 [desktop/library.py](../src/citelineage/desktop/library.py)。遇到异常，先判断是题录、正文、关系、证据还是视图发生变化。

| 对象 | 重要字段 | 谁使用它 |
| --- | --- | --- |
| [Record](../src/citelineage/search.py) | `title, external_id, author, year`，四个字符串 | 搜索接口的最小数据。库内 PDF 转成查询种子时外部 ID 可空 |
| [WorkMeta](../src/citelineage/academic.py) | Record、各种数据库 ID、摘要、开放链接、参考文献 ID | 跨来源解析与下载，细节不会全写入 Paper |
| [ParsedReference](../src/citelineage/ref_extractor.py) | 文末原条目、编号、作者年份、命中位置、分数、可读性 | 从 B 的参考文献筛选 A。内部的 `index` 是解析序号，`number` 才可能是原文编号 |
| Paper | `id, external_id, digest, path, paragraphs, references, reference_pool` 等 | 共享库的节点。正文、文末原始条目、未上图候选分别保存 |
| Edge | `source, target, items` | 两端是本地 Paper.id。items 中每一项对应 B 的一个命中段落 |
| 地图记录 | `id, name, seed, papers, positions, selection` | 指向共享库的一组本地 ID，另存布局和选择状态 |

例如上面的虚构样本，定位后的一项近似如下。

```json
{
  "paragraph": {
    "id": "B:p1:1",
    "section": "Methods",
    "text": "We use the baseline [3].",
    "citation_marker": "3"
  },
  "claims": [],
  "reason": ""
}
```

正文 ID 中的 `p1` 是 PDF 第 1 页，末尾的 1 是全文保留段落的顺序号。跨页合并的段落保留起始位置。在线正文也可能用 `p1` 占位。初次 PDF 入库统一按 B 解析，当前边分析时再给副本分配 A/B，所以别用库内前缀推断引用方向。

### 去重、绑定和连边

| Library 方法 | 它实际做的事 | 调试要点 |
| --- | --- | --- |
| `load / save` | 读写 papers 与 edges，加载时检查重复节点、无效端点和自环 | 库加载失败先保留原 JSON，检查端点能否在 papers 找到 |
| `add_records` | 先匹配外部 ID。没有命中时尝试唯一同题名、年份不冲突且未绑定的节点。新 ID 取外部 ID 的摘要 | search 模式不按相似度造边。references 模式产生 A → seed 的待核对边 |
| `import_pdfs` | 算整个文件的 SHA-256。相同文件已有正文时只更新路径。新文件尝试按规范化题名补给唯一无 digest 的节点 | 同一论文的不同版本可能有不同摘要。这个方向的合并没有同样的年份检查。重复导入同一文件可能不会重新解析 |
| `attach_pdf` | 把下载的文件绑定到指定 ID。若内容已在另一节点上，则合并、重定向边、去自环和重复边 | 返回的 ID 可能变了。收藏、最近浏览、地图成员和选择都要跟着变 |
| `refresh_pdf_content` | 从仍存在的原路径重读正文和文末条目，先更新内存 | 不会同时重算所有已有引文和分析 |
| `apply_extracted_references` | 精选结果入库，按外部 ID 或题名排除已连接候选，剩余写回 B.reference_pool | 留意 `replace_previous=True` 对共享库的影响，见第 9 节 |
| `attach_online_paragraphs` | 只在尚无正文时补在线内容 | 可能只得到摘要 |
| `_commit → _connect → save` | 临时切换到新集合，检查涉及导入论文的有向对，查标记和正文，失败则恢复旧集合 | `_connect` 跳过已有实线，能新增实线或升级虚线。仅导入两份 PDF 时，若定位失败，可能完全没有边 |

区分三种空值。没有边表示库里尚无该关系。边上 `items=[]` 表示候选。已有 item 但 `claims=[]` 表示有引文、尚无通过核验的论断，结合 `reason` 判断是否尝试过分析。若多条论断只通过一部分，claims 和 reason 可同时非空。

### 文件存在哪里

[launch](../src/citelineage/desktop/app.py#L1477) 使用 Qt 的 AppLocalDataLocation，Windows 通常是 `%LOCALAPPDATA%\CiteLineage`。用 `workspace.lock` 防止两个主窗口同时使用日常库。

| 文件或目录 | 内容 |
| --- | --- |
| `library.json` | 节点、提取原文、路径、文末参考文献、候选缓存、边和已分析结果 |
| `desktop.json` | 收藏、最近浏览、地图成员、位置、选中项等偏好 |
| `Downloads/` | 自动下载的文件。Ctrl+O 导入的本地 PDF 仍放在原路径 |
| `Memory/` | 模型对 A 的阅读笔记，按内容生成缓存文件名 |
| `.env` | 可能在工作目录或应用数据目录，也可能单独指定，详见第 8 节 |

复测前关闭程序，复制保存两个 JSON 以及需要保留的 PDF。只备份地图文件无法恢复原文。详见 [save_json](../src/citelineage/pdf_reader.py#L31)，单次写文件用同目录临时文件替换，批量下载和挂接会有多次写入。中途失败时应比较窗口状态和重启后读回的状态。

## 4. PDF 如何变成可以追溯的引文

[fulltext.py](../src/citelineage/fulltext.py) 中的处理依赖 PDF 文本层、坐标、字体和文献格式。用扫描件排错前先确认能否选中文字，仓库没有 OCR 流程。

| 代码块 | 原理 | 错误会怎样传下去 |
| --- | --- | --- |
| 11–92，`clean_text / matching_key` 等 | NFKC 规范化、合并部分断行连字符、压缩空白。匹配键转小写并取词 | 原文与匹配键用途不同，断行合并也可能误合真正的复合词 |
| 93–447，`extract_reference_entries` | 单独分析文末排版。拆开同一基线上的双栏，排除图表噪声，按栏排序，找 References 到附录的范围，按方括号、数字点号或悬挂缩进分条 | 漏掉开头几条、两条粘连、附录混入时先看这里 |
| 448–631，`read_blocks / _is_body_heading` | 从页面取文字块及字号、位置、粗体等，处理跨栏、边缘水印和重复页眉页脚，识别章节 | 章节判错会影响方法段权重、阅读器和正文判断 |
| 632–745，`read_paper` | 首页大字号推测标题，长块字号中位数估计正文字号，区分正文和文末，合并部分跨栏断句，分配段落 ID | 返回标题匹配键、段落列表、参考文献列表。几何提取只要非空就优先使用，普通文本块作为空结果时的后备 |
| 749–797，`find_citation_marker` | 已知 A 标题，从当前位置起拼接最多 4 块文本找题名，向前回看最多 3 块找作者或编号。短于 4 个词的题名要求更严格的边界 | 返回如 `("3", True)`、作者年份正则或 None。标题误识别、缩写和缺题名都会漏 |
| 801–814，`mentions_paper` | 匹配作者年份或数字组与区间。`[1, 4]`、`[3–5]` 都可命中 4。方括号型条目拒绝公式样式 `(4)` | 同一段出现多次仍通常只算一个命中段落 |
| 818 起，`Evidence` | 固定 B 引 A，输出 A 全文、B 全文和 B 的命中段落 | 包导出名为 `extract_fulltext`，无需密钥 |

### 实验：同一条参考文献，两种入口

直接导入时已经知道 A 的题名，程序可以在 B 的参考文献里定向查找。点击「在线查找」时，需要先把整份参考文献列表还原为一组独立记录，才能决定哪些 A 值得查。这两条路径的规则不同。

```powershell
$env:PYTHONPATH = "src"
@'
from citelineage.fulltext import matching_key, find_citation_marker, mentions_paper
from citelineage.ref_extractor import parse_paper_references
title = "An Example Method for Testing"
for n in (1, 3):
    refs = [f"[{n}] Li. {title}. 2022."]
    text = f"We use the baseline [{n}]."
    body = [{"id": "B:p1:1", "section": "Methods", "text": text}]
    marker = find_citation_marker(refs, matching_key(title))
    parsed = parse_paper_references(refs, body)
    print(n, marker, bool(marker and mentions_paper(text, marker)),
          [(r.number, r.marker_label, len(r.items)) for r in parsed])
'@ | python -B -
```

再用自己的 PDF 调试时，在 Python 中读下面这些中间值。定位到第一个异常值，往往就能确定要改的函数。

```python
from citelineage.fulltext import read_paper, find_citation_marker, mentions_paper
from citelineage.ref_extractor import parse_paper_references

key_a, a, _ = read_paper("A.pdf", "A")
key_b, b, refs = read_paper("B.pdf", "B")
print(key_a, key_b, len(a), len(b), len(refs))
print(refs[:2], refs[-2:])
marker = find_citation_marker(refs, key_a)
print(marker)
if marker:
    print([(p["id"], p["section"]) for p in b if mentions_paper(p["text"], marker)])
for r in parse_paper_references(refs, b):
    print(r.index, r.number, r.title, r.sections, len(r.items), round(r.heuristic_score, 2))
```

## 5. 关键词检索、参考文献精选与全文下载

### 5.1 从按钮确定执行路径

[Window.discover](../src/citelineage/desktop/app.py#L914) 是分流点。

- **顶部在线检索**经过 `lookup(provider, "search", query)`、[choose_records](../src/citelineage/desktop/discovery.py)、`add_records`。用户可取消。加了节点后仍可能因本地已有 B 正文而自动匹配出边。
- **右侧参考文献 → 在线查找**只要 B 有文末条目，或者设置了下载器，就进入 `extract_paper_references`。正式程序默认带下载器，所以通常走自动流程。若两项都没有且 provider 可用，才走普通 references 勾选框。离线示例特意使用后一种情形。
- **右侧在线下载全文**直接走 [download_paper](../src/citelineage/desktop/app.py#L1228) → `download` → `attach_pdf`，要求拿到有效 PDF。精选和缓存「+ 上图」使用的 `fetch_readable_fulltext` 还会尝试在线正文和摘要。两个按钮出现不同结果有具体原因。

### 5.2 题录服务

| 文件和代码块 | 职责 |
| --- | --- |
| [search.py](../src/citelineage/search.py) | `SearchProvider` 是两个同步方法的协议，提供 `search` 和 `references` 即可。`lookup` 验证输入，默认取 20，允许 1–100，先截断再按 external_id 去重和排除自己。重复多时返回数会小于 limit |
| [provider.py](../src/citelineage/provider.py) | 工厂创建 AcademicProvider，启动时读配置，请求在实际检索时发生。自定义提供方能接普通检索，默认下载器的创建还检查具体类型 |
| [academic.py](../src/citelineage/academic.py) 36–199 | WorkMeta、倒排摘要恢复、ID 解析、作者格式和 HTTP 传输。生成规范外部 ID 的优先级为 DOI、arXiv、OpenAlex、PMID、PMCID、S2 |
| 200–479 | 统一请求、超时和错误转换，解析 OpenAlex、Semantic Scholar 和 arXiv Atom |
| 480–727 | 查询单篇、关键词、批量参考文献、Crossref 书目匹配、Europe PMC XML 正文。PMC 段落可给桌面阅读和分析使用 |
| 728–859 | 优先按标识符定位种子，必要时题名精确匹配，结合年份和作者排除歧义 |
| 860–938 | 标识符查询走专门分支。普通关键词依次试 OpenAlex、S2、arXiv，首个非空结果即返回。查参考文献优先 OpenAlex ID 列表，再尝试 S2 |

因此「为什么某个库里搜得到，这里搜不到」要先看查询被识别成了哪种 ID、哪个后端先返回、是否触发截断和去重。直接对接新来源时，参考 [tests/test_part1.py](../tests/test_part1.py) 注入模拟 transport。

### 5.3 从 B 文末到默认 15 个候选

[app.py 956–1179](../src/citelineage/desktop/app.py#L956) 负责调度，[ref_extractor.py](../src/citelineage/ref_extractor.py) 负责处理每一条文献。

1. **准备种子。** 先从 B 的本地路径刷新。若没有 references 且有下载器，尝试下载主论文。捕获 DownloadError 时直接查最多 80 条在线参考文献，取返回顺序前 15 个，其余缓存。这条后备路径没有下面的正文重要性排序。若取得了 PDF 却无法解析条目，可能直接提示解析失败。
2. **拆条与提取字段。** `_preclean_blocks → _split_reference_entries → _parse_single_entry` 清理噪声，识别数字或作者年份，取标题、作者、年份及标识符。配置了模型密钥时，`_calibrate_entries_with_llm` 按每批最多 18 条校准，最多 3 批并发。空响应或调用失败的批次可回退本地规则。要留意模型返回部分条目时是否漏项。
3. **找 B 正文并打分。** `_attach_body_mentions` 把每次命中写成 item。方法段权重 5.0，实验 3.5，相关工作 1.6，普通段 1.15。摘要或概要只加 0.2 就跳过本次后续加分。集中引用加 2.1，其他加 0.25，沿用等提示词加 2.6。出现过非浅层命中时再加 `1.5 × ln(1 + 命中段数)`，另有标识符或可读性加分。这里的「沿用」只是一条排序线索。
4. **跨库对齐。** `resolve_single_reference` 先试 arXiv、DOI，再按题名查 OpenAlex、arXiv、S2，最后试 Crossref 书目匹配。这里的题名可以按词集合重合率近似匹配，已知年份差超过两年时拒绝该题名候选。未匹配的记录可用原条目摘要生成 `ref:` ID。外部 ID 变化可能导致同一论文出现多个节点。
5. **筛可读性。** `resolve_references_batch` 默认最多 6 路并发。`skim_and_filter_accessible_references` 允许 PDF 候选、开放标志或足够长的在线摘要进入候选。全都不可读时，窗口会再按本地记录排一次。可读数量、实际下载数和可分析数应分别看。
6. **精选。** `select_significant_references` 先按有无 PDF 候选，再按分数、命中数、原序号排序。所以低分但有 PDF 的论文可能排在高分摘要之前。超过 Top-K 且有密钥时，把规则排序前 80 个候选的部分摘要、引用片段等交给模型重排，选不满用规则补，调用失败可静默回退。
7. **取内容和上图。** 最多 4 路并发取内容。捕获到 DownloadError 时可降入缓存，再尝试后续候选。成功返回的摘要也占名额。写入精选边和剩余候选后，再逐篇挂 PDF 或在线段落。点击 [缓存引用库的「+ 上图」](../src/citelineage/desktop/app.py#L1181) 会从缓存重建 ParsedReference，再用当前 B 正文重新找命中。

### 5.4 下载器的三层判断

[downloader.py](../src/citelineage/downloader.py) 的 `has_pdf_candidate` 只看元数据是否提示有渠道。`resolve_candidates` 生成并去重下载链接，按 arXiv、开放渠道、出版商及 DOI 分组。开放渠道含 S2、Europe PMC、OpenAlex、Unpaywall，组内顺序取决于发现链接的先后。出版商分支按 DOI 前缀决定。

`download` 逐个尝试，跳过认证失败、网络错误和非 PDF 响应。要求载荷在 64 字节到 80 MiB 之间，开头 1024 字节内能找到 PDF 头，PyMuPDF 能打开且至少一页。验证后按题名片段与文件摘要命名写入。这个检查不能证明下载的是目标论文，也不能保证有文字层。

`fetch_readable_fulltext` 再试提取 PDF 正文、Europe PMC XML 正文、长度至少 40 字符的摘要。预期返回路径、段落、参考文献和来源。当前无 PMCID 分支存在错误，见第 9 节。

## 6. 从引文到可核对的结论

### 桌面端的一次分析

1. [app.py 1301–1431](../src/citelineage/desktop/app.py#L1301) 检查边有 items 且双方 `has_fulltext`。后者根据段落是否非空且章节名不在摘要名单判断，所以既可能接受少量正文，也可能受错误章节名影响。批量模式按 B 找所有就绪的入边，优先跑整条边还没有任何 claims 的论文。若所有就绪边都有 claims，则变为全部重跑。某条边只完成了一部分位置时，也可能被算为已有结论。
2. [desktop/analysis.py](../src/citelineage/desktop/analysis.py) 的 `_paragraphs` 为本次副本重标 A/B，检查重复 ID。`_locate` 要求 B 中能按原文本唯一定位，重复时再比对 ID 后缀。失败时先查旧 item 和当前正文是否一致。
3. [pdf_reader.Reader](../src/citelineage/pdf_reader.py) 把 A 全部提取段落交给模型，请它写最多 15 条有段落 ID 的笔记。缓存键覆盖模型名与通读消息，后者含提示词和 A 段落。命中缓存时检查笔记和 ID，跳过重新通读。比较请求仍携带 A 原文。
4. [pdf_compare.Compare](../src/citelineage/pdf_compare.py) 每次比较给出 A、笔记、目标段 ID 和 B 的上下各一段。桌面端每批最多 4 个位置，并补充题名和引用标记。模型需按目标逐项给出关系、陈述、双方原句及 ID。桌面还检查 `basis` 依据、`attribution` 明确陈述或结合原文推断、`limit` 局限。目标重复、遗漏或多出都会报错。
5. [pdf_verify.Verify](../src/citelineage/pdf_verify.py) 先本地检查关系类别、非空陈述、段落 ID 和逐字连续子串，要求包含当前 B 目标段和至少一段 A。再将合格候选和对应原段交给模型复核，只保留返回编号对应的论断。逐字一致以提取文本为准，本地检查没有强制引句包含引用标记。某句真实存在也可能提到同段另一篇论文。
6. 若 `reason` 非空，包括只有部分论断通过，就对这些位置扩大到 B 已提取全文，再查一次。首轮完全没有结论或补查完全通过时才替换。最后按原位置排序，补上证据章节并保存。模型可能同时参与生成和复核，科研使用前要回看双方原文。

[client.py](../src/citelineage/client.py) 封装 JSON 请求，默认模型名 `deepseek-flash`，temperature 为 0，默认输出上限 8192 tokens，超时参数 180 秒。这里列的是代码默认值。参考文献校准、排序和 XML 入口有自己的上限。一次点击可产生多次模型请求。例如单个批次、无缓存、首轮就通过，一般有通读、比较、复核三次。没有合格候选时会跳过该轮语义复核。

### 另外三个程序入口

[包导出](../src/citelineage/__init__.py) 有两个底层同名的 Evidence，排查时注意使用了哪个。

| 入口 | 目的与结果 |
| --- | --- |
| `extract_fulltext("A.pdf", "B.pdf")` | 定向检查 B 引 A，返回两篇段落和 B 命中列表，不写盘 |
| `Evidence("A.pdf", "B.pdf")` 或安装后的 `evidence A.pdf B.pdf` | [pdf_evidence.py](../src/citelineage/pdf_evidence.py) 尝试两个方向。用引文中的英文词和支持段词汇交集除以支持段词数平方根，方法类章节再加 0.8。每个命中方向取最多 4 段支持材料，按 ID 去重。适合预览 |
| `analyze_pdfs("A.pdf", "B.pdf", output_dir="trial")` | [pipeline.Main](../src/citelineage/pipeline.py) 定向分析。写 `trial/Results/B_cites_A/evidence.json`。无引文返回 no_citation，有引文但无环境密钥且未注入 api 返回 preview。执行模型后另存 first_pass.json、card.json 和 trial/Memory/ 下的缓存。completed 表示流程结束，具体结论看 items。复用同名目录时要防止把上次留下的卡片误当本次输出 |

脚本流程直接调用 Compare 和 Verify，没有桌面端每批 4 处及额外归因字段的封装。脚本输出不会自动同步到桌面库。

另有独立的 JATS XML 命令行，运行下面的离线样本即可看懂它的结构。

```powershell
python -m citelineage --citing tests/fixtures/citing.xml --cited tests/fixtures/cited.xml --evidence-only
```

[__main__.py](../src/citelineage/__main__.py) 解析参数。这里 `--citing` 是 B，`--cited` 是 A。[evidence.py](../src/citelineage/evidence.py) 读取 JATS，先按 DOI、PMC、PMID 等对齐文末条目，再考虑无标识符冲突的唯一题名，借正文 xref 的 rid 直接找引用。首轮最多取 4 个命中段和双方各 3 个支持段，扩大后为 10 和各 6。样例应返回 `evidence_only`、目标 `rA`，其中 `citing:1` 是直接命中，其余候选不一定直接引用 A。

移除 `--evidence-only` 需要进程密钥。[compare.py](../src/citelineage/compare.py) 最多尝试两轮，检查引句、目标段和方法类结论的被引方证据，再做语义复核。XML 采用英文关系枚举、passage_id 和 supported / partial / insufficient_evidence 等状态，不能直接用作桌面 Edge。

## 7. 界面、线程与地图

下表可当断点索引。界面代码集中在 [desktop/](../src/citelineage/desktop/)。

| 文件或行号 | 负责的操作 | 从哪里跟踪 |
| --- | --- | --- |
| [__main__.py](../src/citelineage/desktop/__main__.py)、[app.py](../src/citelineage/desktop/app.py) 1477 起 | 创建 QApplication、样式、目录和锁，加载库，创建检索提供方，显示主窗口 | `launch → Window.__init__` |
| app.py 52–361 | 清理失效地图记录、读取偏好、初始化窗口和快捷键、连接 Inspector 信号 | 点按钮无响应先看 184–198 的信号绑定，以及按钮是否被禁用 |
| [new_map.py](../src/citelineage/desktop/new_map.py)、app.py 362–541 | 新建地图的库内、文件、在线三种选择，在线查询另有线程。返回 NewMapChoice 后创建地图、选核心节点和可选邻居 | `apply_new_map_choice → create_saved_map`。删除地图只移除视图 |
| app.py 542–913 | 消息、偏好、范围、筛选、聚焦、收藏、最近、列表及右侧详情 | `rebuild` 从库取子集，再筛端点。`render_list` 读取 graph.papers。右侧论文邻居取自整个 library.edges，数量可能与图上不同 |
| app.py 914–1300 | 检索、参考文献精选、缓存上图、下载、拖放与导入 | 在各入口的 `work` 和 `complete` 两端看 ID 和数据数量 |
| app.py 1301–1474 | 单条、批量分析，通用任务启动与关闭保护 | `Task.run` 在 QThread 中执行 work，进度信号更新提示，finished 触发 finish 和 complete。异常转为消息。一次只允许一个主任务 |
| [graph.py](../src/citelineage/desktop/graph.py) 50–147、148–516 | 汇总关系标签、裁切标题、选中心、排坐标 | 常规布局优先聚焦节点、地图种子、预设中心，再按度数等选中心。按无向邻接广度优先分层，安排扇区、避让标签，再应用保存坐标。引用方向保留在边上 |
| graph.py 517–末尾 | 缩放、平移、命中检测、拖动与绘制 | 点偏查 `pick / _build_node_visual`，重叠查 `_estimate_footprint` 和旧坐标，箭头与虚实查 `draw_link`，标题查 `draw_paper` |
| [inspector.py](../src/citelineage/desktop/inspector.py) | 右侧详情、引用切换、证据卡、按钮和引用库 | `show_edge / show_pending / render_claim / show_paper / _render_reference_pool`。已有某种关系时图标签可能隐藏部分失败信息，逐处看 reason |
| [reading.py](../src/citelineage/desktop/reading.py) | 原页渲染、缩放、文本搜索和并排对证 | `_PageView` 渲染文件，`_PaperPane.populate` 用段落 ID 后缀、quote 和 Qt UTF-16 偏移定位。搜索与证据会切换提取文本，原文件移走后可能只剩文本 |
| [settings.py](../src/citelineage/desktop/settings.py)、[style.py](../src/citelineage/desktop/style.py) | 账户输入、保存与公共样式 | 改配置字段还要看 config.py。字体、颜色、图标和公共按钮看 style.py，自绘地图另看 graph.py |

后台任务有两类失败点。工作函数抛异常时检查 `task.error`。工作函数已返回而窗口提示失败时，检查 `task.result` 和完成回调。长任务还应测试运行中切换地图，比较发起任务和完成回调时的 active_map。

## 8. 配置到底从哪里来

可从齿轮菜单「检索与账户设置 (.env)…」保存，或在根目录没有 .env 时复制模板。密钥是本地明文，不要把文件或带密钥的日志提交到仓库。纯本地导入、引文定位和查看已有结果不要求账号。

```powershell
if (-not (Test-Path -LiteralPath .env)) {
    Copy-Item -LiteralPath .env.example -Destination .env
}
```

| 字段 | 当前源码里的用途 |
| --- | --- |
| `CITELINEAGE_EMAIL` | 请求标识、OpenAlex 等联系参数和 Unpaywall 查询 |
| `OPENALEX_API_KEY`、`S2_API_KEY` | 对应学术检索请求的认证参数 |
| `ELSEVIER_API_KEY`、`ELSEVIER_INSTTOKEN` | Elsevier 下载分支，机构令牌配合 API Key 使用 |
| `WILEY_TDM_TOKEN` | Wiley TDM 下载分支 |
| `NCBI_API_KEY`、`SPRINGER_API_KEY` | 设置界面和 AccountConfig 收录了这两个字段。当前源码中未发现请求端使用它们，Springer 分支构造直链 |
| `CITELINEAGE_HTTP_PROXY` | 检索和下载用的 HTTP/HTTPS 代理，例如 `http://127.0.0.1:7890`。client.py 使用单独的 urlopen，并未显式读取该字段 |
| `DEEPSEEK_API_KEY` | 可用于参考文献校准、排序和关系分析。未配置时可以做本地解析，在线检索仍可能访问外部题录服务 |
| `CITELINEAGE_ENV_FILE` | 进程环境变量，指定桌面配置文件位置。建议用绝对路径。不会改变文献库位置 |

[config.py 99–250](../src/citelineage/config.py#L99) 将“写到哪里”和“从哪里读”分开处理。

- **写入位置**按显式路径、含 .env 或 pyproject.toml 的当前工作目录、应用数据目录选择。程序看的是启动时工作目录。把快捷方式的起始目录换掉可能改变结果。
- **合并文件**依次读取应用目录、当前目录、指定路径的 .env，相同路径只读第一次，后读的文件覆盖同名项。指定路径不能隔离其他文件的未覆盖字段。
- **进程变量**在启动检索服务时，非空环境变量优先。桌面设置保存后重建服务使用 `prefer_file=True`，桌面取模型密钥也优先文件，此时文件中的空值也能覆盖进程变量。遇到“保存后有效，重启又变了”检查是否存在同名系统变量。
- **模型密钥保存**单条分析对话框预填后本次使用，不主动保存新输入。参考文献解析弹窗输入非空密钥会写 .env，批量分析弹窗确认非空密钥也会写 .env。已有密钥时，精选流程可能直接调用模型。基础检索的 AccountConfig 不含模型密钥。
- **独立脚本**默认从 `os.environ` 读模型密钥。只在桌面 .env 填写不能保证 `analyze_pdfs` 和 XML 命令行能读到。若只想在本地看命中，用 extract_fulltext 或 XML 的 --evidence-only。

使用真实论文前注意，参考文献校准会提交文末条目，排序可能提交题名、开头、候选摘要和引用片段。关系分析会提交 A 的提取全文、B 的引用上下文，必要时提交 B 的提取全文。发送前确认论文使用权限和模型预算。

## 9. 本次离线复现的四个现象

以下在临时数据上验证，网络失败和空列表用模拟结果注入。业务代码未修改。前两项是确定的程序异常，后两项需要结合希望保留的数据和要支持的格式决定修复策略。

### 9.1 下载失败后，连已有摘要也没显示

- 条件为 `download` 抛 DownloadError、无可用 PMCID，传入超过 40 字符的 overview_fallback。实际出现 `UnboundLocalError`，变量名为 `pmc_paragraphs`。
- [downloader.py 384–395](../src/citelineage/downloader.py#L384) 只在有 PMCID 时给变量赋值，随后无条件检查它。精选的工作函数只捕获 DownloadError，这种异常会越过单篇失败处理。
- 建议先初始化空列表。回归应验证有摘要时得到仅摘要、没有摘要时得到 DownloadError、有 PMC 正文时仍优先正文。再验证同批下一篇仍能处理。

### 9.2 主论文下不到，参考文献为空时出现英文报错

- 在临时窗口载入只有题录的 B，让下载器抛 DownloadError，provider.references 返回空列表，调用 `Window.discover("references", seed)` 并等待后台完成。
- [app.py 1001](../src/citelineage/desktop/app.py#L1001) 返回 5 项，[1148](../src/citelineage/desktop/app.py#L1148) 解包 6 项。实际弹窗为 `not enough values to unpack (expected 6, got 5)`，本应到达 1163 行的空结果提示。
- 最小修复是让空分支返回 `(cur_seed, [], 0, 0, 0, True)`。长期可用具名结果类型。回归同时检查 worker 清空、按钮恢复、库内无新增节点，下一次检索能启动。

### 9.3 重新精选后，旧的在线正文可能从共享库消失

- 临时库给 B 加入一条 A → B，为 A 附上 Methods 在线正文，确认 `has_fulltext=True`。无本地文件摘要、无已通过的 claims、无其他边。用另一个候选 C 调用 `apply_extracted_references(..., replace_previous=True)` 后重新 load，A 的本地 ID 已从 papers 消失。
- [library.py 的 replace_previous 分支](../src/citelineage/desktop/library.py#L342) 判断旧来源能否删除时看 digest、claims 和是否再次入选。去边后不再参与其他边的来源会被移出共享库。这一步未检查在线正文、其他地图成员或收藏状态。此实验验证了库记录消失，未验证每种界面组合。
- 优先明确“从这次精选移除”和“从共享库删除”的产品语义。建议默认只调整精选成员，保留已有在线正文和用户收藏。补充跨地图、已分析、已有本地文件和被其他边引用的对照组。真实库复测前先备份。

### 9.4 同一条数字引用，在两个入口结果不同

第 4 节实验得到如下输出。

```text
1 ('1', True) True [('1', '1', 1)]
3 ('3', True) True [('', 'Li, 2022', 0)]
```

当文末只剩一条 `[3]`，已知题名的定向匹配能找到它。[ref_extractor.py 240–308](../src/citelineage/ref_extractor.py#L240) 对孤立数字只接受从 1 开始，于是走作者年份分支，正文只有数字时无法命中。此现象也可能出现在前几条被版面解析漏掉的样本上。后续 `_connect` 仍有机会找回边，但此前的精选分数已受影响。放宽规则前应加图注、公式、页码等负例，统计误报。

## 10. 以后怎么把“用起来不对”变成可复现的测试

| 症状 | 按顺序检查 | 优先补测试的位置 |
| --- | --- | --- |
| 查不到或重复入库 | 查询识别出的 ID → 后端结果 → lookup 去重 → 本地 ID 和 digest | [test_search.py](../tests/test_search.py)、[test_part1.py](../tests/test_part1.py) |
| 引文漏掉、编号错、Top 15 不合理 | 文末原条目数 → 分条后记录数 → number 与命中段 → 可读候选 → 排序 → 实际取回内容 | [test_ref_pipeline.py](../tests/test_ref_pipeline.py) |
| 图消失、节点重叠、切图串数据 | library.json → desktop.json 的地图成员 → filter / focus → graph.papers → 保存坐标 | [test_frontend.py](../tests/test_frontend.py) |
| 有实线却不能分析、原文定位错 | A/B.has_fulltext → item 原文 → 最新正文 ID 与文本 → 阅读器高亮范围 | [test_desktop.py](../tests/test_desktop.py) |
| 模型输出空、错误归因 | 目标是否完整 → quote 是否连续 → A 和 B 证据 → supported → 补查后的 reason | [test_analysis.py](../tests/test_analysis.py) |
| XML 样例结果不符 | 标识符冲突 → rid → 命中段和支持段 → 复核 | [test_comparison.py](../tests/test_comparison.py) |

### 回归命令

用独立的 PowerShell 窗口运行，offscreen 会让同一终端后续启动的 Qt 窗口不可见。关闭这个终端或还原环境变量后再手动试用。

```powershell
$env:PYTHONPATH = "src"
$env:QT_QPA_PLATFORM = "offscreen"
$env:PYTHONUTF8 = "1"
python -B -m unittest discover -s tests -v
python -B -m unittest discover -s tests -p "test_ref_pipeline.py" -v
```

[持续集成](../.github/workflows/test.yml) 还覆盖 Linux 核心检查、Windows 桌面测试。开发环境可运行 `ruff check src tests examples`、`ruff format --check src tests examples` 和 `python -m build --wheel`。本次在 Windows、Python 3.13.9、PySide6 6.9.2 的离屏环境运行了原有 43 个测试，全部通过。没有验证真实第三方账户、网络服务或付费模型的归因质量。

### 推荐的实测记录

每次保留一个最小样本，写下入口、操作顺序、旧库还是新库、是否有密钥、预期、实际、重启是否仍出现。对于漏引再加上 B 的参考文献序号、所在页和正文标记。使用脱敏片段或合成文档，别提交个人库和凭证。

先验证提取，再验证检索和归因。例如人工确认 B 有 40 条文献，代码只解析出 28 条，先查版面与分条。若已解析 40 条，只有 8 条能读，再查元数据和下载。若 15 条已上图但只有 4 条能分析，分别统计只有摘要、缺 B 引文和缺正文的数量。这样能避免靠改提示词去解决上游漏引。

性能优化也应先计时。可分别记录 PDF 解析次数、各来源请求数和耗时、每次保存库的大小和次数、布局耗时、模型调用次数和用量。代码中值得量测的是 `_connect` 遍历论文对、下载后再次解析同一份 PDF、逐篇挂接反复保存整库、以及图布局避让。它们是候选瓶颈，尚无真实大库基准数据。
