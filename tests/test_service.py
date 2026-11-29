from __future__ import annotations

from datetime import UTC, datetime

import pytest

from youtrack_mcp.config import Settings
from youtrack_mcp.service import WRITE_DISABLED_REASON, OpsService

pytestmark = pytest.mark.anyio

AS_OF = "2026-11-29T10:00:00+03:00"  # the fixture's reference time


def flat(report) -> dict[str, list[str]]:
    return {
        "today": [i.issue_id for i in report.due_today],
        "1-7": [i.issue_id for i in report.overdue.days_1_7],
        "8-30": [i.issue_id for i in report.overdue.days_8_30],
        "31+": [i.issue_id for i in report.overdue.days_31_plus],
    }


async def test_due_and_overdue_bands(mock_backend, settings):
    report = await OpsService(mock_backend, settings).list_due_and_overdue("SHOP", AS_OF)
    assert flat(report) == {
        "today": ["SHOP-103", "SHOP-119", "SHOP-101"],
        "1-7": ["SHOP-105", "SHOP-104", "SHOP-120"],
        "8-30": ["SHOP-122", "SHOP-107", "SHOP-106", "SHOP-111"],
        "31+": ["SHOP-109", "SHOP-108"],
    }
    assert report.today == "2026-11-29"
    today = {i.issue_id: i for i in report.due_today}
    assert today["SHOP-103"].breached is True
    assert today["SHOP-119"].breached is False
    assert today["SHOP-119"].paused_minutes == 1440
    # Paused issues whose breach time moved past today are not listed.
    listed = {i for ids in flat(report).values() for i in ids}
    assert {"SHOP-102", "SHOP-110", "SHOP-112"}.isdisjoint(listed)
    assert report.counts["overdue_8_30d"] == 4


async def test_paused_minutes_move_issue_out_of_overdue(mock_backend, settings):
    # SHOP-112's raw due date was yesterday, but 2 days in Pending live push it to tomorrow.
    status = await OpsService(mock_backend, settings).sla_status("SHOP-112", AS_OF)
    assert status.status == "on_track"
    assert status.due_at == datetime(2026, 11, 28, 7, tzinfo=UTC)
    assert status.breach_at == datetime(2026, 11, 30, 7, tzinfo=UTC)
    assert status.paused_minutes == 2880
    assert status.minutes_remaining == 24 * 60


async def test_reporting_time_zone_changes_due_today(mock_backend):
    # PAY-201 breaches at 22:30 UTC: still "today" in UTC, already tomorrow in Riyadh.
    as_of = "2026-11-29T07:00:00Z"
    utc_report = await OpsService(mock_backend, Settings(timezone="UTC")).list_due_and_overdue("PAY", as_of)
    riyadh = await OpsService(mock_backend, Settings(timezone="Asia/Riyadh")).list_due_and_overdue(
        "PAY", as_of
    )
    assert [i.issue_id for i in utc_report.due_today] == ["PAY-201"]
    assert riyadh.due_today == []


async def test_sla_status_resolved_late(mock_backend, settings):
    status = await OpsService(mock_backend, settings).sla_status("SHOP-114", AS_OF)
    assert status.status == "breached"
    assert status.minutes_remaining is None
    assert "resolved 1d 3h past" in status.explanation


async def test_get_issue_trims_description_and_comments(mock_backend, settings):
    issue = await mock_backend.get_issue("SHOP-119")
    issue.description = "x" * 10_000
    detail = await OpsService(mock_backend, settings).get_issue("SHOP-119", max_comments=2)
    assert detail.description_truncated
    assert len(detail.description) < 4100
    assert [c.text[:6] for c in detail.comments] == ["Need c", "Provid"]
    assert detail.comments_omitted == 2


async def test_search_limit_is_clamped(mock_backend, settings):
    result = await OpsService(mock_backend, settings).search_issues("", limit=1000)
    assert result.limit == 100
    assert result.count == 25


class SpyBackend:
    """Wraps the mock and records whether a write reached it."""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.name = "spy"
        self.writes: list[tuple[str, str]] = []

    async def add_comment(self, issue_id, text):
        self.writes.append((issue_id, text))
        return await self.inner.add_comment(issue_id, text)

    def __getattr__(self, item):
        return getattr(self.inner, item)


async def test_write_guard_blocks_by_default(mock_backend):
    spy = SpyBackend(mock_backend)
    result = await OpsService(spy, Settings()).add_comment("SHOP-101", "hello")
    assert result.posted is False
    assert result.reason == WRITE_DISABLED_REASON
    assert spy.writes == []


async def test_write_guard_allows_when_enabled(mock_backend):
    spy = SpyBackend(mock_backend)
    service = OpsService(spy, Settings(allow_write=True))
    result = await service.add_comment("SHOP-101", "  Fix deployed.  ")
    assert result.posted is True
    assert spy.writes == [("SHOP-101", "Fix deployed.")]


async def test_write_guard_rejects_empty_text(mock_backend):
    spy = SpyBackend(mock_backend)
    result = await OpsService(spy, Settings(allow_write=True)).add_comment("SHOP-101", "   ")
    assert result.posted is False
    assert spy.writes == []


async def test_policy_reflects_settings(mock_backend):
    policy = OpsService(
        mock_backend, Settings(paused_states=("On hold",), timezone="Europe/Berlin")
    ).sla_policy()
    assert policy["paused_states"] == ["On hold"]
    assert policy["timezone"] == "Europe/Berlin"
    assert policy["write_enabled"] is False
