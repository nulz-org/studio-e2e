"""Cross-platform, zero-repo-pollution coverage runner for nulz studio and plugins."""

from __future__ import annotations

import argparse
import json
import os
import platform
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts._coverage_badges import (
    build_badges_from_json,
    build_badges_from_report,
    write_coverage_badges,
)
from scripts._coverage_ini import (
    DEFAULT_COVERAGE_VERSION,
    EXCLUDE_PREFIX_ENV,
    LAYERS,
    build_cov_ini,
    clean_env,
    dedupe_strings,
    ensure_coverage_hook,
    git_head_sha,
    parse_plugin_dirs,
    probe_python,
    resolve_executable,
    run_checked,
    sanitize_token,
    validate_coverage_sqlite,
)
from scripts._coverage_report import (
    AGGREGATE_SPECS,
    FullReport,
    GroupReport,
    ReportConfig,
    check_sha_consistency,
    discover_inputs,
    parse_coverage_json,
    sum_stats,
    write_report_outputs,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CACHE_DIR = REPO_ROOT / "tmp" / "cov-cache"
DEFAULT_OUT_DIR = REPO_ROOT / "artifacts" / "coverage"

_BASELINE_SCRIPT = (
    "import coverage, sys; "
    "cov = coverage.Coverage(config_file=sys.argv[1], data_file=sys.argv[2]); "
    "cov.start(); cov.stop(); cov.save()"
)


@dataclass(frozen=True)
class CollectConfig:
    """Options for collecting coverage for a single test layer."""

    layer: str
    studio_dir: Path
    out_dir: Path
    studio_python: Path | None = None
    vq_dir: Path | None = None
    plugin_dirs: dict[str, Path] = field(default_factory=dict)
    qpa_platform: str = "offscreen"
    artifacts_dir: Path | None = None
    pytest_targets: tuple[str, ...] = ()
    extra_pytest_args: tuple[str, ...] = ()
    coverage_version: str = DEFAULT_COVERAGE_VERSION
    cache_dir: Path = DEFAULT_CACHE_DIR
    label: str | None = None
    xvfb: bool = False
    allow_test_failure: bool = False
    keep_raw: bool = False


@dataclass(frozen=True)
class CollectResult:
    """Outputs and exit metadata produced by ``collect_layer``."""

    layer: str
    label: str
    coverage_path: Path | None
    meta_path: Path
    valid_files: int
    skipped_corrupt_files: int
    pytest_exit_code: int


@dataclass(frozen=True)
class _CovCtx:
    python_exe: Path
    hook_dir: Path
    rcfile: Path
    studio_dir: Path
    plugin_dirs: Mapping[str, Path]


def _run_cov_module(ctx: _CovCtx, *args: str, desc: str) -> None:
    run_checked(
        [str(ctx.python_exe), "-m", "coverage", *args],
        cwd=ctx.studio_dir,
        env=clean_env(pythonpath=str(ctx.hook_dir.resolve())),
        desc=desc,
    )


def run_coverage_combine(ctx: _CovCtx, input_files: Sequence[Path], output_file: Path) -> bool:
    """Combine valid coverage files into ``output_file`` without mutating inputs."""
    valid_inputs = [p for p in input_files if validate_coverage_sqlite(p)]
    if not valid_inputs:
        return False
    with tempfile.TemporaryDirectory(prefix="nulz-cov-combine-") as tmp_dir:
        stage = Path(tmp_dir).resolve()
        for idx, src in enumerate(valid_inputs):
            shutil.copy2(src, stage / f".coverage.{idx}")
        combined = stage / ".coverage"
        _run_cov_module(
            ctx,
            "combine",
            f"--rcfile={ctx.rcfile}",
            f"--data-file={combined}",
            str(stage),
            desc="coverage combine",
        )
        if not combined.is_file():
            raise RuntimeError(f"coverage combine did not produce {combined}")
        output_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(combined, output_file)
    return True


def _abspath_no_symlink(path: Path) -> Path:
    """Return an absolute path without resolving virtualenv Python symlinks."""
    return Path(os.path.abspath(path.expanduser()))  # noqa: PTH100


def _venv_python(venv_dir: Path) -> Path:
    candidates = (
        (venv_dir / "Scripts" / "python.exe", venv_dir / "bin" / "python")
        if sys.platform == "win32"
        else (venv_dir / "bin" / "python", venv_dir / "Scripts" / "python.exe")
    )
    for candidate in candidates:
        if candidate.is_file():
            return _abspath_no_symlink(candidate)
    return _abspath_no_symlink(candidates[0])


def resolve_target_python(layer: str, studio_dir: Path, studio_python: Path | None) -> Path:
    """Resolve the target Python executable used for ABI hook and execution."""
    if studio_python is not None:
        resolved = _abspath_no_symlink(studio_python)
        if not resolved.is_file():
            raise FileNotFoundError(f"--studio-python executable does not exist: {resolved}")
        return resolved

    venv_sub = Path(".venv") if layer == "unit" else Path("tmp") / "qt-test-env"
    candidate = _venv_python(studio_dir / venv_sub)
    if not candidate.is_file():
        hint = (
            "Run 'uv sync --frozen' inside studio_dir first."
            if layer == "unit"
            else "Pass --studio-python or prepare studio/tmp/qt-test-env first."
        )
        raise FileNotFoundError(f"studio Python not found at {candidate}. {hint}")
    return candidate


def _verify_pytest_available(python_exe: Path, layer: str) -> None:
    proc = subprocess.run(
        [str(python_exe), "-c", "import pytest"],
        env=clean_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        hint = (
            "Run 'uv sync --frozen' inside studio_dir or pass --studio-python "
            "with pytest installed."
            if layer == "unit"
            else "Prepare the studio Qt test environment (e.g. 'make _qt-env' in studio)."
        )
        raise RuntimeError(
            f"pytest is not installed in {python_exe}; required for '--layer {layer}'. {hint}"
        )


def _merge_pythonpath(prefix: Sequence[str], existing: str, suffix: Sequence[str]) -> str:
    return os.pathsep.join(
        dedupe_strings([*prefix, *(p for p in existing.split(os.pathsep) if p), *suffix])
    )


def _wrap_xvfb(cmd: list[str], *, enabled: bool) -> list[str]:
    if not enabled or not sys.platform.startswith("linux"):
        return cmd
    return [resolve_executable("xvfb-run"), "-a", "-s", "-screen 0 1600x1000x24", *cmd]


def _build_layer_commands(
    config: CollectConfig, studio_dir: Path, target_python: Path
) -> tuple[list[list[str]], Path]:
    extra = list(config.extra_pytest_args)
    if config.layer == "unit":
        sdk_dir = studio_dir / "packages" / "nulz-studio-sdk" / "tests"
        defaults = ["tests", *(["packages/nulz-studio-sdk/tests"] if sdk_dir.is_dir() else [])]
        targets = list(config.pytest_targets) or defaults
        base = [str(target_python), "-m", "pytest", "-q"]
        return [[*base, t, *extra] for t in targets], studio_dir
    if config.layer == "qt":
        targets = list(config.pytest_targets) or ["qt_tests"]
        return [
            _wrap_xvfb(
                [str(target_python), "-m", "pytest", "-q", *targets, *extra], enabled=config.xvfb
            )
        ], studio_dir
    if config.layer in {"e2e", "plugins"}:
        targets = list(config.pytest_targets) or [
            "suites" if config.layer == "e2e" else "plugin_suites"
        ]
        cmd = [
            resolve_executable("uv"),
            "run",
            "--frozen",
            "--no-sync",
            "pytest",
            "-q",
            *targets,
            f"--studio-dir={studio_dir}",
            f"--studio-python={target_python}",
            f"--qpa-platform={config.qpa_platform}",
        ]
        if config.layer == "plugins" and config.vq_dir is not None:
            cmd.append(f"--vq-dir={config.vq_dir.expanduser().resolve()}")
        if config.artifacts_dir is not None:
            cmd.append(f"--artifacts-dir={config.artifacts_dir.expanduser().resolve()}")
        cmd.extend(extra)
        return [_wrap_xvfb(cmd, enabled=config.xvfb)], REPO_ROOT
    raise ValueError(f"Unsupported layer: {config.layer!r}")


def _combine_exit_codes(codes: Sequence[int], *, has_extra_args: bool) -> int:
    if has_extra_args and codes and all(c in {0, 5} for c in codes) and any(c == 0 for c in codes):
        return 0
    return next((c for c in codes if c != 0), 0)


def _collect_shard_files(raw_dir: Path) -> tuple[list[Path], list[Path]]:
    valid: list[Path] = []
    corrupt: list[Path] = []
    for entry in sorted(raw_dir.iterdir()):
        if not entry.is_file() or (
            entry.name != ".coverage" and not entry.name.startswith(".coverage.")
        ):
            continue
        (valid if validate_coverage_sqlite(entry) else corrupt).append(entry)
    return valid, corrupt


def _configure_collect_env(
    config: CollectConfig,
    studio_dir: Path,
    hook_dir: Path,
    cov_ini: Path,
    target_prefix: str,
) -> dict[str, str]:
    run_env = clean_env()
    prefix = [str(studio_dir)] if config.layer in {"unit", "qt"} else []
    run_env["PYTHONPATH"] = _merge_pythonpath(
        prefix, run_env.get("PYTHONPATH", ""), [str(hook_dir)]
    )
    run_env["COVERAGE_PROCESS_START"] = str(cov_ini.resolve())
    e2e_venv = (REPO_ROOT / ".venv").resolve()
    if config.layer in {"e2e", "plugins"} and e2e_venv.is_dir():
        e2e_real = os.path.normcase(os.path.realpath(e2e_venv))
        target_real = os.path.normcase(os.path.realpath(target_prefix))
        if e2e_real != target_real:
            run_env[EXCLUDE_PREFIX_ENV] = str(e2e_venv)
    if config.layer == "qt":
        run_env["QT_QPA_PLATFORM"] = config.qpa_platform or "offscreen"
    return run_env


def collect_layer(config: CollectConfig) -> CollectResult:
    """Execute one test layer with process-startup coverage and combine valid shards."""
    if config.layer not in LAYERS:
        raise ValueError(f"Invalid layer {config.layer!r}; expected one of {LAYERS}.")
    studio_dir = config.studio_dir.expanduser().resolve()
    if not (studio_dir / "nulz").is_dir():
        raise ValueError(f"studio_dir does not contain 'nulz/': {studio_dir}")

    target_python = resolve_target_python(config.layer, studio_dir, config.studio_python)
    if config.layer in {"unit", "qt"}:
        _verify_pytest_available(target_python, config.layer)

    py_info = probe_python(target_python)
    hook_dir = ensure_coverage_hook(target_python, config.cache_dir, config.coverage_version)
    out_dir = config.out_dir.expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    output_name = sanitize_token(config.label or config.layer)
    raw_dir = out_dir / f".raw-{output_name}-{os.getpid()}"
    shutil.rmtree(raw_dir, ignore_errors=True)
    raw_dir.mkdir(parents=True, exist_ok=True)

    e2e_venv = (REPO_ROOT / ".venv").resolve()
    extra_omit = (
        [f"{e2e_venv}/*"] if config.layer in {"e2e", "plugins"} and e2e_venv.is_dir() else []
    )
    cov_ini = raw_dir / "cov.ini"
    cov_ini.write_text(
        build_cov_ini(
            studio_dir,
            mode="collect",
            plugin_dirs=config.plugin_dirs,
            data_file=raw_dir / ".coverage",
            extra_omit=extra_omit,
            recorded_studio_dirs=[str(studio_dir)],
        ),
        encoding="utf-8",
    )

    cmds, run_cwd = _build_layer_commands(config, studio_dir, target_python)
    run_env = _configure_collect_env(config, studio_dir, hook_dir, cov_ini, py_info.prefix)

    try:
        rcs = [
            int(subprocess.run(c, cwd=str(run_cwd), env=run_env, check=False).returncode)
            for c in cmds
        ]
        pytest_rc = _combine_exit_codes(rcs, has_extra_args=bool(config.extra_pytest_args))
        valid_shards, corrupt_shards = _collect_shard_files(raw_dir)
        for bad in corrupt_shards:
            sys.stderr.write(f"warning: skipping corrupt/empty coverage shard {bad.name}\n")

        dest = out_dir / f"{output_name}.coverage"
        coverage_path: Path | None = None
        if valid_shards:
            ctx = _CovCtx(target_python, hook_dir, cov_ini, studio_dir, config.plugin_dirs)
            if run_coverage_combine(ctx, valid_shards, dest):
                coverage_path = dest
        if coverage_path is None:
            dest.unlink(missing_ok=True)

        vq_resolved = config.vq_dir.expanduser().resolve() if config.vq_dir else None
        meta_doc = {
            "layer": config.layer,
            "label": output_name,
            "platform": f"{platform.system().lower()}-{platform.machine().lower()}",
            "python_version": py_info.python_version,
            "qpa_platform": config.qpa_platform if config.layer != "unit" else "",
            "timestamp_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "studio_sha": git_head_sha(studio_dir),
            "studio_e2e_sha": git_head_sha(REPO_ROOT),
            "vq_sha": git_head_sha(vq_resolved),
            "studio_dir": str(studio_dir),
            "plugin_dirs": {k: str(v.resolve()) for k, v in config.plugin_dirs.items()},
            "coverage_file": coverage_path.name if coverage_path else None,
            "valid_files": len(valid_shards),
            "skipped_corrupt_files": len(corrupt_shards),
            "pytest_exit_code": pytest_rc,
        }
        meta_path = out_dir / f"{output_name}.meta.json"
        meta_path.write_text(json.dumps(meta_doc, indent=2) + "\n", encoding="utf-8")
    finally:
        if not config.keep_raw:
            shutil.rmtree(raw_dir, ignore_errors=True)

    return CollectResult(
        layer=config.layer,
        label=output_name,
        coverage_path=coverage_path,
        meta_path=meta_path,
        valid_files=len(valid_shards),
        skipped_corrupt_files=len(corrupt_shards),
        pytest_exit_code=pytest_rc,
    )


def generate_report(config: ReportConfig) -> FullReport:
    """Combine collected coverage artifacts and emit requested reports."""
    studio_dir = config.studio_dir.expanduser().resolve()
    if not (studio_dir / "nulz").is_dir():
        raise ValueError(f"studio_dir does not contain a 'nulz/' package: {studio_dir}")

    inputs, discover_warnings = discover_inputs(config.inputs)
    if not inputs:
        raise RuntimeError("No valid .coverage inputs were discovered.")

    studio_head = git_head_sha(studio_dir)
    warnings = [*discover_warnings, *check_sha_consistency(inputs, studio_head_sha=studio_head)]
    for warn in warnings:
        sys.stderr.write(f"warning: {warn}\n")

    rec_studio = [i.studio_dir for i in inputs if i.studio_dir is not None and i.studio_dir]
    rec_plugins: dict[str, list[str]] = {}
    for inp in inputs:
        for pname, ppath in inp.plugin_dirs.items():
            rec_plugins.setdefault(pname, []).append(ppath)

    hook_dir = ensure_coverage_hook(config.report_python, config.cache_dir, config.coverage_version)
    groups: dict[str, GroupReport] = {}
    with tempfile.TemporaryDirectory(prefix="nulz-cov-report-") as tmp_dir:
        work = Path(tmp_dir).resolve()
        rcfile = work / "report.ini"
        rcfile.write_text(
            build_cov_ini(
                studio_dir,
                mode="report",
                plugin_dirs=config.plugin_dirs,
                recorded_studio_dirs=rec_studio,
                recorded_plugin_dirs=rec_plugins,
            ),
            encoding="utf-8",
        )
        ctx = _CovCtx(config.report_python, hook_dir, rcfile, studio_dir, config.plugin_dirs)
        baseline = work / "baseline.coverage"
        run_checked(
            [str(ctx.python_exe), "-c", _BASELINE_SCRIPT, str(rcfile), str(baseline)],
            cwd=studio_dir,
            env=clean_env(pythonpath=str(hook_dir.resolve())),
            desc="generate baseline coverage universe",
        )

        group_files: dict[str, Path] = {}
        for key, title, layer_tuple in AGGREGATE_SPECS:
            matched = [inp for inp in inputs if inp.layer in layer_tuple]
            if not matched:
                continue
            combined_path = work / f"{key}.coverage"
            run_coverage_combine(
                ctx, [baseline, *(i.coverage_path for i in matched)], combined_path
            )
            group_files[key] = combined_path
            tmp_json = work / f"{key}.json"
            _run_cov_module(
                ctx,
                "json",
                f"--rcfile={rcfile}",
                f"--data-file={combined_path}",
                "-o",
                str(tmp_json),
                desc=f"coverage json ({key})",
            )
            files_map = parse_coverage_json(
                json.loads(tmp_json.read_text(encoding="utf-8")), studio_dir, config.plugin_dirs
            )
            core_files = [f for f in files_map.values() if not f.rel_path.startswith("plugin:")]
            groups[key] = GroupReport(
                key=key,
                title=title,
                layers=layer_tuple,
                inputs_count=len(matched),
                raw=sum_stats(core_files),
                runtime_only=sum_stats([f for f in core_files if not f.is_packaging]),
                files=files_map,
            )

        if config.html_dir is not None and group_files:
            html_src = group_files.get("total") or next(iter(group_files.values()))
            html_dir = config.html_dir.expanduser().resolve()
            html_dir.mkdir(parents=True, exist_ok=True)
            _run_cov_module(
                ctx,
                "html",
                f"--rcfile={rcfile}",
                f"--data-file={html_src}",
                "-d",
                str(html_dir),
                desc="coverage html",
            )

    studio_shas = [*(i.studio_sha for i in inputs), studio_head]
    report = FullReport(
        generated_at_utc=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        studio_sha=next((s for s in studio_shas if s is not None and s), None),
        studio_e2e_sha=next(
            (i.studio_e2e_sha for i in inputs if i.studio_e2e_sha is not None), None
        ),
        vq_sha=next((i.vq_sha for i in inputs if i.vq_sha is not None), None),
        inputs=tuple(inputs),
        warnings=tuple(warnings),
        groups=groups,
    )
    write_report_outputs(config, report)
    if config.badges_dir is not None:
        write_coverage_badges(config.badges_dir, build_badges_from_report(report))
    return report


def _parse_extra_args(raw_str: str, repeated: Sequence[str] = ()) -> tuple[str, ...]:
    parsed = list(repeated)
    if raw_str.strip():
        parsed.extend(shlex.split(raw_str, posix=True))
    return tuple(parsed)


def _parse_layers_csv(raw: str) -> tuple[str, ...]:
    items = [part.strip() for part in raw.split(",") if part.strip()]
    if not items:
        raise ValueError("--layers must contain at least one layer.")
    for item in items:
        if item not in LAYERS:
            raise ValueError(f"Unknown layer {item!r} in --layers; expected subset of {LAYERS}.")
    return tuple(dict.fromkeys(items))


def _add_common_env_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--studio-dir", type=Path, required=True, help="Path to nulz studio repo")
    parser.add_argument("--studio-python", type=Path, default=None, help="Studio Python executable")
    parser.add_argument(
        "--plugin-dir",
        action="append",
        default=[],
        metavar="NAME=PATH",
        help="External plugin root",
    )
    parser.add_argument("--coverage-version", default=DEFAULT_COVERAGE_VERSION, help="coverage ver")
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR, help="Hook cache dir")


def _add_collect_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--vq-dir", type=Path, default=None, help="Path to nulz.vq checkout")
    parser.add_argument("--qpa-platform", default="offscreen", help="Qt QPA platform")
    parser.add_argument("--artifacts-dir", type=Path, default=None, help="E2E artifacts dir")
    parser.add_argument("--extra-pytest-args", default="", help="Extra pytest CLI arguments")
    parser.add_argument("--xvfb", action="store_true", help="Wrap Linux runs in xvfb-run")
    parser.add_argument("--allow-test-failure", action="store_true", help="Ignore pytest exit code")


def _add_report_output_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json-out", type=Path, default=None, help="Write summary JSON")
    parser.add_argument("--html-dir", type=Path, default=None, help="Write HTML coverage report")
    parser.add_argument("--markdown-out", type=Path, default=None, help="Write Markdown report")
    parser.add_argument(
        "--badges-dir",
        type=Path,
        default=None,
        help="Write Shields.io endpoint badge JSON files",
    )
    parser.add_argument("--update-readme", type=Path, default=None, help="Update README markers")
    parser.add_argument("--github-step-summary", action="store_true", help="Append step summary")


def build_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="measure_coverage.py",
        description="Universal multi-repo coverage collection and reporting for nulz studio.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_collect = sub.add_parser("collect", help="Collect coverage for one test layer")
    p_collect.add_argument("--layer", choices=LAYERS, required=True, help="Test layer to run")
    p_collect.add_argument("--out", type=Path, required=True, help="Output directory")
    _add_common_env_args(p_collect)
    _add_collect_args(p_collect)
    p_collect.add_argument(
        "--pytest-targets", nargs="+", default=[], help="Override pytest targets"
    )
    p_collect.add_argument("--pytest-arg", action="append", default=[], help="Verbatim pytest arg")
    p_collect.add_argument("--label", default=None, help="Output label (e.g. linux-e2e)")
    p_collect.add_argument("--keep-raw", action="store_true", help="Keep raw shards directory")

    p_report = sub.add_parser("report", help="Combine coverage datasets and generate reports")
    p_report.add_argument("inputs", nargs="+", type=Path, help="Coverage files or directories")
    _add_common_env_args(p_report)
    _add_report_output_args(p_report)

    p_run = sub.add_parser("run", help="Collect multiple layers and generate reports")
    p_run.add_argument("--layers", default=",".join(LAYERS), help="Comma-separated layers")
    p_run.add_argument("--out", type=Path, default=DEFAULT_OUT_DIR, help="Output directory")
    _add_common_env_args(p_run)
    _add_collect_args(p_run)
    _add_report_output_args(p_run)

    p_badges = sub.add_parser("badges", help="Generate Shields.io badge JSONs from coverage.json")
    p_badges.add_argument("coverage_json", type=Path, help="Path to coverage.json")
    p_badges.add_argument("--out", type=Path, required=True, help="Output badges directory")
    return parser


def _make_collect_config(
    args: argparse.Namespace,
    *,
    layer: str,
    out_dir: Path,
    studio_python: Path | None,
    plugin_dirs: dict[str, Path],
) -> CollectConfig:
    return CollectConfig(
        layer=layer,
        studio_dir=args.studio_dir,
        out_dir=out_dir,
        studio_python=studio_python,
        vq_dir=args.vq_dir,
        plugin_dirs=plugin_dirs,
        qpa_platform=str(args.qpa_platform),
        artifacts_dir=args.artifacts_dir,
        pytest_targets=tuple(getattr(args, "pytest_targets", ())),
        extra_pytest_args=_parse_extra_args(
            args.extra_pytest_args, getattr(args, "pytest_arg", ())
        ),
        coverage_version=str(args.coverage_version),
        cache_dir=args.cache_dir,
        label=getattr(args, "label", None),
        xvfb=bool(args.xvfb),
        allow_test_failure=bool(args.allow_test_failure),
        keep_raw=bool(getattr(args, "keep_raw", False)),
    )


def _run_report_from_args(
    args: argparse.Namespace,
    inputs: tuple[Path, ...],
    plugin_dirs: dict[str, Path],
    *,
    default_out: Path | None = None,
) -> FullReport:
    report_py = (
        _abspath_no_symlink(args.studio_python)
        if args.studio_python is not None
        else _abspath_no_symlink(Path(sys.executable))
    )
    report = generate_report(
        ReportConfig(
            inputs=inputs,
            studio_dir=args.studio_dir,
            plugin_dirs=plugin_dirs,
            report_python=report_py,
            coverage_version=str(args.coverage_version),
            cache_dir=args.cache_dir,
            json_out=args.json_out or (default_out / "coverage.json" if default_out else None),
            html_dir=args.html_dir or (default_out / "html" if default_out else None),
            markdown_out=args.markdown_out
            or (default_out / "coverage.md" if default_out else None),
            badges_dir=args.badges_dir or (default_out / "badges" if default_out else None),
            update_readme=args.update_readme,
            github_step_summary=bool(args.github_step_summary),
        )
    )
    total = report.groups.get("total")
    if total is not None:
        print(
            f"Coverage total: raw={total.raw.percent:.1f}% "
            f"({total.raw.covered}/{total.raw.statements}), "
            f"runtime_only={total.runtime_only.percent:.1f}% "
            f"({total.runtime_only.covered}/{total.runtime_only.statements})"
        )
    else:
        print(f"Generated coverage report for {len(report.groups)} group(s).")
    return report


def _print_collect_result(res: CollectResult) -> None:
    print(
        f"Collected {res.label} ({res.layer}): valid_shards={res.valid_files}, "
        f"skipped_corrupt={res.skipped_corrupt_files}, pytest_rc={res.pytest_exit_code}"
    )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint."""
    args = build_parser().parse_args(argv)
    if args.command == "badges":
        raw = json.loads(args.coverage_json.expanduser().resolve().read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"Expected JSON object in {args.coverage_json}")
        written = write_coverage_badges(args.out, build_badges_from_json(raw))
        print(f"Wrote {len(written)} badge files to {args.out}")
        return 0

    plugin_dirs = parse_plugin_dirs(args.plugin_dir)

    if args.command == "collect":
        cfg = _make_collect_config(
            args,
            layer=str(args.layer),
            out_dir=args.out,
            studio_python=args.studio_python,
            plugin_dirs=plugin_dirs,
        )
        res = collect_layer(cfg)
        _print_collect_result(res)
        return 0 if args.allow_test_failure else res.pytest_exit_code

    if args.command == "report":
        _run_report_from_args(args, tuple(args.inputs), plugin_dirs)
        return 0

    out_dir = args.out.expanduser().resolve()
    data_dir = out_dir / "data"
    first_nonzero = 0
    collected_metas: list[Path] = []
    for layer in _parse_layers_csv(str(args.layers)):
        cfg = _make_collect_config(
            args,
            layer=layer,
            out_dir=data_dir,
            studio_python=None if layer == "unit" else args.studio_python,
            plugin_dirs=plugin_dirs,
        )
        res = collect_layer(cfg)
        collected_metas.append(res.meta_path)
        _print_collect_result(res)
        if res.pytest_exit_code != 0 and first_nonzero == 0:
            first_nonzero = res.pytest_exit_code

    _run_report_from_args(args, tuple(collected_metas), plugin_dirs, default_out=out_dir)
    return 0 if args.allow_test_failure else first_nonzero


if __name__ == "__main__":
    raise SystemExit(main())
