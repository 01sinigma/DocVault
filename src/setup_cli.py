"""Cross-platform setup, diagnostics, MCP registration, and maintenance CLI for DocVault."""

from __future__ import annotations

import argparse
import base64
import importlib.util
import json
import os
import platform
import shutil
import sqlite3
import stat
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib  # type: ignore[no-redef]

import tomlkit

ROOT_DIR = Path(__file__).resolve().parent.parent

from .config import ROOT_DIR as _CFG_ROOT, HarnessConfig, detect_cloud_sync_path
from .crypto_vault import VaultKeyError, ensure_or_init_master_key, resolve_runtime_db_path, seal_active_vault_session
from .desktop_integration import create_desktop_shortcut, get_desktop_shortcut_status
from .i18n import SUPPORTED_LOCALES
from .i18n import t as i18n_t
from .updater import apply_safe_github_update, check_github_updates


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _print(msg: str) -> None:
    try:
        print(msg, flush=True)
    except UnicodeEncodeError:
        sys.stdout.buffer.write((msg + "\n").encode("utf-8", errors="replace"))
        sys.stdout.flush()


def _venv_python(root: Path | None = None) -> str:
    base = root or ROOT_DIR
    if os.name == "nt":
        candidates = [
            base / ".venv-win" / "Scripts" / "python.exe",
            base / ".venv" / "Scripts" / "python.exe",
        ]
    elif sys.platform == "darwin":
        candidates = [
            base / ".venv-mac" / "bin" / "python",
            base / ".venv" / "bin" / "python",
        ]
    else:
        candidates = [
            base / ".venv-linux" / "bin" / "python",
            base / ".venv" / "bin" / "python",
        ]
    for p in candidates:
        if p.is_file():
            return str(p)
    return sys.executable


def _ocria_models_present(cache_dir: Path) -> bool:
    for base in (cache_dir, cache_dir / "ocria-nano"):
        if base.is_dir() and any(
            p.is_file() and p.suffix in {".onnx", ".json", ".txt"} and p.stat().st_size > 0
            for p in base.rglob("*")
        ):
            return True
    return False


def _ocria_runtime_present(cache_dir: Path) -> bool:
    sys_name = platform.system().lower()
    if sys_name.startswith("darwin"):
        expected_suffix = ".dylib"
    elif sys_name.startswith("win"):
        expected_suffix = ".dll"
    else:
        expected_suffix = ".so"

    for base in (cache_dir, cache_dir / "ocria-nano"):
        if base.is_dir() and any(
            p.is_file() and (p.suffix in {".dll", ".so", ".dylib"} or "onnxruntime" in p.name.lower())
            for p in base.rglob("*")
        ):
            # Also check matching OS library if standard suffixes exist
            typed = [p for p in base.rglob("*") if p.is_file() and p.suffix == expected_suffix and p.stat().st_size > 0]
            if typed or any(p.is_file() and "onnxruntime" in p.name.lower() for p in base.rglob("*")):
                return True
    return False


def _check_ocria_runtime_arch(cache_dir: Path) -> tuple[bool, str]:
    """Verify binary header matches host OS and architecture when native onnxruntime lib is on disk."""
    sys_name = platform.system().lower()
    mach = platform.machine().lower()
    target_lib: Path | None = None
    if sys_name.startswith("darwin"):
        wanted = "libonnxruntime.dylib"
    elif sys_name.startswith("win"):
        wanted = "onnxruntime.dll"
    else:
        wanted = "libonnxruntime.so"

    for base in (cache_dir, cache_dir / "ocria-nano"):
        if not base.is_dir():
            continue
        for cand in base.rglob(wanted):
            if cand.is_file() and cand.stat().st_size > 1024:
                target_lib = cand
                break
        if target_lib:
            break

    if target_lib is None:
        return False, f"Native {wanted} not found in {cache_dir}"

    try:
        head = target_lib.read_bytes()[:32]
    except OSError as exc:
        return False, str(exc)

    if sys_name.startswith("darwin"):
        # Mach-O 64 LE (cf fa ed fe), BE (fe ed fa cf), or universal fat binary (ca fe ba be / cf fa ed fe)
        if head[:4] in {b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xcf", b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca"}:
            return True, f"Mach-O OK ({mach})"
        return False, f"Invalid Mach-O header in {target_lib.name}"
    if sys_name.startswith("win"):
        if head[:2] == b"MZ":
            return True, f"PE/DLL OK ({mach})"
        return False, f"Invalid Windows DLL header in {target_lib.name}"
    if head[:4] == b"\x7fELF":
        return True, f"ELF OK ({mach})"
    return False, f"Invalid ELF header in {target_lib.name}"


def _pull_ocria_nano(cache_dir: Path, *, offline: bool = False) -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    os.environ["LITEPARSE_MODEL_DIR"] = str(cache_dir)
    if _ocria_models_present(cache_dir) and _ocria_runtime_present(cache_dir):
        _print(f"[setup] OCRia-nano already cached at {cache_dir}")
        return
    if offline:
        raise RuntimeError(f"Offline mode and OCRia-nano weights missing in {cache_dir}")
    _print(f"[setup] Downloading OCRia-nano into {cache_dir} ...")
    prev_dir = os.environ.get("LITEPARSE_MODEL_DIR")
    os.environ["LITEPARSE_MODEL_DIR"] = str(cache_dir)
    try:
        from liteparse import models

        models.pull("ocria-nano", quiet=False)
    finally:
        if prev_dir is not None:
            os.environ["LITEPARSE_MODEL_DIR"] = prev_dir


def _pull_embedder(model_name: str, cache_dir: Path, *, offline: bool = False) -> int:
    from .embedder import LocalEmbedder

    cache_dir.mkdir(parents=True, exist_ok=True)
    has_files = any(cache_dir.rglob("*.onnx"))
    if offline and not has_files:
        raise RuntimeError(f"Offline mode and embedder weights missing in {cache_dir}")
    if offline:
        os.environ["HF_HUB_OFFLINE"] = "1"
    _print(f"[setup] Loading/downloading embedder {model_name} in {cache_dir} ...")
    emb = LocalEmbedder(model_name=model_name, cache_dir=cache_dir)
    vec = emb.embed_query("тест работоспособности DocVault")
    return int(len(vec))


def _pull_reranker(cfg: HarnessConfig, *, offline: bool = False) -> bool:
    if not cfg.reranker_enabled:
        return True
    from .reranker import LocalReranker

    cfg.reranker_cache_dir.mkdir(parents=True, exist_ok=True)
    rer = LocalReranker(
        enabled=True,
        backend=cfg.reranker_backend,
        model_name=cfg.reranker_model_name,
        cache_dir=cfg.reranker_cache_dir,
        llama_url=cfg.reranker_llama_url,
        allow_download=not offline,
    )
    if rer.is_cached():
        return True
    if offline:
        return False
    return bool(rer.download_weights())


