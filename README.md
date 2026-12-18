# CiteLineage

An interactive literature map that traces how research methods are reused and adapted, with evidence from the original papers.

CiteLineage 是一个 Python 桌面工具，用来回答“这篇论文具体借鉴了前人工作的哪一部分，原文依据在哪里？”点击文献地图上的连线，可以逐处查看引用段落、核对两篇论文的原文，并区分背景引用、方法沿用、方法改动和结果对比。

**箭头始终从被引论文 A 指向引用论文 B。** 例如 BERT 引用了 Transformer，图中显示 Transformer → BERT。题录提供的候选关系先显示为虚线。只有在 B 的正文中定位到引文才会画成实线。实线本身不能证明方法沿用。

[检索模块交接](docs/search.md) · [开发与测试](docs/development.md) · [原始开题书](proposal.md) · [开题架构图](架构.png)

## 当前进度

| 功能 | 状态 |
| --- | --- |
| 导入本地 PDF、库内搜索、文献地图、收藏、并排阅读 | 可用，使用原生 PySide6 界面 |
| 从 B 定位引用、通读 A、逐处比较、核对引文、证据不足时补查 | 已接入。提取原文可离线运行，生成分析需要 DeepSeek API Key |
| 按关键词找论文、查当前论文的参考文献 | 已完成接口、结果选择和地图接入。真实检索服务待实现 |

当前仅向参考文献方向扩展。已入库论文之间的引用关系仍可浏览。开题材料记录最初的设计，当前版本的范围以本页为准。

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

### 没有 PDF 或 API Key 时

运行离线检索示例。示例使用虚构题录和临时文献库，关闭后不保留数据。

```powershell
.\.venv\Scripts\python.exe examples/search_demo.py
```

在右侧“参考文献”旁点“在线查找”，勾选返回的论文并加入地图。应看到一条指向初始论文的虚线。也可在顶部点“在线检索”并输入 `Example`。两个入口在示例中均不访问网络。

**负责检索的同学请先读 [接入说明](docs/search.md)**，重点是 [接口定义](src/citelineage/search.py)、[注册入口](src/citelineage/provider.py) 和 [离线示例](examples/search_demo.py)。主程序默认关闭在线入口，配置检索实现后自动启用。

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
- 启动模型分析会将 A 全文、B 的引用上下文提交给 DeepSeek。补查时可能发送 B 全文。请确认有权限提交两篇论文，并留意 API 用量。
- Windows 桌面数据默认保存在 `%LOCALAPPDATA%\CiteLineage`。其中含原文、文件路径、阅读笔记与关联记录。原 PDF 仍在导入时的位置。仓库不包含个人文献库。
- 自动匹配和模型复核均可能出错。用于科研写作前，请按引文位置回到原文确认。
