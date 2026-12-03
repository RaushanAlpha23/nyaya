"""Tenant-scoped repositories for documents, batches, stages, pages, and dead letters."""

from decimal import Decimal
from typing import Any
from uuid import UUID

from nyaya.repositories.base import TenantRepository

_DOC_COLUMNS = (
    "id, tenant_id, sha256, filename, size_bytes, page_count, storage_key, "
    "status, created_by, created_at"
)
_BATCH_COLUMNS = "id, tenant_id, created_by, status, created_at"
_ITEM_COLUMNS = "id, tenant_id, batch_id, filename, document_id, outcome, reason_code, created_at"
_STAGE_COLUMNS = (
    "id, tenant_id, document_id, stage, status, attempt, started_at, finished_at, "
    "error_code, provider, pages_processed, cost_usd"
)
_DEAD_LETTER_COLUMNS = (
    "id, tenant_id, document_id, stage, error_code, error_detail, attempts, "
    "created_at, resolved_at, resolved_by"
)


class DocumentRepository(TenantRepository):
    async def get_by_id(self, document_id: UUID) -> dict[str, Any] | None:
        return await self.fetch_one(
            f"select {_DOC_COLUMNS} from documents where tenant_id = :tenant_id and id = :doc_id",
            doc_id=document_id,
        )

    async def get_by_sha256(self, sha256: bytes) -> dict[str, Any] | None:
        """Per-tenant deduplication lookup on (tenant_id, sha256)."""
        return await self.fetch_one(
            f"select {_DOC_COLUMNS} from documents "
            "where tenant_id = :tenant_id and sha256 = :sha256",
            sha256=sha256,
        )

    async def create(
        self,
        *,
        sha256: bytes,
        filename: str,
        size_bytes: int,
        storage_key: str,
        created_by: UUID,
        page_count: int | None = None,
        status: str = "received",
    ) -> dict[str, Any]:
        row = await self.fetch_one(
            f"""
            insert into documents
                (tenant_id, sha256, filename, size_bytes, page_count, storage_key,
                 status, created_by)
            values
                (:tenant_id, :sha256, :filename, :size_bytes, :page_count, :storage_key,
                 :status, :created_by)
            on conflict (tenant_id, sha256) do nothing
            returning {_DOC_COLUMNS}
            """,
            sha256=sha256,
            filename=filename,
            size_bytes=size_bytes,
            page_count=page_count,
            storage_key=storage_key,
            status=status,
            created_by=created_by,
        )
        if row is not None:
            return row
        existing = await self.get_by_sha256(sha256)
        assert existing is not None
        return existing

    async def update_status(
        self, document_id: UUID, status: str, *, page_count: int | None = None
    ) -> None:
        if page_count is not None:
            await self.execute(
                """
                update documents set status = :status, page_count = :page_count
                where tenant_id = :tenant_id and id = :doc_id
                """,
                doc_id=document_id,
                status=status,
                page_count=page_count,
            )
        else:
            await self.execute(
                "update documents set status = :status "
                "where tenant_id = :tenant_id and id = :doc_id",
                doc_id=document_id,
                status=status,
            )

    async def replace_pages(self, document_id: UUID, pages: list[dict[str, Any]]) -> None:
        """Idempotently write extracted pages for a document."""
        await self.execute(
            "delete from document_pages where tenant_id = :tenant_id and document_id = :doc_id",
            doc_id=document_id,
        )
        for p in pages:
            await self.execute(
                """
                insert into document_pages
                    (tenant_id, document_id, page_no, text, text_source,
                     ocr_provider, char_count, confidence)
                values
                    (:tenant_id, :doc_id, :page_no, :text, :text_source,
                     :ocr_provider, :char_count, :confidence)
                """,
                doc_id=document_id,
                page_no=p["page_no"],
                text=p["text"],
                text_source=p["text_source"],
                ocr_provider=p.get("ocr_provider"),
                char_count=p["char_count"],
                confidence=p.get("confidence"),
            )

    async def list_pages(self, document_id: UUID) -> list[dict[str, Any]]:
        return await self.fetch_all(
            """
            select tenant_id, document_id, page_no, text, text_source,
                   ocr_provider, char_count, confidence
            from document_pages
            where tenant_id = :tenant_id and document_id = :doc_id
            order by page_no
            """,
            doc_id=document_id,
        )


