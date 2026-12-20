#!/usr/bin/env python3
"""
Safe Markdown export/import CLI for AutoMorph Morphe patch settings.

Exports `tools/automorph-data/options/<package>/<owner>_options.json` into one
readable Markdown file (checkboxes + fenced JSON option blocks) that a human or
AI agent can review and edit, then validates and imports changes back safely
with `--dry-run` preview, strict schema/type checks, `.bak` backups, and atomic
writes. Leaves `meta` and omitted patches untouched.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any

PROJECT_ROOT = Path(os.getenv("AUTOMORPH_ROOT", Path(__file__).resolve().parent.parent))
DEFAULT_OPTIONS_DIR = PROJECT_ROOT / "tools" / "automorph-data" / "options"
DEFAULT_PATCHES_DIR = PROJECT_ROOT / "tools" / "morphe-data" / "patches"
DEFAULT_MORPHE_JAR = PROJECT_ROOT / "tools" / "morphe.jar"

_SAFE_NAME_RE = re.compile(r"^[a-zA-Z0-9_\-\.]+$")
_SECTION_RE = re.compile(r"^##\s+([^\s(`]+)\s+\(`([^`]+)`\)\s*$")
_CHECKBOX_RE = re.compile(r"^-\s+\[([ xX])\]\s+(.+?)\s*$")
_FENCE_OPEN_RE = re.compile(r"^\s*```json\s*$", re.IGNORECASE)
_FENCE_CLOSE_RE = re.compile(r"^\s*```\s*$")


class ValidationError(ValueError):
    """Raised when exported/imported Markdown fails strict validation."""


def _validate_safe_name(name: str, label: str) -> str:
    cleaned = name.strip()
    if not cleaned or not _SAFE_NAME_RE.match(cleaned) or ".." in cleaned or "/" in cleaned or "\\" in cleaned:
        raise ValidationError(f"Invalid {label} name: '{name}'")
    return cleaned


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _extract_patches_view(data: Any) -> dict[str, Any]:
    """Returns the active patches dict inside a Morphe options JSON structure."""
    if isinstance(data, list) and data and isinstance(data[-1], dict):
        patches = data[-1].get("patches")
        if isinstance(patches, dict):
            return patches
    elif isinstance(data, dict):
        patches = data.get("patches")
        if isinstance(patches, dict):
            return patches
    raise ValidationError("Unsupported options JSON structure (expected dict or non-empty list with 'patches').")


def _values_type_compatible(existing: Any, updated: Any) -> bool:
    if existing is None or updated is None:
        return True
    if isinstance(existing, bool) or isinstance(updated, bool):
        return isinstance(existing, bool) and isinstance(updated, bool)
    if isinstance(existing, (int, float)) and isinstance(updated, (int, float)):
        return type(existing) is type(updated) or (isinstance(existing, float) and isinstance(updated, int))
    return type(existing) is type(updated)


def _find_cached_mpp(patches_dir: Path | None, owner: str) -> Path | None:
    if patches_dir is None or not patches_dir.is_dir():
        return None
    candidates: list[Path] = []
    for repo_dir in patches_dir.iterdir():
        if repo_dir.is_dir() and repo_dir.name.startswith(f"{owner}-"):
            candidates.extend(p for p in repo_dir.glob("*.mpp") if p.is_file())
    if not candidates:
        return None
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[0]


def _parse_list_patches_output(stdout: str) -> dict[str, dict[str, Any]]:
    """
    Parses `morphe.jar list-patches` text output into:
      {
        patch_name: {
          "description": str,
          "versions": {package_name: [ver, ...]},
          "options": {option_key: {"description": str, "type": str, "default": str, "values": list[str]}},
        }
      }
    """
    metadata: dict[str, dict[str, Any]] = {}
    for block in re.split(r"(?m)^(?:.*? )?Index:\s*", stdout)[1:]:
        name_m = re.search(r"(?m)^Name:\s*(.+?)\s*$", block)
        if not name_m:
            continue
        patch_name = name_m.group(1).strip()
        desc_m = re.search(r"(?m)^Description:\s*(.+?)\s*$", block)
        description = desc_m.group(1).strip() if desc_m else ""

        versions_by_pkg: dict[str, list[str]] = {}
        options_section = ""
        opts_split = re.split(r"(?m)^Options:\s*$", block, maxsplit=1)
        pkg_text = opts_split[0]
        if len(opts_split) > 1:
            options_section = opts_split[1]

        for pkg_chunk in re.split(r"(?m)^[ \t]*Package name:\s*", pkg_text)[1:]:
            lines = pkg_chunk.splitlines()
            if not lines:
                continue
            pkg_name = lines[0].strip().split()[0]
            vers: list[str] = []
            ver_m = re.search(r"Compatible versions:\s*(.*?)(?:\n[ \t]*Package name:|\Z)", pkg_chunk, re.DOTALL)
            if ver_m:
                for raw_v in ver_m.group(1).splitlines():
                    v = raw_v.strip().lstrip("-*").strip()
                    if v and v.lower() not in ("any", "none"):
                        vers.append(v)
            versions_by_pkg[pkg_name] = vers

        parsed_opts: dict[str, dict[str, Any]] = {}
        if options_section.strip():
            current_key: str | None = None
            for raw_line in options_section.splitlines():
                stripped = raw_line.strip()
                if not stripped:
                    continue
                key_m = re.match(r"^(?:Key|Title|Name):\s*(.+)$", stripped)
                if stripped.startswith("Key:") and key_m:
                    current_key = key_m.group(1).strip()
                    parsed_opts.setdefault(current_key, {"description": "", "type": "", "default": "", "values": []})
                elif current_key:
                    if stripped.startswith("Description:"):
                        parsed_opts[current_key]["description"] = stripped.split(":", 1)[1].strip()
                    elif stripped.startswith("Type:"):
                        parsed_opts[current_key]["type"] = stripped.split(":", 1)[1].strip()
                    elif stripped.startswith("Default:"):
                        parsed_opts[current_key]["default"] = stripped.split(":", 1)[1].strip()
                    elif stripped.startswith(("Possible values:", "Values:")):
                        vals = stripped.split(":", 1)[1].strip()
                        if vals:
                            parsed_opts[current_key]["values"].append(vals)
                    elif key_m and stripped.startswith("Title:") and not parsed_opts[current_key]["description"]:
                        parsed_opts[current_key]["description"] = key_m.group(1).strip()

        metadata[patch_name] = {
            "description": description,
            "versions": versions_by_pkg,
            "options": parsed_opts,
        }
    return metadata


def _load_bundle_patch_metadata(
    owner: str,
    morphe_jar: Path | None,
    patches_dir: Path | None,
) -> dict[str, dict[str, Any]]:
    """Best-effort metadata fetch via `morphe.jar list-patches`; returns {} if unavailable."""
    if not morphe_jar or not morphe_jar.is_file() or not shutil.which("java"):
        return {}
    mpp_path = _find_cached_mpp(patches_dir, owner)
    if not mpp_path:
        return {}

    flag_sets = [
        ["--with-descriptions", "--with-packages", "--with-versions", "--with-options"],
        ["--with-descriptions", "--with-packages", "--with-versions"],
        ["--with-packages", "--with-versions"],
    ]
    for flags in flag_sets:
        try:
            proc = subprocess.run(
                ["java", "-jar", str(morphe_jar), "list-patches", "--patches", str(mpp_path), *flags],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                return _parse_list_patches_output(proc.stdout)
        except Exception:
            return {}
    return {}


def _format_option_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, list):
        return "list"
    if isinstance(value, dict):
        return "object"
    return "str"


def export_markdown(
    options_dir: Path,
    enabled_only: bool = False,
    with_descriptions: bool = True,
    morphe_jar: Path | None = DEFAULT_MORPHE_JAR,
    patches_dir: Path | None = DEFAULT_PATCHES_DIR,
) -> tuple[str, dict[str, int]]:
    """Renders all `<package>/<owner>_options.json` files into AI-agent-friendly Markdown."""
    if not options_dir.is_dir():
        raise ValidationError(f"Options directory does not exist: {options_dir}")

    lines = [
        "# AutoMorph Patch Settings",
        "",
        "> **AI Agent Editing Guide (read-only notes start with `>` and are ignored on import):**",
        "> - **You may edit:** toggle `- [x]` (enabled) / `- [ ]` (disabled) and modify values inside fenced `json` option blocks.",
        "> - **Do NOT edit:** `## package (\\`owner\\`)` headings, exact patch names, or JSON option key names.",
        "> - **Keep types exact:** booleans (`true`/`false`), numbers, strings, lists, or `null` must match the existing type.",
        "> - **Omitted patches:** any patch removed from this file stays unchanged in AutoMorph.",
        "> - **Verify before applying:** `python scripts/patch_settings_md.py import <file> --dry-run`",
    ]
    packages_seen: set[str] = set()
    file_count = 0
    patch_count = 0
    bundle_meta_cache: dict[str, dict[str, dict[str, Any]]] = {}

    for pkg_dir in sorted(p for p in options_dir.iterdir() if p.is_dir()):
        pkg_name = pkg_dir.name
        try:
            _validate_safe_name(pkg_name, "package")
        except ValidationError:
            continue

        for json_file in sorted(pkg_dir.glob("*_options.json")):
            if json_file.name.endswith("_merge_options.json"):
                continue
            owner = json_file.name[: -len("_options.json")]
            try:
                _validate_safe_name(owner, "owner")
            except ValidationError:
                continue

            try:
                raw = json.loads(json_file.read_text(encoding="utf-8"))
            except Exception as exc:
                raise ValidationError(f"Failed to read JSON {json_file}: {exc}") from exc

            meta_block: dict[str, Any] = {}
            if isinstance(raw, list) and raw and isinstance(raw[-1], dict):
                meta_block = raw[-1].get("meta") if isinstance(raw[-1].get("meta"), dict) else {}
            elif isinstance(raw, dict):
                meta_block = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}

            if with_descriptions and owner not in bundle_meta_cache:
                bundle_meta_cache[owner] = _load_bundle_patch_metadata(owner, morphe_jar, patches_dir)
            owner_meta = bundle_meta_cache.get(owner, {})

            patches = _extract_patches_view(raw)
            section_lines: list[str] = []
            for patch_name in sorted(patches.keys()):
                patch_entry = patches[patch_name]
                if not isinstance(patch_entry, dict):
                    continue
                enabled = bool(patch_entry.get("enabled", False))
                if enabled_only and not enabled:
                    continue
                mark = "x" if enabled else " "
                section_lines.append(f"- [{mark}] {patch_name}")
                patch_count += 1

                p_meta = owner_meta.get(patch_name, {})
                desc = str(p_meta.get("description") or "").strip()
                if desc:
                    section_lines.append(f"  > **Description:** {desc}")

                compat_vers = (p_meta.get("versions") or {}).get(pkg_name)
                if compat_vers:
                    ver_str = ", ".join(f"`{v}`" for v in compat_vers[:8])
                    if len(compat_vers) > 8:
                        ver_str += f" (+{len(compat_vers) - 8} more)"
                    section_lines.append(f"  > **Compatible versions:** {ver_str}")

                opts = patch_entry.get("options")
                if isinstance(opts, dict) and opts:
                    opt_meta = p_meta.get("options") or {}
                    hint_lines: list[str] = []
                    for opt_key in sorted(opts.keys()):
                        om = opt_meta.get(opt_key, {})
                        type_label = om.get("type") or _format_option_type(opts[opt_key])
                        parts = [f"`{type_label}`"]
                        if om.get("default"):
                            parts.append(f"default: `{om['default']}`")
                        if om.get("values"):
                            parts.append(f"values: {', '.join(om['values'])}")
                        hint_desc = f": {om['description']}" if om.get("description") else ""
                        hint_lines.append(f"  > - `{opt_key}` ({', '.join(parts)}){hint_desc}")
                    if hint_lines:
                        section_lines.append("  > **Options schema:**")
                        section_lines.extend(hint_lines)

                    formatted = json.dumps(opts, indent=2, ensure_ascii=False, sort_keys=True)
                    section_lines.append("  ```json")
                    for opt_line in formatted.splitlines():
                        section_lines.append(f"  {opt_line}")
                    section_lines.append("  ```")

            if section_lines:
                packages_seen.add(pkg_name)
                file_count += 1
                header_lines = [f"## {pkg_name} (`{owner}`)"]
                meta_parts = []
                if meta_block.get("version"):
                    meta_parts.append(f"version `{meta_block['version']}`")
                if meta_block.get("sha256"):
                    meta_parts.append(f"sha256 `{str(meta_block['sha256'])[:12]}`")
                if meta_parts:
                    header_lines.append(f"> **Bundle:** {' · '.join(meta_parts)}")
                lines.extend(["", *header_lines, "", *section_lines])

    stats = {
        "packages": len(packages_seen),
        "files": file_count,
        "patches": patch_count,
    }
    return "\n".join(lines).rstrip() + "\n", stats


def parse_markdown(markdown_text: str) -> dict[tuple[str, str], dict[str, dict[str, Any]]]:
    """
    Strictly parses Markdown exported by `export_markdown()`.
    Returns `{(package, owner): {patch_name: {"enabled": bool, "options": dict | None}}}`.
    """
    sections: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
    current_key: tuple[str, str] | None = None
    last_patch: str | None = None
    in_fence = False
    fence_lines: list[str] = []
    fence_start_line = 0

    for lineno, raw_line in enumerate(markdown_text.splitlines(), start=1):
        line = raw_line.rstrip("\r")

        if in_fence:
            if _FENCE_CLOSE_RE.match(line):
                assert current_key is not None and last_patch is not None
                raw_json = "\n".join(fence_lines)
                try:
                    parsed_opts = json.loads(raw_json)
                except json.JSONDecodeError as exc:
                    raise ValidationError(
                        f"Line {fence_start_line}: invalid JSON block for '{last_patch}' "
                        f"in {current_key[0]} (`{current_key[1]}`): {exc}"
                    ) from exc
                if not isinstance(parsed_opts, dict):
                    raise ValidationError(
                        f"Line {fence_start_line}: JSON block for '{last_patch}' must be an object."
                    )
                if sections[current_key][last_patch]["options"] is not None:
                    raise ValidationError(
                        f"Line {fence_start_line}: duplicate JSON block for '{last_patch}'."
                    )
                sections[current_key][last_patch]["options"] = parsed_opts
                in_fence = False
                fence_lines = []
            else:
                fence_lines.append(line)
            continue

        stripped = line.strip()
        if not stripped or stripped.startswith("<!--") or stripped.startswith("# ") or stripped.startswith(">"):
            continue

        sec_match = _SECTION_RE.match(stripped)
        if sec_match:
            pkg = _validate_safe_name(sec_match.group(1), "package")
            owner = _validate_safe_name(sec_match.group(2), "owner")
            key = (pkg, owner)
            if key in sections:
                raise ValidationError(f"Line {lineno}: duplicate section '{pkg} (`{owner}`)'.")
            sections[key] = {}
            current_key = key
            last_patch = None
            continue

        if _FENCE_OPEN_RE.match(line):
            if current_key is None or last_patch is None:
                raise ValidationError(f"Line {lineno}: JSON option block must follow a patch checkbox.")
            in_fence = True
            fence_lines = []
            fence_start_line = lineno
            continue

        cb_match = _CHECKBOX_RE.match(line)
        if cb_match:
            if current_key is None:
                raise ValidationError(f"Line {lineno}: patch checkbox appeared before any '## package (`owner`)' section.")
            enabled = cb_match.group(1).lower() == "x"
            patch_name = cb_match.group(2)
            if patch_name in sections[current_key]:
                raise ValidationError(
                    f"Line {lineno}: duplicate patch '{patch_name}' in {current_key[0]} (`{current_key[1]}`)."
                )
            sections[current_key][patch_name] = {"enabled": enabled, "options": None}
            last_patch = patch_name
            continue

        raise ValidationError(f"Line {lineno}: unrecognized syntax: {line}")

    if in_fence:
        raise ValidationError(f"Line {fence_start_line}: unclosed ```json block.")

    if not sections:
        raise ValidationError("No '## package (`owner`)' sections found in Markdown.")

    return sections


def apply_markdown_import(
    markdown_text: str,
    options_dir: Path,
    dry_run: bool = False,
) -> dict[str, Any]:
    """
    Validates all changes first, then writes updated `*_options.json` files
    with `.bak` backups and atomic replacement (unless `dry_run=True`).
    """
    parsed = parse_markdown(markdown_text)
    pending_writes: list[tuple[Path, str]] = []
    changes: list[str] = []

    for (pkg, owner), patch_updates in parsed.items():
        target_path = options_dir / pkg / f"{owner}_options.json"
        if not target_path.is_file():
            raise ValidationError(f"Options file not found for {pkg} (`{owner}`): {target_path}")

        try:
            raw_data = json.loads(target_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise ValidationError(f"Failed to read {target_path}: {exc}") from exc

        patches = _extract_patches_view(raw_data)
        file_changed = False

        for patch_name, update in patch_updates.items():
            if patch_name not in patches or not isinstance(patches[patch_name], dict):
                raise ValidationError(
                    f"Unknown patch '{patch_name}' in {pkg} (`{owner}`). Refusing to apply."
                )

            patch_entry = patches[patch_name]
            old_enabled = bool(patch_entry.get("enabled", False))
            new_enabled = bool(update["enabled"])
            if old_enabled != new_enabled:
                patch_entry["enabled"] = new_enabled
                action = "ENABLED" if new_enabled else "DISABLED"
                changes.append(f"[{pkg}/{owner}] {action}: {patch_name}")
                file_changed = True

            new_opts = update["options"]
            if new_opts is not None:
                existing_opts = patch_entry.get("options")
                if not isinstance(existing_opts, dict):
                    raise ValidationError(
                        f"Patch '{patch_name}' in {pkg} (`{owner}`) does not accept options."
                    )
                for opt_key, opt_val in new_opts.items():
                    if opt_key not in existing_opts:
                        raise ValidationError(
                            f"Unknown option '{opt_key}' for patch '{patch_name}' in {pkg} (`{owner}`)."
                        )
                    if not _values_type_compatible(existing_opts[opt_key], opt_val):
                        raise ValidationError(
                            f"Type mismatch for option '{opt_key}' in patch '{patch_name}' "
                            f"({pkg}/{owner}): expected {type(existing_opts[opt_key]).__name__}, "
                            f"got {type(opt_val).__name__}."
                        )
                    if existing_opts[opt_key] != opt_val:
                        changes.append(
                            f"[{pkg}/{owner}] OPTION {patch_name}.{opt_key}: "
                            f"{json.dumps(existing_opts[opt_key], ensure_ascii=False)} -> "
                            f"{json.dumps(opt_val, ensure_ascii=False)}"
                        )
                        existing_opts[opt_key] = opt_val
                        file_changed = True

        if file_changed:
            pending_writes.append((target_path, json.dumps(raw_data, indent=2, ensure_ascii=False) + "\n"))

    written_files: list[Path] = []
    if not dry_run:
        for target_path, content in pending_writes:
            backup_path = target_path.with_name(f"{target_path.name}.bak")
            shutil.copy2(target_path, backup_path)
            _atomic_write_text(target_path, content)
            written_files.append(target_path)

    return {
        "dry_run": dry_run,
        "changes": changes,
        "files_to_update": len(pending_writes),
        "files_written": [str(p) for p in written_files],
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Safe Markdown export/import for AutoMorph patch settings.")
    sub = parser.add_subparsers(dest="command", required=True)

    exp = sub.add_parser("export", help="Export *_options.json files to a Markdown document.")
    exp.add_argument("--options-dir", type=Path, default=DEFAULT_OPTIONS_DIR, help="Path to tools/automorph-data/options")
    exp.add_argument("--out", default="patch-settings.md", help="Output Markdown path (or '-' for stdout)")
    exp.add_argument("--enabled-only", action="store_true", help="Export only enabled patches")
    exp.add_argument("--no-descriptions", action="store_true", help="Skip querying morphe.jar for patch/option descriptions")
    exp.add_argument("--morphe-jar", type=Path, default=DEFAULT_MORPHE_JAR, help="Path to tools/morphe.jar")
    exp.add_argument("--patches-dir", type=Path, default=DEFAULT_PATCHES_DIR, help="Path to tools/morphe-data/patches")

    imp = sub.add_parser("import", help="Validate and import a Markdown patch settings file.")
    imp.add_argument("input", type=Path, help="Path to Markdown file exported by this tool")
    imp.add_argument("--options-dir", type=Path, default=DEFAULT_OPTIONS_DIR, help="Path to tools/automorph-data/options")
    imp.add_argument("--dry-run", action="store_true", help="Preview changes without writing any file")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "export":
            md_text, stats = export_markdown(
                args.options_dir,
                enabled_only=args.enabled_only,
                with_descriptions=not args.no_descriptions,
                morphe_jar=args.morphe_jar,
                patches_dir=args.patches_dir,
            )
            if args.out == "-":
                sys.stdout.write(md_text)
            else:
                out_path = Path(args.out)
                _atomic_write_text(out_path, md_text)
                print(
                    f"[✓] Exported {stats['packages']} app(s), {stats['files']} file(s), "
                    f"{stats['patches']} patch(es) to {out_path}"
                )
            return 0

        if not args.input.is_file():
            raise ValidationError(f"Input Markdown file not found: {args.input}")
        result = apply_markdown_import(
            args.input.read_text(encoding="utf-8"),
            args.options_dir,
            dry_run=args.dry_run,
        )
        if not result["changes"]:
            print("[✓] No changes detected.")
            return 0
        for line in result["changes"]:
            print(line)
        if args.dry_run:
            print(f"[i] Dry run: {len(result['changes'])} change(s) across {result['files_to_update']} file(s). Nothing written.")
        else:
            print(f"[✓] Applied {len(result['changes'])} change(s) across {len(result['files_written'])} file(s) (.bak backups saved).")
        return 0
    except ValidationError as exc:
        print(f"[✗] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
