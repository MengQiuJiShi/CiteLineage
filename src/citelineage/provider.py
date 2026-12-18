"""检索模块的接入点。实现说明和可运行示例见 docs/search.md。"""

from .search import SearchProvider


def create_provider() -> SearchProvider | None:
    """返回实现两个方法的实例。默认关闭联网检索，本地搜索不受影响。"""
    # 在这里导入并返回自己的实现。请把 HTTP 请求放在方法中，避免启动时阻塞 UI。
    return None
