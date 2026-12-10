from pathlib import Path
import yaml
import os
import re
from downloader import Downloader
from morphe import Morphe
from dotenv import load_dotenv
from logger import logger_init
import dispatcher
import time
import sys
import apkpure_fetcher
import logging
import manager
import github_release
from repo_releases import normalize_release_channel

logger = logging.getLogger(__name__)

def main(project_root: Path, conf: dict) -> None:
    start_time = time.perf_counter()
    patch_success = {}
    patch_failures = {}
    patched = {}
    init_completed = False
    patch_executed = False

    interrupted = False
    try:
        original_dir, patched_dir, architecture, striplibs, detailed_app_list, repo_details, low_spec_mode, max_original_packages, max_patched_packages = init(project_root, conf)
        endpoints = dispatcher.resolve_tunnel_endpoints(conf)
        base_url = endpoints[0]['base_url']
        init_completed = True
        force = False

        target_pkg = os.getenv("TARGET_PACKAGE") or (sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("-") else None)
        if target_pkg:
            force = True

            if target_pkg in detailed_app_list:
                target_repos = detailed_app_list[target_pkg]['repos']
                detailed_app_list = {target_pkg: detailed_app_list[target_pkg]}
                repo_details = {r: details for r, details in repo_details.items() if r in target_repos}
            else:
                logger.warning(f"[!] Target package '{target_pkg}' not found in configured apps list.")
        
        morphe = Morphe(project_root, original_dir, patched_dir, architecture, detailed_app_list, repo_details, low_spec_mode, force, base_url)
        downlader = Downloader(original_dir, architecture, project_root)
        
        result = morphe.package_req_main()

        if not result:
            return

        package_version_req, enabled_patches = result
        sources = project_root / "tools" / "automorph-data" / "app_sources.yaml"
        download_list = check_patched_version(package_version_req, patched_dir, architecture, sources, force)

        if target_pkg:
            download_list = {k: v for k, v in download_list.items() if k == target_pkg}

        for package_name, details in download_list.items():
            scanned_repos = detailed_app_list[package_name]['repos']
            result, attempt_details, patched_details = patch_piepline(package_name, details, downlader, morphe, enabled_patches, patched_dir, striplibs, force)            

            resolved_applied = list(patched_details['repos']) if patched_details['repos'] else list(scanned_repos)
                
            if not result:
                logger.warning(f"[✗] Skipping {package_name}: patching could not be completed.")      
                patch_failures[package_name] = {'target_versions': details.get('target_versions', []), 'arch': architecture, 'scanned_repos': scanned_repos, 'applied_repos': resolved_applied, 'attempts': attempt_details}
                continue       

            patch_success[package_name] = {'dest': patched_details['output_dest'], 'arch': architecture, 'scanned_repos': scanned_repos, 'applied_repos': resolved_applied, 'strategy': patched_details['strat'], 'attempt': patched_details['attempt'], 'attempts': attempt_details}
            
            if patched_details['attempt'] is not None:
                patched[package_name] = patched_details
                patch_executed = True
    
    except KeyboardInterrupt:
        interrupted = True
        logger.critical("\n[!] Execution cancelled by user (SIGINT).")
        sys.exit(130)

    finally:
        if init_completed and not interrupted:
            duration_seconds = time.perf_counter() - start_time
            state_dir = project_root / "tools" / "automorph-data" / "state"
            patched_json = state_dir / "patched.json"

            if patch_executed:
                manager.main(patched, morphe.repo_details, morphe.detailed_patch_list, base_url, morphe.morphe_location, state_dir, architecture, morphe.enabled_patches_per_app)
            
            manager.clean(max_original_packages, max_patched_packages, state_dir, original_dir, patched_dir, patched_json)

            recovered_patched = manager.recover_unregistered_patched_builds(
                patched_dir=patched_dir,
                patched_json=patched_json,
                detailed_app_list=morphe.detailed_patch_list,
                arch=architecture,
            )
            if recovered_patched:
                logger.info(
                    f"[*] Recovering {len(recovered_patched)} active app(s) from existing patched APKs."
                )
                manager.main(
                    recovered_patched,
                    morphe.repo_details,
                    morphe.detailed_patch_list,
                    base_url,
                    morphe.morphe_location,
                    state_dir,
                    architecture,
                    getattr(morphe, "enabled_patches_per_app", {}),
                )

            manager.build_all_jsons(state_dir, patched_json, base_url)
            github_release.main(patched, state_dir, patched_json, project_root, patch_failures=patch_failures)

            dispatcher.main(
                patch_success,
                patch_failures,
                duration=duration_seconds,
                dry_run=False,
                project_root=project_root,
                build_flags={"striplibs": striplibs, "architecture": architecture, "low_spec_mode": low_spec_mode},
            )

