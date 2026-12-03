"""ingestion tables: documents, batches, stages, pages, dead letters

Revision ID: 0004
Revises: 0003
"""

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    create table documents (
        id            uuid primary key default gen_random_uuid(),
        tenant_id     uuid not null references tenants (id),
        sha256        bytea not null,
        filename      text not null,
        size_bytes    bigint not null check (size_bytes > 0),
        page_count    int check (page_count is null or page_count > 0),
        storage_key   text not null,
        status        text not null default 'received'
                      check (status in ('received', 'validated', 'processing',
                                        'ready', 'failed', 'rejected')),
        created_by    uuid not null,
        created_at    timestamptz not null default now(),
        unique (tenant_id, sha256),
        unique (tenant_id, id),
        foreign key (tenant_id, created_by) references users (tenant_id, id)
    )
    """)
    op.execute("create index ix_documents_tenant_status on documents (tenant_id, status)")

    op.execute("""
    create table ingestion_batches (
        id            uuid primary key default gen_random_uuid(),
        tenant_id     uuid not null references tenants (id),
        created_by    uuid not null,
        status        text not null default 'processing'
                      check (status in ('processing', 'completed', 'partial_failure', 'failed')),
        created_at    timestamptz not null default now(),
        unique (tenant_id, id),
        foreign key (tenant_id, created_by) references users (tenant_id, id)
    )
    """)
    op.execute(
        "create index ix_ingestion_batches_tenant_created "
        "on ingestion_batches (tenant_id, created_at desc)"
    )

    op.execute("""
    create table batch_items (
        id            uuid primary key default gen_random_uuid(),
        tenant_id     uuid not null,
        batch_id      uuid not null,
        filename      text not null,
        document_id   uuid,
        outcome       text not null default 'pending'
                      check (outcome in ('pending', 'new', 'duplicate', 'rejected')),
        reason_code   text,
        created_at    timestamptz not null default now(),
        foreign key (tenant_id, batch_id) references ingestion_batches (tenant_id, id),
        foreign key (tenant_id, document_id) references documents (tenant_id, id)
    )
    """)
    op.execute("create index ix_batch_items_tenant_batch on batch_items (tenant_id, batch_id)")

    op.execute("""
    create table document_stages (
        id              uuid primary key default gen_random_uuid(),
        tenant_id       uuid not null,
        document_id     uuid not null,
        stage           text not null,
        status          text not null default 'pending'
                        check (status in ('pending', 'running', 'done', 'failed')),
        attempt         int not null default 0,
        started_at      timestamptz,
        finished_at     timestamptz,
        error_code      text,
        provider        text,
        pages_processed int not null default 0,
        cost_usd        numeric(10, 6) not null default 0,
        unique (document_id, stage),
        foreign key (tenant_id, document_id) references documents (tenant_id, id)
    )
    """)
    op.execute(
        "create index ix_document_stages_tenant_doc on document_stages (tenant_id, document_id)"
    )

    op.execute("""
    create table document_pages (
        tenant_id     uuid not null,
        document_id   uuid not null,
        page_no       int not null check (page_no >= 1),
        text          text not null,
        text_source   text not null check (text_source in ('native', 'ocr')),
        ocr_provider  text,
        char_count    int not null default 0,
        confidence    real,
        primary key (document_id, page_no),
        foreign key (tenant_id, document_id) references documents (tenant_id, id)
    )
    """)
    op.execute(
        "create index ix_document_pages_tenant_doc on document_pages (tenant_id, document_id)"
    )

    op.execute("""
    create table dead_letters (
        id            uuid primary key default gen_random_uuid(),
        tenant_id     uuid not null,
        document_id   uuid not null,
        stage         text not null,
        error_code    text not null,
        error_detail  text,
        attempts      int not null default 1,
        created_at    timestamptz not null default now(),
        resolved_at   timestamptz,
        resolved_by   uuid,
        foreign key (tenant_id, document_id) references documents (tenant_id, id),
        foreign key (tenant_id, resolved_by) references users (tenant_id, id)
    )
    """)
    op.execute(
        "create index ix_dead_letters_tenant_unresolved "
        "on dead_letters (tenant_id, created_at desc) where resolved_at is null"
    )


def downgrade() -> None:
    op.execute("drop table dead_letters")
    op.execute("drop table document_pages")
    op.execute("drop table document_stages")
    op.execute("drop table batch_items")
    op.execute("drop table ingestion_batches")
    op.execute("drop table documents")