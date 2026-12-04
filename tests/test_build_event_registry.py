"""
Tests for scripts/build_event_registry.py.
Run:  .venv/bin/python -m unittest discover -s tests -v
All inputs are synthetic; links point to a fake host.
"""

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import build_event_registry as ber  # noqa: E402

URL = "https://bitbucket.org/example-org/{repo}/src/abc/File.kt#lines-1"


def link(source, loc, kind, repo="repo-a"):
    return f"[{source} · {loc}]({URL.format(repo=repo)}) ({kind})"


def table(header, rows):
    lines = ["| " + " | ".join(header) + " |", "| " + " | ".join("---" for _ in header) + " |"]
    lines += ["| " + " | ".join(r) + " |" for r in rows]
    return "\n".join(lines)


MOBILE_HEADER = [
    "ID",
    "👑 ALL Projects & Initiatives",
    "Screen",
    "Owner",
    "Event Name",
    "Priority",
    "Category",
    "Properties to Track",
    "Property Notes",
    "Component / Screen Trigger",
    "Description",
    "Source status",
    "Notes",
    "Historical classification",
    "Current code evidence",
    "Repository evidence",
]
CATALOGUE_HEADER = [
    "Event root",
    "Platform",
    "Domain",
    "Current data points",
    "Delivery",
    "Source status",
    "Notes",
    "Source",
    "Mixpanel event name(s)",
    "Mixpanel report",
    "Production delivery",
    "Checked on",
    "Historical classification",
    "Current code evidence",
    "Repository evidence",
]
ADDITIONAL_HEADER = ["Event", "Strongest current evidence", "Repository evidence", "Exporter alias"]


def mobile_row(id_, name, stated, evidence, priority="P0"):
    return [
        id_,
        "Proj",
        "Home",
        "FE",
        name,
        priority,
        "Search",
        "a, b",
        "—",
        "Btn",
        "desc",
        "",
        "",
        "IMPLEMENTED",
        stated,
        evidence,
    ]


def catalogue_row(name, domain, stated, evidence, props="x"):
    return [
        name,
        "iOS",
        domain,
        props,
        "—",
        "Implemented",
        "note",
        "src",
        "—",
        "—",
        "—",
        "—",
        "IMPLEMENTED",
        stated,
        evidence,
    ]


class NormalizeCellTests(unittest.TestCase):
    def test_placeholders_become_empty(self):
        for value in ["", "  ", "—", "–", "-", " — "]:
            self.assertEqual(ber.normalize_cell(value), "", value)

    def test_html_entities_and_backticks(self):
        self.assertEqual(ber.normalize_cell("Recent &gt; X"), "Recent > X")
        self.assertEqual(ber.normalize_cell("`app_open`"), "app_open")

    def test_single_backtick_is_kept(self):
        self.assertEqual(ber.normalize_cell("`"), "`")


class SplitRowTests(unittest.TestCase):
    def test_basic_and_empty_cells(self):
        self.assertEqual(ber.split_row("| a |  | c |"), ["a", "", "c"])

    def test_escaped_pipe_stays_in_cell(self):
        self.assertEqual(ber.split_row(r"| a \| b | c |"), ["a | b", "c"])

    def test_rejects_non_table_line(self):
        with self.assertRaises(ValueError):
            ber.split_row("not a row")


class ParseTablesTests(unittest.TestCase):
    def test_chunked_sections_are_merged(self):
        text = "\n".join(
            [
                "## Things",
                table(["A", "B"], [["1", "2"]]),
                "",
                "## Things (rows 2–3)",
                table(["A", "B"], [["3", "4"], ["5", "6"]]),
            ]
        )
        rows = ber.parse_tables(text)["Things"]
        self.assertEqual([r["A"] for r in rows], ["1", "3", "5"])

    def test_header_mismatch_between_chunks_raises(self):
        text = "\n".join(["## T", table(["A"], [["1"]]), "## T (rows 2–2)", table(["Z"], [["2"]])])
        with self.assertRaisesRegex(ValueError, "Header mismatch"):
            ber.parse_tables(text)

    def test_wrong_cell_count_raises(self):
        text = "## T\n| A | B |\n| --- | --- |\n| only-one |"
        with self.assertRaisesRegex(ValueError, "expected 2"):
            ber.parse_tables(text)

    def test_missing_separator_raises(self):
        with self.assertRaisesRegex(ValueError, "separator"):
            ber.parse_tables("## T\n| A |\n| 1 |")

    def test_table_without_heading_is_ignored(self):
        self.assertEqual(ber.parse_tables(table(["A"], [["1"]])), {})


