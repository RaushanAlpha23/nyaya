"""Idempotent Celery stage tasks for document ingestion (M2/M3) and periodic maintenance."""

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any
from uuid import UUID

from celery import Task, chain
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from nyaya.clausetree.parser import (
    ParsedDocumentTree,
    extract_pdf_tables,
    parse_pages_to_tree,
)
from nyaya.db import async_url
from nyaya.ingest.celery_app import celery_app
from nyaya.ingest.ocr import get_ocr_provider
from nyaya.ingest.pdf import PdfValidationError, extract_native_pages, validate_pdf
from nyaya.repositories.audit import AuditRepository
from nyaya.repositories.clausetree import ClauseTreeRepository
from nyaya.repositories.documents import (
    DeadLetterRepository,
    DocumentRepository,
    StageRepository,
)
from nyaya.stores.object_store import TenantObjectStore
from nyaya.tenancy import TenantContext

Payload = tuple[str, str]  # (tenant_id_str, document_id_str)


def _run_async[T](coro: Coroutine[Any, Any, T]) -> T:
    """Execute an async coroutine cleanly inside a synchronous Celery worker process."""
    return asyncio.run(coro)


async def _with_conn[T](fn: Callable[[AsyncConnection], Awaitable[T]]) -> T:
    engine = create_async_engine(async_url(), poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            result = await fn(conn)
            await conn.commit()
            return result
    finally:
        await engine.dispose()


async def _record_dead_letter(
    tenant_id: UUID,
    document_id: UUID,
    stage: str,
    error_code: str,
    error_detail: str,
    attempts: int,
) -> None:
    ctx = TenantContext(tenant_id)

    async def _op(conn: AsyncConnection) -> None:
        docs = DocumentRepository(conn, ctx)
        stages = StageRepository(conn, ctx)
        dlq = DeadLetterRepository(conn, ctx)
        audit = AuditRepository(conn, ctx)

        await stages.mark_failed(document_id, stage, error_code)
        await docs.update_status(document_id, "failed")
        await dlq.record(
            document_id=document_id,
            stage=stage,
            error_code=error_code,
            error_detail=error_detail[:1000],
            attempts=attempts,
        )
        await audit.record(
            actor_type="system",
            action="ingest.dead_lettered",
            entity_type="document",
            entity_id=str(document_id),
        )

    await _with_conn(_op)


def enqueue_ingestion_chain(tenant_id: UUID, document_id: UUID) -> str:
    """Dispatch the ingestion Celery chain for a stored document."""
    initial: Payload = (str(tenant_id), str(document_id))
    workflow = chain(
        stage_validate.s(initial),
        stage_extract_and_persist.s(),
        stage_structure_tree.s(),
    )
    async_result = workflow.apply_async()
    return str(async_result.id)


@celery_app.task(bind=True, name="nyaya.ingest.tasks.stage_validate", max_retries=3)
def stage_validate(self: Task, payload: Payload) -> Payload:
    tenant_str, doc_str = payload
    tenant_id, doc_id = UUID(tenant_str), UUID(doc_str)
    ctx = TenantContext(tenant_id)
    stage_name = "validate"

    async def _run() -> None:
        async def _op(conn: AsyncConnection) -> None:
            stages = StageRepository(conn, ctx)
            existing = await stages.get_stage(doc_id, stage_name)
            if existing and existing["status"] == "done":
                return

            await stages.mark_running(doc_id, stage_name)
            docs = DocumentRepository(conn, ctx)
            doc = await docs.get_by_id(doc_id)
            if doc is None:
                raise RuntimeError(f"Document {doc_id} not found")

            store = TenantObjectStore(ctx)
            pdf_bytes = await store.get_bytes(doc["storage_key"])
            page_count = validate_pdf(pdf_bytes)

            await docs.update_status(doc_id, "validated", page_count=page_count)
            await stages.mark_done(doc_id, stage_name, pages_processed=page_count)

        await _with_conn(_op)

    try:
        _run_async(_run())
    except PdfValidationError as exc:
        error_code = exc.code

        async def _reject(conn: AsyncConnection) -> None:
            await StageRepository(conn, ctx).mark_failed(doc_id, stage_name, error_code)
            await DocumentRepository(conn, ctx).update_status(doc_id, "rejected")
            await AuditRepository(conn, ctx).record(
                actor_type="system",
                action="ingest.rejected",
                entity_type="document",
                entity_id=str(doc_id),
            )

        _run_async(_with_conn(_reject))
        raise
    except Exception as exc:
        attempt = self.request.retries + 1
        if self.request.retries >= self.max_retries:
            _run_async(
                _record_dead_letter(
                    tenant_id, doc_id, stage_name, type(exc).__name__, str(exc), attempt
                )
            )
            raise
        raise self.retry(exc=exc, countdown=2**attempt) from exc

    return payload


@celery_app.task(bind=True, name="nyaya.ingest.tasks.stage_extract_and_persist", max_retries=3)
def stage_extract_and_persist(self: Task, payload: Payload) -> Payload:
    tenant_str, doc_str = payload
    tenant_id, doc_id = UUID(tenant_str), UUID(doc_str)
    ctx = TenantContext(tenant_id)
    stage_name = "extract_persist"

    async def _run() -> None:
        async def _op(conn: AsyncConnection) -> None:
            stages = StageRepository(conn, ctx)
            existing = await stages.get_stage(doc_id, stage_name)
            if existing and existing["status"] == "done":
                return

            await stages.mark_running(doc_id, stage_name)
            docs = DocumentRepository(conn, ctx)
            await docs.update_status(doc_id, "processing")

            doc = await docs.get_by_id(doc_id)
            if doc is None:
                raise RuntimeError(f"Document {doc_id} not found")

            store = TenantObjectStore(ctx)
            pdf_bytes = await store.get_bytes(doc["storage_key"])

            native_map, scanned_pages = await asyncio.to_thread(extract_native_pages, pdf_bytes)
            ocr_provider = get_ocr_provider()
            ocr_results = await ocr_provider.ocr_pages(pdf_bytes, scanned_pages)

            total_cost = sum(r.cost_usd for r in ocr_results)
            ocr_by_page = {r.page_no: r for r in ocr_results}

            for r in ocr_results:
                if r.raw_payload is not None:
                    raw_rel = f"ocr_raw/{doc['sha256'].hex()}_{ocr_provider.name}.json"
                    await store.put_bytes(raw_rel, r.raw_payload, content_type="application/json")

            page_rows: list[dict[str, Any]] = []
            total_pages = int(doc["page_count"] or (len(native_map) + len(scanned_pages)))
            for page_no in range(1, total_pages + 1):
                if page_no in native_map:
                    txt = native_map[page_no]
                    page_rows.append(
                        {
                            "page_no": page_no,
                            "text": txt,
                            "text_source": "native",
                            "ocr_provider": None,
                            "char_count": len(txt),
                            "confidence": None,
                        }
                    )
                else:
                    ocr_res = ocr_by_page.get(page_no)
                    txt = ocr_res.text if ocr_res else ""
                    page_rows.append(
                        {
                            "page_no": page_no,
                            "text": txt,
                            "text_source": "ocr",
                            "ocr_provider": ocr_provider.name,
                            "char_count": len(txt),
                            "confidence": ocr_res.confidence if ocr_res else None,
                        }
                    )

            await docs.replace_pages(doc_id, page_rows)
            await stages.mark_done(
                doc_id,
                stage_name,
                provider=ocr_provider.name if scanned_pages else "native",
                pages_processed=total_pages,
                cost_usd=total_cost,
            )

        await _with_conn(_op)

    try:
        _run_async(_run())
    except Exception as exc:
        attempt = self.request.retries + 1
        if self.request.retries >= self.max_retries:
            _run_async(
                _record_dead_letter(
                    tenant_id, doc_id, stage_name, type(exc).__name__, str(exc), attempt
                )
            )
            raise
        raise self.retry(exc=exc, countdown=2**attempt) from exc

    return payload


@celery_app.task(bind=True, name="nyaya.ingest.tasks.stage_structure_tree", max_retries=3)
def stage_structure_tree(self: Task, payload: Payload) -> Payload:
    tenant_str, doc_str = payload
    tenant_id, doc_id = UUID(tenant_str), UUID(doc_str)
    ctx = TenantContext(tenant_id)
    stage_name = "structure_tree"

    async def _run() -> None:
        async def _op(conn: AsyncConnection) -> None:
            stages = StageRepository(conn, ctx)
            existing = await stages.get_stage(doc_id, stage_name)
            if existing and existing["status"] == "done":
                return

            await stages.mark_running(doc_id, stage_name)
            docs = DocumentRepository(conn, ctx)
            doc = await docs.get_by_id(doc_id)
            if doc is None:
                raise RuntimeError(f"Document {doc_id} not found")

            pages = await docs.list_pages(doc_id)
            page_pairs = [(int(p["page_no"]), str(p["text"])) for p in pages]
            parsed = parse_pages_to_tree(page_pairs)

            store = TenantObjectStore(ctx)
            pdf_bytes = await store.get_bytes(doc["storage_key"])
            tables = await asyncio.to_thread(extract_pdf_tables, pdf_bytes, parsed.clauses)

            full_tree = ParsedDocumentTree(
                clauses=parsed.clauses,
                references=parsed.references,
                definitions=parsed.definitions,
                tables=tables,
            )
            await ClauseTreeRepository(conn, ctx).publish_version(
                document_id=doc_id,
                version_label="v1",
                tree=full_tree,
            )
            await docs.update_status(doc_id, "ready")
            await stages.mark_done(
                doc_id, stage_name, provider="clausetree", pages_processed=len(pages)
            )
            await AuditRepository(conn, ctx).record(
                actor_type="system",
                action="ingest.structured",
                entity_type="document",
                entity_id=str(doc_id),
            )

        await _with_conn(_op)

    try:
        _run_async(_run())
    except Exception as exc:
        attempt = self.request.retries + 1
        if self.request.retries >= self.max_retries:
            _run_async(
                _record_dead_letter(
                    tenant_id, doc_id, stage_name, type(exc).__name__, str(exc), attempt
                )
            )
            raise
        raise self.retry(exc=exc, countdown=2**attempt) from exc

    return payload


@celery_app.task(name="nyaya.ingest.tasks.cleanup_expired_refresh_tokens")
def cleanup_expired_refresh_tokens() -> int:
    """Periodic job: delete refresh tokens expired for more than 24 hours."""

    async def _cleanup() -> int:
        async def _op(conn: AsyncConnection) -> int:
            res = await conn.execute(
                text(
                    "delete from refresh_tokens "
                    "where expires_at < now() - interval '24 hours'"
                )
            )
            return int(res.rowcount or 0)

        return await _with_conn(_op)

    return _run_async(_cleanup())