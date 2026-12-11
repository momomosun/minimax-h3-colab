#!/usr/bin/env python3
"""Client CLI for calling a remote MiniMax-H3 server running on Google Colab.

Zero external dependencies (Python 3 standard library only), designed so Claude Code
or terminal workflows can generate synchronized video+audio directly on Colab GPUs.
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Optional

CONFIG_PATH = Path.home() / ".config" / "minimax-h3-colab.json"


def snap_multiple(value: int, step: int, minimum: int) -> int:
    snapped = max(minimum, int(round(value / step)) * step)
    return snapped


def snap_h3_frames(frames: int) -> int:
    """MiniMax-H3 video VAE snaps frame counts to 17*n + 5 (22, 39, 56, 73, 90, 107, 124...)."""
    if frames <= 22:
        return 22
    n = max(1, int(round((frames - 5) / 17)))
    return 17 * n + 5


def snap_h3_frames_ref2va(frames: int) -> int:
    """For ref2va: snap to 17*n + 5 within 5-15s (125-345 frames at 24fps -> valid range 141..345)."""
    clamped = max(125, min(345, frames))
    n = int(round((clamped - 5) / 17))
    n = max(8, min(20, n))  # 17*8+5 = 141 (>=125), 17*20+5 = 345 (<=345)
    return 17 * n + 5


def load_config(url_override: Optional[str] = None, token_override: Optional[str] = None) -> tuple[str, str]:
    url = url_override or os.environ.get("H3_COLAB_URL", "")
    token = token_override or os.environ.get("H3_COLAB_TOKEN", "")
    if (not url or not token) and CONFIG_PATH.exists():
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            url = url or data.get("url", "")
            token = token or data.get("token", "")
        except Exception as exc:
            sys.exit(f"Failed to read config {CONFIG_PATH}: {exc}")
    url = url.strip().rstrip("/")
    token = token.strip()
    if not url:
        sys.exit(
            "Colab server URL is not configured.\n"
            "Run: python3 h3_colab.py configure --url https://xxxx.trycloudflare.com --token <TOKEN>"
        )
    return url, token


def save_config(url: str, token: str) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {"url": url.strip().rstrip("/"), "token": token.strip()}
    CONFIG_PATH.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.chmod(CONFIG_PATH, stat.S_IRUSR | stat.S_IWUSR)
    print(f"Saved Colab config to {CONFIG_PATH}")


def _headers(token: str, extra: Optional[dict[str, str]] = None) -> dict[str, str]:
    headers = {"User-Agent": "minimax-h3-colab-cli/1.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if extra:
        headers.update(extra)
    return headers


def http_json_raw(
    method: str,
    url: str,
    token: str,
    body: Optional[bytes] = None,
    content_type: Optional[str] = None,
    timeout: int = 60,
) -> dict[str, Any]:
    extra = {}
    if content_type:
        extra["Content-Type"] = content_type
    req = urllib.request.Request(url, data=body, headers=_headers(token, extra), method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw else {}


def http_json(
    method: str,
    url: str,
    token: str,
    body: Optional[bytes] = None,
    content_type: Optional[str] = None,
    timeout: int = 60,
) -> dict[str, Any]:
    try:
        return http_json_raw(method, url, token, body=body, content_type=content_type, timeout=timeout)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        sys.exit(f"HTTP {exc.code} from {url}:\n{detail}")
    except urllib.error.URLError as exc:
        sys.exit(f"Connection failed ({url}): {exc.reason}")
    except (TimeoutError, OSError) as exc:
        sys.exit(f"Request error ({url}): {exc}")


def encode_multipart(fields: dict[str, Any], files: list[tuple[str, Path]]) -> tuple[bytes, str]:
    boundary = f"----H3ColabBoundary{uuid.uuid4().hex}"
    chunks: list[bytes] = []

    for key, val in fields.items():
        if val is None:
            continue
        chunks.append(f"--{boundary}\r\n".encode("utf-8"))
        chunks.append(f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode("utf-8"))
        chunks.append(f"{val}\r\n".encode("utf-8"))

    for field_name, path in files:
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        data = path.read_bytes()
        chunks.append(f"--{boundary}\r\n".encode("utf-8"))
        chunks.append(
            f'Content-Disposition: form-data; name="{field_name}"; filename="{path.name}"\r\n'.encode("utf-8")
        )
        chunks.append(f"Content-Type: {mime}\r\n\r\n".encode("utf-8"))
        chunks.append(data)
        chunks.append(b"\r\n")

    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def download_file(url: str, token: str, dest: Path, timeout: int = 300) -> int:
    req = urllib.request.Request(url, headers=_headers(token), method="GET")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    total = 0
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp, tmp.open("wb") as out:
            while True:
                buf = resp.read(1024 * 256)
                if not buf:
                    break
                out.write(buf)
                total += len(buf)
        tmp.replace(dest)
        return total
    except urllib.error.HTTPError as exc:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        if exc.code == 410:
            sys.exit(f"Output file is no longer available on Colab (HTTP 410 Gone): {detail}")
        sys.exit(f"HTTP {exc.code} downloading from {url}:\n{detail}")
    except Exception:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise


def cmd_configure(args: argparse.Namespace) -> None:
    save_config(args.url, args.token)
    if not args.no_check:
        url, token = load_config(args.url, args.token)
        info = http_json("GET", f"{url}/health", token, timeout=20)
        print("Health check OK:")
        print(json.dumps(info, indent=2, ensure_ascii=False))


def cmd_health(args: argparse.Namespace) -> None:
    url, token = load_config(args.url, args.token)
    info = http_json("GET", f"{url}/health", token, timeout=20)
    print(json.dumps(info, indent=2, ensure_ascii=False))


def cmd_shutdown(args: argparse.Namespace) -> None:
    url, token = load_config(args.url, args.token)
    info = http_json("POST", f"{url}/shutdown", token, body=b"", timeout=20)
    print(json.dumps(info, indent=2, ensure_ascii=False))


def cmd_generate(args: argparse.Namespace) -> None:
    url, token = load_config(args.url, args.token)

    ref_image_args: list[str] = args.ref_images or []
    ref_audio_args: list[str] = args.ref_audios or []
    is_ref_mode = bool(ref_image_args or ref_audio_args)

    if len(ref_image_args) > 9:
        sys.exit(f"Too many --ref-image files ({len(ref_image_args)}); maximum is 9.")
    if len(ref_audio_args) > 3:
        sys.exit(f"Too many --ref-audio files ({len(ref_audio_args)}); maximum is 3.")
    if ref_audio_args and not ref_image_args:
        sys.exit("When using --ref-audio, at least one --ref-image is required.")

    width = snap_multiple(args.width, 32, 256)
    height = snap_multiple(args.height, 32, 256)
    frames = snap_h3_frames_ref2va(args.frames) if is_ref_mode else snap_h3_frames(args.frames)
    if width != args.width or height != args.height:
        print(f"[note] Adjusted resolution to multiples of 32: {args.width}x{args.height} -> {width}x{height}")
    if frames != args.frames:
        constraint = "17n+5 within 125-345 (ref2va 5-15s)" if is_ref_mode else "17n+5"
        print(f"[note] Adjusted num_frames to {constraint}: {args.frames} -> {frames}")

    files: list[tuple[str, Path]] = []
    if args.image:
        p = Path(args.image).expanduser().resolve()
        if not p.is_file():
            sys.exit(f"First-frame image not found: {p}")
        files.append(("image", p))
    if args.last_image:
        p = Path(args.last_image).expanduser().resolve()
        if not p.is_file():
            sys.exit(f"Last-frame image not found: {p}")
        files.append(("last_image", p))
    for img_arg in ref_image_args:
        p = Path(img_arg).expanduser().resolve()
        if not p.is_file():
            sys.exit(f"Reference image not found: {p}")
        files.append(("ref_images", p))
    for aud_arg in ref_audio_args:
        p = Path(aud_arg).expanduser().resolve()
        if not p.is_file():
            sys.exit(f"Reference audio not found: {p}")
        files.append(("ref_audios", p))

    fields: dict[str, Any] = {
        "prompt": args.prompt,
        "width": width,
        "height": height,
        "num_frames": frames,
        "num_inference_steps": args.steps,
        "fps": args.fps,
    }
    if args.seed is not None:
        fields["seed"] = args.seed

    body, content_type = encode_multipart(fields, files)
    ref_summary = (
        f", ref_images={len(ref_image_args)}, ref_audios={len(ref_audio_args)}" if is_ref_mode else ""
    )
    print(f"Submitting job to {url}/generate ({width}x{height}, {frames} frames, {args.steps} steps{ref_summary})...")
    job = http_json("POST", f"{url}/generate", token, body=body, content_type=content_type, timeout=120)
    job_id = job.get("job_id")
    if not job_id:
        sys.exit(f"Unexpected response from /generate: {job}")
    eff_frames = job.get("effective_num_frames")
    if isinstance(eff_frames, int) and eff_frames != frames:
        print(f"[note] Server adjusted num_frames for active workflow: {frames} -> {eff_frames}")
    print(f"Job queued: {job_id}")
    wait_and_download_job(url, token, job_id, Path(args.out).expanduser().resolve(), args.poll_interval, args.timeout)


def wait_and_download_job(
    url: str,
    token: str,
    job_id: str,
    out_path: Path,
    poll_interval: float = 3.0,
    timeout: int = 1800,
) -> None:
    t0 = time.monotonic()
    last_status = None
    consecutive_errors = 0
    max_poll_errors = 10
    q_job_id = urllib.parse.quote(job_id, safe="")
    while True:
        elapsed = int(time.monotonic() - t0)
        try:
            status_obj = http_json_raw("GET", f"{url}/jobs/{q_job_id}", token, timeout=30)
            consecutive_errors = 0
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:240]
            if exc.code in (502, 503, 504, 520, 521, 522, 524, 530) and consecutive_errors < max_poll_errors:
                consecutive_errors += 1
                backoff = min(30.0, poll_interval * (1.5 ** consecutive_errors))
                print(
                    f"[{elapsed:4d}s] transient HTTP {exc.code} ({consecutive_errors}/{max_poll_errors}), retrying in {backoff:.1f}s...",
                    flush=True,
                )
                time.sleep(backoff)
                continue
            sys.exit(
                f"HTTP {exc.code} polling job {job_id}: {detail}\n"
                f"You can resume later with: python3 h3_colab.py fetch --job-id {job_id} --out {out_path}"
            )
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            if consecutive_errors < max_poll_errors:
                consecutive_errors += 1
                backoff = min(30.0, poll_interval * (1.5 ** consecutive_errors))
                print(
                    f"[{elapsed:4d}s] transient poll error ({consecutive_errors}/{max_poll_errors}): {exc}, retrying in {backoff:.1f}s...",
                    flush=True,
                )
                time.sleep(backoff)
                continue
            sys.exit(
                f"Connection failed polling job {job_id}: {exc}\n"
                f"You can resume later with: python3 h3_colab.py fetch --job-id {job_id} --out {out_path}"
            )

        status = status_obj.get("status", "unknown")
        if status != last_status or elapsed % 15 == 0:
            msg = status_obj.get("message", "")
            print(f"[{elapsed:4d}s] status={status}" + (f" ({msg})" if msg else ""), flush=True)
            last_status = status

        if status == "completed":
            srv_ext = str(status_obj.get("file_ext") or "").lower().lstrip(".")
            out_ext = out_path.suffix.lower().lstrip(".")
            if srv_ext and out_ext and (
                (srv_ext == "jpg" and out_ext not in ("jpg", "jpeg"))
                or (srv_ext != "jpg" and out_ext != srv_ext)
            ):
                print(
                    f"[warn] Output file extension '.{out_ext}' differs from server job format '.{srv_ext}' "
                    f"(kind={status_obj.get('kind', 'unknown')}).",
                    flush=True,
                )
            break
        if status == "failed":
            err = status_obj.get("error", "Unknown error")
            sys.exit(f"Generation failed on Colab:\n{err}")

        if elapsed > timeout:
            sys.exit(
                f"Timed out after {timeout}s waiting for job {job_id}\n"
                f"You can resume later with: python3 h3_colab.py fetch --job-id {job_id} --out {out_path}"
            )
        time.sleep(poll_interval)

    print(f"Downloading output to {out_path} ...")
    size = download_file(f"{url}/jobs/{q_job_id}/download", token, out_path)
    duration = status_obj.get("duration_sec")
    extra = f", server_time={duration:.1f}s" if isinstance(duration, (int, float)) else ""
    print(f"Done! Saved {out_path} ({size / (1024 * 1024):.2f} MB{extra})")
    if status_obj.get("drive_path"):
        print(f"Google Drive backup: {status_obj['drive_path']}")


def cmd_generate_image(args: argparse.Namespace) -> None:
    url, token = load_config(args.url, args.token)

    ref_image_args: list[str] = args.ref_images or []
    if len(ref_image_args) > 16:
        sys.exit(f"Too many --ref-image files ({len(ref_image_args)}); maximum is 16 for MiniMax-H3-Image.")

    width = min(6272, snap_multiple(args.width, 32, 256))
    height = min(6272, snap_multiple(args.height, 32, 256))
    if width != args.width or height != args.height:
        print(f"[note] Adjusted image resolution to multiples of 32 (256..6272): {args.width}x{args.height} -> {width}x{height}")

    out_path = Path(args.out).expanduser().resolve()
    out_ext = out_path.suffix.lower().lstrip(".")
    fmt = (args.format or "").strip().lower()
    if not fmt:
        fmt = "jpg" if out_ext in ("jpg", "jpeg") else "png"
    if fmt == "jpeg":
        fmt = "jpg"
    if fmt not in ("png", "jpg"):
        sys.exit("--format must be 'png' or 'jpg'.")
    if args.format and out_ext:
        expected = ("jpg", "jpeg") if fmt == "jpg" else ("png",)
        if out_ext not in expected:
            sys.exit(
                f"Output extension '.{out_ext}' conflicts with --format {fmt}. "
                f"Please use a '.{fmt}' filename or omit --format."
            )

    if width * height > 20_000_000:
        sys.exit(
            f"Requested resolution {width}x{height} ({width * height / 1e6:.1f} MP) exceeds 20 MP safety limit "
            "(recommended presets: 4096x4096, 4736x3552, 5472x3072, 6272x2688)."
        )

    files: list[tuple[str, Path]] = []
    for img_arg in ref_image_args:
        p = Path(img_arg).expanduser().resolve()
        if not p.is_file():
            sys.exit(f"Reference image not found: {p}")
        files.append(("ref_images", p))

    fields: dict[str, Any] = {
        "prompt": args.prompt,
        "width": width,
        "height": height,
        "output_format": fmt,
    }
    if args.seed is not None:
        fields["seed"] = args.seed

    body, content_type = encode_multipart(fields, files)
    ref_summary = f", ref_images={len(ref_image_args)}" if ref_image_args else ""
    print(f"Submitting image job to {url}/generate_image ({width}x{height}, format={fmt}{ref_summary})...")
    try:
        job = http_json_raw("POST", f"{url}/generate_image", token, body=body, content_type=content_type, timeout=120)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        if exc.code == 404:
            sys.exit(
                f"HTTP 404 from {url}/generate_image — your running Colab Notebook does not yet have "
                "the MiniMax-H3-Image endpoint. Please update minimax_h3_colab_server.ipynb on Colab and re-run Cells 4 & 5."
            )
        sys.exit(f"HTTP {exc.code} from {url}/generate_image:\n{detail}")
    except urllib.error.URLError as exc:
        sys.exit(f"Connection failed ({url}/generate_image): {exc.reason}")
    except (TimeoutError, OSError) as exc:
        sys.exit(f"Request error ({url}/generate_image): {exc}")
    job_id = job.get("job_id")
    if not job_id:
        sys.exit(f"Unexpected response from /generate_image: {job}")
    print(f"Image job queued: {job_id}")
    wait_and_download_job(url, token, job_id, out_path, args.poll_interval, args.timeout)


def cmd_fetch(args: argparse.Namespace) -> None:
    url, token = load_config(args.url, args.token)
    wait_and_download_job(url, token, args.job_id, Path(args.out).expanduser().resolve(), args.poll_interval, args.timeout)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="CLI client for remote MiniMax-H3 video+audio generation on Google Colab."
    )
    parser.add_argument("--url", help="Override Colab tunnel URL (or set H3_COLAB_URL)")
    parser.add_argument("--token", help="Override Bearer token (or set H3_COLAB_TOKEN)")

    sub = parser.add_subparsers(dest="command", required=True)

    p_cfg = sub.add_parser("configure", help="Save Colab tunnel URL and token")
    p_cfg.add_argument("--url", required=True, help="Tunnel URL, e.g. https://xxxx.trycloudflare.com")
    p_cfg.add_argument("--token", required=True, help="Bearer token printed by Colab")
    p_cfg.add_argument("--no-check", action="store_true", help="Skip immediate /health verification")
    p_cfg.set_defaults(func=cmd_configure)

    p_health = sub.add_parser("health", help="Check Colab GPU & MiniMax-H3 server status")
    p_health.set_defaults(func=cmd_health)

    p_shut = sub.add_parser("shutdown", help="Remotely stop and unassign the Colab GPU runtime")
    p_shut.set_defaults(func=cmd_shutdown)

    p_fetch = sub.add_parser("fetch", help="Resume polling and download an existing job by --job-id")
    p_fetch.add_argument("--job-id", required=True, help="Existing job_id returned by /generate")
    p_fetch.add_argument("--out", required=True, help="Local output .mp4 path")
    p_fetch.add_argument("--poll-interval", type=float, default=3.0, help="Status poll interval in seconds")
    p_fetch.add_argument("--timeout", type=int, default=1800, help="Max wait seconds (default 1800)")
    p_fetch.set_defaults(func=cmd_fetch)

    p_gen = sub.add_parser(
        "generate",
        help="Generate video+audio on Colab and download MP4",
        description=(
            "Generate video+audio on Colab and download MP4.\n"
            "Note: Before using --ref-image / --ref-audio, switch Colab Cell 4 WORKFLOW to 'ref2va'.\n"
            "For vertical talking-head videos, use --width 768 --height 1344."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_gen.add_argument("--prompt", required=True, help="Video & audio prompt")
    p_gen.add_argument("--out", required=True, help="Local output .mp4 path")
    p_gen.add_argument(
        "--width",
        type=int,
        default=864,
        help="Width (multiple of 32, default 864; for vertical talking-head use --width 768 --height 1344)",
    )
    p_gen.add_argument(
        "--height",
        type=int,
        default=480,
        help="Height (multiple of 32, default 480; for vertical talking-head use --width 768 --height 1344)",
    )
    p_gen.add_argument(
        "--frames",
        type=int,
        default=56,
        help="Frame count (snaps to 17n+5, default 56 ~2.3s; ref2va requires 5-15s i.e. 125-345 frames at 24fps)",
    )
    p_gen.add_argument("--steps", type=int, default=20, help="Inference steps (default 20; 4-8 for fast preview)")
    p_gen.add_argument("--fps", type=int, default=24, help="Output FPS (default 24)")
    p_gen.add_argument("--seed", type=int, default=None, help="Random seed")
    p_gen.add_argument("--image", help="Optional first-frame image path (FL2VA)")
    p_gen.add_argument("--last-image", help="Optional last-frame image path (FL2VA)")
    p_gen.add_argument(
        "--ref-image",
        action="append",
        default=[],
        dest="ref_images",
        help=(
            "Reference image path for ref2va (repeatable, up to 9; order maps to Picture 1, Picture 2...). "
            "Requires Colab Cell 4 WORKFLOW='ref2va'. Vertical talking-head: --width 768 --height 1344."
        ),
    )
    p_gen.add_argument(
        "--ref-audio",
        action="append",
        default=[],
        dest="ref_audios",
        help=(
            "Reference audio path for ref2va (repeatable, up to 3, each 2-15s; order maps to Audio 1...). "
            "Requires Colab Cell 4 WORKFLOW='ref2va' and at least one --ref-image."
        ),
    )
    p_gen.add_argument("--poll-interval", type=float, default=3.0, help="Status poll interval in seconds")
    p_gen.add_argument("--timeout", type=int, default=1800, help="Max wait seconds (default 1800)")
    p_gen.set_defaults(func=cmd_generate)

    p_img = sub.add_parser(
        "generate-image",
        aliases=["image"],
        help="Generate or edit a high-res image on Colab via MiniMaxAI/MiniMax-H3-Image (6-step distilled)",
        description=(
            "Generate or edit an image on Colab via MiniMaxAI/MiniMax-H3-Image.\n"
            "Supports Text-to-Image and multi-reference editing (up to 16 --ref-image files,\n"
            "referenced in --prompt as <Picture 1>, <Picture 2>, ...).\n"
            "Recommended sizes (multiples of 32): 2048x2048, 1536x2048 (3:4), 4096x4096, 4736x3552 (4:3), 5472x3072 (16:9)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_img.add_argument("--prompt", required=True, help="Image generation or editing prompt (use <Picture 1> for --ref-image)")
    p_img.add_argument("--out", required=True, help="Local output .png or .jpg path")
    p_img.add_argument("--width", type=int, default=2048, help="Width (multiple of 32, 256..6272, default 2048)")
    p_img.add_argument("--height", type=int, default=2048, help="Height (multiple of 32, 256..6272, default 2048)")
    p_img.add_argument("--seed", type=int, default=None, help="Random seed")
    p_img.add_argument(
        "--format",
        choices=["png", "jpg", "jpeg"],
        default=None,
        help="Output image format (default: inferred from --out extension, else png)",
    )
    p_img.add_argument(
        "--ref-image",
        action="append",
        default=[],
        dest="ref_images",
        help="Optional reference image path for editing/conditioning (repeatable, up to 16; maps to <Picture 1>, <Picture 2>...)",
    )
    p_img.add_argument("--poll-interval", type=float, default=3.0, help="Status poll interval in seconds")
    p_img.add_argument("--timeout", type=int, default=1800, help="Max wait seconds (default 1800; first image call downloads ~64 GiB weights)")
    p_img.set_defaults(func=cmd_generate_image)

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
