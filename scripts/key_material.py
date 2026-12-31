"""
Inspect or back up this application's encryption key material.

``status`` (the default) is read-only and prints no secrets -- it reports
presence, location and freshness so you can answer "where is it, has the
migration finished, and is my off-drive backup current?" without opening
anything that contains a key.

``backup`` writes a full copy, passphrase included, for the cases automatic
backup cannot cover: seeding a new machine, or capturing state before a
change. Routine backups happen whenever the key store is written -- see
AUTO_BACKUP_KEY_STORE in src/Protokoll/utils/encryptor.py.

``reset`` discards key material whose private key does not open, so the next
start of the app can generate new keys. It leaves the plaintext cache in
place and refuses while an encrypted cache still depends on the old keys.

Usage:
  python scripts/key_material.py                       # status
  python scripts/key_material.py status --include-legacy
  python scripts/key_material.py backup                # to the detected drive
  python scripts/key_material.py backup -o E:/keys.json
  python scripts/key_material.py backup --stdout       # print, write nothing
  python scripts/key_material.py reset                 # discard keys that do not open
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(REPO_ROOT))

from src.Protokoll.utils.globals import AppInfo  # noqa: E402
from src.Protokoll.utils.encryptor import (  # noqa: E402
    AUTO_BACKUP_KEY_STORE,
    ENCRYPTOR_TYPE_KEY,
    KEY_BACKUP_DIR_ENV_VAR,
    KEY_STORE_DIR_ENV_VAR,
    available_external_drives,
    default_key_backup_path,
    discard_key_material,
    export_key_material,
    get_key_base,
    has_prior_key_material,
    key_store_path,
    namespaced_key,
    peek_passphrase,
    private_key_error,
    read_key_store,
)
import keyring  # noqa: E402


def _identifiers(include_legacy: bool) -> list:
    """Current app identifier, plus the legacy ones when asked.

    A renamed app leaves key material filed under its old identifier, and that
    material stays load-bearing until everything encrypted under it has been
    migrated. This project has never renamed, so the list is empty and
    ``--include-legacy`` reports nothing extra -- it is kept so a future rename
    only has to add the old name to AppInfo.
    """
    identifiers = [AppInfo.APP_IDENTIFIER]
    if include_legacy:
        identifiers.extend(
            app_id for app_id in AppInfo.LEGACY_APP_IDENTIFIERS
            if app_id not in identifiers
        )
    return identifiers


def _mtime(path: str) -> str:
    try:
        stamp = datetime.datetime.fromtimestamp(os.path.getmtime(path))
        return stamp.strftime("%Y-%m-%d %H:%M:%S")
    except OSError:
        return "unknown"


def _legacy_items_present(service_name: str, app_identifier: str) -> list:
    """Pre-consolidation keychain items still in place.

    Anything here means migration has not finished for this identifier -- the
    keys are still spread across one keychain item per component.
    """
    found = []
    for key in ("salt", "nonce", "tag", ENCRYPTOR_TYPE_KEY):
        if keyring.get_password(service_name, namespaced_key(app_identifier, key)):
            found.append(key)
    for base in ("encrypted_priv", "public_key"):
        count_key = namespaced_key(get_key_base(app_identifier, base), "count")
        count = keyring.get_password(service_name, count_key)
        if count:
            found.append(f"{base} ({count} chunks)")
    return found


def _report_identifier(service_name: str, app_identifier: str) -> None:
    print(f"\n--- {app_identifier} ---")
    if not has_prior_key_material(service_name, app_identifier):
        print("  No key material found for this identifier.")
        return

    store_path = key_store_path(service_name, app_identifier)
    store = read_key_store(service_name, app_identifier)
    print(f"  key store   : {store_path}")
    if store is None:
        print("                MISSING or unreadable -- the app will refuse to")
        print("                generate new keys and ask you to restore a backup.")
    else:
        print(f"                present, {os.path.getsize(store_path)} bytes, "
              f"modified {_mtime(store_path)}")
        print(f"  encryptor   : {store.get(ENCRYPTOR_TYPE_KEY, 'unknown')}")
        try:
            opened = private_key_error(service_name, app_identifier)
        except Exception as e:
            opened = None
            print(f"  private key : NOT CHECKED, keychain unreadable ({e})")
        else:
            if not opened:
                print("  private key : opens")
        if opened:
            print(f"  private key : DOES NOT OPEN ({opened})")
            print("                the app cannot encrypt with these keys;")
            print("                `reset` discards them when no encrypted cache")
            print("                still depends on them")

    print(f"  passphrase  : {'present in keychain' if peek_passphrase(service_name, app_identifier) else 'ABSENT'}")

    legacy = _legacy_items_present(service_name, app_identifier)
    if legacy:
        print(f"  legacy items: {', '.join(legacy)}")
        print("                migration has not completed for this identifier;")
        print("                starting the app should finish it.")
    else:
        print("  legacy items: none (migration complete)")

    backup = default_key_backup_path(service_name, app_identifier)
    if not backup:
        print("  backup      : no destination -- nothing is being backed up")
    elif not os.path.exists(backup):
        print(f"  backup      : {backup}")
        print("                NOT YET WRITTEN (auto-backup runs on the next")
        print("                key store write; 'backup' below writes one now)")
    else:
        print(f"  backup      : {backup}")
        print(f"                written {_mtime(backup)}")
        try:
            with open(backup, "r", encoding="utf-8") as handle:
                backed_up = json.load(handle)
            if backed_up.get("key_store") == store:
                print("                up to date with the key store")
            elif backed_up.get("key_store") is None:
                print("                PREDATES MIGRATION (holds legacy items, not a")
                print("                key store) -- still restorable, but stale")
            else:
                print("                STALE -- differs from the current key store")
        except Exception as e:
            print(f"                could not be read back: {e}")


def cmd_status(args: argparse.Namespace) -> int:
    print(f"Service        : {AppInfo.SERVICE_NAME}")
    print(f"Auto-backup    : {'on' if AUTO_BACKUP_KEY_STORE else 'off'}")
    print(f"{KEY_BACKUP_DIR_ENV_VAR:<15}: {os.environ.get(KEY_BACKUP_DIR_ENV_VAR) or '(unset)'}")
    print(f"{KEY_STORE_DIR_ENV_VAR:<15}: {os.environ.get(KEY_STORE_DIR_ENV_VAR) or '(unset)'}")
    drives = available_external_drives()
    print(f"External drives: {', '.join(drives) if drives else '(none detected)'}")

    for app_identifier in _identifiers(args.include_legacy):
        _report_identifier(AppInfo.SERVICE_NAME, app_identifier)
    return 0


def _resolve_output(explicit: str | None, app_identifier: str) -> str | None:
    if explicit:
        # One file per identifier when several are exported to one path.
        stem, ext = os.path.splitext(explicit)
        return explicit if app_identifier == AppInfo.APP_IDENTIFIER else (
            f"{stem}__{app_identifier}{ext or '.json'}"
        )
    return default_key_backup_path(AppInfo.SERVICE_NAME, app_identifier)


def cmd_backup(args: argparse.Namespace) -> int:
    print(f"Service: {AppInfo.SERVICE_NAME}")
    written = []
    for app_identifier in _identifiers(args.include_legacy):
        print(f"\n--- {app_identifier} ---")
        if not has_prior_key_material(AppInfo.SERVICE_NAME, app_identifier):
            print("No key material found; nothing to back up.")
            continue

        if args.stdout:
            export_key_material(AppInfo.SERVICE_NAME, app_identifier)
            continue

        output = _resolve_output(args.output, app_identifier)
        if not output:
            print(
                "No external drive detected and no -o given. Re-run with "
                "-o <path on another drive>, or --stdout to print instead."
            )
            return 1

        directory = os.path.dirname(output)
        if directory:
            os.makedirs(directory, exist_ok=True)
        material = export_key_material(AppInfo.SERVICE_NAME, app_identifier, output)
        # Read back rather than trusting the write: an unreadable backup is
        # indistinguishable from no backup at the moment it is needed.
        with open(output, "r", encoding="utf-8") as handle:
            if json.load(handle) != material:
                print(f"WARNING: {output} did not read back intact -- do not rely on it.")
                return 1
        written.append(output)

    if written:
        print("\nVerified backups written:")
        for path in written:
            print(f"  {path}")
        print(
            "\nEach contains the keychain passphrase in the clear. Restore with:\n"
            "  from src.Protokoll.utils.encryptor import import_key_material\n"
            "  import_key_material(json.load(open(<path>)))"
        )
    return 0


def _encrypted_cache_path() -> str:
    """The app cache encrypted under the current identifier.

    Same place ConfigManager keeps it: ~/.protokoll, or PROTOKOLL_CACHE_DIR
    when that is set. The filename matches AppInfoCache.CACHE_FILENAME.
    """
    root = os.environ.get(KEY_STORE_DIR_ENV_VAR) or os.path.join(
        os.path.expanduser("~"), ".protokoll"
    )
    return os.path.join(root, "app_info_cache.enc")


def cmd_reset(args: argparse.Namespace) -> int:
    """Discard key material whose private key does not open.

    Leaves the plaintext cache alone. The next start of the app generates new
    keys and encrypts that cache. Refuses while an encrypted cache exists,
    unless --force is given: those bytes need the old keys.
    """
    print(f"Service: {AppInfo.SERVICE_NAME}")
    encrypted_cache = _encrypted_cache_path()
    discarded = False
    for app_identifier in _identifiers(args.include_legacy):
        print(f"\n--- {app_identifier} ---")
        if not has_prior_key_material(AppInfo.SERVICE_NAME, app_identifier):
            print("  No key material found.")
            continue
        try:
            problem = private_key_error(AppInfo.SERVICE_NAME, app_identifier)
        except Exception as e:
            print(f"  Keychain could not be read ({e}). Nothing was discarded.")
            return 1
        if read_key_store(AppInfo.SERVICE_NAME, app_identifier) is not None and problem is None:
            print("  Private key opens. Leaving it in place.")
            continue
        if problem is None:
            print("  No key store to open. Leaving the passphrase in place.")
            continue
        if (
            app_identifier == AppInfo.APP_IDENTIFIER
            and os.path.exists(encrypted_cache)
            and not args.force
        ):
            print(f"  Encrypted cache exists at {encrypted_cache}.")
            print("  These keys are what open it. Re-run with --force to discard")
            print("  them anyway, which leaves that cache unreadable.")
            return 1
        print(f"  Private key does not open ({problem}).")
        if not args.yes:
            if not sys.stdin.isatty():
                print("  Re-run with --yes to discard it.")
                return 1
            answer = input("  Discard this key material? [y/N]: ")
            if answer.strip().lower() not in ("y", "yes"):
                print("  Left in place.")
                continue
        discard_key_material(AppInfo.SERVICE_NAME, app_identifier)
        discarded = True
        print("  Discarded. The plaintext cache was left in place.")
        print("  Start the app to generate new keys; it will encrypt that cache.")
    if not discarded:
        print("\nNothing was discarded.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    sub = parser.add_subparsers(dest="command")

    legacy_help = (
        f"Also cover legacy identifiers: "
        f"{', '.join(AppInfo.LEGACY_APP_IDENTIFIERS) or '(none)'}"
    )

    status = sub.add_parser("status", help="Report state; prints no secrets.")
    status.add_argument("--include-legacy", action="store_true", help=legacy_help)
    status.set_defaults(func=cmd_status)

    backup = sub.add_parser("backup", help="Write a full copy, passphrase included.")
    backup.add_argument("-o", "--output", help="File to write. Omit for the detected drive.")
    backup.add_argument("--stdout", action="store_true", help="Print instead of writing.")
    backup.add_argument("--include-legacy", action="store_true", help=legacy_help)
    backup.set_defaults(func=cmd_backup)

    reset = sub.add_parser(
        "reset",
        help="Discard key material whose private key does not open.",
    )
    reset.add_argument("--yes", action="store_true", help="Discard without asking.")
    reset.add_argument(
        "--force",
        action="store_true",
        help="Discard even when an encrypted cache still depends on these keys.",
    )
    reset.add_argument("--include-legacy", action="store_true", help=legacy_help)
    reset.set_defaults(func=cmd_reset)

    args = parser.parse_args()
    if not getattr(args, "func", None):
        # Bare invocation reports state -- the harmless default.
        args = parser.parse_args(["status"])
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
