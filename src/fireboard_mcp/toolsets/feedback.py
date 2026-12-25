"""fireboard_send_feedback: a local, scrubbed report about a flaw in this server's tools.

Off unless FIREBOARD_FEEDBACK=on. The switch is read when the server starts, so the tool is added to the
server in the lifespan (``register``) and removed when it stops (``unregister``); with the switch off it is
never in tools/list. Nothing is sent anywhere: the report goes to ``feedback.jsonl`` in the config
directory, and the result carries a prefilled issue link for the person to read and open.
"""

from __future__ import annotations

import logging
from importlib import metadata
from typing import Annotated, Literal

from pydantic import Field
from typing_extensions import TypedDict

from .. import __version__, redaction
from ..app import mcp
from ..config import Settings
from ..feedback import DESCRIPTION, MAX_DETAIL, MAX_SUMMARY, MAX_TOOL, FeedbackStore, issue_url
from ..logsafe import redact
from ..remote import tier
from ..tools import ACT, trim_tools

log = logging.getLogger(__name__)

FEEDBACK_TOOL = "fireboard_send_feedback"
FEEDBACK_FILE = "feedback.jsonl"
SERVER_NAME = "mcp-server-fireboard"
DESCRIPTION_TITLE = "Send feedback about this server"
TOOL_DESCRIPTION = (
    f"{DESCRIPTION} Use it when a tool lacked an option, its description was unclear, or an error did not help, "
    "and you had to work around it, or when the person asks you to send feedback. It reads no temperatures, "
    "so it has no unit or data age, and it costs no FireBoard API call."
)


class FeedbackResult(TypedDict):
    saved: bool
    status: Literal["new", "duplicate", "rejected", "refused", "error"]
    message: str
    occurrences: int | None  # how many times this report has been made; null when nothing was saved
    link: str | None  # a prefilled "new issue" link for the person to read and open; null when nothing was saved
    hint: str | None  # what to do with the link


def _repo_url() -> str | None:
    """This repository's address from the package's project URLs (Homepage), if the package is installed."""
    try:
        urls = metadata.metadata("mcp-server-fireboard").get_all("Project-URL") or []
    except metadata.PackageNotFoundError:
        return None
    for entry in urls:
        label, _, url = str(entry).partition(",")
        if label.strip().lower() == "homepage":
            return url.strip()
    return None


def _scrub(text: str) -> str:
    """Every free-text field passes through the shared log redactor before it is written or linked."""
    return redact(text)


def _install_redaction(settings: Settings) -> None:
    """Make the FireBoard rules apply here too, not only when the command line set up logging.

    ``install`` adds its rules once, however often it runs. The configured token is masked whatever its shape.
    """
    redaction.install()
    if settings.token:
        redaction.hide_token(settings.token)


def register(settings: Settings) -> bool:
    """Add fireboard_send_feedback if FIREBOARD_FEEDBACK is on; True when it was added."""
    if not settings.feedback:
        return False
    _install_redaction(settings)
    store = FeedbackStore(settings.config_dir / FEEDBACK_FILE, scrub=_scrub)

    async def fireboard_send_feedback(
        kind: Annotated[Literal["bug", "improvement", "feature"], Field(description="What sort of report this is.")],
        summary: Annotated[
            str, Field(min_length=1, max_length=MAX_SUMMARY, description="One short sentence saying what went wrong.")
        ],
        tool: Annotated[
            str | None,
            Field(max_length=MAX_TOOL, pattern=r"^[A-Za-z0-9_]+$", description="The tool this is about, if one."),
        ] = None,
        detail: Annotated[
            str | None,
            Field(
                max_length=MAX_DETAIL,
                description="What you tried, what happened, and what would have helped. No passwords or addresses.",
            ),
        ] = None,
        source: Annotated[
            Literal["agent", "user"], Field(description="'user' if the person asked you to send this feedback.")
        ] = "agent",
    ) -> FeedbackResult:
        result = store.record(
            kind, summary, tool=tool, detail=detail, source=source, server=SERVER_NAME, version=__version__
        )
        out: FeedbackResult = {
            "saved": bool(result["saved"]),
            "status": result["status"],
            "message": result["message"],
            "occurrences": result.get("occurrences"),
            "link": None,
            "hint": None,
        }
        if not out["saved"]:
            return out
        repo = _repo_url()
        try:
            if repo is not None:
                out["link"] = issue_url(repo, result["record"])
        except ValueError:
            log.warning("The package's Homepage URL can't be used for a feedback link")
        if out["link"] is None:
            out["message"] += " No issue link is available."
        else:
            out["hint"] = (
                "Offer this link to the person; do not open it yourself. Tell them to read the whole text first: "
                "it can include device or probe names from their household, and it becomes public only if they "
                "submit it."
            )
        return out

    mcp.add_tool(
        tier("everyday")(fireboard_send_feedback),
        name=FEEDBACK_TOOL,
        title=DESCRIPTION_TITLE,
        description=TOOL_DESCRIPTION,
        annotations=ACT,
    )
    trim_tools(mcp)  # trim_tools is idempotent: the tool gets the same treatment as the rest
    return True


def unregister() -> None:
    """Remove fireboard_send_feedback again, when the server stops."""
    mcp.remove_tool(FEEDBACK_TOOL)
