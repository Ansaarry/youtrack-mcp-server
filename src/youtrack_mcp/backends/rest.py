"""Backend that talks to a real YouTrack instance over its REST API.

Endpoints used (all under ``{base_url}/api``):

* ``GET  /issues?query=&fields=&$top=&$skip=``                       search
* ``GET  /issues/{id}?fields=``                                     one issue
* ``GET  /issues/{id}/comments?fields=&$top=&$skip=``               comments
* ``GET  /issues/{id}/activities?categories=CustomFieldCategory``   State history
* ``POST /issues/{id}/comments?fields=``                            add a comment

YouTrack returns only the attributes named in ``fields``, so every call asks for exactly
what the models need. Authentication is a permanent token sent as a Bearer header.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import anyio
import httpx

from .. import __version__
from ..config import Settings
from ..models import Comment, Issue, StateChange
from .base import AuthError, BackendError, BadQueryError, IssueNotFoundError, UpstreamError

log = logging.getLogger(__name__)

PAGE_SIZE = 100
MAX_COMMENTS = 500
MAX_ACTIVITIES = 2000

ISSUE_FIELDS = (
    "id,idReadable,summary,description,created,updated,resolved,"
    "project(shortName,name),reporter(login,fullName),"
    "customFields($type,name,value($type,name,login,fullName,text,presentation,minutes))"
)
COMMENT_FIELDS = "id,text,created,author(login,fullName)"
ACTIVITY_FIELDS = "id,timestamp,field(name),added(name),removed(name)"

_RETRY_STATUSES = {502, 503, 504}


def _ms_to_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    return datetime.fromtimestamp(int(value) / 1000, tz=UTC)


def _value_to_text(value: Any) -> str | None:
    """Flatten a custom field value (enum, user, text, period, list) to a string."""
    if value is None:
        return None
    if isinstance(value, list):
        parts = [p for p in (_value_to_text(v) for v in value) if p]
        return ", ".join(parts) if parts else None
    if isinstance(value, dict):
        for key in ("name", "login", "presentation", "text", "fullName"):
            if value.get(key) is not None:
                return str(value[key])
        if value.get("minutes") is not None:
            return f"{value['minutes']}m"
        return None
    return str(value)


def _single_name(values: Any) -> str | None:
    if isinstance(values, list):
        return values[0].get("name") if values and isinstance(values[0], dict) else None
    if isinstance(values, dict):
        return values.get("name")
    return None


class YouTrackRestBackend:
    name = "rest"

    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        if not settings.base_url or not settings.token:
            raise BackendError("YouTrackRestBackend needs base_url and token")
        base = settings.base_url.rstrip("/")
        if base.endswith("/api"):
            base = base[: -len("/api")]
        self.base_url = base
        self.settings = settings
        self._client = httpx.AsyncClient(
            base_url=f"{base}/api",
            headers={
                "Authorization": f"Bearer {settings.token}",
                "Accept": "application/json",
                "User-Agent": f"youtrack-mcp-server/{__version__}",
            },
            timeout=httpx.Timeout(settings.timeout_seconds),
            transport=transport,
        )

    # -- HTTP plumbing ---------------------------------------------------------

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        not_found: Callable[[], BackendError] | None = None,
    ) -> Any:
        attempts = 2 if method == "GET" else 1
        for attempt in range(1, attempts + 1):
            try:
                response = await self._client.request(method, path, params=params, json=json)
            except httpx.TimeoutException as exc:
                if attempt < attempts:
                    continue
                raise UpstreamError(
                    f"YouTrack did not answer within {self.settings.timeout_seconds:g}s"
                ) from exc
            except httpx.TransportError as exc:
                if attempt < attempts:
                    continue
                raise UpstreamError(f"Could not reach YouTrack at {self.base_url}: {exc}") from exc
            if response.status_code in _RETRY_STATUSES and attempt < attempts:
                await anyio.sleep(0.5)
                continue
            return self._handle(response, not_found)
        raise UpstreamError("unreachable")  # pragma: no cover

    @staticmethod
    def _error_text(response: httpx.Response) -> str:
        try:
            body = response.json()
        except ValueError:
            return response.text[:200]
        if isinstance(body, dict):
            return str(body.get("error_description") or body.get("error") or body)[:300]
        return str(body)[:300]

    def _handle(self, response: httpx.Response, not_found: Callable[[], BackendError] | None) -> Any:
        status = response.status_code
        if status < 300:
            return response.json() if response.content else None
        detail = self._error_text(response)
        if status == 401:
            raise AuthError("YouTrack rejected the token (401). Check YOUTRACK_TOKEN.")
        if status == 403:
            raise AuthError(f"The token is not allowed to do this (403): {detail}")
        if status == 404 and not_found is not None:
            raise not_found()
        if status in (400, 404):
            raise BadQueryError(f"YouTrack rejected the request ({status}): {detail}")
        if status == 429:
            raise UpstreamError("YouTrack is rate limiting requests (429). Try again shortly.")
        raise UpstreamError(f"YouTrack returned HTTP {status}: {detail}")

    async def _paged(
        self,
        path: str,
        params: dict[str, Any],
        limit: int,
        not_found: Callable[[], BackendError] | None = None,
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        skip = 0
        while len(items) < limit:
            top = min(PAGE_SIZE, limit - len(items))
            page = await self._request(
                "GET", path, params={**params, "$top": top, "$skip": skip}, not_found=not_found
            )
            if not isinstance(page, list):
                raise UpstreamError(f"Unexpected response from {path}: expected a list")
            items.extend(page)
            if len(page) < top:
                break
            skip += len(page)
        return items

    @staticmethod
    def _issue_path(issue_id: str) -> str:
        return f"/issues/{quote(issue_id.strip(), safe='')}"

    # -- mapping -----------------------------------------------------------------

    def _to_issue(self, raw: dict[str, Any], comments: list[Comment] | None = None) -> Issue:
        fields: dict[str, Any] = {}
        types: dict[str, str] = {}
        for cf in raw.get("customFields") or []:
            fields[cf.get("name")] = cf.get("value")
            types[cf.get("name")] = cf.get("$type", "")

        due_raw = fields.pop(self.settings.due_field, None)
        due = _ms_to_dt(due_raw) if isinstance(due_raw, int | float) else None
        state = _value_to_text(fields.pop(self.settings.state_field, None))
        priority = _value_to_text(fields.pop("Priority", None))
        assignee = _value_to_text(fields.pop("Assignee", None))
        issue_id = raw.get("idReadable") or raw.get("id") or "?"
        reporter = raw.get("reporter") or {}
        project = raw.get("project") or {}
        return Issue(
            id=issue_id,
            summary=raw.get("summary") or "",
            project=project.get("shortName") or project.get("name") or "",
            state=state,
            priority=priority,
            assignee=assignee,
            reporter=reporter.get("login"),
            created=_ms_to_dt(raw.get("created")) or datetime.fromtimestamp(0, UTC),
            updated=_ms_to_dt(raw.get("updated")),
            resolved=_ms_to_dt(raw.get("resolved")),
            due=due,
            description=raw.get("description"),
            custom_fields={name: _value_to_text(value) for name, value in fields.items() if name},
            comments=comments or [],
            url=f"{self.base_url}/issue/{issue_id}",
        )

    @staticmethod
    def _to_comment(raw: dict[str, Any]) -> Comment:
        author = raw.get("author") or {}
        return Comment(
            id=raw.get("id"),
            author=author.get("login") or author.get("fullName"),
            created=_ms_to_dt(raw.get("created")) or datetime.fromtimestamp(0, UTC),
            text=raw.get("text") or "",
        )

    # -- Backend interface ---------------------------------------------------------

    async def search(self, query: str, limit: int) -> list[Issue]:
        raw = await self._paged("/issues", {"query": query, "fields": ISSUE_FIELDS}, limit)
        return [self._to_issue(item) for item in raw]

    async def get_issue(self, issue_id: str) -> Issue:
        path = self._issue_path(issue_id)

        def missing() -> BackendError:
            return IssueNotFoundError(issue_id)

        raw = await self._request("GET", path, params={"fields": ISSUE_FIELDS}, not_found=missing)
        comments_raw = await self._paged(
            f"{path}/comments", {"fields": COMMENT_FIELDS}, MAX_COMMENTS, not_found=missing
        )
        comments = sorted((self._to_comment(c) for c in comments_raw), key=lambda c: c.created)
        return self._to_issue(raw, comments)

    async def get_state_history(self, issue_id: str) -> list[StateChange]:
        raw = await self._paged(
            f"{self._issue_path(issue_id)}/activities",
            {"categories": "CustomFieldCategory", "fields": ACTIVITY_FIELDS},
            MAX_ACTIVITIES,
            not_found=lambda: IssueNotFoundError(issue_id),
        )
        changes = [
            StateChange(
                at=_ms_to_dt(item["timestamp"]),
                from_state=_single_name(item.get("removed")),
                to_state=_single_name(item.get("added")),
            )
            for item in raw
            if (item.get("field") or {}).get("name") == self.settings.state_field
            and item.get("timestamp") is not None
        ]
        return sorted(changes, key=lambda c: c.at)

    async def open_issues_with_due_date(self, project: str) -> list[Issue]:
        query = f"project: {{{project.strip()}}} #Unresolved has: {{{self.settings.due_field}}}"
        return await self.search(query, limit=1000)

    async def add_comment(self, issue_id: str, text: str) -> Comment:
        raw = await self._request(
            "POST",
            f"{self._issue_path(issue_id)}/comments",
            params={"fields": COMMENT_FIELDS},
            json={"text": text},
            not_found=lambda: IssueNotFoundError(issue_id),
        )
        return self._to_comment(raw)

    async def aclose(self) -> None:
        await self._client.aclose()
