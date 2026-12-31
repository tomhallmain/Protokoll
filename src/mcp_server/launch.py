"""Starts the MCP server on stdin and stdout.

Stdout carries the protocol. The SDK diverts stray output to stderr while it serves;
until then, anything printed by the app's modules has to be kept off it here.
"""

import contextlib
import importlib.metadata
import logging
import os
import re
import sys

from ..utils.app_paths import IS_BUILD
from ..utils.logging_setup import limit_logging
from ..utils.translations import I18N, _

#: The logger that stays on INFO; it names tools, durations and outcomes only.
SERVER_LOGGER = "mcp_server"
# log_level=None, which leaves logging to the app, exists since 2.4.
_SDK_FROM, _SDK_BELOW = (2, 4), (3, 0)


def _sdk_is_usable() -> bool:
    try:
        version = importlib.metadata.version("mcp")
    except importlib.metadata.PackageNotFoundError:
        return False
    match = re.match(r"(\d+)\.(\d+)", version)
    return bool(match) and _SDK_FROM <= tuple(map(int, match.groups())) < _SDK_BELOW


def _refuse(message: str) -> int:
    print(message, file=sys.stderr)
    return 1


@contextlib.contextmanager
def _stdout_to_stderr():
    """Send output to stderr, on the descriptor too: liboqs-python can run build tools
    when it is imported, and they inherit that."""
    sys.stdout.flush()
    protocol_fd = os.dup(1)
    os.dup2(2, 1)
    try:
        with contextlib.redirect_stdout(sys.stderr):
            yield
    finally:
        sys.stdout.flush()
        os.dup2(protocol_fd, 1)
        os.close(protocol_fd)


def main() -> int:
    """Serve until the client closes stdin; returns the exit code."""
    if IS_BUILD:
        return _refuse(_("The MCP server runs from a source checkout only, not from the built application."))
    if sys.version_info < (3, 11) or not _sdk_is_usable():
        return _refuse(_("The MCP server needs Python 3.11 or later and the MCP SDK. "
                         "Install it with: python -m pip install -r requirements-mcp.txt"))

    with _stdout_to_stderr():
        limit_logging(logging.WARNING, except_for=(SERVER_LOGGER,))
        from ..internal.log_query import LogQuery
        from ..utils.app_info_cache import CacheUnavailable
        from .server import create_server

        try:
            query = LogQuery()
        except CacheUnavailable as e:
            return _refuse(_("Protokoll's settings cannot be read. Start the app once, then try again. ({0})").format(e))
        # Results and messages are for the client's model, whatever the user's language.
        I18N.install_locale("en", verbose=False)
        server = create_server(query)

    # From here on the SDK diverts stdout, provided it is the real one. Line buffering
    # keeps stray output from being written only after the server has ended, when
    # stdout leads to the client again.
    sys.stdout.flush()
    sys.stdout.reconfigure(line_buffering=True)
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    return 0
