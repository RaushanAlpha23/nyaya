"""PDF validation, page classification, and native text extraction via PyMuPDF."""

from dataclasses import dataclass

import fitz  # PyMuPDF

from nyaya.config import get_settings

MIN_NATIVE_CHARS = 40  # pages below this threshold are treated as scanned and routed to OCR


class PdfValidationError(Exception):
    """Raised when an uploaded PDF fails structural or policy validation."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class ExtractedPage:
    page_no: int  # 1-based
    text: str
    text_source: str  # "native" | "ocr"
    char_count: int
    ocr_provider: str | None = None
    confidence: float | None = None


def validate_pdf(pdf_bytes: bytes) -> int:
    """Validate magic bytes, readability, encryption, and page cap. Returns page count."""
    if not pdf_bytes.startswith(b"%PDF-"):
        raise PdfValidationError("invalid_magic_bytes", "File does not start with %PDF- header")

    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    except Exception as exc:  # noqa: BLE001
        raise PdfValidationError(
            "corrupt_pdf", f"Unable to open PDF: {type(exc).__name__}"
        ) from exc

    try:
        if doc.is_encrypted:
            raise PdfValidationError("encrypted_pdf", "Encrypted PDFs are not supported")
        page_count = len(doc)
        if page_count == 0:
            raise PdfValidationError("empty_pdf", "PDF has zero pages")
        max_pages = get_settings().ocr_max_pages_per_doc
        if page_count > max_pages:
            raise PdfValidationError(
                "page_limit_exceeded",
                f"Page count ({page_count}) exceeds limit ({max_pages})",
            )
        return page_count
    finally:
        doc.close()


def extract_native_pages(pdf_bytes: bytes) -> tuple[dict[int, str], list[int]]:
    """Extract native selectable text per page.

    Returns:
        (native_text_by_page_no, scanned_page_numbers) using 1-based page numbers.
    """
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    native_pages: dict[int, str] = {}
    scanned_pages: list[int] = []
    try:
        for idx in range(len(doc)):
            page_no = idx + 1
            text = doc[idx].get_text("text").strip()
            compact_len = len("".join(text.split()))
            if compact_len >= MIN_NATIVE_CHARS:
                native_pages[page_no] = text
            else:
                scanned_pages.append(page_no)
    finally:
        doc.close()
    return native_pages, scanned_pages


def render_page_png(pdf_bytes: bytes, page_no: int, dpi: int = 200) -> bytes:
    """Render a 1-based page to PNG bytes for local or cloud OCR."""
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        page = doc[page_no - 1]
        pix = page.get_pixmap(dpi=dpi)
        png_bytes: bytes = pix.tobytes("png")
        return png_bytes
    finally:
        doc.close()