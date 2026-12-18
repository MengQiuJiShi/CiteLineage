"""Find and verify evidence for a single directed citation edge."""

from .fulltext import Evidence as extract_fulltext
from .pdf_evidence import Evidence
from .pipeline import Main as analyze_pdfs

__all__ = ["Evidence", "extract_fulltext", "analyze_pdfs"]
