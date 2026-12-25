"""USDA safe minimum internal temperatures and, apart from them, temperatures at which food turns tender.

The two tables never mix. ``safe_minimum`` reads only the first and ``tenderness_target`` only the second, and
their results are different types. A tenderness target is a matter of taste and says nothing about safety.

A food matches only by a name listed here. Anything else is None, which means "not in the table" and never
"safe": callers have to say so.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

FOODSAFETY_GOV = "https://www.foodsafety.gov/food-safety-charts/safe-minimum-internal-temperatures"
FSIS = (
    "https://www.fsis.usda.gov/food-safety/safe-food-handling-and-preparation/food-safety-basics/safe-temperature-chart"
)
SOURCE_URLS = (
    FOODSAFETY_GOV,
    FSIS,
)
USDA_TABLE_READ_ON = date(2026, 12, 25)  # the day the table below was checked against FOODSAFETY_GOV


@dataclass(frozen=True)
class SafeMinimum:
    food: str
    temperature_f: float | None  # None where the USDA gives a description and no number
    rest_minutes: int
    note: str
    names: tuple[str, ...]  # what people call it, in lower case and in the singular
    source_url: str = FOODSAFETY_GOV
    read_on: date = USDA_TABLE_READ_ON


@dataclass(frozen=True)
class TendernessTarget:
    food: str
    temperature_f: float
    names: tuple[str, ...]
    label: str = "custom tenderness target, not a safety temperature"


# One entry per row. A name that could mean two rows ("beef", whole or ground) is in neither, except "ham",
# which gets the stricter one.
SAFE_MINIMUMS: tuple[SafeMinimum, ...] = (
    SafeMinimum(
        "Beef, bison, goat, lamb, pork, and veal: steaks, roasts, and chops",
        145,
        3,
        "Whole cuts only. Let it rest 3 minutes.",
        (
            "whole cut",
            "steak",
            "roast",
            "chop",
            "beef steak",
            "beef roast",
            "brisket",
            "beef brisket",
            "chuck roast",
            "prime rib",
            "rib roast",
            "tri-tip",
            "beef rib",
            "short rib",
            "beef short rib",
            "bison steak",
            "bison roast",
            "goat chop",
            "goat roast",
            "lamb chop",
            "lamb roast",
            "leg of lamb",
            "rack of lamb",
            "lamb shoulder",
            "pork chop",
            "pork roast",
            "pork loin",
            "pork tenderloin",
            "pork shoulder",
            "pork butt",
            "boston butt",
            "pork belly",
            "pork rib",
            "sparerib",
            "spare rib",
            "baby back rib",
            "veal chop",
            "veal roast",
        ),
    ),
    SafeMinimum(
        "Ham, fresh or uncooked",
        145,
        3,
        "Raw ham. Let it rest 3 minutes.",
        ("fresh ham", "raw ham", "uncooked ham"),
    ),
    SafeMinimum(
        "Ham, cooked, packed in a USDA-inspected plant, reheated",
        140,
        0,
        "Only when it was packed in a USDA-inspected plant. Any other cooked ham needs 165 F.",
        ("usda-inspected cooked ham",),
    ),
    SafeMinimum(
        "Ham, cooked, any other, reheated",
        165,
        0,
        "140 F is enough for cooked ham packed in a USDA-inspected plant, and 145 F with a 3 minute rest for raw ham.",
        ("ham", "cooked ham", "precooked ham", "smoked ham"),
    ),
    SafeMinimum(
        "Ground meat and sausage, not poultry",
        160,
        0,
        "Poultry sausage and ground poultry need 165 F.",
        (
            "ground meat",
            "ground beef",
            "ground bison",
            "ground goat",
            "ground lamb",
            "ground pork",
            "ground veal",
            "burger",
            "hamburger",
            "meatball",
            "meatloaf",
            "sausage",
            "beef sausage",
            "pork sausage",
            "bratwurst",
        ),
    ),
    SafeMinimum(
        "Rabbit and venison",
        160,
        0,
        "",
        ("rabbit", "venison"),
    ),
    SafeMinimum(
        "Poultry, whole, in parts, ground, and in sausage",
        165,
        0,
        "Stuffing cooked in the bird needs 165 F too.",
        (
            "poultry",
            "chicken",
            "whole chicken",
            "chicken breast",
            "chicken thigh",
            "chicken leg",
            "chicken wing",
            "turkey",
            "whole turkey",
            "turkey breast",
            "turkey leg",
            "duck",
            "goose",
            "ground poultry",
            "ground chicken",
            "ground turkey",
            "chicken burger",
            "turkey burger",
            "poultry sausage",
            "chicken sausage",
            "turkey sausage",
        ),
    ),
    SafeMinimum(
        "Stuffing cooked in poultry",
        165,
        0,
        "",
        ("stuffing",),
    ),
    SafeMinimum(
        "Fish",
        145,
        0,
        "",
        ("fish", "salmon", "tuna", "trout", "cod", "halibut"),
    ),
    SafeMinimum(
        "Shellfish",
        None,
        0,
        "No temperature is given: cook until the flesh is pearly or white and opaque, or until the shells open.",
        ("shellfish", "shrimp", "lobster", "crab", "scallop", "clam", "oyster", "mussel"),
    ),
    SafeMinimum(
        "Raw eggs",
        None,
        0,
        "No temperature is given: cook until the yolk and white are firm.",
        ("egg", "raw egg"),
    ),
    SafeMinimum(
        "Egg dishes",
        160,
        0,
        "",
        ("egg dish", "frittata", "quiche"),
    ),
    SafeMinimum(
        "Casseroles",
        165,
        0,
        "",
        ("casserole",),
    ),
    SafeMinimum(
        "Leftovers",
        165,
        0,
        "",
        ("leftover",),
    ),
)

TENDERNESS_TARGETS: tuple[TendernessTarget, ...] = (
    TendernessTarget("Brisket", 203, ("brisket", "beef brisket")),
    TendernessTarget("Pork shoulder", 203, ("pork shoulder", "pork butt", "boston butt", "pulled pork")),
)


def _name(food: str) -> str:
    return " ".join(food.casefold().split())


def _matches(food: str, names: tuple[str, ...]) -> bool:
    name = _name(food)
    return name in names or name.removesuffix("s") in names or name.removesuffix("es") in names


def safe_minimum(food: str) -> SafeMinimum | None:
    """The USDA row for a food, or None when the table does not list that name. Safety only."""
    return next((row for row in SAFE_MINIMUMS if _matches(food, row.names)), None)


def tenderness_target(food: str) -> TendernessTarget | None:
    """A customary temperature for tender meat, or None. Never a safety temperature."""
    return next((row for row in TENDERNESS_TARGETS if _matches(food, row.names)), None)
