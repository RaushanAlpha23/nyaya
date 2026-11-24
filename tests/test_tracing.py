"""The tracing switch. No database and no network: it only sets environment variables."""

import os

import pytest
from pydantic import SecretStr, ValidationError

from nyaya.config import Settings
from nyaya.tracing import configure_tracing, trace_config

ENV_NAMES = (
    "LANGSMITH_TRACING",
    "LANGCHAIN_TRACING_V2",
    "LANGSMITH_API_KEY",
    "LANGSMITH_PROJECT",
)


@pytest.fixture(autouse=True)
def restore_environment(monkeypatch):
    # Registering each name first makes monkeypatch put it back (or delete it) after the test.
    for name in ENV_NAMES:
        monkeypatch.setenv(name, "placeholder")
        monkeypatch.delenv(name)


def test_disabled_turns_tracing_off_and_sets_no_key():
    assert configure_tracing(Settings(langsmith_enabled=False)) is False
    assert os.environ["LANGSMITH_TRACING"] == "false"
    assert os.environ["LANGCHAIN_TRACING_V2"] == "false"
    assert "LANGSMITH_API_KEY" not in os.environ


def test_enabled_turns_tracing_on_with_key_and_project():
    settings = Settings(
        langsmith_enabled=True,
        langsmith_api_key=SecretStr("lsv2_test_key"),
        langsmith_project="nyaya-dev",
    )
    assert configure_tracing(settings) is True
    assert os.environ["LANGSMITH_TRACING"] == "true"
    assert os.environ["LANGSMITH_API_KEY"] == "lsv2_test_key"
    assert os.environ["LANGSMITH_PROJECT"] == "nyaya-dev"


def test_enabling_without_a_key_is_rejected_at_startup():
    with pytest.raises(ValidationError):
        Settings(langsmith_enabled=True, langsmith_api_key=None)


def test_switching_off_after_on_clears_the_flags():
    on = Settings(langsmith_enabled=True, langsmith_api_key=SecretStr("lsv2_test_key"))
    configure_tracing(on)
    configure_tracing(Settings(langsmith_enabled=False))
    assert os.environ["LANGSMITH_TRACING"] == "false"


def test_trace_config_carries_tenant_case_and_prompt_version():
    config = trace_config(tenant_id="t-1", case_id="c-9", prompt_version="router.v3")
    assert config["metadata"] == {
        "tenant_id": "t-1",
        "case_id": "c-9",
        "prompt_version": "router.v3",
    }
    assert "tenant_id:t-1" in config["tags"]  # type: ignore[operator]


def test_trace_config_omits_missing_values():
    config = trace_config(tenant_id="t-1")
    assert config["metadata"] == {"tenant_id": "t-1"}
    assert config["tags"] == ["tenant_id:t-1"]
