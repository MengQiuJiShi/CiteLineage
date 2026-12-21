"""文献检索的公开接口。实现者只接触题录，不需要导入 Qt、读取 PDF 或调用分析模型。"""

from collections.abc import Iterable
from dataclasses import dataclass
from itertools import islice
from typing import Literal, Protocol

Mode = Literal["search", "references", "citations"]


@dataclass(frozen=True)
class Record:
    """返回值须有稳定的带来源前缀的 ID。本地 PDF 作为查询种子时，ID 允许为空。"""

    title: str
    external_id: str = ""
    author: str = ""
    year: str = ""

    def __post_init__(self):
        for field in ("title", "external_id", "author", "year"):
            value = getattr(self, field)
            if not isinstance(value, str):
                raise TypeError(f"{field} 必须是字符串")
            object.__setattr__(self, field, " ".join(value.split()))
        if not self.title:
            raise ValueError("缺少论文题名")


class SearchProvider(Protocol):
    """同步方法，由桌面端的工作线程调用。供应商负责超时、限流与分页。"""

    def search(self, query: str, *, limit: int) -> Iterable[Record]:
        """按关键词、标题或标识符查找候选论文，不推断引用关系。"""
        ...

    def references(self, seed: Record, *, limit: int) -> Iterable[Record]:
        """返回 seed 直接引用的上游论文。"""
        ...


class SearchError(RuntimeError):
    """可展示给用户的错误。请勿在消息中包含令牌、请求 URL 或原始响应。"""


def lookup(provider: SearchProvider, mode: Mode, query: str | Record, *, limit: int = 20) -> list[Record]:
    """校验输入、限制结果数量并按来源 ID 去重。部分失败时整批丢弃，避免误写库。"""
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit 必须是 1 到 100 的整数")
    if mode == "search":
        if not isinstance(query, str) or not query.strip():
            raise ValueError("请输入检索词")
        query = query.strip()
    elif mode not in ("references", "citations") or not isinstance(query, Record):
        raise ValueError("查参考文献需要一条种子题录")
    try:
        if mode == "search":
            rows = provider.search(query, limit=limit)
        elif mode == "citations":
            rows = provider.citations(query, limit=limit)
        else:
            rows = provider.references(query, limit=limit)
        records = {}
        for hit in islice(rows, limit):
            if not isinstance(hit, Record) or not hit.external_id:
                raise SearchError("检索服务需要返回带 external_id 的 Record")
            if isinstance(query, Record) and hit.external_id == query.external_id:
                continue
            records.setdefault(hit.external_id, hit)
        return list(records.values())
    except SearchError:
        raise
    except Exception:
        # 第三方异常可能含认证参数。界面只接收安全的固定提示。
        raise SearchError("检索失败，请检查网络、检索服务配置和返回格式。") from None
