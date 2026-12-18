"""Local inter-process coordinator IPC (AF_UNIX 0600 on POSIX, Named Pipe on Windows) for DocVault."""

from __future__ import annotations

import hashlib
import os
import stat
import threading
from multiprocessing.connection import Client, Listener
from pathlib import Path
from typing import Any


def _ipc_authkey(cfg: Any) -> bytes:
    seed = f"docvault-ipc:{getattr(cfg, 'vault_id', '') or cfg.root_dir.resolve()}"
    return hashlib.sha256(seed.encode("utf-8")).digest()


def _ipc_address(cfg: Any) -> tuple[str, str, Path | None]:
    root_hash = hashlib.sha256(str(cfg.root_dir.resolve()).encode("utf-8")).hexdigest()[:16]
    if os.name == "nt":
        return (rf"\\.\pipe\DocVault_{root_hash}", "AF_PIPE", None)
    import tempfile

    tmp_base = Path(tempfile.gettempdir())
    sock_path = tmp_base / f"dv_ipc_{root_hash}.sock"
    pid_path = tmp_base / f"dv_ipc_{root_hash}.pid"
    return (str(sock_path), "AF_UNIX", pid_path)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _cleanup_stale_unix_socket(sock_str: str, pid_path: Path | None) -> None:
    if os.name == "nt":
        return
    sock = Path(sock_str)
    if pid_path and pid_path.is_file():
        try:
            old_pid = int(pid_path.read_text(encoding="utf-8").strip() or "0")
            if old_pid != os.getpid() and _pid_alive(old_pid):
                return
        except Exception:
            pass
    if sock.exists():
        try:
            sock.unlink(missing_ok=True)
        except OSError:
            pass


class VaultCoordinatorServer:
    """In-process IPC server exposing unlocked session state to local MCP/CLI processes."""

    def __init__(self, cfg: Any) -> None:
        self.cfg = cfg
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._listener: Listener | None = None
        self._addr, self._family, self._pid_path = _ipc_address(cfg)
        self._authkey = _ipc_authkey(cfg)

    def start(self) -> bool:
        _cleanup_stale_unix_socket(self._addr, self._pid_path)
        try:
            self._listener = Listener(self._addr, family=self._family, authkey=self._authkey)
        except OSError:
            return False
        if os.name != "nt":
            try:
                os.chmod(self._addr, stat.S_IRUSR | stat.S_IWUSR)
            except OSError:
                pass
            if self._pid_path:
                try:
                    self._pid_path.write_text(str(os.getpid()), encoding="utf-8")
                except OSError:
                    pass
        self._thread = threading.Thread(target=self._serve_loop, name="dv-vault-ipc", daemon=True)
        self._thread.start()
        return True

    def _serve_loop(self) -> None:
        from .crypto_vault import clear_session_master_key, resolve_master_key_with_source, set_session_master_key

        assert self._listener is not None
        while not self._stop.is_set():
            try:
                conn = self._listener.accept()
            except Exception:
                break
            try:
                req = conn.recv()
                if not isinstance(req, dict):
                    conn.send({"ok": False, "error": "invalid_request"})
                    continue
                cmd = str(req.get("cmd") or "")
                if cmd == "ping":
                    conn.send({"ok": True, "pid": os.getpid()})
                elif cmd == "get_session_key":
                    key, src = resolve_master_key_with_source(self.cfg, allow_ipc=False)
                    conn.send({"ok": bool(key), "key": key, "source": src})
                elif cmd == "set_session_key":
                    key = str(req.get("key") or "")
                    if key:
                        set_session_master_key(self.cfg, key)
                    conn.send({"ok": bool(key)})
                elif cmd == "clear_session_key":
                    clear_session_master_key(self.cfg)
                    conn.send({"ok": True})
                elif cmd == "get_status":
                    key, src = resolve_master_key_with_source(self.cfg, allow_ipc=False)
                    conn.send({"ok": True, "locked": bool(self.cfg.encrypt_vault and not key), "source": src, "pid": os.getpid()})
                else:
                    conn.send({"ok": False, "error": f"unknown_cmd:{cmd}"})
            except Exception:
                pass
            finally:
                try:
                    conn.close()
                except Exception:
                    pass

    def stop(self) -> None:
        self._stop.set()
        if self._listener is not None:
            try:
                self._listener.close()
            except Exception:
                pass
            self._listener = None
        if os.name != "nt":
            try:
                Path(self._addr).unlink(missing_ok=True)
            except OSError:
                pass
            if self._pid_path:
                try:
                    self._pid_path.unlink(missing_ok=True)
                except OSError:
                    pass


def _ipc_call(cfg: Any, payload: dict[str, Any], timeout: float = 0.5) -> dict[str, Any] | None:
    addr, family, _ = _ipc_address(cfg)
    if family == "AF_UNIX" and not Path(addr).exists():
        return None
    authkey = _ipc_authkey(cfg)
    try:
        conn = Client(addr, family=family, authkey=authkey)
        try:
            conn.send(payload)
            if conn.poll(timeout):
                resp = conn.recv()
                return resp if isinstance(resp, dict) else None
        finally:
            conn.close()
    except Exception:
        return None
    return None


def fetch_key_from_coordinator(cfg: Any) -> str:
    resp = _ipc_call(cfg, {"cmd": "get_session_key"})
    if resp and resp.get("ok"):
        return str(resp.get("key") or "")
    return ""


def push_key_to_coordinator(cfg: Any, key: str) -> bool:
    if not key:
        return False
    resp = _ipc_call(cfg, {"cmd": "set_session_key", "key": key})
    return bool(resp and resp.get("ok"))


def clear_key_in_coordinator(cfg: Any) -> bool:
    resp = _ipc_call(cfg, {"cmd": "clear_session_key"})
    return bool(resp and resp.get("ok"))
