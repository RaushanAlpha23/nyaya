"""M3 tests: clause hierarchy, cross-references, definitions, temporal versions, and isolation."""

import hashlib
from datetime import date
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncConnection

from nyaya.clausetree.parser import ParsedDocumentTree, ParsedTable, parse_pages_to_tree
from nyaya.repositories.clausetree import ClauseTreeRepository
from nyaya.repositories.documents import DocumentRepository
from nyaya.repositories.tenants import TenantAdminRepository
from nyaya.repositories.users import UserRepository
from nyaya.tenancy import TenantContext

SAMPLE_POLICY_PAGES = [
    (
        1,
        'Section 1: Definitions\n'
        '"Pre-Existing Disease" means any condition diagnosed within 48 months prior to policy.\n'
        '"Hospital" shall mean any institution established for in-patient care.\n'
        'Section 2: Coverage\n'
        'Hospitalization expenses are covered subject to Exclusion 4.2 and Schedule A.',
    ),
    (
        2,
        'Section 4: Exclusions\n'
        'Exclusion 4.2: Pre-Existing Disease Waiting Period\n'
        'Claims arising from Pre-Existing Disease are excluded for 24 months.\n'
        '4.2.1 Waiver After Continuous Renewal\n'
        'Notwithstanding Exclusion 4.2, coverage applies after 24 continuous months.\n'
        'Schedule A: Sub-limits\n'
        'Room rent is capped at 1% of Sum Insured per day.',
    ),
]


def test_parse_pages_builds_hierarchy_references_and_definitions() -> None:
    tree = parse_pages_to_tree(SAMPLE_POLICY_PAGES)

    by_num = {c.clause_number: c for c in tree.clauses}
    assert {"1", "2", "4", "4.2", "4.2.1", "A"}.issubset(by_num.keys())
    assert by_num["4.2"].clause_type == "exclusion"
    assert by_num["4.2.1"].parent_clause_number == "4.2"
    assert by_num["A"].clause_type == "schedule"

    # Cross-references
    ref_pairs = {
        (r.source_clause_number, r.target_clause_number, r.relation_type)
        for r in tree.references
    }
    assert ("2", "4.2", "subject_to") in ref_pairs
    assert ("2", "A", "cites") in ref_pairs
    assert ("4.2.1", "4.2", "overrides") in ref_pairs

    # Definitions
    terms = {d.normalized_term: d for d in tree.definitions}
    assert "pre-existing disease" in terms
    assert "hospital" in terms


async def _seed_doc(conn: AsyncConnection, slug: str) -> tuple[TenantContext, dict[str, object]]:
    tenant = await TenantAdminRepository(conn).create(slug, f"{slug.title()} Insurance")
    ctx = TenantContext(tenant["id"])
    user = await UserRepository(conn, ctx).create(f"admin@{slug}.test")
    raw = f"dummy-policy-{slug}".encode()
    doc = await DocumentRepository(conn, ctx).create(
        sha256=hashlib.sha256(raw).digest(),
        filename=f"{slug}.pdf",
        size_bytes=len(raw),
        storage_key=f"originals/{slug}.pdf",
        created_by=user["id"],  # type: ignore[arg-type]
    )
    return ctx, doc


async def test_temporal_versions_and_tenant_isolation(conn: AsyncConnection) -> None:
    ctx_a, doc_a = await _seed_doc(conn, f"insurer-a-{uuid4().hex[:6]}")
    ctx_b, _doc_b = await _seed_doc(conn, f"insurer-b-{uuid4().hex[:6]}")

    parsed = parse_pages_to_tree(SAMPLE_POLICY_PAGES)
    tree_with_table = ParsedDocumentTree(
        clauses=parsed.clauses,
        references=parsed.references,
        definitions=parsed.definitions,
        tables=[
            ParsedTable(
                page_no=2,
                table_index=0,
                clause_number="A",
                caption="Room Rent Caps",
                headers=["Plan", "Daily Limit"],
                rows=[["Gold", "1% SI"], ["Platinum", "Actuals"]],
            )
        ],
    )

    repo_a = ClauseTreeRepository(conn, ctx_a)
    v1 = await repo_a.publish_version(
        document_id=doc_a["id"],  # type: ignore[arg-type]
        version_label="2025-v1",
        tree=tree_with_table,
        effective_from=date(2025, 1, 1),
        effective_to=date(2025, 12, 31),
    )
    v2 = await repo_a.publish_version(
        document_id=doc_a["id"],  # type: ignore[arg-type]
        version_label="2026-v2",
        tree=tree_with_table,
        effective_from=date(2026, 1, 1),
        effective_to=None,
        supersedes_version_id=v1["id"],
    )

    # Temporal lookup resolves the policy in force on the date of loss
    loss_2025 = await repo_a.get_version_at_date(
        doc_a["id"], date(2025, 7, 15)  # type: ignore[arg-type]
    )
    assert loss_2025 is not None
    assert loss_2025["id"] == v1["id"]
    assert loss_2025["status"] == "superseded"

    loss_2026 = await repo_a.get_version_at_date(
        doc_a["id"], date(2026, 6, 1)  # type: ignore[arg-type]
    )
    assert loss_2026 is not None
    assert loss_2026["id"] == v2["id"]

    # Tree components persisted & linked
    clauses = await repo_a.list_clauses(v2["id"])
    by_num = {c["clause_number"]: c for c in clauses}
    assert by_num["4.2.1"]["parent_clause_id"] == by_num["4.2"]["id"]
    assert len(await repo_a.list_definitions(v2["id"])) == 2
    assert len(await repo_a.list_tables(v2["id"])) == 1

    # Cross-tenant isolation: Tenant B sees nothing for Tenant A's document or version
    repo_b = ClauseTreeRepository(conn, ctx_b)
    assert await repo_b.get_latest_version(doc_a["id"]) is None  # type: ignore[arg-type]
    assert await repo_b.list_clauses(v2["id"]) == []