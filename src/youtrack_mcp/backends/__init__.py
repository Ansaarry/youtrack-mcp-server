"""Issue backends: a real YouTrack REST client and a fixture-backed mock."""

from __future__ import annotations

from ..config import Settings
from .base import AuthError, Backend, BackendError, BadQueryError, IssueNotFoundError, UpstreamError
from .mock import MockBackend
from .rest import YouTrackRestBackend


def create_backend(settings: Settings) -> Backend:
    if settings.backend == "rest":
        return YouTrackRestBackend(settings)
    return MockBackend(settings.mock_fixture, shift_to_now=settings.mock_shift_to_now)


__all__ = [
    "AuthError",
    "Backend",
    "BackendError",
    "BadQueryError",
    "IssueNotFoundError",
    "MockBackend",
    "UpstreamError",
    "YouTrackRestBackend",
    "create_backend",
]
