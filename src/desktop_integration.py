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

from .config import HarnessConfig

_ASSET_SVG_PATH = Path(__file__).resolve().parent.parent / "assets" / "docvault-icon.svg"
_FALLBACK_ICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="64" height="64">'
    '<defs><linearGradient id="dvBg" x1="0" y1="0" x2="1" y2="1">'
    '<stop offset="0%" stop-color="#1d4ed8"/>'
    '<stop offset="100%" stop-color="#2563eb"/>'
    "</linearGradient></defs>"
    '<rect width="64" height="64" rx="14" fill="url(#dvBg)"/>'
    '<path d="M17 12h20l11 11v27a3 3 0 0 1-3 3H17a3 3 0 0 1-3-3V15a3 3 0 0 1 3-3z" fill="#ffffff"/>'
    '<path d="M37 12v9a2 2 0 0 0 2 2h9z" fill="#dbeafe"/>'
    '<path d="M37 12v9a2 2 0 0 0 2 2h9" fill="none" stroke="#93c5fd" stroke-width="1.5" stroke-linejoin="round"/>'
    '<path fill="#1d4ed8" fill-rule="evenodd" d="M19.5 25h4.3a6.2 7.5 0 0 1 0 15h-4.3V25zm2.7 2.4v10.2h1.6a3.4 5.1 0 0 0 0-10.2h-1.6z"/>'
    '<path fill="#1d4ed8" d="M32 25h2.9l2.6 10.8L40.1 25H43l-4 15h-3L32 25z"/>'
    '<rect x="19.5" y="44.5" width="23" height="3.2" rx="1.6" fill="#60a5fa"/>'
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
    """Render the hybrid DocVault icon cleanly without relying on system fonts."""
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

    # White folded document sheet matching SVG M17 12h20l11 11v27a3 3 0 0 1-3 3H17a3 3 0 0 1-3-3V15a3 3 0 0 1 3-3z
    white = (255, 255, 255, 255)
    fold_fill = (219, 234, 254, 255)  # #dbeafe
    fold_line = (147, 197, 253, 255)  # #93c5fd
    accent_dark = (29, 78, 216, 255)  # #1d4ed8
    accent_light = (96, 165, 250, 255)  # #60a5fa

    sheet_mask = Image.new("L", (work, work), 0)
    smdraw = ImageDraw.Draw(sheet_mask)
    smdraw.rounded_rectangle(
        [(round(14 * s), round(12 * s)), (round(48 * s), round(53 * s))],
        radius=max(1, round(3 * s)),
        fill=255,
    )
    # Cut off the top-right triangle along the exact diagonal (37,12) -> (48,23)
    smdraw.polygon(
        [(round(36 * s), round(11 * s)), (round(49 * s), round(11 * s)), (round(49 * s), round(24 * s))],
        fill=0,
    )
    white_layer = Image.new("RGBA", (work, work), white)
    img.paste(white_layer, (0, 0), sheet_mask)

    # Folded corner triangle + crease (exact flush against sheet edge)
    draw.polygon(
        [(round(37 * s), round(12 * s)), (round(37 * s), round(23 * s)), (round(48 * s), round(23 * s))],
        fill=fold_fill,
    )
    lw = max(1, round(1.4 * s))
    draw.line(
        [(round(37 * s), round(12.3 * s)), (round(37 * s), round(23 * s)), (round(47.7 * s), round(23 * s))],
        fill=fold_line,
        width=lw,
    )

    # Vector monogram "D" matching SVG arc bounds (x=19.5..30.0, y=25..40)
    draw.rectangle([(19.5 * s, 25 * s), (23.8 * s, 40 * s)], fill=accent_dark)
    draw.chord(
        [(17.6 * s, 25 * s), (30.0 * s, 40 * s)],
        start=270,
        end=90,
        fill=accent_dark,
    )
    draw.rectangle([(22.2 * s, 27.4 * s), (23.8 * s, 37.6 * s)], fill=white)
    draw.chord(
        [(20.4 * s, 27.4 * s), (27.2 * s, 37.6 * s)],
        start=270,
        end=90,
        fill=white,
    )
    # Restore clean vertical inner spine edge
    draw.rectangle([(19.5 * s, 25 * s), (22.2 * s, 40 * s)], fill=accent_dark)

    # Vector monogram "V" matching SVG polygon
    v_poly = [
        (32.0 * s, 25.0 * s),
        (34.9 * s, 25.0 * s),
        (37.5 * s, 35.8 * s),
        (40.1 * s, 25.0 * s),
        (43.0 * s, 25.0 * s),
        (39.0 * s, 40.0 * s),
        (36.0 * s, 40.0 * s),
    ]
    draw.polygon(v_poly, fill=accent_dark)

    # Bottom accent bar
    draw.rounded_rectangle(
        [(19.5 * s, 44.5 * s), (42.5 * s, 47.7 * s)],
        radius=max(1, round(1.6 * s)),
        fill=accent_light,
    )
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