class ParseEvidenceTests(unittest.TestCase):
    def test_empty_and_dash(self):
        self.assertEqual(ber.parse_evidence(""), [])
        self.assertEqual(ber.parse_evidence("—"), [])

    def test_multiple_links_map_product_platform_and_repo(self):
        cell = " · ".join(
            [
                link("eSIM Android", "A.kt:1", "tracking call", "rabbit-android"),
                link("Customer web", "x.ts:2", "declaration only", "rabbit-customer-web"),
            ]
        )
        items = ber.parse_evidence(cell)
        self.assertEqual(
            [(e.product, e.platform, e.kind, e.repository) for e in items],
            [
                ("RoaminRabbit eSIM", "Android", "tracking call", "rabbit-android"),
                ("RoaminRabbit eSIM", "Web", "declaration only", "rabbit-customer-web"),
            ],
        )

    def test_location_with_spaces(self):
        (e,) = ber.parse_evidence(link("eSIM iOS", "Search Pref Repo.swift:28", "tracking call"))
        self.assertEqual(e.location, "Search Pref Repo.swift:28")

    def test_unknown_source_raises(self):
        with self.assertRaisesRegex(ValueError, "Unknown evidence source"):
            ber.parse_evidence(link("Desktop app", "a:1", "tracking call"))

    def test_unknown_kind_raises(self):
        with self.assertRaisesRegex(ValueError, "Unknown evidence kind"):
            ber.parse_evidence(link("eSIM iOS", "a:1", "maybe"))

    def test_text_without_links_raises(self):
        with self.assertRaisesRegex(ValueError, "no parsable link"):
            ber.parse_evidence("see source")


class StrongestTests(unittest.TestCase):
    def test_ranking(self):
        self.assertEqual(
            ber.strongest(["export allowlist only", "generated emission"]), "generated emission"
        )
        self.assertEqual(ber.strongest(["declaration only", "tracking call"]), "tracking call")

    def test_empty(self):
        self.assertEqual(ber.strongest([]), "")
        self.assertEqual(ber.strongest(["", ""]), "")


class BuildRegistryTests(unittest.TestCase):
    def build(self, mobile=(), catalogue=(), additional=()):
        tables = {
            ber.MOBILE: [dict(zip(MOBILE_HEADER, r, strict=True)) for r in mobile],
            ber.CATALOGUE: [dict(zip(CATALOGUE_HEADER, r, strict=True)) for r in catalogue],
            ber.ADDITIONAL: [dict(zip(ADDITIONAL_HEADER, r, strict=True)) for r in additional],
        }
        return ber.build_registry(tables)

    def test_duplicate_catalogue_rows_merge_into_one_entry(self):
        ev = link("OtterWay iOS", "Root.swift:1", "tracking call")
        reg = self.build(
            catalogue=[
                catalogue_row("app_opened", "Foundation", "Tracking call", ev),
                catalogue_row("app_opened", "App navigation", "Tracking call", ev),
            ]
        )
        self.assertEqual(list(reg), [("app_opened", "OtterWay")])
        entry = reg[("app_opened", "OtterWay")]
        self.assertEqual(entry.get("category"), "Foundation ; App navigation")
        self.assertEqual(len(entry.evidence), 1)  # same link not duplicated
        self.assertEqual(len(entry.source_refs), 2)

    def test_no_match_row_uses_default_product_and_is_not_recorded(self):
        reg = self.build(
            mobile=[mobile_row("APP-EVENT-1", "app_x", "No match in current scan", "—")]
        )
        entry = reg[("app_x", "RoaminRabbit eSIM")]
        self.assertFalse(entry.is_recorded)
        self.assertEqual(entry.strongest_evidence, ber.NO_MATCH)
        self.assertEqual(entry.get("priority"), "P0")

    def test_additional_event_spanning_two_products_splits(self):
        cell = " · ".join(
            [
                link("eSIM iOS", "a:1", "tracking call"),
                link("OtterWay backend", "b:2", "export allowlist only"),
            ]
        )
        reg = self.build(additional=[["`shared_event`", "Tracking call", cell, "—"]])
        self.assertTrue(reg[("shared_event", "RoaminRabbit eSIM")].is_recorded)
        other = reg[("shared_event", "OtterWay")]
        self.assertFalse(other.is_recorded)
        self.assertEqual(other.platform_evidence("Backend"), "export allowlist only")

    def test_declaration_and_allowlist_only_are_not_recorded(self):
        reg = self.build(
            additional=[
                ["decl", "Declaration only", link("eSIM Android", "c:1", "declaration only"), "—"],
                [
                    "allow",
                    "Export allowlist only",
                    link("OtterWay backend", "d:1", "export allowlist only"),
                    "—",
                ],
            ]
        )
        self.assertFalse(any(e.is_recorded for e in reg.values()))

    def test_generated_emission_counts_as_recorded(self):
        reg = self.build(
            additional=[
                [
                    "gen",
                    "Generated emission",
                    link("eSIM backend", "m.ts:1", "generated emission"),
                    "alias_x",
                ]
            ]
        )
        entry = reg[("gen", "RoaminRabbit eSIM")]
        self.assertTrue(entry.is_recorded)
        self.assertEqual(entry.get("exporter_alias"), "alias_x")

    def test_platform_link_prefers_strongest(self):
        cell = " · ".join(
            [
                link("Legacy web", "old.tsx:1", "declaration only"),
                link("Customer web", "new.tsx:2", "tracking call"),
            ]
        )
        reg = self.build(additional=[["web_evt", "Tracking call", cell, "—"]])
        self.assertEqual(
            reg[("web_evt", "RoaminRabbit eSIM")].platform_link("Web").location, "new.tsx:2"
        )

    def test_empty_event_name_raises(self):
        with self.assertRaisesRegex(ValueError, "Empty event name"):
            self.build(
                additional=[["—", "Tracking call", link("eSIM iOS", "a:1", "tracking call"), "—"]]
            )

    def test_additional_row_without_evidence_raises(self):
        with self.assertRaisesRegex(ValueError, "Cannot determine product"):
            self.build(additional=[["orphan", "Tracking call", "—", "—"]])


