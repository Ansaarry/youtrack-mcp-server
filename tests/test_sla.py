from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from youtrack_mcp import sla
from youtrack_mcp.config import Settings
from youtrack_mcp.models import StateChange

PAUSED = Settings().is_paused_state
CREATED = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)
DUE = datetime(2026, 11, 10, 9, 0, tzinfo=UTC)


def utc(day: int, hour: int = 9, minute: int = 0, month: int = 11) -> datetime:
    return datetime(2026, month, day, hour, minute, tzinfo=UTC)


def change(at: datetime, frm: str | None, to: str | None) -> StateChange:
    return StateChange(at=at, from_state=frm, to_state=to)


def compute(history, *, as_of, due=DUE, resolved=None, state="In Progress", created=CREATED):
    return sla.compute_sla(
        due_at=due,
        created=created,
        resolved=resolved,
        current_state=state,
        history=history,
        as_of=as_of,
        is_paused=PAUSED,
    )


class TestBreachTime:
    def test_no_pauses_breach_is_due_date(self):
        comp = compute([change(utc(2), "Open", "In Progress")], as_of=utc(5))
        assert comp.breach_at == DUE
        assert comp.paused == timedelta()
        assert comp.status == "on_track"

    def test_pause_before_due_moves_breach_by_exact_minutes(self):
        history = [
            change(utc(2), "Open", "In Progress"),
            change(utc(3, 10, 15), "In Progress", "Pending live"),
            change(utc(4, 13, 52), "Pending live", "In Progress"),
        ]
        comp = compute(history, as_of=utc(5))
        paused = timedelta(days=1, hours=3, minutes=37)
        assert comp.paused == paused
        assert comp.breach_at == DUE + paused
        assert sla.minutes(comp.paused) == 1657

    def test_back_to_back_paused_states_both_count(self):
        history = [
            change(utc(2), "In Progress", "Pending live"),
            change(utc(3), "Pending live", "Blocked - external dependency"),
            change(utc(4), "Blocked - external dependency", "In Progress"),
        ]
        comp = compute(history, as_of=utc(5))
        assert comp.paused == timedelta(days=2)
        assert comp.breach_at == DUE + timedelta(days=2)

    def test_pause_straddling_due_date_counts_in_full(self):
        history = [
            change(utc(9), "In Progress", "Blocked - external dependency"),
            change(utc(12), "Blocked - external dependency", "In Progress"),
        ]
        comp = compute(history, as_of=utc(12, 10))
        assert comp.paused == timedelta(days=3)
        assert comp.breach_at == utc(13)
        assert comp.status == "on_track"

    def test_pause_that_starts_after_breach_is_ignored(self):
        history = [
            change(utc(11), "In Progress", "Pending live"),
            change(utc(12), "Pending live", "In Progress"),
        ]
        comp = compute(history, as_of=utc(13))
        assert comp.breach_at == DUE
        assert comp.paused == timedelta()
        assert comp.ignored_paused == timedelta(days=1)
        assert comp.status == "breached"

    def test_earlier_pause_extends_window_for_a_later_pause(self):
        # First pause pushes breach from the 10th to the 12th; a pause starting on the
        # 11th is then still before the breach, so it counts too.
        history = [
            change(utc(5), "In Progress", "Pending live"),
            change(utc(7), "Pending live", "In Progress"),
            change(utc(11), "In Progress", "Pending live"),
            change(utc(11, 12), "Pending live", "In Progress"),
        ]
        comp = compute(history, as_of=utc(20))
        assert comp.paused == timedelta(days=2, hours=3)
        assert comp.breach_at == utc(12, 12)
        assert comp.ignored_paused == timedelta()

    def test_pause_starting_exactly_at_breach_time_is_ignored(self):
        history = [change(DUE, "In Progress", "Pending live"), change(utc(11), "Pending live", "Open")]
        comp = compute(history, as_of=utc(12))
        assert comp.breach_at == DUE
        assert comp.ignored_paused == timedelta(days=1)


class TestOngoingPause:
    def test_currently_paused_breach_moves_with_as_of(self):
        history = [change(utc(8), "In Progress", "Pending live")]
        first = compute(history, as_of=utc(9), state="Pending live")
        later = compute(history, as_of=utc(15), state="Pending live")
        assert first.status == later.status == "paused"
        assert first.currently_paused
        assert first.breach_at == DUE + timedelta(days=1)
        assert later.breach_at == DUE + timedelta(days=7)
        assert later.breach_at > utc(15)

    def test_paused_after_breach_stays_breached(self):
        history = [change(utc(11), "In Progress", "Blocked - external dependency")]
        comp = compute(history, as_of=utc(14), state="Blocked - external dependency")
        assert comp.status == "breached"
        assert comp.currently_paused
        assert comp.ignored_paused == timedelta(days=3)

    def test_created_in_paused_state_without_history(self):
        comp = compute([], as_of=utc(3), state="Pending live")
        assert comp.paused == utc(3) - CREATED
        assert comp.status == "paused"

    def test_initial_state_comes_from_first_change(self):
        # Created already blocked; unblocked on the 2nd.
        history = [change(utc(2), "Blocked - external dependency", "In Progress")]
        comp = compute(history, as_of=utc(5))
        assert comp.paused == timedelta(days=1)


