"""Helpers and Nuitka arguments of build_exe.py, loaded by file path; nothing
is installed or compiled."""

import importlib.util
import os
import sys

import pytest

from src.Protokoll.utils import app_paths, smoke_test

_BUILD_EXE = app_paths.resource_path("build_exe.py")

pytestmark = pytest.mark.unit

BUILD_ID = "20261015-120000"


@pytest.fixture(scope="module")
def build_exe():
    spec = importlib.util.spec_from_file_location("build_exe_under_test", _BUILD_EXE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _args(build_exe):
    return build_exe._common_args("Protokoll.exe", "protokoll", "1.2.3", BUILD_ID)


def test_common_args(build_exe):
    args = _args(build_exe)
    assert "--onefile" in args and "--standalone" not in args
    assert "--output-filename=Protokoll.exe" in args
    assert "--include-distribution-metadata=keyring" in args
    assert "--product-name=Protokoll" in args
    assert "--product-version=1.2.3" in args
    assert "--file-version=1.2.3" in args
    assert any(BUILD_ID in a for a in args if a.startswith("--file-description="))
    assert f"--include-data-files={build_exe.BUILD_INFO_PATH}=build_info.json" in args
    assert f"--include-data-files={build_exe.VERSION_FILE}={build_exe.VERSION_FILE}" in args


def test_build_unpacks_to_its_own_folder_under_the_config_dir(build_exe):
    args = _args(build_exe)
    spec = build_exe._pop_option(args, "--onefile-tempdir-spec")
    assert spec == f"{{HOME}}/.protokoll/unpacked/protokoll-{BUILD_ID}"


def test_unpack_dir_is_where_the_config_manager_writes():
    """The unpack folder sits beside config.json in ~/.protokoll."""
    from pathlib import Path

    from src.Protokoll.utils.config_manager import ConfigManager

    assert ConfigManager().config_dir == Path(os.path.expanduser("~")) / ".protokoll"


def test_locale_ships_compiled_catalogs_only(build_exe):
    files = build_exe._locale_files()
    assert files
    assert all(f.endswith(".mo") for f in files)
    args = _args(build_exe)
    for f in files:
        assert f"--include-data-files={f}={f}" in args
    assert not any(a.endswith((".po", ".pot")) for a in args)


def test_locale_files_are_where_translations_look(build_exe):
    from src.Protokoll.utils.translations import I18N

    for f in build_exe._locale_files():
        assert os.path.isfile(os.path.join(os.path.dirname(I18N.localedir), f))


def test_entry_scripts_exist(build_exe):
    for _base, entry, _prefix, _target_args in build_exe.TARGETS:
        assert os.path.isfile(os.path.join(build_exe.REPO_ROOT, entry))


def test_gui_target_uses_the_pyqt6_plugin(build_exe):
    args = build_exe._gui_args()
    assert "--enable-plugin=pyqt6" in args
    assert not any("pyside6" in a.lower() for a in args)


def test_icon_is_the_one_the_app_loads(build_exe):
    assert build_exe.ICON_FILE == app_paths.ICON_FILE
    assert os.path.isfile(os.path.join(build_exe.REPO_ROOT, build_exe.ICON_FILE))
    args = _args(build_exe)
    assert f"--include-data-files={build_exe.ICON_FILE}={build_exe.ICON_FILE}" in args
    # Only Windows executables carry an icon; sys.platform is left alone here.
    icon_arg = f"--windows-icon-from-ico={os.path.join(build_exe.REPO_ROOT, build_exe.ICON_FILE)}"
    assert (icon_arg in args) == (sys.platform == "win32")


def test_build_without_oqs_leaves_it_out(build_exe):
    assert build_exe._oqs_args(sys.executable, with_oqs=False) == ["--nofollow-import-to=oqs"]


@pytest.mark.parametrize("version_info, ok", [((3, 11, 9), True), ((3, 12, 1), False), ((3, 10, 4), False)])
def test_python_version_check(build_exe, version_info, ok):
    if ok:
        build_exe._check_python(version_info)
    else:
        with pytest.raises(SystemExit):
            build_exe._check_python(version_info)


def test_app_version_is_numeric(build_exe):
    assert build_exe._app_version().replace(".", "").isdigit()


def test_bad_version_stops_the_build(build_exe, monkeypatch, tmp_path):
    (tmp_path / build_exe.VERSION_FILE).write_text("1.0-beta\n", encoding="utf-8")
    monkeypatch.setattr(build_exe, "REPO_ROOT", str(tmp_path))
    with pytest.raises(SystemExit):
        build_exe._app_version()


def test_version_module_loads_without_the_app(build_exe):
    module = build_exe._version_module()
    assert callable(module["source_state"])
    assert module["VERSION_FILE"] == build_exe.VERSION_FILE
    assert module["BUILD_INFO_FILE"] == os.path.basename(build_exe.BUILD_INFO_PATH)


def test_lock_has(build_exe, tmp_path):
    lock = tmp_path / "lock.txt"
    lock.write_text("PyQt6==6.9.1\nliboqs-python @ git+https://example.invalid/liboqs-python.git\n",
                    encoding="utf-8")
    assert build_exe._lock_has(str(lock), "pyqt6")
    assert build_exe._lock_has(str(lock), "liboqs_python")
    assert not build_exe._lock_has(str(lock), "keyring")


def test_smoke_test_env_is_the_apps_own(build_exe, monkeypatch, tmp_path):
    monkeypatch.setenv("PROTOKOLL_CACHE_DIR", "/real/cache")
    env = build_exe._smoke_test_env(str(tmp_path))
    expected = smoke_test.smoke_test_environment(str(tmp_path))
    assert set(expected) <= set(env)
    for name in ("HOME", "APPDATA", "LOCALAPPDATA", "PROTOKOLL_CACHE_DIR", "PROTOKOLL_KEY_BACKUP_DIR",
                 smoke_test.SCRATCH_DIR_ENV):
        assert env[name] == expected[name]


def test_copy_to_dist_replaces_a_folder_build(build_exe, monkeypatch, tmp_path):
    build_dir, dist_dir = tmp_path / "build", tmp_path / "dist"
    build_dir.mkdir()
    (build_dir / "Protokoll").write_bytes(b"exe")
    (dist_dir / "Protokoll").mkdir(parents=True)
    monkeypatch.setattr(build_exe, "BUILD_DIR", str(build_dir))
    monkeypatch.setattr(build_exe, "DIST_DIR", str(dist_dir))
    path = build_exe._copy_to_dist("Protokoll")
    assert os.path.isfile(path)


def test_memory_wait_plugin_is_passed_when_found(build_exe):
    args = build_exe._common_args("Protokoll.exe", "protokoll", "1.2.3", BUILD_ID, "/plugins/wait.py")
    assert build_exe._pop_option(args, "--user-plugin") == "/plugins/wait.py"


def test_no_memory_wait_plugin_passes_none(build_exe):
    assert not any(a.startswith("--user-plugin") for a in _args(build_exe))


class TestMemoryWaitLookup:
    @staticmethod
    def _no_tool(build_exe, monkeypatch, tools=None):
        """No variable, *tools* ({command: path}) as what shutil.which finds."""
        monkeypatch.delenv(build_exe.MEMORY_WAIT_PLUGIN_ENV, raising=False)
        monkeypatch.setattr(build_exe.shutil, "which", lambda name: (tools or {}).get(name))

    def test_the_variable_names_the_plugin(self, build_exe, monkeypatch, tmp_path):
        plugin = tmp_path / "nuitka_memory_wait.py"
        plugin.write_text("", encoding="utf-8")
        self._no_tool(build_exe, monkeypatch)
        monkeypatch.setenv(build_exe.MEMORY_WAIT_PLUGIN_ENV, str(plugin))
        assert build_exe._memory_wait_plugin() == str(plugin)

    def test_an_installed_tool_names_the_plugin(self, build_exe, monkeypatch, tmp_path):
        import subprocess

        plugin = tmp_path / "nuitka_memory_wait.py"
        plugin.write_text("", encoding="utf-8")
        self._no_tool(build_exe, monkeypatch, tools={"app-release": "/bin/app-release"})
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, stdout=f"{plugin}\n", stderr="")

        monkeypatch.setattr(build_exe.subprocess, "run", fake_run)
        assert build_exe._memory_wait_plugin() == str(plugin)
        assert calls == [["/bin/app-release", "--memory-wait-plugin"]]

    def test_no_plugin_anywhere_builds_without_it(self, build_exe, monkeypatch, caplog):
        self._no_tool(build_exe, monkeypatch)
        with caplog.at_level("WARNING", logger="build_exe"):
            assert build_exe._memory_wait_plugin() is None
        assert any("app-release" in message for message in caplog.messages)


