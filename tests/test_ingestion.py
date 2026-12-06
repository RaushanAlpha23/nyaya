"""M2 ingestion tests: PDF validation, page classification, tenant dedupe, isolation, and DLQ."""

import hashlib
from uuid import uuid4

import fitz
import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from nyaya.ingest.pdf import PdfValidationError, extract_native_pages, validate_pdf
from nyaya.repositories.documents import (
    BatchRepository,
    DeadLetterRepository,
    DocumentRepository,
    StageRepository,
)
from nyaya.repositories.tenants import TenantAdminRepository
from nyaya.repositories.users import UserRepository
from nyaya.tenancy import TenantContext


def _make_pdf_bytes(pages: list[str]) -> bytes:
    """Build an in-memory PDF with one page per string in `pages`."""
    doc = fitz.open()
    try:
        for text in pages:
            page = doc.new_page()
            if text:
                page.insert_text((72, 72), text)
        return bytes(doc.tobytes())
    finally:
        doc.close()


# --- Unit tests (offline, no DB) ---


def test_validate_pdf_rejects_bad_inputs() -> None:
    with pytest.raises(PdfValidationError) as exc_magic:
        validate_pdf(b"not a pdf file")
    assert exc_magic.value.code == "invalid_magic_bytes"

    with pytest.raises(PdfValidationError) as exc_corrupt:
        validate_pdf(b"%PDF-1.7\ncorrupted-body")
    assert exc_corrupt.value.code == "corrupt_pdf"


def test_extract_native_vs_scanned_pages() -> None:
    native_text = "Section 4.2 Exclusion: Pre-existing conditions are covered after 24 months."
    pdf_bytes = _make_pdf_bytes([native_text, ""])  # page 1 native, page 2 blank/scanned

    assert validate_pdf(pdf_bytes) == 2
    native_map, scanned = extract_native_pages(pdf_bytes)
    assert native_map == {1: native_text}
    assert scanned == [2]


# --- Database & tenant isolation tests ---


async def _seed_tenant_user(
    conn: AsyncConnection, slug: str
) -> tuple[TenantContext, dict[str, object]]:
    tenant = await TenantAdminRepository(conn).create(slug, f"{slug.title()} Insurance")
    ctx = TenantContext(tenant["id"])
    user = await UserRepository(conn, ctx).create(f"admin@{slug}.test")
    return ctx, user


async def test_per_tenant_dedupe_and_cross_tenant_isolation(conn: AsyncConnection) -> None:
    ctx_a, user_a = await _seed_tenant_user(conn, f"alpha-{uuid4().hex[:6]}")
    ctx_b, user_b = await _seed_tenant_user(conn, f"beta-{uuid4().hex[:6]}")

    pdf_bytes = _make_pdf_bytes(["Policy wording clause 1.1 with sufficient text length."])
    digest = hashlib.sha256(pdf_bytes).digest()

    docs_a = DocumentRepository(conn, ctx_a)
    docs_b = DocumentRepository(conn, ctx_b)

    # Tenant A uploads the file twice -> same document row returned
    first = await docs_a.create(
        sha256=digest,
        filename="policy.pdf",
        size_bytes=len(pdf_bytes),
        storage_key=f"originals/{digest.hex()}.pdf",
        created_by=user_a["id"],  # type: ignore[arg-type]
    )
    second = await docs_a.create(
        sha256=digest,
        filename="policy_copy.pdf",
        size_bytes=len(pdf_bytes),
        storage_key=f"originals/{digest.hex()}.pdf",
        created_by=user_a["id"],  # type: ignore[arg-type]
    )
    assert first["id"] == second["id"]

    # Tenant B uploads the exact same bytes -> gets its OWN isolated document (no cross-tenant leak)
    doc_b = await docs_b.create(
        sha256=digest,
        filename="policy.pdf",
        size_bytes=len(pdf_bytes),
        storage_key=f"originals/{digest.hex()}.pdf",
        created_by=user_b["id"],  # type: ignore[arg-type]
    )
    assert doc_b["id"] != first["id"]

    # Cross-tenant read returns None
    assert await docs_b.get_by_id(first["id"]) is None

    # Composite FK blocks Tenant B's batch item from pointing at Tenant A's document
    batch_b = await BatchRepository(conn, ctx_b).create_batch(user_b["id"])  # type: ignore[arg-type]
    with pytest.raises(IntegrityError):
        async with conn.begin_nested():
            await BatchRepository(conn, ctx_b).add_item(
                batch_id=batch_b["id"],
                filename="cross.pdf",
                document_id=first["id"],
                outcome="duplicate",
            )


async def test_stages_pages_and_dead_letter_lifecycle(conn: AsyncConnection) -> None:
    ctx, user = await _seed_tenant_user(conn, f"gamma-{uuid4().hex[:6]}")
    docs = DocumentRepository(conn, ctx)
    stages = StageRepository(conn, ctx)
    dlq = DeadLetterRepository(conn, ctx)

    pdf_bytes = _make_pdf_bytes(["Clause 1 text content for extraction test."])
    digest = hashlib.sha256(pdf_bytes).digest()
    doc = await docs.create(
        sha256=digest,
        filename="claim_policy.pdf",
        size_bytes=len(pdf_bytes),
        storage_key=f"originals/{digest.hex()}.pdf",
        created_by=user["id"],  # type: ignore[arg-type]
    )
    doc_id = doc["id"]

    # Stage transitions: running -> done
    s1 = await stages.mark_running(doc_id, "extract_persist")
    assert s1["attempt"] == 1
    assert s1["status"] == "running"

    await docs.replace_pages(
        doc_id,
        [
            {
                "page_no": 1,
                "text": "Clause 1 text content for extraction test.",
                "text_source": "native",
                "ocr_provider": None,
                "char_count": 42,
                "confidence": None,
            }
        ],
    )
    await stages.mark_done(doc_id, "extract_persist", provider="native", pages_processed=1)
    done_stage = await stages.get_stage(doc_id, "extract_persist")
    assert done_stage is not None
    assert done_stage["status"] == "done"
    assert len(await docs.list_pages(doc_id)) == 1

    # Dead-letter creation and admin resolution
    dl_entry = await dlq.record(
        document_id=doc_id,
        stage="extract_persist",
        error_code="TimeoutError",
        error_detail="OCR upstream timed out",
        attempts=4,
    )
    assert dl_entry["resolved_at"] is None
    assert await dlq.mark_resolved(dl_entry["id"], user["id"]) is True  # type: ignore[arg-type]
    assert await dlq.mark_resolved(dl_entry["id"], user["id"]) is False  # type: ignore[arg-type]