def client_mcp_paths() -> dict[str, Path]:
    home = Path.home()
    sys_name = platform.system().lower()
    if sys_name.startswith("darwin"):
        claude_desktop = home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
        windsurf_cfg = home / ".codeium" / "windsurf" / "mcp_config.json"
        vscode_cfg = home / "Library" / "Application Support" / "Code" / "User" / "mcp.json"
    elif sys_name.startswith("win"):
        appdata = Path(os.environ.get("APPDATA", str(home / "AppData" / "Roaming")))
        claude_desktop = appdata / "Claude" / "claude_desktop_config.json"
        windsurf_cfg = home / ".codeium" / "windsurf" / "mcp_config.json"
        vscode_cfg = appdata / "Code" / "User" / "mcp.json"
    else:
        claude_desktop = home / ".config" / "Claude" / "claude_desktop_config.json"
        windsurf_cfg = home / ".codeium" / "windsurf" / "mcp_config.json"
        vscode_cfg = home / ".config" / "Code" / "User" / "mcp.json"
    return {
        "antigravity": home / ".gemini" / "config" / "mcp_config.json",
        "cursor": home / ".cursor" / "mcp.json",
        "claude-desktop": claude_desktop,
        "windsurf": windsurf_cfg,
        "codex": home / ".codex" / "config.toml",
        "claude-code": home / ".claude.json",
        "vscode": vscode_cfg,
    }


def _build_mcp_server_entry(
    cfg: HarnessConfig,
    *,
    include_cwd: bool = False,
    allow_local_only: bool = False,  # Deprecated no-op kept for caller signature stability
) -> dict[str, Any]:
    _ = allow_local_only
    # IMPORTANT: Never store HARNESS_MASTER_KEY or secrets in generated .mcp.json files.
    entry: dict[str, Any] = {
        "command": _venv_python(cfg.root_dir),
        "args": ["-m", "src.mcp_server"],
        "env": {
            "PYTHONUTF8": "1",
            "PYTHONPATH": str(cfg.root_dir),
            "LITEPARSE_MODEL_DIR": str(cfg.ocria_cache_dir),
        },
    }
    if include_cwd:
        entry["cwd"] = str(cfg.root_dir)
    return entry


def _toml_server_table(server_entry: dict[str, Any]) -> Any:
    tbl = tomlkit.table()
    tbl["command"] = str(server_entry.get("command", ""))
    arr = tomlkit.array()
    for arg in server_entry.get("args", []):
        arr.append(str(arg))
    tbl["args"] = arr
    if server_entry.get("cwd"):
        tbl["cwd"] = str(server_entry["cwd"])
    tbl["startup_timeout_sec"] = 60
    env_dict = server_entry.get("env") or {}
    if isinstance(env_dict, dict) and env_dict:
        env_tbl = tomlkit.table()
        for k, v in env_dict.items():
            env_tbl[str(k)] = str(v)
        tbl["env"] = env_tbl
    return tbl


def _backup_mcp_file(target_path: Path) -> None:
    orig_bak = target_path.with_name(target_path.name + ".orig")
    if not orig_bak.exists():
        shutil.copy2(target_path, orig_bak)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    ts_bak = target_path.with_name(f"{target_path.name}.{stamp}.bak")
    shutil.copy2(target_path, ts_bak)
    shutil.copy2(target_path, target_path.with_suffix(target_path.suffix + ".bak"))


def _is_vscode_mcp_target(
    target_path: Path,
    data: dict[str, Any] | None = None,
    server_entry: dict[str, Any] | None = None,
) -> bool:
    if isinstance(server_entry, dict) and server_entry.get("type") == "stdio":
        return True
    parts_low = [p.lower() for p in target_path.parts]
    if "vscode" in target_path.name.lower() or ".vscode" in parts_low:
        return True
    if "code" in parts_low and "user" in parts_low and target_path.name.lower() == "mcp.json":
        return True
    if isinstance(data, dict) and isinstance(data.get("servers"), dict) and "mcpServers" not in data:
        return True
    return False


def _parse_json_config_strict(target_path: Path, raw_text: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"Invalid JSON in MCP config {target_path} (line {exc.lineno}, column {exc.colno}): {exc.msg}"
        ) from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"Invalid MCP config {target_path}: top-level JSON value must be an object")
    return parsed


