# Smart Digest & Lagging App Visibility Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add structured skip-reason tracking, lagging-version context in Discord/Apprise failure alerts, an optional `APPRISE_NOTIFY_ON_SKIP=false` quiet-run opt-in, and lagging indicators in `README.md` and `catalog.json`.

**Architecture:** Extend `scripts/github_release.py` to collect `skipped_items` during `main()`, persist `last_failed_targets` in `release_state`, pass lagging/skip context to `send_apprise_notification` and `send_apprise_failure_notification`, and render lagging notes in `publish_repo_readme` and `publish_repo_catalog`.

**Architecture Diagram:**

```mermaid
graph TD
    A[github_release.main] --> B[skipped_items + last_failed_targets]
    B --> C[send_apprise_notification]
    B --> D[send_apprise_failure_notification]
    B --> E[publish_repo_readme & publish_repo_catalog]
```

**Tech Stack:** Python 3.12+, `unittest`, `apprise` (Markdown notifications)

**Spec:** `docs/superpowers/specs/2026-12-08-smart-digest-design.md`

## Global Constraints
- Keep `web/` 100% untouched.
- Never break existing callers of `send_apprise_notification(published_items, repo)` or `send_apprise_failure_notification(patch_failures, cert_mismatches, repo)` (new parameters must have defaults).
- Keep Discord link previews suppressed using `<https://...>`.

---

### Task 1: Track `skipped_items` & `last_failed_targets` in `github_release.py`

**Files:**
- Modify: `scripts/github_release.py`
- Modify: `example.env`, `default_compose.yaml`, `README.md`

- [ ] Add `_record_failed_targets_state(release_state, patch_failures, published_items)` to store `release_state["_failed_targets"]` for failed packages and clear them when a package publishes a new release.
- [ ] Track `skipped_items` in `github_release.main()` (distinguishing `already_published`, `inactive`, `missing_apk_location`, `missing_apk_file`, `missing_metadata`).
- [ ] Add `APPRISE_NOTIFY_ON_SKIP` (default `false`) to `example.env`, `default_compose.yaml`, and `README.md`.

### Task 2: Enrich Apprise Digests & Dashboard (`README.md` / `catalog.json`)

**Files:**
- Modify: `scripts/github_release.py`

- [ ] Update `send_apprise_notification(published_items, repo, skipped_items=None)` to include a compact `### Unchanged / Skipped` summary when `skipped_items` is non-empty, and send a skipped-only digest when `APPRISE_NOTIFY_ON_SKIP=true` and `published_items` is empty.
- [ ] Update `send_apprise_failure_notification(patch_failures, cert_mismatches, repo, release_state=None, skipped_items=None)` to include `Still serving: <tag> (<release_url>)` for failed packages that have an active release in `release_state`, plus non-trivial skip reasons (`missing_apk_location`, `missing_apk_file`, `missing_metadata`).
- [ ] Update `_collect_active_published_records()`, `publish_repo_readme()`, and `publish_repo_catalog()` to include `lagging_target` from `release_state.get("_failed_targets")` (`⚠️ Lagging (failed v<target>)` in `README.md` and `"lagging_target"` in `catalog.json`).

### Task 3: Unit Tests & Verification

**Files:**
- Modify: `tests/test_github_release.py`

- [ ] Add `test_18_smart_digest_lagging_and_skip_reasons` covering:
  - Failure alert showing `Still serving: <tag>` with `<https://...>` link and missing-APK skip reason.
  - Release digest showing `### Unchanged / Skipped` summary, plus `APPRISE_NOTIFY_ON_SKIP=true` quiet-run digest.
  - `README.md` and `catalog.json` showing lagging status when `_failed_targets` is set, and clearing it on publish.
- [ ] Run `python -B -m unittest tests/test_version_matching.py tests/test_github_release.py tests/test_release_identity.py tests/test_release_safety.py tests/test_sync_workflow.py -v` and confirm 100% pass.
