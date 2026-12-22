#!/usr/bin/env python3
"""Diagnose a running codebuddy-proxy instance and pinpoint failure causes.

Checks performed:
  1. /health endpoint (service up, authenticated, token valid)
  2. patch status of _normalize_tool_choice in the uv-cached package
  3. tool_choice reproduction: sends {"type":"auto"} with a tool and checks
     whether the upstream accepts it (the regression that caused HTTP 400)
  4. per-model cooldown status for any model reporting 409
  5. recent error lines from proxy.log

Usage:
    python diagnose_proxy.py
    python diagnose_proxy.py --base-url http://127.0.0.1:8787 --model glm-5.2
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

TIMEOUT = 12


def http_get(url: str) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, timeout=TIMEOUT) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        return 0, str(exc)


def http_post(url: str, payload: dict, session_id: str) -> tuple[int, str]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Content-Type": "application/json",
            "X-Session-Id": session_id,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        return 0, str(exc)


def check_patch() -> str:
    probe = (
        "import codebuddy_proxy.__main__ as m, inspect; "
        "src=inspect.getsource(m._normalize_tool_choice); "
        "print('PATCHED' if 'kind == \"auto\"' in src else 'UNPATCHED')"
    )
    try:
        proc = subprocess.run(
            ["uv", "run", "--with", "workbuddy2api", "python", "-c", probe],
            capture_output=True,
            text=True,
            timeout=90,
        )
        return proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else "UNKNOWN"
    except Exception:  # noqa: BLE001
        return "UNKNOWN"


def check_health(base: str) -> dict:
    code, body = http_get(f"{base}/health")
    if code != 200:
        return {"ok": False, "detail": f"HTTP {code}: {body[:200]}"}
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return {"ok": False, "detail": f"invalid JSON: {body[:200]}"}
    ok = data.get("status") == "ok" and data.get("authenticated") is True
    return {
        "ok": ok,
        "authenticated": data.get("authenticated"),
        "token_valid": data.get("token_valid"),
        "uptime_seconds": data.get("uptime_seconds"),
        "backend": data.get("backend"),
    }


def check_models(base: str) -> tuple[int, int]:
    code, body = http_get(f"{base}/v1/models")
    if code != 200:
        return code, 0
    try:
        return code, len(json.loads(body).get("models", []))
    except json.JSONDecodeError:
        return code, -1


def reproduce_tool_choice(base: str, model: str) -> tuple[int, str]:
    payload = {
        "model": model,
        "max_tokens": 16,
        "tool_choice": {"type": "auto"},
        "tools": [
            {
                "name": "get_time",
                "description": "Get current time",
                "input_schema": {"type": "object", "properties": {}},
            }
        ],
        "messages": [{"role": "user", "content": "hi"}],
    }
    import time

    code, body = http_post(
        f"{base}/v1/messages",
        payload,
        session_id=f"diag-{int(time.time())}",
    )
    return code, body[:220]


def check_cooldowns(base: str, model: str) -> str:
    code, body = http_get(f"{base}/admin/api/model-routing/cooldowns?model={model}")
    if code != 200:
        return f"HTTP {code}"
    try:
        data = json.loads(body)
        accounts = data.get("accounts", [])
        if not accounts:
            return "no accounts"
        out = []
        for acc in accounts:
            out.append(
                f"{acc.get('label', '?')}: status={acc.get('status')} "
                f"can_attempt={acc.get('can_attempt')} cooling={acc.get('cooling')}"
            )
        return "; ".join(out)
    except json.JSONDecodeError:
        return "invalid JSON"


def check_recent_errors() -> list[str]:
    log = Path.home() / ".workbuddy2api" / "proxy.log"
    if not log.is_file():
        return []
    try:
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    errs = [ln for ln in lines if "upstream_error" in ln or "[ERROR]" in ln]
    return errs[-5:]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--base-url", default="http://127.0.0.1:8787")
    ap.add_argument("--model", default="glm-5.2")
    args = ap.parse_args()

    print("=" * 60)
    print("codebuddy-proxy diagnostics")
    print("=" * 60)

    health = check_health(args.base_url)
    print(f"[1] health      : {'OK' if health['ok'] else 'FAIL'}  {health}")
    if not health["ok"]:
        print("\n>> Service is not healthy. Start it first, then re-run diagnostics.")
        return 1

    patch = check_patch()
    print(f"[2] patch       : {patch}")

    code, count = check_models(args.base_url)
    print(f"[3] models      : HTTP {code}, {count} models")

    code, detail = reproduce_tool_choice(args.base_url, args.model)
    verdict = "OK" if code == 200 else "FAIL"
    print(f"[4] tool_choice : {verdict} (HTTP {code}) on model={args.model}")
    if code != 200:
        print(f"    response: {detail}")

    cd = check_cooldowns(args.base_url, args.model)
    print(f"[5] cooldowns   : {cd}")

    errs = check_recent_errors()
    if errs:
        print(f"[6] recent errors ({len(errs)}):")
        for ln in errs:
            print(f"    {ln[:180]}")

    print("-" * 60)
    if patch == "PATCHED" and code == 200:
        print("RESULT: healthy. Service and tool_choice handling are working.")
        return 0
    if patch != "PATCHED":
        print("RESULT: patch missing. Run patch_tool_choice.py then restart service.")
        return 2
    print("RESULT: tool_choice still failing. Check cooldowns / account quota / upstream.")
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
