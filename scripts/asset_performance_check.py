#!/usr/bin/env python3
"""
Lightweight asset performance checks for this repo.

Goals:
- Keep token logos small (file size + dimensions) to reduce load time.
- Enforce predictable naming for token assets in changed token folders.
- Validate `info.json` is parseable and contains required fields.

This script is intentionally stdlib-only (no external deps).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


@dataclass(frozen=True)
class PngInfo:
    width: int
    height: int


def read_png_info(path: Path) -> PngInfo | None:
    """
    Parse PNG IHDR width/height from header bytes.
    Returns None if not a PNG or malformed.
    """
    try:
        with path.open("rb") as f:
            sig = f.read(8)
            if sig != PNG_SIGNATURE:
                return None
            # length (4) + type (4) + data (13) ...
            _len = f.read(4)
            ctype = f.read(4)
            if ctype != b"IHDR":
                return None
            ihdr = f.read(13)
            if len(ihdr) < 8:
                return None
            width = int.from_bytes(ihdr[0:4], "big")
            height = int.from_bytes(ihdr[4:8], "big")
            return PngInfo(width=width, height=height)
    except OSError:
        return None


def sh(*cmd: str) -> str:
    return subprocess.check_output(list(cmd), text=True).strip()


def changed_paths_from_git(base_ref: str | None) -> list[Path]:
    """
    Determine changed files.
    - In GitHub Actions PRs, base_ref is usually provided as GITHUB_BASE_REF.
    - Fallback: compare against HEAD~1.
    """
    if base_ref:
        # Ensure base is available even with shallow checkouts.
        try:
            subprocess.run(
                ["git", "fetch", "--no-tags", "--prune", "--depth", "1", "origin", base_ref],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass
        diff_range = f"origin/{base_ref}...HEAD"
    else:
        diff_range = "HEAD~1...HEAD"

    out = sh("git", "diff", "--name-only", diff_range)
    paths = [Path(p) for p in out.splitlines() if p.strip()]
    return paths


def is_token_folder(folder: Path, *, repo_root: Path) -> bool:
    # Repo root contains README + other metadata; do not treat it as a token folder.
    if folder.resolve() == repo_root.resolve():
        return False
    return (folder / "info.json").is_file()


def iter_token_dirs_for_paths(paths: Iterable[Path], *, repo_root: Path) -> set[Path]:
    token_dirs: set[Path] = set()
    for p in paths:
        if not p.parts:
            continue
        d = p.parent
        if is_token_folder(d, repo_root=repo_root):
            token_dirs.add(d)
    return token_dirs


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true", help="Check all token folders (slow).")
    ap.add_argument("--base-ref", default=os.environ.get("GITHUB_BASE_REF") or None)
    ap.add_argument(
        "--paths",
        nargs="*",
        default=None,
        help="Explicit paths to check (relative to repo root). If provided, ignores --all/--base-ref.",
    )
    ap.add_argument(
        "--max-logo-kib-hard",
        type=int,
        default=500,
        help="Hard fail if a token logo exceeds this size (KiB).",
    )
    ap.add_argument(
        "--max-logo-kib-warn",
        type=int,
        default=200,
        help="Warn if a token logo exceeds this size (KiB).",
    )
    ap.add_argument(
        "--max-dim-hard",
        type=int,
        default=512,
        help="Hard fail if logo max(width,height) exceeds this.",
    )
    ap.add_argument(
        "--recommended-dim",
        type=int,
        default=256,
        help="Warn if logo isn't this size (square).",
    )
    args = ap.parse_args()

    repo_root = Path(__file__).resolve().parents[1]

    if args.paths is not None and len(args.paths) > 0:
        changed = [Path(p) for p in args.paths]
    elif args.all:
        candidate_paths = list(repo_root.rglob("*"))
        changed = [p.relative_to(repo_root) for p in candidate_paths if p.is_file()]
    else:
        changed = changed_paths_from_git(args.base_ref)

    # Only check files that exist (deleted files are fine).
    changed = [p for p in changed if (repo_root / p).exists()]

    token_dirs = iter_token_dirs_for_paths(changed, repo_root=repo_root)
    # If a token folder's info/logo is changed, validate folder contents too.

    errors: list[str] = []
    warns: list[str] = []

    # Validate files
    for rel in changed:
        path = repo_root / rel
        if not path.is_file():
            continue

        parent = path.parent
        in_token_dir = is_token_folder(parent, repo_root=repo_root)

        if in_token_dir:
            # Enforce predictable naming for changed token folders.
            allowed = {"info.json", "logo.png"}
            if path.name not in allowed:
                errors.append(f"[token-folder] Unexpected file in token folder: {rel} (allowed: info.json, logo.png)")

        if path.name == "info.json" and in_token_dir:
            # Parse & basic schema checks
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception as e:
                errors.append(f"[info.json] Invalid JSON: {rel} ({e})")
                continue

            required = ["name", "website", "description", "explorer", "type", "symbol", "decimals", "status", "id"]
            missing = [k for k in required if k not in data]
            if missing:
                errors.append(f"[info.json] Missing keys {missing}: {rel}")

            dec = data.get("decimals")
            if not isinstance(dec, int):
                errors.append(f"[info.json] decimals must be an integer: {rel}")
            elif dec < 0 or dec > 36:
                warns.append(f"[info.json] decimals unusual ({dec}): {rel}")

            # Soft size guardrail for load-time
            sz = path.stat().st_size
            if sz > 8 * 1024:
                warns.append(f"[info.json] Large info.json ({sz/1024:.1f} KiB): {rel}")

        if path.suffix.lower() == ".png" and in_token_dir:
            if path.name != "logo.png":
                # already caught above, but keep message focused
                continue
            sz = path.stat().st_size
            kib = sz / 1024
            if kib > args.max_logo_kib_hard:
                errors.append(f"[logo] Too large ({kib:.1f} KiB > {args.max_logo_kib_hard} KiB): {rel}")
            elif kib > args.max_logo_kib_warn:
                warns.append(f"[logo] Large ({kib:.1f} KiB > {args.max_logo_kib_warn} KiB): {rel}")

            info = read_png_info(path)
            if not info:
                errors.append(f"[logo] Not a valid PNG: {rel}")
                continue

            max_dim = max(info.width, info.height)
            if max_dim > args.max_dim_hard:
                errors.append(f"[logo] Too many pixels ({info.width}x{info.height}): {rel}")
            if info.width != args.recommended_dim or info.height != args.recommended_dim:
                warns.append(f"[logo] Recommend {args.recommended_dim}x{args.recommended_dim}, got {info.width}x{info.height}: {rel}")

    # Validate token directory contents for changed token dirs (defensive)
    for d in sorted(token_dirs):
        folder = repo_root / d
        try:
            files = [p.name for p in folder.iterdir() if p.is_file()]
        except OSError:
            continue
        allowed = {"info.json", "logo.png"}
        extras = sorted([f for f in files if f not in allowed])
        if extras:
            # Only warn here to avoid breaking historical folders; hard errors above apply to changed files.
            warns.append(f"[token-folder] Folder has extra files (consider cleaning): {d} -> {', '.join(extras)}")

    for w in warns:
        print(f"WARNING: {w}")
    for e in errors:
        print(f"ERROR: {e}")

    if errors:
        print(f"\nFailed with {len(errors)} error(s), {len(warns)} warning(s).", file=sys.stderr)
        return 1
    print(f"\nOK ({len(warns)} warning(s)).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

