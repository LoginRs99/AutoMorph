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
import sys
import tempfile
from typing import Any

PROJECT_ROOT = Path(os.getenv("AUTOMORPH_ROOT", Path(__file__).resolve().parent.parent))
DEFAULT_OPTIONS_DIR = PROJECT_ROOT / "tools" / "automorph-data" / "options"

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


def export_markdown(options_dir: Path, enabled_only: bool = False) -> tuple[str, dict[str, int]]:
    """Renders all `<package>/<owner>_options.json` files into Markdown."""
    if not options_dir.is_dir():
        raise ValidationError(f"Options directory does not exist: {options_dir}")

    lines = [
        "# AutoMorph Patch Settings",
        "",
        "<!-- Toggle [x]/[ ] and edit fenced json option blocks only. Do not rename headings, patch names, or option keys. -->",
    ]
    packages_seen: set[str] = set()
    file_count = 0
    patch_count = 0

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

                opts = patch_entry.get("options")
                if isinstance(opts, dict) and opts:
                    formatted = json.dumps(opts, indent=2, ensure_ascii=False, sort_keys=True)
                    section_lines.append("  ```json")
                    for opt_line in formatted.splitlines():
                        section_lines.append(f"  {opt_line}")
                    section_lines.append("  ```")

            if section_lines:
                packages_seen.add(pkg_name)
                file_count += 1
                lines.extend(["", f"## {pkg_name} (`{owner}`)", "", *section_lines])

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
        if not stripped or stripped.startswith("<!--") or stripped.startswith("# "):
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

    imp = sub.add_parser("import", help="Validate and import a Markdown patch settings file.")
    imp.add_argument("input", type=Path, help="Path to Markdown file exported by this tool")
    imp.add_argument("--options-dir", type=Path, default=DEFAULT_OPTIONS_DIR, help="Path to tools/automorph-data/options")
    imp.add_argument("--dry-run", action="store_true", help="Preview changes without writing any file")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "export":
            md_text, stats = export_markdown(args.options_dir, enabled_only=args.enabled_only)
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