def _atomic_write_preserving_mode(
    path: Path,
    content: str,
    *,
    default_private: bool = False,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode: int | None = None
    if os.name != "nt":
        if path.exists():
            try:
                mode = stat.S_IMODE(path.stat().st_mode)
            except OSError:
                mode = None
        else:
            is_private = default_private
            if not is_private:
                try:
                    resolved = path.resolve()
                    home_dir = Path.home().resolve()
                    root_resolved = ROOT_DIR.resolve()
                    if resolved.is_relative_to(home_dir) and not resolved.is_relative_to(root_resolved):
                        is_private = True
                except OSError:
                    pass
            if is_private:
                mode = 0o600
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.part")
    try:
        if os.name != "nt" and mode is not None:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
            try:
                os.fchmod(fd, mode)
            except OSError:
                pass
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(content)
        else:
            tmp.write_text(content, encoding="utf-8")
        tmp.replace(path)
    except BaseException:
        if tmp.exists():
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _write_text_if_changed(path: Path, content: str) -> bool:
    if path.is_file():
        try:
            if path.read_text(encoding="utf-8") == content:
                return False
        except OSError:
            pass
    _atomic_write_preserving_mode(path, content)
    return True


def is_mcp_registered_in_file(
    target_path: Path,
    server_key: str = "portable-doc-harness",
) -> bool:
    if not target_path.exists():
        return False
    try:
        raw_text = target_path.read_text(encoding="utf-8")
        if target_path.suffix.lower() == ".toml":
            parsed = tomllib.loads(raw_text) if raw_text.strip() else {}
            servers = parsed.get("mcp_servers")
            return isinstance(servers, dict) and server_key in servers
        parsed = json.loads(raw_text or "{}")
        if not isinstance(parsed, dict):
            return False
        for root_key in ("mcpServers", "servers"):
            servers = parsed.get(root_key)
            if isinstance(servers, dict) and server_key in servers:
                return True
        return False
    except Exception:
        return False


def register_mcp_in_file(
    target_path: Path,
    server_entry: dict[str, Any],
    server_key: str = "portable-doc-harness",
) -> Path:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    if target_path.suffix.lower() == ".toml":
        doc = tomlkit.document()
        if target_path.exists():
            raw_text = target_path.read_text(encoding="utf-8")
            if raw_text.strip():
                doc = tomlkit.parse(raw_text)
                _backup_mcp_file(target_path)
        if "mcp_servers" not in doc or not isinstance(doc["mcp_servers"], dict):
            doc["mcp_servers"] = tomlkit.table()
        doc["mcp_servers"][server_key] = _toml_server_table(server_entry)
        _atomic_write_preserving_mode(target_path, tomlkit.dumps(doc), default_private=True)
        return target_path

    data: dict[str, Any] = {}
    if target_path.exists():
        raw_text = target_path.read_text(encoding="utf-8").strip()
        if raw_text:
            data = _parse_json_config_strict(target_path, raw_text)
            _backup_mcp_file(target_path)

    is_vscode = _is_vscode_mcp_target(target_path, data=data, server_entry=server_entry)
    root_key = "servers" if is_vscode else "mcpServers"
    entry_to_write = dict(server_entry)
    if is_vscode:
        entry_to_write.setdefault("type", "stdio")

    servers = data.setdefault(root_key, {})
    if not isinstance(servers, dict):
        servers = {}
        data[root_key] = servers
    servers[server_key] = entry_to_write
    _atomic_write_preserving_mode(
        target_path,
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        default_private=True,
    )
    return target_path


def unregister_mcp_in_file(target_path: Path, server_key: str = "portable-doc-harness") -> bool:
    if not target_path.exists():
        return False
    raw_text = target_path.read_text(encoding="utf-8")
    if target_path.suffix.lower() == ".toml":
        if not raw_text.strip():
            return False
        doc = tomlkit.parse(raw_text)
        servers = doc.get("mcp_servers")
        if not isinstance(servers, dict) or server_key not in servers:
            return False
        _backup_mcp_file(target_path)
        del servers[server_key]
        _atomic_write_preserving_mode(target_path, tomlkit.dumps(doc))
        return True

    stripped = raw_text.strip()
    if not stripped:
        return False
    parsed = _parse_json_config_strict(target_path, stripped)
    removed_any = False
    for root_key in ("mcpServers", "servers"):
        servers = parsed.get(root_key)
        if isinstance(servers, dict) and server_key in servers:
            if not removed_any:
                _backup_mcp_file(target_path)
            del servers[server_key]
            removed_any = True
    if not removed_any:
        return False
    _atomic_write_preserving_mode(target_path, json.dumps(parsed, ensure_ascii=False, indent=2) + "\n")
    return True


def workspace_mcp_paths(cfg: HarnessConfig) -> dict[str, Path]:
    """Project-scoped MCP config files discovered when opening THIS folder as a workspace."""
    root = cfg.root_dir
    return {
        "antigravity": root / ".agents" / "plugins" / "docvault-workspace" / "mcp_config.json",
        "claude-code": root / ".mcp.json",
        "cursor": root / ".cursor" / "mcp.json",
        "vscode": root / ".vscode" / "mcp.json",
        "gemini-cli": root / ".gemini" / "settings.json",
        "codex": root / ".codex" / "config.toml",
    }


def _upsert_mcp_in_workspace_file(
    target_path: Path,
    server_entry: dict[str, Any],
    *,
    is_vscode: bool = False,
    server_key: str = "portable-doc-harness",
) -> bool:
    """Non-destructively upsert DocVault's MCP server into a workspace config file, preserving sibling keys/servers."""
    if target_path.suffix.lower() == ".toml":
        doc = tomlkit.document()
        if target_path.is_file():
            try:
                raw = target_path.read_text(encoding="utf-8")
                if raw.strip():
                    doc = tomlkit.parse(raw)
            except Exception:
                doc = tomlkit.document()
        if "mcp_servers" not in doc or not isinstance(doc["mcp_servers"], dict):
            doc["mcp_servers"] = tomlkit.table()
        doc["mcp_servers"][server_key] = _toml_server_table(server_entry)
        return _write_text_if_changed(target_path, tomlkit.dumps(doc))

    data: dict[str, Any] = {}
    if target_path.is_file():
        try:
            raw = target_path.read_text(encoding="utf-8").strip()
            if raw:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    data = parsed
        except Exception:
            data = {}
    root_key = "servers" if is_vscode else "mcpServers"
    entry_to_write = dict(server_entry)
    if is_vscode:
        entry_to_write.setdefault("type", "stdio")
    servers = data.get(root_key)
    if not isinstance(servers, dict):
        servers = {}
        data[root_key] = servers
    servers[server_key] = entry_to_write
    return _write_text_if_changed(target_path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _extract_registered_entry(target_path: Path, server_key: str = "portable-doc-harness") -> dict[str, Any] | None:
    if not target_path.is_file():
        return None
    try:
        raw_text = target_path.read_text(encoding="utf-8")
        if target_path.suffix.lower() == ".toml":
            parsed = tomllib.loads(raw_text) if raw_text.strip() else {}
            servers = parsed.get("mcp_servers")
            if isinstance(servers, dict) and isinstance(servers.get(server_key), dict):
                return dict(servers[server_key])
            return None
        parsed = json.loads(raw_text or "{}")
        if not isinstance(parsed, dict):
            return None
        for root_key in ("mcpServers", "servers"):
            servers = parsed.get(root_key)
            if isinstance(servers, dict) and isinstance(servers.get(server_key), dict):
                return dict(servers[server_key])
        return None
    except Exception:
        return None


def get_workspace_mcp_status(cfg: HarnessConfig, server_key: str = "portable-doc-harness") -> dict[str, dict[str, Any]]:
    """Inspect all project-folder-scoped MCP config files and verify paths match this workspace."""
    expected_root = str(cfg.root_dir)
    expected_py = _venv_python(cfg.root_dir)
    status_map: dict[str, dict[str, Any]] = {}
    for client, path in workspace_mcp_paths(cfg).items():
        exists = path.is_file()
        entry = _extract_registered_entry(path, server_key=server_key)
        registered = entry is not None
        plugin_ok = True
        if client == "antigravity":
            plugin_ok = (path.parent / "plugin.json").is_file()
        paths_current = False
        if entry is not None:
            env_map = entry.get("env") if isinstance(entry.get("env"), dict) else {}
            cmd_ok = str(entry.get("command") or "") == expected_py
            pypath_ok = str(env_map.get("PYTHONPATH") or "") == expected_root
            cwd_val = entry.get("cwd")
            cwd_ok = (cwd_val is None) or (str(cwd_val) == expected_root)
            paths_current = cmd_ok and pypath_ok and cwd_ok and plugin_ok
        try:
            rel_path = path.relative_to(cfg.root_dir).as_posix()
        except ValueError:
            rel_path = str(path)
        status_map[client] = {
            "path": str(path),
            "rel_path": rel_path,
            "exists": exists,
            "registered": registered,
            "paths_current": paths_current,
            "plugin_manifest_ok": plugin_ok,
        }
    return status_map


def unregister_all_global_mcp(server_key: str = "portable-doc-harness") -> dict[str, Any]:
    """Remove DocVault from all global OS-level client MCP configs while keeping workspace-local files intact."""
    removed_clients: list[str] = []
    checked_paths: dict[str, str] = {}
    for client, path in client_mcp_paths().items():
        checked_paths[client] = str(path)
        if is_mcp_registered_in_file(path, server_key=server_key):
            try:
                if unregister_mcp_in_file(path, server_key=server_key):
                    removed_clients.append(client)
            except Exception:
                continue
    return {
        "ok": True,
        "removed_clients": removed_clients,
        "removed_count": len(removed_clients),
        "checked_paths": checked_paths,
    }


def generate_mcp_configs(cfg: HarnessConfig) -> Path:
    out_dir = cfg.mcp_configs_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    py_bin = _venv_python(cfg.root_dir)
    root_str = str(cfg.root_dir)
    ocria_str = str(cfg.ocria_cache_dir)

    for stale in ("offline_local_mcp.json", "OFFLINE_MCP_WARNING.txt", "generic_mcp_stdio.json"):
        sp = out_dir / stale
        if sp.exists():
            sp.unlink(missing_ok=True)

    base_entry = _build_mcp_server_entry(cfg, include_cwd=False)
    cwd_entry = _build_mcp_server_entry(cfg, include_cwd=True)

    agy_json = json.dumps({"mcpServers": {"portable-doc-harness": base_entry}}, ensure_ascii=False, indent=2) + "\n"
    cursor_json = json.dumps({"mcpServers": {"portable-doc-harness": cwd_entry}}, ensure_ascii=False, indent=2) + "\n"
    vscode_json = (
        json.dumps(
            {
                "servers": {
                    "portable-doc-harness": {
                        "type": "stdio",
                        "command": py_bin,
                        "args": ["-m", "src.mcp_server"],
                        "cwd": root_str,
                        "env": base_entry["env"],
                    }
                }
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    )

    _write_text_if_changed(out_dir / "antigravity_mcp.json", agy_json)
    _write_text_if_changed(out_dir / "claude_desktop_mcp.json", agy_json)
    _write_text_if_changed(out_dir / "cursor_mcp.json", cursor_json)
    _write_text_if_changed(out_dir / "windsurf_mcp.json", cursor_json)
    _write_text_if_changed(out_dir / "codex_mcp.json", cursor_json)
    codex_doc = tomlkit.document()
    codex_doc["mcp_servers"] = tomlkit.table()
    codex_doc["mcp_servers"]["portable-doc-harness"] = _toml_server_table(cwd_entry)
    _write_text_if_changed(out_dir / "codex_config.toml", tomlkit.dumps(codex_doc))
    _write_text_if_changed(out_dir / "vscode_mcp.json", vscode_json)

    # Project-scoped MCP configs (auto-discovered when opening THIS folder as a workspace; zero global OS pollution)
    ws_paths = workspace_mcp_paths(cfg)
    agy_plugin_dir = ws_paths["antigravity"].parent
    _write_text_if_changed(
        agy_plugin_dir / "plugin.json",
        json.dumps({"name": "DocVault Workspace MCP"}, ensure_ascii=False, indent=2) + "\n",
    )
    _upsert_mcp_in_workspace_file(ws_paths["antigravity"], base_entry, is_vscode=False)
    _upsert_mcp_in_workspace_file(ws_paths["claude-code"], cwd_entry, is_vscode=False)
    _upsert_mcp_in_workspace_file(ws_paths["cursor"], cwd_entry, is_vscode=False)
    _upsert_mcp_in_workspace_file(
        ws_paths["vscode"],
        {
            "type": "stdio",
            "command": py_bin,
            "args": ["-m", "src.mcp_server"],
            "cwd": root_str,
            "env": base_entry["env"],
        },
        is_vscode=True,
    )
    _upsert_mcp_in_workspace_file(ws_paths["gemini-cli"], cwd_entry, is_vscode=False)
    _upsert_mcp_in_workspace_file(ws_paths["codex"], cwd_entry, is_vscode=False)

    claude_cmd_bash = (
        f'claude mcp add -e PYTHONUTF8=1 -e PYTHONPATH="{root_str}" '
        f'-e LITEPARSE_MODEL_DIR="{ocria_str}" portable-doc-harness -- '
        f'"{py_bin}" -m src.mcp_server'
    )
    claude_cmd_ps = (
        f'Set-Location "{root_str}"; '
        f'claude mcp add -e PYTHONUTF8=1 -e PYTHONPATH="{root_str}" '
        f'-e LITEPARSE_MODEL_DIR="{ocria_str}" portable-doc-harness -- '
        f'"{py_bin}" -m src.mcp_server'
    )
    _write_text_if_changed(
        out_dir / "claude_code_command.txt",
        "# macOS / Linux (bash/zsh):\n"
        f'cd "{root_str}" && {claude_cmd_bash}\n\n'
        "# Windows (PowerShell):\n"
        f"{claude_cmd_ps}\n",
    )
    _write_text_if_changed(
        out_dir / "PASTE_TO_AGENT_PROMPT.txt",
        f"Connect the local DocVault archive (`portable-doc-harness`, 45 tools, 4 resources, 4 prompts) via MCP and inspect readiness.\n"
        f"OS: {platform.system()} ({platform.machine()}) | Workspace: {root_str}\n"
        f"Shared Streamable HTTP MCP (when Web UI server is running): http://127.0.0.1:{cfg.web_port}{cfg.mcp_http_path}\n"
        f"1. Read instructions: {cfg.root_dir / 'AGENTS.md'} (or CLAUDE.md / GEMINI.md / .agents/skills/docvault-mcp/SKILL.md)\n"
        f'2. Verify setup: "{py_bin}" "{cfg.root_dir / "setup.py"}" --mcp-configs --verify\n'
        f"3. Call get_harness_status() (auto-opens the Web UI when auto_open_ui=true), scan_inboxes_now(), get_daily_brief(detail='compact'), get_review_queue().\n"
        f"4. Use open_web_ui(doc_id=..., page_num=...) to jump to any cited document page.\n",
    )
    _write_text_if_changed(
        out_dir / "CONNECT_HERE.md",
        f"# Connecting External AI Agents & IDEs to DocVault\n\n"
        f"- **Workspace:** `{root_str}`\n"
        f"- **Detected OS / Python:** `{platform.system()} ({platform.machine()})` -> `{py_bin}`\n"
        f"- **Canonical Protocol:** [AGENTS.md](../AGENTS.md) | [Skill](../.agents/skills/docvault-mcp/SKILL.md)\n"
        f"- **Shared Streamable HTTP MCP:** `http://127.0.0.1:{cfg.web_port}{cfg.mcp_http_path}` (45 tools, 4 resources, 4 prompts; loopback-only alongside stdio configs)\n\n"
        f"## Project-Scoped MCP (Recommended — Zero Global System Files)\n\n"
        f"Opening `{root_str}` directly as a workspace automatically provides project-local MCP configs:\n"
        f"- **Antigravity:** `.agents/plugins/docvault-workspace/mcp_config.json` (+ `plugin.json`)\n"
        f"- **Claude Code:** `.mcp.json`\n"
        f"- **Cursor:** `.cursor/mcp.json`\n"
        f"- **VS Code / Copilot:** `.vscode/mcp.json`\n"
        f"- **Gemini CLI:** `.gemini/settings.json`\n"
        f"- **Codex CLI:** `.codex/config.toml`\n\n"
        f"Refresh after moving/copying the folder: `\"{py_bin}\" setup.py --mcp-configs`\n"
        f"Remove from all global OS configs (keep project-only): `\"{py_bin}\" setup.py --unregister-mcp-all`\n\n"
        f"## Optional: Auto-Register MCP Globally (Desktop-Only Apps)\n\n"
        f"```bash\n"
        f'"{py_bin}" setup.py --register-mcp antigravity\n'
        f'"{py_bin}" setup.py --register-mcp cursor\n'
        f'"{py_bin}" setup.py --register-mcp claude-desktop\n'
        f'"{py_bin}" setup.py --register-mcp claude-code\n'
        f'"{py_bin}" setup.py --register-mcp codex\n'
        f'"{py_bin}" setup.py --register-mcp windsurf\n'
        f'"{py_bin}" setup.py --register-mcp vscode\n'
        f"```\n\n"
        f"## Streamable HTTP MCP (Alternative to stdio)\n\n"
        f"- When DocVault Web UI is running (`./start.sh` or `start.bat`), agents supporting Streamable HTTP can connect directly to `http://127.0.0.1:{cfg.web_port}{cfg.mcp_http_path}`.\n"
        f"- Standalone HTTP mode: `\"{py_bin}\" -m src.mcp_server --transport streamable-http --host 127.0.0.1 --port 8766`.\n\n"
        f"## Desktop Shortcut & Auto-Open UI\n\n"
        f"- **Auto-open UI on first chat message:** Enabled by default (`[ui].auto_open_ui = true` in `config.toml` with 30-min cooldown); also callable anytime via `open_web_ui()`.\n"
        f'- **Desktop Shortcut:** Create/update branded Desktop shortcut via `"{py_bin}" setup.py --create-shortcut` (or in `MCP & System` tab).\n\n'
        f"## Two Storage Zones\n\n"
        f"- **Open User Files (unencrypted):** `data/archive/` and `data/originals/`\n"
        f"- **Encrypted Analytical Core (AES-256-GCM):** `data/db/`, `data/parsed/`, `data/obsidian_vault/`, `data/backups/`\n"
        f"- **Web UI:** `http://127.0.0.1:{cfg.web_port}` (start with `./start.sh` on macOS/Linux or `start.bat` on Windows)\n",
    )
    return out_dir


def verify_installation(cfg: HarnessConfig) -> dict[str, Any]:
    from .db import HarnessDB
    from .embedder import LocalEmbedder

    errors: list[str] = []
    warnings: list[str] = []

    ocria_models = _ocria_models_present(cfg.ocria_cache_dir)
    ocria_rt = _ocria_runtime_present(cfg.ocria_cache_dir)
    arch_ok, arch_note = _check_ocria_runtime_arch(cfg.ocria_cache_dir)
    ocria_ok = ocria_models and ocria_rt
    if not ocria_ok:
        errors.append(f"OCRia-nano weights/runtime missing in {cfg.ocria_cache_dir}")
    elif not arch_ok:
        warnings.append(f"OCRia runtime arch check: {arch_note}")

    emb_dim = 0
    try:
        emb = LocalEmbedder(model_name=cfg.embedding_model_name, cache_dir=cfg.embedder_cache_dir)
        emb_dim = len(emb.embed_query("check"))
    except Exception as exc:
        errors.append(f"Embedder check failed: {exc}")

    # Fixed bug: never check ocria cache for reranker_ok
    reranker_ok = True
    if cfg.reranker_enabled:
        from .reranker import LocalReranker

        try:
            rer = LocalReranker(
                enabled=True,
                backend=cfg.reranker_backend,
                model_name=cfg.reranker_model_name,
                cache_dir=cfg.reranker_cache_dir,
                llama_url=cfg.reranker_llama_url,
                allow_download=False,
            )
            reranker_ok = rer.is_cached()
            if not reranker_ok:
                warnings.append(f"Reranker enabled in config, but weights missing in {cfg.reranker_cache_dir}")
        except Exception as exc:
            reranker_ok = False
            warnings.append(f"Reranker warning: {exc}")

    sqlite_vec_ok = False
    sqlite_vec_note = ""
    try:
        import sqlite_vec

        vec_conn = sqlite3.connect(":memory:")
        try:
            if not hasattr(vec_conn, "enable_load_extension"):
                raise RuntimeError("sqlite3.Connection.enable_load_extension is not supported")
            vec_conn.enable_load_extension(True)
            try:
                sqlite_vec.load(vec_conn)
                vec_row = vec_conn.execute("SELECT vec_version()").fetchone()
                sqlite_vec_ok = True
                sqlite_vec_note = str(vec_row[0]) if vec_row else "ok"
            finally:
                vec_conn.enable_load_extension(False)
        finally:
            vec_conn.close()
    except Exception as exc:
        sqlite_vec_note = str(exc)
        errors.append(f"sqlite-vec extension check failed: {exc}")

    stats: dict[str, Any] = {}
    integrity: dict[str, Any] = {"ok": False}
    vault_locked = False
    try:
        _, _, locked = ensure_or_init_master_key(cfg)
        vault_locked = bool(locked)
        if locked:
            warnings.append(i18n_t("vault_locked_error", cfg.effective_locale()))
        else:
            rt_db = resolve_runtime_db_path(cfg)
            db = HarnessDB(rt_db, embedding_dim=cfg.embedding_dimensions)
            stats = db.get_stats()
            integrity = db.check_integrity(cfg.root_dir)
    except VaultKeyError as exc:
        vault_locked = True
        warnings.append(str(exc))
    except Exception as exc:
        errors.append(f"DB verification failed: {exc}")

    cloud_provider = detect_cloud_sync_path(cfg.root_dir)
    cloud_warning = (
        f"Project resides inside a cloud-sync folder ({cloud_provider}). "
        "Syncing an active encrypted database can cause lock conflicts; a local folder is recommended."
        if cloud_provider
        else ""
    )
    if cloud_warning:
        warnings.append(cloud_warning)

    mcp_ok = (cfg.mcp_configs_dir / "antigravity_mcp.json").is_file() and (cfg.root_dir / ".mcp.json").is_file()
    if not mcp_ok:
        warnings.append("MCP config files missing; run setup.py --mcp-configs")

    fe_dist_ok = (cfg.root_dir / "frontend" / "dist" / "index.html").is_file() or (
        _CFG_ROOT / "frontend" / "dist" / "index.html"
    ).is_file()

    from .hardware import detect_hardware, get_compute_plan, get_resource_guard

    hw = detect_hardware()
    plan = get_compute_plan(cfg)
    guard_status = get_resource_guard().status()
    if hw.gpu_detected_without_runtime:
        warnings.append(
            f"GPU detected ({hw.gpu_name}, {hw.vram_total_mb} MB) without GPU ONNX runtime. Run: python setup.py --install-gpu"
        )

    return {
        "ok": len(errors) == 0 and (vault_locked or bool(integrity.get("ok"))),
        "errors": errors,
        "warnings": warnings,
        "platform": platform.system(),
        "machine": platform.machine(),
        "python_bin": _venv_python(cfg.root_dir),
        "ocria_nano_ok": ocria_ok,
        "ocria_runtime_arch_ok": arch_ok,
        "ocria_runtime_note": arch_note,
        "embedder_dim": emb_dim,
        "reranker_ok": reranker_ok,
        "sqlite_vec_ok": sqlite_vec_ok,
        "sqlite_vec_note": sqlite_vec_note,
        "vault_encrypted": bool(cfg.encrypt_vault),
        "vault_locked": vault_locked,
        "cloud_sync_warning": cloud_warning,
        "db_stats": stats,
        "db_integrity": integrity,
        "mcp_config_ok": mcp_ok,
        "project_mcp_ok": (cfg.root_dir / ".mcp.json").is_file(),
        "frontend_dist_ok": fe_dist_ok,
        "hardware": hw.to_dict(),
        "compute_plan": plan.to_dict(),
        "guard_status": guard_status,
    }


def _win_no_window_kwargs() -> dict[str, Any]:
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if os.name == "nt" else {}


def _minimal_identity_onnx_bytes() -> bytes:
    """Build a minimal valid 1-node Identity ONNX ModelProto (IR 7, opset 13) without importing onnx."""
    def _varint(val: int) -> bytes:
        out = bytearray()
        while True:
            b = val & 0x7F
            val >>= 7
            out.append(b | 0x80 if val else b)
            if not val:
                return bytes(out)

    def _ld(field: int, payload: bytes) -> bytes:
        return _varint((field << 3) | 2) + _varint(len(payload)) + payload

    def _vi(field: int, val: int) -> bytes:
        return _varint((field << 3) | 0) + _varint(val)

    shape = _ld(1, _vi(1, 1))
    tensor_type = _ld(1, _vi(1, 1) + _ld(2, shape))
    value_info = lambda name: _ld(1, name) + _ld(2, tensor_type)
    node = _ld(1, b"x") + _ld(2, b"y") + _ld(4, b"Identity")
    graph = _ld(1, node) + _ld(2, b"probe") + _ld(11, value_info(b"x")) + _ld(12, value_info(b"y"))
    opset = _vi(2, 13)
    return _vi(1, 7) + _ld(7, graph) + _ld(8, opset)


def _pip_install_args(py_bin: str, packages: list[str], *, uninstall: list[str] | None = None) -> tuple[bool, str]:
    uv_bin = shutil.which("uv")
    cmds: list[list[str]] = []
    if uninstall:
        if uv_bin:
            cmds.append([uv_bin, "pip", "uninstall", "-p", py_bin, *uninstall])
        else:
            cmds.append([py_bin, "-m", "pip", "uninstall", "-y", *uninstall])
    if uv_bin:
        cmds.append([uv_bin, "pip", "install", "-p", py_bin, *packages])
    else:
        cmds.append([py_bin, "-m", "pip", "install", *packages])
    out_parts: list[str] = []
    popen_kw = _win_no_window_kwargs()
    for cmd in cmds:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=240,
            check=False,
            **popen_kw,
        )
        out_parts.append(((proc.stdout or "") + "\n" + (proc.stderr or "")).strip())
        if proc.returncode != 0 and cmd is cmds[-1]:
            return False, "\n".join(p for p in out_parts if p)
    return True, "\n".join(p for p in out_parts if p)


def _check_ort_provider_subprocess(py_bin: str, provider_name: str) -> bool:
    model_b64 = base64.b64encode(_minimal_identity_onnx_bytes()).decode("ascii")
    code = (
        "import base64, onnxruntime as ort\n"
        f"prov = {provider_name!r}\n"
        "if prov not in ort.get_available_providers():\n"
        "    raise SystemExit(1)\n"
        f"sess = ort.InferenceSession(base64.b64decode({model_b64!r}), providers=[prov])\n"
        "raise SystemExit(0 if prov in sess.get_providers() else 1)\n"
    )
    proc = subprocess.run(
        [py_bin, "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
        **_win_no_window_kwargs(),
    )
    return proc.returncode == 0


def install_gpu_runtime(cfg: HarnessConfig, *, offline: bool = False) -> dict[str, Any]:
    """Install matching onnxruntime-gpu / onnxruntime-directml on Windows/Linux with safe CPU rollback."""
    from .hardware import detect_hardware

    hw = detect_hardware(force_refresh=True)
    if hw.is_mac:
        return {"ok": True, "action": "skipped_macos", "reason": "macOS uses CPU-max profile", "hardware": hw.to_dict()}
    if hw.gpu_runtime_available:
        return {"ok": True, "action": "already_installed", "provider": hw.gpu_provider, "hardware": hw.to_dict()}
    if offline:
        return {"ok": True, "action": "skipped_offline", "hardware": hw.to_dict()}
    if not hw.gpu_detected or hw.vram_total_mb < 2048:
        return {"ok": True, "action": "no_discrete_gpu", "hardware": hw.to_dict()}

    py_bin = _venv_python(cfg.root_dir)
    sys_name = platform.system().lower()
    candidates: list[tuple[str, str, list[str]]] = []
    if hw.gpu_vendor == "nvidia":
        candidates.append(("onnxruntime-gpu", "CUDAExecutionProvider", ["onnxruntime", "onnxruntime-directml"]))
        if sys_name == "windows":
            candidates.append(("onnxruntime-directml", "DmlExecutionProvider", ["onnxruntime", "onnxruntime-gpu"]))
    elif sys_name == "windows" and hw.gpu_vendor in {"amd", "intel"}:
        candidates.append(("onnxruntime-directml", "DmlExecutionProvider", ["onnxruntime", "onnxruntime-gpu"]))
    else:
        return {"ok": True, "action": "unsupported_gpu_vendor", "vendor": hw.gpu_vendor, "hardware": hw.to_dict()}

    errors: list[str] = []
    for pkg, expected_provider, conflicts in candidates:
        ok, msg = _pip_install_args(py_bin, [pkg], uninstall=conflicts)
        if ok and _check_ort_provider_subprocess(py_bin, expected_provider):
            hw_after = detect_hardware(force_refresh=True)
            return {
                "ok": True,
                "action": "installed",
                "package": pkg,
                "provider": expected_provider,
                "hardware": hw_after.to_dict(),
            }
        errors.append(f"{pkg}: {msg or f'{expected_provider} unavailable after install'}")

    # Roll back cleanly to CPU onnxruntime so DocVault always works reliably
    _pip_install_args(py_bin, ["onnxruntime"], uninstall=["onnxruntime-gpu", "onnxruntime-directml"])
    hw_final = detect_hardware(force_refresh=True)
    return {
        "ok": False,
        "action": "fallback_cpu",
        "errors": errors,
        "hardware": hw_final.to_dict(),
    }


def run_doctor(cfg: HarnessConfig) -> dict[str, Any]:
    ver = verify_installation(cfg)
    paths = client_mcp_paths()
    mcp_clients: dict[str, dict[str, Any]] = {}
    global_registered = False
    for name, p in paths.items():
        reg = is_mcp_registered_in_file(p)
        global_registered = global_registered or reg
        mcp_clients[name] = {
            "detected": p.parent.exists() or p.exists(),
            "registered": reg,
            "config_path": str(p),
        }

    backups = sorted(
        list(cfg.backups_dir.glob("harness_*.db.enc"))
        + list(cfg.backups_dir.glob("harness_*.db"))
        + list(cfg.backups_dir.glob("shutdown_*.db*"))
        + list(cfg.backups_dir.glob("pre_update_*.db*"))
        + list(cfg.backups_dir.glob("pre_migrate_*.db*"))
        + list(cfg.backups_dir.glob("full_backup_*.zip"))
        + list(cfg.backups_dir.glob("pre_reset_*.zip")),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    return {
        **ver,
        "global_mcp_registered": global_registered,
        "mcp_clients": mcp_clients,
        "auto_open_ui": bool(cfg.auto_open_ui),
        "auto_open_ui_cooldown_sec": int(cfg.auto_open_ui_cooldown_sec),
        "desktop_shortcut": get_desktop_shortcut_status(cfg),
        "latest_backup": str(backups[0]) if backups else None,
        "missing": ver["errors"],
        "recommendations": ver["warnings"],
    }


def sync_installation(cfg: HarnessConfig, *, offline: bool = False) -> dict[str, Any]:
    cfg.ensure_directories()
    _pull_ocria_nano(cfg.ocria_cache_dir, offline=offline)
    _pull_embedder(cfg.embedding_model_name, cfg.embedder_cache_dir, offline=offline)
    _pull_reranker(cfg, offline=offline)
    generate_mcp_configs(cfg)
    return verify_installation(cfg)


def prepare_portable_bundle(cfg: HarnessConfig, *, offline: bool = True) -> dict[str, Any]:
    """Ensure cache directories contain runtime/weights and project MCP configs use portable paths."""
    cfg.ensure_directories()
    generate_mcp_configs(cfg)
    rep = verify_installation(cfg)
    if not offline and not rep.get("ocria_nano_ok"):
        _pull_ocria_nano(cfg.ocria_cache_dir, offline=False)
    seal_active_vault_session(cfg, force=False)
    return {
        "ok": True,
        "portable_root": str(cfg.root_dir),
        "config_template": str(cfg.root_dir / "config.default.toml"),
        "verify": rep,
    }


def _detect_installed_gpu_ort_pkg(py_bin: str) -> str:
    code = (
        "import importlib.metadata as m\n"
        "for name in ('onnxruntime-gpu', 'onnxruntime-directml'):\n"
        "    try:\n"
        "        m.version(name)\n"
        "        print(name)\n"
        "        break\n"
        "    except m.PackageNotFoundError:\n"
        "        pass\n"
    )
    try:
        proc = subprocess.run(
            [py_bin, "-c", code],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
            **_win_no_window_kwargs(),
        )
        return (proc.stdout or "").strip() if proc.returncode == 0 else ""
    except Exception:
        return ""


def _install_updated_deps(root_dir: Path) -> tuple[bool, str]:
    py_bin = _venv_python(root_dir)
    gpu_pkg_before = _detect_installed_gpu_ort_pkg(py_bin)
    pkg_spec = ".[dev]" if importlib.util.find_spec("pytest") is not None else "."
    uv_bin = shutil.which("uv")
    if uv_bin:
        cmd = [uv_bin, "pip", "install", "-p", py_bin, "-e", pkg_spec]
    else:
        cmd = [py_bin, "-m", "pip", "install", "-e", pkg_spec]
    proc = subprocess.run(
        cmd,
        cwd=str(root_dir),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        check=False,
        **_win_no_window_kwargs(),
    )
    out = ((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()
    if proc.returncode != 0:
        if os.name == "nt" and any(
            marker in out for marker in ("WinError 5", "WinError 32", "Access is denied", "being used by another process")
        ):
            marker_file = root_dir / "data" / "logs" / ".pending_deps_install"
            try:
                marker_file.parent.mkdir(parents=True, exist_ok=True)
                marker_file.write_text("1\n", encoding="utf-8")
            except OSError:
                pass
            return True, "Deferred dependency update until Windows restart"
        return False, out
    if gpu_pkg_before:
        _pip_install_args(py_bin, [gpu_pkg_before], uninstall=["onnxruntime"])
    return True, out


def run_post_update(cfg: HarnessConfig, *, install_deps: bool = False) -> dict[str, Any]:
    """Executed in a clean subprocess after code update: validates imports, MCP sync, and safe DB check."""
    if install_deps:
        dep_ok, dep_msg = _install_updated_deps(cfg.root_dir)
        if not dep_ok:
            return {"ok": False, "error": f"Dependency update failed: {dep_msg}"}

    # Verify all core modules import cleanly on the updated codebase
    for mod_name in ("src.config", "src.db", "src.parser", "src.ingest", "src.web_ui", "src.mcp_server"):
        try:
            importlib.import_module(mod_name)
        except Exception as exc:
            return {"ok": False, "error": f"Core module import failed ({mod_name}): {exc}"}

    from .db import HarnessDB
    from .vault_ipc import _ipc_dir, _socket_call

    cfg = HarnessConfig.load(cfg.config_path)
    cfg.save()
    cfg.ensure_directories()
    generate_mcp_configs(cfg)

    # Never upgrade harness.db.enc schema while an older launcher process is still serving requests
    live_ping = _socket_call(_ipc_dir(cfg), {"cmd": "ping"}, timeout=0.3)
    if live_ping and live_ping.get("ok"):
        return {
            "ok": True,
            "schema_version": None,
            "schema_migration": "deferred_until_restart",
            "documents": None,
        }

    try:
        rt_db = resolve_runtime_db_path(cfg)
        db = HarnessDB(rt_db, embedding_dim=cfg.embedding_dimensions)
        stats = db.get_stats()
        seal_active_vault_session(cfg, force=False)
        return {
            "ok": True,
            "schema_version": stats.get("schema_version"),
            "documents": stats.get("documents", 0),
        }
    except VaultKeyError:
        return {
            "ok": True,
            "vault_locked": True,
            "schema_version": None,
            "schema_migration": "deferred_until_unlock",
            "documents": None,
        }


def main() -> None:
    _configure_utf8_stdio()
    from .db import HarnessDB

    ap = argparse.ArgumentParser(description="DocVault setup, diagnostics & safe updater")
    ap.add_argument("--config", type=str, default="", help="Optional path to config.toml")
    ap.add_argument("--non-interactive", action="store_true")
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--download-reranker", action="store_true")
    ap.add_argument("--mcp-configs", action="store_true")
    ap.add_argument("--register-mcp", choices=sorted(client_mcp_paths().keys()))
    ap.add_argument("--unregister-mcp", choices=sorted(client_mcp_paths().keys()))
    ap.add_argument("--unregister-mcp-all", action="store_true", help="Remove DocVault from all global OS MCP configs (keep workspace-only)")
    ap.add_argument("--verify", action="store_true")
    ap.add_argument("--doctor", action="store_true")
    ap.add_argument("--sync", action="store_true")
    ap.add_argument("--reconcile", action="store_true")
    ap.add_argument("--prepare-portable", action="store_true")
    ap.add_argument("--post-update", action="store_true")
    ap.add_argument("--install-deps", action="store_true", help="Reinstall Python dependencies during --post-update")
    ap.add_argument("--restore-backup", type=str, default="")
    ap.add_argument("--check-update", action="store_true")
    ap.add_argument("--apply-update", action="store_true")
    ap.add_argument("--prune-screenshots", action="store_true")
    ap.add_argument("--create-shortcut", action="store_true", help="Create branded DocVault Desktop shortcut")
    ap.add_argument("--shortcut-mode", choices=("smart", "url"), default="smart", help="Desktop shortcut launch mode")
    ap.add_argument("--no-shortcut", action="store_true", help="Skip creating Desktop shortcut during install")
    ap.add_argument("--install-gpu", action="store_true", help="Install matching GPU ONNX runtime (Windows/Linux) with CPU rollback")
    ap.add_argument("--no-gpu", action="store_true", help="Skip GPU ONNX runtime auto-install")
    ap.add_argument("--calibrate", action="store_true", help="Benchmark available ONNX providers/threads on this device and cache the fastest compute plan")
    ap.add_argument("--lang", choices=sorted([*SUPPORTED_LOCALES, "auto"]), default="", help="UI/CLI language")
    args = ap.parse_args()

    cfg_path = Path(args.config) if args.config else None
    cfg = HarnessConfig.load(cfg_path)
    if args.lang:
        cfg.set_ui_language(args.lang)
    loc = cfg.effective_locale(preferred=args.lang or None)
    cfg.ensure_directories()

    if args.post_update:
        res = run_post_update(cfg, install_deps=bool(args.install_deps))
        _print(json.dumps(res, ensure_ascii=False, indent=2))
        if not res.get("ok"):
            sys.exit(1)
        return

    if args.restore_backup:
        rt_db = resolve_runtime_db_path(cfg)
        db = HarnessDB(rt_db, embedding_dim=cfg.embedding_dimensions)
        passphrase = cfg.resolve_master_key() if cfg.encrypt_vault else ""
        if hasattr(db, "restore_backup"):
            res = db.restore_backup(Path(args.restore_backup), cfg=cfg, passphrase=passphrase)
        else:
            res = {"ok": False, "error": "restore_backup is not available on HarnessDB"}
        _print(json.dumps(res, ensure_ascii=False, indent=2))
        if not res.get("ok"):
            sys.exit(1)
        return

    if args.reconcile:
        rt_db = resolve_runtime_db_path(cfg)
        db = HarnessDB(rt_db, embedding_dim=cfg.embedding_dimensions)
        if hasattr(db, "reconcile_archive"):
            res = db.reconcile_archive(cfg)
        else:
            res = db.check_integrity(cfg.root_dir)
        seal_active_vault_session(cfg, force=False)
        _print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    if args.prune_screenshots:
        rt_db = resolve_runtime_db_path(cfg)
        db = HarnessDB(rt_db, embedding_dim=cfg.embedding_dimensions)
        # Fixed bug: call prune_non_vlm_screenshots(cfg.root_dir, parsed_dir=cfg.parsed_dir)
        res = db.prune_non_vlm_screenshots(cfg.root_dir, parsed_dir=cfg.parsed_dir)
        seal_active_vault_session(cfg, force=False)
        _print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    if args.unregister_mcp_all:
        res = unregister_all_global_mcp()
        _print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    if args.unregister_mcp:
        target = client_mcp_paths()[args.unregister_mcp]
        removed = unregister_mcp_in_file(target)
        _print(json.dumps({"client": args.unregister_mcp, "removed": removed, "path": str(target)}, ensure_ascii=False))
        return

    if args.register_mcp:
        generate_mcp_configs(cfg)
        target = client_mcp_paths()[args.register_mcp]
        entry = _build_mcp_server_entry(
            cfg,
            include_cwd=(args.register_mcp in {"cursor", "windsurf", "codex", "vscode"}),
        )
        if args.register_mcp == "vscode":
            entry["type"] = "stdio"
        register_mcp_in_file(target, entry)
        _print(f"OK: MCP зарегистрирован в {target}")
        return

    if args.create_shortcut:
        res = create_desktop_shortcut(cfg, mode=args.shortcut_mode)
        _print(json.dumps(res, ensure_ascii=False, indent=2))
        if not res.get("ok"):
            sys.exit(1)
        return

    if args.doctor:
        _print(json.dumps(run_doctor(cfg), ensure_ascii=False, indent=2))
        return

    if args.install_gpu:
        res = install_gpu_runtime(cfg, offline=bool(args.offline))
        _print(json.dumps(res, ensure_ascii=False, indent=2))
        if not res.get("ok") and not res.get("skipped"):
            sys.exit(1)
        return

    if args.calibrate and not args.non_interactive:
        from .hardware import run_hardware_calibration

        res = run_hardware_calibration(cfg, force=True)
        _print(json.dumps(res, ensure_ascii=False, indent=2))
        if not res.get("ok"):
            sys.exit(1)
        return

    if args.sync:
        _print(json.dumps(sync_installation(cfg, offline=args.offline), ensure_ascii=False, indent=2))
        return

    if args.prepare_portable:
        _print(json.dumps(prepare_portable_bundle(cfg, offline=args.offline), ensure_ascii=False, indent=2))
        return

    if args.check_update:
        _print(json.dumps(check_github_updates(cfg, fetch=True), ensure_ascii=False, indent=2))
        return

    if args.apply_update:
        res = apply_safe_github_update(cfg)
        _print(json.dumps(res, ensure_ascii=False, indent=2))
        if not res.get("ok"):
            sys.exit(1)
        return

    if args.download_reranker:
        from .reranker import LocalReranker

        cfg.reranker_cache_dir.mkdir(parents=True, exist_ok=True)
        rer = LocalReranker(
            enabled=True,
            backend=cfg.reranker_backend,
            model_name=cfg.reranker_model_name,
            cache_dir=cfg.reranker_cache_dir,
            allow_download=not args.offline,
        )
        ok = rer.download_weights() if not args.offline else rer.is_cached()
        _print(json.dumps({"ok": bool(ok), "cache_dir": str(cfg.reranker_cache_dir)}, ensure_ascii=False))
        return

    if args.verify and not args.non_interactive:
        if args.mcp_configs:
            generate_mcp_configs(cfg)
        rep = verify_installation(cfg)
        _print(json.dumps(rep, ensure_ascii=False, indent=2))
        if not rep["ok"]:
            sys.exit(1)
        return

    if args.mcp_configs and not (args.non_interactive or args.verify):
        out_dir = generate_mcp_configs(cfg)
        _print(f"OK: MCP-конфиги обновлены в {out_dir}")
        return

    _pull_ocria_nano(cfg.ocria_cache_dir, offline=args.offline)
    _pull_embedder(cfg.embedding_model_name, cfg.embedder_cache_dir, offline=args.offline)
    try:
        if not _pull_reranker(cfg, offline=args.offline):
            _print(
                f"[WARN] Optional reranker weights unavailable in {cfg.reranker_cache_dir}; continuing without reranker."
            )
    except Exception as exc:
        _print(f"[WARN] Reranker setup skipped ({exc}); continuing without reranker.")

    rt_db = resolve_runtime_db_path(cfg)
    db = HarnessDB(rt_db, embedding_dim=cfg.embedding_dimensions)
    stats = db.get_stats()
    out_dir = generate_mcp_configs(cfg)
    seal_active_vault_session(cfg, force=False)

    if args.calibrate and args.non_interactive:
        from .hardware import run_hardware_calibration

        cal_res = run_hardware_calibration(cfg, force=True)
        _print(f"[setup] Calibration: {json.dumps(cal_res, ensure_ascii=False)}")

    start_hint = "start.bat" if os.name == "nt" else "./start.sh"
    _print(
        f"\n{i18n_t('cli_setup_done', loc)} {cfg.db_path} (encrypt_vault={cfg.encrypt_vault}, sqlite-vec: {stats.get('sqlite_vec_enabled')}, trigram: {stats.get('trigram_enabled')})"
    )
    _print(f"MCP configs: {out_dir} & .mcp.json | Start UI: {start_hint} -> http://127.0.0.1:{cfg.web_port}")

    if args.verify:
        rep = verify_installation(cfg)
        _print("\n[verify]:")
        _print(json.dumps(rep, ensure_ascii=False, indent=2))
        if not rep["ok"]:
            sys.exit(1)


if __name__ == "__main__":
    main()
