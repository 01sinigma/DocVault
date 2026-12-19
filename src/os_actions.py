"""Cross-platform helpers to open archived documents in native desktop apps or reveal them in Finder/Explorer."""

from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any


def resolve_safe_user_file(
    cfg: Any,
    passport: dict[str, Any],
    prefer: str = "archive",
    allow_fallback: bool = True,
) -> Path | None:
    """Resolve existing user-visible file in data/archive/ or data/originals/ strictly inside cfg.root_dir."""
    from .config import resolve_path

    root_res = cfg.root_dir.resolve()
    allowed_bases = (cfg.archive_dir.resolve(), cfg.originals_dir.resolve())
    pref = str(prefer).lower()
    if pref == "original":
        keys: tuple[str, ...] = ("original_path", "archive_path") if allow_fallback else ("original_path",)
    else:
        keys = ("archive_path", "original_path") if allow_fallback else ("archive_path",)
    for key in keys:
        rel = str(passport.get(key) or "").strip()
        if not rel:
            continue
        cand = resolve_path(rel, cfg.root_dir).resolve()
        if cand.is_relative_to(root_res) and any(cand.is_relative_to(b) for b in allowed_bases) and cand.is_file():
            return cand
    return None


def _spawn_detached(cmd: list[str]) -> None:
    """Spawn a detached OS helper process and reap its exit status in a background thread."""
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0)
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)
    threading.Thread(target=proc.wait, name="dv-os-reap", daemon=True).start()


def _win_reveal_shell32(target: Path) -> bool:
    """Reveal an item in Windows Explorer safely via SHOpenFolderAndSelectItems (handles commas/special chars)."""
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return False
    shell32 = getattr(windll, "shell32", None)
    ole32 = getattr(windll, "ole32", None)
    if shell32 is None or ole32 is None:
        return False

    co_init_hr = -1
    pidl = None
    try:
        co_init_hr = int(ole32.CoInitialize(None))
        shell32.ILCreateFromPathW.argtypes = [ctypes.c_wchar_p]
        shell32.ILCreateFromPathW.restype = ctypes.c_void_p
        shell32.SHOpenFolderAndSelectItems.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_void_p,
            ctypes.c_ulong,
        ]
        shell32.SHOpenFolderAndSelectItems.restype = ctypes.c_long
        shell32.ILFree.argtypes = [ctypes.c_void_p]
        shell32.ILFree.restype = None

        pidl = shell32.ILCreateFromPathW(str(target))
        if not pidl:
            return False
        hr = int(shell32.SHOpenFolderAndSelectItems(pidl, 0, None, 0))
        return hr >= 0
    except Exception:
        return False
    finally:
        if pidl:
            try:
                shell32.ILFree(pidl)
            except Exception:
                pass
        if co_init_hr in (0, 1):
            try:
                ole32.CoUninitialize()
            except Exception:
                pass


def open_file_natively(path: Path) -> dict[str, Any]:
    """Open a local file using the OS default desktop application."""
    target = path.resolve()
    if not target.is_file():
        return {"ok": False, "error": f"Файл не найден: {target}"}
    try:
        if sys.platform.startswith("win") or os.name == "nt":
            os.startfile(str(target))  # type: ignore[attr-defined]
            return {"ok": True, "action": "os.startfile", "path": str(target)}
        if sys.platform == "darwin":
            _spawn_detached(["open", str(target)])
            return {"ok": True, "action": "open", "path": str(target)}
        _spawn_detached(["xdg-open", str(target)])
        return {"ok": True, "action": "xdg-open", "path": str(target)}
    except (OSError, FileNotFoundError) as exc:
        return {"ok": False, "error": str(exc)}


