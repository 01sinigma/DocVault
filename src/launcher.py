"""Unified single-process DocVault launcher: Web UI + Inbox Watcher + Vault IPC Coordinator."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import BinaryIO

if os.name == "nt":
    import msvcrt
else:
    import fcntl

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
from .ingest import _INGEST_THREAD_LOCK, wait_for_active_ingests, watch_inbox
from .logging_utils import log_event
from .setup_cli import generate_mcp_configs
from .updater import clear_pending_restart
from .vault_ipc import VaultCoordinatorServer

RESTART_EXIT_CODE = 42

_ACTIVE_SERVER: uvicorn.Server | None = None
_ACTIVE_STOP_EVENT: threading.Event | None = None
_RESTART_REQUESTED = threading.Event()


def request_graceful_restart(*, delay_sec: float = 0.35) -> bool:
    if _ACTIVE_SERVER is None or os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    _RESTART_REQUESTED.set()

    def _trigger() -> None:
        if _ACTIVE_STOP_EVENT is not None:
            _ACTIVE_STOP_EVENT.set()
        if _ACTIVE_SERVER is not None:
            _ACTIVE_SERVER.should_exit = True

    t = threading.Timer(max(0.05, float(delay_sec)), _trigger)
    t.daemon = True
    t.start()
    return True


def _safe_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _acquire_launcher_lock(lock_path: Path) -> BinaryIO | None:
    """Acquire non-blocking exclusive lock preventing concurrent DocVault launcher instances."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+b")
    try:
        if os.name == "nt":
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"0")
                fh.flush()
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
        else:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)  # type: ignore[attr-defined]
    except OSError:
        try:
            fh.close()
        except OSError:
            pass
        return None

    try:
        fh.seek(0)
        if os.name != "nt":
            fh.truncate(0)
            fh.write(f"{os.getpid()}\n".encode("ascii"))
        else:
            fh.write(f"{os.getpid():<16}\n".encode("ascii"))
        fh.flush()
    except OSError:
        pass
    return fh


def _release_launcher_lock(fh: BinaryIO | None) -> None:
    if fh is None:
        return
    try:
        if os.name == "nt":
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
        else:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)  # type: ignore[attr-defined]
    except OSError:
        pass
    try:
        fh.close()
    except OSError:
        pass


def _perform_restart_handoff(cfg: HarnessConfig) -> None:
    """Hand off execution to a fresh launcher process after releasing the single-instance lock."""
    if os.environ.get("DOCVAULT_SUPERVISED") == "1":
        sys.exit(RESTART_EXIT_CODE)
    elif os.name != "nt":
        os.execv(sys.executable, [sys.executable, "-m", "src.launcher", *sys.argv[1:]])
    else:
        subprocess.Popen(
            [sys.executable, "-m", "src.launcher", *sys.argv[1:]],
            cwd=str(cfg.root_dir),
            env=os.environ.copy(),
            stdin=subprocess.DEVNULL,
            close_fds=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0),
        )


def main() -> None:
    global _ACTIVE_SERVER, _ACTIVE_STOP_EVENT
    _RESTART_REQUESTED.clear()
    _safe_stdio()
    cfg = HarnessConfig.load()

    lock_path = cfg.db_path.parent / ".launcher.lock"
    lock_fh = _acquire_launcher_lock(lock_path)
    if lock_fh is None:
        print(
            f"[DocVault] Another DocVault launcher instance is already running ({lock_path}). Exiting.",
            flush=True,
        )
        return

    try:
        cfg.ensure_directories()
        try:
            clear_pending_restart(cfg)
        except Exception:
            pass
        os.environ.setdefault("LITEPARSE_MODEL_DIR", str(cfg.ocria_cache_dir))

        # Auto-repair .mcp.json & client configs (write-on-diff) when moved across OSes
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
        orig_handle_exit = server.handle_exit

        def _wrapped_handle_exit(sig: int, frame: object) -> None:
            stop_event.set()
            orig_handle_exit(sig, frame)  # type: ignore[arg-type]

        server.handle_exit = _wrapped_handle_exit  # type: ignore[method-assign]

        def _handle_signal(_sig: int, _frame: object) -> None:
            stop_event.set()
            server.should_exit = True

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, _handle_signal)
            except Exception:
                pass

        _ACTIVE_SERVER = server
        _ACTIVE_STOP_EVENT = stop_event
        try:
            server.run()
        finally:
            _ACTIVE_SERVER = None
            _ACTIVE_STOP_EVENT = None
            print("\n[stop] Остановка сервисов DocVault и резервное копирование БД...", flush=True)
            stop_event.set()
            if watch_thread is not None:
                watch_thread.join(timeout=15.0)
            web_jobs_mod = sys.modules.get("src.web_jobs")
            jm = getattr(web_jobs_mod, "job_manager", None) if web_jobs_mod is not None else None
            if jm is not None:
                try:
                    jm.shutdown(wait=True)
                except Exception as exc:
                    log_event(cfg.logs_dir, "launcher", "job_shutdown_failed", {"error": str(exc)}, level="WARNING")
            wait_for_active_ingests(timeout=15.0)
            ingest_locked = False
            try:
                ingest_locked = _INGEST_THREAD_LOCK.acquire(timeout=5.0)
            except Exception:
                ingest_locked = False
            try:
                runtime_mod = sys.modules.get("src.runtime")
                get_mm = getattr(runtime_mod, "get_model_manager", None) if runtime_mod is not None else None
                if callable(get_mm):
                    try:
                        get_mm().clear_models()
                    except Exception as exc:
                        log_event(cfg.logs_dir, "launcher", "model_clear_failed", {"error": str(exc)}, level="WARNING")
                try:
                    if cfg.encrypt_vault:
                        if cfg.resolve_master_key():
                            seal_active_vault_session(
                                cfg,
                                backups_dir=cfg.backups_dir,
                                keep_count=cfg.backup_keep_count,
                                force=True,
                            )
                    else:
                        db = HarnessDB(resolve_runtime_db_path(cfg), embedding_dim=cfg.embedding_dimensions)
                        db.checkpoint_and_backup(cfg.backups_dir, keep_count=cfg.backup_keep_count)
                except Exception as exc:
                    log_event(cfg.logs_dir, "launcher", "shutdown_backup_failed", {"error": str(exc)}, level="WARNING")
                close_vault_sessions(seal=False)
            finally:
                if ingest_locked:
                    try:
                        _INGEST_THREAD_LOCK.release()
                    except Exception:
                        pass
            coord.stop()
            print("[stop] Готово.", flush=True)
    finally:
        _release_launcher_lock(lock_fh)

    if _RESTART_REQUESTED.is_set():
        _perform_restart_handoff(cfg)


if __name__ == "__main__":
    # When invoked via `python -m src.launcher`, register __main__ under `src.launcher`
    # so `from .launcher import request_graceful_restart` inside FastAPI shares state.
    sys.modules.setdefault("src.launcher", sys.modules[__name__])
    if "src" in sys.modules:
        setattr(sys.modules["src"], "launcher", sys.modules["src.launcher"])
    main()
