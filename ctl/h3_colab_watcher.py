#!/usr/bin/env python3
"""
MiniMax-H3 Colab Directory Watcher (runs on a dedicated macOS host)

Watches `<ctl-dir>/inbox/*.json` for control requests:
  - {"action": "start",  "prefer_gpus": ["G4", "H100", "A100"], "min_vram_gb": 75, "timeout_sec": 900}
  - {"action": "stop"}
  - {"action": "status"}
  - {"action": "repair", "prefer_gpus": ["G4", "H100", "A100"], "min_vram_gb": 75, "timeout_sec": 900}

Writes results atomically to `<ctl-dir>/outbox/<request_id>.result.json`
and keeps `<ctl-dir>/outbox/heartbeat.json` updated every 30s.

Controls a dedicated local Chrome profile (127.0.0.1 CDP) signed into the host's
Google account. Never attempts to bypass login, 2FA, or CAPTCHA challenges:
if authentication or human verification is required, reports `need_human_auth`.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any


CHROME_PATHS = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
]

DEFAULT_COLAB_URL = "https://colab.research.google.com/drive/YOUR_COLAB_NOTEBOOK_ID"
DEFAULT_HEALTH_URL = "https://h3.example.com/health"
ALLOWED_GPUS = ("G4", "H100", "A100")


def sanitize_prefer_gpus(raw: Any, default: list[str] | None = None) -> list[str]:
    fallback = list(default or ["G4", "H100", "A100"])
    if not isinstance(raw, list):
        return fallback
    cleaned: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        g = item.strip().upper()
        if g in ALLOWED_GPUS and g not in cleaned:
            cleaned.append(g)
    return cleaned or fallback


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_watchdog_file(ctl_dir: pathlib.Path) -> pathlib.Path:
    """Prefer `<ctl_dir>/state/watchdog.json` (owned & written solely by watcher — no sticky-bit EPERM).
    On upgrade from legacy `<ctl_dir>/watchdog.json`, preserve existing settings (e.g. enabled=false)
    by migrating into `state/watchdog.json` when writable, or falling back to the legacy path."""
    state_dir = ctl_dir / "state"
    state_file = state_dir / "watchdog.json"
    legacy_file = ctl_dir / "watchdog.json"
    if state_file.exists():
        return state_file
    if legacy_file.exists() and not legacy_file.is_symlink():
        if state_dir.is_dir() and os.access(str(state_dir), os.W_OK):
            try:
                migrated = json.loads(legacy_file.read_text(encoding="utf-8"))
                if isinstance(migrated, dict):
                    atomic_write_json(state_file, migrated, mode=0o640)
                    return state_file
            except Exception as e:
                print(f"[{utc_now()}] Warn: failed to migrate legacy {legacy_file}: {e}", flush=True)
        return legacy_file
    if state_dir.is_dir() and os.access(str(state_dir), os.W_OK):
        return state_file
    return legacy_file


def _effective_mode(parent: pathlib.Path, mode: int) -> int:
    """Use strict group-only mode (0640) inside dedicated-group dirs (e.g. 1770 h3ctl).
    Inside legacy /Users/Shared dirs that still inherit macOS `wheel` group (mode o+r),
    add world-read (0644) so cross-account SSH clients not in `wheel` can still read outbox."""
    try:
        if (mode & 0o004) == 0 and (parent.stat().st_mode & 0o004) != 0:
            return mode | 0o004
    except OSError:
        pass
    return mode


def atomic_write_json(path: pathlib.Path, data: dict[str, Any], mode: int = 0o640) -> None:
    if path.is_symlink():
        raise OSError(f"Refusing to overwrite symlink: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    eff_mode = _effective_mode(path.parent, mode)
    payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
        try:
            os.chmod(tmp_path, eff_mode)
        except OSError:
            pass
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def append_wd_log(outbox: pathlib.Path, msg: str) -> None:
    try:
        log_path = outbox / "watchdog.log"
        if log_path.is_symlink():
            return
        eff_mode = _effective_mode(outbox, 0o640)
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(str(log_path), flags, eff_mode)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(f"[{utc_now()}] {msg}\n")
    except Exception:
        pass


def safe_screenshot(page, dest: pathlib.Path, mode: int = 0o640) -> None:
    if dest.is_symlink():
        raise OSError(f"Refusing to overwrite symlink: {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    eff_mode = _effective_mode(dest.parent, mode)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".png", dir=str(dest.parent))
    os.close(fd)
    tmp_path = pathlib.Path(tmp_name)
    try:
        page.screenshot(path=str(tmp_path), full_page=False)
        try:
            os.chmod(tmp_path, eff_mode)
        except OSError:
            pass
        os.replace(tmp_path, dest)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def redact(text: str) -> str:
    if not text:
        return ""
    # Redact Cloudflare secret fields, Bearer tokens, CLI --token args, printed API Tokens, and long random tokens
    text = re.sub(r"(AccountSecret|TunnelSecret)[\"']?\s*[:=]\s*[\"']?[^\s\"',}]+", r"\1:[REDACTED]", text, flags=re.I)
    text = re.sub(r"Bearer\s+[A-Za-z0-9._\-]+", "Bearer [REDACTED]", text, flags=re.I)
    text = re.sub(r"(--token(?:\s+|=))[^\s\"']+", r"\1[REDACTED]", text)
    text = re.sub(r"(API\s*Token\s*[:=]\s*)[^\s\"']+", r"\1[REDACTED]", text, flags=re.I)
    text = re.sub(r"(H3_API_TOKEN\s*[:=]\s*)[^\s\"']+", r"\1[REDACTED]", text, flags=re.I)
    text = re.sub(r"\b(?:hf|gho|ghp|sk)[_\-][A-Za-z0-9_\-]{16,}\b", "[REDACTED]", text)
    text = re.sub(r"(?<![A-Za-z0-9_/\-.])[A-Za-z0-9_\-]{28,}(?![A-Za-z0-9_/\-.])", "[REDACTED]", text)
    return text


def probe_health(health_url: str, timeout: float = 8.0) -> dict[str, Any]:
    req = urllib.request.Request(
        health_url,
        headers={"User-Agent": "minimax-h3-colab-cli/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
            try:
                parsed = json.loads(body)
            except Exception:
                parsed = {"raw": body[:300]}
            return {"reachable": True, "http_status": resp.status, "data": parsed}
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", "replace")[:240]
        # MiniMax-H3 FastAPI /health returns 401 Missing Bearer token when server & tunnel ARE online
        if e.code == 401 and "Bearer" in err_body:
            return {
                "reachable": True,
                "auth_required": True,
                "http_status": 401,
                "data": {},
            }
        return {
            "reachable": False,
            "http_status": e.code,
            "error": err_body,
        }
    except Exception as e:
        return {"reachable": False, "http_status": None, "error": repr(e)}


def probe_health_with_retry(
    health_url: str,
    attempts: int = 3,
    delay: float = 2.0,
    timeout: float = 8.0,
) -> dict[str, Any]:
    """Retry transient health probe misses before assuming the live server is down (N1/N6)."""
    last: dict[str, Any] = {"reachable": False, "http_status": None, "error": "not probed"}
    for i in range(max(1, attempts)):
        last = probe_health(health_url, timeout=timeout)
        if last.get("reachable"):
            return last
        if i + 1 < attempts:
            time.sleep(delay)
    return last


def port_open(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1.0)
        return s.connect_ex((host, port)) == 0


def find_chrome() -> str:
    for p in CHROME_PATHS:
        if os.path.exists(p):
            return p
    raise FileNotFoundError(
        "Google Chrome not found in /Applications. Pass --chrome-bin explicitly."
    )


def ensure_chrome_cdp(chrome_bin: str, profile_dir: pathlib.Path, cdp_port: int, start_url: str) -> None:
    if port_open("127.0.0.1", cdp_port):
        return
    profile_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        chrome_bin,
        f"--remote-debugging-port={cdp_port}",
        "--remote-debugging-address=127.0.0.1",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        start_url,
    ]
    subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = time.time() + 20.0
    while time.time() < deadline:
        if port_open("127.0.0.1", cdp_port):
            time.sleep(1.5)
            return
        time.sleep(0.5)
    raise RuntimeError(f"Chrome did not open CDP port {cdp_port} within 20s.")


class ColabController:
    def __init__(
        self,
        colab_url: str,
        health_url: str,
        chrome_bin: str,
        profile_dir: pathlib.Path,
        cdp_port: int,
    ) -> None:
        self.colab_url = colab_url
        self.health_url = health_url
        self.chrome_bin = chrome_bin
        self.profile_dir = profile_dir
        self.cdp_port = cdp_port

    def _with_page(self, fn):
        from playwright.sync_api import sync_playwright

        ensure_chrome_cdp(self.chrome_bin, self.profile_dir, self.cdp_port, self.colab_url)
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{self.cdp_port}")
            try:
                ctx = browser.contexts[0] if browser.contexts else browser.new_context()
                page = None
                nb_id = self._notebook_id()
                # 1. Exact Colab tab matching notebook ID
                for pg in ctx.pages:
                    u = pg.url or ""
                    if "colab.research.google.com" in u and nb_id and nb_id in u:
                        page = pg
                        break
                # 2. Any open Colab tab for minimax_h3
                if page is None:
                    for pg in ctx.pages:
                        u = pg.url or ""
                        t = (pg.title() or "").lower()
                        if "colab.research.google.com" in u and "minimax" in t:
                            page = pg
                            break
                if page is None:
                    page = ctx.new_page()
                    page.goto(self.colab_url, wait_until="domcontentloaded", timeout=45000)
                    time.sleep(5.0)
                else:
                    page.bring_to_front()
                    time.sleep(1.0)
                return fn(page)
            finally:
                browser.close()

    def _notebook_id(self) -> str:
        m = re.search(r"/drive/([A-Za-z0-9_\-]+)", self.colab_url)
        return m.group(1) if m else ""

    def _check_auth_block(self, page) -> str | None:
        url = (page.url or "").lower()
        if "accounts.google.com" in url or "servicelogin" in url:
            return "Redirected to Google Sign-In (accounts.google.com). Human login required."
        try:
            body_text = page.evaluate("() => (document.body && document.body.innerText || '').slice(0, 4000)")
        except Exception:
            body_text = ""
        low = body_text.lower()
        for marker in [
            "verify it's you",
            "verify it’s you",
            "i'm not a robot",
            "recaptcha",
            "sign in to continue",
            "登录以继续",
            "人机身份验证",
        ]:
            if marker in low:
                return f"Human verification/sign-in prompt detected ({marker})."
        return None

    def _read_page_state(self, page) -> dict[str, Any]:
        st = page.evaluate(
            """() => {
            const connectEl = document.querySelector('colab-connect-button');
            const connectText = (connectEl?.shadowRoot?.textContent || connectEl?.textContent || '').replace(/\\s+/g, ' ').trim();
            const acct = document.querySelector('a[aria-label*="Google"], button[aria-label*="Google"]')?.getAttribute('aria-label') || '';
            const statusBar = (document.querySelector('colab-status-bar')?.innerText || '').replace(/\\s+/g, ' ').trim();
            const toasts = Array.from(document.querySelectorAll('colab-snackbar, [role="alert"], [role="status"], paper-toast, .toast')).map(
                el => (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim()
            ).filter(Boolean).slice(0, 6);
            const dialogs = [];
            function walk(root) {
                for (const el of root.querySelectorAll('*')) {
                    const tag = (el.tagName || '').toLowerCase();
                    if (tag.includes('dialog') || el.getAttribute?.('role') === 'dialog' || el.getAttribute?.('role') === 'alertdialog') {
                        const open = el.open === true || el.hasAttribute?.('open') || getComputedStyle(el).display !== 'none';
                        const txt = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
                        if (open && txt) dialogs.push({ tag, txt: txt.slice(0, 400) });
                    }
                    if (el.shadowRoot) walk(el.shadowRoot);
                }
            }
            walk(document);
            const cells = Array.from(document.querySelectorAll('div.cell')).map((c, idx) => {
                const isCode = c.classList.contains('code');
                const runBtn = c.querySelector('colab-run-button');
                const runAria = runBtn?.getAttribute('aria-label') || runBtn?.shadowRoot?.querySelector('button')?.getAttribute('aria-label') || '';
                const running = !!c.querySelector('colab-run-button[running], .running') || /interrupt|stop|中断|停止/i.test(runAria);
                const execCount = (c.querySelector('.execution_count, .cell-execution-indicator')?.innerText || '').trim();
                return { idx, isCode, running, runAria, execCount };
            });
            return {
                url: location.href,
                title: document.title,
                account: acct,
                connectText,
                statusBar,
                toasts,
                dialogs: dialogs.slice(0, 8),
                cells: cells.filter(c => c.isCode)
            };
        }"""
        )
        # Also collect redacted text from output iframes
        frame_outputs = []
        for idx, fr in enumerate(page.frames):
            fu = fr.url or ""
            if "outputframe" in fu or "colab.googleusercontent.com" in fu:
                try:
                    txt = fr.evaluate("() => (document.body && document.body.innerText || '').slice(-600)")
                    if txt and txt.strip():
                        frame_outputs.append({"frame": idx, "out": redact(txt.strip())})
                except Exception:
                    pass
        st["frame_outputs"] = frame_outputs
        for d in st.get("dialogs", []):
            d["txt"] = redact(d.get("txt", ""))
        return st

    def _click_first_visible(self, page, selectors: list[str], timeout_ms: int = 4000) -> bool:
        for sel in selectors:
            try:
                loc = page.locator(sel).first
                if loc.is_visible(timeout=timeout_ms):
                    loc.click(timeout=timeout_ms)
                    return True
            except Exception:
                continue
        return False

    def _open_runtime_menu(self, page) -> bool:
        # Clear any stray modal dialog blocking the menubar (e.g. Cancel/Close)
        for _ in range(2):
            try:
                st = self._read_page_state(page)
                if not st.get("dialogs"):
                    break
                for label in [r"^(Cancel|Close|取消|关闭)$"]:
                    btn = page.get_by_role("button", name=re.compile(label, re.I)).first
                    if btn.count() > 0 and btn.is_visible(timeout=600):
                        btn.click(timeout=1500)
                        time.sleep(0.4)
                        break
                else:
                    page.keyboard.press("Escape")
                    time.sleep(0.3)
            except Exception:
                break
        return self._click_first_visible(
            page,
            [
                'button[role="menuitem"]:has-text("Runtime")',
                'button:has-text("Runtime")',
                'button[role="menuitem"]:has-text("代码执行程序")',
                'button:has-text("代码执行程序")',
                '#runtime-menu-button',
            ],
            timeout_ms=3000,
        )

    def _select_preferred_gpu(self, page, prefer_gpus: list[str], allow_fast_path: bool = True) -> dict[str, Any]:
        # Dismiss any stray dialog left open from a previous attempt
        try:
            page.keyboard.press("Escape")
            time.sleep(0.3)
        except Exception:
            pass
        # Fast-path: if toolbar connect button already shows a preferred GPU, no dialog change needed
        if allow_fast_path:
            try:
                st0 = self._read_page_state(page)
                ct = (st0.get("connectText") or "").upper()
                if "CONNECTING" not in ct:
                    for gpu in prefer_gpus:
                        if gpu.upper() in ct:
                            return {"ok": True, "selected_gpu": gpu, "already_selected": True, "connectText": st0.get("connectText")}
            except Exception:
                pass

        if not self._open_runtime_menu(page):
            return {"ok": False, "error": "Could not open Runtime menu."}
        time.sleep(0.6)
        if not self._click_first_visible(
            page,
            [
                '[role="menuitem"]:has-text("Change runtime type")',
                '[role="menuitem"]:has-text("更改运行时类型")',
            ],
            timeout_ms=3000,
        ):
            page.keyboard.press("Escape")
            return {"ok": False, "error": "Could not find Change runtime type menu item."}
        time.sleep(1.0)

        chosen = None
        available = []
        for gpu in prefer_gpus:
            # Match radio labels like "G4 GPU", "H100 GPU", "A100 GPU"
            radio_loc = page.locator(f'input[type="radio"][aria-label*="{gpu}"], [role="radio"]:has-text("{gpu}")').first
            try:
                if radio_loc.count() > 0:
                    disabled = radio_loc.is_disabled()
                    available.append({"gpu": gpu, "disabled": disabled})
                    if not disabled and chosen is None:
                        radio_loc.click(timeout=3000)
                        chosen = gpu
                        time.sleep(0.4)
            except Exception:
                continue

        if chosen is None:
            # Close dialog without saving
            self._click_first_visible(
                page,
                ['button:has-text("Cancel")', 'md-text-button:has-text("Cancel")', 'button:has-text("取消")'],
                timeout_ms=2000,
            )
            page.keyboard.press("Escape")
            return {
                "ok": False,
                "error": f"None of preferred GPUs {prefer_gpus} are enabled on this account.",
                "checked": available,
            }

        # Enable High-RAM if toggle/checkbox/md-switch exists and is enabled & unchecked
        try:
            high_ram = page.locator(
                '[role="switch"]:has-text("High-RAM"), [role="checkbox"]:has-text("High-RAM"), '
                '[role="switch"]:has-text("高 RAM"), [role="checkbox"]:has-text("高 RAM")'
            ).first
            if high_ram.count() > 0 and not high_ram.is_disabled():
                checked = high_ram.get_attribute("aria-checked")
                if checked == "false":
                    high_ram.click(timeout=2000)
                    time.sleep(0.3)
            else:
                # Shadow-DOM / sibling-label fallback for Colab md-switch / input checkbox next to "High-RAM"
                page.evaluate("""() => {
                    function walk(root) {
                        for (const el of root.querySelectorAll('md-switch, mwc-switch, input[type="checkbox"], [role="switch"]')) {
                            const aria = (el.getAttribute('aria-label') || '').toLowerCase();
                            const parentTxt = (el.parentElement && el.parentElement.innerText || '').toLowerCase();
                            const grandTxt = (el.parentElement && el.parentElement.parentElement && el.parentElement.parentElement.innerText || '').toLowerCase();
                            const ctx = aria + ' ' + parentTxt + ' ' + grandTxt;
                            if (ctx.includes('high-ram') || ctx.includes('high ram') || ctx.includes('高 ram')) {
                                const isDisabled = Boolean(el.disabled || el.getAttribute('aria-disabled') === 'true');
                                const isChecked = Boolean(el.selected || el.checked || el.getAttribute('aria-checked') === 'true');
                                if (!isDisabled && !isChecked) {
                                    el.click();
                                    return true;
                                }
                            }
                        }
                        for (const el of root.querySelectorAll('*')) {
                            if (el.shadowRoot && walk(el.shadowRoot)) return true;
                        }
                        return false;
                    }
                    return walk(document);
                }""")
                time.sleep(0.3)
        except Exception:
            pass

        saved = False
        try:
            save_btn = page.get_by_role("button", name=re.compile(r"^(Save|保存)$", re.I)).first
            if save_btn.count() > 0 and save_btn.is_visible(timeout=2500):
                if save_btn.is_disabled():
                    page.keyboard.press("Escape")
                    saved = True
                else:
                    save_btn.click(timeout=3000)
                    saved = True
        except Exception:
            pass
        if not saved:
            saved = self._click_first_visible(
                page,
                [
                    'md-filled-button:has-text("Save")',
                    'md-filled-button:has-text("保存")',
                    'md-text-button:has-text("Save")',
                    'mwc-button:has-text("Save")',
                    'button:has-text("Save")',
                    'button:has-text("保存")',
                ],
                timeout_ms=3000,
            )
        if not saved:
            # Shadow-DOM JS click fallback for Save button inside md-dialog
            saved = bool(page.evaluate("""() => {
                function walk(root) {
                    for (const el of root.querySelectorAll('md-filled-button, md-text-button, mwc-button, button')) {
                        const t = (el.innerText || el.textContent || '').trim();
                        if (/^(Save|保存)$/i.test(t) && !el.disabled) {
                            el.click();
                            return true;
                        }
                    }
                    for (const el of root.querySelectorAll('*')) {
                        if (el.shadowRoot && walk(el.shadowRoot)) return true;
                    }
                    return false;
                }
                return walk(document);
            }"""))
        time.sleep(1.2)
        # If changing GPU while a runtime is already connected, Colab shows a confirmation dialog:
        # "Changing runtime attributes may terminate your current session. Are you sure... [Cancel] [OK]"
        try:
            st_after = self._read_page_state(page)
            dlgs_after = " | ".join(d.get("txt", "") for d in st_after.get("dialogs", [])).lower()
            if "terminate your current session" in dlgs_after or "changing runtime attributes" in dlgs_after or "终止您当前的会话" in dlgs_after:
                clicked_ok = self._click_first_visible(
                    page,
                    [
                        'md-filled-button:has-text("OK")',
                        'md-filled-button:has-text("确定")',
                        'button:has-text("OK")',
                        'button:has-text("确定")',
                    ],
                    timeout_ms=2500,
                )
                if not clicked_ok:
                    page.evaluate("""() => {
                        function walk(root) {
                            for (const el of root.querySelectorAll('md-filled-button, md-text-button, button')) {
                                const t = (el.innerText || el.textContent || '').trim();
                                if (/^(OK|Yes|Continue|确定|是)$/i.test(t) && !el.disabled) {
                                    el.click();
                                    return true;
                                }
                            }
                            for (const el of root.querySelectorAll('*')) {
                                if (el.shadowRoot && walk(el.shadowRoot)) return true;
                            }
                            return false;
                        }
                        return walk(document);
                    }""")
                time.sleep(1.5)
        except Exception:
            pass
        return {"ok": saved, "selected_gpu": chosen, "checked": available}

    def _disconnect_runtime(self, page) -> dict[str, Any]:
        if not self._open_runtime_menu(page):
            return {"ok": False, "error": "Could not open Runtime menu."}
        time.sleep(0.6)
        item = page.locator(
            '[role="menuitem"]:has-text("Disconnect and delete runtime"), '
            '[role="menuitem"]:has-text("断开连接并删除运行时")'
        ).first
        try:
            if item.count() == 0:
                page.keyboard.press("Escape")
                return {"ok": True, "note": "Disconnect menu item not found (already disconnected)."}
            aria_disabled = item.get_attribute("aria-disabled")
            if aria_disabled == "true" or item.is_disabled():
                page.keyboard.press("Escape")
                return {"ok": True, "note": "Already disconnected."}
            item.click(timeout=3000)
            time.sleep(0.8)
            # Confirm dialog ("Yes" / "是" / "OK" / "确定") including md-filled-button & shadow DOM
            clicked_yes = self._click_first_visible(
                page,
                [
                    'md-filled-button:has-text("Yes")',
                    'md-filled-button:has-text("OK")',
                    'md-filled-button:has-text("是")',
                    'md-filled-button:has-text("确定")',
                    '[role="dialog"] button:has-text("Yes")',
                    '[role="alertdialog"] button:has-text("Yes")',
                    '[role="dialog"] button:has-text("OK")',
                    '[role="dialog"] button:has-text("是")',
                    '[role="alertdialog"] button:has-text("是")',
                    '[role="dialog"] button:has-text("确定")',
                    'mwc-dialog[open] mwc-button:has-text("Yes")',
                    'md-dialog[open] md-text-button:has-text("Yes")',
                ],
                timeout_ms=3000,
            )
            if not clicked_yes:
                page.evaluate("""() => {
                    function walk(root) {
                        for (const el of root.querySelectorAll('md-filled-button, md-text-button, mwc-button, button')) {
                            const t = (el.innerText || el.textContent || '').trim();
                            if (/^(Yes|OK|是|确定)$/i.test(t) && !el.disabled) {
                                el.click();
                                return true;
                            }
                        }
                        for (const el of root.querySelectorAll('*')) {
                            if (el.shadowRoot && walk(el.shadowRoot)) return true;
                        }
                        return false;
                    }
                    return walk(document);
                }""")
            time.sleep(2.0)
            return {"ok": True, "note": "Disconnect and delete runtime triggered."}
        except Exception as e:
            return {"ok": False, "error": repr(e)}

    def _read_status_badge(self, page) -> str:
        """Recursively walk shadow DOM inside colab-status-bar (and bottom footer) to read the exact GPU badge
        like 'T4 High RAM (Python 3)', 'G4 High RAM (Python 3)', 'H100 High RAM (Python 3)'."""
        try:
            return page.evaluate("""() => {
                function walkText(root) {
                    let out = [];
                    if (!root) return '';
                    for (const node of root.childNodes || []) {
                        if (node.nodeType === 3) {
                            const s = (node.textContent || '').trim();
                            if (s) out.push(s);
                        } else if (node.nodeType === 1) {
                            const tag = (node.tagName || '').toLowerCase();
                            if (tag === 'style' || tag === 'script') continue;
                            if (node.shadowRoot) out.push(walkText(node.shadowRoot));
                            out.push(walkText(node));
                        }
                    }
                    return out.filter(Boolean).join(' ');
                }
                const sb = document.querySelector('colab-status-bar');
                if (sb) {
                    const t = (walkText(sb.shadowRoot) + ' ' + walkText(sb)).replace(/\\s+/g, ' ').trim();
                    if (t) return t;
                }
                // Fallback: look for any bottom-bar element mentioning Python 3
                const all = walkText(document.body);
                const m = all.match(/([A-Za-z0-9\\- ]{1,30}\\(Python 3\\))/);
                return m ? m[1].trim() : '';
            }""") or ""
        except Exception:
            return ""

    def _parse_cell1_vram(self, st: dict[str, Any]) -> float:
        for fr in st.get("frame_outputs") or []:
            out = fr.get("out") or ""
            m = re.search(r"VRAM\s*:\s*([0-9]+(?:\.[0-9]+)?)\s*GB", out, re.I)
            if m:
                try:
                    return float(m.group(1))
                except ValueError:
                    pass
        return 0.0

    def bg_watch_offline_colab(self, wd_cfg: dict[str, Any] | None = None, decline_drive_only: bool = False) -> dict[str, Any]:
        """24/7 Watchdog check run from the heartbeat loop when health is offline:
        1. Auto-decline Cell 2's optional Drive dialog ('No, thanks').
        2. When enabled, auto-dismiss 'Failed to assign a backend' (Cancel — never accept CPU-only).
        3. When enabled, reject & disconnect weak/under-sized GPUs (T4, L4, 40GB A100) immediately!
        4. When enabled, if connected to a valid G4/H100/A100 High-RAM and idle (no cell running), start Cells 1-5 once.
        5. When enabled and disconnected, re-request preferred GPUs every retry_interval_sec (default 600s)."""
        wd_cfg = wd_cfg or {"enabled": False}
        info: dict[str, Any] = {"drive_declined": False, "bg_action": None, "badge": None}
        if not port_open("127.0.0.1", self.cdp_port):
            return info
        wd_enabled = bool(wd_cfg.get("enabled", True))
        if (not wd_enabled) and (not decline_drive_only):
            # M4: When watchdog is disabled, perform zero mutating actions on Colab!
            return info
        prefer_gpus = sanitize_prefer_gpus(wd_cfg.get("prefer_gpus"), default=["G4", "H100", "A100"])
        min_vram_gb = float(wd_cfg.get("min_vram_gb", 75.0))
        retry_interval = float(wd_cfg.get("retry_interval_sec", 600.0))
        from playwright.sync_api import sync_playwright
        try:
            with sync_playwright() as p:
                browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{self.cdp_port}")
                try:
                    ctx = browser.contexts[0] if browser.contexts else None
                    if ctx is None:
                        return info
                    nb_id = self._notebook_id()
                    page = None
                    for pg in ctx.pages:
                        u = pg.url or ""
                        if "colab.research.google.com" in u and (not nb_id or nb_id in u):
                            page = pg
                            break
                    if page is None:
                        return info
                    if self._decline_optional_drive_prompt(page):
                        info["drive_declined"] = True
                        return info
                    if decline_drive_only or (not wd_enabled):
                        return info
                    st = self._read_page_state(page)
                    dlgs_low = " | ".join(d.get("txt", "") for d in (st.get("dialogs") or [])).lower()
                    if "failed to assign a backend" in dlgs_low or "no backend with gpu available" in dlgs_low or "runtime with no accelerator" in dlgs_low:
                        self._click_first_visible(
                            page,
                            ['md-text-button:has-text("Cancel")', 'button:has-text("Cancel")', 'button:has-text("取消")'],
                            timeout_ms=2000,
                        )
                        time.sleep(1.0)
                        st = self._read_page_state(page)
                        info["bg_action"] = "dismissed_no_gpu_dialog"

                    ct = (st.get("connectText") or "").lower()
                    badge = self._read_status_badge(page)
                    info["badge"] = badge
                    badge_up = badge.upper()
                    toasts_low = " ".join(st.get("toasts") or []).lower()
                    frames_txt = "\n".join(fr.get("out", "") for fr in (st.get("frame_outputs") or []))
                    vram_c1 = self._parse_cell1_vram(st)

                    is_connected = ("done" in ct) or ("ram" in ct and "disk" in ct) or ("more_horiz" in ct and "connecting" not in ct)
                    if is_connected:
                        # Guardrail:
                        # - T4 / L4 badge -> always weak (15GB / 24GB), reject immediately!
                        # - Standard A100 WITHOUT "High RAM" ('A100 (Python 3)') -> Google Colab's 40GB A100 SKU (83.5GB RAM / 40GB VRAM) -> reject immediately at 0s!
                        # - G4 / H100 badge -> ALWAYS valid (96GB / 80GB), NEVER reject from stale Cell 1 output!
                        # - A100 High RAM badge -> 80GB A100 SKU, STILL double-check Cell 1 output (scrolled to bottom of Cell 1!) after >= 20s just in case!
                        weak_a100_std_badge = ("A100" in badge_up) and ("HIGH RAM" not in badge_up) and ("G4" not in badge_up) and ("H100" not in badge_up)
                        weak_badge = any(k in badge_up for k in ["T4", "L4"]) or weak_a100_std_badge or "connected to a t4" in toasts_low or "connected to a l4" in toasts_low
                        is_g4_or_h100 = any(k in badge_up for k in ["G4", "H100"])
                        cells_running_for = time.time() - float(getattr(self, "_bg_cells_triggered_at", 0.0))
                        if (
                            ("A100" in badge_up)
                            and (not is_g4_or_h100)
                            and bool(getattr(self, "_bg_cells_triggered", False))
                            and (cells_running_for >= 20.0)
                            and (not bool(getattr(self, "_a100_vram_verified", False)))
                            and vram_c1 == 0.0
                        ):
                            try:
                                page.evaluate("""() => {
                                    const c = document.querySelector('div.cell.code');
                                    if (c) c.scrollIntoView({block: 'end'});
                                }""")
                                time.sleep(0.9)
                                st_c1 = self._read_page_state(page)
                                vram_c1 = self._parse_cell1_vram(st_c1)
                                frames_c1 = "\n".join(fr.get("out", "") for fr in (st_c1.get("frame_outputs") or []))
                                if frames_c1:
                                    frames_txt = frames_txt + "\n" + frames_c1
                            except Exception:
                                pass
                        if (
                            ("A100" in badge_up)
                            and (not is_g4_or_h100)
                            and bool(getattr(self, "_bg_cells_triggered", False))
                            and (cells_running_for >= 20.0)
                            and (vram_c1 >= min_vram_gb)
                        ):
                            self._a100_vram_verified = True
                        weak_a100 = (
                            ("A100" in badge_up)
                            and (not is_g4_or_h100)
                            and bool(getattr(self, "_bg_cells_triggered", False))
                            and (cells_running_for >= 20.0)
                            and ("A100-SXM4-40GB" in frames_txt or (0 < vram_c1 < min_vram_gb))
                        )
                        if weak_badge or weak_a100:
                            self._disconnect_runtime(page)
                            self._bg_cells_triggered = False
                            self._a100_vram_verified = False
                            info["bg_action"] = f"rejected_weak_gpu(badge={badge!r}, vram={vram_c1})"
                            return info

                        # Protect active download/load on a valid GPU ONLY after cells were actually triggered in THIS session
                        # (otherwise stale saved Cell 4 output containing 'Downloading' would block auto_started_cells!)
                        if (
                            bool(getattr(self, "_bg_cells_triggered", False))
                            and any(k in frames_txt for k in ["Downloading", "Reconstructing", "Fetching", "Loading MiniMaxAI"])
                            and "Traceback" not in frames_txt
                            and "KeyboardInterrupt" not in frames_txt
                        ):
                            info["bg_action"] = f"downloading_protected(badge={badge}, vram={vram_c1})"
                            return info

                        # C2 guardrail: NEVER call _trigger_run_all if ANY code cell (e.g. Cell 4 or Cell 5) is already running!
                        # Clicking a running cell's run button sends KeyboardInterrupt and kills the live server.
                        any_cell_running = any(bool(c.get("running")) for c in (st.get("cells") or [])) or ("executing (" in badge.lower())
                        if any_cell_running:
                            info["bg_action"] = f"cell_already_running_protected(badge={badge})"
                            return info

                        # Valid G4 / H100 / A100 High-RAM connected & idle -> start Cells 1-5 ONCE
                        if not getattr(self, "_bg_cells_triggered", False):
                            if any(k in badge_up for k in ["G4", "H100", "A100"]):
                                self._bg_cells_triggered = True
                                self._bg_cells_triggered_at = time.time()
                                self._a100_vram_verified = False
                                self._trigger_run_all(page)
                                info["bg_action"] = f"auto_started_cells({badge})"
                        return info

                    # Not connected
                    self._bg_cells_triggered = False
                    self._a100_vram_verified = False
                    if "connecting" in ct:
                        now_c = time.time()
                        since = float(getattr(self, "_allocating_since", 0.0) or 0.0)
                        if since == 0.0:
                            self._allocating_since = now_c
                            info["bg_action"] = "allocating"
                            return info
                        if now_c - since < 360.0:
                            info["bg_action"] = f"allocating({int(now_c - since)}s)"
                            return info
                        # Stuck allocating > 6 min: NEVER reload if a download is actively updating!
                        self._allocating_since = 0.0
                        if wd_enabled:
                            page.reload(wait_until="domcontentloaded", timeout=45000)
                            time.sleep(5.0)
                            idx = int(getattr(self, "_wd_gpu_idx", 0))
                            gpu = prefer_gpus[idx % len(prefer_gpus)]
                            self._wd_gpu_idx = idx + 1
                            self._last_wd_retry = now_c
                            sel = self._select_preferred_gpu(page, [gpu], allow_fast_path=False)
                            if sel.get("ok"):
                                cbtn = page.locator("colab-connect-button").first
                                if cbtn.count() > 0:
                                    cbtn.click(timeout=3000)
                                info["bg_action"] = f"watchdog_rotated_after_6m({gpu})"
                            else:
                                info["bg_action"] = f"watchdog_rotate_select_failed({gpu})"
                            return info
                        info["bg_action"] = "allocating"
                        return info
                    self._allocating_since = 0.0

                    # Disconnected ("Connect ...") and watchdog enabled -> re-request G4 / H100 politely
                    if wd_enabled:
                        now = time.time()
                        last_try = float(getattr(self, "_last_wd_retry", 0.0))
                        if now - last_try >= retry_interval:
                            idx = int(getattr(self, "_wd_gpu_idx", 0))
                            gpu = prefer_gpus[idx % len(prefer_gpus)]
                            self._wd_gpu_idx = idx + 1
                            self._last_wd_retry = now
                            sel = self._select_preferred_gpu(page, [gpu], allow_fast_path=False)
                            if sel.get("ok"):
                                cbtn = page.locator("colab-connect-button").first
                                if cbtn.count() > 0:
                                    cbtn.click(timeout=3000)
                                info["bg_action"] = f"watchdog_requested({gpu})"
                            else:
                                info["bg_action"] = f"watchdog_select_failed({gpu})"
                    return info
                finally:
                    browser.close()
        except Exception:
            return info

    def bg_verify_online_gpu(self, wd_cfg: dict[str, Any]) -> str | None:
        """When health is online, verify the running GPU is NOT a weak GPU (T4/L4/40GB A100).
        If it is under min_vram_gb, disconnect immediately so the watchdog re-requests G4/H100."""
        if not bool(wd_cfg.get("enabled", True)):
            return None
        if not port_open("127.0.0.1", self.cdp_port):
            return None
        min_vram_gb = float(wd_cfg.get("min_vram_gb", 75.0))
        from playwright.sync_api import sync_playwright
        try:
            with sync_playwright() as p:
                browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{self.cdp_port}")
                try:
                    ctx = browser.contexts[0] if browser.contexts else None
                    if ctx is None:
                        return None
                    nb_id = self._notebook_id()
                    page = None
                    for pg in ctx.pages:
                        u = pg.url or ""
                        if "colab.research.google.com" in u and (not nb_id or nb_id in u):
                            page = pg
                            break
                    if page is None:
                        return None
                    st = self._read_page_state(page)
                    badge = self._read_status_badge(page)
                    vram_c1 = self._parse_cell1_vram(st)
                    badge_up = badge.upper()
                    is_g4_or_h100 = any(k in badge_up for k in ["G4", "H100"])
                    weak_a100_std_badge = ("A100" in badge_up) and ("HIGH RAM" not in badge_up) and (not is_g4_or_h100)
                    if (
                        ("A100" in badge_up)
                        and (not is_g4_or_h100)
                        and (not weak_a100_std_badge)
                        and (not bool(getattr(self, "_a100_vram_verified", False)))
                        and vram_c1 == 0.0
                    ):
                        try:
                            page.evaluate("""() => {
                                const c = document.querySelector('div.cell.code');
                                if (c) c.scrollIntoView({block: 'end'});
                            }""")
                            time.sleep(0.9)
                            st_c1 = self._read_page_state(page)
                            vram_c1 = self._parse_cell1_vram(st_c1)
                            if vram_c1 >= min_vram_gb:
                                self._a100_vram_verified = True
                        except Exception:
                            pass
                    if any(k in badge_up for k in ["T4", "L4"]) or weak_a100_std_badge or ((not is_g4_or_h100) and (0 < vram_c1 < min_vram_gb)):
                        self._disconnect_runtime(page)
                        self._bg_cells_triggered = False
                        self._a100_vram_verified = False
                        return f"online_rejected_weak_gpu(badge={badge!r}, vram={vram_c1})"
                    return None
                finally:
                    browser.close()
        except Exception:
            return None

    def _decline_optional_drive_prompt(self, page) -> bool:
        """Decline Cell 2's optional Google Drive backup prompt ('No, thanks') so Cell 2's
        try/except cleanly skips Drive backup and proceeds to Cells 3-5 using Colab Secrets."""
        try:
            st = self._read_page_state(page)
            dlgs = " | ".join(d.get("txt", "") for d in st.get("dialogs", [])).lower()
            if "permit this notebook to access your google drive" in dlgs or "google 云端硬盘" in dlgs:
                btn = page.get_by_role("button", name=re.compile(r"^(No,?\s*thanks|不用了|取消)$", re.I)).first
                if btn.count() > 0 and btn.is_visible(timeout=2000):
                    btn.click(timeout=2500)
                    time.sleep(1.5)
                    return True
        except Exception:
            pass
        return False

    def _click_code_cell_run_buttons(self, page, skip_drive_cell: bool = True) -> dict[str, Any]:
        """Directly trigger colab-run-button on each code cell (skipping Cell 2 Drive mount
        when skip_drive_cell=True). Far more reliable than the toolbar Run all button."""
        # First clear any menubar focus by clicking a neutral spot
        try:
            page.keyboard.press("Escape")
            time.sleep(0.2)
        except Exception:
            pass
        clicked_indices = page.evaluate(
            """(skipDrive) => {
            const cells = Array.from(document.querySelectorAll('div.cell.code'));
            const clicked = [];
            cells.forEach((cell, i) => {
                const txt = (cell.innerText || '');
                if (skipDrive && (txt.includes('drive.mount') || txt.includes('挂载 Google Drive'))) {
                    return;
                }
                const rb = cell.querySelector('colab-run-button');
                if (!rb) return;
                const innerBtn = rb.shadowRoot && rb.shadowRoot.querySelector('button, [role="button"], #run-button');
                if (innerBtn) {
                    innerBtn.click();
                    clicked.push(i + 1);
                } else {
                    rb.click();
                    clicked.push(i + 1);
                }
            });
            return clicked;
        }""",
            skip_drive_cell,
        )
        time.sleep(2.5)
        # Dismiss benign "Warning: This notebook was not authored by Google" -> "Run anyway"
        try:
            ra = page.get_by_role("button", name=re.compile(r"Run anyway|仍然运行", re.I)).first
            if ra.count() > 0 and ra.is_visible(timeout=2000):
                ra.click(timeout=2500)
                time.sleep(1.5)
        except Exception:
            pass
        return {"ok": len(clicked_indices) > 0, "clicked_cells": clicked_indices}

    def _trigger_run_all(self, page) -> dict[str, Any]:
        # N1 guardrail (shared across ALL callers: bg_watch, action_start, action_repair):
        # NEVER click cell run buttons if ANY code cell is already running — clicking toggles Interrupt!
        try:
            st_cur = self._read_page_state(page)
            badge_cur = self._read_status_badge(page)
            if any(bool(c.get("running")) for c in (st_cur.get("cells") or [])) or ("executing (" in badge_cur.lower()):
                return {"ok": True, "already_running": True, "badge": badge_cur}
        except Exception as e:
            return {"ok": False, "status": "page_state_read_failed", "error": f"Refusing Run all because page state could not be read: {e!r}"}
        # Primary: directly click colab-run-button on ALL code cells (1, 2, 3, 4, 5)
        # Note: Cell 2 MUST run so ACTIVE_DRIVE_DIR is defined; optional Drive prompt is declined automatically!
        direct = self._click_code_cell_run_buttons(page, skip_drive_cell=False)
        if direct.get("ok"):
            return direct
        # Fallback: Runtime -> Run all menu item
        clicked = False
        if self._open_runtime_menu(page):
            time.sleep(0.5)
            clicked = self._click_first_visible(
                page,
                [
                    '[role="menuitem"]:has-text("Run all")',
                    '[role="menuitem"]:has-text("全部运行")',
                ],
                timeout_ms=3000,
            )
        if not clicked:
            try:
                page.mouse.click(400, 300)
                time.sleep(0.3)
                page.keyboard.press("Meta+F9")
                clicked = True
            except Exception:
                pass
        if not clicked:
            return {"ok": False, "error": "Could not trigger cell execution."}
        time.sleep(1.5)
        try:
            ra = page.get_by_role("button", name=re.compile(r"Run anyway|仍然运行", re.I)).first
            if ra.count() > 0 and ra.is_visible(timeout=2000):
                ra.click(timeout=2500)
                time.sleep(1.0)
        except Exception:
            pass
        return {"ok": True, "fallback": True}

    def _terminate_sessions_dialog(self, page, outbox: pathlib.Path | None = None) -> dict[str, Any]:
        page.keyboard.press("Escape")
        time.sleep(0.3)
        if not self._open_runtime_menu(page):
            return {"ok": False, "error": "Could not open Runtime menu."}
        time.sleep(0.5)
        ok = self._click_first_visible(
            page,
            [
                '[role="menuitem"]:has-text("Manage sessions")',
                '[role="menuitem"]:has-text("管理会话")',
            ],
            timeout_ms=3000,
        )
        if not ok:
            page.keyboard.press("Escape")
            return {"ok": False, "error": "Could not click Manage sessions."}
        time.sleep(4.0)
        terminated = 0
        for _ in range(5):
            clicked = False
            for sel in [
                'button[aria-label*="Terminate"]',
                'button[aria-label*="终止"]',
                'md-icon-button[aria-label*="Terminate"]',
                'mwc-icon-button[aria-label*="Terminate"]',
                '[role="dialog"] button:has-text("Terminate"):not(:has-text("other"))',
                '[role="dialog"] md-icon-button',
                'colab-session-manager button[aria-label*="Terminate"]',
                'colab-session-manager md-icon-button',
                'colab-session-manager mwc-icon-button',
            ]:
                try:
                    loc = page.locator(sel).first
                    if loc.count() > 0 and loc.is_visible(timeout=800) and not loc.is_disabled():
                        loc.click(timeout=2500)
                        clicked = True
                        terminated += 1
                        time.sleep(1.2)
                        # Confirm nested confirmation dialog if one appears
                        try:
                            yes = page.get_by_role("button", name=re.compile(r"^(Terminate|OK|Yes|确定|是)$", re.I)).first
                            if yes.count() > 0 and yes.is_visible(timeout=1200):
                                yes.click(timeout=2000)
                                time.sleep(1.5)
                        except Exception:
                            pass
                        break
                except Exception:
                    continue
            if not clicked:
                break
        if outbox is not None:
            shot = outbox / "colab-sessions.png"
            safe_screenshot(page, shot)
        # Close Active sessions modal
        try:
            close_btn = page.get_by_role("button", name=re.compile(r"^(Close|关闭)$", re.I)).first
            if close_btn.count() > 0 and close_btn.is_visible(timeout=1500):
                close_btn.click(timeout=2000)
            else:
                page.keyboard.press("Escape")
        except Exception:
            page.keyboard.press("Escape")
        time.sleep(1.0)
        return {"ok": True, "terminated": terminated}

    def action_test_second_gpu(self, outbox: pathlib.Path, gpu: str = "G4", keep_open: bool = False) -> dict[str, Any]:
        """Non-destructively test opening a 2nd concurrent GPU runtime in a new Colab tab
        without touching the primary notebook tab."""
        from playwright.sync_api import sync_playwright

        ensure_chrome_cdp(self.chrome_bin, self.profile_dir, self.cdp_port, self.colab_url)
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{self.cdp_port}")
            page = None
            try:
                ctx = browser.contexts[0] if browser.contexts else browser.new_context()
                page = ctx.new_page()
                page.on("dialog", lambda d: d.accept())
                page.goto("https://colab.research.google.com/#create=true", wait_until="domcontentloaded", timeout=45000)
                time.sleep(6.0)

                auth_err = self._check_auth_block(page)
                if auth_err:
                    return {"ok": False, "status": "need_human_auth", "error": auth_err}

                sel = self._select_preferred_gpu(page, [gpu], allow_fast_path=False)
                if not sel.get("ok"):
                    shot = outbox / "colab-second-test.png"
                    safe_screenshot(page, shot)
                    return {"ok": False, "status": "gpu_select_failed", "gpu_selection": sel, "shot": str(shot)}

                tun_logs: list[dict[str, Any]] = []
                def _on_resp2(r):
                    u = r.url or ""
                    if "/tun/m/" in u or "/assign" in u or r.status >= 400:
                        bs = ""
                        try:
                            bs = redact(r.text()[:200])
                        except Exception:
                            pass
                        tun_logs.append({"status": r.status, "url": redact(u)[:140], "body": bs})
                page.on("response", _on_resp2)

                # Click Connect button directly
                clicked_connect = False
                try:
                    cbtn = page.locator("colab-connect-button").first
                    if cbtn.count() > 0:
                        cbtn.click(timeout=3000)
                        clicked_connect = True
                except Exception:
                    pass
                if not clicked_connect:
                    clicked_connect = self._click_first_visible(
                        page,
                        ['button:has-text("Connect")', 'button:has-text("连接")'],
                        timeout_ms=3000,
                    )

                t0 = time.time()
                connected = False
                blocker = None
                st_now: dict[str, Any] = {}
                wait_limit = float(150.0)
                while time.time() - t0 < wait_limit:
                    time.sleep(5.0)
                    st_now = self._read_page_state(page)
                    ct = (st_now.get("connectText") or "").lower()
                    dlgs = " | ".join(d.get("txt", "") for d in st_now.get("dialogs", []))
                    dlgs_low = dlgs.lower()
                    if any(k in dlgs_low for k in ["too many", "terminate", "cannot currently connect", "usage limit", "unavailable", "active sessions"]):
                        blocker = dlgs[:360]
                        break
                    if ("ram" in ct and "disk" in ct) or (ct and "connect" not in ct and "more_horiz" not in ct):
                        connected = True
                        break

                shot = outbox / "colab-second-test.png"
                safe_screenshot(page, shot)

                # Disconnect & close the blank test tab unless keep_open=True
                if not keep_open:
                    if connected:
                        self._disconnect_runtime(page)
                        time.sleep(1.5)
                    try:
                        page.close()
                    except Exception:
                        pass

                return {
                    "ok": connected,
                    "status": "second_gpu_allowed" if connected else ("blocked_by_limit" if blocker else "connect_timeout"),
                    "gpu_requested": gpu,
                    "blocker": blocker,
                    "connectText": st_now.get("connectText"),
                    "dialogs": st_now.get("dialogs", []),
                    "tun_logs": tun_logs[-10:],
                    "elapsed_sec": round(time.time() - t0, 1),
                    "shot": str(shot),
                }
            finally:
                browser.close()

    def action_fix_cell2_cell5(self) -> dict[str, Any]:
        """Interrupt Cell 5, run Cell 2 (declining optional Drive prompt so ACTIVE_DRIVE_DIR=None),
        then restart Cell 5 without reloading the 124GB model in Cell 4!"""
        def _do(page):
            page.on("dialog", lambda d: d.accept())
            # 1. Interrupt Cell 5 (Runtime -> Interrupt execution)
            if self._open_runtime_menu(page):
                time.sleep(0.4)
                self._click_first_visible(
                    page,
                    ['[role="menuitem"]:has-text("Interrupt execution")', '[role="menuitem"]:has-text("中断执行")'],
                    timeout_ms=2500,
                )
            time.sleep(3.0)
            # 2. Click run button on Cell 2 (index 1 in div.cell.code)
            page.evaluate("""() => {
                const cells = Array.from(document.querySelectorAll('div.cell.code'));
                const c2 = cells[1];
                if (!c2) return;
                const rb = c2.querySelector('colab-run-button');
                const btn = rb && rb.shadowRoot && rb.shadowRoot.querySelector('button, [role="button"], #run-button');
                if (btn) btn.click(); else if (rb) rb.click();
            }""")
            # Wait up to 15s for Cell 2 Drive prompt and decline it
            for _ in range(8):
                time.sleep(2.0)
                if self._decline_optional_drive_prompt(page):
                    break
            time.sleep(2.0)
            # 3. Click run button on Cell 5 (last code cell, index 4)
            page.evaluate("""() => {
                const cells = Array.from(document.querySelectorAll('div.cell.code'));
                const c5 = cells[cells.length - 1];
                if (!c5) return;
                const rb = c5.querySelector('colab-run-button');
                const btn = rb && rb.shadowRoot && rb.shadowRoot.querySelector('button, [role="button"], #run-button');
                if (btn) btn.click(); else if (rb) rb.click();
            }""")
            # 4. Wait up to 45s for tunnel to register
            t0 = time.time()
            while time.time() - t0 < 45.0:
                time.sleep(3.0)
                h = probe_health(self.health_url)
                if h.get("reachable"):
                    return {"ok": True, "status": "fixed_online", "health": h, "elapsed_sec": round(time.time() - t0, 1)}
            return {"ok": False, "status": "fix_timeout", "colab": self._read_page_state(page)}

        return self._with_page(_do)

    def action_sessions(self, outbox: pathlib.Path, terminate_all: bool = False) -> dict[str, Any]:
        def _do(page):
            if terminate_all:
                res = self._terminate_sessions_dialog(page, outbox=outbox)
                return {"ok": res.get("ok", False), "status": "sessions_terminated", **res, "shot": str(outbox / "colab-sessions.png")}
            page.keyboard.press("Escape")
            time.sleep(0.3)
            if not self._open_runtime_menu(page):
                return {"ok": False, "error": "Could not open Runtime menu."}
            time.sleep(0.5)
            ok = self._click_first_visible(
                page,
                [
                    '[role="menuitem"]:has-text("Manage sessions")',
                    '[role="menuitem"]:has-text("管理会话")',
                ],
                timeout_ms=3000,
            )
            if not ok:
                page.keyboard.press("Escape")
                return {"ok": False, "error": "Could not click Manage sessions."}
            time.sleep(4.0)
            shot = outbox / "colab-sessions.png"
            safe_screenshot(page, shot)
            page.keyboard.press("Escape")
            return {"ok": True, "status": "sessions_checked", "shot": str(shot)}

        return self._with_page(_do)

    def action_screenshot(self, outbox: pathlib.Path) -> dict[str, Any]:
        def _do(page):
            shot = outbox / "colab-screen.png"
            safe_screenshot(page, shot)
            st = self._read_page_state(page)
            # Also collect deep text of any visible overlays/popups/side panels
            deep_text = page.evaluate(
                """() => {
                const out = [];
                function walk(root) {
                    for (const el of root.querySelectorAll('colab-resources-tab, colab-dialog, mwc-dialog, md-dialog, paper-dialog, colab-session-manager, [role="dialog"], [role="alertdialog"], [role="alert"]')) {
                        const t = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
                        if (t) out.push(el.tagName.toLowerCase() + ': ' + t.slice(0, 500));
                    }
                    for (const el of root.querySelectorAll('*')) {
                        if (el.shadowRoot) walk(el.shadowRoot);
                    }
                }
                walk(document);
                return out.slice(0, 12);
            }"""
            )
            return {
                "ok": True,
                "status": "screenshot_saved",
                "path": str(shot),
                "connectText": st.get("connectText"),
                "deep_text": [redact(x) for x in deep_text],
                "url": st.get("url"),
                "title": st.get("title"),
            }

        return self._with_page(_do)

    def action_resources(self, outbox: pathlib.Path | None = None) -> dict[str, Any]:
        def _do(page):
            auth_err = self._check_auth_block(page)
            if auth_err:
                return {"ok": False, "status": "need_human_auth", "error": auth_err}
            try:
                page.keyboard.press("Escape")
                time.sleep(0.3)
            except Exception:
                pass
            if not self._open_runtime_menu(page):
                return {"ok": False, "error": "Could not open Runtime menu."}
            time.sleep(0.5)
            ok = self._click_first_visible(
                page,
                [
                    '[role="menuitem"]:has-text("View resources")',
                    '[role="menuitem"]:has-text("查看资源")',
                ],
                timeout_ms=3000,
            )
            if not ok:
                page.keyboard.press("Escape")
                return {"ok": False, "error": "Could not click View resources."}
            time.sleep(2.5)
            if outbox is not None:
                shot = outbox / "colab-resources.png"
                safe_screenshot(page, shot)
            panel_text = page.evaluate(
                """() => {
                const body = (document.body && document.body.innerText) || '';
                const idx = Math.max(body.lastIndexOf('Resources'), body.lastIndexOf('资源'));
                return (idx >= 0 ? body.slice(idx, idx + 1200) : body.slice(-1200)).replace(/\\n{3,}/g, '\\n\\n');
            }"""
            )
            st = self._read_page_state(page)
            return {
                "ok": True,
                "status": "resources_read",
                "resources_text": redact(panel_text),
                "connectText": st.get("connectText"),
                "statusBar": st.get("statusBar"),
                "toasts": st.get("toasts"),
                "dialogs": st.get("dialogs"),
            }

        return self._with_page(_do)

    def action_status(self) -> dict[str, Any]:
        health = probe_health(self.health_url)

        def _do(page):
            auth_err = self._check_auth_block(page)
            if auth_err:
                return {"ok": False, "status": "need_human_auth", "error": auth_err, "health": health}
            st = self._read_page_state(page)
            for c in st.get("cells", []):
                c["out"] = redact(c.get("out", ""))
            tabs = []
            try:
                for pg in page.context.pages:
                    tabs.append({"url": redact(pg.url or ""), "title": pg.title() or ""})
            except Exception:
                pass
            return {
                "ok": True,
                "status": "online" if health.get("reachable") else "offline",
                "health": health,
                "colab": st,
                "open_tabs": tabs,
            }

        return self._with_page(_do)

    def action_stop(self) -> dict[str, Any]:
        def _do(page):
            auth_err = self._check_auth_block(page)
            if auth_err:
                return {"ok": False, "status": "need_human_auth", "error": auth_err}
            res = self._disconnect_runtime(page)
            time.sleep(3.0)
            health = probe_health(self.health_url)
            return {
                "ok": res.get("ok", False),
                "status": "stopped" if not health.get("reachable") else "still_reachable",
                "disconnect": res,
                "health": health,
            }

        return self._with_page(_do)

    def action_start(
        self,
        prefer_gpus: list[str] | None = None,
        min_vram_gb: float = 75.0,
        timeout_sec: int = 900,
        force_restart: bool = False,
    ) -> dict[str, Any]:
        prefer_gpus = sanitize_prefer_gpus(prefer_gpus, default=["G4", "H100", "A100"])

        # Fast-path (C1/N1 fix): retry health probe before touching Colab; treat 401 Bearer as healthy online
        if not force_restart:
            h = probe_health_with_retry(self.health_url, attempts=3, delay=2.0)
            if h.get("reachable"):
                vram = float((h.get("data") or {}).get("vram_total_gb", 0) or 0)
                if h.get("auth_required") or vram >= min_vram_gb:
                    return {
                        "ok": True,
                        "status": "already_online",
                        "health": h,
                    }

        def _do(page):
            page.on("dialog", lambda d: d.accept())
            tun_logs: list[dict[str, Any]] = []
            def _on_resp(r):
                u = r.url or ""
                if "/tun/m/" in u or "/assign" in u or r.status >= 400:
                    body_snip = ""
                    try:
                        if "/tun/m/" in u or r.status >= 400:
                            body_snip = redact(r.text()[:180])
                    except Exception:
                        pass
                    tun_logs.append({"status": r.status, "url": redact(u)[:140], "body": body_snip})
            page.on("response", _on_resp)
            auth_err = self._check_auth_block(page)
            if auth_err:
                return {"ok": False, "status": "need_human_auth", "error": auth_err}

            st_init = self._read_page_state(page)
            ct_init = (st_init.get("connectText") or "").lower()
            toasts_init = " ".join(st_init.get("toasts") or []).lower()
            # If already connected (and NOT force-restarting) and just waiting on Cell 2's optional Drive prompt, decline it and keep going!
            declined_initial = (not force_restart) and self._decline_optional_drive_prompt(page)
            if declined_initial:
                t0 = time.time()
                deadline = t0 + timeout_sec
                last_health: dict[str, Any] = {}
                while time.time() < deadline:
                    time.sleep(10.0)
                    self._decline_optional_drive_prompt(page)
                    auth_err = self._check_auth_block(page)
                    if auth_err:
                        return {"ok": False, "status": "need_human_auth", "error": auth_err, "elapsed_sec": round(time.time() - t0, 1)}
                    last_health = probe_health(self.health_url)
                    if last_health.get("reachable"):
                        return {"ok": True, "status": "online", "resumed_after_drive_decline": True, "health": last_health, "elapsed_sec": round(time.time() - t0, 1)}
                return {"ok": False, "status": "timeout", "resumed_after_drive_decline": True, "last_health": last_health, "colab": self._read_page_state(page)}

            if force_restart or "connecting" in ct_init or "show diff" in toasts_init:
                self._terminate_sessions_dialog(page)
                self._disconnect_runtime(page)
                time.sleep(1.5)
                page.reload(wait_until="domcontentloaded", timeout=45000)
                time.sleep(6.0)
                auth_err = self._check_auth_block(page)
                if auth_err:
                    return {"ok": False, "status": "need_human_auth", "error": auth_err}

            attempts = []
            for idx_gpu, gpu in enumerate(prefer_gpus):
                if idx_gpu > 0:
                    # Reset stuck connection before trying fallback GPU
                    self._disconnect_runtime(page)
                    time.sleep(1.5)
                    page.reload(wait_until="domcontentloaded", timeout=45000)
                    time.sleep(5.0)

                sel = self._select_preferred_gpu(page, [gpu], allow_fast_path=(idx_gpu == 0 and not force_restart))
                if not sel.get("ok"):
                    attempts.append({"gpu": gpu, "stage": "select", "detail": sel})
                    continue

                # Step 1: Connect ONLY (click colab-connect-button if not already connected)
                # IMPORTANT: Do NOT click cell run buttons twice — clicking a running cell's play button sends KeyboardInterrupt!
                already_connected = False
                try:
                    st_pre = self._read_page_state(page)
                    ct_pre = (st_pre.get("connectText") or "").lower()
                    if ("done" in ct_pre) or ("ram" in ct_pre and "disk" in ct_pre):
                        already_connected = True
                    elif "connect" in ct_pre and "connecting" not in ct_pre:
                        cbtn = page.locator("colab-connect-button").first
                        if cbtn.count() > 0:
                            cbtn.click(timeout=3000)
                            time.sleep(2.0)
                except Exception:
                    pass

                # Phase 1: Wait up to 130s for Colab runtime to actually connect (not stuck on "Connecting")
                t0 = time.time()
                connected = already_connected
                phase1_blocker = None
                while not connected and (time.time() - t0 < 130.0):
                    time.sleep(6.0)
                    auth_err = self._check_auth_block(page)
                    if auth_err:
                        return {
                            "ok": False,
                            "status": "need_human_auth",
                            "error": auth_err,
                            "elapsed_sec": round(time.time() - t0, 1),
                        }
                    st_now = self._read_page_state(page)
                    ct_now = (st_now.get("connectText") or "").lower()
                    dlgs = " | ".join(d.get("txt", "") for d in st_now.get("dialogs", []))
                    dlgs_low = dlgs.lower()
                    if any(k in dlgs_low for k in ["cannot currently connect", "usage limit", "unavailable", "no backend", "out of", "compute units"]):
                        phase1_blocker = f"Colab dialog: {dlgs[:280]}"
                        break
                    if self._decline_optional_drive_prompt(page):
                        connected = True
                        break
                    if any(k in dlgs_low for k in ["grant access", "secret"]):
                        return {
                            "ok": False,
                            "status": "need_human_dialog",
                            "error": f"Colab permission dialog requires click: {dlgs[:320]}",
                            "gpu_selection": sel,
                            "colab": st_now,
                        }
                    if ("done" in ct_now) or ("ram" in ct_now and "disk" in ct_now) or (ct_now and "connect" not in ct_now and "more_horiz" not in ct_now):
                        connected = True
                        break

                if not connected:
                    attempts.append({
                        "gpu": gpu,
                        "stage": "connect_wait",
                        "error": phase1_blocker or f"Stuck connecting after 130s (connectText={st_now.get('connectText')})",
                        "dialogs": st_now.get("dialogs", []),
                        "tun_logs": tun_logs[-8:],
                    })
                    continue

                # Step 2: Runtime is connected! Verify Colab did NOT silently downgrade to T4/L4/40GB-A100 before downloading 124GB!
                try:
                    badge_conn = self._read_status_badge(page)
                    badge_up = badge_conn.upper()
                    toasts_conn = " ".join((self._read_page_state(page).get("toasts") or [])).lower()
                    weak_a100_std = ("A100" in badge_up) and ("HIGH RAM" not in badge_up) and ("G4" not in badge_up) and ("H100" not in badge_up)
                    if any(k in badge_up for k in ["T4", "L4"]) or weak_a100_std or "connected to a t4" in toasts_conn or "connected to a l4" in toasts_conn:
                        self._disconnect_runtime(page)
                        attempts.append({
                            "gpu": gpu,
                            "stage": "gpu_downgraded",
                            "error": f"Colab downgraded to weak GPU ({badge_conn}); disconnected immediately before downloading weights.",
                        })
                        continue
                except Exception:
                    pass

                # Trigger Cells 1-5 EXACTLY ONCE.
                run = self._trigger_run_all(page)
                if not run.get("ok"):
                    attempts.append({"gpu": gpu, "stage": "run_all", "detail": run})
                    continue

                # Phase 2: Connected! Poll health until online or timeout
                deadline = t0 + timeout_sec
                last_health: dict[str, Any] = {}
                while time.time() < deadline:
                    time.sleep(10.0)
                    auth_err = self._check_auth_block(page)
                    if auth_err:
                        return {
                            "ok": False,
                            "status": "need_human_auth",
                            "error": auth_err,
                            "elapsed_sec": round(time.time() - t0, 1),
                        }
                    last_health = probe_health(self.health_url)
                    if last_health.get("reachable"):
                        data = last_health.get("data") or {}
                        vram = float(data.get("vram_total_gb", 0) or 0)
                        if vram == 0 and last_health.get("auth_required"):
                            try:
                                st_now = self._read_page_state(page)
                                for fr in st_now.get("frame_outputs", []):
                                    m_vram = re.search(r"VRAM\s*:\s*([0-9]+(?:\.[0-9]+)?)\s*GB", fr.get("out", ""), re.I)
                                    if m_vram:
                                        vram = float(m_vram.group(1))
                                        break
                            except Exception:
                                pass
                        if vram > 0 and vram < min_vram_gb:
                            disc = self._disconnect_runtime(page)
                            return {
                                "ok": False,
                                "status": "wrong_gpu_disconnected",
                                "error": f"Allocated GPU VRAM {vram} GB < min_vram_gb {min_vram_gb} GB; disconnected.",
                                "health": last_health,
                                "disconnect": disc,
                                "elapsed_sec": round(time.time() - t0, 1),
                            }
                        return {
                            "ok": True,
                            "status": "online",
                            "gpu_selection": sel,
                            "health": last_health,
                            "detected_vram_gb": vram or None,
                            "elapsed_sec": round(time.time() - t0, 1),
                        }
                    # Decline optional Drive prompt if it pops up; NEVER re-click colab-run-button (toggles to Interrupt!)
                    try:
                        if self._decline_optional_drive_prompt(page):
                            continue
                        st_mid = self._read_page_state(page)
                        dlgs_mid = " | ".join(d.get("txt", "") for d in st_mid.get("dialogs", []))
                        if any(k in dlgs_mid.lower() for k in ["grant access", "secret"]):
                            return {
                                "ok": False,
                                "status": "need_human_dialog",
                                "error": f"Colab permission dialog requires click: {dlgs_mid[:320]}",
                                "gpu_selection": sel,
                                "elapsed_sec": round(time.time() - t0, 1),
                                "colab": st_mid,
                            }
                    except Exception:
                        pass

                st = self._read_page_state(page)
                return {
                    "ok": False,
                    "status": "timeout",
                    "error": f"Timed out after {timeout_sec}s waiting for {self.health_url}",
                    "gpu_selection": sel,
                    "last_health": last_health,
                    "colab": st,
                }

            return {
                "ok": False,
                "status": "all_gpus_failed",
                "error": f"Failed to connect any of {prefer_gpus}",
                "attempts": attempts,
            }

        return self._with_page(_do)

    def action_repair(
        self,
        prefer_gpus: list[str] | None = None,
        min_vram_gb: float = 75.0,
        timeout_sec: int = 900,
    ) -> dict[str, Any]:
        prefer_gpus = sanitize_prefer_gpus(prefer_gpus, default=["G4", "H100", "A100"])
        # N6 fix: retry health probe 3 times so a single transient blip never triggers force_restart
        h = probe_health_with_retry(self.health_url, attempts=3, delay=2.0)
        if h.get("reachable"):
            vram = float((h.get("data") or {}).get("vram_total_gb", 0) or 0)
            if h.get("auth_required") or vram >= min_vram_gb:
                return {"ok": True, "status": "already_healthy", "health": h}
        # Smart repair:
        # 1. If status inspection fails, NEVER blindly fall through to force_restart=True (N6).
        # 2. If a weight download / model load (or any cell) is ALREADY running without errors, NEVER kill it — just wait for /health!
        # 3. Isolate the wait loop outside the try/except so an exception NEVER falls through to force_restart=True!
        is_actively_loading = False
        try:
            st_rep = self.action_status()
            if not st_rep.get("ok"):
                return {
                    "ok": False,
                    "status": st_rep.get("status") or "status_check_failed",
                    "error": st_rep.get("error") or "Unable to inspect Colab state safely before repair.",
                    "detail": st_rep,
                }
            colab_rep = st_rep.get("colab") or {}
            ct_rep = (colab_rep.get("connectText") or "").lower()
            sb_rep = (colab_rep.get("statusBar") or "").lower()
            frames_txt = "\n".join(fr.get("out", "") for fr in (colab_rep.get("frame_outputs") or []))
            no_errors = ("Traceback" not in frames_txt) and ("KeyboardInterrupt" not in frames_txt)
            is_connected_rep = ("done" in ct_rep) or ("ram" in ct_rep and "disk" in ct_rep) or ("more_horiz" in ct_rep and "connecting" not in ct_rep)
            any_running_rep = any(bool(c.get("running")) for c in (colab_rep.get("cells") or [])) or ("executing (" in sb_rep)
            if (
                is_connected_rep
                and no_errors
                and (
                    any_running_rep
                    or any(k in frames_txt for k in ["Downloading", "Reconstructing", "Fetching", "Loading checkpoint", "Loading MiniMaxAI"])
                    or bool(getattr(self, "_bg_cells_triggered", False))
                )
            ):
                is_actively_loading = True
        except Exception as e:
            return {
                "ok": False,
                "status": "status_check_failed",
                "error": f"Refusing force_restart because status inspection raised: {e!r}",
            }
        if is_actively_loading:
            # Download/load already in progress — just poll /health without touching or restarting Colab!
            t0 = time.time()
            deadline = t0 + timeout_sec
            last_h: dict[str, Any] = {}
            while time.time() < deadline:
                time.sleep(10.0)
                try:
                    self.bg_watch_offline_colab({"enabled": False}, decline_drive_only=True)
                except Exception:
                    pass
                last_h = probe_health(self.health_url)
                if last_h.get("reachable"):
                    return {
                        "ok": True,
                        "status": "online",
                        "waited_for_active_download": True,
                        "health": last_h,
                        "elapsed_sec": round(time.time() - t0, 1),
                    }
            return {"ok": False, "status": "timeout", "waited_for_active_download": True, "last_health": last_h}
        return self.action_start(
            prefer_gpus=prefer_gpus,
            min_vram_gb=min_vram_gb,
            timeout_sec=timeout_sec,
            force_restart=True,
        )


def process_request(ctrl: ColabController, req_file: pathlib.Path, outbox: pathlib.Path, done_dir: pathlib.Path) -> None:
    req_id = req_file.stem
    started = utc_now()
    try:
        payload = json.loads(req_file.read_text(encoding="utf-8"))
    except Exception as e:
        atomic_write_json(
            outbox / f"{req_id}.result.json",
            {
                "id": req_id,
                "ok": False,
                "status": "invalid_json",
                "error": repr(e),
                "started_at": started,
                "finished_at": utc_now(),
            },
        )
        shutil.move(str(req_file), str(done_dir / req_file.name))
        return

    action = str(payload.get("action", "")).strip().lower()
    print(f"[{utc_now()}] Processing {req_file.name}: action={action}", flush=True)

    # Mark in-progress immediately so sender knows it was picked up
    atomic_write_json(
        outbox / f"{req_id}.status.json",
        {"id": req_id, "action": action, "state": "running", "started_at": started},
    )

    try:
        if action == "status":
            res = ctrl.action_status()
        elif action == "resources":
            res = ctrl.action_resources(outbox)
        elif action == "screenshot":
            res = ctrl.action_screenshot(outbox)
        elif action == "sessions":
            res = ctrl.action_sessions(outbox, terminate_all=bool(payload.get("terminate_all", False)))
        elif action == "test_second_gpu":
            res = ctrl.action_test_second_gpu(outbox, gpu=str(payload.get("gpu", "G4")), keep_open=bool(payload.get("keep_open", False)))
        elif action == "fix_cell2_cell5":
            res = ctrl.action_fix_cell2_cell5()
        elif action == "watchdog_set":
            # N2 single-writer pattern: watcher owns state/watchdog.json, avoiding sticky-bit EPERM across SSH/watcher users
            wd_file = resolve_watchdog_file(outbox.parent)
            existing: dict[str, Any] = {}
            if wd_file.exists():
                try:
                    loaded = json.loads(wd_file.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        existing = loaded
                except Exception:
                    existing = {}
            wd_new: dict[str, Any] = {
                "enabled": bool(payload.get("enabled", existing.get("enabled", True))),
                "prefer_gpus": (
                    sanitize_prefer_gpus(payload.get("prefer_gpus"), default=["G4", "H100", "A100"])
                    if "prefer_gpus" in payload and payload.get("prefer_gpus") is not None
                    else sanitize_prefer_gpus(existing.get("prefer_gpus"), default=["G4", "H100", "A100"])
                ),
                "min_vram_gb": (
                    float(payload["min_vram_gb"])
                    if "min_vram_gb" in payload and payload.get("min_vram_gb") is not None
                    else float(existing.get("min_vram_gb", 75.0))
                ),
                "retry_interval_sec": (
                    int(payload["retry_interval_sec"])
                    if "retry_interval_sec" in payload and payload.get("retry_interval_sec") is not None
                    else int(existing.get("retry_interval_sec", 600))
                ),
            }
            atomic_write_json(wd_file, wd_new, mode=0o640)
            res = {"ok": True, "status": "watchdog_updated", "path": str(wd_file), "watchdog": wd_new}
        elif action == "stop":
            # Pause 24/7 watchdog automatically on explicit stop unless pause_watchdog=False (N5: weak-GPU auto-kick keeps watchdog alive)
            pause_wd = bool(payload.get("pause_watchdog", True))
            wd_pause_err: str | None = None
            if pause_wd:
                wd_file = resolve_watchdog_file(outbox.parent)
                try:
                    wd = json.loads(wd_file.read_text(encoding="utf-8")) if wd_file.exists() else {}
                    wd["enabled"] = False
                    atomic_write_json(wd_file, wd, mode=0o640)
                except Exception as e:
                    wd_pause_err = repr(e)
                    print(f"[{utc_now()}] Error pausing watchdog at {wd_file}: {wd_pause_err}", flush=True)
                    append_wd_log(outbox, f"stop_watchdog_pause_failed={wd_pause_err}")
            res = ctrl.action_stop()
            res["watchdog_paused"] = (wd_pause_err is None) if pause_wd else False
            if wd_pause_err is not None:
                res["ok"] = False
                res["watchdog_pause_error"] = wd_pause_err
        elif action == "start":
            res = ctrl.action_start(
                prefer_gpus=sanitize_prefer_gpus(payload.get("prefer_gpus"), default=["G4", "H100", "A100"]),
                min_vram_gb=float(payload.get("min_vram_gb", 75.0)),
                timeout_sec=int(payload.get("timeout_sec", 900)),
                force_restart=bool(payload.get("force_restart", False)),
            )
        elif action == "repair":
            res = ctrl.action_repair(
                prefer_gpus=sanitize_prefer_gpus(payload.get("prefer_gpus"), default=["G4", "H100", "A100"]),
                min_vram_gb=float(payload.get("min_vram_gb", 75.0)),
                timeout_sec=int(payload.get("timeout_sec", 900)),
            )
        else:
            res = {"ok": False, "status": "unknown_action", "error": f"Unknown action: {action}"}
    except Exception as e:
        res = {
            "ok": False,
            "status": "exception",
            "error": repr(e),
            "traceback": redact(traceback.format_exc())[-1500:],
        }

    result_doc = {
        "id": req_id,
        "action": action,
        "started_at": started,
        "finished_at": utc_now(),
        **res,
    }
    atomic_write_json(outbox / f"{req_id}.result.json", result_doc)
    done_dir.mkdir(parents=True, exist_ok=True)
    try:
        shutil.move(str(req_file), str(done_dir / req_file.name))
    except OSError as e:
        print(f"[{utc_now()}] Warn: could not move {req_file.name} to done/: {e}", flush=True)
    print(f"[{utc_now()}] Done {req_file.name}: ok={result_doc.get('ok')} status={result_doc.get('status')}", flush=True)


def main() -> int:
    ap = argparse.ArgumentParser(description="MiniMax-H3 Colab Directory Watcher")
    ap.add_argument("--ctl-dir", default="/Users/Shared/h3-colab-ctl", help="Shared control directory")
    ap.add_argument("--colab-url", default=DEFAULT_COLAB_URL, help="Colab notebook URL")
    ap.add_argument("--health-url", default=DEFAULT_HEALTH_URL, help="Fixed tunnel health URL")
    ap.add_argument("--chrome-bin", default="", help="Path to Google Chrome binary")
    ap.add_argument("--profile-dir", default=os.path.expanduser("~/.h3-colab-chrome-profile"), help="Dedicated Chrome profile dir")
    ap.add_argument("--cdp-port", type=int, default=9222, help="Localhost CDP port")
    ap.add_argument("--poll-sec", type=float, default=2.0, help="Directory poll interval in seconds")
    ap.add_argument("--heartbeat-sec", type=float, default=30.0, help="Heartbeat interval in seconds")
    ap.add_argument("--offline-threshold", type=int, default=3, help="Consecutive offline health checks before watchdog triggers mutating actions (C2 protection)")
    ap.add_argument("--init-login", action="store_true", help="Launch dedicated Chrome window for one-time Google sign-in and exit")
    args = ap.parse_args()

    chrome_bin = args.chrome_bin or find_chrome()
    profile_dir = pathlib.Path(os.path.expanduser(args.profile_dir))

    ctl_dir = pathlib.Path(os.path.expanduser(args.ctl_dir))
    cfg_override = ctl_dir / "config.json"
    colab_url = args.colab_url
    health_url = args.health_url
    cdp_port = args.cdp_port
    if cfg_override.exists():
        try:
            ov = json.loads(cfg_override.read_text(encoding="utf-8"))
            colab_url = ov.get("colab_url") or colab_url
            health_url = ov.get("health_url") or health_url
            if ov.get("cdp_port"):
                cdp_port = int(ov["cdp_port"])
        except Exception as e:
            print(f"[{utc_now()}] Error: failed to parse {cfg_override}: {e}", file=sys.stderr, flush=True)
            return 2

    # M9: Refuse to silently idle on placeholder URLs
    if "YOUR_COLAB_NOTEBOOK_ID" in colab_url or "h3.example.com" in health_url:
        print(
            f"[{utc_now()}] Error: placeholder colab_url/health_url detected.\n"
            f"  Please configure {cfg_override} (see ctl/config.example.json) or pass --colab-url and --health-url.",
            file=sys.stderr,
            flush=True,
        )
        return 2

    if args.init_login:
        print(f"Launching dedicated Chrome profile at {profile_dir} -> {colab_url}")
        ensure_chrome_cdp(chrome_bin, profile_dir, cdp_port, colab_url)
        print("Sign into your Google account in that Chrome window, verify Colab opens, then return to Terminal.")
        return 0

    inbox = ctl_dir / "inbox"
    outbox = ctl_dir / "outbox"
    done_dir = ctl_dir / "done"
    state_dir = ctl_dir / "state"
    for d in (inbox, outbox, done_dir):
        d.mkdir(parents=True, exist_ok=True)
    # N3 fix: gracefully handle legacy root-owned ctl_dir when creating state/
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        print(f"[{utc_now()}] Warn: could not create {state_dir} ({e}); falling back to legacy watchdog.json path.", flush=True)

    ctrl = ColabController(
        colab_url=colab_url,
        health_url=health_url,
        chrome_bin=chrome_bin,
        profile_dir=profile_dir,
        cdp_port=cdp_port,
    )

    print(f"[{utc_now()}] h3_colab_watcher started", flush=True)
    print(f"  ctl_dir    : {ctl_dir}", flush=True)
    print(f"  colab_url  : {colab_url}", flush=True)
    print(f"  health_url : {health_url}", flush=True)
    print(f"  cdp_port   : 127.0.0.1:{cdp_port}", flush=True)

    script_path = pathlib.Path(__file__).resolve()
    script_mtime = script_path.stat().st_mtime if script_path.exists() else 0.0
    last_hb = 0.0
    consecutive_offline = 0
    offline_threshold = max(1, int(args.offline_threshold))
    while True:
        # Auto-reload cleanly if script on disk is updated
        try:
            if script_path.exists() and script_path.stat().st_mtime != script_mtime:
                print(f"[{utc_now()}] Script updated on disk, reloading...", flush=True)
                os.execv(sys.executable, [sys.executable, *sys.argv])
        except OSError:
            pass
        now = time.time()
        if now - last_hb >= args.heartbeat_sec:
            wd_file = resolve_watchdog_file(ctl_dir)
            wd_cfg = {"enabled": True, "prefer_gpus": ["G4", "H100", "A100"], "min_vram_gb": 75.0, "retry_interval_sec": 600}
            if wd_file.exists():
                try:
                    wd_cfg.update(json.loads(wd_file.read_text(encoding="utf-8")))
                except Exception as e:
                    print(f"[{utc_now()}] Warn: failed to parse {wd_file}: {e}", flush=True)
            wd_cfg["prefer_gpus"] = sanitize_prefer_gpus(wd_cfg.get("prefer_gpus"), default=["G4", "H100", "A100"])
            h = probe_health(health_url, timeout=5.0)
            cdp_ok = port_open("127.0.0.1", cdp_port)
            bg_info: dict[str, Any] = {"drive_declined": False, "bg_action": None, "badge": None}
            if (not h.get("reachable")) and cdp_ok:
                consecutive_offline += 1
                # C2 fix: require N consecutive offline probes before triggering mutating watchdog actions
                # (unless cells were already triggered in this session and we are watching an active boot/download)
                if consecutive_offline >= offline_threshold or bool(getattr(ctrl, "_bg_cells_triggered", False)):
                    bg_info = ctrl.bg_watch_offline_colab(wd_cfg)
                    if bg_info.get("drive_declined"):
                        print(f"[{utc_now()}] Background watchdog declined optional Cell 2 Drive prompt", flush=True)
                        append_wd_log(outbox, "drive_declined=True")
                    if bg_info.get("bg_action") and not str(bg_info["bg_action"]).startswith("allocating("):
                        print(f"[{utc_now()}] Background watchdog action: {bg_info['bg_action']}", flush=True)
                        append_wd_log(outbox, f"action={bg_info['bg_action']} badge={bg_info.get('badge')!r}")
                else:
                    bg_info["bg_action"] = f"offline_debounce({consecutive_offline}/{offline_threshold})"
            else:
                consecutive_offline = 0
                ctrl._bg_cells_triggered = False
                if h.get("reachable") and cdp_ok and wd_cfg.get("enabled", True):
                    rej = ctrl.bg_verify_online_gpu(wd_cfg)
                    if rej:
                        bg_info["bg_action"] = rej
                        print(f"[{utc_now()}] Online GPU guard triggered: {rej}", flush=True)
                        append_wd_log(outbox, f"online_guard={rej}")
            atomic_write_json(
                outbox / "heartbeat.json",
                {
                    "ts": utc_now(),
                    "pid": os.getpid(),
                    "cdp_open": cdp_ok,
                    "health_reachable": h.get("reachable", False),
                    "consecutive_offline": consecutive_offline,
                    "watchdog_enabled": bool(wd_cfg.get("enabled", True)),
                    "bg_drive_declined": bg_info.get("drive_declined", False),
                    "bg_action": bg_info.get("bg_action"),
                    "badge": bg_info.get("badge"),
                    "gpu": (h.get("data") or {}).get("gpu") if h.get("reachable") else None,
                    "vram_total_gb": (h.get("data") or {}).get("vram_total_gb") if h.get("reachable") else None,
                    "queued_jobs": (h.get("data") or {}).get("queued_jobs") if h.get("reachable") else None,
                },
            )
            last_hb = now

        # Process inbox requests in sorted chronological order, ignoring symlinks, hidden/tmp, or already-answered files (H5 fix)
        req_files = sorted(
            p for p in inbox.glob("*.json")
            if (not p.is_symlink()) and (not p.name.startswith(".")) and (not (outbox / f"{p.stem}.result.json").exists())
        )
        for rf in req_files:
            process_request(ctrl, rf, outbox, done_dir)
            last_hb = 0.0  # Refresh heartbeat immediately after handling a command

        time.sleep(args.poll_sec)


if __name__ == "__main__":
    raise SystemExit(main())
