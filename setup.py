"""DocVault setup, model downloader (OCRia-nano, embedder, reranker), MCP config generator, and diagnostics."""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent


def _print(msg: str) -> None:
    print(msg, flush=True)


def _venv_python() -> str:
    sys_name = platform.system().lower()
    candidates: list[Path] = []
    if sys_name.startswith("darwin"):
        candidates.append(ROOT_DIR / ".venv-mac" / "bin" / "python")
    candidates.extend([ROOT_DIR / ".venv" / "bin" / "python", ROOT_DIR / ".venv-linux" / "bin" / "python"])
    for cand in candidates:
        if cand.exists():
            return str(cand)
    return sys.executable


def _ocria_models_present(cache_dir: Path) -> bool:
    for base in (cache_dir, cache_dir / "ocria-nano"):
        if base.is_dir() and (base / "det.onnx").is_file() and (base / "manifest.json").is_file():
            return True
    return False


def _ocria_runtime_present(cache_dir: Path) -> bool:
    sys_name = platform.system().lower()
    rt_name = "libonnxruntime.dylib" if sys_name.startswith("darwin") else "onnxruntime.dll" if sys_name.startswith("win") else "libonnxruntime.so"
    for base in (cache_dir, cache_dir / "ocria-nano"):
        if (base / "runtime" / rt_name).is_file():
            return True
    return False


def _pull_ocria_nano(cache_dir: Path, *, offline: bool = False) -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    _print(f"\n[1/3] Проверка OCR-модели OCRia-nano в {cache_dir} ...")
    if _ocria_models_present(cache_dir) and _ocria_runtime_present(cache_dir):
        _print("  OK: OCRia-nano уже установлена локально.")
        return
    if offline:
        raise RuntimeError(f"OCRia-nano не найдена локально в {cache_dir} (оффлайн-режим).")

    os.environ["LITEPARSE_MODEL_DIR"] = str(cache_dir)
    from liteparse import models

    models.pull("ocria-nano", model_dir=str(cache_dir))
    _print(f"  OK: OCRia-nano готова в {cache_dir}")


def _pull_embedder(model_name: str, cache_dir: Path, *, offline: bool = False) -> int:
    cache_dir.mkdir(parents=True, exist_ok=True)
    _print(f"\n[2/3] Проверка ONNX-эмбеддера ({model_name}) в {cache_dir} ...")
    from src.embedder import LocalEmbedder

    emb = LocalEmbedder(model_name=model_name, cache_dir=cache_dir)
    try:
        vec = emb.embed_query("тест переносимости")
    except Exception:
        if offline:
            raise
        emb = LocalEmbedder(model_name=model_name, cache_dir=cache_dir)
        vec = emb.embed_query("тест переносимости")
    _print(f"  OK: ONNX-эмбеддер готов (dim={len(vec)}).")
    return len(vec)


def _pull_reranker(cfg, *, offline: bool = False) -> bool:
    if not cfg.reranker_enabled:
        return True
    cfg.reranker_cache_dir.mkdir(parents=True, exist_ok=True)
    _print(f"\n[3/3] Проверка кросс-энкодер реранкера ({cfg.reranker_model_name}) в {cfg.reranker_cache_dir} ...")
    from src.reranker import LocalReranker

    rer = LocalReranker(
        enabled=True,
        backend=cfg.reranker_backend,
        model_name=cfg.reranker_model_name,
        cache_dir=cfg.reranker_cache_dir,
        allow_download=not offline,
    )
    ok = rer.is_cached() or rer.download_weights() if not offline else rer.is_cached()
    if ok:
        _print("  OK: реранкер готов.")
    else:
        _print("  WARN: реранкер недоступен; поиск продолжит работу на RRF.")
    return ok


def client_mcp_paths() -> dict[str, Path]:
    home = Path.home()
    sys_name = platform.system().lower()
    if sys_name.startswith("darwin"):
        claude_desktop = home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    elif sys_name.startswith("win"):
        appdata = Path(os.environ.get("APPDATA", str(home / "AppData" / "Roaming")))
        claude_desktop = appdata / "Claude" / "claude_desktop_config.json"
    else:
        claude_desktop = home / ".config" / "Claude" / "claude_desktop_config.json"
    return {
        "antigravity": home / ".gemini" / "config" / "mcp_config.json",
        "cursor": home / ".cursor" / "mcp.json",
        "claude-desktop": claude_desktop,
    }


