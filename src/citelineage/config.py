"""本地 .env 凭证与检索账户配置管理。密钥仅保存在本地，不写入文献库或代码仓库。"""

import os
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile


@dataclass(frozen=True)
class FieldSpec:
    key: str
    label: str
    placeholder: str
    secret: bool = True


ACCOUNT_FIELDS: tuple[FieldSpec, ...] = (
    FieldSpec(
        "CITELINEAGE_EMAIL",
        "联系邮箱",
        "name@university.edu.cn（用于 OpenAlex 高速池与 Unpaywall 开放全文）",
        secret=False,
    ),
    FieldSpec(
        "S2_API_KEY",
        "Semantic Scholar Key",
        "可选，提升计算机与 arXiv 文献检索限额",
    ),
    FieldSpec(
        "OPENALEX_API_KEY",
        "OpenAlex API Key",
        "可选，OpenAlex 个人账户密钥",
    ),
    FieldSpec(
        "NCBI_API_KEY",
        "NCBI / PubMed Key",
        "可选，提升 PubMed 与 PMC 生物医学接口限额",
    ),
    FieldSpec(
        "ELSEVIER_API_KEY",
        "Elsevier API Key",
        "可选，ScienceDirect 订阅期刊 PDF 全文获取密钥",
    ),
    FieldSpec(
        "ELSEVIER_INSTTOKEN",
        "Elsevier InstToken",
        "可选，ScienceDirect 机构订阅令牌",
    ),
    FieldSpec(
        "SPRINGER_API_KEY",
        "Springer API Key",
        "可选，Springer Nature 接口密钥",
    ),
    FieldSpec(
        "WILEY_TDM_TOKEN",
        "Wiley TDM Token",
        "可选，Wiley 订阅期刊全文下载令牌",
    ),
    FieldSpec(
        "CITELINEAGE_HTTP_PROXY",
        "HTTP/HTTPS 代理",
        "可选，例如 http://127.0.0.1:7890（访问 arXiv 受限时填写）",
        secret=False,
    ),
)

EXTRA_ENV_FIELDS: tuple[FieldSpec, ...] = (
    FieldSpec(
        "DEEPSEEK_API_KEY",
        "DeepSeek API Key",
        "可选，保存后点击“分析引用关系”时自动预填",
    ),
)

ALL_ENV_FIELDS: tuple[FieldSpec, ...] = ACCOUNT_FIELDS + EXTRA_ENV_FIELDS
KNOWN_ENV_KEYS: frozenset[str] = frozenset(spec.key for spec in ALL_ENV_FIELDS)


@dataclass(frozen=True)
class AccountConfig:
    """检索与全文下载服务使用的账户配置，不包含大模型分析密钥。"""

    email: str = ""
    s2_api_key: str = ""
    openalex_api_key: str = ""
    ncbi_api_key: str = ""
    elsevier_api_key: str = ""
    elsevier_insttoken: str = ""
    springer_api_key: str = ""
    wiley_tdm_token: str = ""
    http_proxy: str = ""

    def user_agent(self) -> str:
        if self.email and "@" in self.email:
            return f"CiteLineage/0.2 (mailto:{self.email})"
        return "CiteLineage/0.2 (+https://github.com/MengQiuJiShi/CiteLineage)"


