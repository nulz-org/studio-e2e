"""Build and cache helpers for the native Win32 mock CLI launcher executable."""

from __future__ import annotations

import contextlib
import hashlib
import os
import platform
import re
import sys
import tempfile
import uuid
from pathlib import Path

from lab._win32_toolchain import (
    find_mingw_gcc,
    find_msvc_vcvars,
    read_pe_bitness,
    run_checked,
    run_msvc_cl,
)

WIN32_LAUNCHER_C: Path = Path(__file__).resolve().with_name("win32_launcher.c")

_BUILD_LABEL = "win32_launcher compilation"
_LAUNCHER_CACHE: dict[tuple[str, str], Path] = {}


def format_launch_file(python_executable: str | Path, script_path: str | Path) -> str:
    """Format the two-line UTF-8 ``.launch`` sibling configuration file."""
    py_text = str(python_executable)
    script_text = str(script_path)
    for label, value in (("python_executable", py_text), ("script_path", script_text)):
        if not value:
            raise ValueError(f"{label} must not be empty")
        if any(ch in value for ch in ("\r", "\n", "\x00")):
            raise ValueError(f"{label} must not contain control newlines or NUL bytes: {value!r}")
    return f"{py_text}\n{script_text}\n"


def has_win32_launcher_compiler() -> bool:
    """Return True if a compiler capable of building a Win32 PE executable is available."""
    return (sys.platform == "win32" and find_msvc_vcvars("any") is not None) or find_mingw_gcc(
        "any"
    ) is not None


def _build_with_msvc(src: Path, tmp_exe: Path, work_dir: Path) -> bool:
    vc = find_msvc_vcvars("any")
    if vc is None:
        return False
    obj_path = work_dir / f".{tmp_exe.stem}.obj"
    cl_cmd = (
        "cl.exe /nologo /O2 /W4 /WX /MT /D_CRT_SECURE_NO_WARNINGS "
        f'/Fo:"{obj_path}" /Fe:"{tmp_exe}" "{src}"'
    )
    run_msvc_cl(
        vcvars=vc,
        cl_cmd=cl_cmd,
        work_dir=work_dir,
        stem=tmp_exe.stem,
        extra_cleanup=(obj_path,),
        label=_BUILD_LABEL,
    )
    return True


def _build_with_mingw(src: Path, tmp_exe: Path, work_dir: Path) -> bool:
    gcc = find_mingw_gcc("any")
    if gcc is None:
        return False
    run_checked(
        [
            str(gcc),
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-o",
            str(tmp_exe),
            str(src),
            "-static-libgcc",
        ],
        cwd=work_dir,
        label=_BUILD_LABEL,
    )
    return True


def _is_valid_pe_exe(path: Path) -> bool:
    return path.is_file() and read_pe_bitness(path) in (32, 64)


def _sanitized_arch() -> str:
    raw = (platform.machine() or "unknown").lower()
    cleaned = re.sub(r"[^a-z0-9_]+", "_", raw).strip("_")
    return cleaned or "unknown"


def _compile_win32_launcher(tmp_exe: Path, cache_dir: Path) -> None:
    built = False
    if sys.platform == "win32":
        built = _build_with_msvc(WIN32_LAUNCHER_C, tmp_exe, cache_dir)
    if not built:
        built = _build_with_mingw(WIN32_LAUNCHER_C, tmp_exe, cache_dir)
    if not built:
        raise RuntimeError(
            "No Windows C compiler found for win32_launcher.c "
            "(install MSVC Build Tools or MinGW-w64 gcc)"
        )
    bits = read_pe_bitness(tmp_exe)
    if bits not in (32, 64):
        raise RuntimeError(f"Expected 32-bit or 64-bit PE executable, got {bits!r}")


def ensure_win32_launcher_exe() -> Path:
    """Compile (if not already cached) and return the native Win32 launcher ``.exe``."""
    if not WIN32_LAUNCHER_C.is_file():
        raise FileNotFoundError(f"Win32 launcher source not found: {WIN32_LAUNCHER_C}")
    digest = hashlib.sha256(WIN32_LAUNCHER_C.read_bytes()).hexdigest()[:16]
    arch = _sanitized_arch()
    cache_key = (digest, arch)

    in_proc = _LAUNCHER_CACHE.get(cache_key)
    if in_proc is not None and _is_valid_pe_exe(in_proc):
        return in_proc

    cache_dir = Path(tempfile.gettempdir()) / "nulz-e2e-mock-cli-launcher"
    cache_dir.mkdir(parents=True, exist_ok=True)
    target = cache_dir / f"mock-cli-launcher-{digest}-{arch}.exe"
    if _is_valid_pe_exe(target):
        _LAUNCHER_CACHE[cache_key] = target
        return target

    tmp_exe = cache_dir / f".mock-cli-launcher-{digest}-{os.getpid()}-{uuid.uuid4().hex[:8]}.exe"
    try:
        _compile_win32_launcher(tmp_exe, cache_dir)
        try:
            tmp_exe.replace(target)
        except OSError:
            if _is_valid_pe_exe(target):
                with contextlib.suppress(OSError):
                    tmp_exe.unlink()
            else:
                raise
    except Exception:
        with contextlib.suppress(OSError):
            tmp_exe.unlink()
        raise

    _LAUNCHER_CACHE[cache_key] = target
    return target


__all__ = [
    "WIN32_LAUNCHER_C",
    "ensure_win32_launcher_exe",
    "format_launch_file",
    "has_win32_launcher_compiler",
]
