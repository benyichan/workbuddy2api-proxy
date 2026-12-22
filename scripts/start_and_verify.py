#!/usr/bin/env python3
"""Start the codebuddy-proxy service and verify it end-to-end, idempotently.

Every stage of the workflow has a machine-checkable acceptance point, so the
whole flow is self-verifying:

    stage                  assertion
    ---------------------  --------------------------------------------------
    uv present             shutil.which / ~/.local/bin fallback resolves
    tool_choice patch      patch_tool_choice.py exit code 0 (marker verified
                           through uv import, not by re-reading the file)
    service listening      GET /health answers within timeout
    service healthy        /health status == "ok"
    account linked         /health authenticated == true (else: link at /admin)
    model catalog          /v1/models returns > 0 models
    tool_choice end-to-end POST /v1/messages with {"type":"auto"} + tools -> 200
    auto-assign models     minimal request per auto_assign model -> 200;
                           409 + zero credits -> WARN (or fix with
                           --fix-zero-balance via the zero-balance whitelist)

Modes:
    (default)          ensure: patch if needed, start if not running (or if a
                       fresh patch requires a restart), then verify
    --verify-only      read-only verification of an already running service
    --restart          stop + start + verify
    --stop             stop the service (pidfile, else port listener) and exit
    --fix-zero-balance opt-in: whitelist auto-assign models that 409 solely
                       because the account credit balance is zero
    --json             machine-readable report on stdout

Exit codes: 0 = all checks pass (warnings allowed), 1 = a check failed,
2 = environment/startup failure (uv missing, service never became ready).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE_DEFAULT = "http://127.0.0.1:8787"
HOME_DIR = Path.home() / ".workbuddy2api"
PID_FILE = HOME_DIR / "start-verify.pid"
CONSOLE_LOG = HOME_DIR / "start-verify-console.log"
JSONL_LOG = HOME_DIR / "codebuddy-proxy.jsonl"
MANAGER_HEADERS = {"X-Account-Manager": "1", "Origin": BASE_DEFAULT}


def http(method: str, url: str, body: dict | None = None,
         headers: dict | None = None, timeout: float = 30.0):
    """Return (status_code, parsed_json_or_text). Never raises on HTTP error."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            status = resp.status
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        status = exc.code
    except Exception as exc:  # noqa: BLE001
        return 0, str(exc)
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, raw


def find_uv() -> str | None:
    found = shutil.which("uv")
    if found:
        return found
    for cand in (Path.home() / ".local/bin/uv.exe", Path.home() / ".local/bin/uv"):
        if cand.is_file():
            return str(cand)
    return None


def listener_pid(port: int) -> int | None:
    """Best-effort PID of the process LISTENING on the port (Windows netstat,
    POSIX lsof/ss fallback)."""
    if os.name != "nt":
        for cmd in (["lsof", "-ti", f"tcp:{port}", "-sTCP:LISTEN"],
                    ["ss", "-ltnp", f"sport = :{port}"]):
            try:
                out = (subprocess.run(cmd, capture_output=True, timeout=10).stdout or b"")
                text = out.decode("utf-8", errors="replace").strip()
                if cmd[0] == "lsof":
                    first = text.splitlines()[0] if text else ""
                    if first.strip().isdigit():
                        return int(first.strip())
                else:
                    import re
                    m = re.search(r"pid=(\d+)", text)
                    if m:
                        return int(m.group(1))
            except Exception:  # noqa: BLE001
                continue
        return None
    try:
        raw = subprocess.run(["netstat", "-ano"], capture_output=True,
                             timeout=15).stdout or b""
        # Windows 中文系统 netstat 输出为 GBK，需容错解码
        out = raw.decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        return None
    for line in out.splitlines():
        if f":{port}" in line and "LISTENING" in line:
            parts = line.split()
            if parts and parts[-1].isdigit():
                return int(parts[-1])
    return None


def stop_service(base: str) -> str:
    port = int(base.rsplit(":", 1)[-1].split("/")[0])
    pid = None
    if PID_FILE.is_file():
        try:
            pid = int(PID_FILE.read_text().strip())
        except ValueError:
            pid = None
    if pid is None:
        pid = listener_pid(port)
    if pid is None:
        return "no running service found"
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                       capture_output=True, timeout=30)
    else:
        os.kill(pid, 15)
    PID_FILE.unlink(missing_ok=True)
    for _ in range(20):
        if http("GET", base + "/health", timeout=2)[0] == 0:
            return f"stopped pid {pid}"
        time.sleep(0.5)
    return f"stop requested for pid {pid} (port still answering)"


