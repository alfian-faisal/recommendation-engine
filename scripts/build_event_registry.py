"""
Build an event registry workbook (.xlsx) from a Notion "Event Implementation Snapshot" export.

The snapshot is an audit report: three tables with different columns, repeated event
names and per-platform evidence packed into one text cell. This script turns it into
one filterable "Event Registry" sheet (one row per event name x product), keeps the
original tables as reference sheets, and checks row/event counts against the numbers
stated in the snapshot itself.

Usage:
    .venv/bin/python scripts/build_event_registry.py "docs/data-dictionary/<snapshot>.md"
    .venv/bin/python scripts/build_event_registry.py IN.md --out OUT.xlsx

Upload the resulting .xlsx to Google Drive and open it with Google Sheets
(File > Import also works); filters, frozen headers and links are preserved.
"""

from __future__ import annotations

import argparse
import html
import re
import sys
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from openpyxl.worksheet.worksheet import Worksheet

# --- Snapshot vocabulary -------------------------------------------------------------

MOBILE = "Mobile App Events"
CATALOGUE = "Event Catalogue"
ADDITIONAL = "Additional event names found in current code"
REFERENCE_SECTIONS = (MOBILE, CATALOGUE, ADDITIONAL)

# Label used in the evidence links -> (product, platform)
SOURCE_MAP = {
    "eSIM Android": ("RoaminRabbit eSIM", "Android"),
    "eSIM iOS": ("RoaminRabbit eSIM", "iOS"),
    "eSIM backend": ("RoaminRabbit eSIM", "Backend"),
    "Customer web": ("RoaminRabbit eSIM", "Web"),
    "Legacy web": ("RoaminRabbit eSIM", "Web"),
    "OtterWay Android": ("OtterWay", "Android"),
    "OtterWay iOS": ("OtterWay", "iOS"),
    "OtterWay backend": ("OtterWay", "Backend"),
}
PLATFORMS = ("Android", "iOS", "Web", "Backend")

# Product assumed for historical rows that have no evidence link (e.g. "No match")
DEFAULT_PRODUCT = {MOBILE: "RoaminRabbit eSIM", CATALOGUE: "OtterWay"}

# Evidence strength; "recorded" means the name is actually emitted somewhere in code
EVIDENCE_RANK = {
    "tracking call": 4,
    "generated emission": 3,
    "declaration only": 2,
    "export allowlist only": 1,
}
RECORDED_KINDS = {"tracking call", "generated emission"}
NO_MATCH = "no match in current scan"

EMPTY_MARKERS = {"", "—", "–", "-"}

EVIDENCE_RE = re.compile(
    r"\[(?P<source>[^\]·]+?) · (?P<location>[^\]]+)\]\((?P<url>[^)\s]+)\) \((?P<kind>[^)]+)\)"
)
REPO_RE = re.compile(r"bitbucket\.org/[^/]+/([^/]+)/")
ROWS_SUFFIX_RE = re.compile(r"\s*\(rows [^)]*\)\s*$")


# --- Parsing -------------------------------------------------------------------------


def normalize_cell(value: str) -> str:
    """Unescape HTML entities, drop code backticks, and map placeholder dashes to ''."""
    text = html.unescape(value).strip()
    if text.startswith("`") and text.endswith("`") and len(text) >= 2:
        text = text[1:-1].strip()
    return "" if text in EMPTY_MARKERS else text


def split_row(line: str) -> list[str]:
    """Split a markdown table row into raw cells (supports escaped \\| inside cells)."""
    body = line.strip()
    if not body.startswith("|"):
        raise ValueError(f"Not a table row: {line!r}")
    body = body[1:]
    if body.endswith("|") and not body.endswith("\\|"):
        body = body[:-1]
    cells = re.split(r"(?<!\\)\|", body)
    return [c.replace("\\|", "|").strip() for c in cells]


def _is_separator(cells: list[str]) -> bool:
    return bool(cells) and all(re.fullmatch(r":?-{3,}:?", c) for c in cells)