def test_min_free_memory_reaches_nuitka(build_exe, monkeypatch):
    monkeypatch.delenv(build_exe.MIN_FREE_MEMORY_ENV, raising=False)
    assert build_exe._nuitka_env("12")[build_exe.MIN_FREE_MEMORY_ENV] == "12"
    assert build_exe.MIN_FREE_MEMORY_ENV not in build_exe._nuitka_env(None)


@pytest.mark.parametrize("value", ["0", "12", "2.5"])
def test_min_free_memory_accepts_gib(build_exe, value):
    assert build_exe._min_free_memory(value) == value


@pytest.mark.parametrize("value", ["-1", "lots", ""])
def test_min_free_memory_refuses_other_values(build_exe, value):
    with pytest.raises(SystemExit):
        build_exe._min_free_memory(value)


def test_min_free_memory_variable_is_the_one_the_plugin_reads(build_exe):
    # app-release's tests pin the plugin's side of this name.
    assert build_exe.MIN_FREE_MEMORY_ENV == "BUILD_MIN_FREE_MEMORY_GB"


@pytest.mark.parametrize("seconds, text", [
    (0, "0s"), (59.6, "1m 00s"), (125, "2m 05s"), (2 * 3600 + 5, "2h 00m 05s"),
])
def test_duration(build_exe, seconds, text):
    assert build_exe._duration(seconds) == text