def init(project_root: Path, conf: dict) -> tuple:
    original_dir, patched_dir = make_paths(project_root, conf)
    check_env(project_root)
    architecture, striplibs, detailed_app_list, repo_details, low_spec_mode, max_original_packages, max_patched_packages = parse_yaml(conf)
    return original_dir, patched_dir, architecture, striplibs, detailed_app_list, repo_details, low_spec_mode, max_original_packages, max_patched_packages
    
def make_paths(project_root: Path, conf: dict) -> tuple[Path, Path]:

    def resolve_path(raw_path: Path) -> Path:
        if raw_path.is_absolute():
            return raw_path
        return (project_root / raw_path).resolve()

    original_dir = resolve_path(Path(conf.get("unpatched_app_location", "apps/original")))
    patched_dir = resolve_path(Path(conf.get("patched_app_location", "apps/patched")))
    
    for dir in [original_dir, patched_dir]:
        dir.mkdir(parents=True, exist_ok=True)

    return original_dir, patched_dir

def check_env(project_root: Path):
    try:
        env_file = project_root / ".env"

        if env_file.exists():
            load_dotenv(dotenv_path=env_file)
        else:
            load_dotenv()

    except PermissionError as e:
        logger.error(f"PermissionError loading .env: {e}")
    except Exception as e:
        logger.error(f"Failed to load environment file: {e}")

    if not os.getenv("SMTP_USERNAME") or not os.getenv("SMTP_PASSWORD"):
        logger.warning(f"[*] No SMTP_USERNAME, or SMTP_PASSWORD specified in enviroment. Unable to send email.")

def parse_yaml(conf: dict) -> tuple:
    low_spec_mode = conf.get("low_spec_mode", False)
    architecture = conf["architecture"]
    striplibs = conf["striplibs"]
    max_original_packages = conf.get('max_original_packages')
    max_patched_packages = conf.get('max_patched_packages')

    detailed_app_list = {}
    repo_details = {}

    for package in conf.get("packages") or []:
        if not package:
            continue

        aliase_map = {}
        package_name = package.get('package_name')
        repos = package.get('repos') or []

        patch_aliases = package.get('patch_aliases') or []
        for alias in patch_aliases:
            if not alias:
                continue
            aliase_name = alias.get('name')
            aliases = alias.get('aliases') or []
            for al in aliases:
                if al:
                    aliase_map[al] = aliase_name

        for repo in repos:
            match = re.findall(r"https://(.+?).com/(.+?)/(.+)", repo)
            if not match:
                logger.warning(f"[!] Invalid GitHub or GitLab URL: {repo}")
                continue

            repo_type = match[0][0]
            owner = match[0][1]
            repo_name = match[0][2]
            repo_details[repo] = {
                'owner': owner,
                'repo_name': repo_name,
                'repo_type': repo_type,
            }

        preferred_version = str(package.get('preferred_version') or '').strip() or None
        detailed_app_list.setdefault(package_name, {}).update({
            'repos': repos,
            'patch_aliases': aliase_map,
            'preferred_version': preferred_version,
        })

    # One shared .mpp cache exists per repository URL, so release channel
    # overrides are global per repository, not per package reference.
    raw_channels = conf.get("repo_release_channels") or {}
    if not isinstance(raw_channels, dict):
        raise ValueError(
            "'repo_release_channels' must map repository URLs to 'stable' or 'prerelease'."
        )

    configured_channels = {}
    for raw_repo, raw_channel in raw_channels.items():
        repo_url = str(raw_repo or "").strip().rstrip("/")
        if repo_url:
            configured_channels[repo_url] = normalize_release_channel(raw_channel)

    known_repo_keys = {repo.rstrip("/"): repo for repo in repo_details}
    for repo_url, channel in configured_channels.items():
        repo_key = known_repo_keys.get(repo_url)
        if repo_key is None:
            logger.warning(f"[!] Ignoring release channel override for unconfigured repository: {repo_url}")
            continue

        details = repo_details[repo_key]
        if channel == "prerelease" and details["repo_type"] != "github":
            raise ValueError(
                f"Prerelease release channel is only supported for GitHub repositories: {repo_key}"
            )
        details["release_channel"] = channel

    for details in repo_details.values():
        details.setdefault("release_channel", "stable")

    return architecture, striplibs, detailed_app_list, repo_details, low_spec_mode, max_original_packages, max_patched_packages