def parse_tables(text: str) -> dict[str, list[dict[str, str]]]:
    """
    Return {section_name: rows} for every markdown table under a heading.
    Chunked sections such as "Event Catalogue (rows 41–80)" are merged into
    "Event Catalogue"; every chunk must share the same header.
    """
    tables: dict[str, list[dict[str, str]]] = {}
    headers: dict[str, list[str]] = {}
    section = None
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        heading = re.match(r"^#{1,6}\s+(.*)$", line)
        if heading:
            section = ROWS_SUFFIX_RE.sub("", heading.group(1)).strip()
            i += 1
            continue
        if line.lstrip().startswith("|") and section is not None:
            header = [normalize_cell(c) for c in split_row(line)]
            if i + 1 >= len(lines) or not _is_separator(split_row(lines[i + 1])):
                raise ValueError(f"Table under '{section}' has no separator row (line {i + 1})")
            if section in headers and headers[section] != header:
                raise ValueError(f"Header mismatch in chunked section '{section}' (line {i + 1})")
            headers[section] = header
            rows = tables.setdefault(section, [])
            i += 2
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                cells = split_row(lines[i])
                if len(cells) != len(header):
                    raise ValueError(
                        f"Row has {len(cells)} cells, expected {len(header)} "
                        f"in '{section}' (line {i + 1})"
                    )
                rows.append(dict(zip(header, cells, strict=True)))
                i += 1
            continue
        i += 1
    return tables


@dataclass(frozen=True)
class Evidence:
    source: str
    product: str
    platform: str
    location: str
    url: str
    kind: str

    @property
    def repository(self) -> str:
        match = REPO_RE.search(self.url)
        return match.group(1) if match else ""


def parse_evidence(cell: str) -> list[Evidence]:
    """Parse '[eSIM iOS · File.swift:28](url) (tracking call) · [...]' into Evidence items."""
    raw = cell.strip()
    if normalize_cell(raw) == "":
        return []
    items = []
    for m in EVIDENCE_RE.finditer(raw):
        source = m.group("source").strip()
        kind = m.group("kind").strip().lower()
        if source not in SOURCE_MAP:
            raise ValueError(f"Unknown evidence source label: {source!r}")
        if kind not in EVIDENCE_RANK:
            raise ValueError(f"Unknown evidence kind: {kind!r}")
        product, platform = SOURCE_MAP[source]
        items.append(
            Evidence(source, product, platform, m.group("location").strip(), m.group("url"), kind)
        )
    if not items:
        raise ValueError(f"Evidence cell has content but no parsable link: {raw[:80]!r}")
    return items


def strongest(kinds: Iterable[str]) -> str:
    """Strongest evidence kind among `kinds` ('' if none)."""
    kinds = [k for k in kinds if k]
    return max(kinds, key=lambda k: EVIDENCE_RANK[k]) if kinds else ""


# --- Registry ------------------------------------------------------------------------


@dataclass
class RegistryEntry:
    event_name: str
    product: str
    evidence: list[Evidence] = field(default_factory=list)
    stated_evidence: list[str] = field(default_factory=list)  # from "Current code evidence"
    values: dict[str, list[str]] = field(default_factory=dict)
    source_refs: list[str] = field(default_factory=list)

    def add(self, key: str, value: str) -> None:
        value = normalize_cell(value)
        if value and value not in self.values.setdefault(key, []):
            self.values[key].append(value)

    def get(self, key: str) -> str:
        return " ; ".join(self.values.get(key, []))

    @property
    def strongest_evidence(self) -> str:
        best = strongest(e.kind for e in self.evidence)
        if best:
            return best
        return NO_MATCH if any(s.lower() == NO_MATCH for s in self.stated_evidence) else ""

    @property
    def is_recorded(self) -> bool:
        return any(e.kind in RECORDED_KINDS for e in self.evidence)

    def platform_evidence(self, platform: str) -> str:
        return strongest(e.kind for e in self.evidence if e.platform == platform)

    def platform_link(self, platform: str) -> Evidence | None:
        candidates = [e for e in self.evidence if e.platform == platform]
        if not candidates:
            return None
        return max(candidates, key=lambda e: EVIDENCE_RANK[e.kind])

    @property
    def repositories(self) -> list[str]:
        return sorted({e.repository for e in self.evidence if e.repository})


Tables = dict[str, list[dict[str, str]]]
Registry = dict[tuple[str, str], RegistryEntry]
Check = tuple[str, str, str, bool]  # (check, expected, actual, ok)
RefFn = Callable[[dict[str, str], int], str]

