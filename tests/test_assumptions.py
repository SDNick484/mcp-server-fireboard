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
import shlex
from pathlib import Path

import pytest
from mcp import Client

from fireboard_mcp import cli
from fireboard_mcp.assumptions import ASSUMPTIONS, BY_ID, Assumption, contradicted, unverified
from fireboard_mcp.config import SETTINGS_ENV
from fireboard_mcp.server import mcp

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


# --- the checklist a person follows -----------------------------------------------------------------


def checklist() -> str:
    return (ROOT / "HARDWARE_VALIDATION.md").read_text(encoding="utf-8")


def items_by_step(text: str) -> dict[str, set[str]]:
    """The ids that have an item, "- `F-...`: what to do", under each numbered step."""
    found: dict[str, set[str]] = {}
    step = None
    for row in text.splitlines():
        if row.startswith("## "):
            heading = re.match(r"## (\d+)\. ", row)
            step = heading[1] if heading else None
        elif step:
            found.setdefault(step, set()).update(re.findall(r"^- `(F-[A-Z0-9-]+)`:", row))
    return found


def test_every_assumption_has_an_item_under_the_step_that_the_table_names():
    table = dict(re.findall(r"^\| `(F-[A-Z0-9-]+)` \| (\d) \|$", checklist(), re.M))
    assert set(table) == set(BY_ID)
    items = items_by_step(checklist())
    assert [f"{a} has no item under step {step}" for a, step in table.items() if a not in items[step]] == []
    assert [f"{a} is under step {s}" for s, found in items.items() for a in found if table[a] != s] == []


def commands() -> list[list[str]]:
    """Every ``mcp-server-fireboard`` command in the checklist, as arguments."""
    text = checklist()
    lines = [line for block in re.findall(r"```sh\n(.*?)```", text, re.S) for line in block.splitlines()]
    lines += re.findall(r"`(mcp-server-fireboard [^`\n]+)`", re.sub(r"```.*?```", "", text, flags=re.S))
    found = [line.partition("mcp-server-fireboard ")[2] for line in lines if line.startswith("mcp-server-fireboard ")]
    return [shlex.split(command, comments=True) for command in found]


@pytest.mark.anyio
async def test_every_command_in_the_checklist_exists():
    found = commands()
    assert {c[0] for c in found} >= {"login", "check", "doctor", "call"}
    async with Client(mcp) as client:
        tools = {tool.name: tool.input_schema for tool in (await client.list_tools()).tools}
    for command in found:
        args = cli.build_parser().parse_args(command)  # exits when an option does not exist
        if args.cmd == "call":
            name = args.tool if args.tool in tools else f"fireboard_{args.tool}"
            assert name in tools, command
            assert {pair.partition("=")[0] for pair in args.args} <= set(tools[name].get("properties", {})), command
    assert set(re.findall(r"(?<![\w/])fireboard_[a-z_]+[a-z]\b", checklist())) <= set(tools)
    assert set(re.findall(r"\bFIREBOARD_[A-Z_]+[A-Z]\b", checklist())) <= set(SETTINGS_ENV)
