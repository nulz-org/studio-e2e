"""Build and Windows registry helpers for the SAE J2534-1 mock PassThru DLL."""

from __future__ import annotations

import argparse
import contextlib
import shutil
import struct
import subprocess
import sys
from pathlib import Path
from typing import Literal

MOCK_PASSTHRU_DIR = Path(__file__).resolve().parent
MOCK_PASSTHRU_C = MOCK_PASSTHRU_DIR / "mock_passthru.c"
MOCK_PASSTHRU_DEF = MOCK_PASSTHRU_DIR / "mock_passthru.def"
_PASSTHRU_ROOT_SUBKEY = r"SOFTWARE\PassThruSupport.04.04"
_PASSTHRU_WOW64_DISPLAY_ROOT = r"HKLM\SOFTWARE\WOW6432Node\PassThruSupport.04.04"

_VSWHERE_CANDIDATES: tuple[Path, ...] = (
    Path(r"C:\Program Files (x86)\Microsoft Visual Studio\Installer\vswhere.exe"),
    Path(r"C:\Program Files\Microsoft Visual Studio\Installer\vswhere.exe"),
)

_VCVARS_REL_PATHS: tuple[str, ...] = (
    r"VC\Auxiliary\Build\vcvars32.bat",
    r"VC\Auxiliary\Build\vcvarsall.bat",
)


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


def _no_window_flags() -> int:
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
        creationflags=_no_window_flags(),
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


def _find_msvc_vcvars32() -> tuple[Path, tuple[str, ...]] | None:
    for root in _vswhere_roots() + _standard_vs_roots():
        vcvars32 = root / _VCVARS_REL_PATHS[0]
        if vcvars32.is_file():
            return (vcvars32, ())
        vcvarsall = root / _VCVARS_REL_PATHS[1]
        if vcvarsall.is_file():
            return (vcvarsall, ("x86",))
    return None


def _find_mingw32_gcc() -> Path | None:
    for name in ("i686-w64-mingw32-gcc", "i686-w64-mingw32-gcc.exe"):
        found = shutil.which(name)
        if found is not None and found:
            return Path(found)
    return None


def _find_host_cc_optional() -> Path | None:
    for name in ("cc", "clang", "gcc"):
        found = shutil.which(name)
        if found is not None and found:
            return Path(found)
    return None


def _find_host_cc() -> Path:
    cc = _find_host_cc_optional()
    if cc is None:
        raise RuntimeError("No POSIX C compiler found (tried cc, clang, gcc)")
    return cc


def has_compiler(target: Literal["auto", "win32-x86", "host"] = "auto") -> bool:
    """Return True if a C compiler is available for the requested build target."""
    effective = ("win32-x86" if sys.platform == "win32" else "host") if target == "auto" else target
    if effective == "win32-x86":
        return (
            sys.platform == "win32" and _find_msvc_vcvars32() is not None
        ) or _find_mingw32_gcc() is not None
    if effective == "host":
        return _find_host_cc_optional() is not None
    raise ValueError(f"Unsupported build target: {target!r}")


def _run_checked(cmd: list[str], *, cwd: Path) -> None:
    res = subprocess.run(  # noqa: S603
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
        creationflags=_no_window_flags(),
    )
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        raise RuntimeError(f"mock_passthru compilation failed (rc={res.returncode}): {detail}")


def _build_win32_msvc(src: Path, def_file: Path, out: Path, tmp_out: Path) -> bool:
    vc = _find_msvc_vcvars32()
    if vc is None:
        return False
    vcvars_path, vcvars_args = vc
    obj_path = out.with_name(f".{out.stem}.obj")
    lib_path = out.with_name(f".{out.stem}.lib")
    exp_path = out.with_name(f".{out.stem}.exp")
    bat_path = out.with_name(f".{out.stem}.build.cmd")
    vcvars_call = f'call "{vcvars_path}"'
    if vcvars_args:
        vcvars_call += " " + " ".join(vcvars_args)
    cl_cmd = (
        "cl.exe /nologo /O2 /W4 /WX /MT /LD /D_CRT_SECURE_NO_WARNINGS "
        f'/Fo:"{obj_path}" /Fe:"{tmp_out}" "{src}" '
        f'/link /DEF:"{def_file}" /IMPLIB:"{lib_path}" ws2_32.lib'
    )
    bat_path.write_text(
        "\r\n".join(("@echo off", f"{vcvars_call} || exit /b 1", cl_cmd)) + "\r\n",
        encoding="utf-8",
    )
    try:
        _run_checked(["cmd.exe", "/d", "/c", str(bat_path)], cwd=out.parent)
    finally:
        for artifact in (obj_path, lib_path, exp_path, bat_path):
            if artifact.exists():
                with contextlib.suppress(OSError):
                    artifact.unlink()
    return True


def _build_win32_mingw(src: Path, def_file: Path, out: Path, tmp_out: Path) -> bool:
    gcc = _find_mingw32_gcc()
    if gcc is None:
        return False
    _run_checked(
        [
            str(gcc),
            "-shared",
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-std=c99",
            "-Wl,--kill-at",
            "-o",
            str(tmp_out),
            str(src),
            str(def_file),
            "-lws2_32",
            "-static-libgcc",
        ],
        cwd=out.parent,
    )
    return True


def _build_host_shared(src: Path, out: Path, tmp_out: Path) -> None:
    cc = _find_host_cc()
    link_flag = "-dynamiclib" if sys.platform == "darwin" else "-shared"
    cmd = [
        str(cc),
        link_flag,
        "-std=c99",
        "-O2",
        "-fPIC",
        "-Wall",
        "-Wextra",
        "-Werror",
        "-fvisibility=hidden",
        "-pthread",
        "-o",
        str(tmp_out),
        str(src),
    ]
    _run_checked(cmd, cwd=out.parent)


