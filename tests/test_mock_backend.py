from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from youtrack_mcp.backends import IssueNotFoundError, MockBackend

from .conftest import REFERENCE

pytestmark = pytest.mark.anyio


async def ids(backend: MockBackend, query: str, limit: int = 100) -> set[str]:
    return {i.id for i in await backend.search(query, limit)}


async def test_fixture_has_25_issues_in_two_projects(mock_backend):
    everything = await mock_backend.search("", 100)
    assert len(everything) == 25
    assert {i.project for i in everything} == {"SHOP", "PAY"}


async def test_shift_to_now_moves_reference_to_today():
    now = datetime(2027, 3, 15, 14, 30, tzinfo=UTC)
    shifted = MockBackend(shift_to_now=True, now=now)
    plain = MockBackend(shift_to_now=False)
    a = await shifted.get_issue("SHOP-101")
    b = await plain.get_issue("SHOP-101")
    assert shifted.shift == timedelta(days=(now - REFERENCE).days)
    assert a.due - b.due == shifted.shift
    assert a.due.time() == b.due.time()  # whole-day shift keeps the time of day
    history_a = await shifted.get_state_history("SHOP-101")
    history_b = await plain.get_state_history("SHOP-101")
    assert history_a[0].at - history_b[0].at == shifted.shift


async def test_project_and_unresolved(mock_backend):
    found = await ids(mock_backend, "project: PAY #Unresolved")
    assert found == {"PAY-201", "PAY-202"}


async def test_braced_state_value(mock_backend):
    assert await ids(mock_backend, "State: {Pending live}") == {"SHOP-102", "SHOP-111"}


async def test_multiple_values_are_ored(mock_backend):
    found = await ids(mock_backend, "project: SHOP State: {Pending live}, {Blocked - external dependency}")
    assert found == {"SHOP-102", "SHOP-110", "SHOP-111"}


async def test_unassigned_and_custom_field(mock_backend):
    assert "SHOP-106" in await ids(mock_backend, "Assignee: Unassigned")
    assert await ids(mock_backend, "Subsystem: Checkout #Unresolved") == {
        "SHOP-101",
        "SHOP-111",
        "SHOP-112",
        "SHOP-119",
    }


async def test_has_due_date_and_resolved(mock_backend):
    resolved = await ids(mock_backend, "#Resolved")
    assert resolved == {"SHOP-113", "SHOP-114", "SHOP-121", "PAY-203"}
    no_due = await ids(mock_backend, "project: SHOP #Unresolved") - await ids(
        mock_backend, "project: SHOP #Unresolved has: {Due Date}"
    )
    assert no_due == {"SHOP-115", "SHOP-116"}


async def test_free_text_and_hashtag_value(mock_backend):
    assert await ids(mock_backend, "gift card") == {"SHOP-101", "SHOP-112"}
    assert await ids(mock_backend, "#Critical #Unresolved project: PAY") == {"PAY-202"}


async def test_results_sorted_by_update_and_limited(mock_backend):
    results = await mock_backend.search("project: SHOP", 3)
    assert len(results) == 3
    stamps = [i.updated for i in results]
    assert stamps == sorted(stamps, reverse=True)


async def test_get_issue_is_case_insensitive_and_missing_raises(mock_backend):
    issue = await mock_backend.get_issue(" shop-101 ")
    assert issue.id == "SHOP-101"
    assert len(issue.comments) == 3
    assert issue.url == "https://youtrack.example.com/issue/SHOP-101"
    with pytest.raises(IssueNotFoundError):
        await mock_backend.get_issue("SHOP-999")


async def test_open_issues_with_due_date(mock_backend):
    issues = await mock_backend.open_issues_with_due_date("pay")
    assert {i.id for i in issues} == {"PAY-201", "PAY-202"}


async def test_add_comment_is_kept_in_memory(mock_backend):
    comment = await mock_backend.add_comment("SHOP-103", "Looking into it")
    issue = await mock_backend.get_issue("SHOP-103")
    assert issue.comments[-1].id == comment.id
    assert issue.comments[-1].text == "Looking into it"
