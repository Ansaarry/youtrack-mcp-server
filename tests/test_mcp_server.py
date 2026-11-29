"""End-to-end tests through a real MCP client, in-process and over stdio."""

from __future__ import annotations

import json
import os
import sys

import pytest
from mcp import Client, StdioServerParameters

from youtrack_mcp.config import Settings
from youtrack_mcp.server import build_server

pytestmark = pytest.mark.anyio

EXPECTED_TOOLS = {"search_issues", "get_issue", "sla_status", "list_due_and_overdue", "add_comment"}


@pytest.fixture
def server(mock_backend, settings):
    return build_server(settings, mock_backend)


async def test_lists_tools_with_descriptions_and_annotations(server):
    async with Client(server) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    assert set(tools) == EXPECTED_TOOLS
    for name, tool in tools.items():
        assert tool.description, name
        assert tool.output_schema, name
    assert tools["sla_status"].annotations.read_only_hint is True
    assert tools["add_comment"].annotations.read_only_hint is False
    query = tools["search_issues"].input_schema["properties"]["query"]
    assert "YouTrack search query" in query["description"]


async def test_call_sla_status(server):
    async with Client(server) as client:
        result = await client.call_tool("sla_status", {"issue_id": "SHOP-105", "as_of": "2026-11-29T10:00"})
    assert not result.is_error
    data = result.structured_content
    assert data["status"] == "breached"
    assert data["paused_minutes"] == 1440
    assert data["breach_at_local"] == "2026-11-24 13:00 Asia/Riyadh (UTC+03:00)"


async def test_unknown_issue_is_a_tool_error(server):
    async with Client(server) as client:
        result = await client.call_tool("get_issue", {"issue_id": "SHOP-999"})
    assert result.is_error
    assert "SHOP-999 was not found" in result.content[0].text


async def test_bad_as_of_is_a_tool_error(server):
    async with Client(server) as client:
        result = await client.call_tool("sla_status", {"issue_id": "SHOP-101", "as_of": "soon"})
    assert result.is_error
    assert "Invalid argument" in result.content[0].text


async def test_add_comment_refused_when_read_only(server):
    async with Client(server) as client:
        result = await client.call_tool("add_comment", {"issue_id": "SHOP-101", "text": "hi"})
    assert not result.is_error
    assert result.structured_content["posted"] is False
    assert "YOUTRACK_ALLOW_WRITE" in result.structured_content["reason"]


async def test_resource_and_prompt(server):
    async with Client(server) as client:
        resources = (await client.list_resources()).resources
        assert [str(r.uri) for r in resources] == ["youtrack://sla-policy"]
        policy = json.loads((await client.read_resource("youtrack://sla-policy")).contents[0].text)
        assert policy["paused_states"] == ["Pending live", "Blocked - external dependency"]

        prompts = (await client.list_prompts()).prompts
        assert [p.name for p in prompts] == ["weekly_ops_review"]
        prompt = await client.get_prompt("weekly_ops_review", {"project": "SHOP"})
        assert "list_due_and_overdue with project=SHOP" in prompt.messages[0].content.text


async def test_server_boots_over_stdio_in_mock_mode():
    env = {k: v for k, v in os.environ.items() if not k.startswith("YOUTRACK_")}
    params = StdioServerParameters(command=sys.executable, args=["-m", "youtrack_mcp"], env=env)
    async with Client(params, read_timeout_seconds=30) as client:
        tools = {t.name for t in (await client.list_tools()).tools}
        result = await client.call_tool("search_issues", {"query": "project: PAY", "limit": 5})
    assert tools == EXPECTED_TOOLS
    assert result.structured_content["count"] == 3


def test_build_server_from_default_settings():
    assert build_server(Settings()).name == "youtrack"
