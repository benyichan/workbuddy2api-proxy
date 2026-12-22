#!/usr/bin/env python3
"""Idempotently patch workbuddy2api's tool_choice normalization.

Problem this fixes
------------------
workbuddy2api 2.0.9 forwards Anthropic-style tool_choice objects such as
{"type": "auto"} straight to the upstream CodeBuddy backend (a Go service
whose Request.tool_choice field is a string). The upstream rejects them with
HTTP 400 / code 11101: "cannot unmarshal object into Go struct field
Request.tool_choice of type string". Every tool-using conversation then fails,
regardless of which model is selected.

The bundled _normalize_tool_choice() only handles OpenAI-style
{"type": "function", "function": {"name": "X"}} objects. This script adds the
missing Anthropic mappings:
    {"type": "auto"} -> "auto"
    {"type": "any"}  -> "required"
    {"type": "none"} -> "none"

Design notes
------------
* The uv package cache is content-addressed (archive-v0/<hash>/...), so the
  hash directory name changes across installs. The real path is discovered by
  importing the module through `uv run --with workbuddy2api`, never hardcoded.
* Idempotent: re-running is safe. It detects the patch marker and exits early.
* A timestamped backup is written before any modification.
* Editing the uv cache is inherently fragile: `uv cache clean`, a version
  bump, or a cache re-verification will discard the patch. Re-run this script
  after any such event.

Usage:
    python patch_tool_choice.py            # detect + patch if needed
    python patch_tool_choice.py --check    # only report status, no changes
    python patch_tool_choice.py --restore  # restore from the newest backup
"""

from __future__ import annotations

import argparse
import datetime as _dt
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

MARKER = 'kind == "auto"'
OLD_BLOCK = '''    if isinstance(tool_choice, dict):
        name = (tool_choice.get("function") or {}).get("name")
        if name:
            return name
        # {"type": "function"} 但缺 name：退化为 required（强制调用工具）
        if tool_choice.get("type") == "function":
            return "required"
    return tool_choice'''
NEW_BLOCK = '''    if isinstance(tool_choice, dict):
        name = (tool_choice.get("function") or {}).get("name")
        if name:
            return name
        kind = tool_choice.get("type")
        # {"type": "function"} 但缺 name：退化为 required（强制调用工具）
        if kind == "function":
            return "required"
        # Anthropic 标准 tool_choice 对象：上游 Go 后端字段为 string，
        # 对象形式会触发 400 cannot unmarshal object into ... of type string。
        # {"type":"auto"} -> "auto"；{"type":"any"} -> "required"；{"type":"none"} -> "none"
        if kind == "auto":
            return "auto"
        if kind == "any":
            return "required"
        if kind == "none":
            return "none"
    return tool_choice'''


def find_module_file() -> Path:
    """Locate codebuddy_proxy/__main__.py as loaded by uv at runtime."""
    probe = (
        "import codebuddy_proxy.__main__ as m, inspect; "
        "print(inspect.getsourcefile(m) or m.__file__)"
    )
    proc = subprocess.run(
        ["uv", "run", "--with", "workbuddy2api", "python", "-c", probe],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"uv probe failed: {proc.stderr.strip()}")
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    if not lines:
        raise RuntimeError("could not determine codebuddy_proxy module path")
    path = Path(lines[-1])
    if not path.is_file():
        raise RuntimeError(f"module file not found: {path}")
    return path


def detect(source: str) -> str:
    if MARKER in source:
        return "patched"
    if OLD_BLOCK in source:
        return "unpatched"
    # Source drifted from the expected 2.0.9 shape.
    return "unknown"


def write_back(path: Path, text: str) -> None:
    """Write text, clearing the read-only bit on Windows if present."""
    try:
        path.chmod(path.stat().st_mode | 0o200)
    except OSError:
        pass
    path.write_text(text, encoding="utf-8")


def backup(path: Path) -> Path:
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = path.with_name(f"{path.name}.bak-{stamp}")
    shutil.copy2(path, dest)
    return dest


def restore(path: Path) -> Path | None:
    candidates = sorted(
        path.parent.glob(f"{path.name}.bak-*"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not candidates:
        return None
    newest = candidates[0]
    shutil.copy2(newest, path)
    return newest


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--check", action="store_true", help="report status only")
    ap.add_argument("--restore", action="store_true", help="restore newest backup")
    args = ap.parse_args()

    try:
        target = find_module_file()
    except Exception as exc:  # noqa: BLE001
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2

    print(f"[INFO] module: {target}")

    if args.restore:
        used = restore(target)
        if used is None:
            print("[ERROR] no backup found", file=sys.stderr)
            return 1
        print(f"[OK] restored from: {used}")
        return 0

    source = target.read_text(encoding="utf-8")
    state = detect(source)

    if state == "patched":
        print("[OK] patch already applied; nothing to do")
        return 0
    if args.check:
        print(f"[INFO] status: {state}")
        return 0 if state == "patched" else 1
    if state == "unknown":
        print(
            "[ERROR] source does not match the expected workbuddy2api 2.0.9 "
            "implementation. Refusing to patch blindly. Inspect the function "
            "manually and update OLD_BLOCK/NEW_BLOCK in this script.",
            file=sys.stderr,
        )
        return 3

    bak = backup(target)
    write_back(target, source.replace(OLD_BLOCK, NEW_BLOCK, 1))

    # Verify by importing through uv (not by re-reading the file).
    verify = subprocess.run(
        [
            "uv", "run", "--with", "workbuddy2api", "python", "-c",
            "import codebuddy_proxy.__main__ as m, inspect; "
            f'assert \'kind == "auto"\' in inspect.getsource(m._normalize_tool_choice)',
        ],
        capture_output=True,
        text=True,
    )
    if verify.returncode != 0:
        restore(target)
        print(
            f"[ERROR] verification failed; restored backup. {verify.stderr.strip()}",
            file=sys.stderr,
        )
        return 4

    print(f"[OK] patch applied and verified. backup: {bak}")
    print("[WARN] restart the proxy service for the change to take effect.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
