# ADHA FHIR Template Upstream Monitor

Automated GitHub Actions monitor that watches [`HL7/ig-template-base2`](https://github.com/HL7/ig-template-base2) for commits after a pinned `baseline_commit` that modify, rename, or delete any **1:1 customised file** in [`AuDigitalHealth/adha-template-base`](https://github.com/AuDigitalHealth/adha-template-base) under `includes/`.

## Scope (1:1 Direct Overrides Only)

The check script dynamically discovers all files under `includes/` in the downstream repository and compares their relative paths against `HL7/ig-template-base2`:

- **Tracked 1:1 overrides** (same relative path exists in upstream `includes/`): changes (`M`, `R`, `D`, etc.) trigger an alert with commit history and unified diffs.
- **Non-1:1 / local-only files** (e.g. `includes/_append.fragment-footer.html`, `includes/plain-language-description.html`): listed in the report audit section and excluded from alerts.
- **Other upstream `includes/` changes**: listed under an informational section only and do not trigger an alert.

## Repository Layout

- `.github/upstream-sync.json` — Upstream/downstream repos, `baseline_commit`, `watched_dir`, `issue_label`, and `issue_assignees` (defaults to `["robstwd"]`).
- `.github/workflows/upstream-monitor.yml` — Nightly GitHub Action (`0 14 * * *` UTC, midnight Brisbane AEST) + manual `workflow_dispatch`.
- `scripts/check_upstream.py` — Pure Python 3 standard-library script using `git` directly (produces Markdown report, per-file issue payloads, and structured JSON).
- `tests/test_check_upstream.py` — Offline `unittest` suite using temporary local Git repositories.

## How Issue Tracking Works

Whenever upstream changes affect one or more tracked 1:1 files under `includes/`, the workflow opens (or updates) **one GitHub Issue per impacted target file**, labelled `upstream-sync` and assigned to the users in `issue_assignees` (`robstwd`). Each issue includes the target file path, upstream commit history, and unified diff.

## Quick Start on GitHub (`robstwd`)

1. Push the latest commit on `main`:
   ```powershell
   git push origin main
   ```
2. In GitHub, open **Actions → Monitor Upstream HL7 IG Template → Run workflow**:
   - To trigger an immediate test issue against a known upstream change, enter `277831234d34254526a433fe91b8bc1a6c7c62a6` as **`baseline_commit`**.
   - Use **`dry_run: true`** first if you want to inspect the Job Summary and uploaded `upstream-sync-report` artifact without creating GitHub Issues.
   - Run with **`dry_run: false`** (the default) to create the per-file `upstream-sync` issue assigned to `robstwd`.

## Updating the Baseline After Reconciling Changes

Once you have reviewed and incorporated the upstream changes into `AuDigitalHealth/adha-template-base`:

1. Update `"baseline_commit"` in `.github/upstream-sync.json` to the new upstream `HEAD` SHA shown in the tracking Issue (and push to `main`).
2. On the next scheduled or manual workflow run (without a `baseline_commit` override), any resolved per-file issue is automatically commented on and closed.

## Moving Into `AuDigitalHealth/adha-template-base`

When you are ready to incorporate this monitor directly into `AuDigitalHealth/adha-template-base`:

1. Copy these three files into `AuDigitalHealth/adha-template-base`:
   - `.github/workflows/upstream-monitor.yml`
   - `.github/upstream-sync.json`
   - `scripts/check_upstream.py`
2. Change `"downstream_repo"` in `.github/upstream-sync.json` from `"AuDigitalHealth/adha-template-base"` to `"self"` so the workflow reads its own local `includes/` directory directly without cloning a separate repo.

## Preparing for Phase 2 (Automated Reconciliation)

`scripts/check_upstream.py` also outputs `upstream-result.json` (uploaded as a workflow artifact) and preserves `baseline_commit`, which provides the common ancestor needed for future 3-way merge automation (e.g. `git merge-file` across upstream base, upstream head, and ADHA downstream files).

## Running Tests Locally

```powershell
python3 -m unittest discover -s tests -v
```
