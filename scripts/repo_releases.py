"""Release-channel selection helpers for patch repository updates.

Stable is the default. GitHub prereleases are opt-in and must contain a
published .mpp asset. GitLab's Releases API does not expose a prerelease flag,
so prerelease mode is intentionally unsupported for GitLab repositories.
"""

from __future__ import annotations

from collections.abc import Mapping
import re
from typing import Any


RELEASE_CHANNELS = frozenset({"stable", "prerelease"})


def normalize_release_channel(value: Any = None) -> str:
    """Return a validated release channel; omitted values remain stable."""
    channel = str("stable" if value is None else value).strip().lower()
    if channel not in RELEASE_CHANNELS:
        allowed = ", ".join(sorted(RELEASE_CHANNELS))
        raise ValueError(f"Invalid release channel {value!r}; expected one of: {allowed}")
    return channel


def _has_mpp_asset(release: Mapping[str, Any]) -> bool:
    assets = release.get("assets")
    if not isinstance(assets, list):
        return False

    for asset in assets:
        if not isinstance(asset, Mapping):
            continue
        name = str(asset.get("name") or "")
        url = str(asset.get("browser_download_url") or "")
        if name.lower().endswith(".mpp") and url:
            return True
    return False


def select_github_release(payload: Any, channel: str = "stable") -> dict[str, Any] | None:
    """Select the newest published GitHub release matching the requested channel.

    Prerelease mode considers only published prereleases with a downloadable
    .mpp asset. It never silently falls back to a stable release.
    """
    channel = normalize_release_channel(channel)
    if isinstance(payload, Mapping):
        candidates = [payload]
    elif isinstance(payload, list):
        candidates = payload
    else:
        return None

    eligible: list[dict[str, Any]] = []
    for item in candidates:
        if not isinstance(item, Mapping):
            continue
        release = dict(item)
        if release.get("draft") is True:
            continue
        if channel == "prerelease" and release.get("prerelease") is not True:
            continue
        if channel == "stable" and release.get("prerelease") is True:
            continue
        if not str(release.get("tag_name") or "").strip():
            continue
        if not _has_mpp_asset(release):
            continue
        eligible.append(release)

    if not eligible:
        return None

    # ISO-8601 timestamps sort lexicographically; use tag as a deterministic
    # final tie-breaker when two releases have the same publication timestamp.
    return max(
        eligible,
        key=lambda release: (
            str(release.get("published_at") or release.get("created_at") or ""),
            str(release.get("tag_name") or ""),
        ),
    )


def repo_release_changed(cached_version: Any, current_tag: str) -> bool:
    """Compare release identity while supporting the legacy numeric-list cache."""
    current_tag = str(current_tag or "").strip()
    if not current_tag:
        return True

    if isinstance(cached_version, str):
        return cached_version.strip() != current_tag

    if isinstance(cached_version, list):
        cached_numbers: list[int] = []
        for value in cached_version:
            try:
                cached_numbers.append(int(value))
            except (TypeError, ValueError):
                return True

        # Older AutoMorph versions stored only re.findall(r"\d+", tag_name).
        current_numbers = [int(value) for value in re.findall(r"\d+", current_tag)]
        is_plain_numeric_tag = bool(
            re.fullmatch(r"[vV]?\d+(?:[.-]\d+)*", current_tag)
        )
        return not (
            is_plain_numeric_tag
            and cached_numbers
            and cached_numbers == current_numbers
        )

    return True
