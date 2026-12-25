"""Keep the assumption registry, the code, and the docs in step.

assumptions.py is the source of truth. This fails when:
- an assumption is missing from the README's verification table (or its confidence or status there differs),
  or from HARDWARE_VALIDATION.md
- the docs or code cite an id that isn't in the registry (a typo, or a removed assumption)
- an assumption is cited nowhere in the code or tests (nothing depends on it, so why keep it?)

The registry starts empty, and every rule above holds trivially then. The rules are also exercised on sample
data below, so one that stopped working fails now, not when the first real assumption lands.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from fireboard_mcp.assumptions import ASSUMPTIONS, BY_ID, Assumption, contradicted, unverified

ROOT = Path(__file__).parent.parent
ID = re.compile(r"\bF-[A-Z0-9]+(?:-[A-Z0-9]+)*\b")
DOCS = ("README.md", "HARDWARE_VALIDATION.md")
README_ROW = re.compile(r"^\| `(F-[A-Z0-9-]+)`\s*\| (\w+)\s*\| ([\w-]+)\s*\|$", re.M)


def cited_in(paths: list[Path]) -> set[str]:
    return {m for path in paths for m in ID.findall(path.read_text(encoding="utf-8"))}


def readme_rows(text: str) -> dict[str, tuple[str, str]]:
    return {r[0]: (r[1], r[2]) for r in README_ROW.findall(text)}


def code_files() -> list[Path]:
    code = sorted((ROOT / "src").rglob("*.py")) + sorted((ROOT / "tests").glob("test_*.py"))
    return [p for p in code if p.name not in ("assumptions.py", "test_assumptions.py")]


def test_ids_are_well_formed():
    assert all(ID.fullmatch(a.id) for a in ASSUMPTIONS)


@pytest.mark.parametrize("doc", DOCS)
def test_every_assumption_is_in_each_doc(doc):
    assert set(BY_ID) <= cited_in([ROOT / doc]), set(BY_ID) - cited_in([ROOT / doc])


@pytest.mark.parametrize("doc", DOCS)
def test_docs_cite_only_real_ids(doc):
    assert cited_in([ROOT / doc]) <= set(BY_ID)


def test_readme_table_matches_the_registry():
    rows = readme_rows((ROOT / "README.md").read_text(encoding="utf-8"))
    assert rows == {a.id: (a.confidence, a.status) for a in ASSUMPTIONS}


def test_code_cites_only_real_ids_and_every_id_is_used():
    cited = cited_in(code_files())
    assert cited <= set(BY_ID), cited - set(BY_ID)
    assert set(BY_ID) <= cited, f"assumptions nothing cites: {set(BY_ID) - cited}"


def test_the_readme_has_a_verification_table_to_check():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "## Verification status" in text and "| Assumption |" in text.split("## Verification status", 1)[1]


def test_hardware_validation_has_its_six_steps():
    text = (ROOT / "HARDWARE_VALIDATION.md").read_text(encoding="utf-8")
    assert re.findall(r"^## (\d+)\. ", text, re.M) == ["1", "2", "3", "4", "5", "6"]
    assert "## Before you start" in text and "## Which step confirms what" in text


# --- the rules themselves, on sample data -----------------------------------------------------
SAMPLE = (
    Assumption("F-X", "claim", "source", "low"),
    Assumption("F-Y", "claim", "source", "high", status="hardware-contradicted", note="saw otherwise"),
    Assumption("F-Z", "claim", "source", "high", status="hardware-verified", note="verified in lab"),
)


def test_sample_queries():
    assert [a.id for a in unverified(SAMPLE)] == ["F-X"]
    assert [a.id for a in contradicted(SAMPLE)] == ["F-Y"]


def test_sample_the_id_pattern_finds_ids_and_only_ids():
    text = "see F-CHART and `F-CHART-LIVE`, not UTF-8, F- or f-lower"
    assert set(ID.findall(text)) == {"F-CHART", "F-CHART-LIVE"}


def test_sample_a_readme_row_is_matched_with_its_confidence_and_status():
    text = "| Assumption | Confidence | Status |\n| --- | --- | --- |\n| `F-CHART` | low | simulator-only |\n"
    assert readme_rows(text) == {"F-CHART": ("low", "simulator-only")}


def test_sample_an_id_cited_nowhere_is_found_missing(tmp_path):
    cites = tmp_path / "uses.py"
    cites.write_text("# ASSUMPTION F-X\n")
    assert {a.id for a in SAMPLE} - cited_in([cites]) == {"F-Y", "F-Z"}
