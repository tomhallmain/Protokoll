"""Builds the LLM settings and the shared client from the app's configuration.

extensions.llm takes its settings as an argument; this module is the one place
that reads the llm.* connection settings for it.
"""

import threading
from dataclasses import replace
from typing import Optional, Tuple

from extensions.llm import LLMClient, LLMSettings, LLMUnavailable, reset_shared_state
from extensions.llm.settings import BACKEND_ANTHROPIC, BACKEND_OLLAMA, BACKEND_OPENAI_COMPATIBLE

from .config_manager import ConfigManager
from .llm_secrets import ApiKeyUnreadable, get_api_key
from .logging_setup import get_logger
from .translations import _

logger = get_logger("utils.llm_config")

#: The backends that answer text prompts, in the order they are offered. The
#: package's audio backend does not.
TEXT_BACKENDS = (BACKEND_OLLAMA, BACKEND_OPENAI_COMPATIBLE, BACKEND_ANTHROPIC)

#: Failures are counted under this key.
STATE_KEY = "log_analysis"

#: Names the application to LLM servers, including hosted ones.
USER_AGENT = "Protokoll"

_client_lock = threading.Lock()
_client: Optional[Tuple[LLMSettings, LLMClient]] = None


def server_id(settings: LLMSettings) -> str:
    """Identifies the server an API key belongs to."""
    return f"{settings.backend} {settings.resolved_base_url}"


def is_llm_enabled(config: ConfigManager) -> bool:
    return config.get(ConfigManager.LLM_ENABLED) is True


def llm_settings_from_config(config: ConfigManager, **overrides) -> LLMSettings:
    """The configured settings, with *overrides* replacing single LLMSettings
    fields. The API key follows from the resulting server unless it is
    overridden too; reading it can be slow.

    Raises LLMUnavailable for invalid values, or if the key for a server on
    another machine cannot be read."""
    values = dict(
        backend=config.get(ConfigManager.LLM_BACKEND),
        base_url=config.get(ConfigManager.LLM_BASE_URL),
        model=config.get(ConfigManager.LLM_MODEL),
        timeout_seconds=config.get(ConfigManager.LLM_TIMEOUT_SECONDS),
        context_length=config.get(ConfigManager.LLM_CONTEXT_LENGTH),
        keep_alive=config.get(ConfigManager.LLM_KEEP_ALIVE),
        daily_request_limit=config.get(ConfigManager.LLM_DAILY_REQUEST_LIMIT),
        # Prompts can hold decrypted logs, and the history file is plaintext.
        track_prompts_and_responses=False,
        # Holds the daily request counts.
        history_dir=str(config.config_dir),
        # A buffered request cannot be cancelled before the server answers.
        use_streaming=True,
        state_key=STATE_KEY,
        user_agent=USER_AGENT,
    )
    values.update(overrides)
    try:
        settings = LLMSettings(**values)
        if settings.backend not in TEXT_BACKENDS:
            raise ValueError(f"backend {settings.backend!r} does not answer text prompts")
    except (AttributeError, TypeError, ValueError) as e:
        raise LLMUnavailable(_("The LLM configuration is invalid: {0}").format(e)) from e
    if "api_key" not in overrides:
        settings = replace(settings, api_key=_api_key_for(settings))
    return settings


def _api_key_for(settings: LLMSettings) -> str:
    try:
        return get_api_key(server_id(settings))
    except ApiKeyUnreadable as e:
        if settings.is_remote:
            raise LLMUnavailable(
                _("The stored LLM API key cannot be read. Enter it again in the LLM settings.")) from e
        # A server on this machine can work without one, and rejects the
        # request itself if not.
        logger.warning("Using the local LLM server without an API key")
        return ""


def get_llm_client(config: ConfigManager) -> LLMClient:
    """The shared client, rebuilt when the configured settings change. Reading
    the API key can be slow, so not for the GUI thread.

    Raises LLMUnavailable when the LLM is switched off or its configuration
    does not allow a request."""
    global _client
    if not is_llm_enabled(config):
        raise LLMUnavailable(_("The LLM is switched off in the settings."))
    settings = llm_settings_from_config(config)
    if settings.is_remote and not settings.model:
        raise LLMUnavailable(_("Choose a model in the LLM settings for a server on another machine."))
    with _client_lock:
        if _client is not None:
            if _client[0] == settings:
                return _client[1]
            # Failure counts and health belong to the old server or model.
            reset_shared_state()
        client = LLMClient(settings)
        _client = (settings, client)
        return client


def clear_llm_client() -> None:
    """Forget the shared client and the failure counts and health it gathered."""
    global _client
    with _client_lock:
        _client = None
    reset_shared_state()
