import json
import os
import re
import requests
import hashlib
import subprocess
import urllib.parse
from pathlib import Path
import logging
from datetime import datetime
from pyaxmlparser.axmlprinter import AXMLPrinter
from zipfile import ZipFile

from compatibility import (
    LATEST_VERSION_SENTINEL,
    CompatibilityProfile,
    PatchCompatibility,
    build_compatibility_profiles,
    build_target_options,
    parse_morphe_patch_compatibility,
    select_compatibility_profile,
    versions_for_package,
)
from repo_releases import repo_release_changed, select_github_release


logger = logging.getLogger(__name__)

class Morphe:

    def __init__(self, project_root: Path, original_dir: Path, patched_dir: Path, architecture: str, detailed_app_list: dict[str, dict], repo_details: dict[str, dict], low_spec_mode: bool, force: bool, base_url: str) -> None:
        self.project_root = project_root
        self.repo_details = repo_details
        self.arch = architecture
        self.low_spec_mode = low_spec_mode
        self.detailed_patch_list = detailed_app_list
        self.force = force
        self.base_url = base_url
        
        self.options_dir = project_root / "tools" / "automorph-data" / "options"
        self.original_dir = original_dir
        self.patched_dir = patched_dir
        self.state_dir = project_root / "tools" / "automorph-data" / "state" 
        self.morphe_location = project_root / "tools" / "morphe.jar"
        
        self.repo_versions_json = self.state_dir / "repo_versions.json"
        self.options_checksum_json = self.state_dir / "options_checksum.json"

        self.repo_search: dict[str, set[str]] = {}
        self.enabled_patches_per_app: dict[str, dict[str, dict[str, str]]]
        self.compatibility_profiles: dict[str, CompatibilityProfile] = {}
        self.repo_release_failures: set[str] = set()

    def get_cached_repo(self, repo: str) -> Path | None:
        owner = self.repo_details[repo]['owner']
        repo_name = self.repo_details[repo]['repo_name']
        cached_repo_dir = self.project_root / "tools" / "morphe-data" / "patches" / f"{owner}-{repo_name}"

        if not cached_repo_dir.is_dir():
            logger.error(f"\n[!] Skipping options for '{owner}/{repo_name}': cache directory does not exist.")
            return None

        cached_repo = next(cached_repo_dir.iterdir(), None)
        
        return cached_repo

#################################
#             MAIN              #
#################################

    def package_req_main(self) -> tuple[dict[str, list[str]], dict] | None:
        self.repo_search = self.scan_updates()

        if self.force:
            (package_name, details), = self.detailed_patch_list.items()
            failed_repos = getattr(self, "repo_release_failures", set())
            selected_repos = [repo for repo in details["repos"] if repo not in failed_repos]
            self.repo_search = dict.fromkeys(selected_repos, {package_name})
            if failed_repos.intersection(details["repos"]):
                logger.error(
                    f"[!] Forced rebuild will skip repositories whose configured release "
                    f"could not be resolved or cached: {sorted(failed_repos.intersection(details['repos']))}"
                )

        if not self.repo_search:
            logger.info("\n[✓] No updated option files or new/updated repos found.\n Exiting...")
            return None
        
        enabled_patches_per_app, all_enabled_repos = self.options_main()
        package_version_req, enabled_patches_per_app_versions = self.get_patch_versions_main(enabled_patches_per_app, all_enabled_repos)
        return package_version_req, enabled_patches_per_app_versions

