"""Document intake, batch status, page inspection, and admin dead-letter retry endpoints."""

import asyncio
import hashlib
from typing import Annotated, Any
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from pydantic import BaseModel

from nyaya.api.cookies import FINGERPRINT_COOKIE
from nyaya.api.deps import ClaimsDep, RequestIdDep, SessionDep, TenantDep, require_role
from nyaya.auth.tokens import AccessClaims, TokenError, decode_access_token
from nyaya.config import get_settings
from nyaya.ingest.tasks import enqueue_ingestion_chain
from nyaya.repositories.audit import AuditRepository
from nyaya.repositories.documents import (
    BatchRepository,
    DeadLetterRepository,
    DocumentRepository,
    StageRepository,
)
from nyaya.stores.object_store import TenantObjectStore
from nyaya.tenancy import TenantContext

router = APIRouter(tags=["documents"])

_CHUNK_SIZE = 1024 * 1024  # 1 MiB streaming read chunks


class BatchItemOut(BaseModel):
    id: UUID
    filename: str
    document_id: UUID | None
    outcome: str
    reason_code: str | None


class BatchOut(BaseModel):
    id: UUID
    status: str
    items: list[BatchItemOut]


class DocumentOut(BaseModel):
    id: UUID
    filename: str
    size_bytes: int
    page_count: int | None
    status: str


class DocumentPageOut(BaseModel):
    page_no: int
    text: str
    text_source: str
    ocr_provider: str | None
    char_count: int
    confidence: float | None


async def _read_bounded(upload: UploadFile, max_bytes: int) -> tuple[bytes, bytes] | None:
    """Read an upload up to max_bytes while computing SHA-256. Returns None if oversized."""
    hasher = hashlib.sha256()
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(_CHUNK_SIZE)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            return None
        hasher.update(chunk)
        chunks.append(chunk)
    return b"".join(chunks), hasher.digest()


@router.post("/documents", response_model=BatchOut, status_code=202)
async def upload_documents(
    files: Annotated[list[UploadFile], File(...)],
    claims: Annotated[AccessClaims, Depends(require_role("adjudicator", "admin"))],
    tenant: TenantDep,
    session: SessionDep,
    request_id: RequestIdDep,
) -> BatchOut:
    if not files:
        raise HTTPException(status_code=400, detail="at least one file is required")

    max_bytes = get_settings().upload_max_mb * 1024 * 1024
    batches = BatchRepository(session.conn, tenant)
    docs = DocumentRepository(session.conn, tenant)
    audit = AuditRepository(session.conn, tenant)
    store = TenantObjectStore(tenant)

    batch = await batches.create_batch(created_by=claims.user_id)
    batch_id: UUID = batch["id"]
    to_enqueue: list[UUID] = []
    items_out: list[BatchItemOut] = []

    for upload in files:
        filename = (upload.filename or "unnamed.pdf")[:255]
        read_res = await _read_bounded(upload, max_bytes)
        if read_res is None:
            item = await batches.add_item(
                batch_id=batch_id,
                filename=filename,
                outcome="rejected",
                reason_code="file_too_large",
            )
            await audit.record(
                actor_type="user",
                actor_user_id=claims.user_id,
                action="ingest.rejected",
                entity_type="batch_item",
                entity_id=str(item["id"]),
                request_id=request_id,
            )
            items_out.append(BatchItemOut(**item))
            continue

        raw_bytes, digest = read_res
        if len(raw_bytes) == 0 or not raw_bytes.startswith(b"%PDF-"):
            item = await batches.add_item(
                batch_id=batch_id,
                filename=filename,
                outcome="rejected",
                reason_code="invalid_magic_bytes",
            )
            await audit.record(
                actor_type="user",
                actor_user_id=claims.user_id,
                action="ingest.rejected",
                entity_type="batch_item",
                entity_id=str(item["id"]),
                request_id=request_id,
            )
            items_out.append(BatchItemOut(**item))
            continue

        existing = await docs.get_by_sha256(digest)
        if existing is not None:
            item = await batches.add_item(
                batch_id=batch_id,
                filename=filename,
                document_id=existing["id"],
                outcome="duplicate",
            )
            items_out.append(BatchItemOut(**item))
            continue

        rel_key = f"originals/{digest.hex()}.pdf"
        await store.put_bytes(rel_key, raw_bytes, content_type="application/pdf")

        doc = await docs.create(
            sha256=digest,
            filename=filename,
            size_bytes=len(raw_bytes),
            storage_key=rel_key,
            created_by=claims.user_id,
        )
        doc_id: UUID = doc["id"]
        item = await batches.add_item(
            batch_id=batch_id,
            filename=filename,
            document_id=doc_id,
            outcome="new",
        )
        await audit.record(
            actor_type="user",
            actor_user_id=claims.user_id,
            action="ingest.uploaded",
            entity_type="document",
            entity_id=str(doc_id),
            request_id=request_id,
        )
        to_enqueue.append(doc_id)
        items_out.append(BatchItemOut(**item))

    await session.commit()

    for doc_id in to_enqueue:
        enqueue_ingestion_chain(tenant.tenant_id, doc_id)

    return BatchOut(id=batch_id, status=batch["status"], items=items_out)


