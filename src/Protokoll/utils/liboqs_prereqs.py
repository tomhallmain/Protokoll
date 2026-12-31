"""Whether a source checkout can load or build liboqs, before the app imports.

This module imports nothing from the app. Importing the app imports the
encryptor, and that import builds liboqs when no shared library is present.
"""

import ctypes.util
import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path


def _liboqs_python_installed() -> bool:
    """Whether the ``oqs`` package is installed, found without importing it.

    Importing it is what starts the liboqs build.
    """
    return importlib.util.find_spec("oqs") is not None


def _liboqs_library_installed() -> bool:
    """A liboqs shared library already on disk, where liboqs-python looks.

    That is OQS_INSTALL_PATH, ~/_oqs, and the system library search path.
    """
    if sys.platform == "win32":
        names = ("oqs.dll", "liboqs.dll")
        subdirs = ("bin",)
    elif sys.platform == "darwin":
        names = ("liboqs.dylib",)
        subdirs = ("lib",)
    else:
        names = ("liboqs.so",)
        subdirs = ("lib", "lib64")
    roots = [Path.home() / "_oqs"]
    if os.environ.get("OQS_INSTALL_PATH"):
        roots.insert(0, Path(os.environ["OQS_INSTALL_PATH"]))
    return any(
        (root / subdir / name).is_file()
        for root in roots
        for subdir in subdirs
        for name in names
    ) or any(shutil.which(name) for name in names) or bool(ctypes.util.find_library("oqs"))


def _c_compiler_available() -> bool:
    """A C compiler CMake can use to build liboqs.

    A compiler on PATH counts. On Windows, so does a Visual Studio C++ install:
    Build Tools does not put cl.exe on PATH, and CMake finds it through the
    Visual Studio installer instead.
    """
    names = ("cl", "gcc", "clang", "cc") if sys.platform == "win32" else ("cc", "gcc", "clang")
    if any(shutil.which(name) for name in names):
        return True
    if sys.platform != "win32":
        return False
    vswhere = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
    vswhere = vswhere / "Microsoft Visual Studio" / "Installer" / "vswhere.exe"
    if not vswhere.is_file():
        return False
    found = subprocess.run(
        [str(vswhere), "-products", "*", "-requires",
         "Microsoft.VisualStudio.Component.VC.Tools.x86.x64", "-property", "installationPath"],
        capture_output=True, text=True,
    )
    return found.returncode == 0 and bool(found.stdout.strip())


def _missing_liboqs_build_tools() -> list:
    """git and CMake on PATH, and a C compiler CMake can invoke."""
    missing = [name for name in ("git", "cmake") if shutil.which(name) is None]
    if not _c_compiler_available():
        missing.append("a C compiler (cl, gcc, clang, or cc on PATH, or Visual Studio with the C++ workload)")
    return missing


def require_liboqs_or_build_tools() -> None:
    """Leave before the app imports, so it cannot create keys without liboqs.

    Applies only when liboqs-python is installed: without it the app uses the
    standard encryptor by design. A compiled build carries its own library, and
    the smoke test is allowed to run with or without one. ``__compiled__`` is
    this module's own: Nuitka sets it on each compiled module.
    """
    if "__compiled__" in globals() or "--smoke-test" in sys.argv[1:]:
        return
    if not _liboqs_python_installed():
        return
    if _liboqs_library_installed():
        return
    missing = _missing_liboqs_build_tools()
    if not missing:
        return
    print(
        "Protokoll needs liboqs before it creates encryption keys. "
        "No liboqs library was found, and these build tools are missing: "
        + ", ".join(missing)
        + ". Install them (Visual Studio Build Tools provides the compiler on Windows), "
        "or set OQS_INSTALL_PATH to an existing liboqs build, then start again.",
        file=sys.stderr,
    )
    sys.exit(1)
