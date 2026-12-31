"""
Start the MCP server as a client would, with test data of its own, and check it.

Checks what the unit tests cannot: that stdout carries nothing but protocol messages
although the app and a child process print while it runs, that the SDK's client can
use every tool over stdio, and that PyQt6 stays unloaded.

The user's data and keyring are not touched: every per-user location points into a
temporary directory, keys belong to an identity of their own, and the keyring backend
is one that stores nothing. Both processes check this before they go on.

Usage (needs requirements-mcp.txt):
  python scripts/check_mcp_server.py
"""

import json
import logging
import os
import runpy
import shutil
import site
import subprocess
import sys
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

STRAY = "stray output"
LOG = "2026-01-01 10:00:00 INFO started\n2026-01-01 10:00:01 ERROR failed, password=hunter2\n"
TOOLS = ["list_trackers", "list_log_files", "log_overview", "read_log", "search_logs"]
NULL_KEYRING = "keyring.backends.null.Keyring"
failures = []


def check(name, ok, detail=""):
    print(f"{'ok    ' if ok else 'FAILED'} {name} {detail}".rstrip())
    if not ok:
        failures.append(name)


def require_isolation():
    """Exit unless everything the app reads or writes is the test's own."""
    from src.Protokoll.utils.app_paths import user_logs_dir
    from src.Protokoll.utils.globals import AppInfo
    from src.Protokoll.utils.smoke_test import SCRATCH_DIR_ENV, SMOKE_LOG_SERVICE_NAME, SMOKE_SERVICE_NAME

    scratch = os.environ.get(SCRATCH_DIR_ENV)
    locations = [os.path.expanduser("~"), user_logs_dir(), os.environ.get("PROTOKOLL_CACHE_DIR"),
                 os.environ.get("PROTOKOLL_KEY_BACKUP_DIR")]
    isolated = (
        bool(scratch) and all(locations)
        and all(os.path.abspath(path).startswith(os.path.abspath(scratch) + os.sep) for path in locations)
        and (AppInfo.SERVICE_NAME, AppInfo.LOG_ENCRYPTION_SERVICE) == (SMOKE_SERVICE_NAME, SMOKE_LOG_SERVICE_NAME)
        and os.environ.get("PYTHON_KEYRING_BACKEND") == NULL_KEYRING)
    if not isolated:
        sys.exit("Not isolated from the user's data; nothing was started.")


def serve(report_path):
    """The server process: run.py --mcp under the test identity, printing during calls."""
    from src.Protokoll.utils.globals import AppInfo
    from src.Protokoll.utils.smoke_test import SMOKE_APP_IDENTIFIER, SMOKE_LOG_SERVICE_NAME, SMOKE_SERVICE_NAME

    AppInfo.SERVICE_NAME = SMOKE_SERVICE_NAME
    AppInfo.LOG_ENCRYPTION_SERVICE = SMOKE_LOG_SERVICE_NAME
    AppInfo.APP_IDENTIFIER = SMOKE_APP_IDENTIFIER
    require_isolation()

    walk = os.walk

    def printing_walk(*args, **kwargs):  # Called for every listing of log files.
        print(STRAY)
        subprocess.run([sys.executable, "-c", f"print({STRAY!r})"], check=True)
        return walk(*args, **kwargs)

    os.walk = printing_walk
    run_py = os.path.join(ROOT, "run.py")
    sys.argv = [run_py, "--mcp"]
    try:
        runpy.run_path(run_py, run_name="__main__")
    finally:
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump({"pyqt6": "PyQt6" in sys.modules}, f)


def create_test_data(scratch):
    from src.Protokoll.internal.tracker import MCP_ACCESS_ALL, Tracker
    from src.Protokoll.utils.config_manager import ConfigManager
    from src.Protokoll.utils.encryptor import StreamingLogCipher
    from src.Protokoll.utils.globals import AppInfo
    from src.Protokoll.utils.smoke_test import create_smoke_keys

    create_smoke_keys()
    logs = os.path.join(scratch, "logs")
    os.makedirs(logs)
    with open(os.path.join(logs, "plain.log"), "w", encoding="utf-8") as f:
        f.write(LOG)
    key = StreamingLogCipher.find_key(AppInfo.LOG_ENCRYPTION_SERVICE, "demo")
    with open(os.path.join(logs, "demo.log.enc"), "wb") as f:
        for line in LOG.splitlines():
            f.write(StreamingLogCipher.encrypt_record(key, line.encode("utf-8")))

    config = ConfigManager()
    shared = Tracker("demo", "Test data", config)
    shared.set_mcp_access(MCP_ACCESS_ALL)
    shared.set_log_directories([logs])
    Tracker("hidden", "", config).set_log_directories([logs])
    cache = config.app_info_cache
    check("test cache is encrypted", os.path.exists(os.path.join(config.cache_dir, cache.CACHE_FILENAME))
          and not os.path.exists(os.path.join(config.cache_dir, cache.JSON_FILENAME)))


