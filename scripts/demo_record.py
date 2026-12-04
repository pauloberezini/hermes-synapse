#!/usr/bin/env python3
"""Record docs/demo/media/ for the 7-minute stand. Not a Makefile target.

Writes: make-demo.cast, make-demo.gif, make-demo.svg, and four PNGs.
UI shots use Playwright + Chrome against a local uvicorn/Vite stack.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

MEDIA = _ROOT / "docs" / "demo" / "media"
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"
BG = (11, 18, 32)
FG = (200, 208, 220)
CYAN = (0, 240, 255)
GREEN = (16, 185, 129)
RED = (239, 68, 68)
AMBER = (245, 158, 11)
CAST_COLS = 100
CAST_ROWS = 24
GIF_MAX_BYTES = 3 * 1024 * 1024


def _venv_py() -> str:
    return str(_ROOT / "backend" / ".venv" / "bin" / "python")


def _run_demo() -> str:
    env = os.environ.copy()
    env["DATABASE_URL"] = ""
    env["PYTHONPATH"] = str(_ROOT)
    env.pop("CODE_AGENTS_ENABLED", None)
    proc = subprocess.run(
        [_venv_py(), str(_ROOT / "scripts" / "demo.py")],
        cwd=str(_ROOT),
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    if proc.returncode != 0:
        raise SystemExit(proc.stderr or proc.stdout or "demo failed")
    return _neutral_text(proc.stdout.replace("\r\n", "\n"))


def _neutral_text(text: str) -> str:
    """Drop VM checkout paths from recorded terminal output."""
    out = text
    for src in (str(_ROOT), "/agent/repos/hermes-synapse", "/agent/repos"):
        out = out.replace(src, "~/hermes-synapse")
    return out


def _color_for(line: str) -> tuple[int, int, int]:
    if "FAIL" in line or "tamper" in line.lower() and "FAIL" in line:
        return RED
    if "DISABLED" in line or "CODE_AGENTS_ENABLED=false" in line:
        return AMBER
    if "DEMO_OK" in line or line.startswith("ok checked=") or "offline ok" in line:
        return GREEN
    if line.startswith("[demo]") or line.startswith("==="):
        return CYAN
    return FG


def write_cast(text: str, path: Path) -> None:
    lines = text.splitlines()
    header = {
        "version": 2,
        "width": CAST_COLS,
        "height": CAST_ROWS,
        "timestamp": 0,
        "env": {"TERM": "xterm-256color", "SHELL": "/bin/bash"},
    }
    t = 0.15
    events: list[list] = [[0.0, "o", "$ make demo\r\n"]]
    for line in lines:
        events.append([round(t, 3), "o", line + "\r\n"])
        t += 0.07
    events.append([round(t + 0.8, 3), "o", ""])
    path.write_text(
        json.dumps(header, separators=(",", ":")) + "\n"
        + "\n".join(json.dumps(ev, separators=(",", ":")) for ev in events)
        + "\n",
        encoding="utf-8",
    )


def _draw_terminal(lines: list[str], *, width: int = 920, pad: int = 16):
    from PIL import Image, ImageDraw, ImageFont

    font = ImageFont.truetype(FONT, 13)
    line_h = 18
    height = pad * 2 + max(1, len(lines)) * line_h
    img = Image.new("RGB", (width, height), BG)
    draw = ImageDraw.Draw(img)
    y = pad
    for line in lines:
        draw.text((pad, y), line[:118], font=font, fill=_color_for(line))
        y += line_h
    return img


def write_gif_from_cast(cast_path: Path, gif_path: Path) -> tuple[int, int, int]:
    """Render the asciinema cast with agg at a fixed terminal size (not a growing strip)."""
    agg = shutil.which("agg") or str(Path.home() / ".local" / "bin" / "agg")
    if not Path(agg).is_file():
        raise SystemExit("agg not found; install https://github.com/asciinema/agg")
    cmd = [
        agg,
        "--cols",
        str(CAST_COLS),
        "--rows",
        str(CAST_ROWS),
        "--font-size",
        "14",
        "--font-dir",
        "/usr/share/fonts/truetype/dejavu",
        "--font-family",
        "DejaVu Sans Mono",
        "--theme",
        "github-dark",
        "--last-frame-duration",
        "2",
        str(cast_path),
        str(gif_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise SystemExit(proc.stderr or proc.stdout or "agg failed")
    return _assert_gif_animates(gif_path)


def _assert_gif_animates(path: Path) -> tuple[int, int, int]:
    from PIL import Image

    size = path.stat().st_size
    if size > GIF_MAX_BYTES:
        raise SystemExit(f"GIF too large: {size} bytes")
    im = Image.open(path)
    width, height = im.size
    frames = int(getattr(im, "n_frames", 1))
    if width < 600 or height < 200:
        raise SystemExit(f"GIF looks like a strip: {width}x{height}")
    if frames < 10:
        raise SystemExit(f"GIF not animated: {frames} frames")
    samples: list[bytes] = []
    inspect_dir = Path("/tmp/hermes-demo-gif-frames")
    inspect_dir.mkdir(parents=True, exist_ok=True)
    for idx in (0, frames // 3, (2 * frames) // 3, frames - 1):
        im.seek(idx)
        frame = im.convert("RGB")
        samples.append(frame.tobytes())
        frame.save(inspect_dir / f"frame-{idx}.png")
    if len(set(samples)) < 2:
        raise SystemExit("GIF frames are identical")
    return width, height, frames


def write_svg(text: str, path: Path) -> None:
    lines = text.splitlines()
    width, line_h, pad = 920, 18, 16
    height = pad * 2 + max(1, len(lines)) * line_h
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" aria-label="make demo">',
        f'<rect width="100%" height="100%" fill="#0b1220"/>',
        '<style>text{font:13px "DejaVu Sans Mono", ui-monospace, monospace}</style>',
    ]
    y = pad + 13
    for i, line in enumerate(lines):
        rgb = _color_for(line)
        color = f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}"
        esc = (
            line.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )
        delay = round(i * 0.07, 2)
        parts.append(
            f'<text x="{pad}" y="{y}" fill="{color}" xml:space="preserve">'
            f'<animate attributeName="opacity" from="0" to="1" begin="{delay}s" dur="0.01s" fill="freeze"/>'
            f"{esc}</text>"
        )
        y += line_h
    parts.append("</svg>")
    path.write_text("\n".join(parts) + "\n", encoding="utf-8")


def write_excerpt_png(text: str, start: str, path: Path, until: str | None = None) -> None:
    lines = text.splitlines()
    try:
        i = next(n for n, line in enumerate(lines) if start in line)
    except StopIteration as exc:
        raise SystemExit(f"no line matching {start!r}") from exc
    j = len(lines)
    if until:
        j = next((n for n, line in enumerate(lines[i + 1 :], i + 1) if until in line), len(lines))
    picked = lines[i:j]
    if not picked:
        raise SystemExit(f"empty excerpt for {start!r}")
    _draw_terminal(picked, width=920).save(path, "PNG", optimize=True)


def _wait_http(url: str, timeout: float = 60) -> None:
    import urllib.request

    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:
                if resp.status < 500:
                    return
        except Exception as exc:
            last = str(exc)
        time.sleep(0.3)
    raise SystemExit(f"timeout waiting for {url}: {last}")


def _demo_mod():
    import importlib.util

    spec = importlib.util.spec_from_file_location("hermes_demo_stand", _ROOT / "scripts" / "demo.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _start_backend() -> tuple[str, object]:
    os.environ["ENV"] = "development"
    os.environ["DATABASE_URL"] = ""
    os.environ.pop("CODE_AGENTS_ENABLED", None)
    os.environ["OPENROUTER_API_KEY"] = "local"
    os.environ.pop("TELEGRAM_BOT_TOKEN", None)
    os.environ["ALLOW_LOCAL_AUTH_FALLBACK"] = "1"

    from unittest.mock import patch

    demo = _demo_mod()
    demo.reset_demo()
    demo.isolate_demo_db()
    with patch("backend.tools.execute_command"), patch("backend.subagents.requests.post"):
        demo.seed_pending()
    from backend.auth import create_session
    from backend.main import app
    import uvicorn

    token = create_session()
    config = uvicorn.Config(app, host="127.0.0.1", port=8000, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    _wait_http("http://127.0.0.1:8000/api/status", timeout=90)
    return token, server


def _start_frontend() -> subprocess.Popen:
    proc = subprocess.Popen(
        ["npm", "run", "dev", "--", "--host", "127.0.0.1", "--port", "5173", "--strictPort"],
        cwd=str(_ROOT / "frontend"),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    _wait_http("http://127.0.0.1:5173")
    return proc


def capture_ui(token: str) -> None:
    from playwright.sync_api import sync_playwright

    pending = MEDIA / "ui-pending-execute-code.png"
    resolved = MEDIA / "ui-approved-rejected.png"
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="chrome", headless=True)
        except Exception:
            browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.add_init_script(
            f"localStorage.setItem('jarvis_auth_token', {json.dumps(token)});"
        )
        page.goto("http://127.0.0.1:5173", wait_until="domcontentloaded")
        page.wait_for_selector("button.approvals-badge-btn", timeout=20000)
        page.locator("button.approvals-badge-btn").click()
        page.wait_for_selector("text=GOVERNANCE APPROVALS", timeout=10000)
        page.get_by_role("button", name="Show evidence #2").click()
        page.wait_for_timeout(500)
        page.locator("dialog").screenshot(path=str(pending))

        from backend.governance import ApprovalQueue
        from backend.identity import Principal

        alice = Principal("alice", ("admin",), auth_method="otp")
        if not ApprovalQueue.resolve(2, "APPROVED", "Read-only print. OK once.", principal=alice):
            raise SystemExit("approve #2 as alice failed")
        if not ApprovalQueue.resolve(1, "REJECTED", "External customer export. Rejected for this session.", principal=alice):
            raise SystemExit("reject #1 as alice failed")

        page.get_by_role("button", name="All").click()
        page.get_by_title("Refresh").click()
        page.wait_for_selector("text=by alice", timeout=10000)
        page.get_by_role("button", name="Show evidence #1").click()
        page.wait_for_selector("text=Approver: alice", timeout=10000)
        page.wait_for_timeout(400)
        page.locator("dialog").screenshot(path=str(resolved))
        browser.close()


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Record docs/demo/media for the demo stand")
    parser.add_argument("--terminal-only", action="store_true", help="skip Playwright UI shots")
    args = parser.parse_args(argv)

    MEDIA.mkdir(parents=True, exist_ok=True)
    text = _run_demo()
    write_cast(text, MEDIA / "make-demo.cast")
    gif_w, gif_h, gif_frames = write_gif_from_cast(MEDIA / "make-demo.cast", MEDIA / "make-demo.gif")
    write_svg(text, MEDIA / "make-demo.svg")
    write_excerpt_png(
        text,
        "R1-2 kill switch CODE_AGENTS_ENABLED=false",
        MEDIA / "kill-switch-disabled.png",
        until="=== 3:40",
    )
    write_excerpt_png(
        text,
        "Export + offline",
        MEDIA / "verify-ok-tamper-fail.png",
        until="=== 6:40",
    )

    if not args.terminal_only:
        frontend: subprocess.Popen | None = None
        try:
            token, _server = _start_backend()
            frontend = _start_frontend()
            capture_ui(token)
        finally:
            if frontend is not None:
                frontend.terminate()
                try:
                    frontend.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    frontend.kill()

    gif_bytes = (MEDIA / "make-demo.gif").stat().st_size
    print(f"[demo-record] wrote {MEDIA} gif={gif_bytes}B {gif_w}x{gif_h} frames={gif_frames}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
