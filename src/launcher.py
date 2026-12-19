"""Unified single-process DocVault launcher: Web UI + Inbox Watcher + Vault IPC Coordinator."""

from __future__ import annotations

import os
import signal
import sys
import threading
import time
from pathlib import Path

import uvicorn

from .config import HarnessConfig, detect_cloud_sync_path
from .crypto_vault import (
    VaultKeyError,
    close_vault_sessions,
    ensure_or_init_master_key,
    resolve_runtime_db_path,
    seal_active_vault_session,
)
from .db import HarnessDB
from .i18n import t as i18n_t
from .ingest import watch_inbox
from .logging_utils import log_event
from .setup_cli import generate_mcp_configs
from .vault_ipc import VaultCoordinatorServer


def _safe_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main() -> None:
    _safe_stdio()
    cfg = HarnessConfig.load()
    cfg.ensure_directories()
    os.environ.setdefault("LITEPARSE_MODEL_DIR", str(cfg.ocria_cache_dir))

    # Auto-repair .mcp.json & client configs when moved across OSes (e.g. USB SSD macOS <-> Windows)
    try:
        generate_mcp_configs(cfg)
    except Exception:
        pass

    cloud_warn = detect_cloud_sync_path(cfg.db_path)
    if cloud_warn:
        print(
            f"[WARN] Папка DocVault расположена внутри {cloud_warn}. "
            "Рекомендуется переместить архив на локальный/внешний диск без автосинхронизации БД.",
            flush=True,
        )

    _, _, is_locked = ensure_or_init_master_key(cfg)

    coord = VaultCoordinatorServer(cfg)
    coord.start()

    stop_event = threading.Event()
    watch_thread: threading.Thread | None = None

    def _start_watcher_when_unlocked() -> None:
        while not stop_event.is_set():
            if cfg.encrypt_vault and not cfg.resolve_master_key():
                stop_event.wait(1.0)
                continue
            try:
                watch_inbox(cfg, stop_event=stop_event)
            except VaultKeyError:
                stop_event.wait(1.0)
            except Exception as exc:
                log_event(cfg.logs_dir, "launcher", "watch_error", {"error": str(exc)}, level="ERROR")
                stop_event.wait(2.0)

    watch_thread = threading.Thread(target=_start_watcher_when_unlocked, name="dv-watch-loop", daemon=True)
    watch_thread.start()

    loc = cfg.effective_locale()
    host = cfg.web_host
    port = cfg.web_port
    ui_url = f"http://{'127.0.0.1' if host in {'0.0.0.0', '::', ''} else host}:{port}"
    print(i18n_t("cli_starting_server", loc, url=ui_url), flush=True)
    if is_locked:
        print(f"[DocVault] {i18n_t('vault_locked_error', loc)}", flush=True)

    uv_config = uvicorn.Config(
        "src.web_ui:app",
        host=host,
        port=port,
        log_level="warning",
        access_log=False,
    )
    server = uvicorn.Server(uv_config)

    def _handle_signal(_sig: int, _frame: object) -> None:
        stop_event.set()
        server.should_exit = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle_signal)
        except Exception:
            pass

    try:
        server.run()
    finally:
        print("\n[stop] Остановка сервисов DocVault и резервное копирование БД...", flush=True)
        stop_event.set()
        if watch_thread is not None:
            watch_thread.join(timeout=15.0)
        try:
            if cfg.encrypt_vault:
                if cfg.resolve_master_key():
                    seal_active_vault_session(cfg, backups_dir=cfg.backups_dir, keep_count=cfg.backup_keep_count, force=True)
            else:
                db = HarnessDB(resolve_runtime_db_path(cfg), embedding_dim=cfg.embedding_dimensions)
                db.checkpoint_and_backup(cfg.backups_dir, keep_count=cfg.backup_keep_count)
        except Exception as exc:
            log_event(cfg.logs_dir, "launcher", "shutdown_backup_failed", {"error": str(exc)}, level="WARNING")
        close_vault_sessions(seal=False)
        coord.stop()
        print("[stop] Готово.", flush=True)


if __name__ == "__main__":
    main()