def check_raw_output(command, environment):
    """Talk to the server without the SDK, to see every line it writes."""
    process = subprocess.Popen(command, env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               encoding="utf-8")
    timer = threading.Timer(120, process.kill)
    timer.start()
    lines = []

    def send(message):
        process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        process.stdin.flush()

    def wait_for(request_id):
        for line in process.stdout:
            lines.append(line)
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if isinstance(message, dict) and message.get("id") == request_id:
                return message
        return {}

    try:
        send({"id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "check", "version": "1"}}})
        check("initialize", "result" in wait_for(1))
        send({"method": "notifications/initialized"})
        send({"id": 2, "method": "tools/call", "params": {
            "name": "list_log_files", "arguments": {"tracker": "demo"}}})
        check("tool call", "result" in wait_for(2))
        process.stdin.close()
        lines.extend(process.stdout)
        process.wait()
    except OSError as e:
        check("server keeps running", False, str(e))
    finally:
        timer.cancel()
        process.kill()

    stray = []
    for line in lines:
        try:
            valid = json.loads(line).get("jsonrpc") == "2.0"
        except (ValueError, AttributeError):
            valid = False
        if not valid:
            stray.append(line)
    check("only protocol messages on stdout", bool(lines) and not stray, repr(stray[:3]) if stray else "")
    check("exit code", process.returncode == 0, str(process.returncode))


async def check_with_client(command, environment):
    from mcp import Client, StdioServerParameters

    parameters = StdioServerParameters(command=command[0], args=command[1:], env=environment)
    async with Client(parameters, read_timeout_seconds=120) as client:
        async def call(tool, **arguments):
            result = await client.call_tool(tool, arguments)
            return None if result.is_error else result.structured_content

        listed = [tool.name for tool in (await client.list_tools()).tools]
        check("tools", listed == TOOLS, str(listed))
        trackers = await call("list_trackers") or {}
        check("only the shared tracker", [item["name"] for item in trackers.get("trackers", [])] == ["demo"])
        files = (await call("list_log_files", tracker="demo") or {}).get("files", [])
        check("log files", len(files) == 2, f"{len(files)} of 2")
        for item in files:
            text = (await call("read_log", tracker="demo", path=item["path"]) or {}).get("text", "")
            check(f"read {os.path.basename(item['path'])}", "started" in text and "hunter2" not in text)
            overview = await call("log_overview", tracker="demo", path=item["path"]) or {}
            check(f"overview of {os.path.basename(item['path'])}",
                  overview.get("level_counts") == {"INFO": 1, "ERROR": 1} and "hunter2" not in overview["text"])
        overview = await call("log_overview", tracker="demo") or {}
        check("overview of all files", overview.get("files_covered") == 2
              and overview.get("level_counts") == {"INFO": 2, "ERROR": 2} and overview.get("problem_kinds") == 1)
        found = await call("search_logs", tracker="demo", terms=["error"]) or {}
        check("search", found.get("total_matches") == 2, str(found.get("total_matches")))
        check("a tracker that is not shared is refused", await call("list_log_files", tracker="hidden") is None)


def main():
    try:
        import anyio
        import mcp  # noqa: F401
    except ImportError:
        print("The MCP SDK is missing: python -m pip install -r requirements-mcp.txt", file=sys.stderr)
        return 1

    from src.Protokoll.utils.smoke_test import SCRATCH_DIR_ENV, isolate_environment

    # Both are looked up below the home directory, which is about to change.
    os.environ.setdefault("PYTHONUSERBASE", site.getuserbase())
    liboqs = os.path.join(os.path.expanduser("~"), "_oqs")
    if os.path.isdir(liboqs):
        os.environ.setdefault("OQS_INSTALL_PATH", liboqs)

    # A directory named by the environment is not this script's to delete.
    os.environ.pop(SCRATCH_DIR_ENV, None)
    scratch = isolate_environment()
    # Read when keyring is imported, here and in the server process.
    os.environ["PYTHON_KEYRING_BACKEND"] = NULL_KEYRING
    try:
        require_isolation()
        create_test_data(scratch)
        report = os.path.join(scratch, "report.json")
        command = [sys.executable, os.path.abspath(__file__), "--serve", report]
        environment = dict(os.environ)
        check_raw_output(command, environment)
        loaded = None
        if os.path.exists(report):
            with open(report, encoding="utf-8") as f:
                loaded = json.load(f)["pyqt6"]
        check("PyQt6 not loaded", loaded is False)
        anyio.run(check_with_client, command, environment)
    finally:
        logging.shutdown()  # Windows does not delete open files.
        shutil.rmtree(scratch, ignore_errors=True)

    print(f"{len(failures)} check(s) failed" if failures else "All checks passed")
    return 1 if failures else 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--serve"]:
        serve(sys.argv[2])
    else:
        sys.exit(main())
