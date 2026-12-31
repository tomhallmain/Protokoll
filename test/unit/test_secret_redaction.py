"""Unit tests for src.Protokoll.internal.secret_redaction."""

import pytest

from src.Protokoll.internal.secret_redaction import MASK, redact

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("text, secret", [
    ("Authorization: Bearer abc.def-123456", "abc.def-123456"),
    ("headers={'Authorization': 'Basic dXNlcjpwYXNz'}", "dXNlcjpwYXNz"),
    ("sent bearer abcdefgh12345", "abcdefgh12345"),
    ("Cookie: session=abc; id=5", "session=abc"),
    ("password=hunter2 user=tom", "hunter2"),
    ('{"password": "hunter 2"}', "hunter 2"),
    ('Parameters: {"user"=>{"password"=>"hunter2"}}', "hunter2"),
    ("DB_PASSWORD='hunter2'", "hunter2"),
    ("api_key: k-12345", "k-12345"),
    ("postgres://tom:hunter2@db/app", "hunter2"),
    ("key AKIAABCDEFGHIJKLMNOP used", "AKIAABCDEFGHIJKLMNOP"),
    ("ghp_abcdefghijklmnopqrstuvwxyz0123", "ghp_abcdefghijklmnopqrstuvwxyz0123"),
])
def test_masks_credentials(text, secret):
    masked, count = redact(text)
    assert secret not in masked
    assert MASK in masked
    assert count == 1


def test_masks_a_private_key_and_keeps_what_follows():
    key = "-----BEGIN RSA PRIVATE KEY-----\nQUJDREVGR0hJSktMTU5PUA==\n"
    for text in (key + "-----END RSA PRIVATE KEY-----\nnext line", key + "next line"):
        masked, count = redact(text)
        assert "QUJD" not in masked
        assert masked.endswith("next line")
        assert count == 1


def test_masks_the_end_of_a_key_that_starts_on_an_earlier_page():
    masked, count = redact("QUJDREVGR0hJSktMTU5PUA==\n-----END PRIVATE KEY-----\nnext line")
    assert (masked, count) == (MASK + "\nnext line", 1)


@pytest.mark.parametrize("text", [
    "2026-12-31 10:00:00,000 - app - INFO - started",
    "used 512 tokens in 3 s",
    "GET https://example.com:8080/path",
    "password is required",
])
def test_leaves_ordinary_text_alone(text):
    assert redact(text) == (text, 0)


def test_masking_twice_changes_nothing_more():
    once, _count = redact("password=hunter2")
    assert redact(once) == (once, 0)


def test_a_large_text_is_masked_throughout():
    lines = [f"line {i} password=hunter{i}" for i in range(20000)]
    masked, count = redact("\n".join(lines))
    assert count == 20000
    assert "hunter" not in masked
    assert masked.count("\n") == 19999
