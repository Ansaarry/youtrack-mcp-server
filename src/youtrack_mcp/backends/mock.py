"""In-memory backend backed by a JSON fixture.

It is the default when no YouTrack token is configured, so the server can be tried
without any account. It understands a small subset of YouTrack query syntax, enough
for the tools and the example prompts:

* ``project: SHOP``, ``State: {Pending live}``, ``Priority: Critical, Major``
* any custom field in the fixture, for example ``Subsystem: Checkout``
* ``Assignee: a.khan``, ``Assignee: Unassigned``, ``Reporter: support.bot``
* ``#Unresolved``, ``#Resolved``, ``has: {Due Date}``
* free words, matched case-insensitively against ID, summary and description

Anything else is treated as free text. The real backend sends the query to YouTrack
untouched.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from importlib import resources
from pathlib import Path
from typing import Any

from ..models import Comment, Issue, StateChange
from .base import IssueNotFoundError

_FIELD_RE = re.compile(
    r"(?P<key>\{[^}]+\}|[A-Za-z][\w-]*)\s*:\s*"
    r"(?P<values>(?:\{[^}]*\}|[^\s,{}]+)(?:\s*,\s*(?:\{[^}]*\}|[^\s,{}]+))*)"
)
_TAG_RE = re.compile(r"#(?P<tag>\{[^}]+\}|[\w-]+)")


def _unbrace(text: str) -> str:
    text = text.strip()
    return text[1:-1].strip() if text.startswith("{") and text.endswith("}") else text


def _split_values(raw: str) -> list[str]:
    return [_unbrace(v) for v in re.findall(r"\{[^}]*\}|[^\s,{}]+", raw)]


def _parse_dt(value: str | None, shift: timedelta) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC) + shift


class MockBackend:
    name = "mock"

    def __init__(
        self,
        fixture: str | Path | None = None,
        *,
        shift_to_now: bool = True,
        now: datetime | None = None,
    ) -> None:
        raw = self._load(fixture)
        reference = _parse_dt(raw["reference_time"], timedelta())
        assert reference is not None
        self.reference_time = reference
        shift = timedelta()
        if shift_to_now:
            # Whole days only, so times of day in the fixture stay realistic.
            shift = timedelta(days=((now or datetime.now(UTC)) - reference).days)
        self.shift = shift
        self.base_url = raw.get("base_url", "https://youtrack.example.com")
        self._issues: dict[str, Issue] = {}
        self._history: dict[str, list[StateChange]] = {}
        for item in raw["issues"]:
            issue, history = self._to_issue(item, shift)
            self._issues[issue.id.upper()] = issue
            self._history[issue.id.upper()] = history
        self._comment_seq = 0

    @staticmethod
    def _load(fixture: str | Path | None) -> dict[str, Any]:
        if fixture is None:
            text = resources.files("youtrack_mcp.data").joinpath("sample_issues.json").read_text("utf-8")
        else:
            text = Path(fixture).read_text("utf-8")
        return json.loads(text)

    def _to_issue(self, item: dict[str, Any], shift: timedelta) -> tuple[Issue, list[StateChange]]:
        comments = [
            Comment(
                id=f"{item['id']}-c{i}",
                author=c.get("author"),
                created=_parse_dt(c["created"], shift),
                text=c["text"],
            )
            for i, c in enumerate(item.get("comments", []), start=1)
        ]
        history = [
            StateChange(at=_parse_dt(h["at"], shift), from_state=h.get("from"), to_state=h.get("to"))
            for h in item.get("state_history", [])
        ]
        custom = {"Type": item.get("type"), "Subsystem": item.get("subsystem")}
        issue = Issue(
            id=item["id"],
            summary=item["summary"],
            project=item["project"],
            state=item.get("state"),
            priority=item.get("priority"),
            assignee=item.get("assignee"),
            reporter=item.get("reporter"),
            created=_parse_dt(item["created"], shift),
            updated=_parse_dt(item.get("updated"), shift),
            resolved=_parse_dt(item.get("resolved"), shift),
            due=_parse_dt(item.get("due"), shift),
            description=item.get("description"),
            custom_fields={k: v for k, v in custom.items() if v is not None},
            comments=comments,
            url=f"{self.base_url}/issue/{item['id']}",
        )
        return issue, sorted(history, key=lambda h: h.at)

    # -- query matching ------------------------------------------------------

    @staticmethod
    def _field_value(issue: Issue, key: str) -> str | None:
        key = key.casefold()
        direct = {
            "project": issue.project,
            "state": issue.state,
            "priority": issue.priority,
            "assignee": issue.assignee,
            "reporter": issue.reporter,
            "issue id": issue.id,
            "id": issue.id,
        }
        if key in direct:
            return direct[key]
        for name, value in issue.custom_fields.items():
            if name.casefold() == key:
                return value
        return None

    def _matches(self, issue: Issue, query: str) -> bool:
        rest = query
        for match in _FIELD_RE.finditer(query):
            key = _unbrace(match.group("key"))
            values = _split_values(match.group("values"))
            if key.casefold() == "has":
                if not all(self._has(issue, v) for v in values):
                    return False
            else:
                actual = self._field_value(issue, key)
                if not any(self._value_equals(actual, v) for v in values):
                    return False
            rest = rest.replace(match.group(0), " ")
        for match in _TAG_RE.finditer(rest):
            tag = _unbrace(match.group("tag")).casefold()
            if tag == "unresolved" and issue.resolved is not None:
                return False
            if tag == "resolved" and issue.resolved is None:
                return False
            if tag not in ("unresolved", "resolved") and tag not in self._all_values(issue):
                return False
            rest = rest.replace(match.group(0), " ")
        haystack = f"{issue.id} {issue.summary} {issue.description or ''}".casefold()
        return all(word.casefold() in haystack for word in rest.split())

    @staticmethod
    def _value_equals(actual: str | None, wanted: str) -> bool:
        if wanted.casefold() in ("unassigned", "null", "no value"):
            return actual is None
        return actual is not None and actual.casefold() == wanted.casefold()

    @staticmethod
    def _has(issue: Issue, field: str) -> bool:
        if field.casefold() in ("due date", "due"):
            return issue.due is not None
        if field.casefold() == "assignee":
            return issue.assignee is not None
        if field.casefold() == "comments":
            return bool(issue.comments)
        return issue.custom_fields.get(field) is not None

    @staticmethod
    def _all_values(issue: Issue) -> set[str]:
        values: Iterable[str | None] = (
            issue.state,
            issue.priority,
            issue.assignee,
            issue.project,
            *issue.custom_fields.values(),
        )
        return {v.casefold() for v in values if v}

    # -- Backend interface ---------------------------------------------------

    async def search(self, query: str, limit: int) -> list[Issue]:
        found = [i for i in self._issues.values() if self._matches(i, query)]
        found.sort(key=lambda i: i.updated or i.created, reverse=True)
        return found[:limit]

    async def get_issue(self, issue_id: str) -> Issue:
        try:
            return self._issues[issue_id.strip().upper()]
        except KeyError:
            raise IssueNotFoundError(issue_id) from None

    async def get_state_history(self, issue_id: str) -> list[StateChange]:
        await self.get_issue(issue_id)
        return list(self._history[issue_id.strip().upper()])

    async def open_issues_with_due_date(self, project: str) -> list[Issue]:
        return [
            i
            for i in self._issues.values()
            if i.project.casefold() == project.strip().casefold() and i.resolved is None and i.due is not None
        ]

    async def add_comment(self, issue_id: str, text: str) -> Comment:
        issue = await self.get_issue(issue_id)
        self._comment_seq += 1
        comment = Comment(
            id=f"mock-{self._comment_seq}", author="mcp-server", created=datetime.now(UTC), text=text
        )
        issue.comments.append(comment)
        return comment

    async def aclose(self) -> None:
        return None
