"""Pydantic models shared by the backends, the SLA maths and the MCP tools.

All datetimes are timezone-aware. Backends convert YouTrack's millisecond epoch values
to UTC on the way in; the tools add local-time strings for the configured zone on the
way out.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field

# ---------------------------------------------------------------------------
# Domain models (what a backend returns)
# ---------------------------------------------------------------------------


class Comment(BaseModel):
    id: str | None = None
    author: str | None = None
    created: AwareDatetime
    text: str


class StateChange(BaseModel):
    """One change of the State field, taken from the issue's activity stream."""

    at: AwareDatetime
    from_state: str | None = None
    to_state: str | None = None


class Issue(BaseModel):
    id: str = Field(description="Readable issue ID, for example SHOP-123.")
    summary: str
    project: str
    state: str | None = None
    priority: str | None = None
    assignee: str | None = None
    reporter: str | None = None
    created: AwareDatetime
    updated: AwareDatetime | None = None
    resolved: AwareDatetime | None = None
    due: AwareDatetime | None = None
    description: str | None = None
    custom_fields: dict[str, str | None] = Field(default_factory=dict)
    comments: list[Comment] = Field(default_factory=list)
    url: str | None = None


# ---------------------------------------------------------------------------
# Tool results (what the model reads)
# ---------------------------------------------------------------------------


class IssueSummary(BaseModel):
    id: str
    summary: str
    state: str | None = None
    priority: str | None = None
    assignee: str | None = None
    due: datetime | None = None
    resolved: datetime | None = None
    updated: datetime | None = None

    @classmethod
    def from_issue(cls, issue: Issue) -> IssueSummary:
        return cls(
            id=issue.id,
            summary=issue.summary,
            state=issue.state,
            priority=issue.priority,
            assignee=issue.assignee,
            due=issue.due,
            resolved=issue.resolved,
            updated=issue.updated,
        )


class SearchResult(BaseModel):
    query: str
    count: int
    limit: int
    issues: list[IssueSummary]


class IssueDetail(BaseModel):
    id: str
    summary: str
    project: str
    state: str | None
    priority: str | None
    assignee: str | None
    reporter: str | None
    created: datetime
    updated: datetime | None
    resolved: datetime | None
    due: datetime | None
    url: str | None
    custom_fields: dict[str, str | None]
    description: str | None
    description_truncated: bool
    comments: list[Comment] = Field(description="Most recent comments, oldest first.")
    comments_omitted: int = Field(description="Older comments left out to save context.")


SlaState = Literal["on_track", "paused", "breached", "met", "no_due_date"]


class SlaStatus(BaseModel):
    issue_id: str
    summary: str
    state: str | None
    status: SlaState
    as_of: datetime
    timezone: str
    due_at: datetime | None
    paused_minutes: float = Field(description="Paused time that pushed the breach time back.")
    ignored_paused_minutes: float = Field(
        description="Paused time that started after the issue had already breached, so it does not count."
    )
    currently_paused: bool
    breach_at: datetime | None = Field(description="Due date plus paused minutes. Provisional while paused.")
    breach_at_local: str | None
    minutes_remaining: float | None = Field(
        description="Minutes until breach_at; negative means overdue. Null for resolved issues."
    )
    explanation: str


class DueItem(BaseModel):
    issue_id: str
    summary: str
    state: str | None
    priority: str | None
    assignee: str | None
    due_at: datetime
    breach_at: datetime
    breach_at_local: str
    paused_minutes: float
    currently_paused: bool
    breached: bool
    days_overdue: int = Field(description="Calendar days between breach date and as_of date, local time.")


class OverdueBands(BaseModel):
    days_1_7: list[DueItem] = Field(default_factory=list)
    days_8_30: list[DueItem] = Field(default_factory=list)
    days_31_plus: list[DueItem] = Field(default_factory=list)


class DueReport(BaseModel):
    project: str
    as_of: datetime
    timezone: str
    today: str = Field(description="The as_of calendar date in the configured time zone.")
    due_today: list[DueItem]
    overdue: OverdueBands
    counts: dict[str, int]


class CommentResult(BaseModel):
    posted: bool
    issue_id: str
    comment_id: str | None = None
    reason: str | None = None
