"""Coverage INI generation, sitecustomize hook rendering, and SQLite shard checks."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

DEFAULT_COVERAGE_VERSION = "7.18.0"
LAYERS: tuple[str, ...] = ("unit", "qt", "e2e", "plugins")
EXCLUDE_PREFIX_ENV = "COVERAGE_HOOK_EXCLUDE_PREFIX"
GENERIC_PLUGIN_DIR_NAMES: frozenset[str] = frozenset(
    {"src", "lib", "plugin", "plugins", "app", "pkg", "package", "python"}
)

_ABI_PROBE_SCRIPT = (
    "import json, os, platform, sys, sysconfig; "
    "c = sys.implementation.cache_tag or sys.implementation.name; "
    "p = sysconfig.get_platform(); "
    "print(json.dumps({'abi_tag': f'{c}-{p}', 'cache_tag': c, 'platform_tag': p, "
    "'python_version': platform.python_version(), 'prefix': os.path.realpath(sys.prefix)}))"
)


@dataclass(frozen=True)
class PythonInfo:
    """Probed ABI, version, and virtualenv prefix of a Python interpreter."""

    abi_tag: str
    cache_tag: str
    platform_tag: str
    python_version: str
    prefix: str


def sanitize_token(value: str) -> str:
    """Sanitize a string into a safe path/identifier token."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", value.strip()).strip("-.") or "default"


def dedupe_strings(items: Sequence[str]) -> list[str]:
    """Return unique non-empty strings preserving order."""
    return list(dict.fromkeys(item for item in items if item))


def resolve_executable(name: str) -> str:
    """Resolve an executable on PATH or raise a clear RuntimeError."""
    resolved = shutil.which(name)
    if resolved is None:
        raise RuntimeError(f"Required executable {name!r} was not found on PATH.")
    return resolved


