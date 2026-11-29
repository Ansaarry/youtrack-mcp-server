"""Runtime configuration, read from environment variables."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, field_validator

DEFAULT_PAUSED_STATES = ("Pending live", "Blocked - external dependency")

_TRUE = {"1", "true", "yes", "on"}


class ConfigError(ValueError):
    """Raised when the environment describes an unusable configuration."""


class Settings(BaseModel):
    """Everything the server needs to know, in one validated object."""

    backend: Literal["mock", "rest"] = "mock"
    base_url: str | None = None
    token: str | None = Field(default=None, repr=False)
    allow_write: bool = False
    paused_states: tuple[str, ...] = DEFAULT_PAUSED_STATES
    timezone: str = "UTC"
    state_field: str = "State"
    due_field: str = "Due Date"
    timeout_seconds: float = 15.0
    mock_fixture: str | None = None
    mock_shift_to_now: bool = True

    @field_validator("timezone")
    @classmethod
    def _valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown time zone {value!r}") from exc
        return value

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def is_paused_state(self, state: str | None) -> bool:
        if state is None:
            return False
        wanted = state.strip().casefold()
        return any(wanted == s.casefold() for s in self.paused_states)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        """Build settings from ``env`` (defaults to ``os.environ``).

        The REST backend is chosen when both ``YOUTRACK_URL`` and ``YOUTRACK_TOKEN`` are
        set; otherwise the bundled mock data is used. ``YOUTRACK_BACKEND`` forces a choice.
        """
        env = os.environ if env is None else env

        def get(name: str) -> str | None:
            value = env.get(name)
            return value.strip() if value and value.strip() else None

        base_url = get("YOUTRACK_URL")
        token = get("YOUTRACK_TOKEN")
        backend = (get("YOUTRACK_BACKEND") or ("rest" if base_url and token else "mock")).lower()
        if backend not in ("mock", "rest"):
            raise ConfigError(f"YOUTRACK_BACKEND must be 'mock' or 'rest', got {backend!r}")
        if backend == "rest" and not (base_url and token):
            raise ConfigError("the REST backend needs both YOUTRACK_URL and YOUTRACK_TOKEN")

        kwargs: dict[str, object] = {
            "backend": backend,
            "base_url": base_url.rstrip("/") if base_url else None,
            "token": token,
            "allow_write": (get("YOUTRACK_ALLOW_WRITE") or "").lower() in _TRUE,
        }
        if paused := get("YOUTRACK_PAUSED_STATES"):
            kwargs["paused_states"] = tuple(s.strip() for s in paused.split(",") if s.strip())
        optional = {
            "timezone": "YOUTRACK_TIMEZONE",
            "state_field": "YOUTRACK_STATE_FIELD",
            "due_field": "YOUTRACK_DUE_FIELD",
            "timeout_seconds": "YOUTRACK_TIMEOUT",
            "mock_fixture": "YOUTRACK_MOCK_FIXTURE",
        }
        for key, name in optional.items():
            if (value := get(name)) is not None:
                kwargs[key] = value
        if (shift := get("YOUTRACK_MOCK_SHIFT_TO_NOW")) is not None:
            kwargs["mock_shift_to_now"] = shift.lower() in _TRUE
        try:
            return cls.model_validate(kwargs)
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc
