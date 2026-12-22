"""全文 PDF 下载模块。优先通过 arXiv 获取，其次尝试 PMC、开放获取直链及已配置的出版商 API。"""

from __future__ import annotations

import json
import os
import re
import threading
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from html.parser import HTMLParser
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request

import pymupdf

from .academic import (
    AcademicProvider,
    Transport,
    WorkMeta,
    default_transport,
    extract_arxiv_id,
    extract_doi,
    extract_pmcid,
    extract_pmid,
)
from .config import AccountConfig, load_account_config
from .fulltext import clean_text, matching_key, read_paper
from .search import Record, SearchError
from .tasks import check_stop

MAX_PDF_BYTES = 80 * 1024 * 1024
_MUPDF_LOCK = threading.RLock()


def _title_key(text):
    # Some providers strip accents, while the publisher PDF retains them.
    return matching_key(
        "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    )


def _isca_pdf(doi, author):
    match = re.fullmatch(r"10\.21437/interspeech\.(20\d\d)-\d+", doi, re.I)
    names = _title_key(author).split()
    if not match or not names or not re.fullmatch("[a-z]{2,40}", names[0]):
        return ""
    year = match[1]
    return f"https://www.isca-archive.org/interspeech_{year}/{names[0]}{year[2:]}_interspeech.pdf"


def _acl_pdf(doi):
    match = re.fullmatch(r"10\.18653/v1/([a-z]\d\d-\d{4}|\d{4}\.[\w.-]+\.\d+)", doi, re.I)
    if not match:
        return ""
    paper = match[1].upper() if match[1][0].isalpha() else match[1].lower()
    return f"https://aclanthology.org/{paper}.pdf"


class _Article(HTMLParser):
    """Only accept LaTeXML paragraphs from an arXiv article with matching heading."""

    def __init__(self):
        super().__init__()
        self.active = False
        self.tag = self.title = self.section = ""
        self.rows = []
        self.parts = []

    def handle_starttag(self, tag, attrs):
        classes = (dict(attrs).get("class") or "").split()
        if tag == "article" and "ltx_document" in classes:
            self.active = True
        if "ltx_bibliography" in classes:
            self.active = False
        if self.active and (tag in ("h1", "h2", "h3") or (tag == "p" and "ltx_p" in classes)):
            self.tag = tag
            self.parts = []
        if self.tag and tag == "math":
            self.parts.append(dict(attrs).get("alttext") or "")

    def handle_data(self, data):
        if self.tag:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == "article":
            self.active = False
        if tag != self.tag:
            return
        text = " ".join("".join(self.parts).split())
        self.tag = ""
        if tag == "h1":
            self.title = text
        elif tag != "p":
            self.section = text
        elif text and self.section and "abstract" not in self.section.lower():
            self.rows.append(dict(id=f"B:html:{len(self.rows) + 1}", section=self.section, text=text))

    def verified(self, title):
        if not title or _title_key(self.title) != _title_key(title):
            return []
        if len(self.rows) < 8 or len({p["section"] for p in self.rows}) < 2:
            return []
        return self.rows


class DownloadError(RuntimeError):
    """可直接展示给用户的全文下载失败原因，不含密钥或敏感请求参数。"""


@dataclass(frozen=True)
class DownloadResult:
    path: Path
    source: str


def _valid_pdf_bytes(payload: bytes) -> bytes | None:
    if not payload or len(payload) < 64 or len(payload) > MAX_PDF_BYTES:
        return None
    header_pos = payload.find(b"%PDF-", 0, 1024)
    if header_pos < 0:
        return None
    trimmed = payload[header_pos:] if header_pos > 0 else payload
    try:
        with _MUPDF_LOCK, pymupdf.open(stream=trimmed, filetype="pdf") as doc:
            if doc.page_count < 1:
                return None
    except Exception:
        return None
    return trimmed


def _matches_paper(data: bytes, record: Record) -> bool:
    """Check the first page, excluding the bibliography. Do not trust a valid PDF signature alone."""
    try:
        with _MUPDF_LOCK, pymupdf.open(stream=data, filetype="pdf") as doc:
            if doc.needs_pass:
                return False
            front = doc[0].get_text()
    except (RuntimeError, ValueError, IndexError, OSError):
        return False
    return _matches_front(front, record)


def _matches_front(front: str, record: Record) -> bool:
    if front:
        embedded = re.search(r"(?im)^\s*arxiv:\s*(\d{4}\.\d{4,5})(?:v\d+)?\s+\[", front)
        expected = extract_arxiv_id(record.external_id)
        if embedded and expected and embedded[1] != expected:
            return False
        title = _title_key(record.title)
        heading = re.split(r"(?im)^\s*(?:abstract|introduction|references|摘要)\b", front[:850], maxsplit=1)[
            0
        ]
        lead = _title_key(clean_text(heading))
        if not title or not lead:
            return False
        if f" {title} " in f" {lead} ":
            return True
        # Allow differences in PDF word breaks and hyphenation.
        compact = title.replace(" ", "")
        return len(compact) >= 14 and compact in lead.replace(" ", "")
    return False


def _safe_filename(record: Record, digest_hex: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9\u4e00-\u9fff]+", "_", record.title).strip("_")[:48] or "paper"
    prefix = f"{record.year}_" if record.year and record.year.isdigit() else ""
    identity = sha256((record.external_id or record.title).encode()).hexdigest()[:12]
    return f"{prefix}{slug}_{identity}_{digest_hex[:10]}.pdf"


class PaperDownloader:
    """按优先级解析候选 PDF 地址并校验保存本地文件。"""

    def __init__(
        self,
        config: AccountConfig | None = None,
        *,
        provider: AcademicProvider | None = None,
        env_path: Path | None = None,
        storage: Path | None = None,
        prefer_file: bool = False,
        timeout: float = 22.0,
        transport: Transport | None = None,
    ):
        self.config = config or load_account_config(env_path, storage=storage, prefer_file=prefer_file)
        self.timeout = timeout
        self._transport = transport or default_transport(self.config.http_proxy)
        self.provider = provider or AcademicProvider(
            self.config,
            timeout=min(timeout, 20.0),
            transport=self._transport,
        )

    def _fetch_json_optional(self, url: str) -> dict | None:
        request = Request(url, headers={"User-Agent": self.config.user_agent(), "Accept": "application/json"})
        try:
            status, _, raw = self._transport(request, min(self.timeout, 20.0))
        except (HTTPError, URLError, TimeoutError, OSError):
            return None
        if status >= 400 or not raw:
            return None
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _find_arxiv_by_title(self, seed: Record) -> str:
        target = matching_key(seed.title)
        if not target:
            return ""
        try:
            hits = self.provider.search_arxiv(seed.title, limit=5, title_only=True)
        except SearchError:
            return ""
        author_tokens = [
            tok
            for tok in matching_key(seed.author).split()
            if len(tok) > 1 and tok not in {"et", "al", "and"}
        ]
        for hit in hits:
            if matching_key(hit.record.title) != target or not hit.arxiv_id:
                continue
            if author_tokens:
                haystack = matching_key(hit.all_authors or hit.record.author).split()
                if haystack and not any(tok in haystack for tok in author_tokens):
                    continue
            return hit.arxiv_id
        return ""

    def _lookup_europe_pmc_pmcid(self, doi: str, pmid: str) -> str:
        query = f"EXT_ID:{pmid}" if pmid else (f'DOI:"{doi}"' if doi else "")
        if not query:
            return ""
        params = urlencode({"query": query, "format": "json", "pageSize": 1})
        data = self._fetch_json_optional(f"https://www.ebi.ac.uk/europepmc/webservices/rest/search?{params}")
        if not data:
            return ""
        result_list = data.get("resultList")
        rows = result_list.get("result") if isinstance(result_list, dict) else None
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
            return ""
        return extract_pmcid(str(rows[0].get("pmcid") or ""))

    def _lookup_unpaywall_urls(self, doi: str) -> list[str]:
        if not doi or not self.config.email or "@" not in self.config.email:
            return []
        url = f"https://api.unpaywall.org/v2/{quote(doi, safe='')}?{urlencode({'email': self.config.email})}"
        data = self._fetch_json_optional(url)
        if not data:
            return []
        urls: list[str] = []
        best = data.get("best_oa_location")
        if isinstance(best, dict):
            pdf = str(best.get("url_for_pdf") or "").strip()
            if pdf:
                urls.append(pdf)
        for loc in data.get("oa_locations") or []:
            if isinstance(loc, dict):
                pdf = str(loc.get("url_for_pdf") or "").strip()
                if pdf and pdf not in urls:
                    urls.append(pdf)
        return urls

    def resolve_candidates(
        self, seed: Record, meta: WorkMeta | None = None
    ) -> list[tuple[str, str, dict[str, str]]]:
        """按 arXiv → PMC → 开放获取 → 出版商 API / 校园网直链 的顺序生成候选下载列表。"""
        arxiv_urls: list[tuple[str, str, dict[str, str]]] = []
        oa_urls: list[tuple[str, str, dict[str, str]]] = []
        publisher_urls: list[tuple[str, str, dict[str, str]]] = []
        seen_urls: set[str] = set()

        def push(
            bucket: list[tuple[str, str, dict[str, str]]],
            source: str,
            url: str,
            headers: dict[str, str] | None = None,
        ):
            clean = url.strip()
            if not clean or not clean.startswith(("http://", "https://")):
                return
            aid = extract_arxiv_id(clean)
            if aid:
                clean = f"https://arxiv.org/pdf/{aid}.pdf"
                source = "arXiv"
                target_bucket = arxiv_urls
            else:
                target_bucket = bucket
            if clean in seen_urls:
                return
            seen_urls.add(clean)
            req_headers = {"Accept": "application/pdf, */*;q=0.8"}
            if headers:
                req_headers.update(headers)
            target_bucket.append((source, clean, req_headers))

        direct_arxiv = extract_arxiv_id(seed.external_id)
        if direct_arxiv:
            push(arxiv_urls, "arXiv", f"https://arxiv.org/pdf/{direct_arxiv}.pdf")

        if meta is None:
            try:
                meta = self.provider.resolve_work(seed)
            except SearchError:
                meta = None

        doi = (meta.doi if meta else "") or extract_doi(seed.external_id)
        arxiv_id = direct_arxiv or (meta.arxiv_id if meta else "")
        pmid = meta.pmid if meta else ""
        pmcid = (meta.pmcid if meta else "") or extract_pmcid(seed.external_id)

        if arxiv_id:
            push(arxiv_urls, "arXiv", f"https://arxiv.org/pdf/{arxiv_id}.pdf")

        if doi and not arxiv_id:
            try:
                s2_meta = self.provider.lookup_s2_single(f"DOI:{doi}")
            except SearchError:
                s2_meta = None
            if s2_meta:
                if s2_meta.arxiv_id:
                    arxiv_id = s2_meta.arxiv_id
                    push(arxiv_urls, "arXiv", f"https://arxiv.org/pdf/{arxiv_id}.pdf")
                for url in s2_meta.pdf_urls:
                    push(oa_urls, "Semantic Scholar OA", url)

        if not arxiv_id:
            matched_arxiv = self._find_arxiv_by_title(seed)
            if matched_arxiv:
                arxiv_id = matched_arxiv
                push(arxiv_urls, "arXiv", f"https://arxiv.org/pdf/{arxiv_id}.pdf")

        if not pmcid and (pmid or doi):
            pmcid = self._lookup_europe_pmc_pmcid(doi, pmid)
        if pmcid:
            push(
                oa_urls,
                "Europe PMC",
                f"https://europepmc.org/backend/ptpmcrender.fcgi?accid={pmcid}&blobtype=pdf",
            )

        if meta:
            for url in meta.pdf_urls:
                push(oa_urls, "OpenAlex OA", url)

        if doi:
            for url in self._lookup_unpaywall_urls(doi):
                push(oa_urls, "Unpaywall OA", url)

            if doi.startswith("10.1016/") and self.config.elsevier_api_key:
                els_headers = {"X-ELS-APIKey": self.config.elsevier_api_key}
                if self.config.elsevier_insttoken:
                    els_headers["X-ELS-Insttoken"] = self.config.elsevier_insttoken
                push(
                    publisher_urls,
                    "Elsevier API",
                    f"https://api.elsevier.com/content/article/doi/{quote(doi, safe='')}?httpAccept=application/pdf",
                    els_headers,
                )

            if doi.startswith(("10.1002/", "10.1111/")) and self.config.wiley_tdm_token:
                push(
                    publisher_urls,
                    "Wiley TDM",
                    f"https://api.wiley.com/onlinelibrary/tdm/v1/articles/{quote(doi, safe='')}",
                    {"Wiley-TDM-Client-Token": self.config.wiley_tdm_token},
                )

            if doi.startswith("10.1007/"):
                push(
                    publisher_urls,
                    "Springer",
                    f"https://link.springer.com/content/pdf/{quote(doi, safe='/')}.pdf",
                )
            elif doi.startswith("10.1038/"):
                suffix = doi.split("/", 1)[1]
                push(publisher_urls, "Nature", f"https://www.nature.com/articles/{quote(suffix)}.pdf")

            push(publisher_urls, "DOI 直链", f"https://doi.org/{quote(doi, safe='/')}")

        return arxiv_urls + oa_urls + publisher_urls

    def _sources(self, seed, meta):
        # Try already known links before spending time on secondary lookups.
        aid = extract_arxiv_id(seed.external_id) or (meta.arxiv_id if meta else "")
        seen = set()
        if aid:
            for suffix in ("", ".pdf"):
                url = f"https://arxiv.org/pdf/{aid}{suffix}"
                seen.add(url)
                yield "arXiv", url, {"Accept": "application/pdf"}
        doi = (meta.doi if meta else "") or extract_doi(seed.external_id)
        isca = _isca_pdf(doi, seed.author)
        if isca:
            seen.add(isca)
            yield "ISCA Archive", isca, {"Accept": "application/pdf"}
        acl = _acl_pdf(doi)
        if acl:
            seen.add(acl)
            yield "ACL Anthology", acl, {"Accept": "application/pdf"}
        if meta:
            for url in meta.pdf_urls:
                if url.startswith("https://") and url not in seen:
                    seen.add(url)
                    yield "开放获取", url, {"Accept": "application/pdf"}
        for candidate in self.resolve_candidates(seed, meta):
            if candidate[1] not in seen:
                yield candidate

    def download(
        self,
        seed: Record,
        dest_dir: Path,
        *,
        progress: Callable[[str], None] | None = None,
        meta: WorkMeta | None = None,
    ) -> DownloadResult:
        """依次尝试候选源下载并验证 PDF，成功后原子写入 dest_dir。"""
        if progress:
            progress("正在定位 arXiv 与开放获取全文链接…")
        candidates = self._sources(seed, meta)
        check_stop()
        mismatch = False
        target_dir = Path(dest_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        network_failed = False
        auth_failed = False

        pattern = _safe_filename(seed, "*")
        for cached in target_dir.glob(pattern):
            if not cached.is_file() or cached.stat().st_size > MAX_PDF_BYTES:
                continue
            data = _valid_pdf_bytes(cached.read_bytes())
            if (
                data
                and _safe_filename(seed, sha256(data).hexdigest()) == cached.name
                and _matches_paper(data, seed)
            ):
                return DownloadResult(cached, "本地缓存")
        for source, url, extra_headers in candidates:
            check_stop()
            if progress:
                progress(f"正在尝试从 {source} 下载全文 PDF…")
            headers = {"User-Agent": self.config.user_agent()}
            headers.update(extra_headers)
            request = Request(url)
            for name, value in headers.items():
                if name.lower() in {"authorization", "x-els-apikey", "x-els-insttoken"}:
                    request.add_unredirected_header(name, value)
                else:
                    request.add_header(name, value)
            try:
                status, _, payload = self._transport(request, self.timeout)
            except HTTPError as err:
                if err.code in (401, 403):
                    auth_failed = True
                continue
            except (URLError, TimeoutError, OSError):
                network_failed = True
                continue

            if status in (401, 403):
                auth_failed = True
                continue
            if status >= 400:
                continue

            pdf_bytes = _valid_pdf_bytes(payload)
            if pdf_bytes is None:
                continue

            if not _matches_paper(pdf_bytes, seed):
                mismatch = True
                continue
            digest = sha256(pdf_bytes).hexdigest()
            final_path = target_dir / _safe_filename(seed, digest)
            if final_path.is_file() and final_path.read_bytes() == pdf_bytes:
                return DownloadResult(final_path, source)

            temp_path = ""
            try:
                with NamedTemporaryFile(
                    "wb", dir=target_dir, delete=False, prefix=".pdf.", suffix=".tmp"
                ) as handle:
                    temp_path = handle.name
                    handle.write(pdf_bytes)
                os.replace(temp_path, final_path)
            except Exception:
                if temp_path and os.path.exists(temp_path):
                    os.remove(temp_path)
                raise
            return DownloadResult(final_path, source)

        if mismatch:
            raise DownloadError("候选 PDF 首页标题不符或无法核实题名与编号，已跳过，未绑定到文献库。")
        if network_failed and not auth_failed:
            raise DownloadError("连接全文服务器失败，请检查网络连接或在设置中配置 HTTP/HTTPS 代理。")
        raise DownloadError(
            "未能直接下载有效 PDF（该论文可能不在 arXiv 或受出版商访问权限限制），请通过校园网浏览器下载后手动导入。"
        )

    def has_pdf_candidate(self, meta: WorkMeta | None, seed: Record) -> bool:
        """快速判断一篇已检索到的文献是否具备可下载的全文 PDF 渠道。"""
        if extract_arxiv_id(seed.external_id) or (meta and meta.arxiv_id):
            return True
        if extract_pmcid(seed.external_id) or (meta and meta.pmcid):
            return True
        if meta and meta.pdf_urls:
            return True
        doi = (meta.doi if meta else "") or extract_doi(seed.external_id)
        if _acl_pdf(doi) or _isca_pdf(doi, seed.author):
            return True
        if doi.startswith("10.1016/") and self.config.elsevier_api_key:
            return True
        if doi.startswith(("10.1002/", "10.1111/")) and self.config.wiley_tdm_token:
            return True
        return False

    def fetch_readable_fulltext(
        self,
        seed: Record,
        dest_dir: Path,
        *,
        meta: WorkMeta | None = None,
        overview_fallback: str = "",
        progress: Callable[[str], None] | None = None,
    ) -> tuple[Path | None, list[dict], list[str], str]:
        """优先下载本地 PDF 提取全文；若出版商封锁 PDF，则回退至 Europe PMC 在线全文或在线通览内容。"""
        try:
            dl = self.download(seed, dest_dir, progress=progress, meta=meta)
            with _MUPDF_LOCK:
                _, paragraphs, refs = read_paper(dl.path, "B")
            if paragraphs:
                return dl.path, paragraphs, refs, dl.source
        except (DownloadError, ValueError, OSError):
            pass

        aid = extract_arxiv_id(seed.external_id) or (meta.arxiv_id if meta else "")
        if aid and extract_arxiv_id(aid):
            try:
                status, _, raw = self._transport(
                    Request(f"https://arxiv.org/html/{aid}"), min(self.timeout, 15)
                )
                if status == 200:
                    article = _Article()
                    article.feed(raw.decode("utf8", "replace"))
                    article.close()
                    if rows := article.verified(seed.title):
                        return None, rows, [], "arXiv HTML 正文"
            except (ValueError, OSError):
                pass
        pmcid = (meta.pmcid if meta else "") or extract_pmcid(seed.external_id)
        if not pmcid:
            doi = meta.doi if meta else extract_doi(seed.external_id)
            pmid = meta.pmid if meta else extract_pmid(seed.external_id)
            if doi or pmid:
                pmcid = self._lookup_europe_pmc_pmcid(doi, pmid)
        pmc_paragraphs = []
        if pmcid:
            pmc_paragraphs, provider_name = self.provider.fetch_pmc_text(pmcid)
            if any(p["section"] != "Abstract" for p in pmc_paragraphs):
                return None, pmc_paragraphs, [], f"{provider_name} 在线正文"

        if pmc_paragraphs:
            overview_fallback = pmc_paragraphs[0]["text"]
        abstract_text = " ".join(((meta.abstract if meta else "") or overview_fallback).split()).strip()
        if len(abstract_text) >= 40:
            online_paragraphs = [
                {
                    "id": "B:p1:1",
                    "section": "Online Abstract & Overview",
                    "text": abstract_text,
                }
            ]
            return None, online_paragraphs, [], "在线摘要阅读"

        raise DownloadError("该文献既无法直接下载 PDF，也未检索到可用的在线阅读全文。")
