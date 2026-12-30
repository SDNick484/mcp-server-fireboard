"""The models are the interface between modules (docs/plans/v1.md section 1): fields may be added, never renamed."""

from __future__ import annotations

from dataclasses import FrozenInstanceError, fields
from datetime import UTC, datetime

import pytest

from fireboard_mcp import models
from fireboard_mcp.config import Cooker

INTERFACE = {
    models.Reading: "value unit observed_at source",
    models.Channel: "number label enabled reading alert_max alert_number",
    models.Drive: "output_percent output_raw setpoint channel mode mode_raw lid_paused observed_at",
    models.Device: "uuid key title model numeric_id channels drive battery_percent channel_count",
    models.Snapshot: "devices fetched_at source problems",
    models.Session: "id title started ended device_refs",
    models.Cook: "title device_key started ended sessions",
    models.Series: "device_key label channel kind points unit",
    models.KeptAlert: "label channel value_f unit_from",
    models.Note: "text at channel cut",
    models.SessionNotes: "fetched_at notes left_out unreadable",
    Cooker: "name type channel device minimum_f maximum_f max_increase_f max_fan_percent advice",
}


@pytest.mark.parametrize("cls", INTERFACE, ids=lambda cls: cls.__name__)
def test_fields_are_the_plans(cls):
    assert [f.name for f in fields(cls)] == INTERFACE[cls].split()


def test_models_are_frozen():
    reading = models.Reading(225.0, "F", datetime(2026, 1, 1, tzinfo=UTC), "cloud")
    with pytest.raises(FrozenInstanceError):
        reading.value = 0.0  # type: ignore[misc]
