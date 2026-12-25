"""Shared Win32 PE inspection, MSVC/MinGW-w64 discovery, and compile helpers."""

from __future__ import annotations

import contextlib
import shutil
import struct
import subprocess
import sys
from pathlib import Path
from typing import Literal

_VSWHERE_CANDIDATES: tuple[Path, ...] = (
    Path(r"C:\Program Files (x86)\Microsoft Visual Studio\Installer\vswhere.exe"),
    Path(r"C:\Program Files\Microsoft Visual Studio\Installer\vswhere.exe"),
)

_VCVARS_CANDIDATES: dict[str, tuple[tuple[str, tuple[str, ...]], ...]] = {
    "x86": (
        (r"VC\Auxiliary\Build\vcvars32.bat", ()),
        (r"VC\Auxiliary\Build\vcvarsall.bat", ("x86",)),
    ),
    "x64": (
        (r"VC\Auxiliary\Build\vcvars64.bat", ()),
        (r"VC\Auxiliary\Build\vcvarsall.bat", ("x64",)),
    ),
    "any": (
        (r"VC\Auxiliary\Build\vcvars64.bat", ()),
        (r"VC\Auxiliary\Build\vcvarsall.bat", ("x64",)),
        (r"VC\Auxiliary\Build\vcvars32.bat", ()),
        (r"VC\Auxiliary\Build\vcvarsall.bat", ("x86",)),
    ),
}

_MINGW_CANDIDATES: dict[str, tuple[str, ...]] = {
    "x86": ("i686-w64-mingw32-gcc", "i686-w64-mingw32-gcc.exe"),
    "x64": ("x86_64-w64-mingw32-gcc", "x86_64-w64-mingw32-gcc.exe"),
    "any": (
        "x86_64-w64-mingw32-gcc",
        "x86_64-w64-mingw32-gcc.exe",
        "i686-w64-mingw32-gcc",
        "i686-w64-mingw32-gcc.exe",
    ),
}


def read_pe_bitness(path: Path) -> int | None:
    """Inspect a Windows PE header and return 32 or 64, or None if unavailable."""
    result: int | None = None
    try:
        if path.is_file():
            with path.open("rb") as fh:
                dos = fh.read(64)
                if len(dos) >= 64 and dos[:2] == b"MZ":
                    pe_offset = struct.unpack_from("<I", dos, 0x3C)[0]
                    fh.seek(pe_offset)
                    sig_and_hdr = fh.read(6)
                    if len(sig_and_hdr) >= 6 and sig_and_hdr[:4] == b"PE\x00\x00":
                        machine = struct.unpack_from("<H", sig_and_hdr, 4)[0]
                        if machine == 0x014C:
                            result = 32
                        elif machine in (0x8664, 0xAA64):
                            result = 64
    except OSError:
        return None
    return result


def no_window_flags() -> int:
    """Return ``CREATE_NO_WINDOW`` on Windows and ``0`` elsewhere."""
    if sys.platform == "win32":
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
    return 0


def _find_vswhere() -> Path | None:
    found = shutil.which("vswhere.exe") or shutil.which("vswhere")
    if found is not None and found:
        return Path(found)
    for cand in _VSWHERE_CANDIDATES:
        if cand.is_file():
            return cand
    return None


def _vswhere_roots() -> list[Path]:
    vswhere = _find_vswhere()
    if vswhere is None:
        return []
    proc = subprocess.run(  # noqa: S603
        [
            str(vswhere),
            "-latest",
            "-products",
            "*",
            "-requires",
            "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
            "-property",
            "installationPath",
        ],
        capture_output=True,
        text=True,
        check=False,
        creationflags=no_window_flags(),
    )
    if proc.returncode != 0:
        return []
    return [Path(raw) for line in proc.stdout.splitlines() if (raw := line.strip())]


def _standard_vs_roots() -> list[Path]:
    roots: list[Path] = []
    for year in ("2022", "2019"):
        for edition in ("Enterprise", "Professional", "Community", "BuildTools"):
            for base in (r"C:\Program Files", r"C:\Program Files (x86)"):
                cand = Path(rf"{base}\Microsoft Visual Studio\{year}\{edition}")
                if cand.is_dir():
                    roots.append(cand)
    return roots


def find_msvc_vcvars(
    arch: Literal["x86", "x64", "any"] = "any",
) -> tuple[Path, tuple[str, ...]] | None:
    """Locate an MSVC ``vcvars*.bat`` script and optional arch argument."""
    candidates = _VCVARS_CANDIDATES.get(arch)
    if candidates is None:
        raise ValueError(f"Unsupported MSVC arch: {arch!r}")
    for root in _vswhere_roots() + _standard_vs_roots():
        for rel_path, vcvars_args in candidates:
            cand = root / rel_path
            if cand.is_file():
                return (cand, vcvars_args)
    return None


def find_mingw_gcc(arch: Literal["x86", "x64", "any"] = "any") -> Path | None:
    """Locate an explicit MinGW-w64 cross/native GCC executable (never bare ``gcc``)."""
    candidates = _MINGW_CANDIDATES.get(arch)
    if candidates is None:
        raise ValueError(f"Unsupported MinGW-w64 arch: {arch!r}")
    for name in candidates:
        found = shutil.which(name)
        if found is not None and found:
            return Path(found)
    return None


def run_checked(cmd: list[str], *, cwd: Path, label: str) -> None:
    """Execute a subprocess without a console window and raise ``RuntimeError`` on failure."""
    res = subprocess.run(  # noqa: S603
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
        creationflags=no_window_flags(),
    )
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        raise RuntimeError(f"{label} failed (rc={res.returncode}): {detail}")


def run_msvc_cl(  # noqa: PLR0913
    *,
    vcvars: tuple[Path, tuple[str, ...]],
    cl_cmd: str,
    work_dir: Path,
    stem: str,
    extra_cleanup: tuple[Path, ...] = (),
    label: str,
) -> None:
    """Invoke ``cl.exe`` via a temporary ``.build.cmd`` wrapper and clean up build artifacts."""
    vcvars_path, vcvars_args = vcvars
    bat_path = work_dir / f".{stem}.build.cmd"
    vcvars_call = f'call "{vcvars_path}"'
    if vcvars_args:
        vcvars_call += " " + " ".join(vcvars_args)
    bat_path.write_text(
        "\r\n".join(("@echo off", f"{vcvars_call} || exit /b 1", cl_cmd)) + "\r\n",
        encoding="utf-8",
    )
    try:
        run_checked(["cmd.exe", "/d", "/c", str(bat_path)], cwd=work_dir, label=label)
    finally:
        for artifact in (*extra_cleanup, bat_path):
            if artifact.exists():
                with contextlib.suppress(OSError):
                    artifact.unlink()


__all__ = [
    "find_mingw_gcc",
    "find_msvc_vcvars",
    "no_window_flags",
    "read_pe_bitness",
    "run_checked",
    "run_msvc_cl",
]
