"""fireboard_get_status: what is configured and what the server may do.

It always answers, also with nothing configured, and makes no FireBoard call. Devices, probes, the Drive,
and the budget join it with the shared reads.
"""

from __future__ import annotations

from typing import NotRequired

from typing_extensions import TypedDict

from ..app import get_settings, mcp
from ..config import Cooker
from ..remote import tier
from ..tools import READ_ONLY

NOT_CONFIGURED = (
    "No FireBoard token is configured. Set FIREBOARD_TOKEN, or put the token in the file named token in the "
    "config directory, then restart. The README has the settings."
)


class CookerProfile(TypedDict):
    name: str
    type: str  # kettle, kamado, or other
    channel: int  # the channel its pit probe is plugged into
    device: str | None
    minimum_f: int
    maximum_f: int
    max_increase_f: int
    max_fan_percent: int
    advice: str


class Status(TypedDict):
    configured: bool  # false: there is no token
    writes_enabled: bool  # FIREBOARD_ALLOW_WRITES; off by default
    dry_run: bool  # true: Drive tools report what they would send and send nothing
    call_budget: int  # FireBoard calls this server may make in 5 minutes
    mqtt_configured: bool
    cookers: list[CookerProfile]
    problems: list[str]  # what is wrong with the configuration, one sentence each
    hint: NotRequired[str]  # only when nothing is configured: what to do


def _profile(cooker: Cooker) -> CookerProfile:
    return {
        "name": cooker.name,
        "type": cooker.type,
        "channel": cooker.channel,
        "device": cooker.device,
        "minimum_f": cooker.minimum_f,
        "maximum_f": cooker.maximum_f,
        "max_increase_f": cooker.max_increase_f,
        "max_fan_percent": cooker.max_fan_percent,
        "advice": cooker.advice,
    }


@mcp.tool(title="Get server status", annotations=READ_ONLY)
@tier("read")
async def fireboard_get_status() -> Status:
    """Returns how this FireBoard server is set up: token, writes, cooker profiles, and configuration problems.

    Use it when asked "is the FireBoard set up?", "which pit, grill, egg, or kettle profiles are there?", or
    "can you control the fan or blower?"; call it first when unsure.

    Cooker temperature limits are in degrees Fahrenheit. It reports configuration only, not temperatures, so
    there is no data age, and it costs no FireBoard API calls. writes_enabled false means nothing is sent to
    the Drive until the person sets FIREBOARD_ALLOW_WRITES=1.
    """
    s = get_settings()
    status: Status = {
        "configured": s.token is not None,
        "writes_enabled": s.allow_writes,
        "dry_run": s.dry_run,
        "call_budget": s.call_budget,
        "mqtt_configured": s.mqtt_url is not None,
        "cookers": [_profile(c) for c in s.cookers],
        "problems": list(s.problems),
    }
    if s.token is None:
        status["hint"] = NOT_CONFIGURED
    return status