def start_service(uv: str) -> int:
    HOME_DIR.mkdir(parents=True, exist_ok=True)
    cmd = [uv, "run", "--with", "workbuddy2api", "python", "-m", "codebuddy_proxy",
           "--log-file", str(JSONL_LOG)]
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = (subprocess.DETACHED_PROCESS
                                   | subprocess.CREATE_NEW_PROCESS_GROUP)
    else:
        kwargs["start_new_session"] = True  # survive terminal exit / Ctrl-C
    with open(CONSOLE_LOG, "ab") as log:
        proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, **kwargs)
    PID_FILE.write_text(str(proc.pid))
    return proc.pid


def wait_ready(base: str, timeout: float) -> dict | None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        status, payload = http("GET", base + "/health", timeout=3)
        if status == 200 and isinstance(payload, dict):
            return payload
        time.sleep(1)
    return None


def ensure_patch(verify_only: bool) -> tuple[bool, bool, str]:
    """Return (ok, newly_applied, detail)."""
    script = Path(__file__).with_name("patch_tool_choice.py")
    args = [sys.executable, str(script)] + (["--check"] if verify_only else [])
    proc = subprocess.run(args, capture_output=True, text=True, timeout=300)
    out = (proc.stdout + proc.stderr).strip().splitlines()
    detail = out[-1] if out else f"exit {proc.returncode}"
    newly = "patch applied and verified" in proc.stdout
    return proc.returncode == 0, newly, detail


