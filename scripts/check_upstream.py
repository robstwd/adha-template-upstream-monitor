#!/usr/bin/env python3
"""Monitor an upstream Git repository for changes to customised 1:1 files."""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
from typing import Any


STATUS_LABELS: dict[str, str] = {
    "A": "added",
    "C": "copied",
    "D": "deleted",
    "M": "modified",
    "R": "renamed",
    "T": "typechange",
}


@dataclass(frozen=True)
class SyncConfig:
    """Configuration for upstream template monitoring."""

    upstream_repo: str
    upstream_branch: str
    baseline_commit: str
    downstream_repo: str
    downstream_branch: str
    watched_dir: str
    issue_label: str = "upstream-sync"
    issue_assignees: tuple[str, ...] = ()


@dataclass(frozen=True)
class DiffEntry:
    """Single file entry parsed from `git diff --name-status -M -z`."""

    raw_status: str
    status_code: str
    old_path: str | None
    new_path: str

    @property
    def status(self) -> str:
        """Human-readable status label."""
        return STATUS_LABELS.get(self.status_code, self.raw_status.lower())


@dataclass(frozen=True)
class CommitInfo:
    """Commit summary touching an impacted upstream file."""

    sha: str
    short_sha: str
    date: str
    author: str
    subject: str


@dataclass(frozen=True)
class ImpactedOverride:
    """Detailed upstream delta for a downstream 1:1 override file."""

    path: str
    old_path: str | None
    status: str
    raw_status: str
    additions: int | None
    deletions: int | None
    is_binary: bool
    commits: list[CommitInfo]
    diff: str


@dataclass(frozen=True)
class OtherUpstreamChange:
    """Upstream change inside watched_dir that is not overridden downstream."""

    path: str
    old_path: str | None
    status: str
    raw_status: str


@dataclass(frozen=True)
class FileIssue:
    """Per-file GitHub Issue payload for an impacted downstream 1:1 override."""

    file_key: str
    path: str
    old_path: str | None
    status: str
    fingerprint: str
    title: str
    body: str


