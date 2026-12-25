"""The USDA table row by row, and the wall between it and the tenderness targets."""

from __future__ import annotations

import inspect
import typing
from datetime import date

import pytest

from fireboard_mcp import food_safety
from fireboard_mcp.food_safety import (
    SAFE_MINIMUMS,
    SOURCE_URLS,
    TENDERNESS_TARGETS,
    USDA_TABLE_READ_ON,
    SafeMinimum,
    TendernessTarget,
    safe_minimum,
    tenderness_target,
)


@pytest.mark.parametrize(
    ("food", "temperature", "rest"),
    [
        ("Steak", 145, 3),
        ("brisket", 145, 3),
        ("pork chops", 145, 3),
        ("veal roast", 145, 3),
        ("lamb  shoulder", 145, 3),
        ("bison steaks", 145, 3),
        ("goat chops", 145, 3),
        ("fresh ham", 145, 3),
        ("USDA-inspected cooked ham", 140, 0),
        ("cooked ham", 165, 0),
        ("ham", 165, 0),
        ("ground beef", 160, 0),
        ("Burgers", 160, 0),
        ("sausages", 160, 0),
        ("venison", 160, 0),
        ("rabbit", 160, 0),
        ("chicken", 165, 0),
        ("Turkey Breast", 165, 0),
        ("duck", 165, 0),
        ("ground turkey", 165, 0),
        ("chicken sausage", 165, 0),
        ("stuffing", 165, 0),
        ("fish", 145, 0),
        ("egg dishes", 160, 0),
        ("casserole", 165, 0),
        ("leftovers", 165, 0),
    ],
)
def test_the_usda_values(food, temperature, rest):
    row = safe_minimum(food)
    assert (row.temperature_f, row.rest_minutes) == (temperature, rest)


@pytest.mark.parametrize(("food", "words"), [("shrimp", "opaque"), ("clams", "shells open"), ("eggs", "firm")])
def test_a_food_with_no_usda_number_gets_words_and_no_number(food, words):
    row = safe_minimum(food)
    assert row.temperature_f is None
    assert words in row.note


@pytest.mark.parametrize("food", ["", "beef", "pork", "beef jerky", "eggplant", "tofu", "raw chicken-fried steak"])
def test_an_unlisted_or_ambiguous_food_is_not_guessed(food):
    assert safe_minimum(food) is None


def test_every_row_has_its_source_and_date():
    assert all(row.source_url in SOURCE_URLS and row.read_on == USDA_TABLE_READ_ON for row in SAFE_MINIMUMS)
    assert isinstance(USDA_TABLE_READ_ON, date)


@pytest.mark.parametrize("table", [SAFE_MINIMUMS, TENDERNESS_TARGETS], ids=["safety", "tenderness"])
def test_a_name_is_in_one_row_and_can_be_found(table):
    names = [name for row in table for name in row.names]
    assert len(names) == len(set(names))
    assert all(name == " ".join(name.casefold().split()) for name in names)


def test_brisket_is_tender_long_after_it_is_safe():
    assert tenderness_target("Brisket").temperature_f == 203
    assert safe_minimum("Brisket").temperature_f == 145
    assert tenderness_target("chicken") is None


def test_no_tenderness_target_is_below_the_safe_minimum():
    for row in TENDERNESS_TARGETS:
        for safe in filter(None, map(safe_minimum, row.names)):
            assert row.temperature_f >= safe.temperature_f


def test_the_two_tables_share_no_entry_point():
    assert {type(row) for row in SAFE_MINIMUMS} == {SafeMinimum}
    assert {type(row) for row in TENDERNESS_TARGETS} == {TendernessTarget}
    assert not issubclass(SafeMinimum, TendernessTarget) and not issubclass(TendernessTarget, SafeMinimum)
    returns = {
        name: str(typing.get_type_hints(f)["return"])
        for name, f in inspect.getmembers(food_safety, inspect.isfunction)
        if f.__module__ == food_safety.__name__ and not name.startswith("_")
    }
    assert set(returns) == {"safe_minimum", "tenderness_target"}
    assert "Tenderness" not in returns["safe_minimum"] and "SafeMinimum" not in returns["tenderness_target"]


def test_a_tenderness_target_says_it_is_not_about_safety_and_cites_no_source():
    assert all("not a safety temperature" in row.label for row in TENDERNESS_TARGETS)
    assert not {"source_url", "read_on"} & set(TendernessTarget.__dataclass_fields__)
