"""Unified DocVault brand logo/icon generator, UI auto-open helper, and OS Desktop shortcut manager."""

from __future__ import annotations

import argparse
import io
import json
import os
import platform
import plistlib
import shutil
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from . import __version__
from .config import HarnessConfig
from .crypto_vault import vault_file_lock

try:
    from .vault_ipc import send_coordinator_navigate as _imported_send_coordinator_navigate
except ImportError:
    _imported_send_coordinator_navigate = None

send_coordinator_navigate = _imported_send_coordinator_navigate

_ASSET_SVG_PATH = Path(__file__).resolve().parent.parent / "assets" / "docvault-icon.svg"
_FALLBACK_ICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="64" height="64">'
    '<defs><linearGradient id="dvBg" x1="0" y1="0" x2="1" y2="1">'
    '<stop offset="0%" stop-color="#1d4ed8"/>'
    '<stop offset="100%" stop-color="#2563eb"/>'
    "</linearGradient></defs>"
    '<rect width="64" height="64" rx="14" fill="url(#dvBg)"/>'
    '<path d="M10 17a3 3 0 0 1 3-3h12l4 5h22a3 3 0 0 1 3 3v24a4 4 0 0 1-4 4H14a4 4 0 0 1-4-4V17z" fill="#93c5fd"/>'
    '<rect x="17" y="13" width="28" height="14" rx="2" fill="#eff6ff"/>'
    '<rect x="10" y="21" width="44" height="29" rx="4" fill="#ffffff"/>'
    '<path fill="#1d4ed8" fill-rule="evenodd" d="M14.5 27h3.6a5.4 6.5 0 0 1 0 13h-3.6V27zm2.3 2.1v8.8h1.3a3 4.4 0 0 0 0-8.8h-1.3z"/>'
    '<path fill="#1d4ed8" d="M25.2 27h2.5l2.1 9.2L32 27h2.5l-3.4 13h-2.5l-3.4-13z"/>'
    '<rect x="14.5" y="42.8" width="18" height="2.8" rx="1.4" fill="#60a5fa"/>'
    '<circle cx="47" cy="46" r="10.5" fill="#1e3a8a" stroke="#ffffff" stroke-width="2.2"/>'
    '<path d="M43.8 45v-2a3.2 3.2 0 0 1 6.4 0v2" fill="none" stroke="#ffffff" stroke-width="2" stroke-linecap="round"/>'
    '<rect x="42.2" y="45" width="9.6" height="6.8" rx="1.6" fill="#ffffff"/>'
    '<circle cx="47" cy="48.3" r="1.2" fill="#1e3a8a"/>'
    "</svg>"
)
DOCVAULT_ICON_SVG = (
    _ASSET_SVG_PATH.read_text(encoding="utf-8").strip() if _ASSET_SVG_PATH.is_file() else _FALLBACK_ICON_SVG
)

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_ICNS_ENTRIES: tuple[tuple[bytes, int], ...] = (
    (b"ic07", 128),
    (b"ic08", 256),
    (b"ic09", 512),
    (b"ic10", 1024),
)


