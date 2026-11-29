"""MCP server definition: tools, one resource and one prompt.

Built on the official MCP Python SDK. In SDK v2 the FastMCP class is called
``MCPServer``; the decorator API is the same.
"""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager
from typing import Annotated, TypeVar

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from . import __version__
from .backends import Backend, BackendError, create_backend
from .config import ConfigError, Settings
from .models import CommentResult, DueReport, IssueDetail, SearchResult, SlaStatus
from .service import OpsService

log = logging.getLogger("youtrack_mcp")

T = TypeVar("T")

READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=True)

INSTRUCTIONS = """\
Tools for a YouTrack issue tracker used for engineering operations.
Use search_issues to find tickets (YouTrack query syntax), get_issue for one ticket's
details, sla_status for one ticket's breach time, and list_due_and_overdue for a
project's daily SLA picture. The SLA rule is in the youtrack://sla-policy resource:
breach time = due date + minutes spent in paused states. add_comment is refused unless
the operator has enabled writes."""


async def _call(awaitable: Awaitable[T]) -> T:
    """Turn backend errors into MCP tool errors with a readable message."""
    try:
        return await awaitable
    except BackendError as exc:
        raise ToolError(str(exc)) from exc
    except ValueError as exc:  # bad as_of strings and similar input problems
        raise ToolError(f"Invalid argument: {exc}") from exc


def build_server(settings: Settings, backend: Backend | None = None) -> MCPServer:
    """Create the MCP server. Pass ``backend`` to inject one (tests do this)."""
    backend = backend or create_backend(settings)
    service = OpsService(backend, settings)

    @asynccontextmanager
    async def lifespan(_: MCPServer) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await backend.aclose()

    mcp = MCPServer(
        name="youtrack",
        title="YouTrack operations",
        version=__version__,
        instructions=INSTRUCTIONS,
        lifespan=lifespan,
    )

    @mcp.tool(annotations=READ_ONLY)
    async def search_issues(
        query: Annotated[
            str,
            Field(
                description=(
                    "YouTrack search query, passed through unchanged. Examples: "
                    "'project: SHOP #Unresolved', 'State: {Pending live}', "
                    "'Priority: Critical updated: Today', 'checkout error sort by: updated desc'."
                )
            ),
        ],
        limit: Annotated[int, Field(ge=1, le=100, description="Maximum issues to return.")] = 20,
    ) -> SearchResult:
        """Search issues with YouTrack query syntax and return short summaries.

        Each result has the ID, summary, state, priority, assignee, due date and last update.
        Call get_issue for the description and comments of a specific issue.
        """
        return await _call(service.search_issues(query, limit))

    @mcp.tool(annotations=READ_ONLY)
    async def get_issue(
        issue_id: Annotated[str, Field(description="Readable issue ID, for example SHOP-101.")],
        max_comments: Annotated[
            int, Field(ge=0, le=50, description="How many of the most recent comments to include.")
        ] = 10,
    ) -> IssueDetail:
        """Get one issue: its fields, description and most recent comments.

        Long descriptions and comments are cut short to save context; the result says how
        much was left out.
        """
        return await _call(service.get_issue(issue_id, max_comments))

    @mcp.tool(annotations=READ_ONLY)
    async def sla_status(
        issue_id: Annotated[str, Field(description="Readable issue ID, for example SHOP-101.")],
        as_of: Annotated[
            str | None,
            Field(
                description=(
                    "Optional ISO date or datetime to evaluate at. A date means the start of that "
                    "day; a datetime without an offset is read in the configured time zone. "
                    "Defaults to now."
                )
            ),
        ] = None,
    ) -> SlaStatus:
        """Work out an issue's SLA: due date, paused minutes and exact breach time.

        breach time = due date + minutes the issue spent in a paused state (such as
        "Pending live" or "Blocked - external dependency"). A pause that starts after the
        issue has already breached does not count. Status is one of on_track, paused,
        breached, met or no_due_date. The explanation field is a plain-language summary.
        """
        return await _call(service.sla_status(issue_id, as_of))

    @mcp.tool(annotations=READ_ONLY)
    async def list_due_and_overdue(
        project: Annotated[str, Field(description="Project short name, for example SHOP.")],
        as_of: Annotated[
            str | None,
            Field(description="Optional ISO date or datetime to report as of. Defaults to now."),
        ] = None,
    ) -> DueReport:
        """List a project's open issues that are due today or overdue, using breach time.

        Breach time already includes paused minutes. "Due today" means the breach time falls on
        the as_of calendar date in the configured time zone (the breached flag says whether it
        has already passed). Overdue issues are grouped by calendar days late: 1-7, 8-30 and
        more than 30.
        """
        return await _call(service.list_due_and_overdue(project, as_of))

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True))
    async def add_comment(
        issue_id: Annotated[str, Field(description="Readable issue ID, for example SHOP-101.")],
        text: Annotated[str, Field(description="Comment text (YouTrack Markdown).", max_length=10_000)],
    ) -> CommentResult:
        """Post a comment on an issue. Disabled unless the server runs with YOUTRACK_ALLOW_WRITE=true.

        When writes are disabled the result has posted=false and a reason; nothing is sent to
        YouTrack. Show the user the exact text and get their agreement before calling this.
        """
        return await _call(service.add_comment(issue_id, text))

    @mcp.resource(
        "youtrack://sla-policy",
        name="sla-policy",
        title="SLA policy",
        description="How breach times are calculated, which states pause the clock, and the time zone.",
        mime_type="application/json",
    )
    def sla_policy() -> str:
        return json.dumps(service.sla_policy(), indent=2)

    @mcp.prompt(
        name="weekly_ops_review",
        title="Weekly ops review",
        description="Review a project's SLA position for the week and draft a short status update.",
    )
    def weekly_ops_review(
        project: Annotated[str, Field(description="Project short name, for example SHOP.")],
    ) -> str:
        return (
            f"Prepare the weekly operations review for project {project}.\n\n"
            "1. Read the youtrack://sla-policy resource so you apply the right paused states.\n"
            f"2. Call list_due_and_overdue with project={project}.\n"
            f"3. Call search_issues with 'project: {project} #Unresolved State: "
            "{Blocked - external dependency}' and with "
            f"'project: {project} #Unresolved State: {{Pending live}}'.\n"
            "4. For every Critical or Major issue that is overdue, call sla_status and get_issue "
            "and note the last comment.\n\n"
            "Then write the review with these sections: Summary (three sentences at most), "
            "Overdue by band, Due today, Paused (and what each is waiting on), Risks for next week. "
            "Use issue IDs, keep it factual, and do not invent owners or dates that the data does not "
            "show. Do not post anything to YouTrack."
        )

    return mcp


def main() -> None:
    """Console entry point: run the server over stdio."""
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(name)s: %(message)s")
    try:
        settings = Settings.from_env()
    except ConfigError as exc:
        print(f"youtrack-mcp-server: configuration error: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    log.info(
        "starting with %s backend, writes %s, time zone %s",
        settings.backend,
        "enabled" if settings.allow_write else "disabled",
        settings.timezone,
    )
    build_server(settings).run("stdio")


if __name__ == "__main__":
    main()