# Snapshot column -> registry field, per source table
MOBILE_FIELDS = {
    "Category": "category",
    "Screen": "screen",
    "Component / Screen Trigger": "trigger",
    "Description": "description",
    "Properties to Track": "properties",
    "Property Notes": "property_notes",
    "Priority": "priority",
    "Owner": "owner",
    "👑 ALL Projects & Initiatives": "project",
    "Source status": "source_status",
    "Notes": "notes",
    "Historical classification": "historical_classification",
}
CATALOGUE_FIELDS = {
    "Domain": "category",
    "Current data points": "properties",
    "Platform": "planned_platform",
    "Delivery": "delivery",
    "Source status": "source_status",
    "Notes": "notes",
    "Source": "plan_source",
    "Mixpanel event name(s)": "mixpanel_names",
    "Mixpanel report": "mixpanel_report",
    "Production delivery": "production_delivery",
    "Checked on": "checked_on",
    "Historical classification": "historical_classification",
}


def build_registry(tables: Tables) -> Registry:
    registry: Registry = {}

    def entries_for(
        name: str, evidence: list[Evidence], default_product: str | None
    ) -> Iterator[tuple[RegistryEntry, list[Evidence]]]:
        products = list(dict.fromkeys(e.product for e in evidence)) or (
            [default_product] if default_product else []
        )
        if not products:
            raise ValueError(f"Cannot determine product for event {name!r}")
        for product in products:
            entry = registry.setdefault((name, product), RegistryEntry(name, product))
            yield entry, [e for e in evidence if e.product == product]

    sources: tuple[tuple[str, str, dict[str, str], RefFn], ...] = (
        (MOBILE, "Event Name", MOBILE_FIELDS, lambda r, n: f"{MOBILE}: {normalize_cell(r['ID'])}"),
        (CATALOGUE, "Event root", CATALOGUE_FIELDS, lambda r, n: f"{CATALOGUE}: row {n}"),
        (ADDITIONAL, "Event", {}, lambda r, n: f"Additional events: row {n}"),
    )
    for section, name_col, field_map, ref in sources:
        for n, row in enumerate(tables.get(section, []), start=1):
            name = normalize_cell(row[name_col])
            if not name:
                raise ValueError(f"Empty event name in {section} row {n}")
            evidence = parse_evidence(row.get("Repository evidence", ""))
            for entry, own in entries_for(name, evidence, DEFAULT_PRODUCT.get(section)):
                for e in own:
                    if e not in entry.evidence:
                        entry.evidence.append(e)
                stated = normalize_cell(
                    row.get("Current code evidence", "")
                    or row.get("Strongest current evidence", "")
                )
                if stated:
                    entry.stated_evidence.append(stated)
                for col, key in field_map.items():
                    entry.add(key, row.get(col, ""))
                entry.add("exporter_alias", row.get("Exporter alias", ""))
                entry.source_refs.append(ref(row, n))
    return registry


# --- Validation against the numbers stated in the snapshot ----------------------------


def stated_number(text: str, pattern: str) -> int | None:
    m = re.search(pattern, text)
    return int(m.group(1).replace(",", "")) if m else None


