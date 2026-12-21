"""多源学术文献题录检索与参考文献查询服务（OpenAlex / Semantic Scholar / arXiv / Europe PMC）。"""

from __future__ import annotations

import html
import json
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from http.client import HTTPException
from pathlib import Path
from threading import Lock
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from .config import AccountConfig, load_account_config
from .fulltext import matching_key
from .search import Record, SearchError
from .tasks import check_stop, submit

Transport = Callable[[Request, float], tuple[int, dict[str, str], bytes]]

_ARXIV_NEW_RE = re.compile(r"(?i)^(?:arxiv:)?(\d{4}\.\d{4,5})(?:v\d+)?(?:\.pdf)?$")
_ARXIV_OLD_RE = re.compile(r"(?i)^(?:arxiv:)?([a-z-]+(?:\.[a-z]{2})?/\d{7})(?:v\d+)?(?:\.pdf)?$")
_ARXIV_URL_RE = re.compile(
    r"(?i)arxiv\.org/(?:abs|pdf)/((?:\d{4}\.\d{4,5}|[a-z-]+(?:\.[a-z]{2})?/\d{7}))(?:v\d+)?(?:\.pdf)?(?:[?#].*)?$"
)
_ARXIV_DOI_RE = re.compile(r"(?i)^10\.48550/arxiv\.(\d{4}\.\d{4,5}|[a-z-]+(?:\.[a-z]{2})?/\d{7})(?:v\d+)?$")
_DOI_RE = re.compile(r"(?i)(?:^(?:doi:)?|https?://(?:dx\.)?doi\.org/)(10\.\d{4,9}/\S+)$")
_OPENALEX_RE = re.compile(r"(?i)^(?:(?:openalex:|https?://openalex\.org/)(W\d+)|(W\d{3,}))$")
_PMID_RE = re.compile(r"(?i)^(?:pmid:|https?://pubmed\.ncbi\.nlm\.nih\.gov/)(\d+)/?$")
_PMCID_RE = re.compile(r"(?i)^(?:pmcid:)?(PMC\d+)$")
_S2_RE = re.compile(r"(?i)^s2:([0-9a-f]{40})$")
_ATOM_NS = {"atom": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}


@dataclass
class WorkMeta:
    """统一后的论文元数据，供检索与全文下载共用。"""

    record: Record
    doi: str = ""
    arxiv_id: str = ""
    openalex_id: str = ""
    pmid: str = ""
    pmcid: str = ""
    s2_id: str = ""
    all_authors: str = ""
    abstract: str = ""
    is_oa: bool = False
    pdf_urls: list[str] = field(default_factory=list)
    referenced_openalex_ids: list[str] = field(default_factory=list)


def decode_openalex_abstract(inverted: object) -> str:
    """将 OpenAlex 的倒排摘要索引还原为完整连续的英文/中文摘要文本，供步骤 ② 在线通览。"""
    if not isinstance(inverted, dict) or not inverted:
        return ""
    tokens: list[tuple[int, str]] = []
    for word, positions in inverted.items():
        if isinstance(word, str) and isinstance(positions, list):
            for pos in positions:
                if isinstance(pos, int) and 0 <= pos <= 8000:
                    tokens.append((pos, word))
    if not tokens:
        return ""
    tokens.sort(key=lambda pair: pair[0])
    return " ".join(word for _, word in tokens).strip()


def extract_arxiv_id(value: str) -> str:
    text = value.strip()
    if not text:
        return ""
    for pattern in (_ARXIV_NEW_RE, _ARXIV_OLD_RE, _ARXIV_URL_RE):
        match = pattern.search(text) if pattern is _ARXIV_URL_RE else pattern.match(text)
        if match:
            raw = match.group(1)
            return raw.lower() if "/" in raw else raw
    doi_candidate = _clean_doi_raw(text)
    if doi_candidate:
        doi_match = _ARXIV_DOI_RE.match(doi_candidate)
        if doi_match:
            raw = doi_match.group(1)
            return raw.lower() if "/" in raw else raw
    return ""


def _clean_doi_raw(value: str) -> str:
    text = value.strip()
    match = _DOI_RE.match(text)
    if not match:
        return ""
    doi = match.group(1).rstrip(".,;]")
    if doi.endswith(")") and doi.count("(") < doi.count(")"):
        doi = doi[:-1]
    return doi.lower()


def extract_doi(value: str) -> str:
    doi = _clean_doi_raw(value)
    if not doi or _ARXIV_DOI_RE.match(doi):
        return ""
    return doi


def extract_openalex_id(value: str) -> str:
    match = _OPENALEX_RE.match(value.strip())
    if not match:
        return ""
    raw = match.group(1) or match.group(2)
    return "W" + raw[1:]


def extract_pmid(value: str) -> str:
    match = _PMID_RE.match(value.strip())
    return match.group(1) if match else ""


def extract_pmcid(value: str) -> str:
    match = _PMCID_RE.match(value.strip())
    return match.group(1).upper() if match else ""


def extract_s2_id(value: str) -> str:
    match = _S2_RE.match(value.strip())
    return match.group(1).lower() if match else ""


