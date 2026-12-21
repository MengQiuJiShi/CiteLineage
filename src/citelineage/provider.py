"""检索模块的接入点。实现说明和可运行示例见 docs/search.md。"""

from pathlib import Path

from .search import SearchProvider


def create_provider(
    env_path: Path | None = None,
    *,
    storage: Path | None = None,
    prefer_file: bool = False,
) -> SearchProvider | None:
    """返回配置好的多源学术检索服务实例。构造函数只读取本地配置，不发起网络请求。"""
    from .academic import AcademicProvider

    return AcademicProvider(env_path=env_path, storage=storage, prefer_file=prefer_file)
