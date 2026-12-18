# 检索模块交接

本轮任务只有两个操作。第一，按关键词、题名或 DOI 返回论文题录。第二，查找指定论文直接列出的参考文献。界面、选中结果后入库、绘制箭头和原文匹配均已实现。无需实现查找后续引用、递归爬取、自动下载全文或调用大模型。

## 先运行一次

在仓库根目录完成 [开发安装](../README.md#开始使用) 后执行以下命令。

```powershell
.\.venv\Scripts\python.exe examples/search_demo.py
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_search.py" -v
```

示例里的 `DemoProvider` 是完整的离线实现。它提供两条虚构题录。点种子论文 B 详情里的“参考文献 → 在线查找”，勾选论文 A。保存后应看到 **A → B**，点击这条虚线应显示“待核对的引用”。未补齐原文前不应生成结论。

## 两个方法

接口定义在 [search.py](../src/citelineage/search.py)。实现类遵循 `SearchProvider` 的方法签名即可，无需继承。接口为进程内同步 Python 方法，桌面应用会在工作线程里调用。无需启动 HTTP 服务或监听 TCP 端口。

| 方法 | 输入 | 应返回 |
| --- | --- | --- |
| `search(query, *, limit)` | 已去除首尾空白的查询字符串 | 按相关性排序的题录，不根据相似度生成引用关系 |
| `references(seed, *, limit)` | 当前论文 B 的 `Record` | B 的参考文献列表，即每篇返回论文 A 都应被 B 直接引用 |

返回值为 `Iterable[Record]`。普通列表即可。示例中的标识符仅用于说明字段格式。

```python
from citelineage.search import Record

paper = Record(
    title="An Earlier Example Method",
    external_id="demo:method",
    author="Chen et al.",
    year="2022",
)
```

- 四个字段都用字符串。返回的每篇论文必须有非空题名和稳定的外部 ID，建议用“来源前缀 + 原始 ID”。作者和年份未知时用空字符串。
- 从本地 PDF 开始查参考文献时，输入的 `seed.external_id` 可能为空。此时先用题名查找，结合已有的作者和年份确认唯一结果。有歧义时返回可理解的错误，不要默认选择第一条。
- `limit` 默认为 20，接受 1 至 100 的整数。提供方负责分页、超时、限流与结果排序。调用方最多消费前 `limit` 条，再按外部 ID 去重并排除种子自身。
- 确实没有结果时返回空列表。网络中断、认证失败、解析失败和歧义请抛出 `SearchError("可直接展示给用户的简短原因")`。不要在错误中包含密钥或请求 URL。其他异常会被转换为通用提示。
- 查询种子只含题录字段。不要读取本地 PDF、文献库、阅读笔记或 DeepSeek 密钥。检索服务的凭证请单独从环境变量读取。

## 从示例切换到真实数据源

1. 在 `src/citelineage/` 新建数据源模块，例如 `paper_index.py`。照着 [DemoProvider](../examples/search_demo.py) 实现 `search` 和 `references`，在模块里把供应商返回的数据转换为 `Record`。新增依赖时同步更新 `pyproject.toml`。
2. 修改 [provider.py](../src/citelineage/provider.py) 中的工厂。下面假定类名为 `PaperIndex`。构造函数只负责读取配置，网络请求放在两个查询方法里。

```python
from .search import SearchProvider


def create_provider() -> SearchProvider | None:
    from .paper_index import PaperIndex
    return PaperIndex()
```

3. 启动 `python -m citelineage.desktop`。默认工厂返回 `None` 时，主程序禁用在线检索，库内搜索仍可用。返回实例后，顶部“在线检索”和论文详情中参考文献旁的“在线查找”自动启用。
4. 用模拟 HTTP 响应测试分页、空结果、超时、限流、缺失字段及同名论文。把测试加入 `tests/`，持续集成不依赖真实密钥。

## 数据怎样进入地图

```mermaid
flowchart TD
    Q[输入检索词] --> S[search]
    B[选定论文 B] --> R[references]
    S --> L[lookup 校验与去重]
    R --> L
    L --> P[用户勾选题录]
    P --> I[Library.add_records]
    I --> M[本地文献库]
    M --> E[匹配 B 的参考文献和正文]
    E -->|已定位| F[实线和引用段落]
    E -->|仅有参考文献题录| D[虚线待核对]
    F -->|双方都有全文且用户发起| A[分析与核验]
```

[桌面入口](../src/citelineage/desktop/app.py) 的 `Window.discover` 处理任务与状态提示，[选择窗口](../src/citelineage/desktop/discovery.py) 返回勾选项，[文献库](../src/citelineage/desktop/library.py) 的 `add_records` 将外部 ID 映射为本地 ID。检索实现无需创建 `Paper` 或 `Edge`。

**外部 ID 和本地 ID 不可互换。** 服务方只读写 `Record.external_id`。入库时程序按外部 ID 去重。未绑定外部 ID 的本地论文仅在规范化题名唯一匹配且年份不冲突时自动关联。后续补入 PDF 时按文件摘要或唯一匹配的待补题名关联，题名不一致时可能需要手动核对。

## 提交前验收

- 关键词结果只有题录。取消勾选窗口后文献库保持原样。
- 查 B 的参考文献返回 A。重复导入两次，图中仍只有一条 A → B。不能出现自环。
- 没有正文证据时显示虚线，分析按钮不可用。导入匹配的 B 原文后升级为实线。再补入 A 全文即可比较。
- 搜索失败后仍能使用本地库，错误提示不会显示密钥。重启后已添加的题录和方向保持不变。
- 提交前运行 [开发检查](development.md)，并在 README 中注明所选数据源、配置变量和已知限制。