def test_timed_logs_the_duration_of_a_step(build_exe, caplog):
    with caplog.at_level("INFO", logger="build_exe"):
        with build_exe._timed("Compiling"):
            pass
    assert caplog.messages[0] == "Compiling..."
    assert caplog.messages[-1].startswith("Compiling done in ")


def test_timed_logs_a_failed_step(build_exe, caplog):
    with caplog.at_level("INFO", logger="build_exe"):
        with pytest.raises(SystemExit):
            with build_exe._timed("Compiling"):
                raise SystemExit("broken")
    assert caplog.messages[-1].startswith("Compiling failed after ")


def test_build_requirements_leave_out_the_pathlib_backport():
    """The PyPI pathlib backport can shadow the standard library's in a build."""
    for name in ("requirements.txt", "requirements-build.txt"):
        with open(app_paths.resource_path(name), "r", encoding="utf-8") as f:
            names = [line.split("#")[0].strip().split(">")[0].split("=")[0].lower() for line in f]
        assert "pathlib" not in names, name


def test_package_data_files_leave_out_code(build_exe, tmp_path):
    package = tmp_path / "chardet"
    (package / "models").mkdir(parents=True)
    (package / "__pycache__").mkdir()
    for name in ("__init__.py", "_kernel.pyd", "models/idf.bin", "models/training_metadata.yaml",
                 "__pycache__/x.pyc", "py.typed"):
        (package / name).write_bytes(b"x")
    targets = [target for _source, target in build_exe._package_data_files(str(package), "chardet")]
    assert targets == ["chardet/models/idf.bin", "chardet/models/training_metadata.yaml", "chardet/py.typed"]


def test_chardet_data_is_bundled_file_by_file(build_exe):
    """Run against this interpreter's chardet; every data file it has is named."""
    import chardet

    args = build_exe._chardet_args(sys.executable)
    package_dir = os.path.dirname(os.path.abspath(chardet.__file__))
    expected = build_exe._package_data_files(package_dir, "chardet")
    assert args == [f"--include-data-files={source}={target}" for source, target in expected]