#################################
#    FIND NEW/UPDATED REPOS     #
#################################

    def scan_updates(self) -> dict[str, set[str]]:
        new_repo_versions = self.find_repo_version()
        # A prerelease opt-in must never reuse a previously cached stable bundle
        # when no published prerelease can be resolved.
        self.repo_release_failures = {
            repo
            for repo, details in self.repo_details.items()
            if details.get("release_channel", "stable") == "prerelease"
            and repo not in new_repo_versions
        }
        updated_repos = self.check_repo_update(new_repo_versions)

        if updated_repos:
            cached_repos = self.build_repo_cache(updated_repos)
            cache_failures = set(updated_repos) - cached_repos
            self.repo_release_failures.update(cache_failures)

            # Do not record a release tag unless its bundle was downloaded.
            # Otherwise a transient network failure would suppress retries.
            cacheable_versions = {
                repo: tag
                for repo, tag in new_repo_versions.items()
                if repo not in updated_repos or repo in cached_repos
            }
            self.write_repo_versions_json(cacheable_versions)

        if all(repo in updated_repos for repo in self.repo_details):
            return {
                repo: packages
                for repo, packages in updated_repos.items()
                if repo not in self.repo_release_failures
            }

        option_updates = self.check_options_change(updated_repos)
        return {
            repo: packages
            for repo, packages in option_updates.items()
            if repo not in self.repo_release_failures
        }

    def find_repo_version(self) -> dict[str, str]:
        """Resolve the selected release tag for each configured patch repository."""
        repo_version: dict[str, str] = {}

        for repo in self.repo_details:
            details = self.repo_details[repo]
            owner = details['owner']
            repo_name = details['repo_name']
            repo_type = details['repo_type']
            channel = details.get("release_channel", "stable")

            if not owner or not repo_name:
                logger.error(f"Unable to find owner or repo of {repo}")
                return {}

            headers = {
                "User-Agent": "MorpheUpdater",
                "Accept": "application/json",
            }

            if repo_type == 'github':
                if channel == "prerelease":
                    api_url = f"https://api.github.com/repos/{owner}/{repo_name}/releases?per_page=100"
                else:
                    api_url = f"https://api.github.com/repos/{owner}/{repo_name}/releases/latest"

                token = os.getenv("GITHUB_TOKEN")
                if token:
                    headers["Authorization"] = f"Bearer {token}"

            elif repo_type == 'gitlab':
                if channel != "stable":
                    raise ValueError(
                        f"Prerelease channel is not supported for GitLab repository {repo}"
                    )
                project_path = urllib.parse.quote(f"{owner}/{repo_name}", safe="")
                api_url = f"https://gitlab.com/api/v4/projects/{project_path}/releases/permalink/latest"

            else:
                logger.warning(f" └── [✗] Unknown repo type: {repo_type} for {repo}")
                continue

            details.update({'api_url': api_url, 'headers': headers})

            try:
                response = requests.get(api_url, headers=headers, timeout=10)
                response.raise_for_status()
                payload = response.json()

                if repo_type == 'github':
                    selected_release = select_github_release(payload, channel)
                    if selected_release is None:
                        channel_label = "prerelease" if channel == "prerelease" else "stable release"
                        logger.warning(
                            f" └── [!] No published {channel_label} with a downloadable .mpp asset "
                            f"found for '{owner}/{repo_name}'."
                        )
                        continue
                else:
                    selected_release = payload if isinstance(payload, dict) else None

                tag_name = str((selected_release or {}).get("tag_name") or "").strip()
                if not tag_name:
                    logger.warning(f" └── [!] Release response for '{owner}/{repo_name}' has no tag name.")
                    continue

                # Reuse the exact release that was checked for updates; don't
                # perform a second selection that could race a newer release.
                details["release_data"] = selected_release
                repo_version[repo] = tag_name

            except (requests.exceptions.RequestException, ValueError) as e:
                logger.error(f" └── [!] Failed checking release for {owner}/{repo_name}: {e}")

        return repo_version

    def check_repo_update(self, new_repo_versions: dict[str, str]) -> dict[str, set[str]]:
        repo_search = {}

        if self.repo_versions_json.is_file():
            logger.info("[*] Checking for repo updates...")
            try:
                with open(self.repo_versions_json, "r", encoding="utf-8") as f:
                    cached_data = json.load(f)
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning(
                    f" └── [!] Could not read repo_versions.json ({exc}); refreshing configured repositories."
                )
                cached_data = {}

            if not isinstance(cached_data, dict):
                logger.warning(" └── [!] repo_versions.json has an unexpected schema; refreshing configured repositories.")
                cached_data = {}

            for repo in self.repo_details:
                owner = self.repo_details[repo]['owner']
                if repo not in cached_data:
                    logger.info(f" └── [!] {owner} repo is new. Will add to updated repos list")
                    repo_search[repo] = self.check_repo(repo)
                elif repo not in new_repo_versions:
                    logger.warning(f" └── [✗] {owner} repo missing from parsed versions. Skipping.")
                elif repo_release_changed(cached_data[repo], new_repo_versions[repo]):
                    logger.info(
                        f" └── [!] Selected release changed for {owner} repo "
                        f"({cached_data[repo]} -> {new_repo_versions[repo]}). "
                        "Will add to updated repos list."
                    )
                    repo_search[repo] = self.check_repo(repo)
                else:
                    logger.info(
                        f" └── [✓] Selected release {new_repo_versions[repo]} of {owner} already used."
                    )

        else:
            logger.info(f"[*] No repo_versions.json found. Adding all repos to updated repos list...")
            for repo in self.repo_details:
                repo_search[repo] = self.check_repo(repo)

        return repo_search

    def build_repo_cache(self, updated_repos: dict[str, set[str]]) -> set[str]:
        cached_repos: set[str] = set()
        for repo in updated_repos:
            details = self.repo_details[repo]
            owner = details['owner']
            repo_name = details['repo_name']
            repo_type = details['repo_type']
            response = details.get("release_data")

            # find_repo_version normally supplies the selected release object.
            # Keep a defensive fetch path for direct callers and older structures.
            if response is None:
                api_url = details['api_url']
                headers = details['headers']
                try:
                    res = requests.get(api_url, headers=headers, timeout=15)
                    res.raise_for_status()
                    payload = res.json()
                    response = (
                        select_github_release(payload, details.get("release_channel", "stable"))
                        if repo_type == "github"
                        else payload
                    )
                except (requests.exceptions.RequestException, ValueError) as e:
                    status = getattr(getattr(e, "response", None), "status_code", None)
                    if status == 404:
                        logger.error(f" └── [!] Repo or release not found (404) for '{owner}/{repo_name}'. Skipping...")
                    else:
                        logger.error(f" └── [!] Failed checking release for '{owner}/{repo_name}': {e}")
                    continue

            if not isinstance(response, dict):
                logger.error(f" └── [!] No usable release metadata for '{owner}/{repo_name}'.")
                continue

            if repo_type == 'github':
                asset_list = response.get("assets", [])
            elif repo_type == 'gitlab':
                asset_list = response.get("assets", {}).get("links", [])
            else:
                logger.warning(f" └── [!] Unknown repo type: {repo_type} for {repo}")
                continue

            mpp_asset = next(
                (asset for asset in asset_list if str(asset.get("name") or "").lower().endswith(".mpp")),
                None,
            )
            if not mpp_asset:
                logger.error("No .mpp asset found in release.")
                continue

            download_url = (
                mpp_asset.get("browser_download_url")
                if repo_type == "github"
                else mpp_asset.get("direct_asset_url")
            )
            file_name = mpp_asset.get("name")
            tag_name = str(response.get('tag_name') or "").strip()

            if not download_url or not file_name or not tag_name:
                logger.error(f" └── [!] Release '{tag_name or 'unknown'}' has an incomplete .mpp asset entry.")
                continue

            dest = (
                self.project_root
                / "tools"
                / "morphe-data"
                / "patches"
                / f"{owner}-{repo_name}"
                / f"{tag_name}__{file_name}"
            )
            dest.parent.mkdir(parents=True, exist_ok=True)

            dl_headers = {"User-Agent": "MorpheDownloader"}
            tmp_path = dest.with_suffix(".tmp")
            try:
                with requests.get(download_url, headers=dl_headers, stream=True, timeout=60) as r:
                    r.raise_for_status()
                    with open(tmp_path, "wb") as f:
                        for chunk in r.iter_content(chunk_size=128 * 1024):
                            if chunk:
                                f.write(chunk)
                tmp_path.replace(dest)

                # Preserve the previous working cache until the new bundle has
                # downloaded and atomically replaced successfully.
                for item in dest.parent.iterdir():
                    if item.is_file() and item != dest and item.suffix.lower() in {".mpp", ".tmp"}:
                        item.unlink(missing_ok=True)

                logger.info(f" └── [✓] Download complete for '{owner}': {dest.name}")
                details['cached_repo'] = {'cached_mpp_path': dest}
                cached_repos.add(repo)
            except (requests.exceptions.RequestException, OSError) as e:
                logger.error(f" └── [!] Download failed for '{file_name}': {e}")
                tmp_path.unlink(missing_ok=True)
                continue

        return cached_repos

    def check_options_change(self, updated_repos: dict[str, set[str]]) -> dict[str, set[str]]:
        logger.info(f"\n[*] Checking for updates to options files...")

        repo_options_list = []
        for app, details in self.detailed_patch_list.items():
            app_options_dir = self.options_dir / app
            expected_repos = details.get('repos', [])

            for repo in expected_repos:
                if repo in self.repo_details:
                    expected_options = app_options_dir / f"{self.repo_details[repo]['owner']}_options.json"
                    if not expected_options.is_file():
                        updated_repos.setdefault(repo, set()).add(app)
            
            repo_options_list.extend(app_options_dir.glob('*.json'))

        checksums = self.generate_checksum(repo_options_list)

        try: 
            with open(self.options_checksum_json) as f:
                cached_checksums = json.load(f)

        except FileNotFoundError:
            logger.info(f" └── [!] No checksum json found. Will add all repos to update repos list...")
            for repo in self.repo_details:
                updated_repos[repo] = self.check_repo(repo)
            return updated_repos

        for options_json, checksum in checksums.items():
            cached_checksum = cached_checksums.get(options_json)
            if cached_checksum is None:
                for k, v in cached_checksums.items():
                    if k.endswith(options_json):
                        cached_checksum = v
                        break

            if cached_checksum is not None:
                if not checksum == cached_checksum:
                    options_file = options_json.split("/")[-1]
                    package_name = options_json.split("/")[-2]
                    options_owner = options_json.split("/")[-1].split("_options.json")[0]
                    owner_to_repo = {d['owner']: r for r, d in self.repo_details.items()}

                    logger.info(f" └── [!] Options file '{package_name}/{options_file}' has changed. Will add to update repos list.")
          
                    if options_owner not in owner_to_repo:
                        logger.warning(f" └── [!] Could not locate repo for '{options_owner}'. Skipping...")
                        continue
                    matched_repo = owner_to_repo[options_owner]
                    updated_repos.setdefault(matched_repo, set()).add(package_name)
        return updated_repos
                    
    def write_repo_versions_json(self, new_repo_versions: dict[str, str]) -> None:
        logger.info("\n[*] Updating/creating repo version cache...")

        data = {}
        if self.repo_versions_json.is_file():
            try:
                with open(self.repo_versions_json, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    data = loaded
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning(
                    f" └── [!] Could not read existing repo version cache ({exc}); recreating it."
                )

        data.update(new_repo_versions)
        self.repo_versions_json.parent.mkdir(parents=True, exist_ok=True)

        try:
            with open(self.repo_versions_json, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, sort_keys=True)
                f.write("\n")
            logger.info(f" └── [✓] '{self.repo_versions_json.name}' successfully updated.")
        except OSError as e:
            logger.error(f" └── [!] Failed to write {self.repo_versions_json.name}: {e}")

    def check_repo(self, repo: str | None = None) -> set[str]:
        app_set = set()

        helper = {package_name: details['repos'] for package_name, details in self.detailed_patch_list.items()}

        for package, repos in helper.items():
            if repo in repos:
                app_set.add(package)

        return app_set

    def get_cached_repo_path(self, owner: str, repo_name: str, repo: str) -> Path | None:
        mpp_path = self.repo_details.get(repo, {}).get("cached_repo", {}).get("cached_mpp_path")

        if not mpp_path:
            cached_dir = self.project_root / "tools" / "morphe-data" / "patches" / f"{owner}-{repo_name}"
            if cached_dir.is_dir():
                mpp_path = next((f for f in cached_dir.iterdir() if f.is_file() and f.name.endswith(".mpp")), None)
                if mpp_path:
                    self.repo_details.setdefault(repo, {}).setdefault("cached_repo", {})["cached_mpp_path"] = mpp_path
                else:
                    logger.warning(f" └── [!] Unable to find cached repo mpp for {owner}")
                    return None
            else:
                return None

        return mpp_path if mpp_path else None

#################################
#           OPTIONS             #
#################################

    def options_main(self) -> tuple[dict[str, dict[str, dict[str, str]]], set[str]]:
        repo_options_locations = self.make_options()
        checksums = self.generate_checksum(repo_options_locations)
        self.write_options_checksum_json(checksums)
        self.enabled_patches_per_app, all_enabled_repos = self.filter_repos()

        return self.enabled_patches_per_app, all_enabled_repos
        
    def make_options(self) -> list[Path]:
        repo_options_locations = []

        for repo in self.repo_search:     
            cached_repo = self.get_cached_repo(repo)  

            if not cached_repo:
                continue

            owner = self.repo_details[repo]['owner']

            logger.info(f"\n[*] Creating options json(s) from cached repo: '{cached_repo.parent.name}/{cached_repo.name}'")  

            for package_name in self.repo_search[repo]:
                app_options_dir = self.options_dir / package_name
                app_options_dir.mkdir(parents=True, exist_ok=True)
                repo_options = app_options_dir / f"{owner}_options.json" 

                result = subprocess.run(
                    [
                        "java",
                        "-jar",
                        str(self.morphe_location),
                        "options-create",
                        "-p",
                        cached_repo,
                        "-o",
                        str(repo_options),
                        "-f",
                        package_name,
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                
                if result.returncode in (130, 143, -2, -15, -9) or result.returncode < 0:
                    logger.critical("\n └── [!] Options creation cancelled by user.")
                    raise KeyboardInterrupt("Cancelled by user")

                if result.returncode == 0:
                    logger.info(f" └── [✓] Created options file: '{repo_options.name}' for '{package_name}'.")
                    repo_options_locations.append(repo_options)
                else:
                    logger.error(f" └── [✗] Failed to create options for '{package_name}' from '{repo}'.")
                    if result.stderr and result.stderr.strip():
                        logger.error(result.stderr.strip())

        return repo_options_locations

    def filter_repos(self) -> tuple[dict[str, dict[str, dict[str, str]]], set[str]]:
        enabled_patches_per_app = {}
        all_enabled_repos = set()

        for app, details in self.detailed_patch_list.items():
            app_options_dir = self.options_dir / app
            for repo in details.get('repos', []):
                owner = self.repo_details.get(repo, {}).get('owner')
                options_file_name = app_options_dir / f"{owner}_options.json"

                if not options_file_name.is_file():
                    continue

                with open(options_file_name, "r", encoding="utf-8") as f:
                    cached_data = json.load(f)

                    if isinstance(cached_data, list) and cached_data:
                        patches_dict = cached_data[-1].get('patches', {})
                    elif isinstance(cached_data, dict):
                        patches_dict = cached_data.get('patches', {})
                    else:
                        patches_dict = {}

                    for patch, values in patches_dict.items():
                        alias = patch
                        alias_map = self.detailed_patch_list[app].get('patch_aliases', {})
                        if patch in alias_map:
                            alias = alias_map[patch]

                        if isinstance(values, dict) and values.get('enabled'):
                            enabled_patches_per_app.setdefault(app, {}).setdefault(alias, {})[repo] = patch
                            all_enabled_repos.add(repo)

        return enabled_patches_per_app, all_enabled_repos

    def generate_checksum(self, repo_options_locations: list[Path]) -> dict[str, str]:
        checksums = {}

        for options_path in repo_options_locations:
            try:
                rel_path = options_path.relative_to(self.options_dir).as_posix()
            except ValueError:
                rel_path = str(options_path)

            try:
                with open(options_path, "r", encoding="utf-8") as f:
                    data = json.load(f)

                # get just the last block to avoid only time changes
                if isinstance(data, list) and data:
                    patch_data = data[-1].get("patches", {})
                elif isinstance(data, dict):
                    patch_data = data.get("patches", {})
                else:
                    patch_data = {}

                normalised = json.dumps(patch_data, sort_keys=True, separators=(",", ":"))
                checksums[rel_path] = hashlib.sha256(normalised.encode("utf-8")).hexdigest()
            except Exception as e:
                logger.error(f" └── [!] Failed computing checksum for {options_path}: {e}")

        return checksums
        
    def write_options_checksum_json(self, checksums: dict[str, str]) -> None:
        logger.info("\n[*] Updating option checksum cache...")

        existing_checksums = {}

        if self.options_checksum_json.is_file():
            try:
                with open(
                    self.options_checksum_json, "r", encoding="utf-8"
                ) as f:
                    existing_checksums = json.load(f)
            except Exception as e:
                logger.error(f" └── [!] Failed reading checksum cache: {e}")

        existing_checksums.update(checksums)

        self.options_checksum_json.parent.mkdir(parents=True, exist_ok=True)
        with open(self.options_checksum_json, "w", encoding="utf-8") as f:
            json.dump(existing_checksums, f, indent=2, sort_keys=True)

    def merge_target_repos(
        self,
        package_name: str,
        repos: set[str],
        version_name: str,
        selected_patches: dict[str, PatchCompatibility],
    ) -> Path:
        """Create an isolated Morphe options file for one selected profile.

        The cached source options are user-owned settings. This method only
        modifies fresh in-memory copies and never toggles the saved options.
        """
        app_options_dir = self.options_dir / package_name
        source_bundles: dict[str, list[dict]] = {}

        configured_repos = self.detailed_patch_list.get(package_name, {}).get("repos", [])
        ordered_repos = [repo for repo in configured_repos if repo in repos]
        ordered_repos.extend(sorted(repo for repo in repos if repo not in ordered_repos))

        for repo in ordered_repos:
            owner = self.repo_details[repo]["owner"]
            options_file = app_options_dir / f"{owner}_options.json"
            if not options_file.is_file():
                raise ValueError(f"Options file is missing for selected repository {owner}: {options_file}")

            try:
                with options_file.open("r", encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, json.JSONDecodeError) as exc:
                raise ValueError(f"Unable to read options for selected repository {owner}: {exc}") from exc

            if isinstance(data, dict):
                entries = [data]
            elif isinstance(data, list):
                entries = data
            else:
                raise ValueError(f"Unexpected options format for selected repository {owner}")

            source_bundles[repo] = entries

        merged_bundles = build_target_options(source_bundles, selected_patches)
        if not merged_bundles:
            raise ValueError(f"No usable options bundles found for {package_name} v{version_name}")

        profile_signature = sorted(
            (alias, patch.repo, patch.patch_name)
            for alias, patch in selected_patches.items()
        )
        cache_key = hashlib.sha256(
            json.dumps([version_name, profile_signature], sort_keys=True).encode("utf-8")
        ).hexdigest()[:16]
        output = app_options_dir / ".generated" / f"{package_name}_target_options_{cache_key}.json"
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("w", encoding="utf-8") as f:
            json.dump(merged_bundles, f, indent=2)

        enabled_count = sum(
            1
            for bundle in merged_bundles
            for patch in (bundle.get("patches") or {}).values()
            if isinstance(patch, dict) and patch.get("enabled")
        )
        logger.info(
            f" └── [✓] Created isolated options for {package_name} v{version_name}: "
            f"{enabled_count} profile-compatible patch(es). Saved source options unchanged."
        )
        return output

#################################
#      GET PATCH VERSOINS       #
#################################

    def get_patch_versions_main(
        self,
        enabled_patches_per_app: dict[str, dict[str, dict[str, str]]],
        enabled_repos: set[str],
    ) -> tuple[
        dict[str, list[str]],
        dict[str, dict[str, dict[str, PatchCompatibility]]],
    ]:
        enabled_patches_per_app_versions = self.get_patch_versions(
            enabled_repos, enabled_patches_per_app
        )
        package_req = self.find_package_req(enabled_patches_per_app_versions)
        return package_req, enabled_patches_per_app_versions

    def get_patch_versions(
        self,
        enabled_repos: set[str],
        enabled_patches_per_app: dict[str, dict[str, dict[str, str]]],
    ) -> dict[str, dict[str, dict[str, PatchCompatibility]]]:
        logger.info(f"\n[*] Searching for patches in {len(enabled_repos)} repos:")
        enabled_patches_per_app_versions: dict[
            str, dict[str, dict[str, PatchCompatibility]]
        ] = {}

        for repo in enabled_repos:
            logger.info(f" ├── {repo}")
            cached_repo = self.get_cached_repo(repo)
            if not cached_repo:
                continue

            result = subprocess.run(
                [
                    "java",
                    "-jar",
                    str(self.morphe_location),
                    "list-patches",
                    "--patches",
                    cached_repo,
                    "--with-packages",
                    "--with-versions",
                ],
                capture_output=True,
                text=True,
                check=False,
            )

            if result.returncode in (130, 143, -2, -15, -9) or result.returncode < 0:
                logger.critical("\n │     └── [!] Patch listing cancelled by user.")
                raise KeyboardInterrupt("Patch listing cancelled by user")

            if result.returncode != 0:
                err_msg = (
                    result.stderr.strip().splitlines()[-1]
                    if result.stderr and result.stderr.strip()
                    else "Unknown error"
                )
                logger.error(
                    f" │     └── [✗] Repo search failed (exit code {result.returncode}): {err_msg}"
                )
                continue

            logger.info(f" │     └── [✓] Success!")
            parsed_patches = parse_morphe_patch_compatibility(result.stdout)

            for package_name, aliases in enabled_patches_per_app.items():
                for alias, repo_patches in aliases.items():
                    patch_name = repo_patches.get(repo)
                    if not patch_name:
                        continue

                    metadata = parsed_patches.get(patch_name)
                    versions = versions_for_package(metadata or {}, package_name)
                    if versions is None:
                        logger.warning(
                            f" │     └── [!] Enabled patch '{patch_name}' from {repo} "
                            f"does not declare compatibility for {package_name}; excluding it."
                        )
                        continue

                    enabled_patches_per_app_versions.setdefault(
                        package_name, {}
                    ).setdefault(alias, {})[repo] = PatchCompatibility(
                        patch_name=patch_name,
                        repo=repo,
                        versions=versions,
                    )

        return enabled_patches_per_app_versions

    def _previous_patched_versions(self, package_name: str) -> list[str]:
        """Return prior successful APK versions, newest build first."""
        patched_json = self.state_dir / "patched.json"
        previous: list[tuple[float, str]] = []

        try:
            if patched_json.is_file():
                with patched_json.open("r", encoding="utf-8") as f:
                    registry = json.load(f)
                package_versions = registry.get(package_name, {}) if isinstance(registry, dict) else {}
                if isinstance(package_versions, dict):
                    for version, entry in package_versions.items():
                        if not isinstance(entry, dict):
                            continue
                        metadata = entry.get("metadata") or {}
                        timestamp = 0.0
                        if isinstance(metadata, dict):
                            raw_ms = metadata.get("time_ms")
                            if raw_ms is not None:
                                try:
                                    timestamp = float(raw_ms) / 1000.0
                                except (TypeError, ValueError):
                                    timestamp = 0.0
                            if not timestamp and metadata.get("time"):
                                try:
                                    timestamp = datetime.strptime(
                                        str(metadata["time"]), "%Y-%m-%d %H:%M:%S"
                                    ).timestamp()
                                except (TypeError, ValueError):
                                    timestamp = 0.0
                        previous.append((timestamp, str(version)))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning(f"[!] Unable to read previous patched versions for {package_name}: {exc}")

        if not previous:
            package_dir = self.patched_dir / package_name
            if package_dir.is_dir():
                for version_dir in package_dir.iterdir():
                    if not version_dir.is_dir():
                        continue
                    apk = version_dir / f"{package_name}_{version_dir.name}_patched.apk"
                    if apk.is_file():
                        previous.append((apk.stat().st_mtime, version_dir.name))

        previous.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [version for _, version in previous]

    def find_package_req(
        self,
        enabled_patches_per_app_versions: dict[
            str, dict[str, dict[str, PatchCompatibility]]
        ],
    ) -> dict[str, list[str]]:
        package_requirements: dict[str, list[str]] = {}
        self.compatibility_profiles = {}

        for package_name, aliases in enabled_patches_per_app_versions.items():
            app_config = self.detailed_patch_list.get(package_name, {})
            repo_order = app_config.get("repos", [])
            profiles = build_compatibility_profiles(aliases, repo_order)
            preferred_version = app_config.get("preferred_version")
            previous_versions = self._previous_patched_versions(package_name)

            selection = select_compatibility_profile(
                profiles,
                preferred_version=preferred_version,
                previous_versions=previous_versions,
            )
            if selection is None:
                if preferred_version:
                    logger.error(
                        f"[!] No compatibility profile for {package_name} supports "
                        f"preferred_version '{preferred_version}'. Skipping this app."
                    )
                else:
                    logger.warning(
                        f"[!] No compatible patch profile found for {package_name}. Skipping this app."
                    )
                continue

            self.compatibility_profiles[package_name] = selection.profile
            package_requirements[package_name] = list(selection.ordered_versions)

            logger.info(
                f"\n[*] {package_name}: discovered {len(profiles)} compatibility profile(s)."
            )
            for profile in profiles:
                logger.info(
                    f" ├── {', '.join(profile.versions)} "
                    f"({profile.patch_count} enabled patch alias(es))"
                )
            logger.info(
                f" └── Selected profile: {', '.join(selection.profile.versions)} "
                f"({selection.reason})."
            )

        return package_requirements

    def check_options_to_use(
        self,
        package_name: str,
        target_version: str,
    ) -> tuple[set[str], Path]:
        profile = self.compatibility_profiles.get(package_name)
        if profile is None:
            raise ValueError(f"No compatibility profile was selected for {package_name}")

        if (
            target_version not in profile.versions
            and LATEST_VERSION_SENTINEL not in profile.versions
        ):
            raise ValueError(
                f"Target {target_version} is outside the selected compatibility profile "
                f"({', '.join(profile.versions)}). Refusing to cross profiles."
            )

        repos = {patch.repo for patch in profile.patches.values()}
        if not repos:
            raise ValueError(f"No repositories selected for {package_name} v{target_version}")

        options_to_use = self.merge_target_repos(
            package_name,
            repos,
            target_version,
            dict(profile.patches),
        )
        logger.info(
            f"[*] Using {len(profile.patches)} profile-compatible patch alias(es) "
            f"from {len(repos)} repo(s) for {package_name} v{target_version}."
        )
        return repos, options_to_use

    def patch(self, package_name: str, version_name: str, repos: set[str], options_to_use: Path, striplibs: bool, strat: int) -> tuple[bool, Path | str | None, str | None, dict | None]:
        dest = None

        cmd = ["java"]

        if self.low_spec_mode:
            tmp_dir = self.project_root / "tmp"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            cmd += ["-Xms128m", "-Xmx1536m", f"-Djava.io.tmpdir={tmp_dir}"]

        cmd += ["-jar", str(self.morphe_location), "patch"]

        if not repos:
            logger.error(" └── [!] Repo list is empty.")
            return False, dest, "Repo list is empty.", None

        if len(repos) == 1:
            dest = "one_repo" 

        for repo in repos:
            owner = self.repo_details[repo]['owner']
            repo_name = self.repo_details[repo]['repo_name']
            mpp_path = self.get_cached_repo_path(owner, repo_name, repo)

            if not mpp_path:
                raise FileNotFoundError(f"No cached .mpp bundle found for {owner}/{repo_name}")

            cmd += ["--patches", str(mpp_path)]

        if striplibs:
            cmd += ["--striplibs", self.arch]

        output_dest = self.patched_dir / package_name / version_name / f"{package_name}_{version_name}_patched.apk"
        output_dest.parent.mkdir(parents=True, exist_ok=True)
        result_dest = output_dest.parent / "result.json"
        version_dir = self.original_dir / package_name / version_name
        candidate_names = (
            f"{package_name}.xapk",
            f"{package_name}.apk",
            f"{package_name}-{version_name}.xapk",
            f"{package_name}-{version_name}.apk",
        )
        input_package = next((version_dir / name for name in candidate_names if (version_dir / name).is_file()), None)

        if input_package is None:
            logger.error(f"No apk or xapk found for {package_name}, version: {version_name}")
            return False, dest, f"No APK or XAPK found for {package_name} v{version_name}", None

        cmd += ["--result-file", str(result_dest), "--options-file", str(options_to_use)]

        if strat == 1:
            cmd += ["--force"]

        cmd += ["--out", str(output_dest), str(input_package)]

        try:
            logger.info(f"[*] Attempting to patch package: {package_name}, version: {version_name}...")
            logger.debug(f"Patch command:\n{cmd}\n")
            subprocess.run(cmd, capture_output=True, text=True, check=True)

            if output_dest.is_file():
                now = datetime.now()
                timestamp = now.strftime("%Y-%m-%d %H:%M:%S")
                time_ms = int(now.timestamp() * 1000)
                logger.info(f" └── [✓] Successfully patched {package_name} v{version_name}")
                return True, output_dest, result_dest, {'time': timestamp, 'time_ms': time_ms}
            else:
                logger.error(" └── [!] Java exited with code 0, but output APK was not found.")
                return False, dest, "Java exited with code 0, but output APK was not found.", None

        except subprocess.CalledProcessError as e:
            if e.returncode in (130, 143, -2, -15, -9) or e.returncode < 0:
                logger.critical("\n └── [!] Patch process cancelled by user.")
                raise KeyboardInterrupt("Patching interrupted by user")
            error_msg = next((line.strip() for line in e.stderr.splitlines() if line.strip()), "Unknown CLI error") if e.stderr else "Unknown CLI error"
            logger.error(f" └── [!] Morphe CLI failed (exit code {e.returncode}): {error_msg}")
            return False, dest, f"Morphe CLI failed (exit code {e.returncode}): {error_msg}", None

        except FileNotFoundError:
            logger.error(" └── [!] Java executable not found. Ensure Java is installed and on your PATH.")
            return False, dest, "Java executable not found.", None

        except KeyboardInterrupt:
            logger.critical("\n └── [!] Patch process cancelled by user.")
            raise