"""REST client tests against a fake YouTrack built on httpx.MockTransport."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime

import httpx
import pytest

from youtrack_mcp.backends import (
    AuthError,
    BadQueryError,
    IssueNotFoundError,
    UpstreamError,
    YouTrackRestBackend,
)
from youtrack_mcp.backends.rest import ACTIVITY_FIELDS, COMMENT_FIELDS, ISSUE_FIELDS
from youtrack_mcp.config import Settings

pytestmark = pytest.mark.anyio

DUE_MS = 1764421200000  # 2025-11-29T13:00:00Z


def ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def raw_issue(n: int = 1, **overrides) -> dict:
    issue = {
        "id": f"2-{n}",
        "idReadable": f"SHOP-{n}",
        "summary": f"Issue {n}",
        "description": "Body",
        "created": ms(datetime(2025, 11, 20, 8, tzinfo=UTC)),
        "updated": ms(datetime(2025, 11, 28, 8, tzinfo=UTC)),
        "resolved": None,
        "project": {"shortName": "SHOP", "name": "Storefront"},
        "reporter": {"login": "support.bot", "fullName": "Support Bot"},
        "customFields": [
            {"$type": "StateIssueCustomField", "name": "State", "value": {"name": "In Progress"}},
            {"$type": "SingleEnumIssueCustomField", "name": "Priority", "value": {"name": "Major"}},
            {"$type": "SingleUserIssueCustomField", "name": "Assignee", "value": {"login": "a.khan"}},
            {"$type": "DateIssueCustomField", "name": "Due Date", "value": DUE_MS},
            {
                "$type": "MultiEnumIssueCustomField",
                "name": "Subsystem",
                "value": [{"name": "A"}, {"name": "B"}],
            },
            {"$type": "PeriodIssueCustomField", "name": "Estimation", "value": {"minutes": 90}},
            {"$type": "SimpleIssueCustomField", "name": "Customer", "value": None},
        ],
    }
    issue.update(overrides)
    return issue


class FakeYouTrack:
    """Routes requests to handlers and records every request it sees."""

    def __init__(self, handler: Callable[[httpx.Request], httpx.Response]) -> None:
        self.handler = handler
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.handler(request)


def make_backend(handler, **settings_overrides) -> tuple[YouTrackRestBackend, FakeYouTrack]:
    fake = FakeYouTrack(handler)
    settings = Settings(
        backend="rest",
        base_url="https://acme.youtrack.cloud",
        token="perm:test-token",
        timeout_seconds=2,
        **settings_overrides,
    )
    return YouTrackRestBackend(settings, transport=httpx.MockTransport(fake)), fake


async def test_search_sends_query_fields_auth_and_maps_issue():
    def handler(request):
        return httpx.Response(200, json=[raw_issue(1)])

    backend, fake = make_backend(handler)
    issues = await backend.search("project: SHOP #Unresolved", 10)
    request = fake.requests[0]
    assert request.url.path == "/api/issues"
    assert request.url.params["query"] == "project: SHOP #Unresolved"
    assert request.url.params["fields"] == ISSUE_FIELDS
    assert request.url.params["$top"] == "10"
    assert request.url.params["$skip"] == "0"
    assert request.headers["Authorization"] == "Bearer perm:test-token"
    assert request.headers["Accept"] == "application/json"

    issue = issues[0]
    assert issue.id == "SHOP-1"
    assert issue.state == "In Progress"
    assert issue.priority == "Major"
    assert issue.assignee == "a.khan"
    assert issue.due == datetime(2025, 11, 29, 13, tzinfo=UTC)
    assert issue.custom_fields == {"Subsystem": "A, B", "Estimation": "90m", "Customer": None}
    assert issue.url == "https://acme.youtrack.cloud/issue/SHOP-1"
    await backend.aclose()


async def test_search_paginates_until_short_page():
    pages = {0: [raw_issue(i) for i in range(100)], 100: [raw_issue(i) for i in range(100, 130)]}

    def handler(request):
        return httpx.Response(200, json=pages[int(request.url.params["$skip"])])

    backend, fake = make_backend(handler)
    issues = await backend.search("", 250)
    assert len(issues) == 130
    assert [r.url.params["$skip"] for r in fake.requests] == ["0", "100"]
    assert [r.url.params["$top"] for r in fake.requests] == ["100", "100"]


async def test_search_stops_at_limit():
    def handler(request):
        top = int(request.url.params["$top"])
        return httpx.Response(200, json=[raw_issue(i) for i in range(top)])

    backend, fake = make_backend(handler)
    issues = await backend.search("", 150)
    assert len(issues) == 150
    assert [r.url.params["$top"] for r in fake.requests] == ["100", "50"]


async def test_get_issue_fetches_comments_sorted():
    def handler(request):
        if request.url.path == "/api/issues/SHOP-1":
            return httpx.Response(200, json=raw_issue(1))
        assert request.url.path == "/api/issues/SHOP-1/comments"
        assert request.url.params["fields"] == COMMENT_FIELDS
        return httpx.Response(
            200,
            json=[
                {"id": "c2", "text": "second", "created": 2000, "author": {"login": "b"}},
                {"id": "c1", "text": "first", "created": 1000, "author": {"fullName": "A Person"}},
            ],
        )

    backend, _ = make_backend(handler)
    issue = await backend.get_issue("SHOP-1")
    assert [c.text for c in issue.comments] == ["first", "second"]
    assert issue.comments[0].author == "A Person"


async def test_issue_id_is_url_encoded():
    def handler(request):
        return httpx.Response(404, json={"error": "Not Found"})

    backend, fake = make_backend(handler)
    with pytest.raises(IssueNotFoundError):
        await backend.get_issue("SHOP-1/../admin")
    assert fake.requests[0].url.raw_path.startswith(b"/api/issues/SHOP-1%2F..%2Fadmin")


async def test_state_history_filters_state_field():
    def handler(request):
        assert request.url.path == "/api/issues/SHOP-1/activities"
        assert request.url.params["categories"] == "CustomFieldCategory"
        assert request.url.params["fields"] == ACTIVITY_FIELDS
        return httpx.Response(
            200,
            json=[
                {
                    "timestamp": 3000,
                    "field": {"name": "State"},
                    "removed": [{"name": "Pending live"}],
                    "added": [{"name": "In Progress"}],
                },
                {
                    "timestamp": 1000,
                    "field": {"name": "Priority"},
                    "removed": [{"name": "Minor"}],
                    "added": [{"name": "Major"}],
                },
                {
                    "timestamp": 2000,
                    "field": {"name": "State"},
                    "removed": [{"name": "In Progress"}],
                    "added": [{"name": "Pending live"}],
                },
            ],
        )

    backend, _ = make_backend(handler)
    history = await backend.get_state_history("SHOP-1")
    assert [(h.from_state, h.to_state) for h in history] == [
        ("In Progress", "Pending live"),
        ("Pending live", "In Progress"),
    ]
    assert history[0].at == datetime.fromtimestamp(2, UTC)


async def test_custom_state_and_due_field_names():
    raw = raw_issue(1)
    raw["customFields"] = [
        {"name": "Stage", "value": {"name": "Waiting"}},
        {"name": "SLA deadline", "value": DUE_MS},
    ]
    backend, _ = make_backend(
        lambda r: httpx.Response(200, json=[raw]), state_field="Stage", due_field="SLA deadline"
    )
    issue = (await backend.search("", 1))[0]
    assert issue.state == "Waiting"
    assert issue.due is not None


async def test_open_issues_query_uses_due_field():
    backend, fake = make_backend(lambda r: httpx.Response(200, json=[]))
    await backend.open_issues_with_due_date("SHOP")
    assert fake.requests[0].url.params["query"] == "project: {SHOP} #Unresolved has: {Due Date}"


@pytest.mark.parametrize(
    ("status", "body", "error", "message"),
    [
        (401, {"error": "Unauthorized"}, AuthError, "rejected the token"),
        (403, {"error_description": "No permission"}, AuthError, "No permission"),
        (
            400,
            {"error": "bad_request", "error_description": "Unknown field: Foo"},
            BadQueryError,
            "Unknown field",
        ),
        (429, {}, UpstreamError, "rate limiting"),
        (500, {"error": "boom"}, UpstreamError, "HTTP 500"),
    ],
)
async def test_error_mapping(status, body, error, message):
    backend, _ = make_backend(lambda r: httpx.Response(status, json=body))
    with pytest.raises(error, match=message):
        await backend.search("Foo: bar", 5)


async def test_get_retries_once_on_503():
    responses = iter([httpx.Response(503, text="busy"), httpx.Response(200, json=[raw_issue(1)])])
    backend, fake = make_backend(lambda r: next(responses))
    issues = await backend.search("", 1)
    assert len(issues) == 1
    assert len(fake.requests) == 2


async def test_timeout_maps_to_upstream_error():
    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    backend, fake = make_backend(handler)
    with pytest.raises(UpstreamError, match="did not answer within 2s"):
        await backend.search("", 1)
    assert len(fake.requests) == 2  # one retry for reads


async def test_connection_error_maps_to_upstream_error():
    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    backend, _ = make_backend(handler)
    with pytest.raises(UpstreamError, match="Could not reach"):
        await backend.search("", 1)


async def test_add_comment_posts_json_and_is_not_retried():
    def handler(request):
        if request.method == "POST":
            assert request.url.path == "/api/issues/SHOP-1/comments"
            assert json.loads(request.content) == {"text": "Deployed to production."}
            return httpx.Response(
                200,
                json={
                    "id": "4-17",
                    "text": "Deployed to production.",
                    "created": 5000,
                    "author": {"login": "bot"},
                },
            )
        raise AssertionError("unexpected request")

    backend, _ = make_backend(handler)
    comment = await backend.add_comment("SHOP-1", "Deployed to production.")
    assert comment.id == "4-17"

    backend, fake = make_backend(lambda r: httpx.Response(503, text="busy"))
    with pytest.raises(UpstreamError):
        await backend.add_comment("SHOP-1", "hello")
    assert len(fake.requests) == 1


async def test_base_url_with_api_suffix_is_normalised():
    backend, fake = make_backend(lambda r: httpx.Response(200, json=[]))
    backend2 = YouTrackRestBackend(
        Settings(backend="rest", base_url="https://yt.example.com/youtrack/api", token="t"),
        transport=httpx.MockTransport(fake),
    )
    await backend2.search("", 1)
    assert str(fake.requests[0].url).startswith("https://yt.example.com/youtrack/api/issues?")
    assert backend2.base_url == "https://yt.example.com/youtrack"
    await backend.aclose()
    await backend2.aclose()