class BatchRepository(TenantRepository):
    async def create_batch(self, created_by: UUID) -> dict[str, Any]:
        row = await self.fetch_one(
            f"""
            insert into ingestion_batches (tenant_id, created_by)
            values (:tenant_id, :created_by)
            returning {_BATCH_COLUMNS}
            """,
            created_by=created_by,
        )
        assert row is not None
        return row

    async def add_item(
        self,
        *,
        batch_id: UUID,
        filename: str,
        outcome: str,
        document_id: UUID | None = None,
        reason_code: str | None = None,
    ) -> dict[str, Any]:
        row = await self.fetch_one(
            f"""
            insert into batch_items
                (tenant_id, batch_id, filename, document_id, outcome, reason_code)
            values
                (:tenant_id, :batch_id, :filename, :document_id, :outcome, :reason_code)
            returning {_ITEM_COLUMNS}
            """,
            batch_id=batch_id,
            filename=filename,
            document_id=document_id,
            outcome=outcome,
            reason_code=reason_code,
        )
        assert row is not None
        return row

    async def get_batch_with_items(self, batch_id: UUID) -> dict[str, Any] | None:
        batch = await self.fetch_one(
            f"select {_BATCH_COLUMNS} from ingestion_batches "
            "where tenant_id = :tenant_id and id = :batch_id",
            batch_id=batch_id,
        )
        if batch is None:
            return None
        items = await self.fetch_all(
            f"""
            select {_ITEM_COLUMNS} from batch_items
            where tenant_id = :tenant_id and batch_id = :batch_id
            order by created_at, id
            """,
            batch_id=batch_id,
        )
        batch["items"] = items
        return batch


class StageRepository(TenantRepository):
    async def get_stage(self, document_id: UUID, stage: str) -> dict[str, Any] | None:
        return await self.fetch_one(
            f"""
            select {_STAGE_COLUMNS} from document_stages
            where tenant_id = :tenant_id and document_id = :doc_id and stage = :stage
            """,
            doc_id=document_id,
            stage=stage,
        )

    async def mark_running(self, document_id: UUID, stage: str) -> dict[str, Any]:
        row = await self.fetch_one(
            f"""
            insert into document_stages
                (tenant_id, document_id, stage, status, attempt, started_at)
            values
                (:tenant_id, :doc_id, :stage, 'running', 1, now())
            on conflict (document_id, stage) do update
                set status = 'running',
                    attempt = document_stages.attempt + 1,
                    started_at = now(),
                    error_code = null
            returning {_STAGE_COLUMNS}
            """,
            doc_id=document_id,
            stage=stage,
        )
        assert row is not None
        return row

    async def mark_done(
        self,
        document_id: UUID,
        stage: str,
        *,
        provider: str | None = None,
        pages_processed: int = 0,
        cost_usd: Decimal | float = 0,
    ) -> None:
        await self.execute(
            """
            update document_stages
            set status = 'done',
                finished_at = now(),
                provider = :provider,
                pages_processed = :pages_processed,
                cost_usd = :cost_usd
            where tenant_id = :tenant_id and document_id = :doc_id and stage = :stage
            """,
            doc_id=document_id,
            stage=stage,
            provider=provider,
            pages_processed=pages_processed,
            cost_usd=Decimal(str(cost_usd)),
        )

    async def mark_failed(self, document_id: UUID, stage: str, error_code: str) -> None:
        await self.execute(
            """
            update document_stages
            set status = 'failed', finished_at = now(), error_code = :error_code
            where tenant_id = :tenant_id and document_id = :doc_id and stage = :stage
            """,
            doc_id=document_id,
            stage=stage,
            error_code=error_code,
        )


class DeadLetterRepository(TenantRepository):
    async def record(
        self,
        *,
        document_id: UUID,
        stage: str,
        error_code: str,
        error_detail: str | None = None,
        attempts: int = 1,
    ) -> dict[str, Any]:
        row = await self.fetch_one(
            f"""
            insert into dead_letters
                (tenant_id, document_id, stage, error_code, error_detail, attempts)
            values
                (:tenant_id, :doc_id, :stage, :error_code, :error_detail, :attempts)
            returning {_DEAD_LETTER_COLUMNS}
            """,
            doc_id=document_id,
            stage=stage,
            error_code=error_code,
            error_detail=error_detail,
            attempts=attempts,
        )
        assert row is not None
        return row

    async def get_by_id(self, dead_letter_id: UUID) -> dict[str, Any] | None:
        return await self.fetch_one(
            f"""
            select {_DEAD_LETTER_COLUMNS} from dead_letters
            where tenant_id = :tenant_id and id = :dl_id
            """,
            dl_id=dead_letter_id,
        )

    async def mark_resolved(self, dead_letter_id: UUID, resolved_by: UUID) -> bool:
        row = await self.fetch_one(
            """
            update dead_letters
            set resolved_at = now(), resolved_by = :resolved_by
            where tenant_id = :tenant_id and id = :dl_id and resolved_at is null
            returning id
            """,
            dl_id=dead_letter_id,
            resolved_by=resolved_by,
        )
        return row is not None