def canonical_external_id(
    *,
    doi: str = "",
    arxiv_id: str = "",
    openalex_id: str = "",
    pmid: str = "",
    pmcid: str = "",
    s2_id: str = "",
) -> str:
    clean_arxiv = extract_arxiv_id(arxiv_id) or extract_arxiv_id(doi)
    clean_doi = extract_doi(doi)
    if clean_doi:
        return f"doi:{clean_doi}"
    if clean_arxiv:
        return f"arxiv:{clean_arxiv}"
    clean_oa = extract_openalex_id(openalex_id)
    if clean_oa:
        return f"openalex:{clean_oa}"
    clean_pmid = extract_pmid(f"pmid:{pmid}" if pmid.isdigit() else pmid)
    if clean_pmid:
        return f"pmid:{clean_pmid}"
    clean_pmc = extract_pmcid(pmcid)
    if clean_pmc:
        return f"pmcid:{clean_pmc}"
    if s2_id:
        raw_s2 = extract_s2_id(s2_id) or (
            s2_id.strip().lower() if re.fullmatch(r"[0-9a-fA-F]{40}", s2_id.strip()) else ""
        )
        if raw_s2:
            return f"s2:{raw_s2}"
    return ""


def _surname(name: str) -> str:
    cleaned = " ".join(name.split()).strip()
    if not cleaned:
        return ""
    if "," in cleaned:
        return cleaned.split(",", 1)[0].strip()
    parts = [p for p in cleaned.split(" ") if p.lower().rstrip(".") not in {"jr", "sr", "ii", "iii", "iv"}]
    return parts[-1] if parts else cleaned


def format_authors(names: list[str]) -> str:
    surnames = [s for s in (_surname(n) for n in names) if s]
    if not surnames:
        return ""
    if len(surnames) == 1:
        return surnames[0]
    if len(surnames) == 2:
        return f"{surnames[0]}, {surnames[1]}"
    return f"{surnames[0]} et al."


def make_opener(proxy: str = ""):
    if proxy.strip():
        return build_opener(ProxyHandler({"http": proxy.strip(), "https": proxy.strip()}))
    return build_opener()


