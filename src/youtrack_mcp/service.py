"""Tool logic, independent of MCP so it can be tested directly.

``server.py`` only registers these methods as MCP tools and maps errors.
"""

from __future__ import annotations

from datetime import UTC, datetime

import anyio

from . import sla
from .backends.base import Backend
from .config import Settings
from .models import (
    Comment,
    CommentResult,
    DueItem,
    DueReport,
    Issue,
    IssueDetail,
    IssueSummary,
    OverdueBands,
    SearchResult,
    SlaStatus,
)

MAX_SEARCH_LIMIT = 100
DESCRIPTION_CHARS = 4000
COMMENT_CHARS = 1500
MAX_COMMENT_TEXT = 10_000
HISTORY_CONCURRENCY = 8


def _trim(text: str | None, limit: int) -> tuple[str | None, bool]:
    if text is None or len(text) <= limit:
        return text, False
    return text[:limit].rstrip() + " [...truncated]", True


WRITE_DISABLED_REASON = (
    "Writing is disabled. This server runs read-only unless YOUTRACK_ALLOW_WRITE=true is set "
    "in its environment. Nothing was posted."
)


class OpsService:
    def __init__(self, backend: Backend, settings: Settings) -> None:
        self.backend = backend
        self.settings = settings

    def _now(self) -> datetime:
        return datetime.now(UTC)

    # -- reads ---------------------------------------------------------------------

    async def search_issues(self, query: str, limit: int = 20) -> SearchResult:
        limit = max(1, min(limit, MAX_SEARCH_LIMIT))
        issues = await self.backend.search(query, limit)
        return SearchResult(
            query=query,
            count=len(issues),
            limit=limit,
            issues=[IssueSummary.from_issue(i) for i in issues],
        )

    async def get_issue(self, issue_id: str, max_comments: int = 10) -> IssueDetail:
        issue = await self.backend.get_issue(issue_id)
        description, truncated = _trim(issue.description, DESCRIPTION_CHARS)
        max_comments = max(0, max_comments)
        recent = issue.comments[-max_comments:] if max_comments else []
        comments = [
            Comment(id=c.id, author=c.author, created=c.created, text=_trim(c.text, COMMENT_CHARS)[0] or "")
            for c in recent
        ]
        return IssueDetail(
            id=issue.id,
            summary=issue.summary,
            project=issue.project,
            state=issue.state,
            priority=issue.priority,
            assignee=issue.assignee,
            reporter=issue.reporter,
            created=issue.created,
            updated=issue.updated,
            resolved=issue.resolved,
            due=issue.due,
            url=issue.url,
            custom_fields=issue.custom_fields,
            description=description,
            description_truncated=truncated,
            comments=comments,
            comments_omitted=len(issue.comments) - len(recent),
        )

    async def _compute(self, issue: Issue, as_of: datetime) -> sla.SlaComputation:
        history = await self.backend.get_state_history(issue.id) if issue.due else []
        return sla.compute_sla(
            due_at=issue.due,
            created=issue.created,
            resolved=issue.resolved,
            current_state=issue.state,
            history=history,
            as_of=as_of,
            is_paused=self.settings.is_paused_state,
        )

    async def sla_status(self, issue_id: str, as_of: str | None = None) -> SlaStatus:
        tz = self.settings.tz
        when = sla.parse_as_of(as_of, tz, self._now())
        issue = await self.backend.get_issue(issue_id)
        comp = await self._compute(issue, when)
        remaining = None
        if comp.breach_at is not None and not comp.resolved:
            remaining = sla.minutes(comp.breach_at - when)
        return SlaStatus(
            issue_id=issue.id,
            summary=issue.summary,
            state=issue.state,
            status=comp.status,
            as_of=when,
            timezone=self.settings.timezone,
            due_at=comp.due_at,
            paused_minutes=sla.minutes(comp.paused),
            ignored_paused_minutes=sla.minutes(comp.ignored_paused),
            currently_paused=comp.currently_paused,
            breach_at=comp.breach_at,
            breach_at_local=sla.format_local(comp.breach_at, tz) if comp.breach_at else None,
            minutes_remaining=remaining,
            explanation=sla.explain(comp, tz),
        )

    async def list_due_and_overdue(self, project: str, as_of: str | None = None) -> DueReport:
        tz = self.settings.tz
        when = sla.parse_as_of(as_of, tz, self._now())
        issues = await self.backend.open_issues_with_due_date(project)

        results: dict[str, sla.SlaComputation] = {}
        limiter = anyio.CapacityLimiter(HISTORY_CONCURRENCY)

        async def work(issue: Issue) -> None:
            async with limiter:
                results[issue.id] = await self._compute(issue, when)

        async with anyio.create_task_group() as tg:
            for issue in issues:
                tg.start_soon(work, issue)

        today = sla.local_date(when, tz)
        due_today: list[DueItem] = []
        bands = OverdueBands()
        for issue in sorted(issues, key=lambda i: i.id):
            comp = results[issue.id]
            if comp.breach_at is None or comp.due_at is None:
                continue
            breach_day = sla.local_date(comp.breach_at, tz)
            if breach_day > today:
                continue
            days = sla.days_overdue(comp.breach_at, when, tz)
            item = DueItem(
                issue_id=issue.id,
                summary=issue.summary,
                state=issue.state,
                priority=issue.priority,
                assignee=issue.assignee,
                due_at=comp.due_at,
                breach_at=comp.breach_at,
                breach_at_local=sla.format_local(comp.breach_at, tz),
                paused_minutes=sla.minutes(comp.paused),
                currently_paused=comp.currently_paused,
                breached=when > comp.breach_at,
                days_overdue=days,
            )
            if days == 0:
                due_today.append(item)
            else:
                getattr(bands, sla.overdue_band(days)).append(item)

        due_today.sort(key=lambda i: i.breach_at)
        for band in (bands.days_1_7, bands.days_8_30, bands.days_31_plus):
            band.sort(key=lambda i: i.breach_at)
        counts = {
            "due_today": len(due_today),
            "overdue_1_7d": len(bands.days_1_7),
            "overdue_8_30d": len(bands.days_8_30),
            "overdue_31d_plus": len(bands.days_31_plus),
            "open_with_due_date": len(issues),
        }
        return DueReport(
            project=project,
            as_of=when,
            timezone=self.settings.timezone,
            today=today.isoformat(),
            due_today=due_today,
            overdue=bands,
            counts=counts,
        )

    # -- writes --------------------------------------------------------------------

    async def add_comment(self, issue_id: str, text: str) -> CommentResult:
        if not self.settings.allow_write:
            return CommentResult(posted=False, issue_id=issue_id, reason=WRITE_DISABLED_REASON)
        text = text.strip()
        if not text:
            return CommentResult(posted=False, issue_id=issue_id, reason="The comment text is empty.")
        if len(text) > MAX_COMMENT_TEXT:
            return CommentResult(
                posted=False,
                issue_id=issue_id,
                reason=f"The comment is longer than {MAX_COMMENT_TEXT} characters.",
            )
        comment = await self.backend.add_comment(issue_id, text)
        return CommentResult(posted=True, issue_id=issue_id, comment_id=comment.id)

    # -- resource ------------------------------------------------------------------

    def sla_policy(self) -> dict[str, object]:
        return {
            "rule": "breach_at = due_at + paused minutes",
            "paused_states": list(self.settings.paused_states),
            "state_field": self.settings.state_field,
            "due_field": self.settings.due_field,
            "timezone": self.settings.timezone,
            "pauses_after_breach": "ignored: a pause that starts after the breach time does not move it",
            "overdue_bands": {
                "days_1_7": "1 to 7 calendar days past the breach date",
                "days_8_30": "8 to 30 calendar days",
                "days_31_plus": "more than 30 calendar days",
            },
            "backend": self.backend.name,
            "write_enabled": self.settings.allow_write,
        }
