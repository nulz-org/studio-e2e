"""Standalone unit tests for coverage badge generation and orphan branch publishing."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

from scripts import _coverage_badges as cov_badges
from scripts import _coverage_report as cov_report
from scripts import measure_coverage
from scripts import publish_coverage_branch as pub

REPO_ROOT = Path(__file__).resolve().parents[1]

_ALL_REQUIRED_LABELS: tuple[str, ...] = (
    "linux-unit",
    "linux-qt",
    "linux-e2e",
    "macos-e2e",
    "macos-plugins",
    "windows-e2e",
    "windows-ui-e2e",
    "windows-plugins",
    "linux-plugins",
)


def _sample_inputs(
    *,
    studio_sha: str,
    studio_e2e_sha: str,
    vq_sha: str,
    timestamp_utc: str = "2026-12-30T10:30:00Z",
    labels: tuple[str, ...] = _ALL_REQUIRED_LABELS,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for label in labels:
        layer = (
            "unit"
            if label == "linux-unit"
            else "qt"
            if label == "linux-qt"
            else "plugins"
            if "plugins" in label
            else "e2e"
        )
        rows.append(
            {
                "coverage_path": f"/work/runner/{label}.coverage",
                "meta_path": f"/work/runner/{label}.meta.json",
                "layer": layer,
                "label": label,
                "timestamp_utc": timestamp_utc,
                "studio_sha": studio_sha,
                "studio_e2e_sha": studio_e2e_sha,
                "vq_sha": vq_sha if layer == "plugins" else None,
                "valid_files": 58 if label == "linux-unit" else 10,
                "skipped_corrupt_files": 1 if label == "linux-unit" else 0,
                "pytest_exit_code": 0,
            }
        )
    return rows


def _sample_coverage_json(
    *,
    generated_at_utc: str = "2026-12-30T10:58:44Z",
    studio_sha: str = "6206046c74259a81d5cd7959e47e32e3c8574401",
    studio_e2e_sha: str = "01d6841e1ecd3a098f328922e008ca8c1c8daeaf",
    vq_sha: str = "3f3a3d9709b16dc34875925734647fb8bb77e6a4",
    total_covered: int = 87892,
    input_timestamp_utc: str = "2026-12-30T10:30:00Z",
    labels: tuple[str, ...] = _ALL_REQUIRED_LABELS,
) -> dict[str, Any]:
    def _stats(covered: int, stmts: int) -> dict[str, Any]:
        pct = round((covered / stmts) * 100.0, 2) if stmts > 0 else 0.0
        return {
            "covered_lines": covered,
            "num_statements": stmts,
            "missing_lines": stmts - covered,
            "excluded_lines": 0,
            "percent_covered": pct,
        }

    return {
        "generated_at_utc": generated_at_utc,
        "studio_sha": studio_sha,
        "studio_e2e_sha": studio_e2e_sha,
        "vq_sha": vq_sha,
        "warnings": ["Input 'linux-unit' (unit) skipped 1 corrupt/empty .coverage shard(s)."],
        "inputs": _sample_inputs(
            studio_sha=studio_sha,
            studio_e2e_sha=studio_e2e_sha,
            vq_sha=vq_sha,
            timestamp_utc=input_timestamp_utc,
            labels=labels,
        ),
        "groups": {
            "unit": {
                "raw": _stats(49803, 99286),
                "runtime_only": _stats(49072, 98113),
            },
            "qt": {
                "raw": _stats(64252, 99286),
                "runtime_only": _stats(64252, 98113),
            },
            "studio_self": {
                "raw": _stats(83760, 99286),
                "runtime_only": _stats(83029, 98113),
            },
            "e2e_suites": {
                "raw": _stats(75776, 99286),
                "runtime_only": _stats(75776, 98113),
            },
            "e2e_plugins": {
                "raw": _stats(41966, 99286),
                "runtime_only": _stats(41966, 98113),
            },
            "e2e_all": {
                "raw": _stats(76377, 99286),
                "runtime_only": _stats(76377, 98113),
            },
            "total": {
                "raw": _stats(total_covered, 99286),
                "runtime_only": _stats(87161, 98113),
            },
        },
        "subsystems": [{"subsystem": "nulz (core)", "files": 85, "statements": 20426}],
        "plugins": [],
    }


def _sample_markdown(
    *,
    generated_at_utc: str = "2026-12-30T10:58:44Z",
    studio_sha: str = "6206046c7425",
    total_pct: str = "88.5%",
) -> str:
    return (
        "# nulz studio Coverage Report\n\n"
        f"- **Generated (UTC):** `{generated_at_utc}`\n"
        f"- **studio SHA:** `{studio_sha}`\n\n"
        f"Total: {total_pct}\n"
    )


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo_with_bare_remote(tmp_path: Path) -> tuple[Path, Path]:
    bare = tmp_path / "remote.git"
    bare.mkdir()
    _git(bare, "init", "--bare")

    repo = tmp_path / "local"
    repo.mkdir()
    _git(repo, "init", "-b", "master")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "README.md").write_text("# local master\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init master")
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-u", "origin", "master")
    return repo, bare


@pytest.mark.parametrize(
    ("percent", "expected"),
    [
        (None, "lightgrey"),
        (0.0, "red"),
        (34.9, "red"),
        (35.0, "orange"),
        (49.9, "orange"),
        (50.0, "yellow"),
        (64.9, "yellow"),
        (65.0, "yellowgreen"),
        (74.9, "yellowgreen"),
        (75.0, "green"),
        (84.9, "green"),
        (85.0, "brightgreen"),
        (100.0, "brightgreen"),
    ],
)
def test_coverage_badge_color_thresholds(percent: float | None, expected: str) -> None:
    assert cov_badges.coverage_badge_color(percent) == expected


def test_build_badges_from_json_and_report_parity(tmp_path: Path) -> None:
    raw = _sample_coverage_json()
    badges_from_json = cov_badges.build_badges_from_json(raw)

    assert set(badges_from_json) == {
        "total.json",
        "runtime-only.json",
        "studio-self.json",
        "e2e-suites.json",
        "e2e-plugins.json",
        "e2e-all.json",
        "snapshot.json",
    }
    assert badges_from_json["total.json"] == {
        "schemaVersion": 1,
        "label": "coverage (total)",
        "message": "88.5%",
        "color": "brightgreen",
        "cacheSeconds": 300,
    }
    assert badges_from_json["runtime-only.json"]["message"] == "88.8%"
    assert badges_from_json["studio-self.json"]["message"] == "84.4%"
    assert badges_from_json["studio-self.json"]["color"] == "green"
    assert badges_from_json["e2e-suites.json"]["message"] == "76.3%"
    assert badges_from_json["e2e-plugins.json"]["message"] == "42.3%"
    assert badges_from_json["e2e-plugins.json"]["color"] == "orange"
    assert badges_from_json["e2e-all.json"]["message"] == "76.9%"
    assert badges_from_json["snapshot.json"]["message"] == "6206046c7425 (2026-12-30)"
    assert badges_from_json["snapshot.json"]["color"] == "blue"

    def _grp(key: str, title: str, raw_cov: int, rt_cov: int) -> cov_report.GroupReport:
        return cov_report.GroupReport(
            key=key,
            title=title,
            layers=(),
            inputs_count=1,
            raw=cov_report.CoverageStats(raw_cov, 99286, 99286 - raw_cov),
            runtime_only=cov_report.CoverageStats(rt_cov, 98113, 98113 - rt_cov),
            files={},
        )

    report = cov_report.FullReport(
        generated_at_utc="2026-12-30T10:58:44Z",
        studio_sha="6206046c74259a81d5cd7959e47e32e3c8574401",
        studio_e2e_sha="01d6841e1ecd3a098f328922e008ca8c1c8daeaf",
        vq_sha="3f3a3d9709b16dc34875925734647fb8bb77e6a4",
        inputs=(),
        warnings=(),
        groups={
            "studio_self": _grp("studio_self", "Studio Self", 83760, 83029),
            "e2e_suites": _grp("e2e_suites", "E2E Suites", 75776, 75776),
            "e2e_plugins": _grp("e2e_plugins", "E2E Plugins", 41966, 41966),
            "e2e_all": _grp("e2e_all", "E2E All", 76377, 76377),
            "total": _grp("total", "Total", 87892, 87161),
        },
    )
    assert cov_badges.build_badges_from_report(report) == badges_from_json

    cov_json_file = tmp_path / "coverage.json"
    cov_json_file.write_text(json.dumps(raw), encoding="utf-8")
    badges_out = tmp_path / "badges"
    assert measure_coverage.main(["badges", str(cov_json_file), "--out", str(badges_out)]) == 0
    for filename, expected in badges_from_json.items():
        loaded = json.loads((badges_out / filename).read_text(encoding="utf-8"))
        assert loaded == expected


def test_build_badges_handles_missing_groups_and_percent_fallback() -> None:
    badges = cov_badges.build_badges_from_json(
        {
            "groups": {
                "total": {"raw": {"percent_covered": 61.25}},
            }
        }
    )
    assert badges["total.json"]["message"] == "61.2%"
    assert badges["total.json"]["color"] == "yellow"
    assert badges["runtime-only.json"]["message"] == "n/a"
    assert badges["runtime-only.json"]["color"] == "lightgrey"
    assert badges["snapshot.json"]["message"] == "unknown"


@pytest.mark.parametrize("bad_branch", ["", "master", "main", "refs/heads/cov", "a b", "a..b"])
def test_publish_rejects_protected_or_invalid_branch(tmp_path: Path, bad_branch: str) -> None:
    with pytest.raises(ValueError, match="branch"):
        pub.publish_coverage_branch(
            pub.PublishConfig(report_dir=tmp_path, repo_dir=tmp_path, branch=bad_branch)
        )


def test_publish_validation_rejects_incomplete_groups_labels_and_sha_mismatch(
    tmp_path: Path,
) -> None:
    repo, _ = _init_repo_with_bare_remote(tmp_path)
    report_dir = tmp_path / "report"
    report_dir.mkdir()
    (report_dir / "coverage.md").write_text(_sample_markdown(), encoding="utf-8")

    # Missing required group (e2e_plugins).
    bad_groups = _sample_coverage_json()
    del bad_groups["groups"]["e2e_plugins"]
    (report_dir / "coverage.json").write_text(json.dumps(bad_groups), encoding="utf-8")
    with pytest.raises(ValueError, match="e2e_plugins"):
        pub.publish_coverage_branch(pub.PublishConfig(report_dir=report_dir, repo_dir=repo))

    # Missing required label when --require-label is enforced.
    missing_label = _sample_coverage_json(labels=_ALL_REQUIRED_LABELS[:-1])
    (report_dir / "coverage.json").write_text(json.dumps(missing_label), encoding="utf-8")
    with pytest.raises(ValueError, match="linux-plugins"):
        pub.publish_coverage_branch(
            pub.PublishConfig(
                report_dir=report_dir,
                repo_dir=repo,
                required_labels=_ALL_REQUIRED_LABELS,
            )
        )

    # Non-zero pytest_exit_code on a required label fails validation.
    bad_exit = _sample_coverage_json()
    bad_exit["inputs"][0]["pytest_exit_code"] = 1
    (report_dir / "coverage.json").write_text(json.dumps(bad_exit), encoding="utf-8")
    with pytest.raises(ValueError, match="pytest_exit_code"):
        pub.publish_coverage_branch(
            pub.PublishConfig(
                report_dir=report_dir,
                repo_dir=repo,
                required_labels=_ALL_REQUIRED_LABELS,
            )
        )

    # Zero valid shards on a required label fails validation.
    zero_shards = _sample_coverage_json()
    zero_shards["inputs"][1]["valid_files"] = 0
    (report_dir / "coverage.json").write_text(json.dumps(zero_shards), encoding="utf-8")
    with pytest.raises(ValueError, match="valid_files"):
        pub.publish_coverage_branch(
            pub.PublishConfig(
                report_dir=report_dir,
                repo_dir=repo,
                required_labels=_ALL_REQUIRED_LABELS,
            )
        )

    # Input studio_sha disagreeing with root studio_sha fails validation.
    bad_sha = _sample_coverage_json()
    bad_sha["inputs"][2]["studio_sha"] = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    (report_dir / "coverage.json").write_text(json.dumps(bad_sha), encoding="utf-8")
    with pytest.raises(ValueError, match="disagrees with root studio_sha"):
        pub.publish_coverage_branch(pub.PublishConfig(report_dir=report_dir, repo_dir=repo))


def test_publish_coverage_branch_lifecycle_idempotency_monotonicity_and_tree_diff(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, bare = _init_repo_with_bare_remote(tmp_path)
    # Leave dirty tracked and untracked files in local master to ensure publish never touches them.
    (repo / "README.md").write_text("# local dirty edits\n", encoding="utf-8")
    (repo / "scratch.txt").write_text("do not stage\n", encoding="utf-8")
    staged = repo / "staged.txt"
    staged.write_text("staged content\n", encoding="utf-8")
    _git(repo, "add", "staged.txt")
    head_before = _git(repo, "rev-parse", "HEAD")

    report_dir = tmp_path / "report"
    report_dir.mkdir()
    (report_dir / "coverage.json").write_text(
        json.dumps(_sample_coverage_json(), indent=2),
        encoding="utf-8",
    )
    (report_dir / "coverage.md").write_text(_sample_markdown(), encoding="utf-8")

    compare_statuses: dict[tuple[str, str, str], str] = {}

    def _fake_compare(repo_slug: str, base_sha: str, head_sha: str) -> str:
        if base_sha == head_sha:
            return "identical"
        return compare_statuses[(repo_slug, base_sha, head_sha)]

    # 1. Dry-run detects change without pushing or creating the remote branch.
    dry_res = pub.publish_coverage_branch(
        pub.PublishConfig(
            report_dir=report_dir,
            repo_dir=repo,
            run_url="https://github.com/nulz-org/studio-e2e/actions/runs/52730234085",
            required_labels=_ALL_REQUIRED_LABELS,
            dry_run=True,
            compare_fn=_fake_compare,
        )
    )
    assert dry_res.changed is True
    assert dry_res.pushed is False
    assert dry_res.old_sha is None
    assert _git(bare, "branch", "--list", "coverage-data") == ""

    # 2. Initial publish creates single-commit orphan branch with expected files.
    first = pub.publish_coverage_branch(
        pub.PublishConfig(
            report_dir=report_dir,
            repo_dir=repo,
            run_url="https://github.com/nulz-org/studio-e2e/actions/runs/52730234085",
            required_labels=_ALL_REQUIRED_LABELS,
            compare_fn=_fake_compare,
        )
    )
    assert first.changed is True
    assert first.pushed is True
    assert first.old_sha is None
    assert first.commit_sha is not None
    assert _git(bare, "rev-list", "--count", "coverage-data") == "1"
    assert _git(bare, "show", "-s", "--format=%P", "coverage-data") == ""
    tree_files = set(_git(bare, "ls-tree", "-r", "--name-only", "coverage-data").splitlines())
    assert tree_files == {
        "README.md",
        "coverage.json",
        "coverage.md",
        "badges/e2e-all.json",
        "badges/e2e-plugins.json",
        "badges/e2e-suites.json",
        "badges/runtime-only.json",
        "badges/snapshot.json",
        "badges/studio-self.json",
        "badges/total.json",
    }
    remote_total_badge = json.loads(_git(bare, "show", "coverage-data:badges/total.json"))
    assert remote_total_badge["message"] == "88.5%"
    assert "52730234085" in _git(bare, "show", "coverage-data:README.md")

    # Local repo HEAD, index, dirty file, and untracked file remain completely untouched.
    assert _git(repo, "rev-parse", "HEAD") == head_before
    assert _git(repo, "branch", "--show-current") == "master"
    assert (repo / "README.md").read_text(encoding="utf-8") == "# local dirty edits\n"
    assert (repo / "scratch.txt").read_text(encoding="utf-8") == "do not stage\n"
    assert "staged.txt" in _git(repo, "diff", "--cached", "--name-only")

    # 3. Volatile-only re-run (different timestamps, paths, run_url) is idempotent.
    volatile_cov = _sample_coverage_json(
        generated_at_utc="2026-12-31T03:00:00Z",
        input_timestamp_utc="2026-12-31T02:50:00Z",
    )
    volatile_cov["inputs"][0]["coverage_path"] = "/other/runner/linux-e2e.coverage"
    (report_dir / "coverage.json").write_text(json.dumps(volatile_cov, indent=2), encoding="utf-8")
    (report_dir / "coverage.md").write_text(
        _sample_markdown(generated_at_utc="2026-12-31T03:00:00Z"),
        encoding="utf-8",
    )
    noop = pub.publish_coverage_branch(
        pub.PublishConfig(
            report_dir=report_dir,
            repo_dir=repo,
            run_url="https://github.com/nulz-org/studio-e2e/actions/runs/99999999999",
            required_labels=_ALL_REQUIRED_LABELS,
            compare_fn=_fake_compare,
        )
    )
    assert noop.changed is False
    assert noop.pushed is False
    assert noop.skipped_reason == "unchanged"
    assert noop.old_sha == first.commit_sha
    assert _git(bare, "rev-parse", "coverage-data") == first.commit_sha

    # 4. Badge format change at the exact same studio_sha IS detected by tree diff and published.
    orig_build = pub.build_badges_from_json

    def _tweaked_badges(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
        out = orig_build(data)
        out["total.json"] = {**out["total.json"], "cacheSeconds": 600}
        return out

    monkeypatch.setattr(pub, "build_badges_from_json", _tweaked_badges)
    badge_fmt = pub.publish_coverage_branch(
        pub.PublishConfig(
            report_dir=report_dir,
            repo_dir=repo,
            required_labels=_ALL_REQUIRED_LABELS,
            compare_fn=_fake_compare,
        )
    )
    assert badge_fmt.changed is True
    assert badge_fmt.pushed is True
    assert badge_fmt.commit_sha != first.commit_sha
    assert json.loads(_git(bare, "show", "coverage-data:badges/total.json"))["cacheSeconds"] == 600
    monkeypatch.setattr(pub, "build_badges_from_json", orig_build)

    # 5. Stale/behind studio_sha is skipped without rolling back coverage-data.
    cur_sha = "6206046c74259a81d5cd7959e47e32e3c8574401"
    older_studio_sha = "b9d510ff05b90000000000000000000000000000"
    compare_statuses[("nulz-org/studio", cur_sha, older_studio_sha)] = "behind"
    (report_dir / "coverage.json").write_text(
        json.dumps(_sample_coverage_json(studio_sha=older_studio_sha, total_covered=80000)),
        encoding="utf-8",
    )
    (report_dir / "coverage.md").write_text(
        _sample_markdown(studio_sha=older_studio_sha[:12], total_pct="80.6%"),
        encoding="utf-8",
    )
    stale = pub.publish_coverage_branch(
        pub.PublishConfig(
            report_dir=report_dir,
            repo_dir=repo,
            required_labels=_ALL_REQUIRED_LABELS,
            compare_fn=_fake_compare,
        )
    )
    assert stale.changed is False
    assert stale.pushed is False
    assert stale.skipped_reason == "stale_studio_behind"
    assert _git(bare, "rev-parse", "coverage-data") == badge_fmt.commit_sha

    # Explicit --allow-rollback permits publishing an older snapshot when requested.
    rolled = pub.publish_coverage_branch(
        pub.PublishConfig(
            report_dir=report_dir,
            repo_dir=repo,
            required_labels=_ALL_REQUIRED_LABELS,
            allow_rollback=True,
            compare_fn=_fake_compare,
        )
    )
    assert rolled.changed is True
    assert rolled.pushed is True
    assert json.loads(_git(bare, "show", "coverage-data:badges/total.json"))["message"] == "80.6%"

    # 6. Identical studio_sha with behind studio_e2e_sha is also skipped.
    cur_e2e_sha = "01d6841e1ecd3a098f328922e008ca8c1c8daeaf"
    older_e2e_sha = "eb1b89b56bc27e3e016af2b236df7dd4dfb1b93c"
    compare_statuses[("nulz-org/studio-e2e", cur_e2e_sha, older_e2e_sha)] = "behind"
    (report_dir / "coverage.json").write_text(
        json.dumps(
            _sample_coverage_json(
                studio_sha=older_studio_sha,
                studio_e2e_sha=older_e2e_sha,
                total_covered=80500,
            )
        ),
        encoding="utf-8",
    )
    stale_e2e = pub.publish_coverage_branch(
        pub.PublishConfig(
            report_dir=report_dir,
            repo_dir=repo,
            e2e_repo="nulz-org/studio-e2e",
            required_labels=_ALL_REQUIRED_LABELS,
            compare_fn=_fake_compare,
        )
    )
    assert stale_e2e.changed is False
    assert stale_e2e.pushed is False
    assert stale_e2e.skipped_reason == "stale_e2e_behind"

    # 7. Ahead studio_sha replaces the single orphan commit cleanly.
    newer_studio_sha = "1111111111111111111111111111111111111111"
    compare_statuses[("nulz-org/studio", older_studio_sha, newer_studio_sha)] = "ahead"
    (report_dir / "coverage.json").write_text(
        json.dumps(
            _sample_coverage_json(
                generated_at_utc="2026-12-31T04:00:00Z",
                studio_sha=newer_studio_sha,
                total_covered=89000,
            ),
            indent=2,
        ),
        encoding="utf-8",
    )
    (report_dir / "coverage.md").write_text(
        _sample_markdown(
            generated_at_utc="2026-12-31T04:00:00Z",
            studio_sha=newer_studio_sha[:12],
            total_pct="89.6%",
        ),
        encoding="utf-8",
    )
    second = pub.publish_coverage_branch(
        pub.PublishConfig(
            report_dir=report_dir,
            repo_dir=repo,
            required_labels=_ALL_REQUIRED_LABELS,
            compare_fn=_fake_compare,
        )
    )
    assert second.changed is True
    assert second.pushed is True
    assert second.old_sha == rolled.commit_sha
    assert second.commit_sha != rolled.commit_sha
    assert _git(bare, "rev-list", "--count", "coverage-data") == "1"
    assert _git(bare, "show", "-s", "--format=%P", "coverage-data") == ""
    updated_badge = json.loads(_git(bare, "show", "coverage-data:badges/total.json"))
    assert updated_badge["message"] == "89.6%"


def test_readme_references_every_generated_coverage_badge() -> None:
    readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "COVERAGE_SUMMARY_START" not in readme_text
    assert "https://github.com/nulz-org/studio-e2e/blob/coverage-data/coverage.md" in readme_text

    referenced = set(
        re.findall(
            r"coverage-data%2Fbadges%2F([a-z0-9-]+\.json)",
            readme_text,
        )
    )
    expected = {name for name, _, _, _ in cov_badges.METRIC_BADGE_SPECS} | {
        cov_badges.SNAPSHOT_BADGE_FILE
    }
    assert referenced == expected