class EndToEndTests(unittest.TestCase):
    def test_synthetic_snapshot_builds_workbook_and_validates(self):
        ev = link("eSIM iOS", "a.swift:1", "tracking call")
        text = "\n".join(
            [
                "# Event Implementation Snapshot — 2099-01-01 00:00 WIB",
                "The **1 distinct event names with a tracking call or generated emission**, "
                "covering 1 repository/event pairs. The 1 Mobile App Events rows and 1 Event Catalogue rows",
                "# Scope and reading guide",
                table(
                    ["Current evidence on historical rows", "Rows"],
                    [["Tracking call", "1"], ["No match in current scan", "1"]],
                ),
                "## Mobile App Events",
                table(MOBILE_HEADER, [mobile_row("APP-EVENT-1", "app_a", "Tracking call", ev)]),
                "## Event Catalogue",
                table(
                    CATALOGUE_HEADER,
                    [catalogue_row("trip_x", "Trips", "No match in current scan", "—")],
                ),
                "## Additional event names found in current code",
                table(
                    ADDITIONAL_HEADER,
                    [
                        [
                            "`extra`",
                            "Declaration only",
                            link("eSIM Android", "k:1", "declaration only"),
                            "—",
                        ]
                    ],
                ),
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "snap.md"
            src.write_text(text, encoding="utf-8")
            out = Path(tmp) / "out.xlsx"
            self.assertEqual(ber.main([str(src), "--out", str(out)]), 0)

            from openpyxl import load_workbook

            wb = load_workbook(out)
            self.assertEqual(
                wb.sheetnames,
                [
                    "README",
                    "Event Registry",
                    "Ref – Mobile App Events",
                    "Ref – Event Catalogue",
                    "Ref – Additional Events",
                ],
            )
            ws = wb["Event Registry"]
            self.assertEqual(ws.max_row - 1, 3)
            header = [c.value for c in ws[1]]
            ios_col = header.index("iOS evidence link")
            row = next(r for r in ws.iter_rows(min_row=2) if r[0].value == "app_a")
            self.assertEqual(row[ios_col].hyperlink.target, URL.format(repo="repo-a"))

    def test_missing_section_returns_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "snap.md"
            src.write_text("# Empty\n", encoding="utf-8")
            self.assertEqual(ber.main([str(src), "--out", str(Path(tmp) / "o.xlsx")]), 1)


class RealSnapshotTests(unittest.TestCase):
    """Checks the committed export against the counts the snapshot states about itself."""

    SNAPSHOTS = sorted(
        (ROOT / "docs" / "data-dictionary").glob("Event Implementation Snapshot*.md")
    )

    @unittest.skipUnless(SNAPSHOTS, "no snapshot export in docs/data-dictionary")
    def test_all_validation_checks_pass(self):
        text = self.SNAPSHOTS[-1].read_text(encoding="utf-8")
        tables = ber.parse_tables(text)
        checks = ber.validate(text, tables, ber.build_registry(tables))
        failed = [c for c in checks if not c[3]]
        self.assertEqual(failed, [])


if __name__ == "__main__":
    unittest.main()
