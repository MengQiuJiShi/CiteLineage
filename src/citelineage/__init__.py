"""Find and verify evidence for a single directed citation edge."""

from .academic import AcademicProvider
from .downloader import DownloadError, DownloadResult, PaperDownloader
from .fulltext import Evidence as extract_fulltext
from .pdf_evidence import Evidence
from .pipeline import Main as analyze_pdfs
from .search import Record, SearchError, lookup

__all__ = [
    "AcademicProvider",
    "DownloadError",
    "DownloadResult",
    "Evidence",
    "PaperDownloader",
    "Record",
    "SearchError",
    "analyze_pdfs",
    "extract_fulltext",
    "lookup",
]
