"""Unit tests for src.Protokoll.utils.llm_config: settings and shared client from the config."""

import json

import pytest

import src.Protokoll.utils.llm_config as llm_config
from extensions.llm import GenerationRequest, LLMUnavailable, Message
from src.Protokoll.utils.config_manager import ConfigManager
from src.Protokoll.utils.llm_config import (
    TEXT_BACKENDS,
    get_llm_client,
    is_llm_enabled,
    llm_settings_from_config,
    server_id,
)
from src.Protokoll.utils.llm_secrets import ApiKeyUnreadable
from src.Protokoll.utils.translations import _

pytestmark = pytest.mark.unit

REMOTE = "https://llm.example/v1"


@pytest.fixture
def keys(monkeypatch):
    """Stored API keys by server."""
    values = {}
    monkeypatch.setattr(llm_config, "get_api_key", lambda server: values.get(server, ""))
    return values


@pytest.fixture
def config(keys):
    return ConfigManager()


@pytest.fixture
def enabled(config):
    config.set(ConfigManager.LLM_ENABLED, True)
    return config


def test_llm_is_off_by_default(config):
    assert not is_llm_enabled(config)
    with pytest.raises(LLMUnavailable):
        get_llm_client(config)


def test_default_is_a_local_ollama(config):
    settings = llm_settings_from_config(config)
    assert settings.backend == "ollama"
    assert settings.resolved_base_url == "http://127.0.0.1:11434"
    assert not settings.is_remote
    assert settings.context_length == 16384


def test_prompts_are_never_written_to_disk(config):
    config.set("llm.track_prompts_and_responses", True)
    assert not llm_settings_from_config(config).track_prompts_and_responses


@pytest.mark.parametrize("key, value", [
    (ConfigManager.LLM_BACKEND, "nonsense"),
    (ConfigManager.LLM_BACKEND, "systemone"),
    (ConfigManager.LLM_BACKEND, 5),
    (ConfigManager.LLM_TIMEOUT_SECONDS, "soon"),
    (ConfigManager.LLM_TIMEOUT_SECONDS, None),
    (ConfigManager.LLM_CONTEXT_LENGTH, -1),
])
def test_invalid_values_make_the_llm_unavailable(config, key, value):
    config.set(key, value)
    with pytest.raises(LLMUnavailable):
        llm_settings_from_config(config)


def test_key_follows_the_server(config, keys):
    settings = llm_settings_from_config(config, backend="openai_compatible", base_url=REMOTE)
    keys[server_id(settings)] = "secret"
    assert llm_settings_from_config(
        config, backend="openai_compatible", base_url=REMOTE).api_key == "secret"
    assert llm_settings_from_config(
        config, backend="openai_compatible", base_url="https://other.example/v1").api_key == ""


def test_key_is_not_in_the_config_file(config, keys):
    keys[server_id(llm_settings_from_config(config))] = "secret"
    assert llm_settings_from_config(config).api_key == "secret"
    config.save_config()
    assert "secret" not in config.config_file.read_text(encoding="utf-8")
    assert "api_key" not in json.loads(config.config_file.read_text(encoding="utf-8"))["llm"]


def test_unreadable_key_blocks_remote_servers_only(config, monkeypatch):
    def unreadable(_server):
        raise ApiKeyUnreadable()

    monkeypatch.setattr(llm_config, "get_api_key", unreadable)
    assert llm_settings_from_config(config).api_key == ""
    with pytest.raises(LLMUnavailable) as error:
        llm_settings_from_config(config, backend="openai_compatible", base_url=REMOTE)
    assert str(error.value) == _(
        "The stored LLM API key cannot be read. Enter it again in the LLM settings.")


def test_client_is_shared_until_the_settings_change(enabled):
    first = get_llm_client(enabled)
    assert get_llm_client(enabled) is first
    enabled.set(ConfigManager.LLM_MODEL, "other")
    second = get_llm_client(enabled)
    assert second is not first
    assert second.settings.model == "other"


def test_remote_server_needs_a_model(enabled):
    enabled.set(ConfigManager.LLM_BACKEND, "anthropic")
    with pytest.raises(LLMUnavailable):
        get_llm_client(enabled)
    enabled.set(ConfigManager.LLM_MODEL, "some-model")
    assert get_llm_client(enabled).settings.is_remote


@pytest.mark.parametrize("backend", TEXT_BACKENDS)
def test_no_test_reaches_a_server(enabled, backend):
    enabled.set(ConfigManager.LLM_BACKEND, backend)
    enabled.set(ConfigManager.LLM_MODEL, "m")
    client = get_llm_client(enabled)
    assert not client.health().reachable
    with pytest.raises(LLMUnavailable):
        client.generate(GenerationRequest([Message.user("q")]))
