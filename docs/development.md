# 开发与测试

推荐在 Python 3.12 虚拟环境下运行。开发安装命令为 `python -m pip install -e ".[desktop,dev]"`。本页的命令假定使用该环境的 Python，工作目录为仓库根目录。

## 代码导览

| 入口 | 维护的内容 |
| --- | --- |
| [search.py](../src/citelineage/search.py)、[provider.py](../src/citelineage/provider.py)、[academic.py](../src/citelineage/academic.py) | 关键词与参考文献检索接口、多源检索实现及服务注册。见 [交接说明](search.md) |
| [config.py](../src/citelineage/config.py)、[downloader.py](../src/citelineage/downloader.py)、[desktop/settings.py](../src/citelineage/desktop/settings.py) | 本地 `.env` 凭证读写、arXiv 优先的全文 PDF 下载及桌面端账户配置弹窗 |
| [desktop/app.py](../src/citelineage/desktop/app.py)、[desktop/discovery.py](../src/citelineage/desktop/discovery.py) | 主窗口、工作线程、结果勾选与入库 |
| [desktop/library.py](../src/citelineage/desktop/library.py) | PDF 去重、题录合并、引用方向、原文匹配、本地持久化 |
| [desktop/graph.py](../src/citelineage/desktop/graph.py)、[desktop/inspector.py](../src/citelineage/desktop/inspector.py)、[desktop/reading.py](../src/citelineage/desktop/reading.py) | 绘制地图、显示逐处证据、在双方原文定位 |
| [fulltext.py](../src/citelineage/fulltext.py)、[pdf_evidence.py](../src/citelineage/pdf_evidence.py) | 共用 PDF 解析及引用标记匹配、双向候选检索 |
| [pdf_reader.py](../src/citelineage/pdf_reader.py)、[pdf_compare.py](../src/citelineage/pdf_compare.py)、[pdf_verify.py](../src/citelineage/pdf_verify.py) | 通读笔记、逐处归因、逐字核对及语义核验 |
| [client.py](../src/citelineage/client.py) | 共用 DeepSeek JSON 请求与错误处理 |
| [desktop/analysis.py](../src/citelineage/desktop/analysis.py)、[pipeline.py](../src/citelineage/pipeline.py) | 桌面端分批处理及进度回报、脚本端中间文件与证据卡 |
| [evidence.py](../src/citelineage/evidence.py)、[compare.py](../src/citelineage/compare.py) | 独立的 JATS XML 命令行入口 |

## 方向和证据

- 一条边以被引论文 A 为 `source`，引用论文 B 为 `target`。同一篇论文参与不同边时可以交换角色，分析之前按当前边重建 `A:` 和 `B:` 前缀，不修改文献库里的段落。
- `Edge.items == []` 表示尚无原文定位的候选关系。每个已定位位置包含 `paragraph`、`claims` 和 `reason`。有段落但没有通过核验的论断时，仍可查看引文。不要把引用标记本身当成方法沿用的证据。
- 先用 A 生成笔记。缓存键包含模型名称、通读提示和 A 的段落。首轮比较使用 A 和 B 的引用段落及相邻上下文。核验先检查原文和段落 ID，再由模型复核归因。仅对证据不充分的位置补查一次 B 全文。语义复核与生成可能使用同一模型，不能替代人工判断。
- 桌面端按每批至多 4 个引用位置处理，分析返回后由 [database.py](../src/citelineage/desktop/database.py) 在 SQLite 事务中更新文献库，见[迁移说明](sqlite.md)。独立脚本写入 `Results/`，不会自动同步至桌面库。文件先写入同一目录的临时文件，完成后整体替换。

## 其他命令行入口

只需要候选段落时执行 `evidence "A.pdf" "B.pdf"`。此入口在两个方向查找引用，再按词汇重合度和章节筛选支持段落。返回值是候选列表，每项含 `id`、`text`、`section`，不代表已经核验的论断。

仓库附带一对小型 XML 测试文献，无需密钥即可试运行。

```powershell
python -m citelineage --citing tests/fixtures/citing.xml --cited tests/fixtures/cited.xml --evidence-only
```

XML 参数按角色命名。`--citing` 为 B，`--cited` 为 A。移除 `--evidence-only` 时需配置环境变量 `DEEPSEEK_API_KEY`，会向模型发送选中的段落。XML 结果与 PDF 输出结构不同，不能直接导入地图。

## 开发检查

```powershell
ruff check src tests examples
ruff format --check src tests examples
python -m unittest discover -s tests -v
python -m build --wheel
```

测试使用合成 PDF、XML 样例、离线检索提供方及模拟模型响应。未安装桌面依赖时跳过 Qt 测试。GitHub Actions 运行 Linux 核心测试及 Windows 桌面测试。离线测试检查数据流与边界条件，不能证明外部服务可用或科研归因准确率达标。

新增数据源建议从最新 main 建立功能分支，并在合并请求中说明数据源、必要配置和测试方法。不要提交真实密钥、本地 PDF、缓存、用户路径或应用数据库。
