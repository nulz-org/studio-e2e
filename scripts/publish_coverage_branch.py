"""Publish combined coverage reports and Shields.io badges to an orphan git branch."""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts._coverage_badges import (
    METRIC_BADGE_SPECS,
    SNAPSHOT_BADGE_FILE,
    build_badges_from_json,
    write_coverage_badges,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    CompareFn = Callable[[str, str, str], str]

DEFAULT_BRANCH = "coverage-data"
DEFAULT_REMOTE = "origin"
DEFAULT_STUDIO_REPO = "nulz-org/studio"
DEFAULT_AUTHOR_NAME = "github-actions[bot]"
DEFAULT_AUTHOR_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"

_PROTECTED_BRANCHES = frozenset({"master", "main"})
_REQUIRED_GROUPS: frozenset[str] = frozenset(
    {group_key for _, group_key, _, _ in METRIC_BADGE_SPECS} | {"unit", "qt"}
)
_GENERATED_LINE_RE = re.compile(r"^- \*\*Generated \(UTC\):\*\* .*$", re.MULTILINE)
_WORKFLOW_RUN_LINE_RE = re.compile(r"^- \*\*Workflow Run:\*\* .*$", re.MULTILINE)
_SNAPSHOT_DATE_SUFFIX_RE = re.compile(r" \(\d{4}-\d{2}-\d{2}\)$")
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_HEX_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
_VOLATILE_INPUT_KEYS = frozenset({"timestamp_utc", "coverage_path", "meta_path"})
_MAX_PUSH_ATTEMPTS = 3
_HTTP_OK = 200
_COMPARE_TIMEOUT_S = 15.0


@dataclass(frozen=True)
class PublishConfig:
    """Configuration for publishing coverage artifacts to an orphan branch."""

    report_dir: Path
    repo_dir: Path
    remote: str = DEFAULT_REMOTE
    branch: str = DEFAULT_BRANCH
    run_url: str | None = None
    dry_run: bool = False
    allow_rollback: bool = False
    required_labels: tuple[str, ...] = ()
    studio_repo: str = DEFAULT_STUDIO_REPO
    e2e_repo: str | None = None
    author_name: str = DEFAULT_AUTHOR_NAME
    author_email: str = DEFAULT_AUTHOR_EMAIL
    compare_fn: CompareFn | None = None


@dataclass(frozen=True)
class PublishResult:
    """Outcome of a coverage branch publish attempt."""

    changed: bool
    pushed: bool
    branch: str
    old_sha: str | None
    commit_sha: str | None
    files: tuple[str, ...]
    commit_subject: str
    skipped_reason: str | None = None


def _resolve_git() -> str:
    git_bin = shutil.which("git")
    if git_bin is None:
        raise RuntimeError("git executable not found on PATH.")
    return git_bin


def _run_git(
    args: Sequence[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    cmd = [_resolve_git(), *args]
    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd is not None else None,
        env=dict(env) if env is not None else None,
        capture_output=True,
        text=True,
        check=False,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed (rc={proc.returncode}):\n"
            f"stdout: {proc.stdout.strip()}\nstderr: {proc.stderr.strip()}"
        )
    return proc


def _validate_branch_name(branch: str) -> str:
    cleaned = branch.strip()
    if not cleaned or cleaned in _PROTECTED_BRANCHES or cleaned.startswith("refs/"):
        raise ValueError(
            f"Refusing to publish orphan coverage snapshot to invalid/protected branch {branch!r}."
        )
    if any(ch.isspace() for ch in cleaned) or ".." in cleaned:
        raise ValueError(f"Invalid branch name: {branch!r}")
    return cleaned


def _is_positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _validate_required_groups(raw_json: Mapping[str, Any], report_dir: Path) -> None:
    groups = raw_json.get("groups")
    if not isinstance(groups, dict):
        raise ValueError(f"coverage.json in {report_dir} is missing required 'groups' mapping.")
    for group_key in sorted(_REQUIRED_GROUPS):
        group_entry = groups.get(group_key)
        if not isinstance(group_entry, dict):
            raise ValueError(
                f"coverage.json in {report_dir} is missing required group {group_key!r}."
            )
        for metric_key in ("raw", "runtime_only"):
            stats = group_entry.get(metric_key)
            if not isinstance(stats, dict) or not _is_positive_int(stats.get("num_statements")):
                raise ValueError(
                    f"coverage.json in {report_dir} has invalid or empty "
                    f"groups.{group_key}.{metric_key}.num_statements."
                )


@dataclass(frozen=True)
class _StagedRun:
    branch: str
    repo_dir: Path
    stage_dir: Path
    rel_files: tuple[str, ...]
    coverage_data: Mapping[str, Any]
    commit_subject: str


def _validate_required_label(
    by_label: Mapping[str, Mapping[str, Any]],
    req_label: str,
    report_dir: Path,
) -> None:
    entry = by_label.get(req_label)
    if entry is None:
        raise ValueError(f"coverage.json in {report_dir} is missing required input {req_label!r}.")
    if not _is_positive_int(entry.get("valid_files")):
        raise ValueError(
            f"Required input {req_label!r} has no valid coverage shards "
            f"(valid_files={entry.get('valid_files')!r})."
        )
    exit_code = entry.get("pytest_exit_code")
    if isinstance(exit_code, bool) or exit_code != 0:
        raise ValueError(
            f"Required input {req_label!r} did not exit cleanly (pytest_exit_code={exit_code!r})."
        )


def _validate_inputs(
    raw_json: Mapping[str, Any],
    *,
    studio_sha: str,
    required_labels: Sequence[str],
    report_dir: Path,
) -> None:
    raw_inputs = raw_json.get("inputs")
    if raw_inputs is None and not required_labels:
        return
    if not isinstance(raw_inputs, list):
        raise ValueError(f"coverage.json in {report_dir} must provide 'inputs' as a list.")

    by_label: dict[str, dict[str, Any]] = {}
    for entry in raw_inputs:
        if not isinstance(entry, dict):
            raise ValueError(f"coverage.json in {report_dir} contains a non-object input entry.")
        inp_studio_sha = entry.get("studio_sha")
        if (
            isinstance(inp_studio_sha, str)
            and inp_studio_sha.strip()
            and inp_studio_sha.strip() != studio_sha
        ):
            raise ValueError(
                f"Input {entry.get('label')!r} studio_sha {inp_studio_sha!r} "
                f"disagrees with root studio_sha {studio_sha!r}."
            )
        label = entry.get("label")
        if isinstance(label, str) and label.strip():
            by_label[label.strip()] = entry

    for req_label in required_labels:
        _validate_required_label(by_label, req_label, report_dir)


def _load_validated_report(
    report_dir: Path,
    *,
    required_labels: Sequence[str] = (),
) -> tuple[dict[str, Any], str]:
    cov_json_path = report_dir / "coverage.json"
    cov_md_path = report_dir / "coverage.md"
    if not cov_json_path.is_file():
        raise FileNotFoundError(f"Missing coverage.json in {report_dir}")
    if not cov_md_path.is_file():
        raise FileNotFoundError(f"Missing coverage.md in {report_dir}")

    raw_json = json.loads(cov_json_path.read_text(encoding="utf-8"))
    if not isinstance(raw_json, dict):
        raise ValueError(f"Expected JSON object in {cov_json_path}")
    studio_sha = raw_json.get("studio_sha")
    if not isinstance(studio_sha, str) or not studio_sha.strip():
        raise ValueError(f"coverage.json in {report_dir} is missing non-empty 'studio_sha'.")
    _validate_required_groups(raw_json, report_dir)
    _validate_inputs(
        raw_json,
        studio_sha=studio_sha.strip(),
        required_labels=required_labels,
        report_dir=report_dir,
    )

    cov_md = cov_md_path.read_text(encoding="utf-8")
    if not cov_md.strip():
        raise ValueError(f"coverage.md in {report_dir} is empty.")
    return raw_json, cov_md


def _github_compare_status(repo: str, base_sha: str, head_sha: str) -> str:
    """Query GitHub compare API for ``base_sha...head_sha`` ancestry status."""
    base = base_sha.strip().lower()
    head = head_sha.strip().lower()
    if base == head:
        return "identical"
    if not _REPO_SLUG_RE.match(repo):
        raise ValueError(f"Invalid GitHub repository slug for compare API: {repo!r}")
    if not _HEX_SHA_RE.match(base) or not _HEX_SHA_RE.match(head):
        raise ValueError(f"Invalid commit SHA for compare API: base={base!r}, head={head!r}")

    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "nulz-studio-e2e-coverage-publisher",
    }
    token = (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    conn = http.client.HTTPSConnection("api.github.com", timeout=_COMPARE_TIMEOUT_S)
    try:
        conn.request("GET", f"/repos/{repo}/compare/{base}...{head}", headers=headers)
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", errors="replace")
    finally:
        conn.close()

    if resp.status != _HTTP_OK:
        raise RuntimeError(
            f"GitHub compare API failed for {repo} ({base[:12]}...{head[:12]}): "
            f"HTTP {resp.status} {body[:200]}"
        )
    parsed = json.loads(body)
    status = parsed.get("status") if isinstance(parsed, dict) else None
    if not isinstance(status, str) or status not in {"ahead", "behind", "identical", "diverged"}:
        raise RuntimeError(f"Unexpected GitHub compare API status for {repo}: {status!r}")
    return status


def _clean_sha(mapping: Mapping[str, Any], key: str) -> str:
    val: object = mapping.get(key)
    return val.strip() if isinstance(val, str) else ""


def _check_monotonic_update(
    *,
    old_json: Mapping[str, Any] | None,
    new_json: Mapping[str, Any],
    config: PublishConfig,
) -> str | None:
    """Return a skip reason if ``new_json`` is older than or diverged from ``old_json``."""
    if config.allow_rollback or old_json is None:
        return None
    old_studio = _clean_sha(old_json, "studio_sha")
    new_studio = _clean_sha(new_json, "studio_sha")
    if not old_studio or not new_studio:
        return None

    compare = config.compare_fn or _github_compare_status
    studio_status = compare(config.studio_repo, old_studio, new_studio)
    if studio_status in {"behind", "diverged"}:
        return f"stale_studio_{studio_status}"
    if studio_status == "identical":
        old_e2e = _clean_sha(old_json, "studio_e2e_sha")
        new_e2e = _clean_sha(new_json, "studio_e2e_sha")
        e2e_repo = (
            config.e2e_repo.strip()
            if config.e2e_repo is not None and config.e2e_repo.strip()
            else os.environ.get("GITHUB_REPOSITORY", "").strip()
        )
        if e2e_repo and old_e2e and new_e2e and old_e2e != new_e2e:
            e2e_status = compare(e2e_repo, old_e2e, new_e2e)
            if e2e_status in {"behind", "diverged"}:
                return f"stale_e2e_{e2e_status}"
    return None


def _normalize_coverage_json_text(text: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    normalized = dict(parsed)
    normalized.pop("generated_at_utc", None)
    raw_inputs = normalized.get("inputs")
    if isinstance(raw_inputs, list):
        cleaned_inputs: list[Any] = []
        for entry in raw_inputs:
            if isinstance(entry, dict):
                cleaned_inputs.append(
                    {k: v for k, v in entry.items() if k not in _VOLATILE_INPUT_KEYS}
                )
            else:
                cleaned_inputs.append(entry)
        normalized["inputs"] = cleaned_inputs
    return normalized


def _normalize_snapshot_badge_text(text: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    normalized = dict(parsed)
    msg = normalized.get("message")
    if isinstance(msg, str):
        normalized["message"] = _SNAPSHOT_DATE_SUFFIX_RE.sub("", msg)
    return normalized


def _normalize_markdown(text: str) -> str:
    return _GENERATED_LINE_RE.sub("- **Generated (UTC):** <normalized>", text).strip()


def _normalize_branch_readme(text: str) -> str:
    no_gen = _GENERATED_LINE_RE.sub("- **Generated (UTC):** <normalized>", text)
    lines = [line for line in no_gen.splitlines() if not _WORKFLOW_RUN_LINE_RE.match(line)]
    return "\n".join(lines).strip()


def _file_content_matches(rel_path: str, old_text: str, new_text: str) -> bool:
    if rel_path == "coverage.json":
        old_norm = _normalize_coverage_json_text(old_text)
        new_norm = _normalize_coverage_json_text(new_text)
        return old_norm is not None and new_norm is not None and old_norm == new_norm
    if rel_path == "coverage.md":
        return _normalize_markdown(old_text) == _normalize_markdown(new_text)
    if rel_path == "README.md":
        return _normalize_branch_readme(old_text) == _normalize_branch_readme(new_text)
    if rel_path == f"badges/{SNAPSHOT_BADGE_FILE}":
        old_badge = _normalize_snapshot_badge_text(old_text)
        new_badge = _normalize_snapshot_badge_text(new_text)
        return old_badge is not None and new_badge is not None and old_badge == new_badge
    return old_text == new_text


def _tree_has_meaningful_change(
    *,
    repo_dir: Path,
    old_sha: str,
    stage_dir: Path,
    rel_files: Sequence[str],
) -> bool:
    tree_proc = _run_git(["ls-tree", "-r", "--name-only", old_sha], cwd=repo_dir, check=False)
    if tree_proc.returncode != 0:
        return True
    old_files = set(tree_proc.stdout.splitlines())
    if old_files != set(rel_files):
        return True

    for rel_path in rel_files:
        show_proc = _run_git(["show", f"{old_sha}:{rel_path}"], cwd=repo_dir, check=False)
        if show_proc.returncode != 0:
            return True
        new_text = (stage_dir / rel_path).read_text(encoding="utf-8")
        if not _file_content_matches(rel_path, show_proc.stdout, new_text):
            return True
    return False


def _render_branch_readme(
    coverage_data: Mapping[str, Any],
    badges: Mapping[str, Mapping[str, Any]],
    *,
    run_url: str | None,
) -> str:
    studio_sha = str(coverage_data.get("studio_sha") or "unknown")[:12]
    e2e_sha = str(coverage_data.get("studio_e2e_sha") or "unknown")[:12]
    vq_sha = str(coverage_data.get("vq_sha") or "unknown")[:12]
    generated = str(coverage_data.get("generated_at_utc") or "unknown")
    total_raw = str(badges["total.json"]["message"])
    total_rt = str(badges["runtime-only.json"]["message"])

    lines = [
        "# nulz studio Coverage Snapshot",
        "",
        "Automated single-commit data branch storing the latest green cross-platform",
        "coverage report and Shields.io endpoint badge payloads for `nulz-org/studio`.",
        "",
        f"- **Generated (UTC):** `{generated}`",
        f"- **studio SHA:** `{studio_sha}`",
        f"- **studio-e2e SHA:** `{e2e_sha}`",
        f"- **vq SHA:** `{vq_sha}`",
        f"- **Total Coverage:** `{total_raw}` raw / `{total_rt}` runtime-only",
    ]
    if run_url is not None and run_url.strip():
        lines.append(f"- **Workflow Run:** {run_url.strip()}")
    lines.extend(
        [
            "",
            "## Files",
            "",
            "- [coverage.md](coverage.md) - Full Markdown coverage report by subsystem and module",
            "- [coverage.json](coverage.json) - Machine-readable multi-layer coverage JSON",
            "- `badges/*.json` - Shields.io endpoint payloads consumed by the `master` README",
        ]
    )
    return "\n".join(lines) + "\n"


def _build_commit_subject(
    coverage_data: Mapping[str, Any],
    badges: Mapping[str, Mapping[str, Any]],
) -> str:
    studio_short = str(coverage_data.get("studio_sha") or "unknown")[:12]
    total_raw = str(badges["total.json"]["message"])
    total_rt = str(badges["runtime-only.json"]["message"])
    return (
        f"chore(coverage): update snapshot for studio@{studio_short} "
        f"({total_raw} raw / {total_rt} runtime)"
    )


def _query_remote_branch_sha(repo_dir: Path, remote: str, branch: str) -> str | None:
    proc = _run_git(["ls-remote", "--heads", remote, f"refs/heads/{branch}"], cwd=repo_dir)
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] == f"refs/heads/{branch}":
            return parts[0]
    return None


def _fetch_remote_coverage_json(
    repo_dir: Path,
    remote: str,
    branch: str,
    sha: str,
) -> dict[str, Any] | None:
    _run_git(["fetch", "--no-tags", "--depth=1", remote, f"refs/heads/{branch}"], cwd=repo_dir)
    json_proc = _run_git(["show", f"{sha}:coverage.json"], cwd=repo_dir, check=False)
    if json_proc.returncode != 0:
        return None
    try:
        parsed = json.loads(json_proc.stdout)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _stage_payload(
    stage_dir: Path,
    *,
    coverage_data: Mapping[str, Any],
    coverage_md: str,
    badges: Mapping[str, Mapping[str, Any]],
    run_url: str | None,
) -> tuple[str, ...]:
    (stage_dir / "coverage.md").write_text(coverage_md, encoding="utf-8")
    (stage_dir / "coverage.json").write_text(
        json.dumps(coverage_data, indent=2) + "\n",
        encoding="utf-8",
    )
    (stage_dir / "README.md").write_text(
        _render_branch_readme(coverage_data, badges, run_url=run_url),
        encoding="utf-8",
    )
    write_coverage_badges(stage_dir / "badges", badges)
    rel_files = sorted(
        p.relative_to(stage_dir).as_posix() for p in stage_dir.rglob("*") if p.is_file()
    )
    return tuple(rel_files)


def _create_orphan_commit(
    *,
    git_dir: Path,
    stage_dir: Path,
    tmp_index: Path,
    message: str,
    config: PublishConfig,
) -> str:
    env = {
        **os.environ,
        "GIT_INDEX_FILE": str(tmp_index),
        "GIT_AUTHOR_NAME": config.author_name,
        "GIT_AUTHOR_EMAIL": config.author_email,
        "GIT_COMMITTER_NAME": config.author_name,
        "GIT_COMMITTER_EMAIL": config.author_email,
    }
    _run_git(
        [f"--git-dir={git_dir}", f"--work-tree={stage_dir}", "add", "-f", "--all"],
        env=env,
    )
    tree_sha = _run_git([f"--git-dir={git_dir}", "write-tree"], env=env).stdout.strip()
    return _run_git(
        [f"--git-dir={git_dir}", "commit-tree", tree_sha, "-m", message],
        env=env,
    ).stdout.strip()


def _inspect_existing_branch(
    config: PublishConfig,
    staged: _StagedRun,
    old_sha: str,
) -> PublishResult | None:
    old_json = _fetch_remote_coverage_json(staged.repo_dir, config.remote, staged.branch, old_sha)
    stale_reason = _check_monotonic_update(
        old_json=old_json,
        new_json=staged.coverage_data,
        config=config,
    )
    if stale_reason is not None:
        return PublishResult(
            changed=False,
            pushed=False,
            branch=staged.branch,
            old_sha=old_sha,
            commit_sha=None,
            files=staged.rel_files,
            commit_subject=staged.commit_subject,
            skipped_reason=stale_reason,
        )
    if not _tree_has_meaningful_change(
        repo_dir=staged.repo_dir,
        old_sha=old_sha,
        stage_dir=staged.stage_dir,
        rel_files=staged.rel_files,
    ):
        return PublishResult(
            changed=False,
            pushed=False,
            branch=staged.branch,
            old_sha=old_sha,
            commit_sha=None,
            files=staged.rel_files,
            commit_subject=staged.commit_subject,
            skipped_reason="unchanged",
        )
    return None


def publish_coverage_branch(config: PublishConfig) -> PublishResult:
    """Publish ``coverage.md``, ``coverage.json``, and ``badges/*.json`` to an orphan branch."""
    branch = _validate_branch_name(config.branch)
    report_dir = config.report_dir.expanduser().resolve()
    repo_dir = config.repo_dir.expanduser().resolve()
    coverage_data, coverage_md = _load_validated_report(
        report_dir,
        required_labels=config.required_labels,
    )
    badges = build_badges_from_json(coverage_data)
    commit_subject = _build_commit_subject(coverage_data, badges)
    run_url_clean = config.run_url.strip() if config.run_url is not None else ""
    commit_body = f"\n\nWorkflow run: {run_url_clean}" if run_url_clean else ""
    commit_msg = f"{commit_subject}{commit_body}"

    git_dir = Path(
        _run_git(["rev-parse", "--absolute-git-dir"], cwd=repo_dir).stdout.strip()
    ).resolve()

    with tempfile.TemporaryDirectory(prefix="nulz-cov-publish-") as tmp_root:
        tmp_path = Path(tmp_root)
        stage_dir = tmp_path / "stage"
        stage_dir.mkdir()
        rel_files = _stage_payload(
            stage_dir,
            coverage_data=coverage_data,
            coverage_md=coverage_md,
            badges=badges,
            run_url=config.run_url,
        )

        staged = _StagedRun(
            branch=branch,
            repo_dir=repo_dir,
            stage_dir=stage_dir,
            rel_files=rel_files,
            coverage_data=coverage_data,
            commit_subject=commit_subject,
        )
        last_err = ""
        for attempt in range(_MAX_PUSH_ATTEMPTS):
            old_sha = _query_remote_branch_sha(repo_dir, config.remote, branch)
            if old_sha is not None:
                skip_result = _inspect_existing_branch(config, staged, old_sha)
                if skip_result is not None:
                    return skip_result

            if config.dry_run:
                return PublishResult(
                    changed=True,
                    pushed=False,
                    branch=branch,
                    old_sha=old_sha,
                    commit_sha=None,
                    files=rel_files,
                    commit_subject=commit_subject,
                )

            tmp_index = tmp_path / f"index-{attempt}"
            commit_sha = _create_orphan_commit(
                git_dir=git_dir,
                stage_dir=stage_dir,
                tmp_index=tmp_index,
                message=commit_msg,
                config=config,
            )
            lease_expected = old_sha or ""
            push_proc = _run_git(
                [
                    "push",
                    f"--force-with-lease=refs/heads/{branch}:{lease_expected}",
                    config.remote,
                    f"{commit_sha}:refs/heads/{branch}",
                ],
                cwd=repo_dir,
                check=False,
            )
            if push_proc.returncode == 0:
                return PublishResult(
                    changed=True,
                    pushed=True,
                    branch=branch,
                    old_sha=old_sha,
                    commit_sha=commit_sha,
                    files=rel_files,
                    commit_subject=commit_subject,
                )
            last_err = f"{push_proc.stdout.strip()}\n{push_proc.stderr.strip()}".strip()
            if "stale info" not in last_err and "rejected" not in last_err:
                break

        raise RuntimeError(
            f"Failed to push coverage snapshot to {config.remote}/{branch}: {last_err}"
        )


def build_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="publish_coverage_branch.py",
        description="Publish combined coverage report and Shields.io badges to an orphan branch.",
    )
    parser.add_argument(
        "--report-dir",
        type=Path,
        required=True,
        help="Directory containing coverage.json and coverage.md",
    )
    parser.add_argument(
        "--repo-dir",
        type=Path,
        default=Path(),
        help="Local git repository directory used for remote config and push",
    )
    parser.add_argument("--remote", default=DEFAULT_REMOTE, help="Git remote name or URL")
    parser.add_argument("--branch", default=DEFAULT_BRANCH, help="Target orphan branch name")
    parser.add_argument("--run-url", default=None, help="Optional CI workflow run URL")
    parser.add_argument(
        "--require-label",
        action="append",
        default=[],
        help="Require input label with valid_files > 0 and pytest_exit_code == 0 (repeatable)",
    )
    parser.add_argument(
        "--studio-repo",
        default=DEFAULT_STUDIO_REPO,
        help="GitHub owner/repo used for studio_sha monotonicity compare checks",
    )
    parser.add_argument(
        "--e2e-repo",
        default=None,
        help="GitHub owner/repo used for studio_e2e_sha tie-break compare checks",
    )
    parser.add_argument(
        "--allow-rollback",
        action="store_true",
        help="Bypass GitHub ancestry monotonicity check for intentional manual rollbacks",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and check diff without pushing",
    )
    parser.add_argument(
        "--author-name",
        default=DEFAULT_AUTHOR_NAME,
        help="Git author/committer name",
    )
    parser.add_argument(
        "--author-email",
        default=DEFAULT_AUTHOR_EMAIL,
        help="Git author/committer email",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint."""
    args = build_parser().parse_args(argv)
    result = publish_coverage_branch(
        PublishConfig(
            report_dir=args.report_dir,
            repo_dir=args.repo_dir,
            remote=str(args.remote),
            branch=str(args.branch),
            run_url=str(args.run_url) if args.run_url else None,
            dry_run=bool(args.dry_run),
            allow_rollback=bool(args.allow_rollback),
            required_labels=tuple(str(lbl) for lbl in args.require_label),
            studio_repo=str(args.studio_repo),
            e2e_repo=str(args.e2e_repo) if args.e2e_repo else None,
            author_name=str(args.author_name),
            author_email=str(args.author_email),
        )
    )
    if not result.changed:
        reason = result.skipped_reason or "unchanged"
        print(
            f"Skipping push to {result.branch} ({reason}, current={result.old_sha}): "
            f"{result.commit_subject}"
        )
        return 0
    if not result.pushed:
        print(
            f"[dry-run] Would publish {len(result.files)} files to {result.branch} "
            f"(previous={result.old_sha or '<new>'}): {result.commit_subject}"
        )
        return 0
    short_commit = result.commit_sha[:12] if result.commit_sha is not None else "unknown"
    print(
        f"Published {len(result.files)} files to {result.branch} ({short_commit}): "
        f"{result.commit_subject}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