def _build_win32_target(out: Path, tmp_out: Path) -> None:
    if not MOCK_PASSTHRU_DEF.is_file():
        raise FileNotFoundError(f"Mock PassThru def file not found: {MOCK_PASSTHRU_DEF}")
    built = False
    if sys.platform == "win32":
        built = _build_win32_msvc(MOCK_PASSTHRU_C, MOCK_PASSTHRU_DEF, out, tmp_out)
    if not built:
        built = _build_win32_mingw(MOCK_PASSTHRU_C, MOCK_PASSTHRU_DEF, out, tmp_out)
    if not built:
        raise RuntimeError(
            "No 32-bit Windows C compiler found "
            "(install MSVC x86 Build Tools or i686-w64-mingw32-gcc)"
        )
    bits = read_pe_bitness(tmp_out)
    if bits != 32:
        tmp_out.unlink(missing_ok=True)
        raise RuntimeError(f"Expected 32-bit PE DLL for mock_passthru, got {bits}-bit")


def build_mock_passthru(
    output_path: Path,
    *,
    target: Literal["auto", "win32-x86", "host"] = "auto",
) -> Path:
    """Compile ``mock_passthru.c`` as a 32-bit Win32 DLL or a native POSIX shared library."""
    if not MOCK_PASSTHRU_C.is_file():
        raise FileNotFoundError(f"Mock PassThru source not found: {MOCK_PASSTHRU_C}")
    out = Path(output_path).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    effective = ("win32-x86" if sys.platform == "win32" else "host") if target == "auto" else target

    if effective == "win32-x86":
        suffix = ".dll"
    elif effective == "host":
        suffix = ".dylib" if sys.platform == "darwin" else ".so"
    else:
        raise ValueError(f"Unsupported build target: {target!r}")

    tmp_out = out.with_name(f".{out.name}.tmp{suffix}")
    if tmp_out.exists():
        tmp_out.unlink()

    if effective == "win32-x86":
        _build_win32_target(out, tmp_out)
    else:
        _build_host_shared(MOCK_PASSTHRU_C, out, tmp_out)

    if not tmp_out.is_file():
        raise RuntimeError(f"Compiler did not produce {tmp_out}")
    tmp_out.replace(out)
    return out


def register_mock_passthru_registry(
    dll_path: Path,
    *,
    name: str = "NulzE2EMockPassThru",
    vendor: str = "nulz-e2e",
) -> str:
    """Register the 32-bit mock PassThru DLL under WOW6432Node\\PassThruSupport.04.04."""
    if sys.platform != "win32":
        raise OSError("Windows registry is only available on win32")
    import winreg  # noqa: PLC0415

    resolved = str(Path(dll_path).resolve())
    subkey_path = rf"{_PASSTHRU_ROOT_SUBKEY}\{name}"
    access = winreg.KEY_WRITE | winreg.KEY_WOW64_32KEY
    with winreg.CreateKeyEx(winreg.HKEY_LOCAL_MACHINE, subkey_path, 0, access) as key:
        winreg.SetValueEx(key, "FunctionLibrary", 0, winreg.REG_SZ, resolved)
        winreg.SetValueEx(key, "Name", 0, winreg.REG_SZ, name)
        winreg.SetValueEx(key, "Vendor", 0, winreg.REG_SZ, vendor)
        winreg.SetValueEx(key, "CAN", 0, winreg.REG_DWORD, 1)
        winreg.SetValueEx(key, "ISO15765", 0, winreg.REG_DWORD, 1)
        winreg.SetValueEx(key, "ISO9141", 0, winreg.REG_DWORD, 1)
        winreg.SetValueEx(key, "ISO14230", 0, winreg.REG_DWORD, 1)
    return rf"{_PASSTHRU_WOW64_DISPLAY_ROOT}\{name}"


def unregister_mock_passthru_registry(name: str = "NulzE2EMockPassThru") -> None:
    """Remove the mock PassThru DLL entry from WOW6432Node\\PassThruSupport.04.04."""
    if sys.platform != "win32":
        raise OSError("Windows registry is only available on win32")
    import winreg  # noqa: PLC0415

    subkey_path = rf"{_PASSTHRU_ROOT_SUBKEY}\{name}"
    with contextlib.suppress(FileNotFoundError):
        winreg.DeleteKeyEx(winreg.HKEY_LOCAL_MACHINE, subkey_path, winreg.KEY_WOW64_32KEY, 0)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Destination path for compiled mock PassThru library",
    )
    parser.add_argument(
        "--target",
        choices=("auto", "win32-x86", "host"),
        default="auto",
        help="Build target: 32-bit Win32 DLL, host POSIX shared library, or auto",
    )
    parser.add_argument(
        "--register-hklm",
        action="store_true",
        help="Register built DLL under HKLM\\SOFTWARE\\WOW6432Node\\PassThruSupport.04.04",
    )
    parser.add_argument(
        "--unregister-hklm",
        action="store_true",
        help="Remove mock DLL entry from HKLM\\SOFTWARE\\WOW6432Node\\PassThruSupport.04.04",
    )
    args = parser.parse_args(argv)

    if args.unregister_hklm:
        unregister_mock_passthru_registry()
        sys.stdout.write("status=PASS action=unregister-hklm\n")
        if args.output is None and not args.register_hklm:
            return 0

    if args.output is None:
        parser.error("--output is required unless only --unregister-hklm is specified")

    out = build_mock_passthru(args.output, target=args.target)
    msg = f"status=PASS output={out} bytes={out.stat().st_size}"
    if args.register_hklm:
        reg_key = register_mock_passthru_registry(out)
        msg = f"{msg} registry={reg_key}"
    sys.stdout.write(f"{msg}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
