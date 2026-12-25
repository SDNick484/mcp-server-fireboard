"""fireboard_set_drive_target and fireboard_drive_off. Every check and both sequences are in ``drive.py``.

Both descriptions say "experimental" until step 3 of HARDWARE_VALIDATION.md passes.
"""

from __future__ import annotations

from typing import Annotated, Any

from mcp.server.mcpserver import Context
from pydantic import Field

from .. import drive, reads
from ..app import mcp
from ..remote import tier
from ..tools import ACT_IDEMPOTENT, DESTRUCTIVE


@mcp.tool(title="Set the pit target", annotations=DESTRUCTIVE)
@tier("everyday")
async def fireboard_set_drive_target(
    target: Annotated[float, Field(description="The pit temperature to hold.", allow_inf_nan=False)],
    unit: Annotated[reads.Unit, Field(description="F or C: the unit the person used. Ask when it is not clear.")],
    ctx: Context[Any, Any],
    cooker: Annotated[
        str | None,
        Field(description="A cooker profile's exact name; needed when there are several.", max_length=80),
    ] = None,
    device: Annotated[
        str | None,
        Field(description="Only to check the profile's device: a title or key. Another one is refused.", max_length=80),
    ] = None,
) -> drive.TargetResult:
    """Experimental, not verified on hardware: sets the pit target that the FireBoard Drive fan holds, reads it back,
    and returns what the Drive then reported.

    Use it when a person asks to "set the pit, grill, egg, or kettle to 250" or to "raise the blower's setpoint".
    Never on your own idea, and never again by itself after any outcome. To stop the fan or blower, use
    fireboard_drive_off.

    outcome is confirmed (the Drive reports the target), sent_unconfirmed, unknown (it may have been applied),
    dry_run, or refused (not applied; code and message say why). Tell the person the outcome, the target with its unit,
    the advice, and the notice; never say more than the outcome does, and never that a fire is out or safe.
    The unit is required and the setpoint is sent in degrees Fahrenheit. It refuses when the pit reading is over 2
    minutes old. It takes 20 to 60 seconds and costs 2 FireBoard API calls, up to 5 with old data and a change of the
    control channel.
    """
    with reads.counting():
        return await drive.set_target(target, unit, cooker, device, ctx.report_progress)


@mcp.tool(title="Turn the Drive fan off", annotations=ACT_IDEMPOTENT)
@tier("power-off")
async def fireboard_drive_off(
    ctx: Context[Any, Any],
    device: Annotated[
        str | None,
        Field(
            description="A device's exact title or key; needed when it is not certain which fan runs.", max_length=80
        ),
    ] = None,
) -> drive.OffResult:
    """Experimental, not verified on hardware: tells the FireBoard Drive fan to stop, stops any target change that is
    running, and returns what the Drive then reported.

    Use it when someone wants the fan or blower off, or the pit, grill, egg, or kettle no longer driven. Do it at once:
    it needs no fresh data and no cooker profile, and repeating it does no harm.

    The coals stay hot: never say that the fire is out or safe to leave. outcome is confirmed (the Drive reports a
    setpoint of 0), sent_unconfirmed, unknown, dry_run, or refused. Unless it is confirmed, tell the person to check the
    fan on the device or unplug it. retry_after_seconds says when another attempt is possible. It costs 1 FireBoard API
    call, 1 more when no device list is stored, and 1 for the readback after 20 seconds. No temperature is set, so there
    is no unit; the readback has its own unit and time.
    """
    with reads.counting():
        return await drive.turn_off(device, ctx.report_progress)
