# Smart Digest & Lagging App Visibility Design

## Intent
Surface **why** builds were skipped and **which active version is still being served** when a newer target version fails to patch—without spamming Discord on quiet no-op runs.

## Goals & Non-Goals
- **Goals:**
  - Track structured skip reasons per package (`already_published`, `missing_apk_location`, `missing_apk_file`, `missing_metadata`, `excluded`) during `github_release.main()`.
  - Enrich `send_apprise_failure_notification()` with the active/lagging release still live on GitHub Releases (e.g., `Still serving: x-lg-v12.19.1-release.0`), plus any non-trivial skip reasons (missing APK/metadata).
  - Enrich `send_apprise_notification()` with a compact **Skipped / Unchanged** summary line when items are published.
  - Add an optional `APPRISE_NOTIFY_ON_SKIP=false` env var so users can opt into a digest even when 0 apps were published and 0 failed.
  - Surface lagging status (`Lagging behind v<target>`) in `README.md` dashboard and `catalog.json` when `patch_failures` is passed to `publish_repo_readme` / `publish_repo_catalog`.
- **Non-Goals:**
  - Do not touch `web/` or change upstream `scripts/main.py` hook signature (`patch_failures` is already passed).

## Approach
1. Track `skipped_items: list[dict[str, str]]` in `github_release.main()` alongside `published_items`.
2. In `send_apprise_failure_notification()`, look up the active published version in `release_state` for each failed package and include `Still serving: <tag>` (with `<release_url>`) when present.
3. In `send_apprise_notification()`, append a compact `### Unchanged / Skipped` summary grouped by reason when `skipped_items` is non-empty (and send a skipped-only digest when `APPRISE_NOTIFY_ON_SKIP=true` and `published_items` is empty).
4. Persist `last_failed_targets` in `release_state` (updated from `patch_failures`, cleared when a package publishes a new version) so `README.md` and `catalog.json` show a `⚠️ Lagging (failed v<target>)` indicator.