@router.get("/batches/{batch_id}", response_model=BatchOut)
async def get_batch(
    batch_id: UUID,
    _claims: ClaimsDep,
    tenant: TenantDep,
    session: SessionDep,
) -> BatchOut:
    batch = await BatchRepository(session.conn, tenant).get_batch_with_items(batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail="batch not found")
    return BatchOut(
        id=batch["id"],
        status=batch["status"],
        items=[BatchItemOut(**row) for row in batch["items"]],
    )


@router.get("/documents/{document_id}", response_model=DocumentOut)
async def get_document(
    document_id: UUID,
    _claims: ClaimsDep,
    tenant: TenantDep,
    session: SessionDep,
) -> DocumentOut:
    doc = await DocumentRepository(session.conn, tenant).get_by_id(document_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="document not found")
    return DocumentOut(**doc)


@router.get("/documents/{document_id}/pages", response_model=list[DocumentPageOut])
async def get_document_pages(
    document_id: UUID,
    _claims: ClaimsDep,
    tenant: TenantDep,
    session: SessionDep,
) -> list[DocumentPageOut]:
    docs = DocumentRepository(session.conn, tenant)
    if await docs.get_by_id(document_id) is None:
        raise HTTPException(status_code=404, detail="document not found")
    rows = await docs.list_pages(document_id)
    return [DocumentPageOut(**row) for row in rows]


@router.post("/dead-letters/{dead_letter_id}/retry", status_code=202)
async def retry_dead_letter(
    dead_letter_id: UUID,
    claims: Annotated[AccessClaims, Depends(require_role("admin"))],
    tenant: TenantDep,
    session: SessionDep,
    request_id: RequestIdDep,
) -> dict[str, Any]:
    dlq = DeadLetterRepository(session.conn, tenant)
    entry = await dlq.get_by_id(dead_letter_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="dead letter not found")
    if entry["resolved_at"] is not None:
        raise HTTPException(status_code=409, detail="dead letter already resolved")

    doc_id: UUID = entry["document_id"]
    await dlq.mark_resolved(dead_letter_id, claims.user_id)
    await DocumentRepository(session.conn, tenant).update_status(doc_id, "received")
    await StageRepository(session.conn, tenant).execute(
        """
        update document_stages set status = 'pending', error_code = null
        where tenant_id = :tenant_id and document_id = :doc_id and status = 'failed'
        """,
        doc_id=doc_id,
    )
    await AuditRepository(session.conn, tenant).record(
        actor_type="user",
        actor_user_id=claims.user_id,
        action="ingest.dead_letter_retried",
        entity_type="dead_letter",
        entity_id=str(dead_letter_id),
        request_id=request_id,
    )
    await session.commit()

    task_id = enqueue_ingestion_chain(tenant.tenant_id, doc_id)
    return {"status": "requeued", "document_id": str(doc_id), "task_id": task_id}

def _extract_ws_token(websocket: WebSocket) -> str | None:
    """Read Bearer token from Authorization header or Sec-WebSocket-Protocol ('bearer, <jwt>')."""
    auth_header = websocket.headers.get("authorization", "")
    scheme, _, token = auth_header.partition(" ")
    if scheme.lower() == "bearer" and token:
        return token
    proto_header = websocket.headers.get("sec-websocket-protocol", "")
    parts = [p.strip() for p in proto_header.split(",") if p.strip()]
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1]
    return None


@router.websocket("/batches/{batch_id}/events")
async def batch_events(websocket: WebSocket, batch_id: UUID) -> None:
    token = _extract_ws_token(websocket)
    fingerprint = websocket.cookies.get(FINGERPRINT_COOKIE)
    if not token or not fingerprint:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    try:
        claims = decode_access_token(token, fingerprint)
    except TokenError:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    tenant = TenantContext(claims.tenant_id)
    subprotocol = "bearer" if "sec-websocket-protocol" in websocket.headers else None
    await websocket.accept(subprotocol=subprotocol)

    engine = websocket.app.state.engine
    last_snapshot: str | None = None
    terminal_doc_statuses = {"ready", "failed", "rejected"}

    try:
        while True:
            async with engine.connect() as conn:
                batch = await BatchRepository(conn, tenant).get_batch_with_items(batch_id)
                if batch is None:
                    await websocket.send_json({"error": "batch not found"})
                    await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
                    return

                docs = DocumentRepository(conn, tenant)
                enriched_items: list[dict[str, Any]] = []
                all_done = True

                for item in batch["items"]:
                    doc_status: str | None = None
                    if item["document_id"] is not None:
                        doc = await docs.get_by_id(item["document_id"])
                        doc_status = doc["status"] if doc else None
                    if item["outcome"] == "new" and doc_status not in terminal_doc_statuses:
                        all_done = False
                    enriched_items.append(
                        {
                            "id": str(item["id"]),
                            "filename": item["filename"],
                            "outcome": item["outcome"],
                            "reason_code": item["reason_code"],
                            "document_id": (
                                str(item["document_id"]) if item["document_id"] else None
                            ),
                            "document_status": doc_status,
                        }
                    )

            payload = {
                "batch_id": str(batch_id),
                "status": "completed" if all_done else batch["status"],
                "items": enriched_items,
            }
            snapshot = str(payload)
            if snapshot != last_snapshot:
                await websocket.send_json(payload)
                last_snapshot = snapshot

            if all_done:
                await websocket.close(code=status.WS_1000_NORMAL_CLOSURE)
                return

            await asyncio.sleep(1.0)
    except WebSocketDisconnect:
        return