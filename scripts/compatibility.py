"""Generic compatibility parsing and profile selection for Morphe patch bundles.

Morphe's list-patches --with-packages --with-versions output is the source
of truth. A package can appear more than once for the same patch (for example,
separate compatibility tracks that share an Android package ID), and each
entry can list multiple versions. Empty version lists mean any version.
"""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
import re

UNIVERSAL_PACKAGE = "*"
LATEST_VERSION_SENTINEL = "0.0.0"

_INDEX_RE = re.compile(r"(?m)^[^\r\n]*\bIndex:[ \t]*\d+[ \t]*$")
_NAME_RE = re.compile(r"(?m)^Name:\s*(.*?)\s*$")
_PACKAGE_RE = re.compile(r"(?m)^[ \t]*Package name:\s*(.*?)\s*$")
_VERSIONS_HEADER_RE = re.compile(r"(?m)^[ \t]*Compatible versions:\s*$")
_STOP_VERSION_RE = re.compile(
    r"^(?:Version codes|Package name|Form factor|Compatible versions|Options|Name|Enabled|Description):(?:\s|$)",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class PatchCompatibility:
    """One enabled patch's compatibility information for one source."""

    patch_name: str
    repo: str
    versions: tuple[str, ...] = ()  # Empty means compatible with any version.

    def supports(self, version: str) -> bool:
        return not self.versions or version in self.versions


@dataclass(frozen=True, slots=True)
class CompatibilityProfile:
    """Versions that have the same exact set of enabled patch implementations."""

    versions: tuple[str, ...]
    patches: Mapping[str, PatchCompatibility]

    @property
    def patch_count(self) -> int:
        return len(self.patches)

    @property
    def repositories(self) -> frozenset[str]:
        return frozenset(item.repo for item in self.patches.values())


@dataclass(frozen=True, slots=True)
class ProfileSelection:
    profile: CompatibilityProfile
    ordered_versions: tuple[str, ...]
    reason: str


def _version_lines(section: str) -> tuple[str, ...] | None:
    """Read all version lines after a Morphe Compatible versions heading.

    None means that the package entry has no version restriction.
    """
    header = _VERSIONS_HEADER_RE.search(section)
    if not header:
        return None

    versions: list[str] = []
    seen: set[str] = set()
    for line in section[header.end() :].splitlines():
        value = line.strip()
        if not value:
            continue
        if _STOP_VERSION_RE.match(value):
            break
        if value not in seen:
            seen.add(value)
            versions.append(value)

    return tuple(versions) if versions else None


def _merge_versions(
    current: tuple[str, ...] | None,
    incoming: tuple[str, ...] | None,
) -> tuple[str, ...] | None:
    # An unrestricted entry takes precedence over a finite list.
    if current is None or incoming is None:
        return None
    return tuple(dict.fromkeys((*current, *incoming)))


def parse_morphe_patch_compatibility(output: str) -> dict[str, dict[str, tuple[str, ...] | None]]:
    """Parse Morphe list-patches output into patch -> package -> versions.

    A missing package mapping means the patch does not target that package.
    The * package key represents a universal patch. A value of None means
    any version; otherwise it is the full tuple of supported versions.
    """
    if not isinstance(output, str) or not output.strip():
        return {}

    blocks = _INDEX_RE.split(output)
    if len(blocks) == 1 and not _NAME_RE.search(output):
        return {}

    parsed: dict[str, dict[str, tuple[str, ...] | None]] = {}
    for block in blocks:
        name_match = _NAME_RE.search(block)
        if not name_match:
            continue
        patch_name = name_match.group(1).strip()
        if not patch_name:
            continue

        package_entries = list(_PACKAGE_RE.finditer(block))
        patch_packages: dict[str, tuple[str, ...] | None] = {}
        if not package_entries:
            # Morphe omits Compatible packages entirely for true universal
            # patches. They still participate in every app profile.
            patch_packages[UNIVERSAL_PACKAGE] = None
        else:
            for index, match in enumerate(package_entries):
                raw_package = match.group(1).strip()
                package_name = (
                    UNIVERSAL_PACKAGE
                    if raw_package.casefold() in {"(universal)", "universal", "(any)", "any"}
                    else raw_package
                )
                section_end = (
                    package_entries[index + 1].start()
                    if index + 1 < len(package_entries)
                    else len(block)
                )
                versions = _version_lines(block[match.end() : section_end])
                if package_name in patch_packages:
                    patch_packages[package_name] = _merge_versions(
                        patch_packages[package_name], versions
                    )
                else:
                    patch_packages[package_name] = versions

        existing = parsed.setdefault(patch_name, {})
        for package_name, versions in patch_packages.items():
            if package_name in existing:
                existing[package_name] = _merge_versions(existing[package_name], versions)
            else:
                existing[package_name] = versions

    return parsed


def versions_for_package(
    patch_metadata: Mapping[str, tuple[str, ...] | None], package_name: str
) -> tuple[str, ...] | None:
    """Return supported versions, () for any version, or None if unrelated."""
    matching = [
        patch_metadata[key]
        for key in (package_name, UNIVERSAL_PACKAGE)
        if key in patch_metadata
    ]
    if not matching:
        return None
    if any(versions is None for versions in matching):
        return ()
    return tuple(dict.fromkeys(version for versions in matching for version in (versions or ())))


def version_sort_key(
    version: str,
) -> tuple[tuple[tuple[int, object], ...], int, tuple[tuple[int, object], ...], str]:
    """Sort versions naturally, preferring an unsuffixed build for equal numeric versions.

    A suffix such as "-SECONDARY" remains a valid fallback, but must not outrank
    the canonical version when both have the same numeric components. A higher
    numeric version still outranks a lower one regardless of its suffix.
    """
    value = str(version).strip()
    numeric_match = re.match(r"^(\d+(?:\.\d+)*)(.*)$", value)
    if numeric_match:
        numeric_core = tuple(
            (0, int(part)) for part in numeric_match.group(1).split(".")
        )
        suffix = numeric_match.group(2).strip()
        suffix_tokens = tuple(
            (0, int(token)) if token.isdigit() else (1, token.casefold())
            for token in re.findall(r"\d+|[A-Za-z]+", suffix)
        )
        return numeric_core, int(not suffix), suffix_tokens, value.casefold()

    # Retain the previous natural ordering for non-numeric version schemes.
    tokens = tuple(
        (0, int(token)) if token.isdigit() else (1, token.casefold())
        for token in re.findall(r"\d+|[A-Za-z]+", value)
    )
    return tokens, 1, (), value.casefold()


def build_compatibility_profiles(
    patches_by_alias: Mapping[str, Mapping[str, PatchCompatibility]],
    repo_order: Sequence[str] = (),
) -> list[CompatibilityProfile]:
    """Group target versions by their exact compatible enabled-patch set.

    Repo order is respected when several repositories provide a compatible
    implementation for the same logical alias. Exact-version entries outrank
    unrestricted entries.
    """
    candidate_versions = {
        version
        for repo_patches in patches_by_alias.values()
        for patch in repo_patches.values()
        for version in patch.versions
    }
    has_unrestricted_patch = any(
        not patch.versions
        for repo_patches in patches_by_alias.values()
        for patch in repo_patches.values()
    )
    if not candidate_versions:
        if not has_unrestricted_patch:
            return []
        candidate_versions = {LATEST_VERSION_SENTINEL}

    repo_rank = {repo: index for index, repo in enumerate(repo_order)}
    grouped: dict[
        tuple[tuple[str, str, str], ...],
        tuple[list[str], dict[str, PatchCompatibility]],
    ] = {}

    for version in sorted(candidate_versions, key=version_sort_key, reverse=True):
        selected: dict[str, PatchCompatibility] = {}
        for alias, repo_patches in patches_by_alias.items():
            compatible = [
                patch for patch in repo_patches.values() if patch.supports(version)
            ]
            if not compatible:
                continue
            compatible.sort(
                key=lambda patch: (
                    0 if patch.versions and version in patch.versions else 1,
                    repo_rank.get(patch.repo, len(repo_rank)),
                    patch.repo,
                    patch.patch_name,
                )
            )
            selected[alias] = compatible[0]

        if not selected:
            continue

        signature = tuple(
            sorted((alias, patch.repo, patch.patch_name) for alias, patch in selected.items())
        )
        if signature not in grouped:
            grouped[signature] = ([], selected)
        grouped[signature][0].append(version)

    profiles = [
        CompatibilityProfile(
            versions=tuple(sorted(versions, key=version_sort_key, reverse=True)),
            patches=dict(selected),
        )
        for versions, selected in grouped.values()
    ]
    return sorted(
        profiles,
        key=lambda profile: version_sort_key(profile.versions[0]),
        reverse=True,
    )


def select_compatibility_profile(
    profiles: Sequence[CompatibilityProfile],
    preferred_version: str | None = None,
    previous_versions: Sequence[str] = (),
) -> ProfileSelection | None:
    """Select a profile without crossing compatibility tracks during fallback.

    An explicit preference wins and fails closed if unsupported. Next,
    preserve the profile of the most recently successful build. On a first
    build, choose the profile covering the most enabled aliases; ties go to
    the newest supported version.
    """
    if not profiles:
        return None

    preferred = str(preferred_version or "").strip()
    if preferred:
        for profile in profiles:
            if preferred in profile.versions:
                ordered = (preferred, *(v for v in profile.versions if v != preferred))
                return ProfileSelection(profile, ordered, f"configured preferred version {preferred}")
        for profile in profiles:
            if LATEST_VERSION_SENTINEL in profile.versions:
                return ProfileSelection(
                    profile,
                    (preferred,),
                    f"configured preferred version {preferred} on an unrestricted profile",
                )
        return None

    for previous in previous_versions:
        version = str(previous or "").strip()
        if not version:
            continue
        for profile in profiles:
            if version in profile.versions:
                # Preserve the compatibility profile, but still try its newest
                # supported version first rather than pinning an old APK forever.
                return ProfileSelection(
                    profile,
                    profile.versions,
                    f"previous successful compatibility profile ({version})",
                )
        for profile in profiles:
            if LATEST_VERSION_SENTINEL in profile.versions:
                return ProfileSelection(
                    profile,
                    profile.versions,
                    f"previous successful unrestricted profile ({version})",
                )

    best_count = max(profile.patch_count for profile in profiles)
    best_profiles = [profile for profile in profiles if profile.patch_count == best_count]
    selected = max(best_profiles, key=lambda profile: version_sort_key(profile.versions[0]))
    reason = (
        f"most enabled patch aliases ({best_count}); newest version breaks ties"
        if len(profiles) > 1
        else "only available compatibility profile"
    )
    return ProfileSelection(selected, selected.versions, reason)


def build_target_options(
    source_bundles: Mapping[str, Sequence[Mapping[str, object]]],
    selected_patches: Mapping[str, PatchCompatibility] | Sequence[PatchCompatibility],
) -> list[dict[str, object]]:
    """Merge source options and enable only patch implementations in one profile.

    Source option structures are never modified. Bundles with the same Morphe
    SHA-256 are deduplicated; selected patch names are unioned across duplicate
    source references to the same bundle. Bundles without a SHA stay distinct.
    """
    patches = (
        list(selected_patches.values())
        if isinstance(selected_patches, Mapping)
        else list(selected_patches)
    )
    allowed_by_repo: dict[str, set[str]] = {}
    for patch in patches:
        allowed_by_repo.setdefault(patch.repo, set()).add(patch.patch_name)

    merged: dict[str, dict[str, object]] = {}
    allowed_by_bundle: dict[str, set[str]] = {}

    for repo, entries in source_bundles.items():
        allowed_names = allowed_by_repo.get(repo, set())
        for index, source_entry in enumerate(entries):
            if not isinstance(source_entry, Mapping):
                continue
            meta = source_entry.get("meta")
            sha = meta.get("sha256") if isinstance(meta, Mapping) else None
            bundle_key = f"sha:{sha}" if sha else f"source:{repo}:{index}"
            if bundle_key not in merged:
                merged[bundle_key] = deepcopy(dict(source_entry))
                allowed_by_bundle[bundle_key] = set()

            source_patch_map = source_entry.get("patches")
            if isinstance(source_patch_map, Mapping):
                allowed_by_bundle[bundle_key].update(
                    name for name in allowed_names if name in source_patch_map
                )

    output: list[dict[str, object]] = []
    for bundle_key, entry in merged.items():
        patch_map = entry.get("patches")
        if isinstance(patch_map, MutableMapping):
            allowed_names = allowed_by_bundle[bundle_key]
            for patch_name, patch_data in patch_map.items():
                if isinstance(patch_data, MutableMapping):
                    patch_data["enabled"] = bool(
                        patch_data.get("enabled", False) and patch_name in allowed_names
                    )
        output.append(entry)

    return output
