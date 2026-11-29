"""The interface every backend implements, plus the errors they raise."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from ..models import Comment, Issue, StateChange


class BackendError(Exception):
    """Base class for errors a backend reports to the tools layer."""


class IssueNotFoundError(BackendError):
    def __init__(self, issue_id: str) -> None:
        super().__init__(f"Issue {issue_id} was not found, or the token cannot see it.")
        self.issue_id = issue_id


class AuthError(BackendError):
    """The token is missing, invalid or lacks permission."""


class BadQueryError(BackendError):
    """YouTrack rejected the request, usually because of a malformed query."""


class UpstreamError(BackendError):
    """YouTrack is unreachable, timed out or returned a server error."""


@runtime_checkable
class Backend(Protocol):
    """Read and (optionally) write issues. Implementations must be safe to share."""

    name: str

    async def search(self, query: str, limit: int) -> list[Issue]:
        """Issues matching a YouTrack query, newest activity first, at most ``limit``."""
        ...

    async def get_issue(self, issue_id: str) -> Issue:
        """One issue including its comments. Raises ``IssueNotFoundError``."""
        ...

    async def get_state_history(self, issue_id: str) -> list[StateChange]:
        """Every change of the State field, oldest first."""
        ...

    async def open_issues_with_due_date(self, project: str) -> list[Issue]:
        """Unresolved issues in ``project`` that have a due date."""
        ...

    async def add_comment(self, issue_id: str, text: str) -> Comment:
        """Post a comment. Callers must check the write guard first."""
        ...

    async def aclose(self) -> None: ...
