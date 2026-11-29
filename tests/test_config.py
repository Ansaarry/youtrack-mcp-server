from __future__ import annotations

import pytest

from youtrack_mcp.config import DEFAULT_PAUSED_STATES, ConfigError, Settings


def test_defaults_to_mock_and_read_only():
    s = Settings.from_env({})
    assert s.backend == "mock"
    assert s.allow_write is False
    assert s.paused_states == DEFAULT_PAUSED_STATES
    assert s.timezone == "UTC"


def test_url_and_token_select_rest_backend():
    s = Settings.from_env({"YOUTRACK_URL": "https://acme.youtrack.cloud/", "YOUTRACK_TOKEN": "perm:abc"})
    assert s.backend == "rest"
    assert s.base_url == "https://acme.youtrack.cloud"


def test_token_is_not_in_repr():
    s = Settings.from_env({"YOUTRACK_URL": "https://x.example", "YOUTRACK_TOKEN": "perm:secret"})
    assert "perm:secret" not in repr(s)


def test_forcing_rest_without_token_fails():
    with pytest.raises(ConfigError, match="YOUTRACK_TOKEN"):
        Settings.from_env({"YOUTRACK_BACKEND": "rest", "YOUTRACK_URL": "https://x.example"})


def test_forcing_mock_with_token_present():
    env = {"YOUTRACK_BACKEND": "mock", "YOUTRACK_URL": "https://x.example", "YOUTRACK_TOKEN": "t"}
    assert Settings.from_env(env).backend == "mock"


@pytest.mark.parametrize(("raw", "expected"), [("true", True), ("TRUE", True), ("1", True), ("no", False)])
def test_allow_write_parsing(raw, expected):
    assert Settings.from_env({"YOUTRACK_ALLOW_WRITE": raw}).allow_write is expected


def test_paused_states_from_env():
    s = Settings.from_env({"YOUTRACK_PAUSED_STATES": " Waiting for customer , On hold ,"})
    assert s.paused_states == ("Waiting for customer", "On hold")
    assert s.is_paused_state("on hold")
    assert not s.is_paused_state("Pending live")
    assert not s.is_paused_state(None)


def test_bad_timezone_is_a_config_error():
    with pytest.raises(ConfigError, match="time zone"):
        Settings.from_env({"YOUTRACK_TIMEZONE": "Mars/Olympus"})


def test_bad_backend_name():
    with pytest.raises(ConfigError, match="YOUTRACK_BACKEND"):
        Settings.from_env({"YOUTRACK_BACKEND": "sqlite"})