def clean_env(*, pythonpath: str | None = None) -> dict[str, str]:
    """Build a subprocess environment stripped of outer venv and startup-hook vars."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"COVERAGE_PROCESS_START", "VIRTUAL_ENV", "PYTHONHOME", EXCLUDE_PREFIX_ENV}
    }
    if pythonpath is not None:
        env["PYTHONPATH"] = pythonpath
    return env


def run_checked(
    cmd: Sequence[str], *, env: Mapping[str, str], cwd: Path | None = None, desc: str
) -> subprocess.CompletedProcess[str]:
    """Run a subprocess capturing output and raising RuntimeError on failure."""
    proc = subprocess.run(
        list(cmd), cwd=cwd, env=dict(env), capture_output=True, text=True, check=False
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"{desc} failed (rc={proc.returncode}):\n{proc.stdout}\n{proc.stderr}".rstrip()
        )
    return proc


def git_head_sha(repo_dir: Path | None) -> str | None:
    """Return full HEAD commit SHA for ``repo_dir`` or None if unavailable."""
    if repo_dir is None or not repo_dir.is_dir():
        return None
    git_bin = shutil.which("git")
    if git_bin is None:
        return None
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    proc = subprocess.run(
        [git_bin, "-C", str(repo_dir), "rev-parse", "HEAD"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.stdout.strip() or None if proc.returncode == 0 else None


def parse_plugin_dirs(raw_specs: Sequence[str]) -> dict[str, Path]:
    """Parse repeatable ``NAME=PATH`` plugin directory specifications."""
    result: dict[str, Path] = {}
    for spec in raw_specs:
        if "=" not in spec:
            raise ValueError(f"Invalid --plugin-dir {spec!r}; expected NAME=PATH.")
        raw_name, raw_path = spec.split("=", 1)
        name = raw_name.strip()
        if not name:
            raise ValueError(f"Invalid --plugin-dir {spec!r}; plugin name is empty.")
        resolved = Path(raw_path).expanduser().resolve()
        if not resolved.is_dir():
            raise ValueError(f"Plugin directory for {name!r} does not exist: {resolved}")
        result[name] = resolved
    return result


def probe_python(python_exe: Path) -> PythonInfo:
    """Query ``python_exe`` for its ABI, version, and real prefix."""
    proc = run_checked([str(python_exe), "-c", _ABI_PROBE_SCRIPT], env=clean_env(), desc="probe")
    parsed = json.loads(proc.stdout.strip())
    return PythonInfo(
        abi_tag=sanitize_token(str(parsed["abi_tag"]).lower()),
        cache_tag=str(parsed["cache_tag"]),
        platform_tag=str(parsed["platform_tag"]),
        python_version=str(parsed["python_version"]),
        prefix=str(parsed["prefix"]),
    )


def ensure_coverage_hook(
    python_exe: Path, cache_dir: Path, coverage_version: str = DEFAULT_COVERAGE_VERSION
) -> Path:
    """Prepare and return a cached ABI-keyed coverage hook dir for ``python_exe``."""
    info = probe_python(python_exe)
    hook_dir = cache_dir.expanduser().resolve() / "cov-hook" / info.abi_tag
    version_file = hook_dir / ".coverage-version"
    sitecustomize_file = hook_dir / "sitecustomize.py"
    expected_sc = render_sitecustomize(info.cache_tag, info.platform_tag)
    if (
        (hook_dir / "coverage").is_dir()
        and version_file.is_file()
        and version_file.read_text(encoding="utf-8").strip() == coverage_version
    ):
        if (
            not sitecustomize_file.is_file()
            or sitecustomize_file.read_text(encoding="utf-8") != expected_sc
        ):
            sitecustomize_file.write_text(expected_sc, encoding="utf-8")
        return hook_dir

    shutil.rmtree(hook_dir, ignore_errors=True)
    hook_dir.mkdir(parents=True, exist_ok=True)
    uv_cmd = [
        resolve_executable("uv"),
        "pip",
        "install",
        "--no-config",
        "--python",
        str(python_exe),
        "--target",
        str(hook_dir),
        f"coverage=={coverage_version}",
    ]
    try:
        run_checked(uv_cmd, env=clean_env(), desc=f"install coverage=={coverage_version}")
    except RuntimeError:
        shutil.rmtree(hook_dir, ignore_errors=True)
        raise
    sitecustomize_file.write_text(expected_sc, encoding="utf-8")
    version_file.write_text(f"{coverage_version}\n", encoding="utf-8")
    return hook_dir


def render_sitecustomize(cache_tag: str, platform_tag: str) -> str:
    """Render an ABI- and prefix-guarded ``sitecustomize.py`` startup hook."""
    return (
        "import os\n"
        "import sys\n"
        "import sysconfig\n\n"
        f"_EXPECTED_ABI = ({cache_tag!r}, {platform_tag!r})\n\n\n"
        "def _should_start() -> bool:\n"
        '    if not os.environ.get("COVERAGE_PROCESS_START"):\n'
        "        return False\n"
        "    current_abi = (\n"
        "        sys.implementation.cache_tag or sys.implementation.name,\n"
        "        sysconfig.get_platform(),\n"
        "    )\n"
        "    if current_abi != _EXPECTED_ABI:\n"
        "        return False\n"
        f'    excluded = os.environ.get("{EXCLUDE_PREFIX_ENV}", "")\n'
        "    if excluded:\n"
        "        cur_prefix = os.path.normcase(os.path.realpath(sys.prefix))\n"
        "        for item in excluded.split(os.pathsep):\n"
        "            if item and cur_prefix == os.path.normcase(os.path.realpath(item)):\n"
        "                return False\n"
        "    return True\n\n\n"
        "if _should_start():\n"
        "    try:\n"
        "        import coverage\n\n"
        "        coverage.process_startup()\n"
        "    except Exception:\n"
        "        pass\n"
    )


def validate_coverage_sqlite(path: Path) -> bool:
    """Return True if ``path`` is a readable, non-corrupt coverage.py SQLite file."""
    conn: sqlite3.Connection | None = None
    try:
        if not path.is_file() or path.stat().st_size <= 0:
            return False
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        cur = conn.cursor()
        schema = cur.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='coverage_schema'"
        ).fetchone()
        if schema is None or cur.execute("SELECT version FROM coverage_schema").fetchone() is None:
            return False
        quick = cur.execute("PRAGMA quick_check(1)").fetchone()
        return bool(quick and str(quick[0]).lower() == "ok")
    except (OSError, ValueError, sqlite3.Error):
        return False
    finally:
        if conn is not None:
            with contextlib.suppress(sqlite3.Error):
                conn.close()


def _both_seps(base: str, *parts: str) -> list[str]:
    cleaned = base.rstrip("/\\")
    if not cleaned:
        return []
    tp = ("/" + "/".join(parts)) if parts else ""
    tw = ("\\" + "\\".join(parts)) if parts else ""
    return dedupe_strings([cleaned.replace("\\", "/") + tp, cleaned.replace("/", "\\") + tw])


def _wild_pair(*suffixes: str) -> list[str]:
    return [p for suf in suffixes for p in (f"*/{suf}", f"*\\{suf.replace('/', chr(92))}")]


def _is_non_generic(name: str) -> bool:
    return bool(name) and name.lower() not in GENERIC_PLUGIN_DIR_NAMES


def _build_path_mappings(
    studio_dir: Path,
    plugin_dirs: Mapping[str, Path],
    recorded_studio_dirs: Sequence[str],
    recorded_plugin_dirs: Mapping[str, Sequence[str]],
) -> dict[str, list[str]]:
    mappings: dict[str, list[str]] = {
        "nulz": dedupe_strings(
            [
                str((studio_dir / "nulz").resolve()),
                *(p for r in recorded_studio_dirs for p in _both_seps(r, "nulz")),
                *_wild_pair("studio/nulz", "site-packages/nulz"),
            ]
        )
    }
    sdk_parts = ("packages", "nulz-studio-sdk", "src", "nulz_studio_sdk")
    sdk_dir = studio_dir.joinpath(*sdk_parts).resolve()
    if sdk_dir.is_dir():
        mappings["nulz_studio_sdk"] = dedupe_strings(
            [
                str(sdk_dir),
                *(p for r in recorded_studio_dirs for p in _both_seps(r, *sdk_parts)),
                *_wild_pair("/".join(sdk_parts), "site-packages/nulz_studio_sdk"),
            ]
        )
    for name, pdir in sorted(plugin_dirs.items()):
        resolved = pdir.resolve()
        wild_suffixes: list[str] = [f"plugins/{name}"]
        if _is_non_generic(name):
            wild_suffixes.insert(0, name)
        if resolved.name != name and _is_non_generic(resolved.name):
            wild_suffixes.append(resolved.name)
        key = f"plugin_{sanitize_token(name).replace('-', '_').replace('.', '_')}"
        mappings[key] = dedupe_strings(
            [
                str(resolved),
                *(p for r in recorded_plugin_dirs.get(name, ()) for p in _both_seps(r)),
                *_wild_pair(*wild_suffixes),
            ]
        )
    return mappings


def _build_plugin_collect_includes(
    studio_dir: Path,
    plugin_dirs: Mapping[str, Path],
) -> list[str]:
    nulz_dir = (studio_dir / "nulz").resolve()
    sdk_dir = (studio_dir / "packages" / "nulz-studio-sdk" / "src" / "nulz_studio_sdk").resolve()
    patterns: list[str] = [
        f"{nulz_dir}/*",
        *_wild_pair("studio/nulz/*", "site-packages/nulz/*", "nulz_studio_sdk/*"),
    ]
    if sdk_dir.is_dir():
        patterns.insert(1, f"{sdk_dir}/*")

    for name, pdir in sorted(plugin_dirs.items()):
        resolved = pdir.resolve()
        patterns.append(f"{resolved}/*")
        patterns.extend(_wild_pair(f"plugins/{name}/*"))
        if _is_non_generic(name):
            patterns.extend(_wild_pair(f"{name}/*"))
        if resolved.name != name and _is_non_generic(resolved.name):
            patterns.extend(_wild_pair(f"{resolved.name}/*"))
    return dedupe_strings(patterns)


def build_cov_ini(  # noqa: PLR0913
    studio_dir: Path,
    *,
    mode: Literal["collect", "report"],
    plugin_dirs: Mapping[str, Path] | None = None,
    data_file: Path | None = None,
    extra_omit: Sequence[str] = (),
    recorded_studio_dirs: Sequence[str] = (),
    recorded_plugin_dirs: Mapping[str, Sequence[str]] | None = None,
) -> str:
    """Generate a dynamic coverage.py INI configuration."""
    resolved = studio_dir.resolve()
    plugins = dict(plugin_dirs or {})
    nulz_dir = resolved / "nulz"
    sdk_dir = resolved / "packages" / "nulz-studio-sdk" / "src" / "nulz_studio_sdk"
    plugin_roots = [str(p.resolve()) for p in plugins.values()]
    canonical = [str(nulz_dir), *([str(sdk_dir)] if sdk_dir.is_dir() else []), *plugin_roots]

    omits = dedupe_strings(
        ["*/tests/*", "*/__pycache__/*", "*/nulz/plugins/starter_template/*", *extra_omit]
    )
    lines = ["[run]", "disable_warnings = no-data-collected, module-not-imported"]
    if mode == "collect":
        lines.extend(["parallel = true", "sigterm = true"])
    if data_file is not None:
        lines.append(f"data_file = {data_file.resolve()}")

    if mode == "collect" and plugins:
        includes = _build_plugin_collect_includes(resolved, plugins)
        lines.extend(["include =", *(f"    {pat}" for pat in includes)])
    else:
        sources = ["nulz", "nulz_studio_sdk"] if mode == "collect" else canonical
        lines.extend(["source =", *(f"    {s}" for s in dedupe_strings(sources))])

    lines.extend(["omit =", *(f"    {o}" for o in omits), "", "[paths]"])
    mappings = _build_path_mappings(
        resolved, plugins, recorded_studio_dirs, recorded_plugin_dirs or {}
    )
    for key, values in mappings.items():
        lines.extend([f"{key} =", *(f"    {v}" for v in values)])

    if mode == "report":
        report_block = ["", "[report]", "ignore_errors = true", "include ="]
        report_block.extend(f"    {r}/*" for r in dedupe_strings(canonical))
        lines.extend([*report_block, "", "[html]", "title = nulz studio coverage report"])
    return "\n".join(lines) + "\n"