def check_patched_version(package_req: dict, patched: Path, arch: str, sources: Path, force: bool):
    logger.debug(f"\npackage_req:\n{package_req}\n")
    needs_patching = {}

    for package_name, version_list in package_req.items():
        patched_package_path = patched / package_name
        first_it = True
        target_versions = []
        seen_versions = set()

        for version in version_list:
            is_latest = False
            logger.info(f"\n[*] {package_name} | v{version}")

            if version is None or str(version).strip().lower() in ("0.0.0", "any", "latest", "any / latest"):
                logger.info(
                    f" ├── [!] No version requirement for {package_name}. "
                    "Looking for the latest downloadable version..."
                )
                version_dict = apkpure_fetcher.get_latest_version(package_name, arch, sources)
                version = version_dict.get("version")
                is_latest = True

            if not version:
                logger.warning(f" └── [!] Could not resolve version for {package_name}. Skipping...")
                continue

            version = str(version)
            if version in seen_versions:
                continue
            seen_versions.add(version)
            version_tup = (version, is_latest)

            if force:
                logger.info(" └── Forced rebuild: selected compatibility-profile version queued.")
                target_versions.append(version_tup)
                first_it = False
                continue

            patched_version_path = patched_package_path / version
            if not patched_version_path.is_dir():
                logger.info(" └── Version directory does not exist. Added to needs patching list.")
                target_versions.append(version_tup)
                first_it = False
                continue

            logger.info(" ├── Version directory exists. Checking for apk...")
            filename = f"{package_name}_{version}_patched.apk"
            file_path = patched_version_path / filename

            if file_path.is_file():
                if first_it:
                    logger.info(
                        f" └── [✓] {filename} latest selected-profile version already patched. "
                        "Skipping package..."
                    )
                    target_versions.clear()
                    break

                logger.info(f" └── [✓] {filename} already exists - not proceeding with patch.")
                first_it = False
                continue

            logger.info(f" └── {filename} does not exist. Added to needs patching list.")
            target_versions.append(version_tup)

        if target_versions:
            needs_patching[package_name] = {
                'target_versions': target_versions,
                'patch_attempt': 0,
            }

    logger.info("\n[*] SUMMARY: Packages in download list:")
    if needs_patching:
        for pkg, details in needs_patching.items():
            for i, (version, _) in enumerate(details['target_versions']):
                if i == 0:
                    logger.info(f" └── '{pkg}' 'v{version}'")
                else:
                    logger.info(f"       └── 'Fallback no. {i}:' 'v{version}'")
    else:
        logger.info(" └── [✓] None! All packages are up to date.")

    return needs_patching

