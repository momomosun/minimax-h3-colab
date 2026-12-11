#!/usr/bin/env python3
"""
Client CLI to control the remote Colab watcher host via SSH +
/Users/Shared/h3-colab-ctl/.

Examples:
  python3 h3_colab_ctl.py heartbeat
  python3 h3_colab_ctl.py status
  python3 h3_colab_ctl.py start
  python3 h3_colab_ctl.py start --gpus G4,H100,A100 --min-vram 75
  python3 h3_colab_ctl.py stop
  python3 h3_colab_ctl.py repair
  python3 h3_colab_ctl.py watchdog_on --retry-interval 600
  python3 h3_colab_ctl.py watchdog_off
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone


DEFAULT_SSH = "macmini"
DEFAULT_CTL_DIR = "/Users/Shared/h3-colab-ctl"
DEFAULT_GPUS = ["G4", "H100", "A100"]
DEFAULT_RETRY_INTERVAL = 600


def local_auth_health(timeout: float = 8.0) -> dict:
    cfg_path = os.path.expanduser("~/.config/minimax-h3-colab.json")
    if not os.path.exists(cfg_path):
        return {"reachable": False, "error": "missing ~/.config/minimax-h3-colab.json"}
    try:
        with open(cfg_path, encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception as e:
        return {"reachable": False, "error": f"invalid config json: {e!r}"}
    url = str(cfg.get("url", "https://h3.example.com")).rstrip("/") + "/health"
    token = str(cfg.get("token", ""))
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "minimax-h3-colab-cli/1.0",
            "Authorization": f"Bearer {token}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            try:
                data = json.loads(raw)
            except Exception:
                data = {"raw": raw[:300]}
            return {"reachable": True, "http_status": r.status, "data": data}
    except urllib.error.HTTPError as e:
        return {"reachable": False, "http_status": e.code, "error": e.read().decode("utf-8", "replace")[:240]}
    except Exception as e:
        return {"reachable": False, "error": repr(e)}


def ssh_run(host: str, script: str, stdin_bytes: bytes | None = None, timeout: int = 20) -> subprocess.CompletedProcess:
    if not host or host.startswith("-"):
        raise ValueError(f"Invalid SSH host: {host!r}")
    try:
        return subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "--", host, script],
            input=stdin_bytes,
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"SSH command timed out after {timeout}s on host {host!r}") from e


def read_remote_json(host: str, remote_path: str) -> dict | None:
    qpath = shlex.quote(remote_path)
    p = ssh_run(host, f"cat {qpath} 2>/dev/null || true")
    if p.returncode != 0:
        raise RuntimeError(f"SSH error: {p.stderr.decode('utf-8', 'replace').strip()}")
    raw = p.stdout.decode("utf-8", "replace").strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception as e:
        raise RuntimeError(f"Invalid JSON at {remote_path}: {e!r}") from e


def write_remote_request(host: str, ctl_dir: str, req_id: str, payload: dict) -> str:
    inbox_dir = shlex.quote(f"{ctl_dir}/inbox")
    outbox_dir = shlex.quote(f"{ctl_dir}/outbox")
    done_dir = shlex.quote(f"{ctl_dir}/done")
    tmp_path = f"{ctl_dir}/inbox/.{req_id}.tmp"
    final_path = f"{ctl_dir}/inbox/{req_id}.json"
    qtmp = shlex.quote(tmp_path)
    qfinal = shlex.quote(final_path)
    body = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    cmd = (
        f"mkdir -p {inbox_dir} {outbox_dir} {done_dir} && "
        f"cat > {qtmp} && "
        f"(if [ \"$(stat -f '%Sg' {inbox_dir} 2>/dev/null || echo '')\" = 'wheel' ]; then chmod 664 {qtmp}; else chmod 660 {qtmp}; fi) && "
        f"mv {qtmp} {qfinal}"
    )
    p = ssh_run(host, cmd, stdin_bytes=body)
    if p.returncode != 0:
        raise RuntimeError(f"Failed to enqueue request: {p.stderr.decode('utf-8', 'replace').strip()}")
    return final_path


def parse_gpus(gpus_arg: str | None) -> list[str]:
    if not gpus_arg:
        return list(DEFAULT_GPUS)
    parsed = [g.strip().upper() for g in gpus_arg.split(",") if g.strip()]
    return parsed or list(DEFAULT_GPUS)


def main() -> int:
    ap = argparse.ArgumentParser(description="Control remote Colab watcher over SSH inbox/outbox")
    ap.add_argument(
        "action",
        choices=[
            "heartbeat",
            "status",
            "resources",
            "screenshot",
            "sessions",
            "test_second_gpu",
            "fix_cell2_cell5",
            "watchdog_on",
            "watchdog_off",
            "start",
            "stop",
            "repair",
        ],
    )
    ap.add_argument("--ssh", default=DEFAULT_SSH, help="SSH host alias or user@ip (default: macmini)")
    ap.add_argument("--ctl-dir", default=DEFAULT_CTL_DIR, help="Control dir on remote macOS host")
    ap.add_argument("--gpus", default=None, help="Comma-separated GPU preference (default: G4,H100,A100; preserves existing value on watchdog_on/off unless passed)")
    ap.add_argument("--min-vram", type=float, default=None, help="Minimum acceptable VRAM GB (default: 75.0)")
    ap.add_argument("--retry-interval", type=int, default=None, help="Watchdog retry interval in seconds (default: 600)")
    ap.add_argument("--timeout", type=int, default=900, help="Seconds to wait for model load/health")
    ap.add_argument("--force-restart", action="store_true", help="Force disconnect before start")
    ap.add_argument("--terminate-all", action="store_true", help="Terminate active Colab sessions (for sessions action)")
    ap.add_argument("--no-wait", action="store_true", help="Enqueue command and exit immediately")
    args = ap.parse_args()

    if args.action in ("watchdog_on", "watchdog_off"):
        # N2 single-writer pattern: enqueue watchdog_set via inbox/ so only the watcher process writes state/watchdog.json
        # (eliminates cross-user sticky-bit rename EPERM and preserves any fields not explicitly passed).
        ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        req_id = f"{ts}-{args.action}-{uuid.uuid4().hex[:6]}"
        wd_req: dict = {"action": "watchdog_set", "enabled": (args.action == "watchdog_on")}
        if args.gpus is not None:
            wd_req["prefer_gpus"] = parse_gpus(args.gpus)
        if args.min_vram is not None:
            wd_req["min_vram_gb"] = args.min_vram
        if args.retry_interval is not None:
            wd_req["retry_interval_sec"] = args.retry_interval
        path = write_remote_request(args.ssh, args.ctl_dir, req_id, wd_req)
        print(f"Enqueued {req_id} -> {args.ssh}:{path}", file=sys.stderr, flush=True)
        if args.no_wait:
            print(json.dumps({"enqueued": True, "id": req_id, "remote_path": path}, indent=2))
            return 0
        result_path = f"{args.ctl_dir}/outbox/{req_id}.result.json"
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                res = read_remote_json(args.ssh, result_path)
            except RuntimeError:
                res = None
            if res is not None:
                print(json.dumps(res, indent=2, ensure_ascii=False))
                return 0 if res.get("ok") else 1
            time.sleep(1.0)
        print(json.dumps({
            "ok": False,
            "queued": True,
            "id": req_id,
            "error": "Timed out after 30s waiting for watcher (likely busy with another action); request remains queued in inbox/ and will apply once idle.",
        }, indent=2))
        return 2

    if args.action == "heartbeat":
        hb = read_remote_json(args.ssh, f"{args.ctl_dir}/outbox/heartbeat.json")
        auth_h = local_auth_health()
        if hb is None:
            print(json.dumps({"ok": False, "error": "No heartbeat.json yet — watcher may not be started on the host account.", "auth_health": auth_h}, indent=2))
            return 1
        hb["auth_health"] = auth_h
        print(json.dumps(hb, indent=2, ensure_ascii=False))
        return 0

    gpus = parse_gpus(args.gpus)
    min_vram = args.min_vram if args.min_vram is not None else 75.0
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    req_id = f"{ts}-{args.action}-{uuid.uuid4().hex[:6]}"
    payload: dict = {"action": args.action}
    if args.action == "sessions" and args.terminate_all:
        payload["terminate_all"] = True
    if args.action in ("start", "repair"):
        payload["prefer_gpus"] = gpus
        payload["min_vram_gb"] = min_vram
        payload["timeout_sec"] = args.timeout
        if args.force_restart:
            payload["force_restart"] = True

    path = write_remote_request(args.ssh, args.ctl_dir, req_id, payload)
    print(f"Enqueued {req_id} -> {args.ssh}:{path}", file=sys.stderr, flush=True)
    if args.no_wait:
        print(json.dumps({"enqueued": True, "id": req_id, "remote_path": path}, indent=2))
        return 0

    result_path = f"{args.ctl_dir}/outbox/{req_id}.result.json"
    status_path = f"{args.ctl_dir}/outbox/{req_id}.status.json"
    extra_gpu_wait = 150 * len(gpus) if args.action in ("start", "repair") else 0
    deadline = time.time() + args.timeout + extra_gpu_wait + 60
    picked_up = False
    while time.time() < deadline:
        try:
            res = read_remote_json(args.ssh, result_path)
        except RuntimeError as e:
            print(f"Transient SSH read error (retrying): {e}", file=sys.stderr, flush=True)
            time.sleep(5.0)
            continue
        if res is not None:
            auth_h = local_auth_health()
            res["auth_health"] = auth_h
            if args.action in ("start", "repair") and auth_h.get("reachable"):
                vram = float((auth_h.get("data") or {}).get("vram_total_gb", 0) or 0)
                if 0 < vram < min_vram:
                    # Enforce VRAM guardrail from client side without pausing 24/7 watchdog (N5)
                    stop_id = f"{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-stop-{uuid.uuid4().hex[:6]}"
                    write_remote_request(args.ssh, args.ctl_dir, stop_id, {"action": "stop", "pause_watchdog": False})
                    res["ok"] = False
                    res["status"] = "wrong_gpu_auto_stopped"
                    res["error"] = f"Authenticated /health VRAM {vram} GB < {min_vram} GB; enqueued disconnect ({stop_id}, watchdog kept enabled)."
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0 if res.get("ok") else 1
        if not picked_up:
            try:
                st = read_remote_json(args.ssh, status_path)
            except RuntimeError:
                st = None
            if st is not None:
                picked_up = True
                print(f"Watcher picked up {req_id} ({st.get('state')})...", file=sys.stderr, flush=True)
        time.sleep(3.0)

    print(json.dumps({"ok": False, "id": req_id, "error": "Timed out waiting for watcher result"}, indent=2))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
