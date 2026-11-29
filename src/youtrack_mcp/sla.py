"""SLA breach maths. Pure functions, no I/O, so they are easy to test.

The rule this module implements:

    breach_at = due_at + paused time

An issue is paused while its State is one of the configured paused states (for example
"Pending live" or "Blocked - external dependency"). The clock stops for the length of
each pause, so the breach time moves back by exactly that much.

One refinement: a pause that *starts* after the (already extended) breach time does
not count. Once an issue has breached, moving it to a paused state must not un-breach
it. Those minutes are reported separately as ``ignored_paused_minutes``.

All arithmetic is done on aware UTC datetimes, so daylight-saving changes in the
reporting zone never add or lose minutes. Local time is used only to decide calendar
days ("due today", "8 days overdue").
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo

from .models import SlaState, StateChange


@dataclass(frozen=True)
class PauseWindow:
    start: datetime
    end: datetime | None  # None: still paused at as_of


@dataclass(frozen=True)
class SlaComputation:
    status: SlaState
    due_at: datetime | None
    breach_at: datetime | None
    paused: timedelta
    ignored_paused: timedelta
    currently_paused: bool
    evaluated_at: datetime
    resolved: bool = False


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("datetimes passed to the SLA maths must be timezone-aware")
    return value.astimezone(UTC)


def ensure_aware(value: datetime, tz: tzinfo) -> datetime:
    """Treat naive datetimes as local time in ``tz``; leave aware ones alone."""
    return value.replace(tzinfo=tz) if value.tzinfo is None else value


def parse_as_of(value: str | None, tz: tzinfo, now: datetime | None = None) -> datetime:
    """Parse an ``as_of`` argument.

    Accepts ``None`` (now), an ISO date (start of that day in ``tz``) or an ISO datetime
    (naive values are read as ``tz`` local time). Returns an aware UTC datetime.
    """
    if value is None or not value.strip():
        return (now or datetime.now(UTC)).astimezone(UTC)
    text = value.strip()
    if len(text) == 10:
        day = date.fromisoformat(text)
        return datetime.combine(day, time.min, tzinfo=tz).astimezone(UTC)
    parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return ensure_aware(parsed, tz).astimezone(UTC)


def pause_windows(
    history: Sequence[StateChange],
    *,
    created: datetime,
    current_state: str | None,
    as_of: datetime,
    is_paused: Callable[[str | None], bool],
) -> list[PauseWindow]:
    """Turn a State change history into the list of paused intervals up to ``as_of``.

    The state at creation is the ``from_state`` of the first recorded change, or the
    current state when there is no history. Changes after ``as_of`` are ignored, so the
    result describes the issue as it looked at that moment.
    """
    changes = sorted((c for c in history if c.at <= as_of), key=lambda c: c.at)
    if history:
        first = min(history, key=lambda c: c.at)
        state = first.from_state
    else:
        state = current_state

    windows: list[PauseWindow] = []
    seg_start = created
    for change in changes:
        if is_paused(state) and change.at > seg_start:
            windows.append(PauseWindow(seg_start, change.at))
        seg_start = max(seg_start, change.at)
        state = change.to_state
    if is_paused(state) and as_of > seg_start:
        windows.append(PauseWindow(seg_start, None))
    return windows


def compute_sla(
    *,
    due_at: datetime | None,
    created: datetime,
    resolved: datetime | None,
    current_state: str | None,
    history: Sequence[StateChange],
    as_of: datetime,
    is_paused: Callable[[str | None], bool],
) -> SlaComputation:
    """Work out the breach time and SLA status of one issue at ``as_of``."""
    if as_of.tzinfo is None:
        raise ValueError("as_of must be timezone-aware")
    # Python subtracts two datetimes that share a tzinfo using wall-clock time, which
    # is wrong across a DST change. Converting everything to UTC first avoids that.
    as_of = _utc(as_of)
    created = _utc(created)
    due_at = _utc(due_at) if due_at is not None else None
    resolved = _utc(resolved) if resolved is not None else None
    history = [StateChange(at=_utc(c.at), from_state=c.from_state, to_state=c.to_state) for c in history]
    is_resolved = resolved is not None and resolved <= as_of
    evaluated_at = resolved if is_resolved and resolved is not None else as_of

    windows = pause_windows(
        history, created=created, current_state=current_state, as_of=evaluated_at, is_paused=is_paused
    )
    currently_paused = bool(windows) and windows[-1].end is None and not is_resolved

    if due_at is None:
        total = sum(((w.end or evaluated_at) - w.start for w in windows), timedelta())
        return SlaComputation(
            "no_due_date", None, None, total, timedelta(), currently_paused, evaluated_at, is_resolved
        )

    deadline = due_at
    counted = timedelta()
    ignored = timedelta()
    for window in windows:
        length = (window.end or evaluated_at) - window.start
        if window.start < deadline:
            counted += length
            deadline += length
        else:
            ignored += length

    status: SlaState
    if is_resolved:
        status = "met" if evaluated_at <= deadline else "breached"
    elif evaluated_at > deadline:
        status = "breached"
    elif currently_paused:
        status = "paused"
    else:
        status = "on_track"
    return SlaComputation(
        status, due_at, deadline, counted, ignored, currently_paused, evaluated_at, is_resolved
    )


def minutes(delta: timedelta) -> float:
    return round(delta.total_seconds() / 60, 2)


def local_date(value: datetime, tz: tzinfo) -> date:
    return value.astimezone(tz).date()


def days_overdue(breach_at: datetime, as_of: datetime, tz: tzinfo) -> int:
    """Whole calendar days from the breach date to the as_of date, in local time."""
    return (local_date(as_of, tz) - local_date(breach_at, tz)).days


def overdue_band(days: int) -> str:
    """Band an overdue age in days: 1-7, 8-30 or 31+."""
    if days < 1:
        raise ValueError("an overdue issue is at least one calendar day late")
    if days <= 7:
        return "days_1_7"
    if days <= 30:
        return "days_8_30"
    return "days_31_plus"


def format_local(value: datetime, tz: tzinfo) -> str:
    """For example ``2026-11-29 16:00 Asia/Riyadh (UTC+03:00)``."""
    local = value.astimezone(tz)
    offset = local.strftime("%z")
    name = getattr(tz, "key", None) or local.tzname() or "local"
    return f"{local:%Y-%m-%d %H:%M} {name} (UTC{offset[:3]}:{offset[3:]})"


def human_duration(delta: timedelta) -> str:
    """Compact duration such as ``4d 21h`` or ``45m``."""
    total = int(abs(delta.total_seconds()) // 60)
    days, rem = divmod(total, 1440)
    hours, mins = divmod(rem, 60)
    parts = [f"{days}d" if days else "", f"{hours}h" if hours else "", f"{mins}m" if mins else ""]
    return " ".join(p for p in parts if p) or "0m"


def explain(comp: SlaComputation, tz: tzinfo) -> str:
    """One or two plain sentences describing the result, for the model to quote."""
    if comp.status == "no_due_date" or comp.due_at is None or comp.breach_at is None:
        return "No due date is set, so there is no SLA clock."
    paused = minutes(comp.paused)
    paused_text = f"{paused:g} paused minutes"
    if comp.paused >= timedelta(hours=1):
        paused_text += f" ({human_duration(comp.paused)})"
    parts = [
        f"Due {format_local(comp.due_at, tz)} plus {paused_text} gives a breach time of "
        f"{format_local(comp.breach_at, tz)}."
    ]
    if comp.ignored_paused:
        parts.append(
            f"{minutes(comp.ignored_paused):g} paused minutes started after the breach and do not count."
        )
    if comp.status == "paused":
        parts.append("The issue is paused now, so the breach time keeps moving until it is resumed.")
    elif comp.status == "breached":
        late = human_duration(comp.evaluated_at - comp.breach_at)
        verb = "It was resolved" if comp.resolved else "It is"
        parts.append(f"{verb} {late} past the breach time.")
    elif comp.status == "met":
        parts.append("It was resolved before the breach time.")
    return " ".join(parts)
