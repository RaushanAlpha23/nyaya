"""Deterministic legal/policy parser: clause tree, references, definitions, and tables."""

import re
from dataclasses import dataclass, field
from typing import Any

import pymupdf

# Matches headings such as:
#   "Section 1: Coverage"
#   "4.2.1 Pre-existing conditions"
#   "Exclusion 4.2 - War and Nuclear Perils"
#   "Schedule A: Sub-limits"
_HEADING_RE = re.compile(
    r"^(?:(?P<label>Section|Clause|Article|Exclusion|Condition|Schedule)\s+)?"
    r"(?P<num>[A-Z]|\d+(?:\.\d+)*)"
    r"(?:[\s.:–-]+(?P<title>[A-Z][^\n]{1,120}))?$"
)

# Matches cross-references inside clause bodies:
#   "subject to Exclusion 4.2", "notwithstanding Section 3.1", "refer to Clause 2.4"
_REF_RE = re.compile(
    r"(?P<rel>subject\s+to|notwithstanding|as\s+defined\s+in|see|refer\s+to|under)?\s*"
    r"(?:Section|Clause|Article|Exclusion|Condition|Schedule)\s+"
    r"(?P<target>[A-Z]|\d+(?:\.\d+)*)",
    re.IGNORECASE,
)

# Matches policy definitions such as:
#   '"Pre-Existing Disease" means any condition...'
#   '"Hospital" shall mean an institution...'
_DEF_RE = re.compile(
    r'["“](?P<term>[A-Za-z][A-Za-z0-9\s\-/]{1,80})["”]\s+'
    r"(?:shall\s+)?means?\s+(?P<body.+?)(?=\n\s*[\"“]|\n\n|$)",
    re.DOTALL,
)


@dataclass(frozen=True, slots=True)
class ParsedReference:
    source_clause_number: str
    target_clause_number: str
    target_ref_text: str
    relation_type: str  # "cites" | "subject_to" | "overrides" | "defines"


@dataclass(frozen=True, slots=True)
class ParsedDefinition:
    clause_number: str
    term: str
    normalized_term: str
    definition_text: str


@dataclass(frozen=True, slots=True)
class ParsedTable:
    page_no: int
    table_index: int
    clause_number: str | None
    caption: str | None
    headers: list[str]
    rows: list[list[str]]


@dataclass(slots=True)
class ParsedClause:
    clause_number: str
    parent_clause_number: str | None
    title: str | None
    clause_type: str
    body: str
    page_start: int
    page_end: int
    ordinal: int


@dataclass(frozen=True, slots=True)
class ParsedDocumentTree:
    clauses: list[ParsedClause] = field(default_factory=list)
    references: list[ParsedReference] = field(default_factory=list)
    definitions: list[ParsedDefinition] = field(default_factory=list)
    tables: list[ParsedTable] = field(default_factory=list)


def _classify_clause(label: str | None, title: str | None, current_type: str) -> str:
    probe = f"{label or ''} {title or ''}".lower()
    if "exclusion" in probe:
        return "exclusion"
    if "condition" in probe:
        return "condition"
    if "definition" in probe:
        return "definition"
    if "schedule" in probe:
        return "schedule"
    if "coverage" in probe or "benefit" in probe:
        return "coverage"
    return current_type if label is None else "general"


def _parent_number(clause_number: str) -> str | None:
    if "." not in clause_number:
        return None
    return clause_number.rsplit(".", 1)[0]


def _relation_from_prefix(prefix: str | None) -> str:
    if not prefix:
        return "cites"
    low = " ".join(prefix.lower().split())
    if low == "subject to":
        return "subject_to"
    if low == "notwithstanding":
        return "overrides"
    if low == "as defined in":
        return "defines"
    return "cites"


def parse_pages_to_tree(pages: list[tuple[int, str]]) -> ParsedDocumentTree:
    """Parse ordered (page_no, text) pairs into a clause tree, references, and definitions."""
    clauses: list[ParsedClause] = []
    known_numbers: set[str] = set()

    current: ParsedClause | None = None
    body_lines: list[str] = []

    def _flush() -> None:
        nonlocal current, body_lines
        if current is not None:
            current.body = "\n".join(body_lines).strip()
            clauses.append(current)
            known_numbers.add(current.clause_number)
            current = None
            body_lines = []

    for page_no, page_text in sorted(pages, key=lambda item: item[0]):
        for raw_line in page_text.splitlines():
            line = raw_line.strip()
            if not line:
                if body_lines:
                    body_lines.append("")
                continue

            match = _HEADING_RE.match(line)
            if match:
                num = match.group("num")
                # Avoid duplicate clause_number collisions within the same document version
                if num in known_numbers or (current and current.clause_number == num):
                    if current is not None:
                        current.page_end = page_no
                        body_lines.append(line)
                    continue

                inherited_type = current.clause_type if current else "general"
                _flush()
                label = match.group("label")
                title = match.group("title")
                parent_num = _parent_number(num)
                if parent_num not in known_numbers:
                    parent_num = None
                current = ParsedClause(
                    clause_number=num,
                    parent_clause_number=parent_num,
                    title=title.strip() if title else None,
                    clause_type=_classify_clause(label, title, inherited_type),
                    body="",
                    page_start=page_no,
                    page_end=page_no,
                    ordinal=len(clauses),
                )
            else:
                if current is None:
                    # Preamble text before the first numbered section
                    current = ParsedClause(
                        clause_number="0",
                        parent_clause_number=None,
                        title="Preamble",
                        clause_type="general",
                        body="",
                        page_start=page_no,
                        page_end=page_no,
                        ordinal=len(clauses),
                    )
                current.page_end = page_no
                body_lines.append(line)

    _flush()

    references: list[ParsedReference] = []
    definitions: list[ParsedDefinition] = []
    seen_terms: set[str] = set()

    for clause in clauses:
        for ref_m in _REF_RE.finditer(clause.body):
            target_num = ref_m.group("target")
            if target_num == clause.clause_number:
                continue
            references.append(
                ParsedReference(
                    source_clause_number=clause.clause_number,
                    target_clause_number=target_num,
                    target_ref_text=ref_m.group(0).strip(),
                    relation_type=_relation_from_prefix(ref_m.group("rel")),
                )
            )

        for def_m in _DEF_RE.finditer(clause.body):
            term = " ".join(def_m.group("term").split())
            norm = term.lower()
            if norm in seen_terms:
                continue
            seen_terms.add(norm)
            def_text = " ".join(def_m.group("body").split())
            definitions.append(
                ParsedDefinition(
                    clause_number=clause.clause_number,
                    term=term,
                    normalized_term=norm,
                    definition_text=def_text,
                )
            )

    return ParsedDocumentTree(
        clauses=clauses,
        references=references,
        definitions=definitions,
        tables=[],
    )


def extract_pdf_tables(pdf_bytes: bytes, clauses: list[ParsedClause]) -> list[ParsedTable]:
    """Extract structured tables from PDF bytes and link each table to its enclosing clause."""
    doc: Any = pymupdf.open(stream=pdf_bytes, filetype="pdf")  # type: ignore[no-untyped-call]
    tables: list[ParsedTable] = []
    try:
        for idx in range(len(doc)):
            page_no = idx + 1
            finder: Any = doc[idx].find_tables()
            enclosing = next(
                (
                    c.clause_number
                    for c in reversed(clauses)
                    if c.page_start <= page_no <= c.page_end
                ),
                None,
            )
            for t_idx, tab in enumerate(finder.tables):
                extracted: list[list[Any]] = tab.extract()
                if not extracted:
                    continue
                clean_rows = [
                    [str(cell or "").strip() for cell in row] for row in extracted
                ]
                headers = clean_rows[0]
                body_rows = clean_rows[1:] if len(clean_rows) > 1 else []
                tables.append(
                    ParsedTable(
                        page_no=page_no,
                        table_index=t_idx,
                        clause_number=enclosing,
                        caption=None,
                        headers=headers,
                        rows=body_rows,
                    )
                )
    finally:
        doc.close()
    return tables