def reveal_file_in_os(path: Path) -> dict[str, Any]:
    """Open the containing folder and highlight the file in Finder (macOS), Explorer (Windows), or file manager (Linux)."""
    target = path.resolve()
    if not target.exists():
        return {"ok": False, "error": f"Файл не найден: {target}"}
    try:
        if sys.platform.startswith("win") or os.name == "nt":
            target_str = str(target)
            if any(ch in target_str for ch in (",", '"', "&", "^", "%", ";")):
                if _win_reveal_shell32(target):
                    return {"ok": True, "action": "shell32_select", "path": target_str}
            # explorer requires '/select,<path>' as one argument without space after comma
            _spawn_detached(["explorer", f"/select,{target_str}"])
            return {"ok": True, "action": "explorer_select", "path": target_str}
        if sys.platform == "darwin":
            _spawn_detached(["open", "-R", str(target)])
            return {"ok": True, "action": "open_reveal", "path": str(target)}
        _spawn_detached(["xdg-open", str(target.parent)])
        return {"ok": True, "action": "xdg-open-dir", "path": str(target.parent)}
    except (OSError, FileNotFoundError) as exc:
        return {"ok": False, "error": str(exc)}


def pick_folder_dialog(prompt: str = "Select folder to watch") -> dict[str, Any]:
    """Open native OS folder picker dialog and return {ok, path} or {ok: False, cancelled: True}."""
    safe_prompt = str(prompt or "Select folder to watch").replace('"', "'").replace("\n", " ")[:120]
    try:
        if sys.platform == "darwin":
            script = f'POSIX path of (choose folder with prompt "{safe_prompt}")'
            proc = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
                check=False,
            )
            if proc.returncode != 0:
                stderr = (proc.stderr or "").lower()
                if "cancel" in stderr or "-128" in stderr:
                    return {"ok": False, "cancelled": True}
                return {"ok": False, "error": (proc.stderr or "Folder dialog failed").strip()}
            chosen = (proc.stdout or "").strip().rstrip("/")
            if not chosen:
                return {"ok": False, "cancelled": True}
            return {"ok": True, "path": chosen}

        if sys.platform.startswith("win") or os.name == "nt":
            ps_cmd = (
                "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new(); "
                "Add-Type -AssemblyName System.Windows.Forms; "
                "$dlg = New-Object System.Windows.Forms.FolderBrowserDialog; "
                f"$dlg.Description = '{safe_prompt.replace(chr(39), chr(39)*2)}'; "
                "$dlg.ShowNewFolderButton = $false; "
                "if ($dlg.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $dlg.SelectedPath }"
            )
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-STA", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
                check=False,
            )
            if proc.returncode != 0:
                return {"ok": False, "error": (proc.stderr or "Folder dialog failed").strip()}
            chosen = (proc.stdout or "").strip()
            if not chosen:
                return {"ok": False, "cancelled": True}
            return {"ok": True, "path": chosen}

        if shutil.which("zenity"):
            proc = subprocess.run(
                ["zenity", "--file-selection", "--directory", f"--title={safe_prompt}"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
                check=False,
            )
            if proc.returncode != 0:
                return {"ok": False, "cancelled": True}
            chosen = (proc.stdout or "").strip()
            return {"ok": True, "path": chosen} if chosen else {"ok": False, "cancelled": True}

        if shutil.which("kdialog"):
            proc = subprocess.run(
                ["kdialog", "--getexistingdirectory", str(Path.home()), "--title", safe_prompt],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
                check=False,
            )
            if proc.returncode != 0:
                return {"ok": False, "cancelled": True}
            chosen = (proc.stdout or "").strip()
            return {"ok": True, "path": chosen} if chosen else {"ok": False, "cancelled": True}

        try:
            import tkinter as tk
            from tkinter import filedialog

            root = tk.Tk()
            root.withdraw()
            try:
                root.attributes("-topmost", True)
            except Exception:
                pass
            chosen = filedialog.askdirectory(title=safe_prompt)
            root.destroy()
            return {"ok": True, "path": str(chosen)} if chosen else {"ok": False, "cancelled": True}
        except Exception as exc:
            return {"ok": False, "error": f"No graphical folder picker available: {exc}"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "cancelled": True, "error": "Folder dialog timed out"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
