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
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone


DEFAULT_SSH = "macmini"
DEFAULT_CTL_DIR = "/Users/Shared/h3-colab-ctl"


def local_auth_health(timeout: float = 8.0) -> dict:
    cfg_path = os.path.expanduser("~/.config/minimax-h3-colab.json")
    if not os.path.exists(cfg_path):
        return {"reachable": False, "error": "missing ~/.config/minimax-h3-colab.json"}
    with open(cfg_path, encoding="utf-8") as f:
        cfg = json.load(f)
    url = cfg.get("url", "https://h3.example.com").rstrip("/") + "/health"
    token = cfg.get("token", "")
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "minimax-h3-colab-cli/1.0",
            "Authorization": f"Bearer {token}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return {"reachable": True, "http_status": r.status, "data": json.loads(r.read().decode("utf-8", "replace"))}
    except urllib.error.HTTPError as e:
        return {"reachable": False, "http_status": e.code, "error": e.read().decode("utf-8", "replace")[:240]}
    except Exception as e:
        return {"reachable": False, "error": repr(e)}


def ssh_run(host: str, script: str, stdin_bytes: bytes | None = None, timeout: int = 20) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", host, script],
        input=stdin_bytes,
        capture_output=True,
        timeout=timeout,
    )


def read_remote_json(host: str, remote_path: str) -> dict | None:
    p = ssh_run(host, f"cat {remote_path!r} 2>/dev/null || true")
    if p.returncode != 0:
        raise RuntimeError(f"SSH error: {p.stderr.decode('utf-8', 'replace').strip()}")
    raw = p.stdout.decode("utf-8", "replace").strip()
    if not raw:
        return None
    return json.loads(raw)


def write_remote_request(host: str, ctl_dir: str, req_id: str, payload: dict) -> str:
    tmp_path = f"{ctl_dir}/inbox/.{req_id}.tmp"
    final_path = f"{ctl_dir}/inbox/{req_id}.json"
    body = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    cmd = (
        f"mkdir -p {ctl_dir}/inbox {ctl_dir}/outbox {ctl_dir}/done && "
        f"cat > {tmp_path!r} && chmod 666 {tmp_path!r} && mv {tmp_path!r} {final_path!r}"
    )
    p = ssh_run(host, cmd, stdin_bytes=body)
    if p.returncode != 0:
        raise RuntimeError(f"Failed to enqueue request: {p.stderr.decode('utf-8', 'replace').strip()}")
    return final_path


def main() -> int:
    ap = argparse.ArgumentParser(description="Control remote Colab watcher over SSH inbox/outbox")
    ap.add_argument("action", choices=["heartbeat", "status", "resources", "screenshot", "sessions", "test_second_gpu", "fix_cell2_cell5", "watchdog_on", "watchdog_off", "start", "stop", "repair"])
    ap.add_argument("--ssh", default=DEFAULT_SSH, help="SSH host alias or user@ip (default: macmini)")
    ap.add_argument("--ctl-dir", default=DEFAULT_CTL_DIR, help="Control dir on remote Mac Mini")
    ap.add_argument("--gpus", default="G4,H100", help="Comma-separated GPU preference for start/repair (avoids 40GB A100)")
    ap.add_argument("--min-vram", type=float, default=75.0, help="Minimum acceptable VRAM GB (rejects 40GB A100)")
    ap.add_argument("--timeout", type=int, default=900, help="Seconds to wait for result")
    ap.add_argument("--force-restart", action="store_true", help="Force disconnect before start")
    ap.add_argument("--terminate-all", action="store_true", help="Terminate active Colab sessions (for sessions action)")
    ap.add_argument("--no-wait", action="store_true", help="Enqueue command and exit immediately")
    args = ap.parse_args()

    if args.action in ("watchdog_on", "watchdog_off"):
        wd_payload = {
            "enabled": (args.action == "watchdog_on"),
            "prefer_gpus": [g.strip() for g in args.gpus.split(",") if g.strip()],
            "min_vram_gb": args.min_vram,
            "retry_interval_sec": 180,
        }
        body = (json.dumps(wd_payload, indent=2) + "\n").encode("utf-8")
        p = ssh_run(
            args.ssh,
            f"cat > {args.ctl_dir}/watchdog.json.tmp && chmod 666 {args.ctl_dir}/watchdog.json.tmp && mv {args.ctl_dir}/watchdog.json.tmp {args.ctl_dir}/watchdog.json",
            stdin_bytes=body,
        )
        if p.returncode != 0:
            raise RuntimeError(f"Failed to update watchdog.json: {p.stderr.decode('utf-8', 'replace').strip()}")
        print(json.dumps({"ok": True, "watchdog": wd_payload}, indent=2))
        return 0

    if args.action == "heartbeat":
        hb = read_remote_json(args.ssh, f"{args.ctl_dir}/outbox/heartbeat.json")
        auth_h = local_auth_health()
        if hb is None:
            print(json.dumps({"ok": False, "error": "No heartbeat.json yet — watcher may not be started on the host account.", "auth_health": auth_h}, indent=2))
            return 1
        hb["auth_health"] = auth_h
        print(json.dumps(hb, indent=2, ensure_ascii=False))
        return 0

    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    req_id = f"{ts}-{args.action}-{uuid.uuid4().hex[:6]}"
    payload: dict = {"action": args.action}
    if args.action == "sessions" and args.terminate_all:
        payload["terminate_all"] = True
    if args.action in ("start", "repair"):
        payload["prefer_gpus"] = [g.strip() for g in args.gpus.split(",") if g.strip()]
        payload["min_vram_gb"] = args.min_vram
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
    deadline = time.time() + args.timeout + 30
    picked_up = False
    while time.time() < deadline:
        res = read_remote_json(args.ssh, result_path)
        if res is not None:
            auth_h = local_auth_health()
            res["auth_health"] = auth_h
            if args.action in ("start", "repair") and auth_h.get("reachable"):
                vram = float((auth_h.get("data") or {}).get("vram_total_gb", 0) or 0)
                if 0 < vram < args.min_vram:
                    # Enforce VRAM guardrail from mo's side too
                    stop_id = f"{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-stop-{uuid.uuid4().hex[:6]}"
                    write_remote_request(args.ssh, args.ctl_dir, stop_id, {"action": "stop"})
                    res["ok"] = False
                    res["status"] = "wrong_gpu_auto_stopped"
                    res["error"] = f"Authenticated /health VRAM {vram} GB < {args.min_vram} GB; enqueued stop ({stop_id})."
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0 if res.get("ok") else 1
        if not picked_up:
            st = read_remote_json(args.ssh, status_path)
            if st is not None:
                picked_up = True
                print(f"Watcher picked up {req_id} ({st.get('state')})...", file=sys.stderr, flush=True)
        time.sleep(3.0)

    print(json.dumps({"ok": False, "id": req_id, "error": "Timed out waiting for watcher result"}, indent=2))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