def validate(text: str, tables: Tables, registry: Registry) -> list[Check]:
    """Return (check, expected, actual, ok) tuples."""
    checks: list[Check] = []

    def check(name: str, expected: int | None, actual: int) -> None:
        if expected is None:
            checks.append((name, "not stated", str(actual), True))
        else:
            checks.append((name, str(expected), str(actual), expected == actual))

    check(
        "Mobile App Events rows",
        stated_number(text, r"The (\d+) Mobile App Events rows"),
        len(tables.get(MOBILE, [])),
    )
    check(
        "Event Catalogue rows",
        stated_number(text, r"and (\d+) Event Catalogue rows"),
        len(tables.get(CATALOGUE, [])),
    )
    check(
        "Additional event rows",
        stated_number(text, r"rows 326[–-](\d+)\)"),
        len(tables.get(ADDITIONAL, [])),
    )

    # Historical evidence summary table
    stated = {
        normalize_cell(r["Current evidence on historical rows"]).lower(): int(r["Rows"])
        for r in tables.get("Scope and reading guide", [])
        if "Current evidence on historical rows" in r
    }
    actual = Counter(
        normalize_cell(r["Current code evidence"]).lower()
        for s in (MOBILE, CATALOGUE)
        for r in tables.get(s, [])
    )
    for kind, expected in stated.items():
        check(f"Historical rows with '{kind}'", expected, actual.get(kind, 0))

    # Distinct recorded event names and repository/event pairs
    all_evidence = [(name, e) for (name, _), entry in registry.items() for e in entry.evidence]
    recorded = [(name, e) for name, e in all_evidence if e.kind in RECORDED_KINDS]
    check(
        "Distinct event names with tracking call / generated emission",
        stated_number(text, r"\*\*(\d[\d,]*) distinct event names"),
        len({name for name, _ in recorded}),
    )
    check(
        "Repository/event pairs with tracking call / generated emission",
        stated_number(text, r"covering (\d[\d,]*) repository/event pairs"),
        len({(name, e.repository) for name, e in recorded}),
    )

    # Each historical row's stated evidence should match its strongest parsed link
    mismatches = 0
    for s in (MOBILE, CATALOGUE):
        for r in tables.get(s, []):
            stated_kind = normalize_cell(r["Current code evidence"]).lower()
            parsed = strongest(e.kind for e in parse_evidence(r["Repository evidence"]))
            if (parsed or NO_MATCH) != stated_kind:
                mismatches += 1
    check("Historical rows whose stated evidence != strongest parsed link", 0, mismatches)
    return checks


# --- Workbook ------------------------------------------------------------------------

REGISTRY_COLUMNS: list[tuple[str, int, Callable[[RegistryEntry], str]]] = [
    # (header, width, getter)
    ("Event name", 38, lambda e: e.event_name),
    ("Product", 18, lambda e: e.product),
    ("Recorded in code", 11, lambda e: "Yes" if e.is_recorded else "No"),
    ("Strongest evidence", 20, lambda e: e.strongest_evidence.capitalize()),
    ("Android", 16, lambda e: e.platform_evidence("Android").capitalize()),
    ("iOS", 16, lambda e: e.platform_evidence("iOS").capitalize()),
    ("Web", 16, lambda e: e.platform_evidence("Web").capitalize()),
    ("Backend", 16, lambda e: e.platform_evidence("Backend").capitalize()),
    ("Category / domain", 18, lambda e: e.get("category")),
    ("Description", 45, lambda e: e.get("description")),
    ("Screen", 16, lambda e: e.get("screen")),
    ("Trigger / component", 30, lambda e: e.get("trigger")),
    ("Properties", 40, lambda e: e.get("properties")),
    ("Property notes", 45, lambda e: e.get("property_notes")),
    ("Priority", 9, lambda e: e.get("priority")),
    ("Owner", 9, lambda e: e.get("owner")),
    ("Project / initiative", 30, lambda e: e.get("project")),
    ("Planned platform", 18, lambda e: e.get("planned_platform")),
    ("Planned delivery", 30, lambda e: e.get("delivery")),
    ("Mixpanel event name(s)", 30, lambda e: e.get("mixpanel_names")),
    ("Exporter alias", 22, lambda e: e.get("exporter_alias")),
    ("Source status (plan)", 22, lambda e: e.get("source_status")),
    ("Historical classification", 14, lambda e: e.get("historical_classification")),
    ("Plan source", 24, lambda e: e.get("plan_source")),
    ("Production delivery (as noted)", 30, lambda e: e.get("production_delivery")),
    ("Checked on", 12, lambda e: e.get("checked_on")),
    ("Notes", 45, lambda e: e.get("notes")),
    ("Repositories", 30, lambda e: ", ".join(e.repositories)),
    ("Snapshot source rows", 34, lambda e: "\n".join(e.source_refs)),
]
LINK_COLUMNS = [(f"{p} evidence link", 30, p) for p in PLATFORMS]


def evidence_text(cell: str) -> str:
    """Readable multi-line version of a Repository evidence cell for the reference sheets."""
    items = parse_evidence(cell)
    return "\n".join(f"{e.source} · {e.location} ({e.kind}) {e.url}" for e in items)


