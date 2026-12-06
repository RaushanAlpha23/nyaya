"""clausetree tables: versions, clauses, references, definitions, tables

Revision ID: 0005
Revises: 0004
"""

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    create table document_versions (
        id                    uuid primary key default gen_random_uuid(),
        tenant_id             uuid not null,
        document_id           uuid not null,
        version_label         text not null,
        effective_from        date,
        effective_to          date,
        supersedes_version_id uuid,
        status                text not null default 'published'
                              check (status in ('draft', 'published', 'superseded')),
        created_at            timestamptz not null default now(),
        unique (tenant_id, id),
        unique (tenant_id, document_id, version_label),
        foreign key (tenant_id, document_id) references documents (tenant_id, id),
        foreign key (tenant_id, supersedes_version_id)
            references document_versions (tenant_id, id),
        check (effective_to is null or effective_from is null or effective_to >= effective_from)
    )
    """)
    op.execute(
        "create index ix_doc_versions_tenant_doc_dates "
        "on document_versions (tenant_id, document_id, effective_from, effective_to)"
    )

    op.execute("""
    create table clauses (
        id               uuid primary key default gen_random_uuid(),
        tenant_id        uuid not null,
        version_id       uuid not null,
        parent_clause_id uuid,
        clause_number    text not null,
        title            text,
        clause_type      text not null default 'general'
                         check (clause_type in (
                            'general', 'coverage', 'exclusion',
                            'condition', 'definition', 'schedule'
                         )),
        body             text not null,
        page_start       int not null check (page_start >= 1),
        page_end         int not null check (page_end >= page_start),
        ordinal          int not null check (ordinal >= 0),
        unique (tenant_id, id),
        unique (tenant_id, version_id, clause_number),
        foreign key (tenant_id, version_id) references document_versions (tenant_id, id),
        foreign key (tenant_id, parent_clause_id) references clauses (tenant_id, id)
    )
    """)
    op.execute(
        "create index ix_clauses_tenant_version_ordinal on clauses (tenant_id, version_id, ordinal)"
    )

    op.execute("""
    create table clause_references (
        id               uuid primary key default gen_random_uuid(),
        tenant_id        uuid not null,
        version_id       uuid not null,
        source_clause_id uuid not null,
        target_clause_id uuid,
        target_ref_text  text not null,
        relation_type    text not null default 'cites'
                         check (relation_type in ('cites', 'subject_to', 'overrides', 'defines')),
        foreign key (tenant_id, version_id) references document_versions (tenant_id, id),
        foreign key (tenant_id, source_clause_id) references clauses (tenant_id, id),
        foreign key (tenant_id, target_clause_id) references clauses (tenant_id, id)
    )
    """)
    op.execute(
        "create index ix_clause_refs_tenant_source "
        "on clause_references (tenant_id, source_clause_id)"
    )
    op.execute(
        "create index ix_clause_refs_tenant_target "
        "on clause_references (tenant_id, target_clause_id) where target_clause_id is not null"
    )

    op.execute("""
    create table definitions (
        id               uuid primary key default gen_random_uuid(),
        tenant_id        uuid not null,
        version_id       uuid not null,
        clause_id        uuid not null,
        term             text not null,
        normalized_term  text not null check (normalized_term = lower(normalized_term)),
        definition_text  text not null,
        unique (tenant_id, version_id, normalized_term),
        foreign key (tenant_id, version_id) references document_versions (tenant_id, id),
        foreign key (tenant_id, clause_id) references clauses (tenant_id, id)
    )
    """)
    op.execute(
        "create index ix_definitions_tenant_term on definitions (tenant_id, normalized_term)"
    )

    op.execute("""
    create table document_tables (
        id          uuid primary key default gen_random_uuid(),
        tenant_id   uuid not null,
        version_id  uuid not null,
        clause_id   uuid,
        page_no     int not null check (page_no >= 1),
        table_index int not null check (table_index >= 0),
        caption     text,
        headers     jsonb not null default '[]'::jsonb,
        rows        jsonb not null default '[]'::jsonb,
        unique (tenant_id, version_id, page_no, table_index),
        foreign key (tenant_id, version_id) references document_versions (tenant_id, id),
        foreign key (tenant_id, clause_id) references clauses (tenant_id, id)
    )
    """)
    op.execute(
        "create index ix_doc_tables_tenant_version on document_tables (tenant_id, version_id)"
    )


def downgrade() -> None:
    op.execute("drop table document_tables")
    op.execute("drop table definitions")
    op.execute("drop table clause_references")
    op.execute("drop table clauses")
    op.execute("drop table document_versions")