def resolve_env_path(storage: Path | None = None, cwd: Path | None = None) -> Path:
    """优先使用显式指定或项目根目录下的 .env，否则保存在本地应用数据目录。"""
    override = os.environ.get("CITELINEAGE_ENV_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    workdir = Path(cwd) if cwd is not None else Path.cwd()
    if (workdir / ".env").is_file() or (workdir / "pyproject.toml").is_file():
        return workdir / ".env"
    if storage is not None:
        return Path(storage) / ".env"
    return workdir / ".env"


def _strip_quotes(raw: str) -> str:
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        inner = value[1:-1]
        if value[0] == '"':
            inner = inner.replace('\\"', '"').replace("\\\\", "\\")
        return inner.strip()
    if " #" in value:
        value = value.split(" #", 1)[0].strip()
    return value


def parse_env_file(path: Path) -> dict[str, str]:
    """解析本地 .env 文件，忽略注释与格式不完整的行。"""
    file_path = Path(path)
    if not file_path.is_file():
        return {}
    values: dict[str, str] = {}
    for raw_line in file_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export ") and "=" in line:
            line = line[7:].strip()
        key, sep, rest = line.partition("=")
        key = key.strip()
        if not sep or not key or not key.replace("_", "").isalnum():
            continue
        values[key] = _strip_quotes(rest)
    return values


def _sanitize_value(value: str) -> str:
    cleaned = "".join(ch for ch in str(value).strip() if ch >= " " and ch != "\x7f")
    if not cleaned:
        return ""
    if any(ch in cleaned for ch in (" ", "#", '"', "'", "=")):
        escaped = cleaned.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return cleaned


def save_env_file(path: Path, updates: dict[str, str]) -> Path:
    """原子更新本地 .env 文件，保留已有注释与其他自定义配置项。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    normalized = {k.strip(): str(v).strip() for k, v in updates.items() if k.strip()}
    remaining = dict(normalized)
    output_lines: list[str] = []

    if target.is_file():
        for raw_line in target.read_text(encoding="utf-8-sig").splitlines():
            stripped = raw_line.strip()
            candidate = stripped[7:].strip() if stripped.startswith("export ") else stripped
            key, sep, _ = candidate.partition("=")
            key = key.strip()
            if stripped and not stripped.startswith("#") and sep and key in remaining:
                formatted = _sanitize_value(remaining.pop(key))
                output_lines.append(f"{key}={formatted}")
            else:
                output_lines.append(raw_line)
    else:
        output_lines.append("# CiteLineage 本地账户与检索密钥配置（请勿提交到 Git）")

    for key, value in remaining.items():
        formatted = _sanitize_value(value)
        output_lines.append(f"{key}={formatted}")

    content = "\n".join(output_lines).rstrip("\n") + "\n"
    temp_path = ""
    try:
        with NamedTemporaryFile(
            "w", encoding="utf-8", dir=target.parent, delete=False, prefix=".env.", suffix=".tmp"
        ) as handle:
            temp_path = handle.name
            handle.write(content)
        os.replace(temp_path, target)
    except Exception:
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)
        raise
    return target


def load_env_values(
    env_path: Path | None = None,
    *,
    storage: Path | None = None,
    prefer_file: bool = False,
) -> dict[str, str]:
    """合并本地 .env 与环境变量。桌面端保存配置后可令 .env 优先立即生效。"""
    merged: dict[str, str] = {}
    candidates: list[Path] = []
    if storage is not None:
        candidates.append(Path(storage) / ".env")
    candidates.append(Path.cwd() / ".env")
    if env_path is not None:
        candidates.append(Path(env_path))

    seen: set[Path] = set()
    file_values: dict[str, str] = {}
    for candidate in candidates:
        resolved = candidate.resolve(strict=False)
        if resolved in seen:
            continue
        seen.add(resolved)
        file_values.update(parse_env_file(candidate))

    env_values = {key: os.environ[key].strip() for key in KNOWN_ENV_KEYS if key in os.environ}
    if prefer_file:
        merged.update(env_values)
        merged.update(file_values)
    else:
        merged.update(file_values)
        for key, val in env_values.items():
            if val:
                merged[key] = val
    return {key: merged.get(key, "").strip() for key in KNOWN_ENV_KEYS}


def load_account_config(
    env_path: Path | None = None,
    *,
    storage: Path | None = None,
    prefer_file: bool = False,
) -> AccountConfig:
    """读取检索与论文下载所需的账户凭证。"""
    values = load_env_values(env_path, storage=storage, prefer_file=prefer_file)
    return AccountConfig(
        email=values["CITELINEAGE_EMAIL"],
        s2_api_key=values["S2_API_KEY"],
        openalex_api_key=values["OPENALEX_API_KEY"],
        ncbi_api_key=values["NCBI_API_KEY"],
        elsevier_api_key=values["ELSEVIER_API_KEY"],
        elsevier_insttoken=values["ELSEVIER_INSTTOKEN"],
        springer_api_key=values["SPRINGER_API_KEY"],
        wiley_tdm_token=values["WILEY_TDM_TOKEN"],
        http_proxy=values["CITELINEAGE_HTTP_PROXY"],
    )
