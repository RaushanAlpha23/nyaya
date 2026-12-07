"""Tenant-scoped repository for document versions, clause trees, references, definitions, tables."""

import json
from datetime import date
from typing import Any
from uuid import UUID

from nyaya.clausetree.parser import ParsedDocumentTree
from nyaya.repositories.base import TenantRepository

_VERSION_COLUMNS = (
    "id, tenant_id, document_id, version_label, effective_from, effective_to, "
    "supersedes_version_id, status, created_at"
)
_CLAUSE_COLUMNS = (
    "id, tenant_id, version_id, parent_clause_id, clause_number, title, "
    "clause_type, body, page_start, page_end, ordinal"
)


class ClauseTreeRepository(TenantRepository):
    async def publish_version(
        self,
        *,
        document_id: UUID,
        version_label: str,
        tree: ParsedDocumentTree,
        effective_from: date | None = None,
        effective_to: date | None = None,
        supersedes_version_id: UUID | None = None,
    ) -> dict[str, Any]:
        """Persist a complete versioned clause tree (idempotent per document_id + version_label)."""
        existing = await self.fetch_one(
            f"""
            select {_VERSION_COLUMNS} from document_versions
            where tenant_id = :tenant_id and document_id = :doc_id and version_label = :label
            """,
            doc_id=document_id,
            label=version_label,
        )
        if existing is not None:
            return existing

        if supersedes_version_id is not None:
            await self.execute(
                """
                update document_versions set status = 'superseded'
                where tenant_id = :tenant_id and id = :sup_id
                """,
                sup_id=supersedes_version_id,
            )

        version = await self.fetch_one(
            f"""
            insert into document_versions
                (tenant_id, document_id, version_label, effective_from, effective_to,
                 supersedes_version_id, status)
            values
                (:tenant_id, :doc_id, :label, :eff_from, :eff_to, :sup_id, 'published')
            returning {_VERSION_COLUMNS}
            """,
            doc_id=document_id,
            label=version_label,
            eff_from=effective_from,
            eff_to=effective_to,
            sup_id=supersedes_version_id,
        )
        assert version is not None
        version_id: UUID = version["id"]

        clause_id_by_num: dict[str, UUID] = {}
        for clause in tree.clauses:
            parent_id = (
                clause_id_by_num.get(clause.parent_clause_number)
                if clause.parent_clause_number
                else None
            )
            inserted = await self.fetch_one(
                """
                insert into clauses
                    (tenant_id, version_id, parent_clause_id, clause_number, title,
                     clause_type, body, page_start, page_end, ordinal)
                values
                    (:tenant_id, :version_id, :parent_id, :num, :title,
                     :ctype, :body, :p_start, :p_end, :ordinal)
                returning id
                """,
                version_id=version_id,
                parent_id=parent_id,
                num=clause.clause_number,
                title=clause.title,
                ctype=clause.clause_type,
                body=clause.body,
                p_start=clause.page_start,
                p_end=clause.page_end,
                ordinal=clause.ordinal,
            )
            assert inserted is not None
            clause_id_by_num[clause.clause_number] = inserted["id"]

        for ref in tree.references:
            source_id = clause_id_by_num.get(ref.source_clause_number)
            if source_id is None:
                continue
            target_id = clause_id_by_num.get(ref.target_clause_number)
            await self.execute(
                """
                insert into clause_references
                    (tenant_id, version_id, source_clause_id, target_clause_id,
                     target_ref_text, relation_type)
                values
                    (:tenant_id, :version_id, :src_id, :tgt_id, :ref_text, :rel_type)
                """,
                version_id=version_id,
                src_id=source_id,
                tgt_id=target_id,
                ref_text=ref.target_ref_text,
                rel_type=ref.relation_type,
            )

        for defn in tree.definitions:
            clause_id = clause_id_by_num.get(defn.clause_number)
            if clause_id is None:
                continue
            await self.execute(
                """
                insert into definitions
                    (tenant_id, version_id, clause_id, term, normalized_term, definition_text)
                values
                    (:tenant_id, :version_id, :clause_id, :term, :norm_term, :def_text)
                on conflict (tenant_id, version_id, normalized_term) do nothing
                """,
                version_id=version_id,
                clause_id=clause_id,
                term=defn.term,
                norm_term=defn.normalized_term,
                def_text=defn.definition_text,
            )

        for tab in tree.tables:
            enclosing_id = clause_id_by_num.get(tab.clause_number) if tab.clause_number else None
            await self.execute(
                """
                insert into document_tables
                    (tenant_id, version_id, clause_id, page_no, table_index,
                     caption, headers, rows)
                values
                    (:tenant_id, :version_id, :clause_id, :page_no, :table_index,
                     :caption, cast(:headers as jsonb), cast(:rows as jsonb))
                """,
                version_id=version_id,
                clause_id=enclosing_id,
                page_no=tab.page_no,
                table_index=tab.table_index,
                caption=tab.caption,
                headers=json.dumps(tab.headers),
                rows=json.dumps(tab.rows),
            )

        return version

    async def get_latest_version(self, document_id: UUID) -> dict[str, Any] | None:
        return await self.fetch_one(
            f"""
            select {_VERSION_COLUMNS} from document_versions
            where tenant_id = :tenant_id and document_id = :doc_id
            order by created_at desc
            limit 1
            """,
            doc_id=document_id,
        )

    async def get_version_at_date(
        self, document_id: UUID, as_of: date
    ) -> dict[str, Any] | None:
        """Select the policy version in force on `as_of` (e.g., date of loss)."""
        return await self.fetch_one(
            f"""
            select {_VERSION_COLUMNS} from document_versions
            where tenant_id = :tenant_id
              and document_id = :doc_id
              and (effective_from is null or effective_from <= :as_of)
              and (effective_to is null or effective_to >= :as_of)
            order by effective_from desc nulls last, created_at desc
            limit 1
            """,
            doc_id=document_id,
            as_of=as_of,
        )

    async def list_clauses(self, version_id: UUID) -> list[dict[str, Any]]:
        return await self.fetch_all(
            f"""
            select {_CLAUSE_COLUMNS} from clauses
            where tenant_id = :tenant_id and version_id = :version_id
            order by ordinal
            """,
            version_id=version_id,
        )

    async def list_references(self, version_id: UUID) -> list[dict[str, Any]]:
        return await self.fetch_all(
            """
            select id, tenant_id, version_id, source_clause_id, target_clause_id,
                   target_ref_text, relation_type
            from clause_references
            where tenant_id = :tenant_id and version_id = :version_id
            """,
            version_id=version_id,
        )

    async def list_definitions(self, version_id: UUID) -> list[dict[str, Any]]:
        return await self.fetch_all(
            """
            select id, tenant_id, version_id, clause_id, term, normalized_term, definition_text
            from definitions
            where tenant_id = :tenant_id and version_id = :version_id
            order by normalized_term
            """,
            version_id=version_id,
        )

    async def list_tables(self, version_id: UUID) -> list[dict[str, Any]]:
        return await self.fetch_all(
            """
            select id, tenant_id, version_id, clause_id, page_no, table_index,
                   caption, headers, rows
            from document_tables
            where tenant_id = :tenant_id and version_id = :version_id
            order by page_no, table_index
            """,
            version_id=version_id,
        )