def readme_rows(
    snapshot_title: str, source_file: str, checks: Sequence[Check]
) -> list[tuple[str, str]]:
    rows = [
        ("Event Registry — source of truth for recorded events", ""),
        ("Snapshot", snapshot_title),
        ("Source file", source_file),
        (
            "Generated by",
            "scripts/build_event_registry.py (re-run on each new snapshot; do not hand-edit generated sheets)",
        ),
        ("", ""),
        ("SHEETS", ""),
        (
            "Event Registry",
            "One row per event name × product. Main sheet: filter by product, platform or 'Recorded in code'.",
        ),
        (
            "Ref – Mobile App Events",
            "Original 'Mobile App Events' table from the snapshot (RoaminRabbit eSIM planning rows).",
        ),
        (
            "Ref – Event Catalogue",
            "Original 'Event Catalogue' table from the snapshot (OtterWay planning rows).",
        ),
        (
            "Ref – Additional Events",
            "Original 'Additional event names found in current code' table.",
        ),
        ("", ""),
        ("EVIDENCE LEVELS (strongest first)", ""),
        ("Tracking call", "Code calls the analytics tracker with this event name."),
        (
            "Generated emission",
            "Name is built/emitted by generic code (e.g. *_started/_succeeded/_failed, backend outbox).",
        ),
        ("Declaration only", "Name is declared as a constant but no call site was found."),
        ("Export allowlist only", "Backend exporter allows the name; no client call found for it."),
        ("No match in current scan", "Planned event; name not found in the scanned code."),
        (
            "Recorded in code",
            "Yes = at least one tracking call or generated emission in that product.",
        ),
        (
            "Platform columns",
            "Strongest evidence per platform. Web = customer web + legacy web; Backend = eSIM / OtterWay backend.",
        ),
        ("", ""),
        ("IMPORTANT CAVEATS (from the snapshot)", ""),
        (
            "Static audit",
            "Evidence is a static source scan. Reachability, deployed build, production receipt, consent eligibility and ingestion are NOT verified.",
        ),
        (
            "Properties",
            "Properties are the originally requested contract; not audited field-by-field against current payloads.",
        ),
        (
            "Historical rows",
            "Planning columns (priority, owner, status…) are kept from the original plans; historical rows can share names.",
        ),
        (
            "Dynamic families",
            "OtterWay iOS builds mutation outcomes with _started / _succeeded / _failed suffixes; the root is a family, not a literal event.",
        ),
        (
            "Backend aliases",
            "OtterWay backend aliases successful operations to business names (see 'Exporter alias').",
        ),
        (
            "eSIM backend prefixes",
            "Payment, top-up and ready-to-install events get app_ or web_ prefixes by source platform; base name is the fallback.",
        ),
        (
            "Customer web",
            "Defaults to Firebase; Mixpanel routing depends on provider settings. 'purchase' = checkout intent, not confirmed spend.",
        ),
        (
            "Unresolved sites",
            "54 dynamic/forwarding call sites are outside the snapshot's tracking count.",
        ),
        ("", ""),
        ("VALIDATION AGAINST SNAPSHOT", "Expected | Actual | OK"),
    ]
    for name, expected, actual, ok in checks:
        rows.append((name, f"{expected} | {actual} | {'OK' if ok else 'MISMATCH'}"))
    return rows


