"""Tenant-scoped API endpoints for policy versions, clause trees, definitions, and tables."""

from datetime import date
from typing import Any
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from nyaya.api.deps import ClaimsDep, SessionDep, TenantDep
from nyaya.repositories.clausetree import ClauseTreeRepository
from nyaya.repositories.documents import DocumentRepository

router = APIRouter(tags=["clausetree"])


class VersionOut(BaseModel):
    id: UUID
    document_id: UUID
    version_label: str
    effective_from: date | None
    effective_to: date | None
    supersedes_version_id: UUID | None
    status: str


class ClauseOut(BaseModel):
    id: UUID
    parent_clause_id: UUID | None
    clause_number: str
    title: str | None
    clause_type: str
    body: str
    page_start: int
    page_end: int
    ordinal: int


class ReferenceOut(BaseModel):
    id: UUID
    source_clause_id: UUID
    target_clause_id: UUID | None
    target_ref_text: str
    relation_type: str


class DefinitionOut(BaseModel):
    id: UUID
    clause_id: UUID
    term: str
    normalized_term: str
    definition_text: str


class TableOut(BaseModel):
    id: UUID
    clause_id: UUID | None
    page_no: int
    table_index: int
    caption: str | None
    headers: list[str]
    rows: list[list[str]]


class ClauseTreeOut(BaseModel):
    version: VersionOut
    clauses: list[ClauseOut]
    references: list[ReferenceOut]
    definitions: list[DefinitionOut]
    tables: list[TableOut]


async def _resolve_version(
    repo: ClauseTreeRepository,
    document_id: UUID,
    as_of: date | None,
) -> dict[str, Any]:
    version = (
        await repo.get_version_at_date(document_id, as_of)
        if as_of is not None
        else await repo.get_latest_version(document_id)
    )
    if version is None:
        raise HTTPException(status_code=404, detail="no matching document version found")
    return version


@router.get("/documents/{document_id}/tree", response_model=ClauseTreeOut)
async def get_document_tree(
    document_id: UUID,
    _claims: ClaimsDep,
    tenant: TenantDep,
    session: SessionDep,
    as_of: date | None = Query(default=None, description="Resolve policy version in force on date"),
) -> ClauseTreeOut:
    docs = DocumentRepository(session.conn, tenant)
    if await docs.get_by_id(document_id) is None:
        raise HTTPException(status_code=404, detail="document not found")

    repo = ClauseTreeRepository(session.conn, tenant)
    version = await _resolve_version(repo, document_id, as_of)
    version_id: UUID = version["id"]

    clauses = await repo.list_clauses(version_id)
    refs = await repo.list_references(version_id)
    defs = await repo.list_definitions(version_id)
    tables = await repo.list_tables(version_id)

    return ClauseTreeOut(
        version=VersionOut(**version),
        clauses=[ClauseOut(**c) for c in clauses],
        references=[ReferenceOut(**r) for r in refs],
        definitions=[DefinitionOut(**d) for d in defs],
        tables=[TableOut(**t) for t in tables],
    )


@router.get("/documents/{document_id}/definitions", response_model=list[DefinitionOut])
async def get_document_definitions(
    document_id: UUID,
    _claims: ClaimsDep,
    tenant: TenantDep,
    session: SessionDep,
    as_of: date | None = Query(default=None),
) -> list[DefinitionOut]:
    docs = DocumentRepository(session.conn, tenant)
    if await docs.get_by_id(document_id) is None:
        raise HTTPException(status_code=404, detail="document not found")

    repo = ClauseTreeRepository(session.conn, tenant)
    version = await _resolve_version(repo, document_id, as_of)
    rows = await repo.list_definitions(version["id"])
    return [DefinitionOut(**row) for row in rows]


@router.get("/documents/{document_id}/tables", response_model=list[TableOut])
async def get_document_tables(
    document_id: UUID,
    _claims: ClaimsDep,
    tenant: TenantDep,
    session: SessionDep,
    as_of: date | None = Query(default=None),
) -> list[TableOut]:
    docs = DocumentRepository(session.conn, tenant)
    if await docs.get_by_id(document_id) is None:
        raise HTTPException(status_code=404, detail="document not found")

    repo = ClauseTreeRepository(session.conn, tenant)
    version = await _resolve_version(repo, document_id, as_of)
    rows = await repo.list_tables(version["id"])
    return [TableOut(**row) for row in rows]