def default_transport(proxy: str = "") -> Transport:
    opener = make_opener(proxy)

    def send(request: Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        deadline = monotonic() + max(10, 2 * timeout)
        limit = 80 * 1024 * 1024
        try:
            with opener.open(request, timeout=timeout) as response:
                status = getattr(response, "status", 200) or 200
                headers = {k.lower(): v for k, v in response.headers.items()}
                length = headers.get("content-length", "")
                if length.isdecimal() and int(length) > limit:
                    raise OSError("响应文件超过 80 MiB")
                data = bytearray()
                # The socket timeout alone does not stop a trickling transfer.
                while chunk := response.read1(128 * 1024):
                    if monotonic() > deadline:
                        raise TimeoutError("传输超时")
                    if len(data) + len(chunk) > limit:
                        raise OSError("响应文件超过 80 MiB")
                    data.extend(chunk)
                if length.isdecimal() and len(data) != int(length):
                    raise OSError("文件传输不完整")
                return status, headers, bytes(data)
        except HTTPException as error:
            raise OSError("文件传输中断") from error

    return send


class AcademicProvider:
    """实现 SearchProvider 协议，支持关键词/标识符检索与上游参考文献查询。"""

    def __init__(
        self,
        config: AccountConfig | None = None,
        *,
        env_path: Path | None = None,
        storage: Path | None = None,
        prefer_file: bool = False,
        timeout: float = 9.0,
        transport: Transport | None = None,
    ):
        self.config = config or load_account_config(env_path, storage=storage, prefer_file=prefer_file)
        self.timeout = timeout
        self._backoff = {}
        self._crossref_lock = Lock()
        self._next_crossref = 0.0
        self._transport = transport or default_transport(self.config.http_proxy)

    def _request_bytes(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        allow_404: bool = False,
    ) -> bytes | None:
        host = urlsplit(url).hostname
        if host == "api.crossref.org":
            with self._crossref_lock:
                wait = max(self._next_crossref, self._backoff.get(host, 0)) - monotonic()
                if 0 < wait <= 5:
                    sleep(wait)
                self._next_crossref = monotonic() + 0.65
        if monotonic() < self._backoff.get(host, 0):
            raise SearchError("检索源正在限流，稍后重试。")
        check_stop()
        req_headers = {"User-Agent": self.config.user_agent(), "Accept": "*/*"}
        if headers:
            req_headers.update(headers)
        request = Request(url, headers=req_headers)
        try:
            status, _, payload = self._transport(request, self.timeout)
        except HTTPError as error:
            if allow_404 and error.code == 404:
                return None
            if error.code in (401, 403):
                raise SearchError("检索服务认证失败或密钥无效，请在设置中核对账户凭证。") from None
            if error.code == 429:
                delay = (error.headers or {}).get("Retry-After", "")
                self._backoff[host] = monotonic() + (
                    max(1, int(delay)) if delay.isdecimal() else (4 if host == "api.crossref.org" else 60)
                )
                raise SearchError("检索请求过于频繁，请稍后重试或在设置中配置邮箱与 API Key。") from None
            raise SearchError(f"学术检索服务暂时不可用（HTTP {error.code}）。") from None
        except (URLError, TimeoutError, OSError):
            raise SearchError("无法连接学术检索服务，请检查网络连接或代理设置。") from None
        if allow_404 and status == 404:
            return None
        if status >= 400:
            if status in (401, 403):
                raise SearchError("检索服务认证失败或密钥无效，请在设置中核对账户凭证。")
            if status == 429:
                raise SearchError("检索请求过于频繁，请稍后重试或在设置中配置邮箱与 API Key。")
            raise SearchError(f"学术检索服务暂时不可用（HTTP {status}）。")
        return payload

    def _request_json(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        allow_404: bool = False,
    ) -> dict | None:
        raw = self._request_bytes(url, headers=headers, allow_404=allow_404)
        if raw is None:
            return None
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise SearchError("检索服务返回的内容无法解析，请稍后重试。") from None
        if not isinstance(parsed, dict):
            raise SearchError("检索服务返回的数据结构异常。")
        return parsed

    def _openalex_params(self, extra: dict[str, str | int]) -> str:
        params: dict[str, str | int] = dict(extra)
        if self.config.email and "@" in self.config.email:
            params["mailto"] = self.config.email
        if self.config.openalex_api_key:
            params["api_key"] = self.config.openalex_api_key
        return urlencode(params)

    def _s2_headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.config.s2_api_key:
            headers["x-api-key"] = self.config.s2_api_key
        return headers

    def _parse_openalex_work(self, item: dict) -> WorkMeta | None:
        if not isinstance(item, dict):
            return None
        title = str(item.get("title") or item.get("display_name") or "").strip()
        if not title:
            return None
        ids = item.get("ids") if isinstance(item.get("ids"), dict) else {}
        oa_id = extract_openalex_id(str(item.get("id") or ids.get("openalex") or ""))
        raw_doi = str(item.get("doi") or ids.get("doi") or "")
        arxiv_id = extract_arxiv_id(raw_doi)
        pdf_urls: list[str] = []

        locations = []
        if isinstance(item.get("best_oa_location"), dict):
            locations.append(item["best_oa_location"])
        if isinstance(item.get("primary_location"), dict):
            locations.append(item["primary_location"])
        if isinstance(item.get("locations"), list):
            locations.extend(loc for loc in item["locations"] if isinstance(loc, dict))

        for loc in locations:
            for field_name in ("landing_page_url", "pdf_url"):
                val = str(loc.get(field_name) or "").strip()
                if not val:
                    continue
                if not arxiv_id:
                    arxiv_id = extract_arxiv_id(val)
                if field_name == "pdf_url" and val not in pdf_urls:
                    pdf_urls.append(val)

        oa_info = item.get("open_access") if isinstance(item.get("open_access"), dict) else {}
        oa_url = str(oa_info.get("oa_url") or "").strip()
        if oa_url:
            if not arxiv_id:
                arxiv_id = extract_arxiv_id(oa_url)
            if oa_url not in pdf_urls:
                pdf_urls.append(oa_url)

        pmid = extract_pmid(str(ids.get("pmid") or ""))
        pmcid_raw = str(ids.get("pmcid") or "")
        if pmcid_raw:
            pmc_match = re.search(r"(?i)(PMC\d+)", pmcid_raw)
            pmcid = pmc_match.group(1).upper() if pmc_match else ""
        else:
            pmcid = ""

        doi = extract_doi(raw_doi)
        ext_id = canonical_external_id(
            doi=doi,
            arxiv_id=arxiv_id,
            openalex_id=oa_id,
            pmid=pmid,
            pmcid=pmcid,
        )
        if not ext_id:
            return None

        author_names: list[str] = []
        for authorship in item.get("authorships") or []:
            if isinstance(authorship, dict):
                author_obj = authorship.get("author")
                if isinstance(author_obj, dict):
                    name = str(author_obj.get("display_name") or "").strip()
                    if name:
                        author_names.append(name)

        year_val = item.get("publication_year")
        year = str(year_val) if isinstance(year_val, int) and 1000 <= year_val <= 2100 else ""
        refs = [
            ref_id
            for raw_ref in (item.get("referenced_works") or [])
            if isinstance(raw_ref, str) and (ref_id := extract_openalex_id(raw_ref))
        ]
        record = Record(
            title=title,
            external_id=ext_id,
            author=format_authors(author_names),
            year=year,
        )
        abstract = decode_openalex_abstract(item.get("abstract_inverted_index"))
        is_oa = bool(oa_info.get("is_oa") or pdf_urls or arxiv_id or pmcid)
        return WorkMeta(
            record=record,
            doi=doi,
            arxiv_id=arxiv_id,
            openalex_id=oa_id,
            pmid=pmid,
            pmcid=pmcid,
            all_authors=" ".join(author_names),
            abstract=abstract,
            is_oa=is_oa,
            pdf_urls=pdf_urls,
            referenced_openalex_ids=refs,
        )

    def _parse_s2_work(self, item: dict) -> WorkMeta | None:
        if not isinstance(item, dict):
            return None
        title = str(item.get("title") or "").strip()
        if not title:
            return None
        ext_ids = item.get("externalIds") if isinstance(item.get("externalIds"), dict) else {}
        doi = extract_doi(str(ext_ids.get("DOI") or ""))
        arxiv_id = extract_arxiv_id(str(ext_ids.get("ArXiv") or "")) or extract_arxiv_id(
            str(ext_ids.get("DOI") or "")
        )
        pmid = str(ext_ids.get("PubMed") or "").strip()
        pmcid = extract_pmcid(str(ext_ids.get("PubMedCentral") or ""))
        s2_id = str(item.get("paperId") or "").strip()
        ext_id = canonical_external_id(
            doi=doi,
            arxiv_id=arxiv_id,
            pmid=pmid if pmid.isdigit() else "",
            pmcid=pmcid,
            s2_id=s2_id,
        )
        if not ext_id:
            return None
        author_names = [
            str(a.get("name") or "").strip()
            for a in (item.get("authors") or [])
            if isinstance(a, dict) and str(a.get("name") or "").strip()
        ]
        year_val = item.get("year")
        year = str(year_val) if isinstance(year_val, int) and 1000 <= year_val <= 2100 else ""
        pdf_urls: list[str] = []
        oa_pdf = item.get("openAccessPdf")
        if isinstance(oa_pdf, dict):
            url = str(oa_pdf.get("url") or "").strip()
            if url:
                pdf_urls.append(url)
        record = Record(
            title=title,
            external_id=ext_id,
            author=format_authors(author_names),
            year=year,
        )
        abstract = " ".join(str(item.get("abstract") or "").split()).strip()
        if not abstract and isinstance(item.get("tldr"), dict):
            abstract = " ".join(str(item["tldr"].get("text") or "").split()).strip()
        is_oa = bool(item.get("isOpenAccess") or pdf_urls or arxiv_id or pmcid)
        return WorkMeta(
            record=record,
            doi=doi,
            arxiv_id=arxiv_id,
            pmid=pmid if pmid.isdigit() else "",
            pmcid=pmcid,
            s2_id=s2_id,
            all_authors=" ".join(author_names),
            abstract=abstract,
            is_oa=is_oa,
            pdf_urls=pdf_urls,
        )

    def _parse_arxiv_feed(self, xml_bytes: bytes) -> list[WorkMeta]:
        try:
            root = ET.fromstring(xml_bytes)
        except ET.ParseError:
            raise SearchError("arXiv 返回的 XML 无法解析，请稍后重试。") from None
        works: list[WorkMeta] = []
        for entry in root.findall("atom:entry", _ATOM_NS):
            id_text = (entry.findtext("atom:id", default="", namespaces=_ATOM_NS) or "").strip()
            arxiv_id = extract_arxiv_id(id_text)
            title = " ".join((entry.findtext("atom:title", default="", namespaces=_ATOM_NS) or "").split())
            if not arxiv_id or not title or title.lower() == "error":
                continue
            doi_el = entry.findtext("arxiv:doi", default="", namespaces=_ATOM_NS) or ""
            doi = extract_doi(doi_el)
            published = (entry.findtext("atom:published", default="", namespaces=_ATOM_NS) or "").strip()
            year = published[:4] if len(published) >= 4 and published[:4].isdigit() else ""
            author_names = [
                " ".join((author.findtext("atom:name", default="", namespaces=_ATOM_NS) or "").split())
                for author in entry.findall("atom:author", _ATOM_NS)
            ]
            author_names = [n for n in author_names if n]
            summary = " ".join(
                (entry.findtext("atom:summary", default="", namespaces=_ATOM_NS) or "").split()
            )
            ext_id = canonical_external_id(doi=doi, arxiv_id=arxiv_id)
            pdf_url = f"https://arxiv.org/pdf/{arxiv_id}.pdf"
            works.append(
                WorkMeta(
                    record=Record(
                        title=title,
                        external_id=ext_id,
                        author=format_authors(author_names),
                        year=year,
                    ),
                    doi=doi,
                    arxiv_id=arxiv_id,
                    all_authors=" ".join(author_names),
                    abstract=summary,
                    is_oa=True,
                    pdf_urls=[pdf_url],
                )
            )
        return works

    def arxiv_page(self, identifier):
        aid = extract_arxiv_id(identifier)
        if not aid:
            return None
        raw = self._request_bytes(f"https://arxiv.org/abs/{aid}", allow_404=True)
        if not raw:
            return None
        fields = {}
        for name, value in re.findall(
            r'<meta\s+(?:name|property)="([^"]+)"\s+content="([^"]*)"', raw.decode("utf8", "replace"), re.I
        ):
            fields.setdefault(name.lower(), []).append(" ".join(html.unescape(value).split()))
        title = fields.get("citation_title", [""])[0]
        authors = fields.get("citation_author", [])
        year = fields.get("citation_date", [""])[0][:4]
        if not title or not authors or not year.isdigit():
            return None
        names = [" ".join(reversed(s.split(", ", 1))) for s in authors]
        return WorkMeta(
            Record(title, "arxiv:" + aid, format_authors(names), year),
            arxiv_id=aid,
            all_authors=" ".join(names),
            abstract=fields.get("og:description", [""])[0],
            is_oa=True,
        )

    def match_s2_title(self, title, *, limit=1):
        params = urlencode(
            {"query": title, "fields": "title,authors,year,externalIds,openAccessPdf,abstract,isOpenAccess"}
        )
        data = self._request_json(
            f"https://api.semanticscholar.org/graph/v1/paper/search/match?{params}",
            headers=self._s2_headers(),
            allow_404=True,
        )
        rows = (data or {}).get("data")
        return [m for item in rows if (m := self._parse_s2_work(item))] if isinstance(rows, list) else []

    def lookup_arxiv_by_id(self, arxiv_id: str) -> WorkMeta | None:
        clean = extract_arxiv_id(arxiv_id)
        if not clean:
            return None
        url = f"https://export.arxiv.org/api/query?{urlencode({'id_list': clean, 'max_results': 1})}"
        raw = self._request_bytes(url)
        if not raw:
            return None
        items = self._parse_arxiv_feed(raw)
        return items[0] if items else None

    def search_arxiv(self, query: str, *, limit: int = 20, title_only: bool = False) -> list[WorkMeta]:
        cleaned = " ".join(query.split()).strip()
        if not cleaned:
            return []
        if title_only:
            safe_title = cleaned.replace('"', " ")
            expr = f'ti:"{safe_title}"'
        else:
            expr = f"all:{cleaned}"
        params = urlencode({"search_query": expr, "start": 0, "max_results": min(max(limit, 1), 100)})
        raw = self._request_bytes(f"https://export.arxiv.org/api/query?{params}")
        return self._parse_arxiv_feed(raw)[:limit] if raw else []

    def lookup_crossref_bibliographic(
        self,
        raw_citation: str,
        *,
        expected_year: str = "",
        expected_surname: str = "",
        title_only: bool = False,
    ) -> WorkMeta | None:
        """通过 Crossref 书目反查接口解析无标题简写或排版复杂的单条参考文献。"""
        cleaned = " ".join(raw_citation.split()).strip()
        if len(cleaned) < (6 if title_only else 12):
            return None
        query_params: dict[str, str | int] = {"query.bibliographic": cleaned[:320], "rows": 2}
        if title_only:
            query_params = {"query.title": cleaned[:250], "rows": 8, "select": "DOI,title,author,issued"}
            if expected_surname:
                query_params["query.author"] = expected_surname
        if self.config.email and "@" in self.config.email:
            query_params["mailto"] = self.config.email
        data = self._request_json(f"https://api.crossref.org/works?{urlencode(query_params)}", allow_404=True)
        if not data or not isinstance(data.get("message"), dict):
            return None
        items = data["message"].get("items")
        if not isinstance(items, list):
            return None
        surname_key = matching_key(expected_surname)
        for item in items:
            if not isinstance(item, dict):
                continue
            titles = item.get("title")
            title = str(titles[0]).strip() if isinstance(titles, list) and titles else ""
            if title_only and matching_key(title).replace(" ", "") != matching_key(cleaned).replace(" ", ""):
                continue
            raw_doi = str(item.get("DOI") or "").strip()
            doi = extract_doi(raw_doi)
            arxiv_id = extract_arxiv_id(raw_doi)
            ext_id = canonical_external_id(doi=doi, arxiv_id=arxiv_id)
            if not title or not ext_id:
                continue
            year = ""
            for date_field in ("published-print", "published-online", "issued"):
                part = item.get(date_field)
                pts = part.get("date-parts") if isinstance(part, dict) else None
                if isinstance(pts, list) and pts and isinstance(pts[0], list) and pts[0]:
                    if isinstance(pts[0][0], int) and 1000 <= pts[0][0] <= 2100:
                        year = str(pts[0][0])
                        break
            if expected_year and year and abs(int(expected_year) - int(year)) > 1:
                continue
            author_names: list[str] = []
            for auth in item.get("author") or []:
                if isinstance(auth, dict):
                    family = str(auth.get("family") or "").strip()
                    given = str(auth.get("given") or "").strip()
                    full = f"{given} {family}".strip() or family
                    if full:
                        author_names.append(full)
            if title_only and not (year and surname_key and author_names):
                continue
            all_auth_str = " ".join(author_names)
            if surname_key and author_names and surname_key not in matching_key(all_auth_str).split():
                continue
            return WorkMeta(
                record=Record(
                    title=title,
                    external_id=ext_id,
                    author=format_authors(author_names),
                    year=year or expected_year,
                ),
                doi=doi,
                arxiv_id=arxiv_id,
                all_authors=all_auth_str,
            )
        return None

    def lookup_openalex_single(self, identifier: str) -> WorkMeta | None:
        query_str = self._openalex_params({})
        suffix = f"?{query_str}" if query_str else ""
        url = f"https://api.openalex.org/works/{identifier}{suffix}"
        data = self._request_json(url, allow_404=True)
        return self._parse_openalex_work(data) if data else None

    def search_openalex_works(self, query: str, *, limit: int = 20) -> list[WorkMeta]:
        per_page = min(max(limit, 1), 100)
        params = self._openalex_params({"search": query, "per-page": per_page})
        data = self._request_json(f"https://api.openalex.org/works?{params}")
        if not data:
            return []
        results = data.get("results")
        if not isinstance(results, list):
            raise SearchError("检索服务返回的文献列表格式异常。")
        works: list[WorkMeta] = []
        for item in results:
            parsed = self._parse_openalex_work(item)
            if parsed is not None:
                works.append(parsed)
                if len(works) >= limit:
                    break
        return works

    def _fetch_openalex_batch(self, oa_ids: list[str], *, limit: int) -> list[WorkMeta]:
        ordered_ids = list(dict.fromkeys(oa_ids))
        by_oa: dict[str, WorkMeta] = {}
        chunk_size = 50
        for start in range(0, len(ordered_ids), chunk_size):
            if len(by_oa) >= limit:
                break
            chunk = ordered_ids[start : start + chunk_size]
            params = self._openalex_params({"filter": "openalex:" + "|".join(chunk), "per-page": len(chunk)})
            data = self._request_json(f"https://api.openalex.org/works?{params}")
            if not data or not isinstance(data.get("results"), list):
                continue
            for item in data["results"]:
                parsed = self._parse_openalex_work(item)
                if parsed and parsed.openalex_id:
                    by_oa[parsed.openalex_id] = parsed
        ordered: list[WorkMeta] = []
        for oa_id in ordered_ids:
            if oa_id in by_oa:
                ordered.append(by_oa[oa_id])
                if len(ordered) >= limit:
                    break
        return ordered

    def fetch_pmc_text(self, pmcid: str) -> tuple[list[dict], str]:
        """Read a single identified, openly licensed JATS article. Do not assume every PMC record is open."""
        clean = extract_pmcid(pmcid)
        if not clean:
            return [], ""
        oai = (
            "https://pmc.ncbi.nlm.nih.gov/api/oai/v1/mh/?verb=GetRecord"
            f"&identifier=oai:pubmedcentral.nih.gov:{clean[3:]}&metadataPrefix=pmc"
        )
        europe = f"https://www.ebi.ac.uk/europepmc/webservices/rest/{clean}/fullTextXML"
        for source, url in (("PMC OAI-PMH", oai), ("Europe PMC", europe)):
            try:
                raw = self._request_bytes(url, allow_404=True)
                if not raw:
                    continue
                root = ET.fromstring(raw)
            except (SearchError, ET.ParseError):
                continue
            for element in root.iter():
                element.tag = element.tag.rsplit("}", 1)[-1]
            article = root if root.tag == "article" else root.find("./GetRecord/record/metadata/article")
            if article is None:
                continue
            meta = article.find("./front/article-meta")
            if meta is None or not any(
                node.get("pub-id-type") in ("pmc", "pmcid", "pmcaid")
                and (node.text or "").strip().upper().removeprefix("PMC") == clean[3:]
                for node in meta.findall("article-id")
            ):
                continue
            license_url = next(
                (
                    el.get("{http://www.w3.org/1999/xlink}href", "")
                    for el in meta.findall("permissions/license")
                    if el.get("{http://www.w3.org/1999/xlink}href")
                ),
                "",
            )
            if not re.fullmatch(
                r"https?://creativecommons\.org/(?:licenses/by|publicdomain/zero)/[0-9.]+/?", license_url
            ):
                continue
            paragraphs = self._jats_paragraphs(article)
            for row in paragraphs:
                row.update(source=source, pmcid=clean, license=license_url)
            if paragraphs:
                return paragraphs, source
        return [], ""

    def fetch_europe_pmc_paragraphs(self, pmcid: str) -> list[dict]:
        return self.fetch_pmc_text(pmcid)[0]

    @staticmethod
    def _jats_paragraphs(root):
        paragraphs: list[dict] = []

        abstract_el = root.find(".//abstract")
        if abstract_el is not None:
            abs_txt = " ".join("".join(abstract_el.itertext()).split()).strip()
            if len(abs_txt) >= 30:
                paragraphs.append(
                    {"id": f"B:xml:{len(paragraphs) + 1}", "section": "Abstract", "text": abs_txt}
                )

        def walk_sec(node, sec_name: str):
            for child in node:
                if child.tag == "sec":
                    title_el = child.find("title")
                    sub_title = (
                        " ".join("".join(title_el.itertext()).split()).strip() if title_el is not None else ""
                    )
                    next_sec = sub_title or sec_name
                    walk_sec(child, next_sec)
                elif child.tag == "p":
                    txt = " ".join("".join(child.itertext()).split()).strip()
                    if len(txt) >= 20:
                        paragraphs.append(
                            {
                                "id": f"B:xml:{len(paragraphs) + 1}",
                                "section": sec_name or "Body",
                                "text": txt,
                            }
                        )

        body_el = root.find(".//body")
        if body_el is not None:
            walk_sec(body_el, "Body")
        return paragraphs

    def lookup_s2_single(self, s2_identifier: str) -> WorkMeta | None:
        fields = "title,authors,year,externalIds,openAccessPdf,abstract,tldr,isOpenAccess"
        encoded = quote(s2_identifier, safe=":")
        url = f"https://api.semanticscholar.org/graph/v1/paper/{encoded}?fields={fields}"
        data = self._request_json(url, headers=self._s2_headers(), allow_404=True)
        return self._parse_s2_work(data) if data else None

    def search_s2_works(self, query: str, *, limit: int = 20) -> list[WorkMeta]:
        params = urlencode(
            {
                "query": query,
                "limit": min(max(limit, 1), 100),
                "fields": "title,authors,year,externalIds,openAccessPdf,abstract,tldr,isOpenAccess",
            }
        )
        url = f"https://api.semanticscholar.org/graph/v1/paper/search?{params}"
        data = self._request_json(url, headers=self._s2_headers())
        if not data:
            return []
        rows = data.get("data")
        if not isinstance(rows, list):
            raise SearchError("Semantic Scholar 返回的数据格式异常。")
        works: list[WorkMeta] = []
        for row in rows:
            parsed = self._parse_s2_work(row)
            if parsed is not None:
                works.append(parsed)
                if len(works) >= limit:
                    break
        return works

    def _fetch_s2_references(self, s2_identifier: str, *, limit: int) -> list[Record]:
        params = urlencode(
            {
                "fields": "title,authors,year,externalIds,openAccessPdf",
                "limit": min(max(limit * 2, 20), 200),
            }
        )
        encoded = quote(s2_identifier, safe=":")
        url = f"https://api.semanticscholar.org/graph/v1/paper/{encoded}/references?{params}"
        data = self._request_json(url, headers=self._s2_headers(), allow_404=True)
        if not data:
            return []
        rows = data.get("data")
        if not isinstance(rows, list):
            raise SearchError("参考文献返回格式异常。")
        records: list[Record] = []
        for entry in rows:
            cited = entry.get("citedPaper") if isinstance(entry, dict) else None
            parsed = self._parse_s2_work(cited) if isinstance(cited, dict) else None
            if parsed is not None:
                records.append(parsed.record)
                if len(records) >= limit:
                    break
        return records

    def resolve_work(self, seed: Record) -> WorkMeta:
        """根据外部 ID 或唯一匹配的题录定位单篇论文元数据。有歧义时明确报错。"""
        ext = seed.external_id.strip()
        if ext:
            meta = self._resolve_by_identifier(ext)
            if meta is not None:
                return meta
            raise SearchError("未在检索服务中找到该论文，请核对题录标识。")

        return self._resolve_by_title(seed)

    def _resolve_by_identifier(self, ext: str) -> WorkMeta | None:
        oa_id = extract_openalex_id(ext)
        if oa_id:
            return self.lookup_openalex_single(oa_id)

        doi = extract_doi(ext)
        if doi:
            last_error: SearchError | None = None
            try:
                meta = self.lookup_openalex_single("https://doi.org/" + quote(doi, safe=""))
                if meta is not None:
                    return meta
            except SearchError as err:
                last_error = err
            try:
                meta = self.lookup_s2_single(f"DOI:{doi}")
                if meta is not None:
                    return meta
            except SearchError as err:
                last_error = last_error or err
            if last_error is not None:
                raise last_error
            return None

        arxiv_id = extract_arxiv_id(ext)
        if arxiv_id:
            last_error = None
            oa_meta = None
            try:
                oa_meta = self.lookup_openalex_single(
                    "https://doi.org/" + quote(f"10.48550/arXiv.{arxiv_id}", safe="")
                )
            except SearchError as err:
                last_error = err
            if oa_meta is not None and oa_meta.referenced_openalex_ids:
                if not oa_meta.arxiv_id:
                    oa_meta.arxiv_id = arxiv_id
                return oa_meta
            try:
                s2_meta = self.lookup_s2_single(f"ARXIV:{arxiv_id}")
                if s2_meta is not None:
                    if oa_meta is not None and not s2_meta.referenced_openalex_ids:
                        s2_meta.referenced_openalex_ids = oa_meta.referenced_openalex_ids
                        s2_meta.openalex_id = s2_meta.openalex_id or oa_meta.openalex_id
                    return s2_meta
            except SearchError as err:
                last_error = last_error or err
            if oa_meta is not None:
                if not oa_meta.arxiv_id:
                    oa_meta.arxiv_id = arxiv_id
                return oa_meta
            try:
                arxiv_meta = self.lookup_arxiv_by_id(arxiv_id)
                if arxiv_meta is not None:
                    return arxiv_meta
            except SearchError as err:
                last_error = last_error or err
            if last_error is not None:
                raise last_error
            return None

        pmid = extract_pmid(ext)
        if pmid:
            meta = self.lookup_openalex_single(f"pmid:{pmid}")
            if meta is not None:
                return meta
            return self.lookup_s2_single(f"PMID:{pmid}")

        pmcid = extract_pmcid(ext)
        if pmcid:
            return self.lookup_openalex_single(f"pmcid:{pmcid}")

        s2_id = extract_s2_id(ext)
        if s2_id:
            return self.lookup_s2_single(s2_id)

        return None

    def _resolve_by_title(self, seed: Record) -> WorkMeta:
        target_title = matching_key(seed.title)
        if not target_title:
            raise SearchError("论文标题为空，无法匹配在线题录。")

        candidates: list[WorkMeta] = []
        last_error: SearchError | None = None
        for fetcher in (self.search_openalex_works, self.search_s2_works):
            try:
                candidates = fetcher(seed.title, limit=25)
                if candidates:
                    break
            except SearchError as err:
                last_error = err
        if not candidates and last_error is not None:
            raise last_error

        exact = [w for w in candidates if matching_key(w.record.title) == target_title]
        if seed.year:
            exact = [w for w in exact if w.record.year == seed.year]
        if seed.author:
            tokens = [
                tok
                for tok in matching_key(seed.author).split()
                if len(tok) > 1 and tok not in {"et", "al", "and"}
            ]
            if tokens:
                exact = [
                    w
                    for w in exact
                    if any(tok in matching_key(w.all_authors or w.record.author).split() for tok in tokens)
                ]

        unique: dict[str, WorkMeta] = {}
        for work in exact:
            unique.setdefault(work.record.external_id, work)

        if not unique:
            raise SearchError("未能按标题匹配到唯一论文，请核对标题、作者与年份，或先通过在线检索添加题录。")
        if len(unique) > 1:
            raise SearchError("找到多篇同名论文，存在歧义，请补充作者或年份后再查参考文献。")
        return next(iter(unique.values()))

    def search(self, query: str, *, limit: int = 20) -> list[Record]:
        text = query.strip()
        if not text:
            return []

        direct_id = (
            (f"arxiv:{aid}" if (aid := extract_arxiv_id(text)) else "")
            or (f"doi:{doi}" if (doi := extract_doi(text)) else "")
            or (f"openalex:{oid}" if (oid := extract_openalex_id(text)) else "")
            or (f"pmid:{pid}" if (pid := extract_pmid(text)) else "")
            or (f"pmcid:{pmc}" if (pmc := extract_pmcid(text)) else "")
            or (f"s2:{sid}" if (sid := extract_s2_id(text)) else "")
        )
        if direct_id:
            hit = self._resolve_by_identifier(direct_id)
            return [hit.record] if hit is not None else []

        # An exact title can return immediately. Otherwise combine ranked results from all sources.
        def fetch(backend):
            try:
                return backend(text, limit=limit), None
            except SearchError as exc:
                return [], exc

        primary, error = fetch(self.search_openalex_works)
        target = matching_key(text)
        groups = [primary]
        if not any(matching_key(w.record.title) == target for w in primary):
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [submit(pool, fetch, fn) for fn in (self.search_s2_works, self.search_arxiv)]
                results = [f.result() for f in futures]
            if error and all(exc for _, exc in results):
                raise error
            groups.extend(works for works, _ in results)
        if len(target.split()) >= 4 and not any(
            matching_key(w.record.title) == target for group in groups for w in group
        ):
            phrase = text.replace('"', " ").strip()
            params = self._openalex_params({"filter": f'title.search:"{phrase}"', "per-page": 10})
            try:
                data = self._request_json("https://api.openalex.org/works?" + params)
                for row in (data or {}).get("results", []):
                    hit = self._parse_openalex_work(row) if isinstance(row, dict) else None
                    if hit and matching_key(hit.record.title) == matching_key(text):
                        groups.insert(0, [hit])
            except SearchError:
                pass
        return merge_search_results(groups, text, limit)

    def citations(self, seed: Record, *, limit: int = 20) -> list[Record]:
        """Papers citing seed. Never infer downstream edges from title similarity."""
        limit = max(1, min(limit, 100))
        meta = self.resolve_work(seed)
        error = None
        if meta.openalex_id:
            params = self._openalex_params({"filter": "cites:" + meta.openalex_id, "per-page": limit})
            try:
                data = self._request_json("https://api.openalex.org/works?" + params)
                rows = (data or {}).get("results", [])
                works = [self._parse_openalex_work(r) for r in rows if isinstance(r, dict)]
                if any(works):
                    return [w.record for w in works if w][:limit]
            except SearchError as exc:
                error = exc
        sid = meta.s2_id or next(
            (p + v for p, v in (("DOI:", meta.doi), ("ARXIV:", meta.arxiv_id), ("PMID:", meta.pmid)) if v), ""
        )
        if sid:
            params = urlencode({"fields": "title,authors,year,externalIds", "limit": limit})
            data = self._request_json(
                "https://api.semanticscholar.org/graph/v1/paper/"
                + quote(sid, safe=":")
                + "/citations?"
                + params,
                headers=self._s2_headers(),
                allow_404=True,
            )
            rows = (data or {}).get("data", [])
            works = [
                self._parse_s2_work(r["citingPaper"])
                for r in rows
                if isinstance(r, dict) and isinstance(r.get("citingPaper"), dict)
            ]
            return [w.record for w in works if w][:limit]
        if error:
            raise error
        return []

    def references(self, seed: Record, *, limit: int = 20) -> list[Record]:
        meta = self.resolve_work(seed)

        oa_error: SearchError | None = None
        if meta.referenced_openalex_ids:
            try:
                refs = self._fetch_openalex_batch(meta.referenced_openalex_ids, limit=limit)
                if refs:
                    return [w.record for w in refs[:limit]]
            except SearchError as err:
                oa_error = err

        if not meta.referenced_openalex_ids and meta.doi and not meta.openalex_id:
            try:
                oa_work = self.lookup_openalex_single("https://doi.org/" + quote(meta.doi, safe=""))
                if oa_work and oa_work.referenced_openalex_ids:
                    refs = self._fetch_openalex_batch(oa_work.referenced_openalex_ids, limit=limit)
                    if refs:
                        return [w.record for w in refs[:limit]]
            except SearchError as err:
                oa_error = oa_error or err

        s2_id = ""
        if meta.s2_id:
            s2_id = meta.s2_id
        elif meta.doi:
            s2_id = f"DOI:{meta.doi}"
        elif meta.arxiv_id:
            s2_id = f"ARXIV:{meta.arxiv_id}"
        elif meta.pmid:
            s2_id = f"PMID:{meta.pmid}"

        if s2_id:
            try:
                s2_refs = self._fetch_s2_references(s2_id, limit=limit)
                if s2_refs:
                    return s2_refs[:limit]
            except SearchError as err:
                if oa_error is not None:
                    raise oa_error from None
                raise err from None

        if oa_error is not None:
            raise oa_error
        return []


def merge_search_results(groups, query, limit):
    """Fuse ranks across providers. A title alone cannot establish paper identity."""
    aliases = {}
    ranked = {}
    target = matching_key(query)
    for works in groups:
        counted = set()
        for rank, work in enumerate(works):
            r = work.record
            doi = extract_doi(work.doi or r.external_id)
            aid = extract_arxiv_id(work.arxiv_id or r.external_id)
            ids = [r.external_id.casefold()]
            if doi:
                ids.append("doi:" + doi)
            if aid:
                ids.append("arxiv:" + aid)
            if work.pmid:
                ids.append("pmid:" + work.pmid)
            if work.pmcid:
                ids.append("pmcid:" + work.pmcid.upper())
            key = next((aliases[v] for v in ids if v in aliases), ids[0])
            if key in ranked and doi and ranked[key][2] and ranked[key][2] != doi:
                key = "doi:" + doi
            for alias in ids:
                aliases.setdefault(alias, key)
            if key not in ranked:
                ranked[key] = [r, 0.0, doi]
            elif doi and not ranked[key][2]:
                ranked[key][0] = r
                ranked[key][2] = doi
            if key not in counted:
                ranked[key][1] += 1 / (20 + rank)
                counted.add(key)
    ordered = sorted(
        ranked.values(), key=lambda hit: (matching_key(hit[0].title) == target, hit[1]), reverse=True
    )
    return [item[0] for item in ordered[:limit]]
