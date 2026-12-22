# CiteLineage

桌面版首次打开会自动迁移至 SQLite，保留原 JSON。在搜索框输入 `正文:attention` 可搜索已入库段落、关系论断和跨段综合结果。详见[迁移与检索说明](docs/sqlite.md)和[四篇公开论文的盲测记录与限制](docs/blind-test.md)。

An interactive literature map that traces how research methods are reused and adapted, with evidence from the original papers.

CiteLineage 是一个 Python 桌面工具，用来回答“这篇论文具体借鉴了前人工作的哪一部分，原文依据在哪里？”点击文献地图上的连线，可以逐处查看引用段落、核对两篇论文的原文，并区分背景引用、方法沿用、方法改动和结果对比。

**箭头始终从被引论文 A 指向引用论文 B。** 例如 BERT 引用了 Transformer，图中显示 Transformer → BERT。题录提供的候选关系先显示为虚线。只有在 B 的正文中定位到引文才会画成实线。实线本身不能证明方法沿用。

[检索模块交接](docs/search.md) · [开发与测试](docs/development.md) · [原始开题书](proposal.md) · [开题架构图](架构.png)

## 当前进度

| 功能 | 状态 |
| --- | --- |
| 导入本地 PDF、库内搜索、文献地图、收藏、并排阅读 | 可用，使用原生 PySide6 界面 |
| 从 B 定位引用、通读 A、逐处比较、核对引文、证据不足时补查 | 已接入。提取原文可离线运行，生成分析需要 DeepSeek API Key |
| 按关键词找论文、查当前论文的参考文献、在线下载全文 | 已接入 OpenAlex、Semantic Scholar、arXiv 与开放获取/订阅 PDF 下载，支持桌面端配置本地 `.env` |

在论文详情中可向上游查参考文献，也可通过「查下游」查询直接引用本文的论文。开题材料记录最初的设计，当前版本的范围以本页为准。

## 开始使用

建议使用 Python 3.12。工程声明最低版本为 Python 3.10，桌面端还需要当前系统有可安装的 PySide6 包。以下命令用于 Windows PowerShell，无需激活虚拟环境。

```powershell
git clone https://github.com/MengQiuJiShi/CiteLineage.git
cd CiteLineage
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[desktop,dev]"
.\.venv\Scripts\python.exe -m citelineage.desktop
```

在 macOS 或 Linux 上，将后两条命令中的 `.\.venv\Scripts\python.exe` 换成 `.venv/bin/python`。只使用 Python 分析接口时可安装 `python -m pip install -e .`。

### 用自己的论文核对一条引用

1. 首次启动默认空库。拖入两篇可复制文字的 PDF，或按 `Ctrl+O` 选择文件，导入顺序不限。按 `Ctrl+K` 搜索已入库的论文。
2. 单击连线，在右侧切换 B 中的各处引用。双击节点聚焦相邻论文。没有连线时，先检查 B 的参考文献中是否出现 A 的完整标题、正文是否有对应标记。
3. 两篇论文都有全文且已定位引文时，点击“分析引用关系”，在弹窗中输入本次使用的密钥。查看结论、判断依据与归因限制，点击“并排查看原文”核对证据。左栏为 A，右栏为 B。
4. 复杂公式、表格和双栏排版可能错序。阅读器显示提取的文本，可通过“打开 PDF”核对原始排版。扫描件需先做 OCR。未定位到引文不能证明两篇论文没有引用关系。

### 筛选、分析和追溯技术演进

有本地正文和文末参考条目时，可选择「快速查找 3 篇」或「自动获取全文」。前者不调用模型，后者先核验可下载候选的正文，再按引用内容精选至多 15 篇。配置了密钥时会询问是否使用 DeepSeek，选择“否”只做在线检索与本地筛选。自动获取可能下载较多文件，如需控制数量或恢复任务，请用「在线查找」中的「分析优先」。


升级前请关闭程序并备份整个文献库目录。桌面端会自动升级旧 JSON 和 SQLite v1，原版本无法直接打开 SQLite v2。详见[数据库与迁移说明](docs/sqlite.md)。

1. 论文详情中点「在线查找」，选择智能精选、手动选择、全部加入或分析优先。智能精选按研究相关性排序。分析优先从勾选范围中按排名递补，尽量取得指定数量的已定位正文。主论文没有正文或只有在线题录时，先补齐正文。快速查找仅用规则，不调用模型。
2. 选择一条连线或点击批量分析。标准分析逐处核验双方摘录。深度分析每批最多增加五个相关段落，再综合同一对论文的论断并复核。已有核验结果时可选择「仅综合已有证据」。综合和复核最多多发两次 DeepSeek 请求，按用量计费。没有密钥时，可查看已有证据和按用词匹配的候选原文。
3. 点「查看技术脉络与证据」逐步检查方法、局限、改动、动机、效果和证据限制。按「并排核对原文」切换两侧证据，PDF 原页仅在摘录唯一匹配时高亮。点击导出可在本地保存当前路线和摘录，分享前请检查原文内容。
4. 地图筛选器的「技术演进」按年份排列沿用与改动关系。脉络窗口最多列出 24 条上游候选路线，每条 2 至 4 步，可在地图中高亮，按 Esc 取消。共同技术名称或共同段落仅是线索，仍需逐步确认传承关系。
5. 「任务」可取消、恢复检索与批量分析，或仅重试失败项。已发出的请求可能需要等待返回。右键论文可编辑、重新匹配、关联 PDF、移出地图或从文献库删除。删除连线会阻止自动重建。重新精选只调整当前命名地图中该种子自动添加的成员。