def _draw_brand_image(size: int) -> Image.Image:
    """Render Variant 1 (Vault Folder + Peeking Sheet + DV + Padlock) without system fonts."""
    work = max(64, int(size) * 2)
    s = work / 64.0
    img = Image.new("RGBA", (work, work), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Diagonal linear gradient #1d4ed8 -> #2563eb clipped to rounded rectangle rx=14
    grad = Image.new("RGBA", (work, work), (29, 78, 216, 255))
    gdraw = ImageDraw.Draw(grad)
    r1, g1, b1 = 29, 78, 216
    r2, g2, b2 = 37, 99, 235
    steps = max(2, work)
    for y in range(steps):
        t = y / (steps - 1)
        col = (int(r1 + (r2 - r1) * t), int(g1 + (g2 - g1) * t), int(b1 + (b2 - b1) * t), 255)
        gdraw.line([(0, y), (work, y)], fill=col)

    mask = Image.new("L", (work, work), 0)
    mdraw = ImageDraw.Draw(mask)
    mdraw.rounded_rectangle([(0, 0), (work - 1, work - 1)], radius=max(2, round(14 * s)), fill=255)
    img.paste(grad, (0, 0), mask)

    white = (255, 255, 255, 255)
    folder_back = (147, 197, 253, 255)  # #93c5fd
    sheet_peek = (239, 246, 255, 255)   # #eff6ff
    accent_dark = (29, 78, 216, 255)    # #1d4ed8
    accent_light = (96, 165, 250, 255)  # #60a5fa
    navy_badge = (30, 58, 138, 255)     # #1e3a8a

    # 1. Back archive folder silhouette + tab (#93c5fd)
    draw.rounded_rectangle(
        [(10 * s, 14 * s), (26.5 * s, 23 * s)],
        radius=max(1, round(3 * s)),
        fill=folder_back,
    )
    draw.polygon(
        [(23 * s, 14 * s), (25 * s, 14 * s), (29.2 * s, 19 * s), (23 * s, 19 * s)],
        fill=folder_back,
    )
    draw.rounded_rectangle(
        [(10 * s, 19 * s), (54 * s, 50 * s)],
        radius=max(1, round(3.5 * s)),
        fill=folder_back,
    )

    # 2. Peeking white document sheet inside folder (#eff6ff)
    draw.rounded_rectangle(
        [(17 * s, 13 * s), (45 * s, 27 * s)],
        radius=max(1, round(2 * s)),
        fill=sheet_peek,
    )

    # 3. Front white folder pocket (#ffffff)
    draw.rounded_rectangle(
        [(10 * s, 21 * s), (54 * s, 50 * s)],
        radius=max(1, round(4 * s)),
        fill=white,
    )

    # 4. Crisp vector monogram "D" (x=14.5..23.5, y=27..40)
    draw.rectangle([(14.5 * s, 27 * s), (18.2 * s, 40 * s)], fill=accent_dark)
    draw.chord(
        [(12.6 * s, 27 * s), (23.5 * s, 40 * s)],
        start=270,
        end=90,
        fill=accent_dark,
    )
    draw.rectangle([(16.8 * s, 29.1 * s), (18.2 * s, 37.9 * s)], fill=white)
    draw.chord(
        [(15.0 * s, 29.1 * s), (21.1 * s, 37.9 * s)],
        start=270,
        end=90,
        fill=white,
    )
    draw.rectangle([(14.5 * s, 27 * s), (16.8 * s, 40 * s)], fill=accent_dark)

    # 5. Crisp vector monogram "V" (x=25.2..34.5, y=27..40)
    v_poly = [
        (25.2 * s, 27.0 * s),
        (27.7 * s, 27.0 * s),
        (29.85 * s, 36.2 * s),
        (32.0 * s, 27.0 * s),
        (34.5 * s, 27.0 * s),
        (31.1 * s, 40.0 * s),
        (28.6 * s, 40.0 * s),
    ]
    draw.polygon(v_poly, fill=accent_dark)

    # 6. Accent bar below DV (#60a5fa)
    draw.rounded_rectangle(
        [(14.5 * s, 42.8 * s), (32.5 * s, 45.6 * s)],
        radius=max(1, round(1.4 * s)),
        fill=accent_light,
    )

    # 7. Circular padlock vault badge at bottom-right (cx=47, cy=46, r=10.5 + 2.2 white border)
    cx, cy = 47.0 * s, 46.0 * s
    outer_r = 11.6 * s
    inner_r = 9.4 * s
    draw.ellipse([(cx - outer_r, cy - outer_r), (cx + outer_r, cy + outer_r)], fill=white)
    draw.ellipse([(cx - inner_r, cy - inner_r), (cx + inner_r, cy + inner_r)], fill=navy_badge)

    # Padlock U-shackle (x=43.8..50.2, arch top y=39.8, legs down to y=45)
    draw.rounded_rectangle(
        [(42.8 * s, 38.8 * s), (51.2 * s, 47.0 * s)],
        radius=max(2, round(4.2 * s)),
        fill=white,
    )
    draw.rounded_rectangle(
        [(44.8 * s, 40.8 * s), (49.2 * s, 46.5 * s)],
        radius=max(1, round(2.2 * s)),
        fill=navy_badge,
    )
    # Padlock body + keyhole dot
    draw.rounded_rectangle(
        [(42.2 * s, 45.0 * s), (51.8 * s, 51.8 * s)],
        radius=max(1, round(1.6 * s)),
        fill=white,
    )
    draw.ellipse([(45.8 * s, 47.1 * s), (48.2 * s, 49.5 * s)], fill=navy_badge)

    return img.resize((size, size), Image.Resampling.LANCZOS)


def render_brand_icon_png(size: int = 512) -> bytes:
    """Return PNG bytes of the unified DocVault icon at the requested pixel size."""
    img = _draw_brand_image(max(16, int(size)))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def build_icns_bytes() -> bytes:
    """Build an Apple .icns container holding PNG chunks for 128/256/512/1024px."""
    chunks: list[bytes] = []
    for ostype, dim in _ICNS_ENTRIES:
        png = render_brand_icon_png(dim)
        chunks.append(ostype + struct.pack(">I", 8 + len(png)) + png)
    total_len = 8 + sum(len(c) for c in chunks)
    return b"icns" + struct.pack(">I", total_len) + b"".join(chunks)


def build_ico_bytes() -> bytes:
    """Build a Windows multi-resolution .ico file containing 16..256px layers."""
    base = _draw_brand_image(256)
    buf = io.BytesIO()
    base.save(buf, format="ICO", sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    return buf.getvalue()


def ensure_brand_icons(cfg: HarnessConfig, *, force: bool = False) -> dict[str, Path]:
    """Ensure gitignored data/icons/ holds synchronized SVG, PNG, ICO, and ICNS assets."""
    icons_dir = cfg.root_dir / "data" / "icons"
    icons_dir.mkdir(parents=True, exist_ok=True)
    svg_path = icons_dir / "docvault.svg"
    png_path = icons_dir / "docvault.png"
    ico_path = icons_dir / "docvault.ico"
    icns_path = icons_dir / "docvault.icns"

    svg_text = DOCVAULT_ICON_SVG + "\n"
    if force or not svg_path.is_file() or svg_path.read_text(encoding="utf-8", errors="ignore") != svg_text:
        svg_path.write_text(svg_text, encoding="utf-8")
    if force or not png_path.is_file() or png_path.stat().st_size == 0:
        png_path.write_bytes(render_brand_icon_png(512))
    if force or not ico_path.is_file() or ico_path.stat().st_size == 0:
        ico_path.write_bytes(build_ico_bytes())
    if force or not icns_path.is_file() or icns_path.stat().st_size == 0:
        icns_path.write_bytes(build_icns_bytes())

    return {
        "svg": svg_path,
        "png": png_path,
        "ico": ico_path,
        "icns": icns_path,
    }


def is_headless_or_test_env() -> bool:
    """Return True inside pytest, CI, explicit opt-out, or headless Linux without display."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    if os.environ.get("CI", "").strip().lower() in {"1", "true", "yes"}:
        return True
    if os.environ.get("DOCVAULT_NO_BROWSER", "").strip().lower() in {"1", "true", "yes"}:
        return True
    if platform.system() == "Linux" and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return True
    return False


def ui_base_url(cfg: HarnessConfig) -> str:
    host = str(cfg.web_host or "127.0.0.1").strip()
    if host in {"0.0.0.0", "::", ""}:
        host = "127.0.0.1"
    return f"http://{host}:{int(cfg.web_port)}"


def build_ui_url(cfg: HarnessConfig, *, doc_id: str = "", page_num: int = 0) -> str:
    base = ui_base_url(cfg)
    params: dict[str, str] = {}
    clean_doc = str(doc_id or "").strip()
    if clean_doc:
        params["doc"] = clean_doc
        if int(page_num or 0) > 0:
            params["page"] = str(int(page_num))
    if not params:
        return base + "/"
    return f"{base}/?{urllib.parse.urlencode(params)}"


def _probe_http_json(url: str, *, timeout: float = 0.5) -> tuple[int | None, dict[str, Any] | None]:
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(65536)
            body: dict[str, Any] | None = None
            try:
                parsed = json.loads(raw.decode("utf-8", errors="replace"))
                if isinstance(parsed, dict):
                    body = parsed
            except Exception:
                body = None
            return int(resp.status), body
    except urllib.error.HTTPError as exc:
        code = int(exc.code)
        body = None
        try:
            raw = exc.read(65536)
            parsed = json.loads(raw.decode("utf-8", errors="replace"))
            if isinstance(parsed, dict):
                body = parsed
        except Exception:
            body = None
        try:
            exc.close()
        except Exception:
            pass
        return code, body
    except Exception:
        return None, None


def _probe_docvault_health(cfg: HarnessConfig, *, timeout: float = 0.5) -> dict[str, Any]:
    """Probe DocVault health and verify both DocVault identity and matching vault_id."""
    base = ui_base_url(cfg)
    code, body = _probe_http_json(f"{base}/api/health", timeout=timeout)
    if code is None:
        return {
            "responding": False,
            "is_docvault": False,
            "same_vault": False,
            "port_occupied_by_other": False,
        }
    if code == 200 and isinstance(body, dict) and (
        body.get("app") == "docvault" or body.get("brand") == "DocVault"
    ):
        r_vid = str(body.get("vault_id") or "").strip()
        l_vid = str(getattr(cfg, "vault_id", "") or "").strip()
        same = (not r_vid) or (not l_vid) or (r_vid == l_vid)
        return {
            "responding": True,
            "is_docvault": True,
            "same_vault": same,
            "port_occupied_by_other": not same,
            "pid": body.get("pid"),
            "vault_id": r_vid,
        }
    if code == 404:
        st_code, st_body = _probe_http_json(f"{base}/api/status", timeout=timeout)
        if st_code == 200 and isinstance(st_body, dict) and st_body.get("brand") == "DocVault":
            return {
                "responding": True,
                "is_docvault": True,
                "same_vault": True,
                "port_occupied_by_other": False,
            }
        if st_code == 423 and isinstance(st_body, dict) and st_body.get("vault_locked") is True:
            return {
                "responding": True,
                "is_docvault": True,
                "same_vault": True,
                "port_occupied_by_other": False,
            }
    return {
        "responding": True,
        "is_docvault": False,
        "same_vault": False,
        "port_occupied_by_other": True,
    }


def is_ui_server_running(cfg: HarnessConfig, *, timeout: float = 0.5) -> bool:
    """Return True only if THIS DocVault archive's Web UI HTTP server is responding."""
    probe = _probe_docvault_health(cfg, timeout=timeout)
    return bool(probe["is_docvault"] and probe["same_vault"])


def _resolve_launcher_python(root_dir: Path, *, prefer_windowless: bool = False) -> Path:
    if os.name == "nt":
        candidates = [
            root_dir / ".venv-win" / "Scripts" / ("pythonw.exe" if prefer_windowless else "python.exe"),
            root_dir / ".venv-win" / "Scripts" / "python.exe",
            root_dir / ".venv" / "Scripts" / ("pythonw.exe" if prefer_windowless else "python.exe"),
            root_dir / ".venv" / "Scripts" / "python.exe",
        ]
    elif platform.system() == "Darwin":
        candidates = [
            root_dir / ".venv-mac" / "bin" / "python",
            root_dir / ".venv" / "bin" / "python",
        ]
    else:
        candidates = [
            root_dir / ".venv-linux" / "bin" / "python",
            root_dir / ".venv" / "bin" / "python",
        ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return Path(sys.executable)


_LAUNCHER_BG_LOG_MAX_BYTES = 5 * 1024 * 1024


def _rotate_launcher_bg_log(log_file: Path) -> None:
    try:
        if log_file.is_file() and log_file.stat().st_size > _LAUNCHER_BG_LOG_MAX_BYTES:
            rotated = log_file.with_name(log_file.name + ".1")
            if os.name == "nt" and rotated.exists():
                rotated.unlink(missing_ok=True)
            log_file.replace(rotated)
    except OSError:
        pass


def ensure_ui_server_running(cfg: HarnessConfig, *, wait_timeout: float = 12.0) -> dict[str, Any]:
    """Start `src.launcher` detached in background if port is not already listening."""
    probe = _probe_docvault_health(cfg, timeout=0.4)
    if probe["is_docvault"] and probe["same_vault"]:
        return {"running": True, "already_running": True, "started": False}
    if probe["port_occupied_by_other"]:
        return {
            "running": False,
            "already_running": False,
            "started": False,
            "port_conflict": True,
            "error": f"Port {cfg.web_port} is already occupied by another service or DocVault vault. Change [server].web_port in config.toml.",
        }

    cfg.logs_dir.mkdir(parents=True, exist_ok=True)
    start_lock_path = cfg.logs_dir / ".launcher_start.lock"
    lock_wait = max(15.0, float(wait_timeout) + 5.0)
    try:
        with vault_file_lock(start_lock_path, timeout=lock_wait):
            probe = _probe_docvault_health(cfg, timeout=0.4)
            if probe["is_docvault"] and probe["same_vault"]:
                return {"running": True, "already_running": True, "started": False}
            if probe["port_occupied_by_other"]:
                return {
                    "running": False,
                    "already_running": False,
                    "started": False,
                    "port_conflict": True,
                    "error": f"Port {cfg.web_port} is already occupied by another service or DocVault vault. Change [server].web_port in config.toml.",
                }

            py_bin = _resolve_launcher_python(cfg.root_dir, prefer_windowless=True)
            env = os.environ.copy()
            env["PYTHONUTF8"] = "1"
            env["PYTHONPATH"] = str(cfg.root_dir)
            env.setdefault("LITEPARSE_MODEL_DIR", str(cfg.ocria_cache_dir))

            log_file = cfg.logs_dir / "launcher_bg.log"
            _rotate_launcher_bg_log(log_file)
            kwargs: dict[str, Any] = {
                "cwd": str(cfg.root_dir),
                "env": env,
                "stdin": subprocess.DEVNULL,
            }
            if os.name == "nt":
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
                kwargs["creationflags"] = flags
            else:
                kwargs["start_new_session"] = True

            try:
                with log_file.open("ab") as lf:
                    if os.name != "nt":
                        try:
                            os.chmod(log_file, 0o600)
                        except OSError:
                            pass
                    kwargs["stdout"] = lf
                    kwargs["stderr"] = lf
                    proc = subprocess.Popen([str(py_bin), "-m", "src.launcher"], **kwargs)
            except Exception as exc:
                return {"running": False, "already_running": False, "started": False, "error": str(exc)}

            deadline = time.monotonic() + max(1.0, float(wait_timeout))
            while time.monotonic() < deadline:
                if is_ui_server_running(cfg, timeout=0.4):
                    return {"running": True, "already_running": False, "started": True}
                rc = proc.poll()
                if rc is not None:
                    if is_ui_server_running(cfg, timeout=0.4):
                        return {"running": True, "already_running": True, "started": False}
                    return {
                        "running": False,
                        "already_running": False,
                        "started": True,
                        "error": f"DocVault launcher exited unexpectedly (code {rc}). Check {log_file}",
                    }
                time.sleep(0.25)

            return {"running": False, "already_running": False, "started": True, "error": "Timed out waiting for DocVault server"}
    except TimeoutError as exc:
        if is_ui_server_running(cfg, timeout=0.4):
            return {"running": True, "already_running": True, "started": False}
        return {"running": False, "already_running": False, "started": False, "error": str(exc)}


def open_url_in_browser(url: str) -> bool:
    """Safely open a local loopback http/https DocVault URL in the user's browser."""
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").strip().lower()
    if parsed.scheme not in {"http", "https"} or host not in _LOOPBACK_HOSTS:
        raise ValueError(f"Blocked non-loopback browser URL: {url}")

    sys_name = platform.system()
    try:
        if sys_name == "Darwin":
            subprocess.Popen(["open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        if os.name == "nt":
            os.startfile(url)  # type: ignore[attr-defined]
            return True
        if shutil.which("xdg-open"):
            subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
    except Exception:
        pass
    try:
        return bool(webbrowser.open(url, new=2))
    except Exception:
        return False


def _read_last_opened_ts(stamp_path: Path) -> float:
    try:
        if stamp_path.is_file():
            return float(stamp_path.read_text(encoding="utf-8").strip() or "0")
    except Exception:
        pass
    return 0.0


def _write_last_opened_ts(stamp_path: Path, ts: float) -> None:
    try:
        stamp_path.parent.mkdir(parents=True, exist_ok=True)
        stamp_path.write_text(f"{ts:.3f}\n", encoding="utf-8")
    except OSError:
        pass


def _try_coordinator_navigate(cfg: HarnessConfig, doc_id: str, page_num: int) -> bool:
    fn = send_coordinator_navigate
    if fn is None or fn is _imported_send_coordinator_navigate:
        try:
            from . import vault_ipc

            vault_fn = getattr(vault_ipc, "send_coordinator_navigate", None)
            if callable(vault_fn):
                fn = vault_fn
        except Exception:
            return False
    if not callable(fn):
        return False
    try:
        res = fn(cfg, doc_id, int(page_num or 0))
        if isinstance(res, dict):
            if "delivered" in res:
                return bool(res["delivered"])
            if "navigated" in res:
                return bool(res["navigated"])
            if "subscribers" in res:
                return bool(res.get("ok")) and int(res.get("subscribers") or 0) > 0
            return bool(res.get("ok"))
        return bool(res)
    except Exception:
        return False


def open_docvault_ui(
    cfg: HarnessConfig,
    *,
    doc_id: str = "",
    page_num: int = 0,
    force: bool = False,
    respect_cooldown: bool = True,
    start_server: bool = True,
) -> dict[str, Any]:
    """Ensure DocVault UI server is up (optional) and open the local UI URL with cooldown guard."""
    clean_doc = str(doc_id or "").strip()
    clean_page = int(page_num or 0)
    target_url = build_ui_url(cfg, doc_id=clean_doc, page_num=clean_page)
    if not force and not cfg.auto_open_ui:
        return {
            "ok": True,
            "opened": False,
            "url": target_url,
            "server_started": False,
            "already_running": is_ui_server_running(cfg, timeout=0.3),
            "reason": "disabled_in_config",
        }
    if not force and is_headless_or_test_env():
        return {
            "ok": True,
            "opened": False,
            "url": target_url,
            "server_started": False,
            "already_running": False,
            "reason": "headless_or_test",
        }

    stamp_path = cfg.logs_dir / ".ui_last_opened"
    already_running = is_ui_server_running(cfg, timeout=0.4)
    server_started = False
    server_running = already_running

    if already_running and respect_cooldown and not force and cfg.auto_open_ui_cooldown_sec > 0:
        elapsed = time.time() - _read_last_opened_ts(stamp_path)
        if elapsed < float(cfg.auto_open_ui_cooldown_sec):
            return {
                "ok": True,
                "opened": False,
                "url": target_url,
                "server_started": False,
                "already_running": True,
                "reason": "cooldown_active",
                "cooldown_remaining_sec": int(cfg.auto_open_ui_cooldown_sec - elapsed),
            }

    if not already_running and start_server:
        launch_res = ensure_ui_server_running(cfg)
        server_started = bool(launch_res.get("started"))
        already_running = bool(launch_res.get("already_running"))
        server_running = bool(launch_res.get("running"))
        if not server_running:
            return {
                "ok": False,
                "opened": False,
                "error": str(launch_res.get("error") or "Server failed to start"),
                "url": target_url,
                "server_started": server_started,
                "already_running": already_running,
                "reason": "server_start_failed",
            }

    if clean_doc and server_running:
        if _try_coordinator_navigate(cfg, clean_doc, clean_page):
            return {
                "ok": True,
                "opened": False,
                "navigated_in_tab": True,
                "url": target_url,
                "server_started": server_started,
                "already_running": already_running,
                "reason": "navigated_in_tab",
            }

    if is_headless_or_test_env():
        return {
            "ok": True,
            "opened": False,
            "url": target_url,
            "server_started": server_started,
            "already_running": already_running,
            "reason": "headless_or_test",
        }

    opened = open_url_in_browser(target_url)
    if opened:
        _write_last_opened_ts(stamp_path, time.time())
    return {
        "ok": True,
        "opened": opened,
        "url": target_url,
        "server_started": server_started,
        "already_running": already_running,
        "reason": "opened" if opened else "browser_open_failed",
    }


def _windows_known_desktop_dir() -> Path | None:
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class _GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", ctypes.c_uint32),
                ("Data2", ctypes.c_uint16),
                ("Data3", ctypes.c_uint16),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        # FOLDERID_Desktop = {B4BFCC3A-DB2C-424C-B029-7FE99A87C641}
        folder_id = _GUID(
            0xB4BFCC3A,
            0xDB2C,
            0x424C,
            (ctypes.c_ubyte * 8)(0xB0, 0x29, 0x7F, 0xE9, 0x9A, 0x87, 0xC6, 0x41),
        )
        shell32 = ctypes.windll.shell32  # type: ignore[attr-defined]
        ole32 = ctypes.windll.ole32  # type: ignore[attr-defined]
        shell32.SHGetKnownFolderPath.argtypes = [
            ctypes.POINTER(_GUID),
            wintypes.DWORD,
            wintypes.HANDLE,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        shell32.SHGetKnownFolderPath.restype = ctypes.c_long
        ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        ppsz_path = ctypes.c_void_p()
        hr = shell32.SHGetKnownFolderPath(ctypes.byref(folder_id), 0, None, ctypes.byref(ppsz_path))
        if hr == 0 and ppsz_path.value:
            try:
                raw_path = ctypes.wstring_at(ppsz_path.value)
                if raw_path:
                    cand = Path(raw_path).expanduser()
                    if cand.is_dir():
                        return cand.resolve()
            finally:
                ole32.CoTaskMemFree(ppsz_path)
    except Exception:
        return None
    return None


def _linux_xdg_desktop_dir(home: Path) -> Path | None:
    if shutil.which("xdg-user-dir"):
        try:
            proc = subprocess.run(["xdg-user-dir", "DESKTOP"], capture_output=True, text=True, timeout=2, check=False)
            raw = (proc.stdout or "").strip()
            if proc.returncode == 0 and raw:
                cand = Path(raw).expanduser()
                if cand != home and cand.is_dir():
                    return cand.resolve()
        except Exception:
            pass

    cfg_home = Path(os.environ.get("XDG_CONFIG_HOME") or (home / ".config"))
    user_dirs = cfg_home / "user-dirs.dirs"
    if user_dirs.is_file():
        try:
            for line in user_dirs.read_text(encoding="utf-8", errors="ignore").splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#") or not stripped.startswith("XDG_DESKTOP_DIR="):
                    continue
                val = stripped.split("=", 1)[1].strip().strip('"').strip("'")
                val = val.replace("${HOME}", str(home)).replace("$HOME", str(home))
                if val:
                    cand = Path(val).expanduser()
                    if cand != home and cand.is_dir():
                        return cand.resolve()
        except OSError:
            pass
    return None


def resolve_desktop_dir(override: Path | None = None) -> Path:
    """Resolve user Desktop directory across macOS, Linux, and Windows (incl. KnownFolder/XDG/OneDrive)."""
    if override is not None:
        return Path(override).expanduser().resolve()
    home = Path.home()
    if os.name == "nt":
        known = _windows_known_desktop_dir()
        if known is not None:
            return known
        candidates = [
            home / "Desktop",
            Path(os.environ.get("USERPROFILE", str(home))) / "Desktop",
            Path(os.environ.get("OneDrive", "")) / "Desktop" if os.environ.get("OneDrive") else None,
        ]
        for cand in candidates:
            if cand is not None and cand.is_dir():
                return cand.resolve()
    elif platform.system() == "Linux":
        xdg_dir = _linux_xdg_desktop_dir(home)
        if xdg_dir is not None:
            return xdg_dir
    return (home / "Desktop").resolve()


def _shortcut_candidates(desktop: Path, sys_name: str) -> tuple[tuple[Path, str], ...]:
    if sys_name == "Darwin":
        return ((desktop / "DocVault.app", "smart"), (desktop / "DocVault.webloc", "url"))
    if sys_name == "Windows":
        return ((desktop / "DocVault.lnk", "smart"), (desktop / "DocVault.url", "url"))
    return ((desktop / "DocVault.desktop", "smart"),)


def get_desktop_shortcut_status(
    cfg: HarnessConfig,
    *,
    desktop_dir: Path | None = None,
    system_name: str | None = None,
) -> dict[str, Any]:
    """Return existence, mode, path, and icon path of the DocVault Desktop shortcut."""
    sys_name = system_name or platform.system()
    desktop = resolve_desktop_dir(desktop_dir)
    icons = ensure_brand_icons(cfg)
    icon_key = "icns" if sys_name == "Darwin" else ("ico" if sys_name == "Windows" else "png")

    for cand, mode in _shortcut_candidates(desktop, sys_name):
        if cand.exists():
            if sys_name == "Linux" and cand.is_file():
                txt = cand.read_text(encoding="utf-8", errors="ignore")
                if "--launch" not in txt:
                    mode = "url"
            return {
                "exists": True,
                "path": str(cand),
                "platform": sys_name,
                "mode": mode,
                "icon_path": str(icons[icon_key]),
            }

    default_path, default_mode = _shortcut_candidates(desktop, sys_name)[0]
    return {
        "exists": False,
        "path": str(default_path),
        "platform": sys_name,
        "mode": default_mode,
        "icon_path": str(icons[icon_key]),
    }


def _sh_single_quote(val: str) -> str:
    return "'" + val.replace("'", "'\"'\"'") + "'"


def create_desktop_shortcut(
    cfg: HarnessConfig,
    *,
    desktop_dir: Path | None = None,
    mode: str = "smart",
    system_name: str | None = None,
) -> dict[str, Any]:
    """Create a branded DocVault launcher or URL shortcut on the OS Desktop."""
    sys_name = system_name or platform.system()
    clean_mode = "url" if str(mode or "smart").strip().lower() == "url" else "smart"
    desktop = resolve_desktop_dir(desktop_dir)
    desktop.mkdir(parents=True, exist_ok=True)
    icons = ensure_brand_icons(cfg, force=True)
    base_url = ui_base_url(cfg)
    py_bin = _resolve_launcher_python(cfg.root_dir, prefer_windowless=(sys_name == "Windows"))

    if sys_name == "Darwin":
        app_path = desktop / "DocVault.app"
        webloc_path = desktop / "DocVault.webloc"
        if clean_mode == "url":
            if app_path.exists():
                shutil.rmtree(app_path, ignore_errors=True)
            webloc_bytes = plistlib.dumps({"URL": base_url}, fmt=plistlib.FMT_XML)
            webloc_path.write_bytes(webloc_bytes)
            created_path = webloc_path
        else:
            webloc_path.unlink(missing_ok=True)
            contents = app_path / "Contents"
            macos_dir = contents / "MacOS"
            res_dir = contents / "Resources"
            macos_dir.mkdir(parents=True, exist_ok=True)
            res_dir.mkdir(parents=True, exist_ok=True)

            shutil.copy2(icons["icns"], res_dir / "DocVault.icns")
            plist_data = {
                "CFBundleName": "DocVault",
                "CFBundleDisplayName": "DocVault",
                "CFBundleIdentifier": "local.docvault.launcher",
                "CFBundleVersion": __version__,
                "CFBundleShortVersionString": __version__,
                "CFBundleExecutable": "DocVault",
                "CFBundleIconFile": "DocVault",
                "CFBundlePackageType": "APPL",
                "LSUIElement": True,
            }
            (contents / "Info.plist").write_bytes(plistlib.dumps(plist_data, fmt=plistlib.FMT_XML))
            launcher_sh = macos_dir / "DocVault"
            root_q = _sh_single_quote(str(cfg.root_dir))
            py_q = _sh_single_quote(str(py_bin))
            logs_q = _sh_single_quote(str(cfg.logs_dir))
            launcher_sh.write_text(
                "#!/usr/bin/env bash\n"
                f"if [ ! -d {root_q} ] || [ ! -x {py_q} ]; then\n"
                '  osascript -e \'display alert "DocVault" message "DocVault folder was moved or renamed. Run ./install.sh in the new folder to refresh the Desktop shortcut." as critical\' >/dev/null 2>&1 || true\n'
                "  exit 1\n"
                "fi\n"
                f"cd {root_q} || exit 1\n"
                f"mkdir -p {logs_q} && chmod 700 {logs_q} 2>/dev/null || true\n"
                f"export PYTHONUTF8=1 PYTHONPATH={root_q} LITEPARSE_MODEL_DIR={_sh_single_quote(str(cfg.ocria_cache_dir))}\n"
                f"{py_q} -m src.desktop_integration --launch >>{logs_q}/launcher_bg.log 2>&1 &\n",
                encoding="utf-8",
            )
            os.chmod(launcher_sh, 0o755)
            now = time.time()
            os.utime(app_path, (now, now))
            lsreg = Path(
                "/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
            )
            if lsreg.is_file() and desktop_dir is None:
                try:
                    subprocess.run([str(lsreg), "-f", str(app_path)], capture_output=True, timeout=5, check=False)
                except Exception:
                    pass
            created_path = app_path
        icon_used = icons["icns"]

    elif sys_name == "Windows":
        lnk_path = desktop / "DocVault.lnk"
        url_path = desktop / "DocVault.url"
        url_content = (
            "[InternetShortcut]\r\n"
            f"URL={base_url}/\r\n"
            f"IconFile={icons['ico']}\r\n"
            "IconIndex=0\r\n"
        )
        created_path = url_path
        if clean_mode == "url":
            lnk_path.unlink(missing_ok=True)
            url_path.write_text(url_content, encoding="utf-8")
        else:
            url_path.unlink(missing_ok=True)
            created_lnk = False
            if os.name == "nt":
                ps_script = (
                    "$sh = New-Object -ComObject WScript.Shell; "
                    "$sc = $sh.CreateShortcut($env:DV_LNK_PATH); "
                    "$sc.TargetPath = $env:DV_TARGET_PY; "
                    "$sc.Arguments = '-m src.desktop_integration --launch'; "
                    "$sc.WorkingDirectory = $env:DV_ROOT_DIR; "
                    "$sc.IconLocation = ($env:DV_ICO_PATH + ',0'); "
                    "$sc.WindowStyle = 7; "
                    "$sc.Description = 'DocVault Local Document Archive'; "
                    "$sc.Save()"
                )
                env = os.environ.copy()
                env["DV_LNK_PATH"] = str(lnk_path)
                env["DV_TARGET_PY"] = str(py_bin)
                env["DV_ROOT_DIR"] = str(cfg.root_dir)
                env["DV_ICO_PATH"] = str(icons["ico"])
                proc = subprocess.run(
                    ["powershell", "-NoProfile", "-Command", ps_script],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
                if proc.returncode == 0 and lnk_path.is_file():
                    created_lnk = True
                    created_path = lnk_path
            if not created_lnk:
                url_path.write_text(url_content, encoding="utf-8")
                created_path = url_path
                clean_mode = "url"
        icon_used = icons["ico"]

    else:
        desktop_file = desktop / "DocVault.desktop"
        if clean_mode == "url":
            exec_cmd = f"xdg-open {base_url}/"
        else:
            py_str = str(py_bin)
            if any(ch.isspace() for ch in py_str) or '"' in py_str:
                escaped_py = py_str.replace("\\", "\\\\").replace('"', '\\"')
                py_exec = f'"{escaped_py}"'
            else:
                py_exec = py_str
            exec_cmd = f"{py_exec} -m src.desktop_integration --launch"
        exec_cmd = exec_cmd.replace("%", "%%")
        desktop_file.write_text(
            "[Desktop Entry]\n"
            "Version=1.0\n"
            "Type=Application\n"
            "Name=DocVault\n"
            "Comment=Local Document Archive & AI Memory\n"
            f"Path={cfg.root_dir}\n"
            f"Exec={exec_cmd}\n"
            f"Icon={icons['png']}\n"
            "Terminal=false\n"
            "Categories=Utility;Office;\n",
            encoding="utf-8",
        )
        try:
            os.chmod(desktop_file, 0o755)
        except OSError:
            pass
        created_path = desktop_file
        icon_used = icons["png"]

    return {
        "ok": True,
        "path": str(created_path),
        "platform": sys_name,
        "mode": clean_mode,
        "url": base_url + "/",
        "icon_path": str(icon_used),
    }


def _show_native_error_alert(title: str, message: str) -> None:
    if is_headless_or_test_env():
        return
    sys_name = platform.system()
    clean_title = str(title or "DocVault")
    clean_msg = str(message or "Unknown error")
    try:
        if sys_name == "Darwin":
            subprocess.run(
                [
                    "osascript",
                    "-e",
                    "on run argv\ndisplay alert (item 1 of argv) message (item 2 of argv) as critical\nend run",
                    clean_title,
                    clean_msg,
                ],
                capture_output=True,
                timeout=15,
                check=False,
            )
        elif os.name == "nt":
            import ctypes

            ctypes.windll.user32.MessageBoxW(0, clean_msg, clean_title, 0x10)  # type: ignore[attr-defined]
        else:
            if shutil.which("notify-send"):
                subprocess.run(
                    ["notify-send", "--urgency=critical", clean_title, clean_msg],
                    capture_output=True,
                    timeout=5,
                    check=False,
                )
            elif shutil.which("zenity"):
                subprocess.run(
                    ["zenity", "--error", f"--title={clean_title}", f"--text={clean_msg}"],
                    capture_output=True,
                    timeout=10,
                    check=False,
                )
    except Exception:
        pass


def main() -> None:
    ap = argparse.ArgumentParser(description="DocVault desktop shortcut & Web UI launcher")
    ap.add_argument("--config", type=str, default="", help="Optional path to config.toml")
    ap.add_argument("--launch", action="store_true", help="Ensure server is running and open Web UI")
    ap.add_argument("--create-shortcut", action="store_true", help="Create DocVault shortcut on Desktop")
    ap.add_argument("--mode", choices=("smart", "url"), default="smart", help="Desktop shortcut mode")
    ap.add_argument("--desktop-dir", type=str, default="", help="Optional override Desktop directory")
    ap.add_argument("--icons-only", action="store_true", help="Generate data/icons/* brand assets only")
    args = ap.parse_args()

    if args.launch:
        os.environ["PYTHONUTF8"] = "1"
        os.environ.setdefault("PYTHONPATH", str(Path(__file__).resolve().parent.parent))
        try:
            cfg = HarnessConfig.load(Path(args.config) if args.config else None)
            cfg.ensure_directories()
            os.environ["PYTHONPATH"] = str(cfg.root_dir)
            os.environ.setdefault("LITEPARSE_MODEL_DIR", str(cfg.ocria_cache_dir))
            res = open_docvault_ui(cfg, force=True, respect_cooldown=False, start_server=True)
        except Exception as exc:
            err_msg = str(exc)
            print(json.dumps({"ok": False, "opened": False, "error": err_msg}, ensure_ascii=False, indent=2))
            _show_native_error_alert("DocVault", err_msg)
            sys.exit(1)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        if not res.get("ok") or (not res.get("opened") and not res.get("navigated_in_tab") and res.get("reason") != "headless_or_test"):
            err_msg = str(res.get("error") or res.get("reason") or "Failed to launch DocVault Web UI")
            _show_native_error_alert("DocVault", err_msg)
            if not res.get("ok"):
                sys.exit(1)
        return

    cfg = HarnessConfig.load(Path(args.config) if args.config else None)
    cfg.ensure_directories()

    if args.icons_only:
        icons = ensure_brand_icons(cfg, force=True)
        print(json.dumps({k: str(v) for k, v in icons.items()}, ensure_ascii=False, indent=2))
        return

    if args.create_shortcut:
        ddir = Path(args.desktop_dir) if args.desktop_dir else None
        res = create_desktop_shortcut(cfg, desktop_dir=ddir, mode=args.mode)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    ap.print_help()


if __name__ == "__main__":
    main()
