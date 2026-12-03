# ADR 005: Celery + Redis Queue, Pluggable OCR, and Per-Tenant Deduplication

- **Status:** Accepted
- **Date:** 2026-11-26

## Context

M2 introduces asynchronous document ingestion (intake, validation, classification, text/OCR extraction, and persistence). OCR and PDF parsing are CPU- or network-bound and can take tens of seconds per document, so they cannot run inside FastAPI request handlers. Additionally, multi-tenant document deduplication must prevent cross-tenant information leaks, and OCR costs must remain zero by default while allowing paid cloud OCR upgrades.

## Decisions

1. **Celery + Redis with Late Acknowledgment:** Ingestion runs as a Celery chain of idempotent stage tasks over the existing Redis broker (`task_acks_late = True`, `task_reject_on_worker_lost = True`, `worker_prefetch_multiplier = 1`). Every stage checks `document_stages` and skips if already `done`, ensuring redelivered tasks after a worker kill are safe.
2. **Pluggable `OcrProvider` Interface:** `NYAYA_OCR_PROVIDER` defaults to `tesseract` (local, zero cost, data stays local) with optional `mistral` and `google_docai` adapters. Only pages without native selectable text are sent to OCR, bounded by `NYAYA_OCR_MAX_PAGES_PER_DOC` and `NYAYA_OCR_MONTHLY_BUDGET_USD`.
3. **Per-Tenant SHA-256 Deduplication:** Documents are deduplicated on `(tenant_id, sha256)`. Cross-tenant deduplication is explicitly rejected because confirming an existing hash would leak to Tenant B that Tenant A uploaded the same file.

## Consequences

- Every stage task must be strictly idempotent before enabling `task_acks_late`.
- Raw vendor OCR payloads are stored in MinIO/S3 (`tenant_id/sha256/...`), while Postgres stores only clean extracted page text and stage cost metadata.