def is_ui_server_running(cfg: HarnessConfig, *, timeout: float = 0.5) -> bool:
    """Return True if DocVault Web UI HTTP server is responding (including 423 locked)."""
    url = f"{ui_base_url(cfg)}/api/status"
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status) in {200, 423}
    except urllib.error.HTTPError as exc:
        return int(exc.code) == 423
    except Exception:
        return False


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


def ensure_ui_server_running(cfg: HarnessConfig, *, wait_timeout: float = 12.0) -> dict[str, Any]:
    """Start `src.launcher` detached in background if port is not already listening."""
    if is_ui_server_running(cfg, timeout=0.4):
        return {"running": True, "already_running": True, "started": False}

    cfg.logs_dir.mkdir(parents=True, exist_ok=True)
    py_bin = _resolve_launcher_python(cfg.root_dir, prefer_windowless=True)
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONPATH"] = str(cfg.root_dir)
    env.setdefault("LITEPARSE_MODEL_DIR", str(cfg.ocria_cache_dir))

    log_file = cfg.logs_dir / "launcher_bg.log"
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
            kwargs["stdout"] = lf
            kwargs["stderr"] = lf
            subprocess.Popen([str(py_bin), "-m", "src.launcher"], **kwargs)
    except Exception as exc:
        return {"running": False, "already_running": False, "started": False, "error": str(exc)}

    deadline = time.monotonic() + max(1.0, float(wait_timeout))
    while time.monotonic() < deadline:
        if is_ui_server_running(cfg, timeout=0.4):
            return {"running": True, "already_running": False, "started": True}
        time.sleep(0.25)

    return {"running": False, "already_running": False, "started": True, "error": "Timed out waiting for DocVault server"}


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
    target_url = build_ui_url(cfg, doc_id=doc_id, page_num=page_num)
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


def resolve_desktop_dir(override: Path | None = None) -> Path:
    """Resolve user Desktop directory across macOS, Linux, and Windows (incl. OneDrive fallback)."""
    if override is not None:
        return Path(override).expanduser().resolve()
    home = Path.home()
    if os.name == "nt":
        candidates = [
            home / "Desktop",
            Path(os.environ.get("USERPROFILE", str(home))) / "Desktop",
            Path(os.environ.get("OneDrive", "")) / "Desktop" if os.environ.get("OneDrive") else None,
        ]
        for cand in candidates:
            if cand is not None and cand.is_dir():
                return cand.resolve()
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
                "CFBundleVersion": "1.0.0",
                "CFBundleShortVersionString": "1.0",
                "CFBundleExecutable": "DocVault",
                "CFBundleIconFile": "DocVault",
                "CFBundlePackageType": "APPL",
                "LSUIElement": True,
            }
            (contents / "Info.plist").write_bytes(plistlib.dumps(plist_data, fmt=plistlib.FMT_XML))
            launcher_sh = macos_dir / "DocVault"
            launcher_sh.write_text(
                "#!/usr/bin/env bash\n"
                f"cd {_sh_single_quote(str(cfg.root_dir))} || exit 1\n"
                f"export PYTHONUTF8=1 PYTHONPATH={_sh_single_quote(str(cfg.root_dir))} LITEPARSE_MODEL_DIR={_sh_single_quote(str(cfg.ocria_cache_dir))}\n"
                f"{_sh_single_quote(str(py_bin))} -m src.desktop_integration --launch >/dev/null 2>&1 &\n",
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
            exec_cmd = f"{py_bin} -m src.desktop_integration --launch"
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


def main() -> None:
    ap = argparse.ArgumentParser(description="DocVault desktop shortcut & Web UI launcher")
    ap.add_argument("--config", type=str, default="", help="Optional path to config.toml")
    ap.add_argument("--launch", action="store_true", help="Ensure server is running and open Web UI")
    ap.add_argument("--create-shortcut", action="store_true", help="Create DocVault shortcut on Desktop")
    ap.add_argument("--mode", choices=("smart", "url"), default="smart", help="Desktop shortcut mode")
    ap.add_argument("--desktop-dir", type=str, default="", help="Optional override Desktop directory")
    ap.add_argument("--icons-only", action="store_true", help="Generate data/icons/* brand assets only")
    args = ap.parse_args()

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

    if args.launch:
        res = open_docvault_ui(cfg, force=True, respect_cooldown=False, start_server=True)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    ap.print_help()


if __name__ == "__main__":
    main()