@dataclass
class AnalysisResult:
    """Structured result of comparing downstream overrides against upstream delta."""

    upstream_repo: str
    upstream_branch: str
    downstream_source: str
    watched_dir: str
    issue_label: str
    baseline_commit: str
    upstream_head: str
    commits_ahead: int
    has_changes: bool
    fingerprint: str
    tracked_overrides: list[str]
    local_only_files: list[str]
    impacted_overrides: list[ImpactedOverride]
    other_includes_changes: list[OtherUpstreamChange]
    issue_assignees: list[str] = field(default_factory=list)
    file_issues: list[FileIssue] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize analysis result into a JSON-compatible dictionary."""
        return asdict(self)


def safe_rmtree(path: Path) -> None:
    """Remove a directory tree, clearing read-only attributes on Windows."""
    if not path.exists():
        return

    def _clear_readonly_and_retry(func: Any, target: str, _exc_info: Any) -> None:
        os.chmod(target, stat.S_IWRITE)
        func(target)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_clear_readonly_and_retry)
    else:
        shutil.rmtree(path, onerror=_clear_readonly_and_retry)


def run_git(repo_path: Path | None, args: list[str], text: bool = True) -> subprocess.CompletedProcess[Any]:
    """Run a git command and raise a descriptive error on failure."""
    cmd = ["git"]
    if repo_path is not None:
        cmd.extend(["-C", str(repo_path)])
    cmd.extend(args)
    result = subprocess.run(cmd, capture_output=True, text=text, encoding="utf-8" if text else None, errors="replace" if text else None)
    if result.returncode != 0:
        stderr = result.stderr if isinstance(result.stderr, str) else result.stderr.decode("utf-8", errors="replace")
        raise RuntimeError(f"Command {' '.join(cmd)} failed (exit {result.returncode}): {stderr.strip()}")
    return result


def _parse_assignees(raw: Any) -> tuple[str, ...]:
    """Normalize `issue_assignees` config value (list or single string) to a tuple."""
    if raw is None:
        return ()
    if isinstance(raw, str):
        items = [raw]
    elif isinstance(raw, list):
        items = [str(item) for item in raw]
    else:
        raise ValueError("Config 'issue_assignees' must be a list of GitHub usernames or a string.")
    return tuple(item.strip() for item in items if item and item.strip())


def load_config(config_path: Path, baseline_override: str | None = None) -> SyncConfig:
    """Load monitoring configuration from JSON with optional baseline override."""
    data = json.loads(config_path.read_text(encoding="utf-8"))
    watched_dir = str(data.get("watched_dir", "includes")).strip("/")
    if not watched_dir:
        raise ValueError("Config 'watched_dir' must not be empty.")
    baseline = (baseline_override or str(data.get("baseline_commit", ""))).strip()
    if not baseline:
        raise ValueError("Config 'baseline_commit' must not be empty.")

    return SyncConfig(
        upstream_repo=str(data["upstream_repo"]).strip(),
        upstream_branch=str(data.get("upstream_branch", "main")).strip(),
        baseline_commit=baseline,
        downstream_repo=str(data.get("downstream_repo", "self")).strip(),
        downstream_branch=str(data.get("downstream_branch", "main")).strip(),
        watched_dir=watched_dir,
        issue_label=str(data.get("issue_label", "upstream-sync")).strip() or "upstream-sync",
        issue_assignees=_parse_assignees(data.get("issue_assignees")),
    )


def list_downstream_files(downstream_root: Path, watched_dir: str) -> list[str]:
    """Return sorted POSIX relative paths of all files under `<downstream_root>/<watched_dir>`."""
    target_dir = downstream_root / watched_dir
    if not target_dir.is_dir():
        raise FileNotFoundError(f"Watched directory not found in downstream repository: {target_dir}")

    files: list[str] = []
    for item in target_dir.rglob("*"):
        if item.is_file():
            files.append(item.relative_to(downstream_root).as_posix())
    return sorted(files)


def list_upstream_tree_files(upstream_repo: Path, ref: str, watched_dir: str) -> set[str]:
    """Return the set of POSIX file paths under `watched_dir` at a given upstream git ref."""
    proc = run_git(upstream_repo, ["ls-tree", "-r", "--name-only", "-z", ref, "--", watched_dir], text=False)
    raw = proc.stdout
    return {entry.decode("utf-8", errors="replace") for entry in raw.split(b"\x00") if entry}


def classify_files(
    downstream_files: list[str],
    upstream_base_files: set[str],
    upstream_head_files: set[str],
) -> tuple[list[str], list[str]]:
    """Classify downstream files into 1:1 upstream overrides vs local-only files."""
    upstream_known = upstream_base_files | upstream_head_files
    tracked: list[str] = []
    local_only: list[str] = []
    for rel_path in sorted(downstream_files):
        if rel_path in upstream_known:
            tracked.append(rel_path)
        else:
            local_only.append(rel_path)
    return tracked, local_only


def parse_name_status_z(raw: bytes) -> list[DiffEntry]:
    """Parse NUL-delimited output of `git diff --name-status -M -z`."""
    tokens = raw.split(b"\x00")
    entries: list[DiffEntry] = []
    idx = 0
    total = len(tokens)
    while idx < total:
        token = tokens[idx]
        if not token:
            idx += 1
            continue
        raw_status = token.decode("utf-8", errors="replace")
        status_code = raw_status[0]
        if status_code in ("R", "C"):
            if idx + 2 >= total:
                raise ValueError(f"Truncated rename/copy diff entry for status {raw_status!r}")
            old_path = tokens[idx + 1].decode("utf-8", errors="replace")
            new_path = tokens[idx + 2].decode("utf-8", errors="replace")
            entries.append(DiffEntry(raw_status=raw_status, status_code=status_code, old_path=old_path, new_path=new_path))
            idx += 3
        else:
            if idx + 1 >= total:
                raise ValueError(f"Truncated diff entry for status {raw_status!r}")
            path = tokens[idx + 1].decode("utf-8", errors="replace")
            entries.append(DiffEntry(raw_status=raw_status, status_code=status_code, old_path=None, new_path=path))
            idx += 2
    return entries


def _git_numstat_for_entry(
    upstream_repo: Path,
    baseline: str,
    head: str,
    paths: list[str],
) -> tuple[int | None, int | None, bool]:
    """Fetch line additions/deletions for a single changed file (or rename pair)."""
    proc = run_git(upstream_repo, ["diff", "--numstat", "-M", "-z", f"{baseline}..{head}", "--", *paths], text=False)
    raw = proc.stdout
    if not raw:
        return None, None, False

    fields = raw.split(b"\t", 2)
    if len(fields) < 2:
        return None, None, False
    add_raw = fields[0].decode("utf-8", errors="replace")
    del_raw = fields[1].decode("utf-8", errors="replace")
    if add_raw == "-" or del_raw == "-":
        return None, None, True
    return int(add_raw), int(del_raw), False


def _git_commits_for_paths(
    upstream_repo: Path,
    baseline: str,
    head: str,
    paths: list[str],
) -> list[CommitInfo]:
    """Return commits in `baseline..head` touching any of `paths`."""
    proc = run_git(
        upstream_repo,
        [
            "log",
            "--format=%H%x1f%h%x1f%ad%x1f%an%x1f%s",
            "--date=short",
            f"{baseline}..{head}",
            "--",
            *paths,
        ],
    )
    commits: list[CommitInfo] = []
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\x1f", 4)
        if len(parts) != 5:
            continue
        sha, short_sha, date, author, subject = parts
        commits.append(CommitInfo(sha=sha, short_sha=short_sha, date=date, author=author, subject=subject))
    return commits


def _git_diff_for_paths(
    upstream_repo: Path,
    baseline: str,
    head: str,
    paths: list[str],
) -> str:
    """Return unified diff in `baseline..head` for `paths`."""
    proc = run_git(upstream_repo, ["diff", "-M", f"{baseline}..{head}", "--", *paths])
    return proc.stdout


def _compute_fingerprint(baseline: str, head: str, impacted: list[ImpactedOverride]) -> str:
    """Compute a deterministic 12-char digest for deduplicating summary reports."""
    payload = [
        baseline,
        head,
        [[item.path, item.old_path or "", item.raw_status] for item in impacted],
    ]
    encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:12]


def _compute_file_fingerprint(baseline: str, file_key: str, item: ImpactedOverride) -> str:
    """Compute a deterministic 12-char digest for a single file's delta since baseline.

    Excludes `upstream_head` so unrelated upstream commits advancing HEAD do not
    trigger noisy updates on an already-open per-file issue.
    """
    payload = [
        baseline,
        file_key,
        item.path,
        item.old_path or "",
        item.raw_status,
        [commit.sha for commit in item.commits],
    ]
    encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:12]


def _entry_touches_dir(entry: DiffEntry, prefix: str) -> bool:
    """Return True if either side of a diff entry falls under `prefix` (`<watched_dir>/`)."""
    if entry.new_path.startswith(prefix):
        return True
    if entry.old_path is not None and entry.old_path.startswith(prefix):
        return True
    return False


def analyze_upstream_delta(
    config: SyncConfig,
    downstream_root: Path,
    upstream_repo: Path,
    downstream_source: str | None = None,
) -> AnalysisResult:
    """Compare upstream commits since `baseline_commit` against downstream 1:1 overrides."""
    warnings: list[str] = []

    baseline_sha = run_git(upstream_repo, ["rev-parse", "--verify", f"{config.baseline_commit}^{{commit}}"]).stdout.strip()
    head_sha = run_git(upstream_repo, ["rev-parse", "HEAD"]).stdout.strip()

    ancestry_check = subprocess.run(
        ["git", "-C", str(upstream_repo), "merge-base", "--is-ancestor", baseline_sha, head_sha],
        capture_output=True,
        text=True,
    )
    if ancestry_check.returncode != 0:
        warnings.append(
            f"Baseline commit `{baseline_sha[:12]}` is not a direct ancestor of `{config.upstream_branch}` "
            f"(`{head_sha[:12]}`), which may indicate rewritten upstream history."
        )

    commits_ahead_raw = run_git(upstream_repo, ["rev-list", "--count", f"{baseline_sha}..{head_sha}"]).stdout.strip()
    commits_ahead = int(commits_ahead_raw or "0")

    downstream_files = list_downstream_files(downstream_root, config.watched_dir)
    upstream_base_files = list_upstream_tree_files(upstream_repo, baseline_sha, config.watched_dir)
    upstream_head_files = list_upstream_tree_files(upstream_repo, head_sha, config.watched_dir)

    tracked_overrides, local_only_files = classify_files(
        downstream_files,
        upstream_base_files,
        upstream_head_files,
    )
    tracked_set = set(tracked_overrides)

    diff_raw = run_git(
        upstream_repo,
        ["diff", "--name-status", "-M", "-z", f"{baseline_sha}..{head_sha}"],
        text=False,
    ).stdout
    diff_entries = parse_name_status_z(diff_raw)

    watched_prefix = f"{config.watched_dir}/"
    impacted_overrides: list[ImpactedOverride] = []
    other_includes_changes: list[OtherUpstreamChange] = []

    for entry in diff_entries:
        is_tracked_rename = entry.status_code == "R" and (
            (entry.old_path in tracked_set) or (entry.new_path in tracked_set)
        )
        is_tracked_direct = entry.new_path in tracked_set

        if is_tracked_rename or is_tracked_direct:
            paths = [p for p in dict.fromkeys([entry.old_path, entry.new_path]) if p]
            additions, deletions, is_binary = _git_numstat_for_entry(upstream_repo, baseline_sha, head_sha, paths)
            commits = _git_commits_for_paths(upstream_repo, baseline_sha, head_sha, paths)
            diff_text = _git_diff_for_paths(upstream_repo, baseline_sha, head_sha, paths)

            impacted_overrides.append(
                ImpactedOverride(
                    path=entry.new_path,
                    old_path=entry.old_path if entry.status_code == "R" else None,
                    status=entry.status,
                    raw_status=entry.raw_status,
                    additions=additions,
                    deletions=deletions,
                    is_binary=is_binary,
                    commits=commits,
                    diff=diff_text,
                )
            )
        elif _entry_touches_dir(entry, watched_prefix):
            other_includes_changes.append(
                OtherUpstreamChange(
                    path=entry.new_path,
                    old_path=entry.old_path,
                    status=entry.status,
                    raw_status=entry.raw_status,
                )
            )

    impacted_overrides.sort(key=lambda item: item.path)
    other_includes_changes.sort(key=lambda item: item.path)

    fingerprint = _compute_fingerprint(baseline_sha, head_sha, impacted_overrides)
    resolved_downstream = downstream_source or (
        f"{config.downstream_repo}@{config.downstream_branch}"
        if config.downstream_repo.lower() not in ("", "self")
        else "self"
    )

    result = AnalysisResult(
        upstream_repo=config.upstream_repo,
        upstream_branch=config.upstream_branch,
        downstream_source=resolved_downstream,
        watched_dir=config.watched_dir,
        issue_label=config.issue_label,
        baseline_commit=baseline_sha,
        upstream_head=head_sha,
        commits_ahead=commits_ahead,
        has_changes=len(impacted_overrides) > 0,
        fingerprint=fingerprint,
        tracked_overrides=tracked_overrides,
        local_only_files=local_only_files,
        impacted_overrides=impacted_overrides,
        other_includes_changes=other_includes_changes,
        issue_assignees=list(config.issue_assignees),
        warnings=warnings,
    )

    base_short = baseline_sha[:7]
    head_short = head_sha[:7]
    file_issues: list[FileIssue] = []
    for item in impacted_overrides:
        file_key = item.old_path if (item.old_path and item.old_path in tracked_set) else item.path
        file_fp = _compute_file_fingerprint(baseline_sha, file_key, item)
        if item.old_path:
            title = f"Upstream update: {item.old_path} -> {item.path} ({item.status}) — {base_short}..{head_short}"
        else:
            title = f"Upstream update: {item.path} ({item.status}) — {base_short}..{head_short}"
        body = render_file_issue_markdown(result, item, file_key, file_fp)
        file_issues.append(
            FileIssue(
                file_key=file_key,
                path=item.path,
                old_path=item.old_path,
                status=item.status,
                fingerprint=file_fp,
                title=title,
                body=body,
            )
        )
    file_issues.sort(key=lambda issue: issue.file_key)
    result.file_issues = file_issues
    return result


def _github_compare_url(repo: str, base: str, head: str) -> str:
    return f"https://github.com/{repo}/compare/{base}...{head}"


def _github_commit_url(repo: str, sha: str) -> str:
    return f"https://github.com/{repo}/commit/{sha}"


def _github_blob_url(repo: str, ref: str, path: str) -> str:
    return f"https://github.com/{repo}/blob/{ref}/{path}"


def _format_line_stats(item: ImpactedOverride) -> str:
    if item.is_binary:
        return "binary"
    if item.additions is None or item.deletions is None:
        return "n/a"
    return f"+{item.additions} / -{item.deletions}"


def _enforce_max_chars(
    report: str,
    marker: str,
    max_total_chars: int,
    compare_url: str,
) -> str:
    """Truncate Markdown cleanly while preserving the leading HTML marker."""
    if len(report) <= max_total_chars:
        return report
    truncation_notice = (
        f"\n\n---\n\n> **Report truncated** to stay within GitHub limits ({max_total_chars} chars). "
        f"View the complete upstream diff on GitHub: {compare_url}\n"
    )
    budget = max(len(marker) + 1, max_total_chars - len(truncation_notice))
    trimmed = report[:budget].rstrip()
    if not trimmed.startswith(marker):
        trimmed = marker + "\n" + trimmed
    return trimmed[:budget].rstrip() + truncation_notice


def _format_diff_block(
    diff: str,
    file_path: str,
    max_diff_chars: int,
    compare_url: str,
    collapsible_threshold_lines: int | None = 0,
) -> list[str]:
    """Format a unified diff block, optionally collapsing long diffs in <details>."""
    diff_body = diff.rstrip()
    if not diff_body:
        diff_body = "(No textual diff available)"
    elif len(diff_body) > max_diff_chars:
        diff_body = (
            diff_body[:max_diff_chars].rstrip()
            + f"\n... [diff truncated at {max_diff_chars} characters; see full compare: {compare_url}]"
        )

    line_count = len(diff_body.splitlines())
    collapse = collapsible_threshold_lines is not None and line_count > collapsible_threshold_lines
    fenced = ["```diff", diff_body, "```"]
    if not collapse:
        return [*fenced, ""]
    return [
        "<details>",
        f"<summary>Unified diff for <code>{file_path}</code></summary>",
        "",
        *fenced,
        "",
        "</details>",
        "",
    ]


def render_file_issue_markdown(
    result: AnalysisResult,
    item: ImpactedOverride,
    file_key: str,
    file_fingerprint: str,
    max_diff_chars: int = 50000,
    max_total_chars: int = 60000,
) -> str:
    """Render a dedicated Markdown issue body for a single impacted 1:1 file."""
    marker = (
        f"<!-- upstream-sync:file={file_key}:base={result.baseline_commit}"
        f":head={result.upstream_head}:fingerprint={file_fingerprint} -->"
    )
    base_short = result.baseline_commit[:7]
    head_short = result.upstream_head[:7]
    compare_url = _github_compare_url(result.upstream_repo, result.baseline_commit, result.upstream_head)

    file_display = f"`{item.old_path}` -> `{item.path}`" if item.old_path else f"`{item.path}`"
    upstream_file_link = (
        f"[view at base `{base_short}`]({_github_blob_url(result.upstream_repo, result.baseline_commit, item.old_path or item.path)})"
        if item.status == "deleted"
        else f"[view at `{head_short}`]({_github_blob_url(result.upstream_repo, result.upstream_head, item.path)})"
    )

    lines: list[str] = [
        marker,
        f"## Upstream Change Detected: `{file_key}`",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Target file | {file_display} |",
        f"| Upstream change | `{item.status}` ({item.raw_status}) |",
        f"| Line stats | {_format_line_stats(item)} |",
        f"| Upstream | [`{result.upstream_repo}`](https://github.com/{result.upstream_repo}) (`{result.upstream_branch}`) |",
        f"| Downstream | `{result.downstream_source}` |",
        f"| Baseline commit | [`{base_short}`]({_github_commit_url(result.upstream_repo, result.baseline_commit)}) (`{result.baseline_commit}`) |",
        f"| Upstream HEAD | [`{head_short}`]({_github_commit_url(result.upstream_repo, result.upstream_head)}) ([compare]({compare_url})) |",
        f"| Upstream file | {upstream_file_link} |",
        "",
    ]

    if item.commits:
        lines.extend(["### Upstream Commits", ""])
        for commit in item.commits:
            commit_url = _github_commit_url(result.upstream_repo, commit.sha)
            lines.append(f"- [`{commit.short_sha}`]({commit_url}) ({commit.date}, {commit.author}): {commit.subject}")
        lines.append("")

    lines.extend(["### Unified Diff", ""])
    lines.extend(
        _format_diff_block(
            item.diff,
            item.path,
            max_diff_chars=max_diff_chars,
            compare_url=compare_url,
            collapsible_threshold_lines=150,
        )
    )

    lines.extend(
        [
            "### After Reconciling",
            "",
            "Once this file's upstream changes have been reviewed and incorporated into the downstream template, "
            "update `baseline_commit` in `.github/upstream-sync.json` to:",
            "",
            "```json",
            f'"baseline_commit": "{result.upstream_head}"',
            "```",
            "",
        ]
    )

    report = "\n".join(lines).rstrip() + "\n"
    return _enforce_max_chars(report, marker, max_total_chars, compare_url)


def render_markdown(
    result: AnalysisResult,
    max_diff_chars: int = 12000,
    max_total_chars: int = 60000,
) -> str:
    """Render a Markdown report with embedded deduplication marker and size safety caps."""
    marker = f"<!-- upstream-sync:base={result.baseline_commit}:head={result.upstream_head}:fingerprint={result.fingerprint} -->"
    base_short = result.baseline_commit[:7]
    head_short = result.upstream_head[:7]
    compare_url = _github_compare_url(result.upstream_repo, result.baseline_commit, result.upstream_head)

    lines: list[str] = [
        marker,
        f"## Upstream Template Monitor (`{result.upstream_repo}`)",
        "",
    ]

    if result.has_changes:
        lines.append(
            f"**Status:** Updates detected in **{len(result.impacted_overrides)}** customised 1:1 file(s) "
            f"under `{result.watched_dir}/`."
        )
    else:
        lines.append(
            f"**Status:** Up to date — no upstream changes affect customised 1:1 files in `{result.watched_dir}/`."
        )

    lines.extend(
        [
            "",
            "| Field | Value |",
            "| --- | --- |",
            f"| Upstream | [`{result.upstream_repo}`](https://github.com/{result.upstream_repo}) (`{result.upstream_branch}`) |",
            f"| Downstream | `{result.downstream_source}` (`{result.watched_dir}/`) |",
            f"| Baseline commit | [`{base_short}`]({_github_commit_url(result.upstream_repo, result.baseline_commit)}) (`{result.baseline_commit}`) |",
            f"| Upstream HEAD | [`{head_short}`]({_github_commit_url(result.upstream_repo, result.upstream_head)}) (`{result.upstream_head}`) |",
            f"| Commits ahead | {result.commits_ahead} ([compare]({compare_url})) |",
            f"| Impacted 1:1 overrides | {len(result.impacted_overrides)} of {len(result.tracked_overrides)} |",
            "",
        ]
    )

    if result.warnings:
        lines.append("> **Warnings:**")
        for warning in result.warnings:
            lines.append(f"> - {warning}")
        lines.append("")

    if result.has_changes:
        lines.extend(
            [
                "### Impacted 1:1 Customised Files",
                "",
                "| File | Change | Lines | Commits | Upstream |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for item in result.impacted_overrides:
            file_label = f"`{item.old_path}` -> `{item.path}`" if item.old_path else f"`{item.path}`"
            upstream_link = (
                f"[base `{base_short}`]({_github_blob_url(result.upstream_repo, result.baseline_commit, item.old_path or item.path)})"
                if item.status == "deleted"
                else f"[view at `{head_short}`]({_github_blob_url(result.upstream_repo, result.upstream_head, item.path)})"
            )
            lines.append(
                f"| {file_label} | `{item.status}` ({item.raw_status}) | {_format_line_stats(item)} | {len(item.commits)} | {upstream_link} |"
            )
        lines.append("")

        for item in result.impacted_overrides:
            heading = f"`{item.old_path}` -> `{item.path}`" if item.old_path else f"`{item.path}`"
            lines.extend([f"#### {heading} ({item.status})", ""])
            if item.commits:
                lines.append("Upstream commits:")
                for commit in item.commits:
                    commit_url = _github_commit_url(result.upstream_repo, commit.sha)
                    lines.append(f"- [`{commit.short_sha}`]({commit_url}) ({commit.date}, {commit.author}): {commit.subject}")
                lines.append("")

            lines.extend(
                _format_diff_block(
                    item.diff,
                    item.path,
                    max_diff_chars=max_diff_chars,
                    compare_url=compare_url,
                    collapsible_threshold_lines=0,
                )
            )

        lines.extend(
            [
                "### After Reconciling Changes",
                "",
                "Once these upstream updates have been reviewed and incorporated into the downstream template, "
                "update `baseline_commit` in `.github/upstream-sync.json` to:",
                "",
                "```json",
                f'"baseline_commit": "{result.upstream_head}"',
                "```",
                "",
            ]
        )

    impacted_paths = {item.path for item in result.impacted_overrides} | {
        item.old_path for item in result.impacted_overrides if item.old_path
    }
    lines.extend(
        [
            "<details>",
            f"<summary>Tracked 1:1 overrides ({len(result.tracked_overrides)})</summary>",
            "",
        ]
    )
    if result.tracked_overrides:
        for path in result.tracked_overrides:
            state = "Changed" if path in impacted_paths else "Unchanged"
            lines.append(f"- `{path}` — {state}")
    else:
        lines.append(f"- None found under `{result.watched_dir}/`.")
    lines.extend(["", "</details>", ""])

    lines.extend(
        [
            "<details>",
            f"<summary>Non-1:1 / local-only files in <code>{result.watched_dir}/</code> ({len(result.local_only_files)})</summary>",
            "",
            "These files exist downstream without an exact 1:1 path match in upstream and are excluded from alerts:",
            "",
        ]
    )
    if result.local_only_files:
        for path in result.local_only_files:
            lines.append(f"- `{path}`")
    else:
        lines.append("- None.")
    lines.extend(["", "</details>", ""])

    if result.other_includes_changes:
        lines.extend(
            [
                "<details>",
                f"<summary>Other upstream changes in <code>{result.watched_dir}/</code> (informational only, {len(result.other_includes_changes)})</summary>",
                "",
                "These upstream files are not currently overridden 1:1 downstream:",
                "",
            ]
        )
        for other in result.other_includes_changes:
            label = f"`{other.old_path}` -> `{other.path}`" if other.old_path else f"`{other.path}`"
            lines.append(f"- {label} — `{other.status}` ({other.raw_status})")
        lines.extend(["", "</details>", ""])

    report = "\n".join(lines).rstrip() + "\n"
    return _enforce_max_chars(report, marker, max_total_chars, compare_url)


def _clone_repo(repo_slug: str, branch: str, dest: Path, shallow: bool = False) -> Path:
    """Clone a GitHub repository into `dest`."""
    url = f"https://github.com/{repo_slug}.git"
    args = ["clone", "--branch", branch, "--single-branch"]
    if shallow:
        args.extend(["--depth", "1"])
    args.extend([url, str(dest)])
    run_git(None, args)
    return dest


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments."""
    parser = argparse.ArgumentParser(
        description="Check an upstream Git repository for updates touching downstream 1:1 overrides."
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(".github/upstream-sync.json"),
        help="Path to upstream sync JSON config (default: .github/upstream-sync.json).",
    )
    parser.add_argument(
        "--baseline",
        default=None,
        help="Optional upstream commit SHA override (defaults to config baseline_commit).",
    )
    parser.add_argument(
        "--upstream-path",
        type=Path,
        default=None,
        help="Optional path to an existing local upstream git checkout.",
    )
    parser.add_argument(
        "--downstream-path",
        type=Path,
        default=None,
        help="Optional path to an existing local downstream directory/repo.",
    )
    parser.add_argument(
        "--report-out",
        type=Path,
        default=None,
        help="Optional file path to write the rendered Markdown report.",
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        default=None,
        help="Optional file path to write the structured JSON result.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    args = parse_args(argv)
    config = load_config(args.config, baseline_override=args.baseline)

    temp_root = Path(tempfile.mkdtemp(prefix="upstream-sync-"))
    try:
        if args.upstream_path is not None:
            upstream_repo = args.upstream_path.resolve()
        else:
            upstream_repo = _clone_repo(
                config.upstream_repo,
                config.upstream_branch,
                temp_root / "upstream",
                shallow=False,
            )

        if args.downstream_path is not None:
            downstream_root = args.downstream_path.resolve()
            downstream_source = str(downstream_root)
        elif config.downstream_repo.lower() in ("", "self"):
            downstream_root = args.config.resolve().parent.parent
            if not (downstream_root / config.watched_dir).exists():
                downstream_root = Path.cwd().resolve()
            downstream_source = "self"
        else:
            downstream_root = _clone_repo(
                config.downstream_repo,
                config.downstream_branch,
                temp_root / "downstream",
                shallow=True,
            )
            downstream_source = f"{config.downstream_repo}@{config.downstream_branch}"

        result = analyze_upstream_delta(
            config=config,
            downstream_root=downstream_root,
            upstream_repo=upstream_repo,
            downstream_source=downstream_source,
        )
        markdown = render_markdown(result)

        if args.report_out is not None:
            args.report_out.parent.mkdir(parents=True, exist_ok=True)
            args.report_out.write_text(markdown, encoding="utf-8")
        if args.json_out is not None:
            args.json_out.parent.mkdir(parents=True, exist_ok=True)
            args.json_out.write_text(json.dumps(result.to_dict(), indent=2) + "\n", encoding="utf-8")

        print(
            f"Upstream {result.upstream_repo}@{result.upstream_head[:7]} vs baseline {result.baseline_commit[:7]}: "
            f"{result.commits_ahead} commit(s) ahead, {len(result.impacted_overrides)} impacted 1:1 override(s)."
        )
        return 0
    finally:
        safe_rmtree(temp_root)


if __name__ == "__main__":
    raise SystemExit(main())
