"""Pluggable OCR provider interface and adapters (Tesseract, Mistral, Google Document AI)."""

import asyncio
import base64
import io
import json
from dataclasses import dataclass
from typing import Any, Protocol

import httpx
import pytesseract
from PIL import Image

from nyaya.config import get_settings
from nyaya.ingest.pdf import render_page_png

# Published per-page rates (USD) as of late 2026; verify before production billing.
_MISTRAL_USD_PER_PAGE = 0.004
_GOOGLE_DOCAI_USD_PER_PAGE = 0.0015


@dataclass(frozen=True, slots=True)
class OcrPageResult:
    page_no: int
    text: str
    confidence: float | None
    cost_usd: float
    raw_payload: bytes | None = None


class OcrProvider(Protocol):
    name: str

    async def ocr_pages(self, pdf_bytes: bytes, page_numbers: list[int]) -> list[OcrPageResult]:
        """Run OCR only on the requested 1-based page numbers."""
        ...


class TesseractOcr:
    """Local Tesseract OCR via pytesseract (zero cost, data stays on machine)."""

    name = "tesseract"

    def __init__(self, lang: str = "eng") -> None:
        self._lang = lang

    def _ocr_single(self, png_bytes: bytes) -> str:
        with Image.open(io.BytesIO(png_bytes)) as img:
            text: str = pytesseract.image_to_string(img, lang=self._lang)
            return text.strip()

    async def ocr_pages(self, pdf_bytes: bytes, page_numbers: list[int]) -> list[OcrPageResult]:
        results: list[OcrPageResult] = []
        for page_no in page_numbers:
            png_bytes = await asyncio.to_thread(render_page_png, pdf_bytes, page_no)
            text = await asyncio.to_thread(self._ocr_single, png_bytes)
            results.append(
                OcrPageResult(
                    page_no=page_no,
                    text=text,
                    confidence=None,
                    cost_usd=0.0,
                    raw_payload=None,
                )
            )
        return results


class MistralOcr:
    """Mistral OCR API adapter (mistral-ocr-latest)."""

    name = "mistral"

    def __init__(self, api_key: str) -> None:
        self._api_key = api_key

    async def ocr_pages(self, pdf_bytes: bytes, page_numbers: list[int]) -> list[OcrPageResult]:
        if not page_numbers:
            return []
        b64_pdf = base64.b64encode(pdf_bytes).decode("ascii")
        # Mistral OCR accepts 0-based page indices in `pages`.
        zero_based = [p - 1 for p in page_numbers]
        payload: dict[str, Any] = {
            "model": "mistral-ocr-latest",
            "document": {
                "type": "document_url",
                "document_url": f"data:application/pdf;base64,{b64_pdf}",
            },
            "pages": zero_based,
        }
        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(
                "https://api.mistral.ai/v1/ocr",
                headers={"Authorization": f"Bearer {self._api_key}"},
                json=payload,
            )
            resp.raise_for_status()
            data = resp.json()

        raw_bytes = json.dumps(data).encode("utf-8")
        pages_by_index: dict[int, str] = {
            int(p["index"]): str(p.get("markdown", "")).strip() for p in data.get("pages", [])
        }
        results: list[OcrPageResult] = []
        for idx, page_no in enumerate(page_numbers):
            results.append(
                OcrPageResult(
                    page_no=page_no,
                    text=pages_by_index.get(page_no - 1, ""),
                    confidence=None,
                    cost_usd=_MISTRAL_USD_PER_PAGE,
                    raw_payload=raw_bytes if idx == 0 else None,
                )
            )
        return results


class GoogleDocAiOcr:
    """Google Document AI Enterprise OCR adapter (stubbed until SDK is added)."""

    name = "google_docai"

    def __init__(self, project: str, location: str, processor_id: str) -> None:
        self._project = project
        self._location = location
        self._processor_id = processor_id

    async def ocr_pages(self, pdf_bytes: bytes, page_numbers: list[int]) -> list[OcrPageResult]:
        if not page_numbers:
            return []
        raise NotImplementedError(
            "Install google-cloud-documentai and wire DocumentProcessorServiceClient "
            f"for processor {self._project}/{self._location}/{self._processor_id} "
            f"(estimated cost: ${len(page_numbers) * _GOOGLE_DOCAI_USD_PER_PAGE:.4f})"
        )


def get_ocr_provider() -> OcrProvider:
    s = get_settings()
    if s.ocr_provider == "tesseract":
        return TesseractOcr()
    if s.ocr_provider == "mistral":
        if s.mistral_api_key is None:
            raise RuntimeError("NYAYA_MISTRAL_API_KEY is not configured")
        return MistralOcr(api_key=s.mistral_api_key.get_secret_value())
    if s.ocr_provider == "google_docai":
        if not (s.google_docai_project and s.google_docai_processor_id):
            raise RuntimeError("Google Document AI settings are incomplete")
        return GoogleDocAiOcr(
            project=s.google_docai_project,
            location=s.google_docai_location,
            processor_id=s.google_docai_processor_id,
        )
    raise ValueError(f"Unsupported OCR provider: {s.ocr_provider}")