"""Unit tests for src.Protokoll.mcp_server.launch, which runs without the SDK, and for the log
levels it sets."""

import importlib.metadata
import logging

import pytest

from src.Protokoll.mcp_server import launch
from src.Protokoll.utils.logging_setup import get_logger, limit_logging

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("version, usable", [
    ("2.3.9", False), ("2.4.0", True), ("2.10.1", True), ("3.0.0", False), ("1.27.0", False)])
def test_sdk_versions(monkeypatch, version, usable):
    monkeypatch.setattr(importlib.metadata, "version", lambda _name: version)
    assert launch._sdk_is_usable() is usable


def test_a_missing_sdk_is_reported_on_stderr(monkeypatch, capsys):
    def missing(name):
        raise importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib.metadata, "version", missing)
    assert launch.main() == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "requirements-mcp.txt" in output.err


def test_a_build_refuses(monkeypatch, capsys):
    monkeypatch.setattr(launch, "IS_BUILD", True)
    assert launch.main() == 1
    output = capsys.readouterr()
    assert output.out == "" and output.err


def test_limit_logging_covers_existing_and_later_loggers():
    existing = get_logger("test_limit.existing")
    try:
        limit_logging(logging.WARNING, except_for=("test_limit.server",))
        assert existing.level == logging.WARNING
        assert get_logger("test_limit.later").level == logging.WARNING
        assert get_logger("test_limit.server").level == logging.INFO
    finally:
        limit_logging(logging.DEBUG)
    assert existing.level == logging.DEBUG