class TestResolutionAndAsOf:
    def test_resolved_before_breach_is_met(self):
        comp = compute([], as_of=utc(20), resolved=utc(9), state="Fixed")
        assert comp.status == "met"
        assert comp.evaluated_at == utc(9)

    def test_resolved_after_breach_is_breached(self):
        comp = compute([], as_of=utc(20), resolved=utc(11), state="Fixed")
        assert comp.status == "breached"
        assert comp.resolved

    def test_as_of_before_resolution_ignores_it(self):
        comp = compute([], as_of=utc(5), resolved=utc(11), state="Fixed")
        assert comp.status == "on_track"
        assert not comp.resolved

    def test_changes_after_as_of_are_ignored(self):
        history = [
            change(utc(3), "In Progress", "Pending live"),
            change(utc(6), "Pending live", "In Progress"),
        ]
        comp = compute(history, as_of=utc(4), state="In Progress")
        assert comp.status == "paused"
        assert comp.paused == timedelta(days=1)

    def test_no_due_date(self):
        comp = compute([], as_of=utc(5), due=None)
        assert comp.status == "no_due_date"
        assert comp.breach_at is None

    def test_naive_as_of_is_rejected(self):
        with pytest.raises(ValueError, match="timezone-aware"):
            compute([], as_of=datetime(2026, 11, 5))


class TestConfigurablePausedStates:
    def test_custom_paused_states_and_case_insensitivity(self):
        custom = Settings(paused_states=("Waiting for customer",))
        history = [
            change(utc(2), "Open", "waiting for CUSTOMER"),
            change(utc(3), "waiting for CUSTOMER", "Pending live"),
        ]
        comp = sla.compute_sla(
            due_at=DUE,
            created=CREATED,
            resolved=None,
            current_state="Pending live",
            history=history,
            as_of=utc(5),
            is_paused=custom.is_paused_state,
        )
        # Only the custom state pauses; "Pending live" is not paused under this policy.
        assert comp.paused == timedelta(days=1)
        assert comp.status == "on_track"


class TestTimeZones:
    def test_dst_change_does_not_add_or_lose_minutes(self):
        ny = ZoneInfo("America/New_York")
        # US clocks spring forward at 02:00 on 8 March 2026: noon to noon is 23 real hours.
        start = datetime(2026, 3, 7, 12, 0, tzinfo=ny)
        end = datetime(2026, 3, 8, 12, 0, tzinfo=ny)
        due = datetime(2026, 3, 9, 12, 0, tzinfo=ny)
        comp = sla.compute_sla(
            due_at=due,
            created=datetime(2026, 3, 1, tzinfo=ny),
            resolved=None,
            current_state="In Progress",
            history=[
                change(start, "In Progress", "Pending live"),
                change(end, "Pending live", "In Progress"),
            ],
            as_of=datetime(2026, 3, 9, 0, 0, tzinfo=ny),
            is_paused=PAUSED,
        )
        assert sla.minutes(comp.paused) == 23 * 60
        assert comp.breach_at == due + timedelta(hours=23)

    def test_local_calendar_day_depends_on_zone(self):
        breach = datetime(2026, 11, 28, 22, 30, tzinfo=UTC)  # 01:30 on the 29th in Riyadh
        as_of = datetime(2026, 11, 29, 7, 0, tzinfo=UTC)
        assert sla.days_overdue(breach, as_of, UTC) == 1
        assert sla.days_overdue(breach, as_of, ZoneInfo("Asia/Riyadh")) == 0

    def test_parse_as_of_date_means_local_midnight(self):
        riyadh = ZoneInfo("Asia/Riyadh")
        assert sla.parse_as_of("2026-11-29", riyadh) == datetime(2026, 11, 28, 21, 0, tzinfo=UTC)

    def test_parse_as_of_naive_datetime_uses_zone(self):
        riyadh = ZoneInfo("Asia/Riyadh")
        assert sla.parse_as_of("2026-11-29T10:00", riyadh) == datetime(2026, 11, 29, 7, 0, tzinfo=UTC)

    def test_parse_as_of_respects_explicit_offset(self):
        riyadh = ZoneInfo("Asia/Riyadh")
        assert sla.parse_as_of("2026-11-29T10:00Z", riyadh) == datetime(2026, 11, 29, 10, 0, tzinfo=UTC)

    def test_parse_as_of_defaults_to_now(self):
        now = datetime(2026, 1, 2, 3, 4, tzinfo=UTC)
        assert sla.parse_as_of(None, UTC, now) == now
        assert sla.parse_as_of("  ", UTC, now) == now

    def test_parse_as_of_rejects_garbage(self):
        with pytest.raises(ValueError, match="isoformat"):
            sla.parse_as_of("next tuesday", UTC)

    def test_format_local(self):
        text = sla.format_local(datetime(2026, 11, 29, 13, 0, tzinfo=UTC), ZoneInfo("Asia/Riyadh"))
        assert text == "2026-11-29 16:00 Asia/Riyadh (UTC+03:00)"


@pytest.mark.parametrize(
    ("days", "band"),
    [(1, "days_1_7"), (7, "days_1_7"), (8, "days_8_30"), (30, "days_8_30"), (31, "days_31_plus")],
)
def test_overdue_band_boundaries(days, band):
    assert sla.overdue_band(days) == band


def test_overdue_band_rejects_zero():
    with pytest.raises(ValueError, match="at least one"):
        sla.overdue_band(0)


def test_human_duration():
    assert sla.human_duration(timedelta(minutes=45)) == "45m"
    assert sla.human_duration(timedelta(days=4, hours=21)) == "4d 21h"
    assert sla.human_duration(timedelta()) == "0m"


def test_explain_mentions_ignored_minutes():
    history = [change(utc(11), "In Progress", "Pending live"), change(utc(12), "Pending live", "Open")]
    comp = compute(history, as_of=utc(13))
    text = sla.explain(comp, UTC)
    assert "1440 paused minutes started after the breach" in text
    assert "past the breach time" in text
