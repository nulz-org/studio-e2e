"""Unit and integration tests for scripts/measure_coverage.py and scripts/_coverage_report.py."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from harness.app_launcher import build_isolated_env
from plugin_suites.vq import test_vq_rom_diagnostics_flash_mcp as vq_mod
from scripts import _coverage_ini as cov_ini
from scripts import _coverage_report as cov_report
from scripts import measure_coverage as mc


def _create_fake_studio(root: Path) -> Path:
    studio = root / "studio"
    nulz = studio / "nulz"
    (nulz / "qt_ui").mkdir(parents=True)
    (nulz / "plugins" / "starter_template").mkdir(parents=True)
    sdk = studio / "packages" / "nulz-studio-sdk" / "src" / "nulz_studio_sdk"
    sdk.mkdir(parents=True)

    (nulz / "__init__.py").write_text("VERSION = '1.0.0'\n", encoding="utf-8")
    (nulz / "core_mod.py").write_text(
        "def alpha(x: int) -> int:\n    if x > 0:\n        return x + 1\n    return x - 1\n",
        encoding="utf-8",
    )
    (nulz / "untested.py").write_text(
        "def never_called() -> int:\n    a = 10\n    b = 20\n    return a + b\n",
        encoding="utf-8",
    )
    (nulz / "package_macos.py").write_text(
        "def build_pkg() -> str:\n    return 'macos'\n",
        encoding="utf-8",
    )
    (nulz / "qt_ui" / "__init__.py").write_text("", encoding="utf-8")
    (nulz / "qt_ui" / "panel.py").write_text(
        "def render_panel(active: bool) -> str:\n"
        "    if active:\n"
        "        return 'on'\n"
        "    return 'off'\n",
        encoding="utf-8",
    )
    (nulz / "plugins" / "starter_template" / "plugin.py").write_text(
        "def template_entry() -> int:\n    return 0\n",
        encoding="utf-8",
    )
    (sdk / "__init__.py").write_text("PLUGIN_API_VERSION = '1.0'\n", encoding="utf-8")
    (sdk / "api.py").write_text(
        "def sdk_helper(flag: bool) -> int:\n    return 1 if flag else 0\n",
        encoding="utf-8",
    )
    return studio


@pytest.fixture(scope="module")
def shared_cov_cache(tmp_path_factory: pytest.TempPathFactory) -> Path:
    cache_dir = tmp_path_factory.mktemp("cov-cache")
    mc.ensure_coverage_hook(Path(sys.executable), cache_dir)
    return cache_dir


def test_validate_coverage_sqlite_handles_valid_empty_corrupt_and_non_coverage(
    tmp_path: Path,
    shared_cov_cache: Path,
) -> None:
    assert cov_report.validate_coverage_sqlite(tmp_path / "missing.coverage") is False

    empty = tmp_path / ".coverage.empty"
    empty.write_bytes(b"")
    assert cov_report.validate_coverage_sqlite(empty) is False

    corrupt = tmp_path / ".coverage.corrupt"
    corrupt.write_bytes(b"SQLite format 3\x00not-a-real-db-sigkill-truncated")
    assert cov_report.validate_coverage_sqlite(corrupt) is False

    wrong_schema = tmp_path / ".coverage.other"
    conn = sqlite3.connect(wrong_schema)
    try:
        conn.execute("CREATE TABLE other (id INTEGER)")
        conn.commit()
    finally:
        conn.close()
    assert cov_report.validate_coverage_sqlite(wrong_schema) is False

    hook_dir = mc.ensure_coverage_hook(Path(sys.executable), shared_cov_cache)
    valid = tmp_path / ".coverage.valid"
    env = {k: v for k, v in os.environ.items() if k != "COVERAGE_PROCESS_START"}
    env["PYTHONPATH"] = str(hook_dir)
    subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import coverage, sys; d = coverage.CoverageData(sys.argv[1]); "
                "d.add_lines({'/tmp/demo.py': [1]}); d.write()"
            ),
            str(valid),
        ],
        env=env,
        check=True,
    )
    assert cov_report.validate_coverage_sqlite(valid) is True


def test_ensure_coverage_hook_caches_by_abi_without_reinstalling(
    shared_cov_cache: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hook_dir = mc.ensure_coverage_hook(Path(sys.executable), shared_cov_cache)
    assert (hook_dir / "coverage").is_dir()
    assert (hook_dir / "sitecustomize.py").is_file()
    assert (hook_dir / ".coverage-version").read_text(
        encoding="utf-8"
    ).strip() == cov_report.DEFAULT_COVERAGE_VERSION
    assert "COVERAGE_PROCESS_START" in (hook_dir / "sitecustomize.py").read_text(encoding="utf-8")

    real_run = subprocess.run
    uv_calls: list[list[str]] = []

    def _spy_run(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if cmd and Path(cmd[0]).name.startswith("uv"):
            uv_calls.append(list(cmd))
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(cov_ini.subprocess, "run", _spy_run)
    hook_dir_again = mc.ensure_coverage_hook(Path(sys.executable), shared_cov_cache)
    assert hook_dir_again == hook_dir
    assert uv_calls == []


def test_build_cov_ini_collect_and_report_modes(tmp_path: Path) -> None:
    studio = _create_fake_studio(tmp_path)
    plugin_root = tmp_path / "vq" / "tools" / "nulz_vq_plugin"
    plugin_root.mkdir(parents=True)
    generic_plugin = tmp_path / "other" / "src"
    generic_plugin.mkdir(parents=True)

    # Without plugin_dirs, collect mode uses [run] source = nulz, nulz_studio_sdk.
    collect_core_ini = cov_report.build_cov_ini(
        studio,
        mode="collect",
        data_file=tmp_path / "raw" / ".coverage",
        extra_omit=["*/studio-e2e/.venv/*"],
        recorded_studio_dirs=[r"D:\a\studio-e2e\studio"],
    )
    assert "parallel = true" in collect_core_ini
    assert "sigterm = true" in collect_core_ini
    assert "source =\n" in collect_core_ini
    assert "    nulz\n" in collect_core_ini
    assert "    nulz_studio_sdk\n" in collect_core_ini
    assert "*/nulz/plugins/starter_template/*" in collect_core_ini
    assert "*/studio-e2e/.venv/*" in collect_core_ini
    assert "*/site-packages/nulz_studio_sdk" in collect_core_ini
    assert r"*\site-packages\nulz_studio_sdk" in collect_core_ini
    assert r"D:\a\studio-e2e\studio\nulz" in collect_core_ini

    # With plugin_dirs, collect mode switches to [run] include and filters generic basenames.
    collect_plugin_ini = cov_report.build_cov_ini(
        studio,
        mode="collect",
        plugin_dirs={"nulz.vq": plugin_root, "acme.demo": generic_plugin},
        data_file=tmp_path / "raw" / ".coverage",
    )
    assert "include =\n" in collect_plugin_ini
    assert "source =\n" not in collect_plugin_ini
    assert f"    {studio.resolve() / 'nulz'}/*\n" in collect_plugin_ini
    assert "    */studio/nulz/*\n" in collect_plugin_ini
    assert "    */site-packages/nulz/*\n" in collect_plugin_ini
    assert "    */nulz_studio_sdk/*\n" in collect_plugin_ini
    assert "    */nulz.vq/*\n" in collect_plugin_ini
    assert "    */plugins/nulz.vq/*\n" in collect_plugin_ini
    assert "    */nulz_vq_plugin/*\n" in collect_plugin_ini
    assert "    */acme.demo/*\n" in collect_plugin_ini
    assert "    */plugins/acme.demo/*\n" in collect_plugin_ini
    assert "*/src/*" not in collect_plugin_ini
    assert "    */src\n" not in collect_plugin_ini

    # Report mode keeps [run] source = <canonical roots>.
    report_ini = cov_report.build_cov_ini(
        studio,
        mode="report",
        plugin_dirs={"nulz.vq": plugin_root, "acme.demo": generic_plugin},
        recorded_studio_dirs=[r"D:\a\studio-e2e\studio"],
    )
    assert "parallel = true" not in report_ini
    assert "source =\n" in report_ini
    assert "[report]" in report_ini
    assert "ignore_errors = true" in report_ini
    assert f"{studio.resolve() / 'nulz'}/*" in report_ini
    assert f"{plugin_root.resolve()}/*" in report_ini
    assert "    */src\n" not in report_ini


def test_collect_layer_filters_corrupt_shards_and_propagates_exit_code(
    tmp_path: Path,
    shared_cov_cache: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    studio = _create_fake_studio(tmp_path)
    out_dir = tmp_path / "cov-out"

    def _fake_commands(
        config: mc.CollectConfig,
        studio_dir: Path,
        target_python: Path,
    ) -> tuple[list[list[str]], Path]:
        del config
        script = (
            "import os, pathlib, subprocess, sys; "
            "env = dict(os.environ); "
            f"env['PYTHONPATH'] = {str(studio_dir)!r} + os.pathsep + env.get('PYTHONPATH', ''); "
            "subprocess.run([sys.executable, '-c', 'import nulz.core_mod as c; c.alpha(1)'], "
            "env=env, check=True); "
            "raw = pathlib.Path(os.environ['COVERAGE_PROCESS_START']).parent; "
            "(raw / '.coverage.empty_sigkill').write_bytes(b''); "
            "(raw / '.coverage.trunc_sigkill').write_bytes(b'corrupt-bytes'); "
            "sys.exit(2)"
        )
        return [[str(target_python), "-c", script]], tmp_path

    monkeypatch.setattr(mc, "_build_layer_commands", _fake_commands)

    result = mc.collect_layer(
        mc.CollectConfig(
            layer="e2e",
            studio_dir=studio,
            out_dir=out_dir,
            studio_python=Path(sys.executable),
            cache_dir=shared_cov_cache,
            label="linux-e2e",
        )
    )
    assert result.pytest_exit_code == 2
    assert result.valid_files >= 1
    assert result.skipped_corrupt_files == 2
    assert result.coverage_path is not None and result.coverage_path.is_file()
    assert cov_report.validate_coverage_sqlite(result.coverage_path) is True

    meta = json.loads(result.meta_path.read_text(encoding="utf-8"))
    assert meta["layer"] == "e2e"
    assert meta["label"] == "linux-e2e"
    assert meta["valid_files"] >= 1
    assert meta["skipped_corrupt_files"] == 2
    assert meta["pytest_exit_code"] == 2
    assert meta["coverage_file"] == "linux-e2e.coverage"
    assert meta["python_version"]
    assert meta["timestamp_utc"].endswith("Z")

    rc_fail = mc.main(
        [
            "collect",
            "--layer",
            "e2e",
            "--studio-dir",
            str(studio),
            "--studio-python",
            sys.executable,
            "--out",
            str(tmp_path / "cli-fail"),
            "--cache-dir",
            str(shared_cov_cache),
        ]
    )
    assert rc_fail == 2

    rc_allow = mc.main(
        [
            "collect",
            "--layer",
            "e2e",
            "--studio-dir",
            str(studio),
            "--studio-python",
            sys.executable,
            "--out",
            str(tmp_path / "cli-allow"),
            "--cache-dir",
            str(shared_cov_cache),
            "--allow-test-failure",
        ]
    )
    assert rc_allow == 0


def test_report_aggregates_runtime_only_cross_os_paths_readme_and_step_summary(
    tmp_path: Path,
    shared_cov_cache: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    studio = _create_fake_studio(tmp_path)
    hook_dir = mc.ensure_coverage_hook(Path(sys.executable), shared_cov_cache)
    cov_env = {k: v for k, v in os.environ.items() if k != "COVERAGE_PROCESS_START"}
    cov_env["PYTHONPATH"] = str(hook_dir)

    data_root = tmp_path / "downloaded"
    (data_root / "linux").mkdir(parents=True)
    (data_root / "windows").mkdir(parents=True)

    def _write_dataset(
        subdir: Path,
        label: str,
        layer: str,
        lines_by_file: dict[str, list[int]],
        *,
        studio_sha: str,
        studio_dir_str: str,
        platform_name: str = "linux-x86_64",
    ) -> None:
        cov_path = subdir / f"{label}.coverage"
        subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import coverage, json, sys; d = coverage.CoverageData(sys.argv[1]); "
                    "d.add_lines(json.loads(sys.argv[2])); d.write()"
                ),
                str(cov_path),
                json.dumps(lines_by_file),
            ],
            env=cov_env,
            check=True,
        )
        meta = {
            "layer": layer,
            "label": label,
            "platform": platform_name,
            "python_version": "3.11.15",
            "qpa_platform": "offscreen",
            "timestamp_utc": "2026-12-27T01:00:00Z",
            "studio_sha": studio_sha,
            "studio_e2e_sha": "eeeeeeeeeeee",
            "vq_sha": "ffffffffffff",
            "studio_dir": studio_dir_str,
            "plugin_dirs": {},
            "coverage_file": cov_path.name,
            "valid_files": 3,
            "skipped_corrupt_files": 0,
            "pytest_exit_code": 0,
        }
        (subdir / f"{label}.meta.json").write_text(json.dumps(meta), encoding="utf-8")

    nulz_dir = studio.resolve() / "nulz"
    sdk_dir = studio.resolve() / "packages" / "nulz-studio-sdk" / "src" / "nulz_studio_sdk"

    _write_dataset(
        data_root / "linux",
        "linux-unit",
        "unit",
        {
            str(nulz_dir / "core_mod.py"): [1, 2, 3],
            str(nulz_dir / "package_macos.py"): [1, 2],
            str(sdk_dir / "api.py"): [1, 2],
        },
        studio_sha="aaaaaaaaaaaa111111111111",
        studio_dir_str=str(studio.resolve()),
    )
    _write_dataset(
        data_root / "linux",
        "linux-qt",
        "qt",
        {str(nulz_dir / "qt_ui" / "panel.py"): [1, 2, 3]},
        studio_sha="aaaaaaaaaaaa111111111111",
        studio_dir_str=str(studio.resolve()),
    )
    # Cross-OS Windows paths including site-packages SDK path.
    _write_dataset(
        data_root / "windows",
        "windows-e2e",
        "e2e",
        {
            r"D:\a\studio-e2e\studio\nulz\core_mod.py": [1, 2, 4],
            r"D:\a\studio-e2e\studio\tmp\qt-test-env\Lib\site-packages\nulz_studio_sdk\api.py": [
                1,
                2,
            ],
        },
        studio_sha="aaaaaaaaaaaa111111111111",
        studio_dir_str=r"D:\a\studio-e2e\studio",
        platform_name="windows-amd64",
    )
    _write_dataset(
        data_root / "linux",
        "linux-plugins",
        "plugins",
        {str(nulz_dir / "qt_ui" / "panel.py"): [1, 2, 4]},
        studio_sha="aaaaaaaaaaaa111111111111",
        studio_dir_str=str(studio.resolve()),
    )

    readme = tmp_path / "README.md"
    readme.write_text(
        "# Title\n\n"
        f"{cov_report.README_START_MARKER}\nold placeholder\n{cov_report.README_END_MARKER}\n\n"
        "Footer stays intact.\n",
        encoding="utf-8",
    )
    step_summary = tmp_path / "step_summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(step_summary))

    json_out = tmp_path / "report" / "coverage.json"
    md_out = tmp_path / "report" / "coverage.md"
    html_dir = tmp_path / "report" / "html"

    rc = mc.main(
        [
            "report",
            str(data_root),
            "--studio-dir",
            str(studio),
            "--cache-dir",
            str(shared_cov_cache),
            "--json-out",
            str(json_out),
            "--markdown-out",
            str(md_out),
            "--html-dir",
            str(html_dir),
            "--update-readme",
            str(readme),
            "--github-step-summary",
        ]
    )
    assert rc == 0
    assert json_out.is_file()
    assert md_out.is_file()
    assert (html_dir / "index.html").is_file()

    data = json.loads(json_out.read_text(encoding="utf-8"))
    groups = data["groups"]
    assert set(groups) == {
        "unit",
        "qt",
        "studio_self",
        "e2e_suites",
        "e2e_plugins",
        "e2e_all",
        "total",
    }
    # Consistent denominator across groups (untested.py included, starter_template omitted).
    total_stmts_raw = groups["total"]["raw"]["num_statements"]
    total_stmts_rt = groups["total"]["runtime_only"]["num_statements"]
    assert total_stmts_raw > total_stmts_rt
    for grp in groups.values():
        assert grp["raw"]["num_statements"] == total_stmts_raw
        assert grp["runtime_only"]["num_statements"] == total_stmts_rt
        assert "nulz/untested.py" in grp["files"]
        assert "nulz/plugins/starter_template/plugin.py" not in grp["files"]

    # Windows remapped line 4 of core_mod.py merged with Linux unit lines 1,2,3 -> 4/4!
    assert groups["total"]["files"]["nulz/core_mod.py"]["covered_lines"] == 4
    assert groups["total"]["files"]["nulz/qt_ui/panel.py"]["covered_lines"] == 4
    assert (
        groups["e2e_suites"]["files"]["packages/nulz-studio-sdk/src/nulz_studio_sdk/api.py"][
            "covered_lines"
        ]
        == 2
    )
    # Packaging-only file counted in raw, excluded from runtime_only.
    assert groups["unit"]["raw"]["covered_lines"] > groups["unit"]["runtime_only"]["covered_lines"]

    md_text = md_out.read_text(encoding="utf-8")
    assert "## Totals" in md_text
    assert "## Subsystem Breakdown" in md_text
    assert "## Lowest E2E Coverage Files (Runtime-Only)" in md_text
    assert "## Lowest Total Coverage Files (Runtime-Only)" in md_text
    assert "`nulz/untested.py`" in md_text
    assert "`nulz/package_macos.py`" in md_text
    assert "`nulz/qt_ui`" in md_text
    assert "`nulz_studio_sdk`" in md_text

    readme_after = readme.read_text(encoding="utf-8")
    assert "# Title" in readme_after
    assert "Footer stays intact." in readme_after
    assert "old placeholder" not in readme_after
    assert "nulz-org/studio@aaaaaaaaaaaa" in readme_after

    summary_text = step_summary.read_text(encoding="utf-8")
    assert "### Coverage Summary" in summary_text
    assert "Total (`unit + qt + e2e + plugins`)" in summary_text


def test_sha_consistency_warns_on_mismatched_studio_shas(tmp_path: Path) -> None:
    inp1 = cov_report.CollectedInput(
        coverage_path=tmp_path / "a.coverage",
        layer="unit",
        label="linux-unit",
        studio_sha="111111111111aaaa",
        skipped_corrupt_files=1,
    )
    inp2 = cov_report.CollectedInput(
        coverage_path=tmp_path / "b.coverage",
        layer="e2e",
        label="macos-e2e",
        studio_sha="222222222222bbbb",
    )
    warnings = cov_report.check_sha_consistency([inp1, inp2], studio_head_sha="333333333333cccc")
    assert any("disagree on studio_sha" in w for w in warnings)
    assert any("differs from collected studio_sha" in w for w in warnings)
    assert any("skipped 1 corrupt/empty" in w for w in warnings)


def test_update_readme_raises_when_markers_missing(tmp_path: Path) -> None:
    readme = tmp_path / "README.md"
    readme.write_text("# No markers here\n", encoding="utf-8")
    with pytest.raises(ValueError, match="COVERAGE_SUMMARY_START"):
        cov_report.update_readme_file(readme, "summary")


def test_cli_helper_validations_and_vq_pythonpath_preservation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValueError, match="expected NAME=PATH"):
        mc.parse_plugin_dirs(["missing-equals"])
    with pytest.raises(ValueError, match="does not exist"):
        mc.parse_plugin_dirs([f"vq={tmp_path / 'nope'}"])
    with pytest.raises(ValueError, match="Unknown layer"):
        mc._parse_layers_csv("unit,bogus")
    assert mc._parse_layers_csv("unit,qt,unit") == ("unit", "qt")
    assert mc._combine_exit_codes([0, 5], has_extra_args=True) == 0
    assert mc._combine_exit_codes([5, 5], has_extra_args=True) == 5
    assert mc._combine_exit_codes([0, 5], has_extra_args=False) == 5
    assert mc._parse_extra_args("-k foo", ("-ra", "--visual-mode", "sanity")) == (
        "-ra",
        "--visual-mode",
        "sanity",
        "-k",
        "foo",
    )

    # Verify plugin_suites/vq/_run_studio_python_json preserves existing PYTHONPATH entries.
    captured_env: dict[str, str] = {}

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_env.update(kwargs["env"])
        return subprocess.CompletedProcess(
            cmd, 0, stdout=f"{vq_mod._RESULT_MARKER}{json.dumps({'ok': True})}\n", stderr=""
        )

    hook_entry = str(tmp_path / "cov-hook")
    monkeypatch.setenv("PYTHONPATH", f"{hook_entry}{os.pathsep}{hook_entry}")
    monkeypatch.setenv("COVERAGE_PROCESS_START", str(tmp_path / "cov.ini"))
    monkeypatch.setenv("NULZ_TEST_STRIP", "1")
    monkeypatch.setattr(vq_mod.subprocess, "run", _fake_run)

    res = vq_mod._run_studio_python_json(tmp_path / "studio", Path(sys.executable), "print(1)", [])
    assert res == {"ok": True}
    pp_parts = captured_env["PYTHONPATH"].split(os.pathsep)
    assert pp_parts == [str(tmp_path / "studio"), str(vq_mod.REPO_ROOT), hook_entry]
    assert captured_env["COVERAGE_PROCESS_START"] == str(tmp_path / "cov.ini")
    assert "NULZ_TEST_STRIP" not in captured_env


def test_resolve_target_python_preserves_venv_symlink(tmp_path: Path) -> None:
    studio = _create_fake_studio(tmp_path)
    venv_bin = studio / "tmp" / "qt-test-env" / "bin"
    venv_bin.mkdir(parents=True)
    link_py = venv_bin / "python"
    try:
        link_py.symlink_to(Path(sys.executable))
    except OSError:
        pytest.skip("symlinks unavailable on this platform")  # ty: ignore[invalid-argument-type, too-many-positional-arguments]

    resolved_auto = mc.resolve_target_python("e2e", studio, None)
    assert resolved_auto == link_py
    assert resolved_auto.is_symlink()

    resolved_explicit = mc.resolve_target_python("e2e", studio, link_py)
    assert resolved_explicit == link_py
    assert resolved_explicit.is_symlink()


def test_collect_and_report_maps_unpacked_plugin_copy_to_canonical_source(
    tmp_path: Path,
    shared_cov_cache: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    studio = _create_fake_studio(tmp_path)
    # Canonical plugin lives under a generic 'src' folder; runtime runs an unpacked 'nulz.vq' copy.
    canonical_plugin = tmp_path / "vq_repo" / "src"
    canonical_plugin.mkdir(parents=True)
    plugin_code = (
        "def run_plugin(val: int) -> int:\n    if val > 0:\n        return val * 2\n    return 0\n"
    )
    (canonical_plugin / "plugin.py").write_text(plugin_code, encoding="utf-8")

    unpacked_plugin = tmp_path / "isolated_case" / "plugins" / "nulz.vq"
    unpacked_plugin.mkdir(parents=True)
    (unpacked_plugin / "plugin.py").write_text(plugin_code, encoding="utf-8")

    def _fake_commands(
        config: mc.CollectConfig,
        studio_dir: Path,
        target_python: Path,
    ) -> tuple[list[list[str]], Path]:
        del config
        child_code = (
            "import importlib.util, sys, nulz.core_mod as c; c.alpha(5); "
            "spec = importlib.util.spec_from_file_location('p', sys.argv[1]); "
            "mod = importlib.util.module_from_spec(spec); "
            "spec.loader.exec_module(mod); assert mod.run_plugin(7) == 14"
        )
        script = (
            "import os, subprocess, sys; "
            "env = dict(os.environ); "
            f"env['PYTHONPATH'] = {str(studio_dir)!r} + os.pathsep + env.get('PYTHONPATH', ''); "
            "subprocess.run([sys.executable, '-c', sys.argv[1], sys.argv[2]], env=env, check=True)"
        )
        return [
            [str(target_python), "-c", script, child_code, str(unpacked_plugin / "plugin.py")]
        ], tmp_path

    monkeypatch.setattr(mc, "_build_layer_commands", _fake_commands)

    out_dir = tmp_path / "plugin-cov"
    res = mc.collect_layer(
        mc.CollectConfig(
            layer="plugins",
            studio_dir=studio,
            out_dir=out_dir,
            studio_python=Path(sys.executable),
            plugin_dirs={"nulz.vq": canonical_plugin},
            cache_dir=shared_cov_cache,
            label="linux-plugins",
        )
    )
    assert res.pytest_exit_code == 0
    assert res.coverage_path is not None

    report = mc.generate_report(
        cov_report.ReportConfig(
            inputs=(out_dir,),
            studio_dir=studio,
            plugin_dirs={"nulz.vq": canonical_plugin},
            report_python=Path(sys.executable),
            cache_dir=shared_cov_cache,
        )
    )
    plugin_files = report.groups["e2e_plugins"].files
    assert "plugin:nulz.vq/plugin.py" in plugin_files
    assert plugin_files["plugin:nulz.vq/plugin.py"].stats.covered >= 3
    assert plugin_files["nulz/core_mod.py"].stats.covered >= 3


def test_build_parser_accepts_leading_dash_extra_pytest_args_with_equals(tmp_path: Path) -> None:
    parser = mc.build_parser()
    for raw_flag in ("-ra", "--lf", "--maxfail=1", "-k=foo"):
        ns = parser.parse_args(
            [
                "collect",
                "--layer",
                "e2e",
                "--studio-dir",
                str(tmp_path / "studio"),
                "--out",
                str(tmp_path / "out"),
                f"--extra-pytest-args={raw_flag}",
            ]
        )
        assert ns.extra_pytest_args == raw_flag
        assert mc._parse_extra_args(ns.extra_pytest_args) == (raw_flag,)


def test_stale_coverage_deleted_on_empty_collect_and_null_meta_never_resurrects(
    tmp_path: Path,
    shared_cov_cache: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    studio = _create_fake_studio(tmp_path)
    hook_dir = mc.ensure_coverage_hook(Path(sys.executable), shared_cov_cache)
    cov_env = cov_ini.clean_env(pythonpath=str(hook_dir))

    def _make_valid_cov(dest: Path, py_file: Path) -> None:
        subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import coverage, sys; d = coverage.CoverageData(sys.argv[1]); "
                    "d.add_lines({sys.argv[2]: [1]}); d.write()"
                ),
                str(dest),
                str(py_file),
            ],
            env=cov_env,
            check=True,
        )

    out_dir = tmp_path / "cov-out"
    out_dir.mkdir()
    stale_cov = out_dir / "linux-e2e.coverage"
    _make_valid_cov(stale_cov, studio / "nulz" / "core_mod.py")
    assert stale_cov.is_file()

    def _no_valid_shards(
        config: mc.CollectConfig,
        studio_dir: Path,
        target_python: Path,
    ) -> tuple[list[list[str]], Path]:
        del config, studio_dir
        script = (
            "import os, pathlib; "
            "raw = pathlib.Path(os.environ['COVERAGE_PROCESS_START']).parent; "
            "(raw / '.coverage.corrupt').write_bytes(b'broken')"
        )
        # Run without COVERAGE_PROCESS_START in a clean child so zero valid shards are emitted.
        outer = (
            "import os, pathlib, subprocess, sys; "
            "raw = pathlib.Path(os.environ['COVERAGE_PROCESS_START']).parent; "
            "(raw / '.coverage.corrupt').write_bytes(b'broken'); "
            "os._exit(0)"
        )
        del script
        return [[str(target_python), "-c", outer]], tmp_path

    monkeypatch.setattr(mc, "_build_layer_commands", _no_valid_shards)
    res = mc.collect_layer(
        mc.CollectConfig(
            layer="e2e",
            studio_dir=studio,
            out_dir=out_dir,
            studio_python=Path(sys.executable),
            cache_dir=shared_cov_cache,
            label="linux-e2e",
        )
    )
    assert res.coverage_path is None
    assert not stale_cov.exists()
    meta = json.loads(res.meta_path.read_text(encoding="utf-8"))
    assert meta["coverage_file"] is None

    # Stale .coverage beside a coverage_file=null meta must never be resurrected.
    manual_dir = tmp_path / "manual"
    manual_dir.mkdir()
    _make_valid_cov(manual_dir / "stale.coverage", studio / "nulz" / "core_mod.py")
    (manual_dir / "stale.meta.json").write_text(
        json.dumps({"layer": "e2e", "label": "stale", "coverage_file": None}),
        encoding="utf-8",
    )
    found_dir, warnings_dir = cov_report.discover_inputs([manual_dir])
    assert found_dir == []
    assert any("coverage_file=null" in w for w in warnings_dir)
    found_file, _ = cov_report.discover_inputs([manual_dir / "stale.coverage"])
    assert found_file == []

    # Verify `run` only reports datasets collected in the current run, ignoring stale data/ files.
    run_out = tmp_path / "run-out"
    run_data = run_out / "data"
    run_data.mkdir(parents=True)
    _make_valid_cov(run_data / "old-layer.coverage", studio / "nulz" / "package_macos.py")
    (run_data / "old-layer.meta.json").write_text(
        json.dumps(
            {
                "layer": "qt",
                "label": "old-layer",
                "coverage_file": "old-layer.coverage",
                "studio_sha": "000000000000stale",
            }
        ),
        encoding="utf-8",
    )

    def _run_e2e_cmd(
        config: mc.CollectConfig,
        studio_dir: Path,
        target_python: Path,
    ) -> tuple[list[list[str]], Path]:
        del config
        script = (
            "import os, subprocess, sys; "
            "env = dict(os.environ); "
            f"env['PYTHONPATH'] = {str(studio_dir)!r} + os.pathsep + env.get('PYTHONPATH', ''); "
            "subprocess.run([sys.executable, '-c', 'import nulz.core_mod as c; c.alpha(1)'], "
            "env=env, check=True)"
        )
        return [[str(target_python), "-c", script]], tmp_path

    monkeypatch.setattr(mc, "_build_layer_commands", _run_e2e_cmd)
    rc = mc.main(
        [
            "run",
            "--layers",
            "e2e",
            "--studio-dir",
            str(studio),
            "--studio-python",
            sys.executable,
            "--out",
            str(run_out),
            "--cache-dir",
            str(shared_cov_cache),
        ]
    )
    assert rc == 0
    report_json = json.loads((run_out / "coverage.json").read_text(encoding="utf-8"))
    assert "qt" not in report_json["groups"]
    assert [i["label"] for i in report_json["inputs"]] == ["e2e"]


def test_sitecustomize_guards_abi_mismatch_and_excluded_prefix(
    tmp_path: Path,
    shared_cov_cache: Path,
) -> None:
    studio = _create_fake_studio(tmp_path)
    hook_dir = mc.ensure_coverage_hook(Path(sys.executable), shared_cov_cache)
    sc_text = (hook_dir / "sitecustomize.py").read_text(encoding="utf-8")
    assert "_EXPECTED_ABI" in sc_text
    assert cov_ini.EXCLUDE_PREFIX_ENV in sc_text

    # 1. Mismatched ABI hook must NOT start coverage (and must not crash).
    bad_hook = tmp_path / "bad-abi-hook"
    bad_hook.mkdir()
    (bad_hook / "sitecustomize.py").write_text(
        cov_ini.render_sitecustomize("cpython-399", "fake-os-x86_64"),
        encoding="utf-8",
    )
    raw_bad = tmp_path / "raw-bad"
    raw_bad.mkdir()
    bad_ini = raw_bad / "cov.ini"
    bad_ini.write_text(
        cov_report.build_cov_ini(studio, mode="collect", data_file=raw_bad / ".coverage"),
        encoding="utf-8",
    )
    env_bad = cov_ini.clean_env(pythonpath=f"{studio}{os.pathsep}{bad_hook}")
    env_bad["COVERAGE_PROCESS_START"] = str(bad_ini)
    subprocess.run(
        [sys.executable, "-c", "import nulz.core_mod as c; c.alpha(1)"], env=env_bad, check=True
    )
    assert list(raw_bad.glob(".coverage.*")) == []

    # 2. Matching ABI + COVERAGE_HOOK_EXCLUDE_PREFIX == current sys.prefix must NOT start coverage.
    raw_excl = tmp_path / "raw-excl"
    raw_excl.mkdir()
    excl_ini = raw_excl / "cov.ini"
    excl_ini.write_text(
        cov_report.build_cov_ini(studio, mode="collect", data_file=raw_excl / ".coverage"),
        encoding="utf-8",
    )
    env_excl = cov_ini.clean_env(pythonpath=f"{studio}{os.pathsep}{hook_dir}")
    env_excl["COVERAGE_PROCESS_START"] = str(excl_ini)
    env_excl[cov_ini.EXCLUDE_PREFIX_ENV] = sys.prefix
    subprocess.run(
        [sys.executable, "-c", "import nulz.core_mod as c; c.alpha(1)"], env=env_excl, check=True
    )
    assert list(raw_excl.glob(".coverage.*")) == []

    # 3. Matching ABI + unrelated COVERAGE_HOOK_EXCLUDE_PREFIX MUST write a shard.
    env_allow = dict(env_excl)
    env_allow[cov_ini.EXCLUDE_PREFIX_ENV] = str(tmp_path / "other-venv")
    subprocess.run(
        [sys.executable, "-c", "import nulz.core_mod as c; c.alpha(1)"], env=env_allow, check=True
    )
    assert len(list(raw_excl.glob(".coverage.*"))) == 1

    # 4. _configure_collect_env sets COVERAGE_HOOK_EXCLUDE_PREFIX when target != .venv.
    cfg = mc.CollectConfig(layer="e2e", studio_dir=studio, out_dir=tmp_path / "o")
    env_cfg = mc._configure_collect_env(cfg, studio, hook_dir, excl_ini, str(tmp_path / "qt-venv"))
    if (mc.REPO_ROOT / ".venv").is_dir():
        assert env_cfg.get(cov_ini.EXCLUDE_PREFIX_ENV) == str((mc.REPO_ROOT / ".venv").resolve())


def test_exclude_prefix_survives_build_isolated_env_and_blocks_hook_leak(
    tmp_path: Path,
    shared_cov_cache: Path,
) -> None:
    assert not cov_ini.EXCLUDE_PREFIX_ENV.upper().startswith("NULZ_")
    studio = _create_fake_studio(tmp_path)
    hook_dir = mc.ensure_coverage_hook(Path(sys.executable), shared_cov_cache)
    raw_dir = tmp_path / "raw-isolated"
    raw_dir.mkdir()
    cov_file_ini = raw_dir / "cov.ini"
    cov_file_ini.write_text(
        cov_report.build_cov_ini(studio, mode="collect", data_file=raw_dir / ".coverage"),
        encoding="utf-8",
    )

    outer_env = cov_ini.clean_env(pythonpath=str(hook_dir))
    outer_env["COVERAGE_PROCESS_START"] = str(cov_file_ini)
    outer_env[cov_ini.EXCLUDE_PREFIX_ENV] = sys.prefix
    outer_env["NULZ_LEAKY_VAR"] = "must-be-stripped"

    isolated = build_isolated_env(
        tmp_path / "case",
        tmp_path / "case" / "handshake.json",
        studio_dir=studio,
        base_env=outer_env,
    )
    assert "NULZ_LEAKY_VAR" not in isolated
    assert isolated.get(cov_ini.EXCLUDE_PREFIX_ENV) == sys.prefix
    assert isolated.get("COVERAGE_PROCESS_START") == str(cov_file_ini)

    # Child process in the excluded prefix (e.g., mock CLI via sys.executable) emits 0 shards.
    subprocess.run([sys.executable, "-c", "x = 1"], env=isolated, check=True)
    assert list(raw_dir.glob(".coverage.*")) == []

    # Control: removing EXCLUDE_PREFIX_ENV proves the startup hook is active in isolated env.
    control_env = {k: v for k, v in isolated.items() if k != cov_ini.EXCLUDE_PREFIX_ENV}
    subprocess.run(
        [sys.executable, "-c", "import nulz.core_mod as c; c.alpha(1)"], env=control_env, check=True
    )
    assert len(list(raw_dir.glob(".coverage.*"))) == 1


def test_plugin_dir_preserves_studio_group_denominators_and_reports_plugins_separately(
    tmp_path: Path,
    shared_cov_cache: Path,
) -> None:
    studio = _create_fake_studio(tmp_path)
    plugin_root = tmp_path / "vq_repo" / "tools" / "nulz_vq_plugin"
    plugin_root.mkdir(parents=True)
    plugin_lines = "\n".join(
        [
            "def big_plugin_fn(n: int) -> int:",
            "    total = 0",
            *[f"    total += {i}" for i in range(1, 21)],
            "    return total + n",
        ]
    )
    plugin_file = plugin_root / "big_plugin.py"
    plugin_file.write_text(plugin_lines + "\n", encoding="utf-8")

    hook_dir = mc.ensure_coverage_hook(Path(sys.executable), shared_cov_cache)
    cov_env = cov_ini.clean_env(pythonpath=str(hook_dir))
    data_dir = tmp_path / "cov-inputs"
    data_dir.mkdir()

    def _write_layer(label: str, layer: str, lines_map: dict[str, list[int]]) -> None:
        cov_path = data_dir / f"{label}.coverage"
        subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import coverage, json, sys; d = coverage.CoverageData(sys.argv[1]); "
                    "d.add_lines(json.loads(sys.argv[2])); d.write()"
                ),
                str(cov_path),
                json.dumps(lines_map),
            ],
            env=cov_env,
            check=True,
        )
        (data_dir / f"{label}.meta.json").write_text(
            json.dumps(
                {
                    "layer": layer,
                    "label": label,
                    "studio_sha": "bbbbbbbbbbbb111111111111",
                    "studio_dir": str(studio.resolve()),
                    "plugin_dirs": {"nulz.vq": str(plugin_root.resolve())},
                    "coverage_file": cov_path.name,
                    "valid_files": 1,
                    "skipped_corrupt_files": 0,
                    "pytest_exit_code": 0,
                }
            ),
            encoding="utf-8",
        )

    nulz_dir = studio.resolve() / "nulz"
    _write_layer("linux-unit", "unit", {str(nulz_dir / "core_mod.py"): [1, 2, 3]})
    _write_layer(
        "linux-plugins",
        "plugins",
        {
            str(nulz_dir / "qt_ui" / "panel.py"): [1, 2, 3],
            str(plugin_file.resolve()): [1, 2, 3, 4],
        },
    )

    core_report = mc.generate_report(
        cov_report.ReportConfig(
            inputs=(data_dir,),
            studio_dir=studio,
            report_python=Path(sys.executable),
            cache_dir=shared_cov_cache,
        )
    )
    json_out = tmp_path / "with-plugin" / "coverage.json"
    md_out = tmp_path / "with-plugin" / "coverage.md"
    html_dir = tmp_path / "with-plugin" / "html"
    plugin_report = mc.generate_report(
        cov_report.ReportConfig(
            inputs=(data_dir,),
            studio_dir=studio,
            plugin_dirs={"nulz.vq": plugin_root},
            report_python=Path(sys.executable),
            cache_dir=shared_cov_cache,
            json_out=json_out,
            markdown_out=md_out,
            html_dir=html_dir,
        )
    )

    assert set(core_report.groups) == set(plugin_report.groups)
    for key in core_report.groups:
        assert plugin_report.groups[key].raw == core_report.groups[key].raw
        assert plugin_report.groups[key].runtime_only == core_report.groups[key].runtime_only

    assert cov_report.format_readme_snippet(plugin_report) == cov_report.format_readme_snippet(
        core_report
    )
    assert "plugin:nulz.vq/big_plugin.py" in plugin_report.groups["e2e_plugins"].files
    assert "plugin:nulz.vq/big_plugin.py" in plugin_report.groups["total"].files

    json_doc = json.loads(json_out.read_text(encoding="utf-8"))
    assert [p["plugin"] for p in json_doc["plugins"]] == ["nulz.vq"]
    assert json_doc["plugins"][0]["statements"] >= 20
    assert json_doc["plugins"][0]["groups"]["e2e_plugins"]["covered_lines"] == 4
    assert json_doc["plugins"][0]["groups"]["total"]["covered_lines"] == 4
    assert any(s["subsystem"] == "plugin:nulz.vq" for s in json_doc["subsystems"])

    md_text = md_out.read_text(encoding="utf-8")
    assert "## External Plugins" in md_text
    assert "`nulz.vq`" in md_text
    assert "`plugin:nulz.vq`" in md_text
    lowest_part = md_text.split("## Lowest E2E Coverage Files (Runtime-Only)", 1)[1]
    assert "plugin:nulz.vq/big_plugin.py" not in lowest_part

    summary_text = cov_report.format_step_summary(plugin_report)
    assert "#### External Plugins" in summary_text
    assert "`nulz.vq`" in summary_text
    assert any(html_dir.glob("*big_plugin*.html"))


def test_collect_unit_uses_studio_python_without_creating_studio_venv(
    tmp_path: Path,
    shared_cov_cache: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    studio = _create_fake_studio(tmp_path)
    (studio / "pyproject.toml").write_text(
        '[project]\nname = "fake-studio"\nversion = "0.0.0"\n',
        encoding="utf-8",
    )
    (studio / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    tests_dir = studio / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_alpha.py").write_text(
        "from nulz.core_mod import alpha\n\n"
        "def test_alpha_pos() -> None:\n    assert alpha(2) == 3\n",
        encoding="utf-8",
    )
    assert not (studio / ".venv").exists()

    out_dir = tmp_path / "unit-out"
    res = mc.collect_layer(
        mc.CollectConfig(
            layer="unit",
            studio_dir=studio,
            out_dir=out_dir,
            studio_python=Path(sys.executable),
            cache_dir=shared_cov_cache,
            label="custom-unit",
        )
    )
    assert res.pytest_exit_code == 0
    assert res.coverage_path is not None and res.coverage_path.is_file()
    assert res.valid_files >= 1
    assert not (studio / ".venv").exists()

    report = mc.generate_report(
        cov_report.ReportConfig(
            inputs=(out_dir,),
            studio_dir=studio,
            report_python=Path(sys.executable),
            cache_dir=shared_cov_cache,
        )
    )
    assert report.groups["unit"].files["nulz/core_mod.py"].stats.covered >= 3

    def _fail_import(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        del kwargs
        return subprocess.CompletedProcess(args[0], 1, stdout="", stderr="No module named pytest")

    monkeypatch.setattr(mc.subprocess, "run", _fail_import)
    with pytest.raises(RuntimeError, match="--layer unit"):
        mc._verify_pytest_available(Path(sys.executable), "unit")
    with pytest.raises(RuntimeError, match="--layer qt"):
        mc._verify_pytest_available(Path(sys.executable), "qt")