def _build_mcp_server_entry(cfg, *, include_cwd: bool = False, allow_local_only: bool = False) -> dict[str, Any]:
    args = ["-m", "src.mcp_server"]
    if allow_local_only:
        args.append("--allow-local-only")
    entry: dict[str, Any] = {
        "command": _venv_python(),
        "args": args,
        "env": {
            "PYTHONUTF8": "1",
            "PYTHONPATH": str(cfg.root_dir),
            "LITEPARSE_MODEL_DIR": str(cfg.ocria_cache_dir),
        },
    }
    if include_cwd:
        entry["cwd"] = str(cfg.root_dir)
    return entry


def register_mcp_in_file(target_path: Path, server_entry: dict[str, Any], server_key: str = "portable-doc-harness") -> Path:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] = {}
    if target_path.exists():
        raw_text = target_path.read_text(encoding="utf-8").strip()
        if raw_text:
            parsed = json.loads(raw_text)
            if isinstance(parsed, dict):
                data = parsed
                shutil.copy2(target_path, target_path.with_suffix(target_path.suffix + ".bak"))
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        servers = {}
        data["mcpServers"] = servers
    servers[server_key] = server_entry
    target_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return target_path


def unregister_mcp_in_file(target_path: Path, server_key: str = "portable-doc-harness") -> bool:
    if not target_path.exists():
        return False
    raw_text = target_path.read_text(encoding="utf-8").strip()
    if not raw_text:
        return False
    parsed = json.loads(raw_text)
    if not isinstance(parsed, dict):
        return False
    servers = parsed.get("mcpServers")
    if not isinstance(servers, dict) or server_key not in servers:
        return False
    shutil.copy2(target_path, target_path.with_suffix(target_path.suffix + ".bak"))
    del servers[server_key]
    target_path.write_text(json.dumps(parsed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return True


def generate_mcp_configs(cfg) -> Path:
    out_dir = cfg.mcp_configs_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    py_bin = _venv_python()
    root_str = str(cfg.root_dir)
    ocria_str = str(cfg.ocria_cache_dir)

    cloud_entry = _build_mcp_server_entry(cfg, include_cwd=False, allow_local_only=False)
    cursor_entry = _build_mcp_server_entry(cfg, include_cwd=True, allow_local_only=False)
    offline_entry = _build_mcp_server_entry(cfg, include_cwd=True, allow_local_only=True)

    agy_json = json.dumps({"mcpServers": {"portable-doc-harness": cloud_entry}}, ensure_ascii=False, indent=2)
    cursor_json = json.dumps({"mcpServers": {"portable-doc-harness": cursor_entry}}, ensure_ascii=False, indent=2)
    vscode_json = json.dumps(
        {
            "servers": {
                "portable-doc-harness": {
                    "type": "stdio",
                    "command": py_bin,
                    "args": ["-m", "src.mcp_server"],
                    "cwd": root_str,
                    "env": cloud_entry["env"],
                }
            }
        },
        ensure_ascii=False,
        indent=2,
    )
    offline_json = json.dumps({"mcpServers": {"portable-doc-harness": offline_entry}}, ensure_ascii=False, indent=2)

    (out_dir / "antigravity_mcp.json").write_text(agy_json + "\n", encoding="utf-8")
    (out_dir / "claude_desktop_mcp.json").write_text(agy_json + "\n", encoding="utf-8")
    (out_dir / "cursor_mcp.json").write_text(cursor_json + "\n", encoding="utf-8")
    (out_dir / "vscode_mcp.json").write_text(vscode_json + "\n", encoding="utf-8")
    (out_dir / "offline_local_mcp.json").write_text(offline_json + "\n", encoding="utf-8")

    # Project-scoped MCP configs (auto-discovered when opening the repo)
    (cfg.root_dir / ".mcp.json").write_text(cursor_json + "\n", encoding="utf-8")
    (cfg.root_dir / ".cursor").mkdir(parents=True, exist_ok=True)
    (cfg.root_dir / ".cursor" / "mcp.json").write_text(cursor_json + "\n", encoding="utf-8")
    (cfg.root_dir / ".vscode").mkdir(parents=True, exist_ok=True)
    (cfg.root_dir / ".vscode" / "mcp.json").write_text(vscode_json + "\n", encoding="utf-8")

    claude_cmd = (
        f'claude mcp add -e PYTHONUTF8=1 -e PYTHONPATH="{root_str}" '
        f'-e LITEPARSE_MODEL_DIR="{ocria_str}" portable-doc-harness -- '
        f'"{py_bin}" -m src.mcp_server'
    )
    (out_dir / "claude_code_command.txt").write_text(
        f"# Выполните из корня DocVault ({root_str}):\ncd \"{root_str}\" && {claude_cmd}\n",
        encoding="utf-8",
    )
    (out_dir / "PASTE_TO_AGENT_PROMPT.txt").write_text(
        f"Подключи локальный архив документов DocVault (portable-doc-harness) по MCP и проверь готовность.\n"
        f"Папка: {root_str}\n"
        f"1. Проверь: \"{py_bin}\" \"{cfg.root_dir / 'setup.py'}\" --mcp-configs --verify\n"
        f"2. При необходимости зарегистрируй: \"{py_bin}\" \"{cfg.root_dir / 'setup.py'}\" --register-mcp antigravity\n"
        f"3. Прочитай {cfg.root_dir / 'AGENTS.md'} и вызови get_harness_status().\n",
        encoding="utf-8",
    )
    return out_dir


def verify_installation(cfg) -> dict[str, Any]:
    from src.db import HarnessDB
    from src.embedder import LocalEmbedder

    errors: list[str] = []
    warnings: list[str] = []

    ocria_ok = _ocria_models_present(cfg.ocria_cache_dir) and _ocria_runtime_present(cfg.ocria_cache_dir)
    if not ocria_ok:
        errors.append(f"OCRia-nano weights/runtime missing in {cfg.ocria_cache_dir}")

    emb_dim = 0
    try:
        emb = LocalEmbedder(model_name=cfg.embedding_model_name, cache_dir=cfg.embedder_cache_dir)
        emb_dim = len(emb.embed_query("check"))
    except Exception as exc:
        errors.append(f"Embedder check failed: {exc}")

    reranker_ok = _ocria_models_present(cfg.ocria_cache_dir)
    if cfg.reranker_enabled:
        from src.reranker import LocalReranker
        try:
            rer = LocalReranker(
                enabled=True,
                backend=cfg.reranker_backend,
                model_name=cfg.reranker_model_name,
                cache_dir=cfg.reranker_cache_dir,
                allow_download=False,
            )
            reranker_ok = rer.is_cached()
        except Exception as exc:
            reranker_ok = False
            warnings.append(f"Reranker warning: {exc}")

    db = HarnessDB(cfg.db_path, embedding_dim=cfg.embedding_dimensions)
    stats = db.get_stats()
    integrity = db.check_integrity()

    mcp_ok = (cfg.mcp_configs_dir / "antigravity_mcp.json").is_file() and (cfg.root_dir / ".mcp.json").is_file()
    if not mcp_ok:
        warnings.append("MCP config files missing; run setup.py --mcp-configs")

    return {
        "ok": len(errors) == 0 and bool(integrity.get("ok")),
        "errors": errors,
        "warnings": warnings,
        "python_bin": _venv_python(),
        "ocria_nano_ok": ocria_ok,
        "embedder_dim": emb_dim,
        "reranker_ok": reranker_ok,
        "db_stats": stats,
        "db_integrity": integrity,
        "mcp_config_ok": mcp_ok,
        "project_mcp_ok": (cfg.root_dir / ".mcp.json").is_file(),
        "frontend_dist_ok": (ROOT_DIR / "frontend" / "dist" / "index.html").is_file(),
    }


def run_doctor(cfg) -> dict[str, Any]:
    ver = verify_installation(cfg)
    paths = client_mcp_paths()
    mcp_clients: dict[str, dict[str, Any]] = {}
    global_registered = False
    for name, p in paths.items():
        reg = False
        if p.exists():
            try:
                data = json.loads(p.read_text(encoding="utf-8") or "{}")
                reg = "portable-doc-harness" in (data.get("mcpServers") or {})
            except Exception:
                pass
        global_registered = global_registered or reg
        mcp_clients[name] = {"detected": p.parent.exists() or p.exists(), "registered": reg, "config_path": str(p)}

    backups = sorted(cfg.backups_dir.glob("harness_*.db"), reverse=True)
    return {
        **ver,
        "global_mcp_registered": global_registered,
        "mcp_clients": mcp_clients,
        "latest_backup": str(backups[0]) if backups else None,
        "missing": ver["errors"],
        "recommendations": ver["warnings"],
    }


def sync_installation(cfg, *, offline: bool = False) -> dict[str, Any]:
    cfg.ensure_directories()
    _pull_ocria_nano(cfg.ocria_cache_dir, offline=offline)
    _pull_embedder(cfg.embedding_model_name, cfg.embedder_cache_dir, offline=offline)
    _pull_reranker(cfg, offline=offline)
    generate_mcp_configs(cfg)
    return verify_installation(cfg)


def _git_run(args: list[str], cwd: Path, timeout: int = 15) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def check_github_updates(cfg, *, fetch: bool = True) -> dict[str, Any]:
    """Check current git commit/branch, schema version, and optional remote commits behind."""
    from datetime import datetime, timezone
    from src.db import SCHEMA_VERSION, HarnessDB

    repo = cfg.root_dir
    db = HarnessDB(cfg.db_path, embedding_dim=cfg.embedding_dimensions)
    schema_ver = getattr(db, "schema_version", SCHEMA_VERSION)

    cache_file = cfg.logs_dir / "update_check.json"
    cached: dict[str, Any] = {}
    if cache_file.is_file():
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8") or "{}")
        except Exception:
            cached = {}

    if not (repo / ".git").exists():
        return {
            "ok": True,
            "has_git": False,
            "has_remote": False,
            "update_available": False,
            "commits_behind": 0,
            "changelog": [],
            "schema_version": schema_ver,
            "message": "Папка запущена без .git — автообновление через git недоступно.",
        }

    branch = _git_run(["rev-parse", "--abbrev-ref", "HEAD"], repo).stdout.strip() or "main"
    commit = _git_run(["rev-parse", "--short", "HEAD"], repo).stdout.strip()
    dirty_lines = [
        ln for ln in _git_run(["status", "--porcelain", "--untracked-files=no"], repo).stdout.splitlines() if ln.strip()
    ]
    remote_url = _git_run(["remote", "get-url", "origin"], repo).stdout.strip()

    if not remote_url:
        res = {
            "ok": True,
            "has_git": True,
            "has_remote": False,
            "branch": branch,
            "current_commit": commit,
            "dirty_tracked": len(dirty_lines) > 0,
            "update_available": False,
            "commits_behind": 0,
            "changelog": [],
            "suggest_reanalyze": False,
            "schema_version": schema_ver,
            "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "message": "Remote origin не настроен (локальный репозиторий). Чтобы включить обновления, добавьте GitHub remote.",
        }
        cache_file.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
        return res

    fetch_ok = True
    fetch_err = ""
    if fetch:
        try:
            p = _git_run(["fetch", "--quiet", "origin", branch], repo, timeout=15)
            if p.returncode != 0:
                fetch_ok = False
                fetch_err = (p.stderr or p.stdout or "git fetch failed").strip()
        except Exception as exc:
            fetch_ok = False
            fetch_err = str(exc)
    elif cached.get("checked_at"):
        # Use cached remote info if within 24h and explicit fetch=False
        try:
            prev_dt = datetime.fromisoformat(str(cached["checked_at"]))
            age_sec = (datetime.now(timezone.utc) - prev_dt).total_seconds()
            if age_sec < 86400 and cached.get("current_commit") == commit:
                return {**cached, "schema_version": schema_ver}
        except Exception:
            pass

    behind_raw = _git_run(["rev-list", "--count", f"HEAD..origin/{branch}"], repo)
    commits_behind = int(behind_raw.stdout.strip()) if behind_raw.returncode == 0 and behind_raw.stdout.strip().isdigit() else 0
    changelog: list[str] = []
    suggest_reanalyze = False
    if commits_behind > 0:
        log_out = _git_run(["log", "--oneline", "-n", "10", f"HEAD..origin/{branch}"], repo).stdout.splitlines()
        changelog = [ln.strip() for ln in log_out if ln.strip()]
        diff_files = _git_run(["diff", "--name-only", f"HEAD..origin/{branch}"], repo).stdout.splitlines()
        suggest_reanalyze = any(f.strip() in {"src/parser.py", "src/db.py"} for f in diff_files)

    res = {
        "ok": fetch_ok,
        "has_git": True,
        "has_remote": True,
        "remote_url": remote_url,
        "branch": branch,
        "current_commit": commit,
        "dirty_tracked": len(dirty_lines) > 0,
        "update_available": commits_behind > 0,
        "commits_behind": commits_behind,
        "changelog": changelog,
        "suggest_reanalyze": suggest_reanalyze,
        "schema_version": schema_ver,
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "error": fetch_err,
        "message": (
            f"Доступно обновлений: {commits_behind}"
            if commits_behind > 0
            else ("Установлена актуальная версия." if fetch_ok else f"Не удалось проверить GitHub: {fetch_err}")
        ),
    }
    cache_file.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    return res


def apply_safe_github_update(cfg) -> dict[str, Any]:
    """Create hot SQLite backup first, fast-forward pull from GitHub if clean, run DB migrations and MCP config sync."""
    from src.db import HarnessDB

    db = HarnessDB(cfg.db_path, embedding_dim=cfg.embedding_dimensions)
    passphrase = cfg.resolve_master_key() if cfg.encrypt_vault else ""
    backup_path = db.checkpoint_and_backup(
        cfg.backups_dir,
        keep_count=max(5, int(getattr(cfg, "backup_keep_count", 3))),
        encrypt_passphrase=passphrase,
    )

    chk = check_github_updates(cfg, fetch=True)
    if not chk.get("has_git") or not chk.get("has_remote"):
        return {
            "ok": True,
            "updated": False,
            "backup_path": str(backup_path),
            "schema_version": chk.get("schema_version"),
            "message": f"Создан резервный снимок БД ({backup_path.name}). " + str(chk.get("message", "")),
        }

    if chk.get("dirty_tracked"):
        return {
            "ok": False,
            "updated": False,
            "backup_path": str(backup_path),
            "error": "В отслеживаемых файлах кода есть незакоммиченные изменения. Обновление остановлено для сохранности, бэкап БД создан.",
        }

    if int(chk.get("commits_behind") or 0) == 0:
        generate_mcp_configs(cfg)
        return {
            "ok": True,
            "updated": False,
            "backup_path": str(backup_path),
            "schema_version": getattr(db, "schema_version", 2),
            "message": f"Уже установлена последняя версия. Бэкап БД сохранён: {backup_path.name}",
        }

    branch = str(chk.get("branch") or "main")
    pull_proc = _git_run(["pull", "--ff-only", "origin", branch], cfg.root_dir, timeout=60)
    if pull_proc.returncode != 0:
        return {
            "ok": False,
            "updated": False,
            "backup_path": str(backup_path),
            "error": f"git pull --ff-only завершился ошибкой: {(pull_proc.stderr or pull_proc.stdout).strip()}",
        }

    # Re-run non-destructive schema migrations and MCP config generation
    db_after = HarnessDB(cfg.db_path, embedding_dim=cfg.embedding_dimensions)
    generate_mcp_configs(cfg)

    frontend_rebuilt = False
    npm_bin = shutil.which("npm")
    fe_dir = cfg.root_dir / "frontend"
    if npm_bin and (fe_dir / "package.json").is_file() and (fe_dir / "node_modules").is_dir():
        bproc = subprocess.run([npm_bin, "run", "build"], cwd=str(fe_dir), capture_output=True, text=True, timeout=120, check=False)
        frontend_rebuilt = bproc.returncode == 0

    new_commit = _git_run(["rev-parse", "--short", "HEAD"], cfg.root_dir).stdout.strip()
    return {
        "ok": True,
        "updated": True,
        "new_commit": new_commit,
        "backup_path": str(backup_path),
        "schema_version": getattr(db_after, "schema_version", 2),
        "frontend_rebuilt": frontend_rebuilt,
        "suggest_reanalyze": bool(chk.get("suggest_reanalyze")),
        "message": f"Обновлено до {new_commit}. Бэкап БД: {backup_path.name}. Все документы, память и задачи сохранены.",
    }


def main() -> None:
    from src.config import HarnessConfig
    from src.db import HarnessDB

    ap = argparse.ArgumentParser(description="DocVault setup & diagnostics")
    ap.add_argument("--non-interactive", action="store_true")
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--mcp-configs", action="store_true")
    ap.add_argument("--register-mcp", choices=["antigravity", "cursor", "claude-desktop"])
    ap.add_argument("--unregister-mcp", choices=["antigravity", "cursor", "claude-desktop"])
    ap.add_argument("--verify", action="store_true")
    ap.add_argument("--doctor", action="store_true")
    ap.add_argument("--sync", action="store_true")
    ap.add_argument("--check-update", action="store_true")
    ap.add_argument("--apply-update", action="store_true")
    ap.add_argument("--prune-screenshots", action="store_true")
    args = ap.parse_args()

    cfg = HarnessConfig.load()
    cfg.ensure_directories()

    if args.prune_screenshots:
        db = HarnessDB(cfg.db_path, embedding_dim=cfg.embedding_dimensions)
        res = db.prune_unneeded_page_screenshots(cfg.root_dir)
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
        entry = _build_mcp_server_entry(cfg, include_cwd=(args.register_mcp == "cursor"), allow_local_only=False)
        register_mcp_in_file(target, entry)
        _print(f"OK: MCP зарегистрирован в {target}")
        return

    if args.doctor:
        _print(json.dumps(run_doctor(cfg), ensure_ascii=False, indent=2))
        return

    if args.sync:
        _print(json.dumps(sync_installation(cfg, offline=args.offline), ensure_ascii=False, indent=2))
        return

    if args.check_update:
        _print(json.dumps(check_github_updates(cfg, fetch=True), ensure_ascii=False, indent=2))
        return

    if args.apply_update:
        _print(json.dumps(apply_safe_github_update(cfg), ensure_ascii=False, indent=2))
        return

    if args.mcp_configs and not (args.non_interactive or args.verify):
        out_dir = generate_mcp_configs(cfg)
        _print(f"OK: MCP-конфиги обновлены в {out_dir}")
        return

    _pull_ocria_nano(cfg.ocria_cache_dir, offline=args.offline)
    _pull_embedder(cfg.embedding_model_name, cfg.embedder_cache_dir, offline=args.offline)
    _pull_reranker(cfg, offline=args.offline)

    db = HarnessDB(cfg.db_path, embedding_dim=cfg.embedding_dimensions)
    stats = db.get_stats()
    out_dir = generate_mcp_configs(cfg)

    _print(f"\nDocVault готов: {cfg.db_path} (sqlite-vec: {stats['sqlite_vec_enabled']}, trigram: {stats['trigram_enabled']})")
    _print(f"MCP-конфиги: {out_dir} и .mcp.json | Запуск UI: ./start.sh -> http://127.0.0.1:{cfg.web_port}")

    if args.verify:
        rep = verify_installation(cfg)
        _print("\n[verify] Проверка:")
        _print(json.dumps(rep, ensure_ascii=False, indent=2))
        if not rep["ok"]:
            sys.exit(1)


if __name__ == "__main__":
    main()