def write_workbook(
    out: Path,
    snapshot_title: str,
    source_file: str,
    tables: Tables,
    registry: Registry,
    checks: Sequence[Check],
) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="1F4E78")
    yes_fill = PatternFill("solid", fgColor="E2EFDA")
    no_fill = PatternFill("solid", fgColor="F2F2F2")
    wrap = Alignment(wrap_text=True, vertical="top")
    top = Alignment(vertical="top")
    link_font = Font(color="0563C1", underline="single")

    def style_header(ws: Worksheet, widths: Sequence[float]) -> None:
        for col, width in enumerate(widths, start=1):
            cell = ws.cell(row=1, column=col)
            cell.font, cell.fill, cell.alignment = header_font, header_fill, wrap
            ws.column_dimensions[get_column_letter(col)].width = width
        ws.freeze_panes = "B2"
        ws.auto_filter.ref = ws.dimensions

    wb = Workbook()

    # README
    ws = wb.active
    ws.title = "README"
    for r, (a, b) in enumerate(readme_rows(snapshot_title, source_file, checks), start=1):
        ws.cell(row=r, column=1, value=a).alignment = top
        ws.cell(row=r, column=2, value=b).alignment = wrap
        if a.isupper() or r == 1:
            ws.cell(row=r, column=1).font = Font(bold=True, size=14 if r == 1 else 11)
    ws.column_dimensions["A"].width = 42
    ws.column_dimensions["B"].width = 120

    # Event Registry
    ws = wb.create_sheet("Event Registry")
    headers = [c[0] for c in REGISTRY_COLUMNS] + [c[0] for c in LINK_COLUMNS]
    ws.append(headers)
    recorded_col = headers.index("Recorded in code") + 1
    entries = sorted(registry.values(), key=lambda e: (e.product, e.event_name))
    for r, entry in enumerate(entries, start=2):
        for c, (_, _, getter) in enumerate(REGISTRY_COLUMNS, start=1):
            ws.cell(row=r, column=c, value=getter(entry) or None).alignment = wrap
        for c, (_, _, platform) in enumerate(LINK_COLUMNS, start=len(REGISTRY_COLUMNS) + 1):
            ev = entry.platform_link(platform)
            if ev:
                cell = ws.cell(row=r, column=c, value=ev.location)
                cell.hyperlink, cell.font, cell.alignment = ev.url, link_font, top
        fill = yes_fill if entry.is_recorded else no_fill
        ws.cell(row=r, column=recorded_col).fill = fill
    style_header(ws, [c[1] for c in REGISTRY_COLUMNS] + [c[1] for c in LINK_COLUMNS])

    # Reference sheets (original tables, evidence made readable)
    for section, title in (
        (MOBILE, "Ref – Mobile App Events"),
        (CATALOGUE, "Ref – Event Catalogue"),
        (ADDITIONAL, "Ref – Additional Events"),
    ):
        rows = tables.get(section, [])
        ws = wb.create_sheet(title)
        if not rows:
            continue
        cols = list(rows[0].keys())
        ws.append(cols)
        for row in rows:
            ws.append(
                [
                    (
                        evidence_text(row[c])
                        if c == "Repository evidence"
                        else normalize_cell(row[c])
                    )
                    or None
                    for c in cols
                ]
            )
        for row_cells in ws.iter_rows(min_row=2):
            for cell in row_cells:
                cell.alignment = wrap
        style_header(ws, [60 if c == "Repository evidence" else 22 for c in cols])

    out.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out)


# --- CLI -----------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "snapshot", type=Path, help="Notion export (.md) of an Event Implementation Snapshot"
    )
    parser.add_argument("--out", type=Path, help="Output .xlsx (default: next to the snapshot)")
    args = parser.parse_args(argv)

    text = args.snapshot.read_text(encoding="utf-8")
    title_match = re.search(r"^#\s+(.+)$", text, re.MULTILINE)
    title = title_match.group(1).strip() if title_match else args.snapshot.stem
    date_match = re.search(r"\d{4}-\d{2}-\d{2}", title)
    out = args.out or args.snapshot.with_name(
        f"event-registry-{date_match.group(0) if date_match else 'snapshot'}.xlsx"
    )

    tables = parse_tables(text)
    missing = [s for s in REFERENCE_SECTIONS if not tables.get(s)]
    if missing:
        print(f"ERROR: section(s) not found in snapshot: {', '.join(missing)}", file=sys.stderr)
        return 1

    registry = build_registry(tables)
    checks = validate(text, tables, registry)
    write_workbook(out, title, args.snapshot.name, tables, registry, checks)

    recorded = sum(e.is_recorded for e in registry.values())
    print(f"Wrote {out}")
    print(
        f"Registry rows: {len(registry)} (recorded in code: {recorded}, not recorded: {len(registry) - recorded})"
    )
    for name, expected, actual, ok in checks:
        print(f"  [{'OK' if ok else 'MISMATCH'}] {name}: expected {expected}, actual {actual}")
    return 0 if all(ok for *_, ok in checks) else 2


if __name__ == "__main__":
    sys.exit(main())
