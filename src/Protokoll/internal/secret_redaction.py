"""
Masking of credentials in log text before it leaves this computer.

Pattern matching finds common shapes of credentials, not every one, so it lowers
the risk of sending a log away and does not remove it.
"""

import re
from typing import Iterator, Tuple

MASK = "[REDACTED]"

# A regular expression holds the interpreter lock while it runs, which stops the
# GUI thread, so a large text is worked through in pieces of about this length.
_CHUNK_CHARS = 64 * 1024

# Without an end line, as in a cut-off message, only the lines of key data go.
_PEM_KEY = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"(?:.{0,10000}?-----END [A-Z ]*PRIVATE KEY-----|(?:\s*[A-Za-z0-9+/=]{16,})*)", re.DOTALL)

# The rest of a key whose start is on an earlier page.
_PEM_KEY_END = re.compile(
    r"\A(?:[A-Za-z0-9+/=]+\r?\n)+-----END [A-Z ]*PRIVATE KEY-----")

# The rest of the line belongs to these headers. Quotes and an arrow allow for a
# logged Python or Ruby dictionary; a closing quote ends the value.
_HEADER = re.compile(
    r"(\b(?:proxy-)?authorization[\"']?[ \t]*(?:=>|[:=])[ \t]*[\"']?"
    r"|\b(?:set-)?cookie[\"']?[ \t]*(?:=>|[:=])[ \t]*[\"']?)"
    r"[^\"'\r\n]+", re.IGNORECASE)

_BEARER = re.compile(r"(\bbearer[ \t]+)[\w.~+/=-]{8,}", re.IGNORECASE)

_NAMED_VALUE = re.compile(
    r"((?:password|passwd|passphrase|pwd|secret|token|api[_-]?key|access[_-]?key"
    r"|private[_-]?key|credentials?)(?:_\w{1,30})?[\"']?[ \t]*(?:=>|[:=])[ \t]*)"
    r"(\"(?:[^\"\\\r\n]|\\.)*\"|'(?:[^'\\\r\n]|\\.)*'|[^\s,;&\"')\]}]+)",
    re.IGNORECASE)

_URL_PASSWORD = re.compile(r"(\b[a-z][a-z0-9+.-]{1,20}://[^\s/:@]{0,200}:)[^\s/@]{1,200}(?=@)", re.IGNORECASE)

# Tokens recognizable by their own shape.
_KNOWN_TOKEN = re.compile(
    r"\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]*"          # JWT
    r"|\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"              # AWS access key id
    r"|\bsk-[\w-]{16,}"                            # OpenAI, Anthropic
    r"|\bgh[pousr]_[A-Za-z0-9]{20,}"               # GitHub
    r"|\bgithub_pat_\w{20,}"
    r"|\bxox[abeoprs]-[\w-]{10,}"                  # Slack
    r"|\bAIza[\w-]{30,}")                          # Google


def _chunks(text: str) -> Iterator[str]:
    """*text* in pieces that end at a line break."""
    start = 0
    while start < len(text):
        end = text.find("\n", start + _CHUNK_CHARS) + 1 or len(text)
        yield text[start:end]
        start = end


def redact(text: str) -> Tuple[str, int]:
    """*text* with recognized credentials masked, and how many were."""
    # Keys span lines, so these patterns need the text as a whole.
    text, total = _PEM_KEY.subn(MASK, text)
    text, count = _PEM_KEY_END.subn(MASK, text)
    total += count
    parts = []
    for chunk in _chunks(text):
        masked, count = _redact_lines(chunk)
        parts.append(masked)
        total += count
    return "".join(parts), total


def _redact_lines(text: str) -> Tuple[str, int]:
    total = 0
    for pattern, replacement in (
            (_HEADER, r"\1" + MASK),
            (_BEARER, r"\1" + MASK),
            (_URL_PASSWORD, r"\1" + MASK),
            (_KNOWN_TOKEN, MASK)):
        text, count = pattern.subn(replacement, text)
        total += count

    def mask_value(match):
        nonlocal total
        if MASK[1:-1] in match.group(2):
            return match.group(0)
        total += 1
        return match.group(1) + MASK

    return _NAMED_VALUE.sub(mask_value, text), total