def patch_piepline(package_name, details, downloader, morphe, enabled_patches, patched_dir, striplibs: bool, force: bool) -> tuple[bool, list[dict], dict]:
    """Try versions in one selected compatibility profile, newest first.

    Every target is checked by Morphe without --force. Cross-profile fallback
    is deliberately impossible because the resolver supplies only one profile.
    """
    targets = details['target_versions']
    attempt_details = []

    for patch_attempt, target_tuple in enumerate(targets):
        target_version = target_tuple[0]
        patched_package = (
            patched_dir
            / package_name
            / target_version
            / f"{package_name}_{target_version}_patched.apk"
        )

        if patched_package.is_file() and not force:
            logger.info(f" └── [✓] {package_name} v{target_version} is already patched.")
            return True, attempt_details, {
                'repos': None,
                "strat": 2,
                'output_dest': patched_package,
                'attempt': None,
            }

        patch_list, dl_reason, package = downloader.download_package_main(
            package_name, target_version
        )
        if not patch_list:
            logger.warning(
                f" └── [!] Base APK download/verification failed for v{target_version}."
            )
            attempt_details.append({
                "version": target_version,
                "run": 2,
                "stage": "Download / Verification",
                "reason": dl_reason or f"Base APK download/verification failed for v{target_version}",
            })
            if patch_attempt < len(targets) - 1:
                logger.info(
                    " └── [!] Trying the next version within the selected compatibility profile."
                )
            continue

        try:
            repos, options_to_use = morphe.check_options_to_use(
                package_name, target_version
            )
        except ValueError as exc:
            logger.error(f" └── [!] Compatibility/options resolution failed: {exc}")
            attempt_details.append({
                "version": target_version,
                "run": 2,
                "stage": "Options Resolution",
                "reason": str(exc),
            })
            if patch_attempt < len(targets) - 1:
                logger.info(
                    " └── [!] Trying the next version within the selected compatibility profile."
                )
            continue

        result, dest, patch_reason, build_time = morphe.patch(
            package_name,
            target_version,
            repos,
            options_to_use,
            striplibs,
            2,
        )
        if result:
            patched = {
                'version_name': target_version,
                'repos': repos,
                'strat': 2,
                'attempt': patch_attempt + 1,
                'options': options_to_use,
                'output_dest': dest,
                'results_dest': patch_reason,
                'package': package,
                'time': build_time,
            }
            return True, attempt_details, patched

        attempt_details.append({
            'version': target_version,
            'run': 2,
            'stage': "Morphe Patching",
            'reason': patch_reason or "Morphe rejected or failed to patch this compatible target",
        })
        if patch_attempt < len(targets) - 1:
            logger.info(
                f" └── [!] Patching v{target_version} failed. "
                "Trying the next version within the selected compatibility profile."
            )

    logger.warning(f"\n[✗] All versions in the selected compatibility profile failed for {package_name}.")
    return False, attempt_details, {
        'repos': None,
        "strat": None,
        'output_dest': None,
        'attempt': None,
    }

if __name__ == "__main__":
    project_root = Path(os.getenv("AUTOMORPH_ROOT", Path(__file__).resolve().parent.parent))
    config_file = project_root / "tools" / "automorph-data" / "config.yaml"

    if not config_file.is_file():
        raise FileNotFoundError(f"config.yaml not found at: {config_file}")
    
    with config_file.open("r", encoding="utf-8") as f:
      conf = yaml.safe_load(f) or {}

    max_logs = conf.get("max_logs")

    logger, log_dir = logger_init(project_root)

    try:
        logger.info("Starting pipeline...")
        main(project_root, conf)
    except Exception as e:
        logger.exception("Pipeline crashed with an unhandled error: %s", e)
        raise
    finally:
        if max_logs:
            manager.clear_logs(log_dir, max_logs)