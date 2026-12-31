"""run.py's liboqs gate: it stops a source checkout only when liboqs-python
would try, and fail, to build liboqs."""

import sys

import pytest

from src.Protokoll.utils import liboqs_prereqs

pytestmark = pytest.mark.unit


@pytest.fixture
def no_library_no_tools(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["run.py"])
    monkeypatch.setattr(liboqs_prereqs, "_liboqs_library_installed", lambda: False)
    monkeypatch.setattr(liboqs_prereqs, "_missing_liboqs_build_tools", lambda: ["cmake"])


def test_without_liboqs_python_the_app_starts(monkeypatch, no_library_no_tools):
    monkeypatch.setattr(liboqs_prereqs, "_liboqs_python_installed", lambda: False)
    liboqs_prereqs.require_liboqs_or_build_tools()


def test_liboqs_python_without_library_or_tools_exits(monkeypatch, no_library_no_tools):
    monkeypatch.setattr(liboqs_prereqs, "_liboqs_python_installed", lambda: True)
    with pytest.raises(SystemExit):
        liboqs_prereqs.require_liboqs_or_build_tools()


def test_the_smoke_test_is_not_gated(monkeypatch, no_library_no_tools):
    monkeypatch.setattr(liboqs_prereqs, "_liboqs_python_installed", lambda: True)
    monkeypatch.setattr(sys, "argv", ["run.py", "--smoke-test"])
    liboqs_prereqs.require_liboqs_or_build_tools()
