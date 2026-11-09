"""R06/R08/R11/R12: production settings reach a durable, secret-free config."""

import json
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from openbot.contracts import ContractError

from tests.contracts.local_api.test_local_api_contracts import local_api_env
from tests.integration.test_client_state import apply_config, service

__all__ = ["local_api_env"]


def test_production_tool_and_provider_settings_roundtrip(local_api_env: Any) -> None:
    state = service(local_api_env)
    changes = {
        "provider": "anthropic",
        "endpoint": "https://api.anthropic.com/v1/messages",
        "secret_ref": "keychain:provider:anthropic:default",
        "context_window_tokens": 8192,
        "max_output_tokens": 1024,
        "exec_enabled": True,
        "web_fetch_enabled": True,
        "browser_enabled": True,
        "git_tools_enabled": True,
        "todo_enabled": True,
    }
    apply_config(state, **changes)
    config = service(local_api_env).settings()["config"]
    assert all(config[k] == v for k, v in changes.items())
    schema = Path(__file__).resolve().parents[2] / "contracts/client-settings.schema.json"
    Draft202012Validator(json.loads(schema.read_text())).validate(config)


def test_new_tool_switches_default_to_disabled(local_api_env: Any) -> None:
    config = service(local_api_env).settings()["config"]
    for field in (
        "exec_enabled",
        "web_fetch_enabled",
        "browser_enabled",
        "git_tools_enabled",
        "todo_enabled",
    ):
        assert config[field] is False


@pytest.mark.parametrize(
    "updates",
    [
        {"exec_enabled": "yes"},
        {"provider": "unreviewed"},
        {"endpoint": "https://user:password@example.invalid/api"},
        {"endpoint": "https://example.invalid/api?token=synthetic"},
        {"endpoint": "http://example.invalid/api"},
        {"secret_ref": 'keychain:provider:openai:bad"\n'},
        {"context_window_tokens": True},
        {"context_window_tokens": 1024, "max_output_tokens": 2048},
    ],
)
def test_production_config_rejects_unsafe_or_inconsistent_values(
    local_api_env: Any, updates: dict[str, Any]
) -> None:
    state = service(local_api_env)
    before = state.settings()
    with pytest.raises(ContractError):
        apply_config(state, **updates)
    assert state.settings() == before