def verify(base: str, model_override: str | None, fix_zero: bool) -> list[dict]:
    checks: list[dict] = []

    def add(name, ok, detail, warn=False):
        checks.append({"name": name,
                       "status": "warn" if warn else ("pass" if ok else "fail"),
                       "detail": detail})

    status, health = http("GET", base + "/health", timeout=5)
    healthy = status == 200 and isinstance(health, dict) and health.get("status") == "ok"
    add("health", healthy, f"HTTP {status} status={health.get('status') if isinstance(health, dict) else health}")
    auth = bool(isinstance(health, dict) and health.get("authenticated"))
    add("authenticated", auth,
        "authenticated=true" if auth else "not linked: open /admin to link an account")

    status, models = http("GET", base + "/v1/models", timeout=10)
    ids = [m.get("id") for m in models.get("models", [])] if isinstance(models, dict) else []
    add("model_catalog", status == 200 and len(ids) > 0, f"HTTP {status}, {len(ids)} models")

    verify_model = model_override or next((m for m in ("glm-5.2", "auto", "hy4flash-free")
                                           if m in ids), ids[0] if ids else "auto")
    body = {"model": verify_model, "max_tokens": 48,
            "tool_choice": {"type": "auto"},
            "tools": [{"name": "get_weather", "description": "Get weather",
                       "input_schema": {"type": "object",
                                        "properties": {"city": {"type": "string"}},
                                        "required": ["city"]}}],
            "messages": [{"role": "user", "content": "北京天气怎么样"}]}
    status, resp = http("POST", base + "/v1/messages", body,
                        {"X-Session-Id": f"start-verify-{int(time.time())}"}, timeout=60)
    add("tool_choice_e2e", status == 200,
        f"model={verify_model} HTTP {status}" + ("" if status == 200 else f" {str(resp)[:160]}"))

    status, routing = http("GET", base + "/admin/api/model-routing", timeout=10)
    auto_assign = routing.get("auto_assign", {}) if isinstance(routing, dict) else {}
    status, accounts = http("GET", base + "/admin/api/accounts", timeout=10)
    acct = accounts.get("active_account_id") if isinstance(accounts, dict) else None
    remaining = None
    if acct:
        _, credits = http("GET", f"{base}/admin/api/accounts/{acct}/credits",
                          headers=MANAGER_HEADERS, timeout=20)
        if isinstance(credits, dict):
            remaining = credits.get("remaining")
    for model in auto_assign:
        status, resp = http("POST", base + "/v1/chat/completions",
                            {"model": model, "max_tokens": 8, "stream": False,
                             "messages": [{"role": "user", "content": "hi"}]},
                            {"X-Session-Id": f"start-verify-aa-{int(time.time())}"},
                            timeout=60)
        if status == 200:
            add(f"auto_assign:{model}", True, "HTTP 200")
            continue
        if status == 409 and remaining == 0:
            if fix_zero and acct:
                put_status, _ = http("PUT", base + "/admin/api/zero-balance-models",
                                     {"scope": "workbuddy-domestic", "upstream": model,
                                      "enabled": True}, MANAGER_HEADERS, timeout=15)
                status, resp = http("POST", base + "/v1/chat/completions",
                                    {"model": model, "max_tokens": 8, "stream": False,
                                     "messages": [{"role": "user", "content": "hi"}]},
                                    {"X-Session-Id": f"start-verify-aa2-{int(time.time())}"},
                                    timeout=60)
                add(f"auto_assign:{model}", status == 200,
                    f"zero-balance whitelist PUT {put_status}, retry HTTP {status}")
            else:
                add(f"auto_assign:{model}", False,
                    "409 with zero credits; free-quota models can be whitelisted "
                    "(--fix-zero-balance), paid models need credit refill", warn=True)
        else:
            add(f"auto_assign:{model}", False, f"HTTP {status} {str(resp)[:160]}")
    return checks


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base-url", default=BASE_DEFAULT)
    ap.add_argument("--verify-only", action="store_true")
    ap.add_argument("--restart", action="store_true")
    ap.add_argument("--stop", action="store_true")
    ap.add_argument("--fix-zero-balance", action="store_true")
    ap.add_argument("--model", default=None, help="model used for the tool_choice probe")
    ap.add_argument("--timeout", type=float, default=120, help="readiness wait seconds")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    base = args.base_url.rstrip("/")

    if args.stop:
        print(stop_service(base))
        return 0

    report: dict = {"base_url": base, "started": False, "restarted": False,
                    "patch_newly_applied": False, "checks": []}

    uv = find_uv()
    if not uv:
        print("[FAIL] uv not found. Install: curl -LsSf https://astral.sh/uv/install.sh | sh "
              "(Git Bash checksum mismatch: see references/troubleshooting.md)", file=sys.stderr)
        return 2
    if not args.verify_only:
        ok, newly, detail = ensure_patch(False)
        report["patch_newly_applied"] = newly
        report["checks"].append({"name": "tool_choice_patch",
                                 "status": "pass" if ok else "fail", "detail": detail})
        if not ok:
            report["result"] = "fail"
            print(json.dumps(report, ensure_ascii=False) if args.json else detail)
            return 1
    else:
        ok, _, detail = ensure_patch(True)
        report["checks"].append({"name": "tool_choice_patch",
                                 "status": "pass" if ok else "fail", "detail": detail})

    running = http("GET", base + "/health", timeout=3)[0] == 200
    need_start = (not running) or args.restart or report["patch_newly_applied"]
    if need_start and not args.verify_only:
        if running:
            stop_service(base)
            report["restarted"] = True
        pid = start_service(uv)
        report["started"] = True
        health = wait_ready(base, args.timeout)
        if health is None:
            print(f"[FAIL] service not ready within {args.timeout}s; see {CONSOLE_LOG}",
                  file=sys.stderr)
            return 2
        print(f"[INFO] service started (pid {pid}), ready")
    elif not running:
        print("[FAIL] service not running; run without --verify-only to start it",
              file=sys.stderr)
        return 2

    report["checks"].extend(verify(base, args.model, args.fix_zero_balance))
    fails = [c for c in report["checks"] if c["status"] == "fail"]
    warns = [c for c in report["checks"] if c["status"] == "warn"]
    report["result"] = "fail" if fails else "pass"
    report["warnings"] = len(warns)

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for c in report["checks"]:
            tag = {"pass": "PASS", "fail": "FAIL", "warn": "WARN"}[c["status"]]
            print(f"[{tag}] {c['name']}: {c['detail']}")
        print(f"RESULT: {report['result']} ({len(report['checks'])} checks, "
              f"{len(warns)} warnings)")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())