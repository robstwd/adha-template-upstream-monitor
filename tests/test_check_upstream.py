"""Offline unit tests for scripts/check_upstream.py."""

from __future__ import annotations

from pathlib import Path
import json
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import check_upstream  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")


def _write_and_commit(repo: Path, files: dict[str, str], message: str) -> str:
    for rel_path, content in files.items():
        target = repo / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


class CheckUpstreamTests(unittest.TestCase):
    """Test suite for upstream delta detection and report rendering."""

    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test-upstream-sync-"))
        self.upstream = self.temp_dir / "upstream"
        self.downstream = self.temp_dir / "downstream"
        _init_repo(self.upstream)
        _init_repo(self.downstream)

        self.baseline = _write_and_commit(
            self.upstream,
            {
                "includes/fragment-pagebegin.html": "<div>base-begin</div>\n",
                "includes/fragment-header.html": "<header>base-header</header>\n",
                "includes/fragment-footer.html": "<footer>base-footer</footer>\n",
                "includes/fragment-pageTable.html": "<table>base</table>\n",
            },
            "Initial upstream baseline",
        )

        _write_and_commit(
            self.downstream,
            {
                "includes/fragment-pagebegin.html": "<div>adha-begin</div>\n",
                "includes/fragment-header.html": "<header>adha-header</header>\n",
                "includes/_append.fragment-footer.html": "<div>adha-append</div>\n",
                "includes/plain-language-description.html": "<p>adha-only</p>\n",
            },
            "Downstream customisations",
        )

    def tearDown(self) -> None:
        check_upstream.safe_rmtree(self.temp_dir)

    def _make_config(
        self,
        baseline: str | None = None,
        issue_assignees: tuple[str, ...] = ("robstwd",),
    ) -> check_upstream.SyncConfig:
        return check_upstream.SyncConfig(
            upstream_repo="HL7/ig-template-base2",
            upstream_branch="main",
            baseline_commit=baseline or self.baseline,
            downstream_repo="AuDigitalHealth/adha-template-base",
            downstream_branch="main",
            watched_dir="includes",
            issue_label="upstream-sync",
            issue_assignees=issue_assignees,
        )

    def test_detects_direct_override_modification(self) -> None:
        head = _write_and_commit(
            self.upstream,
            {
                "includes/fragment-pagebegin.html": "<div>base-begin</div>\n<div>added-line</div>\n",
            },
            "Update fragment-pagebegin",
        )

        result = check_upstream.analyze_upstream_delta(self._make_config(), self.downstream, self.upstream)

        self.assertTrue(result.has_changes)
        self.assertEqual(result.baseline_commit, self.baseline)
        self.assertEqual(result.upstream_head, head)
        self.assertEqual(result.commits_ahead, 1)
        self.assertEqual(
            result.tracked_overrides,
            ["includes/fragment-header.html", "includes/fragment-pagebegin.html"],
        )
        self.assertEqual(
            result.local_only_files,
            ["includes/_append.fragment-footer.html", "includes/plain-language-description.html"],
        )
        self.assertEqual(len(result.impacted_overrides), 1)
        item = result.impacted_overrides[0]
        self.assertEqual(item.path, "includes/fragment-pagebegin.html")
        self.assertEqual(item.status, "modified")
        self.assertEqual(item.additions, 1)
        self.assertEqual(item.deletions, 0)
        self.assertEqual(len(item.commits), 1)
        self.assertEqual(item.commits[0].subject, "Update fragment-pagebegin")
        self.assertIn("+<div>added-line</div>", item.diff)

    def test_excludes_non_1_to_1_append_and_local_files(self) -> None:
        _write_and_commit(
            self.upstream,
            {
                "includes/fragment-footer.html": "<footer>updated-footer</footer>\n",
            },
            "Update upstream footer only",
        )

        result = check_upstream.analyze_upstream_delta(self._make_config(), self.downstream, self.upstream)

        self.assertFalse(result.has_changes)
        self.assertEqual(result.impacted_overrides, [])
        self.assertEqual(len(result.other_includes_changes), 1)
        self.assertEqual(result.other_includes_changes[0].path, "includes/fragment-footer.html")

    def test_detects_rename_and_deletion_of_tracked_overrides(self) -> None:
        # Use substantial content on fragment-header.html so git's rename detector matches cleanly.
        rich_header = "\n".join(f"<div class='line-{i}'>header content {i}</div>" for i in range(12)) + "\n"
        base_with_rich = _write_and_commit(
            self.upstream,
            {"includes/fragment-header.html": rich_header},
            "Expand header for rename test",
        )

        _git(self.upstream, "mv", "includes/fragment-header.html", "includes/fragment-header-v2.html")
        _git(self.upstream, "rm", "includes/fragment-pagebegin.html")
        _git(self.upstream, "commit", "-m", "Rename header and delete pagebegin")

        result = check_upstream.analyze_upstream_delta(
            self._make_config(baseline=base_with_rich),
            self.downstream,
            self.upstream,
        )

        self.assertTrue(result.has_changes)
        by_path = {item.path: item for item in result.impacted_overrides}
        self.assertIn("includes/fragment-header-v2.html", by_path)
        self.assertEqual(by_path["includes/fragment-header-v2.html"].status, "renamed")
        self.assertEqual(by_path["includes/fragment-header-v2.html"].old_path, "includes/fragment-header.html")

        self.assertIn("includes/fragment-pagebegin.html", by_path)
        self.assertEqual(by_path["includes/fragment-pagebegin.html"].status, "deleted")

    def test_other_upstream_includes_changes_are_informational_only(self) -> None:
        _write_and_commit(
            self.upstream,
            {
                "includes/fragment-accessible.html": "<div>a11y</div>\n",
                "includes/fragment-pageTable.html": "<table>updated</table>\n",
            },
            "Add accessible fragment and update pageTable",
        )

        result = check_upstream.analyze_upstream_delta(self._make_config(), self.downstream, self.upstream)

        self.assertFalse(result.has_changes)
        self.assertEqual(result.impacted_overrides, [])
        other_paths = {item.path: item.status for item in result.other_includes_changes}
        self.assertEqual(
            other_paths,
            {
                "includes/fragment-accessible.html": "added",
                "includes/fragment-pageTable.html": "modified",
            },
        )
        report = check_upstream.render_markdown(result)
        self.assertIn("Up to date", report)
        self.assertIn("informational only", report)

    def test_no_change_when_baseline_equals_head(self) -> None:
        result = check_upstream.analyze_upstream_delta(self._make_config(), self.downstream, self.upstream)

        self.assertFalse(result.has_changes)
        self.assertEqual(result.commits_ahead, 0)
        self.assertEqual(result.impacted_overrides, [])
        self.assertEqual(result.other_includes_changes, [])
        report = check_upstream.render_markdown(result)
        self.assertIn("<!-- upstream-sync:base=", report)
        self.assertIn("Up to date", report)

    def test_report_truncation_preserves_marker_and_respects_limit(self) -> None:
        big_lines = "\n".join(f"<p>Line {i:04d} with extra content for diff sizing</p>" for i in range(400)) + "\n"
        _write_and_commit(
            self.upstream,
            {"includes/fragment-pagebegin.html": big_lines},
            "Large change to fragment-pagebegin",
        )

        result = check_upstream.analyze_upstream_delta(self._make_config(), self.downstream, self.upstream)
        report = check_upstream.render_markdown(result, max_diff_chars=1500, max_total_chars=2500)

        self.assertLessEqual(len(report), 2500)
        self.assertTrue(report.startswith(f"<!-- upstream-sync:base={self.baseline}:head={result.upstream_head}:fingerprint={result.fingerprint} -->"))
        self.assertIn("Report truncated", report)

    def test_load_config_parses_issue_assignees_variants(self) -> None:
        base_payload = {
            "upstream_repo": "HL7/ig-template-base2",
            "baseline_commit": self.baseline,
        }

        cfg_list = self.temp_dir / "cfg-list.json"
        cfg_list.write_text(
            json.dumps({**base_payload, "issue_assignees": [" robstwd ", "", "alice"]}),
            encoding="utf-8",
        )
        self.assertEqual(check_upstream.load_config(cfg_list).issue_assignees, ("robstwd", "alice"))

        cfg_str = self.temp_dir / "cfg-str.json"
        cfg_str.write_text(
            json.dumps({**base_payload, "issue_assignees": " robstwd "}),
            encoding="utf-8",
        )
        self.assertEqual(check_upstream.load_config(cfg_str).issue_assignees, ("robstwd",))

        cfg_default = self.temp_dir / "cfg-default.json"
        cfg_default.write_text(json.dumps(base_payload), encoding="utf-8")
        self.assertEqual(check_upstream.load_config(cfg_default).issue_assignees, ())

    def test_generates_one_file_issue_per_impacted_target_with_assignees(self) -> None:
        head = _write_and_commit(
            self.upstream,
            {
                "includes/fragment-pagebegin.html": "<div>base-begin</div>\n<div>v2</div>\n",
                "includes/fragment-header.html": "<header>base-header-v2</header>\n",
            },
            "Update two overridden includes",
        )

        result = check_upstream.analyze_upstream_delta(self._make_config(), self.downstream, self.upstream)

        self.assertEqual(result.issue_assignees, ["robstwd"])
        self.assertEqual(len(result.file_issues), 2)

        by_key = {issue.file_key: issue for issue in result.file_issues}
        self.assertEqual(
            sorted(by_key.keys()),
            ["includes/fragment-header.html", "includes/fragment-pagebegin.html"],
        )

        pagebegin_issue = by_key["includes/fragment-pagebegin.html"]
        self.assertIn("includes/fragment-pagebegin.html", pagebegin_issue.title)
        self.assertIn(f"{self.baseline[:7]}..{head[:7]}", pagebegin_issue.title)
        self.assertTrue(
            pagebegin_issue.body.startswith(
                f"<!-- upstream-sync:file=includes/fragment-pagebegin.html:base={self.baseline}:head={head}:fingerprint={pagebegin_issue.fingerprint} -->"
            )
        )
        self.assertIn("Update two overridden includes", pagebegin_issue.body)
        self.assertIn("+<div>v2</div>", pagebegin_issue.body)

    def test_file_fingerprint_ignores_unrelated_head_commits_but_updates_on_target_change(self) -> None:
        _write_and_commit(
            self.upstream,
            {"includes/fragment-pagebegin.html": "<div>base-begin</div>\n<div>step-1</div>\n"},
            "Change pagebegin step 1",
        )
        first = check_upstream.analyze_upstream_delta(self._make_config(), self.downstream, self.upstream)
        fp_first = first.file_issues[0].fingerprint

        # Unrelated upstream commit advancing HEAD should NOT alter fragment-pagebegin's fingerprint.
        _write_and_commit(
            self.upstream,
            {"includes/fragment-pageTable.html": "<table>unrelated</table>\n"},
            "Unrelated pageTable change",
        )
        second = check_upstream.analyze_upstream_delta(self._make_config(), self.downstream, self.upstream)
        self.assertEqual(second.file_issues[0].fingerprint, fp_first)

        # A subsequent commit touching fragment-pagebegin SHOULD update its fingerprint.
        _write_and_commit(
            self.upstream,
            {"includes/fragment-pagebegin.html": "<div>base-begin</div>\n<div>step-2</div>\n"},
            "Change pagebegin step 2",
        )
        third = check_upstream.analyze_upstream_delta(self._make_config(), self.downstream, self.upstream)
        self.assertNotEqual(third.file_issues[0].fingerprint, fp_first)

    def test_render_file_issue_markdown_truncation_preserves_marker(self) -> None:
        big_lines = "\n".join(f"<p>Line {i:04d} with extra content for diff sizing</p>" for i in range(400)) + "\n"
        _write_and_commit(
            self.upstream,
            {"includes/fragment-pagebegin.html": big_lines},
            "Large change to fragment-pagebegin",
        )

        result = check_upstream.analyze_upstream_delta(self._make_config(), self.downstream, self.upstream)
        item = result.impacted_overrides[0]
        issue = result.file_issues[0]
        rendered = check_upstream.render_file_issue_markdown(
            result,
            item,
            issue.file_key,
            issue.fingerprint,
            max_diff_chars=1500,
            max_total_chars=2500,
        )

        self.assertLessEqual(len(rendered), 2500)
        self.assertTrue(
            rendered.startswith(
                f"<!-- upstream-sync:file=includes/fragment-pagebegin.html:base={self.baseline}:head={result.upstream_head}:fingerprint={issue.fingerprint} -->"
            )
        )
        self.assertIn("Report truncated", rendered)


if __name__ == "__main__":
    unittest.main()