### 没有 PDF 或 API Key 时

运行离线检索示例。示例使用虚构题录和临时文献库，关闭后不保留数据。

```powershell
.\.venv\Scripts\python.exe examples/search_demo.py
```

在右侧“参考文献”旁点“在线查找”，勾选返回的论文并加入地图。应看到一条指向初始论文的虚线。也可在顶部点“在线检索”并输入 `Example`。两个入口在示例中均不访问网络。

**负责检索的同学请先读 [接入说明](docs/search.md)**，重点是 [接口定义](src/citelineage/search.py)、[多源实现](src/citelineage/academic.py)、[全文下载](src/citelineage/downloader.py)、[注册入口](src/citelineage/provider.py) 和 [离线示例](examples/search_demo.py)。

### 在线检索、全文下载与 `.env` 账户配置

主程序默认启用多源题录检索与全文下载：

- **题录与参考文献数据源**：标识符走定向解析。OpenAlex 命中精确题名时直接返回，其余关键词查询并行补搜 Semantic Scholar 和 arXiv，按稳定标识符合并并综合来源排名；支持按关键词、论文标题、DOI、`arXiv:...`、`PMID` 检索，并查询种子论文的上游参考文献和下游引用论文。
- **全文 PDF 下载优先级**：在论文详情或待核对连线面板点击“在线下载全文”时，按 **arXiv PDF → Europe PMC → OpenAlex / Semantic Scholar / Unpaywall 开放获取直链 → 已配置的出版商全文 API（Elsevier ScienceDirect、Wiley TDM 等）/ 校园网 DOI 直链** 顺序尝试，校验真实 PDF 后自动写入本地 `Downloads/` 并绑定节点、升级实线。
- **本地 `.env` 凭证配置**：点击桌面端左下角齿轮图标 → **“检索与账户设置 (.env)…”**（或复制 [.env.example](.env.example) 为 `.env`），可按需填写：
  - `CITELINEAGE_EMAIL`：联系邮箱，用于进入 OpenAlex Polite Pool 高速池并启用 Unpaywall 开放全文查询；
  - `S2_API_KEY`、`OPENALEX_API_KEY`、`NCBI_API_KEY`：可选，提升对应学术检索接口限额；
  - `ELSEVIER_API_KEY`、`ELSEVIER_INSTTOKEN`、`SPRINGER_API_KEY`、`WILEY_TDM_TOKEN`：可选，用于机构订阅数据库的全文 API 下载；
  - `CITELINEAGE_HTTP_PROXY`：可选，访问 arXiv 或国际接口受限时配置本地 HTTP/HTTPS 代理。
- **已知限制**：既无 arXiv 预印本、又未开放获取且无可用出版商 API 权限的闭源论文无法自动下载，请通过校园网浏览器下载 PDF 后按 `Ctrl+O` 导入；上游数据库未收录参考文献列表的论文可能返回空结果。

## Python 调用

```python
from citelineage import analyze_pdfs, extract_fulltext

# 参数顺序固定，B 引用 A。提取阶段在本地完成。
a, b, mentions = extract_fulltext("A.pdf", "B.pdf")
for row in mentions:
    print(row["id"], row["section"], row["text"])

# 如果环境中已经配置 DEEPSEEK_API_KEY，以下调用可能产生费用。
result = analyze_pdfs("A.pdf", "B.pdf", output_dir=".")
print(result["status"])
```

`no_citation` 表示未定位到引用，`preview` 表示已提取原文但没有配置模型密钥，`completed` 表示核验流程结束。请逐项检查 `claims` 与 `reason`。证据不足时可能没有可接受的结论。

输出写入 `Results/<B文件名>_cites_<A文件名>/`，笔记缓存在 `Memory/`。同名文件对请使用不同的输出目录。桌面应用使用自己的文献库，详见 [开发说明](docs/development.md)。

## 数据与密钥

- 导入、查看已有结论与库内搜索均可离线完成。桌面端密钥按次输入，不写入文献库。不要把密钥写入代码或提交到 Git。
- 筛选参考文献时可以使用在线摘要和引用语境。配置 DeepSeek 后，筛选也可能调用模型。仅摘要的论文可上图和阅读，但单条和批量关系分析均要求两侧有正文，并在 B 中定位引文。
- 阅读本地 PDF 时默认显示原页，可翻页、缩放。搜索和证据定位会切到提取文本，点击「PDF 原页」可返回。在线正文按章节显示。
- 关系分析向 DeepSeek 提交 A 的全部已提取段落和 B 的引文及前后各一段，证据不足时补查 B 的全部已提取段落。模型读取文本，PDF 中的图片、公式、表格及扫描页可能未完整提取。请确认有权限提交两篇论文，并留意 API 用量。
- Windows 桌面数据默认保存在 `%LOCALAPPDATA%\CiteLineage`。其中含原文、文件路径、阅读笔记与关联记录。原 PDF 仍在导入时的位置。仓库不包含个人文献库。
- 自动匹配和模型复核均可能出错。用于科研写作前，请按引文位置回到原文确认。
