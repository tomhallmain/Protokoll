"""src.Protokoll holds the application and nothing else: extensions, locale, scripts and
test sit beside src, at the repo root."""

from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_APP_DIRECTORIES = {"assets", "internal", "mcp_server", "models", "ui", "utils"}


def _directories(path):
    return {entry.name for entry in path.iterdir() if entry.is_dir() and entry.name != "__pycache__"}


def test_src_holds_only_the_application_package():
    assert _directories(_ROOT / "src") == {"Protokoll"}


def test_the_application_package_holds_only_its_own_directories():
    # Not equality: git does not keep a directory without files.
    assert _directories(_ROOT / "src" / "Protokoll") <= _APP_DIRECTORIES


def test_the_other_directories_are_at_the_root():
    assert {"extensions", "locale", "scripts", "test"} <= _directories(_ROOT)
