"""Local inter-process coordinator IPC (length-prefixed JSON over AF_UNIX 0600 on POSIX, loopback TCP + token on Windows)."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import socket
import stat
import struct
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable

from .crypto_vault import _atomic_write_bytes

MAX_IPC_PAYLOAD_BYTES = 1024 * 1024
_MAX_INFLIGHT_CLIENTS = 16

_COORDINATORS_LOCK = threading.Lock()
_ACTIVE_LOCAL_COORDINATORS: dict[str, VaultCoordinatorServer] = {}
_UMASK_LOCK = threading.Lock()
_LISTENERS_LOCK = threading.Lock()
_IPC_EVENT_LISTENERS: dict[str, list[Callable[[str, dict[str, Any]], None]]] = {}


def _root_key(cfg: Any) -> str:
    return str(cfg.root_dir.resolve())


def _ipc_dir(cfg: Any) -> Path:
    return Path(cfg.db_path).parent / ".ipc"


def _restrict_windows_acl(path: Path, *, is_dir: bool = False) -> None:
    """Best-effort NTFS ACL hardening on Windows so other local OS users cannot read IPC tokens."""
    if os.name != "nt":
        return
    try:
        user = os.environ.get("USERNAME", "").strip()
        domain = os.environ.get("USERDOMAIN", "").strip()
        principal = f"{domain}\\{user}" if (domain and user) else user
        if not principal:
            proc_w = subprocess.run(
                ["whoami"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            principal = (proc_w.stdout or "").strip()
        if not principal:
            return
        perm = "(OI)(CI)F" if is_dir else "F"
        subprocess.run(
            [
                "icacls",
                str(path),
                "/inheritance:r",
                "/grant:r",
                f"{principal}:{perm}",
                f"*S-1-5-32-544:{perm}",
            ],
            capture_output=True,
            timeout=5,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        return


def _ensure_private_dir(path: Path) -> None:
    if os.name == "nt":
        if path.is_symlink():
            raise PermissionError(f"IPC directory must not be a symlink: {path}")
        if path.exists() and not path.is_dir():
            raise PermissionError(f"IPC path is not a directory: {path}")
        path.mkdir(parents=True, exist_ok=True)
        _restrict_windows_acl(path, is_dir=True)
        return
    if path.is_symlink():
        raise PermissionError(f"IPC directory must not be a symlink: {path}")
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    except FileExistsError:
        pass
    try:
        st = os.lstat(path)
        if not stat.S_ISDIR(st.st_mode):
            raise PermissionError(f"IPC path is not a directory: {path}")
        if st.st_uid != os.getuid():
            raise PermissionError(f"IPC directory owned by unexpected uid {st.st_uid}: {path}")
        os.chmod(path, 0o700)
        st = os.lstat(path)
    except PermissionError:
        raise
    except OSError as exc:
        raise PermissionError(f"Cannot secure IPC directory {path}: {exc}") from exc
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or (st.st_mode & 0o077) != 0:
        raise PermissionError(f"Insecure IPC directory permissions or ownership: {path}")


def _unix_socket_path(cfg: Any, ipc_dir: Path) -> tuple[Path, bool]:
    cand = ipc_dir / "vault.sock"
    # macOS/BSD AF_UNIX sun_path is capped at 104 bytes; fall back to a short 0700 temp subdir when needed.
    if len(str(cand).encode("utf-8")) < 100:
        return cand, False
    root_hash = hashlib.sha256(_root_key(cfg).encode("utf-8")).hexdigest()[:12]
    tmp_dir = Path(tempfile.gettempdir()) / f"dv_ipc_{os.getuid()}_{root_hash}"
    return tmp_dir / "vault.sock", True


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _read_pid(pid_path: Path | None) -> int:
    if pid_path is None or not pid_path.is_file():
        return 0
    try:
        return int(pid_path.read_text(encoding="utf-8").strip() or "0")
    except Exception:
        return 0


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    chunks: list[bytes] = []
    remaining = n
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:
            raise ConnectionError("IPC socket closed before receiving full payload")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _send_msg(sock: socket.socket, payload: dict[str, Any]) -> None:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(body) > MAX_IPC_PAYLOAD_BYTES:
        raise ValueError("IPC payload exceeds 1 MB limit")
    sock.sendall(struct.pack(">I", len(body)) + body)


def _recv_msg(sock: socket.socket) -> dict[str, Any]:
    header = _recv_exact(sock, 4)
    (size,) = struct.unpack(">I", header)
    if size == 0 or size > MAX_IPC_PAYLOAD_BYTES:
        raise ValueError(f"Invalid IPC frame size: {size}")
    raw = _recv_exact(sock, size)
    obj = json.loads(raw.decode("utf-8"))
    if not isinstance(obj, dict):
        raise ValueError("IPC message must be a JSON object")
    return obj


def _verify_peer_uid(conn: socket.socket) -> bool:
    if os.name == "nt":
        return True
    if hasattr(socket, "SO_PEERCRED"):
        try:
            raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("=iII"))
            _pid, uid, _gid = struct.unpack("=iII", raw)
            return uid == os.getuid()
        except (OSError, struct.error):
            return False
    if hasattr(socket, "LOCAL_PEERCRED"):
        try:
            sol_local = getattr(socket, "SOL_LOCAL", 0)
            raw = conn.getsockopt(sol_local, socket.LOCAL_PEERCRED, 128)
            ver, uid = struct.unpack("=II", raw[:8])
            return ver == 0 and uid == os.getuid()
        except (OSError, struct.error):
            return False
    if hasattr(os, "getpeereid"):
        try:
            uid, _gid = os.getpeereid(conn.fileno())
            return uid == os.getuid()
        except OSError:
            return False
    return True


def _socket_call(ipc_dir: Path, payload: dict[str, Any], timeout: float) -> dict[str, Any] | None:
    info_path = ipc_dir / "ipc.json"
    token_path = ipc_dir / "ipc.token"
    if not info_path.is_file() or not token_path.is_file():
        return None
    try:
        info = json.loads(info_path.read_text(encoding="utf-8"))
        token = token_path.read_text(encoding="utf-8").strip()
    except Exception:
        return None
    if not isinstance(info, dict) or not token:
        return None

    family = str(info.get("family") or "")
    sock: socket.socket | None = None
    try:
        if family == "AF_UNIX" and os.name != "nt":
            sock_str = str(info.get("sock_path") or "")
            if not sock_str or not Path(sock_str).exists():
                return None
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(timeout)
            sock.connect(sock_str)
            if not _verify_peer_uid(sock):
                return None
        elif family == "AF_INET":
            host = str(info.get("host") or "127.0.0.1")
            port = int(info.get("port") or 0)
            if port <= 0:
                return None
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(timeout)
            sock.connect((host, port))
        else:
            return None

        outbound = dict(payload)
        outbound["token"] = token
        _send_msg(sock, outbound)
        return _recv_msg(sock)
    except Exception:
        return None
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass


def register_ipc_event_listener(cfg: Any, callback: Callable[[str, dict[str, Any]], None]) -> None:
    """Register an in-process listener invoked on coordinator 'change' and 'navigate' events."""
    rk = _root_key(cfg)
    with _LISTENERS_LOCK:
        cbs = _IPC_EVENT_LISTENERS.setdefault(rk, [])
        if callback not in cbs:
            cbs.append(callback)


def _emit_ipc_event(cfg: Any, event_type: str, payload: dict[str, Any]) -> int:
    rk = _root_key(cfg)
    with _LISTENERS_LOCK:
        cbs = list(_IPC_EVENT_LISTENERS.get(rk, ()))
    delivered = 0
    for cb in cbs:
        try:
            res = cb(event_type, dict(payload))
            if isinstance(res, bool):
                delivered += 1 if res else 0
            elif isinstance(res, int):
                delivered += max(0, res)
            else:
                delivered += 1
        except Exception:
            pass
    return delivered


class VaultCoordinatorServer:
    """In-process IPC server exposing unlocked session state and UI event hooks to local MCP/CLI processes."""

    def __init__(self, cfg: Any) -> None:
        self.cfg = cfg
        self._root_key = _root_key(cfg)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._sock: socket.socket | None = None
        self._ipc_dir_path = _ipc_dir(cfg)
        self._pid_path = self._ipc_dir_path / "ipc.pid"
        self._info_path = self._ipc_dir_path / "ipc.json"
        self._token_path = self._ipc_dir_path / "ipc.token"
        self._sock_path: Path | None = None
        self._used_tmp_sock_dir = False
        self._session_token = ""
        self._owns_socket = False
        self._client_sem = threading.Semaphore(_MAX_INFLIGHT_CLIENTS)

    def _is_other_live_coordinator(self) -> bool:
        with _COORDINATORS_LOCK:
            existing = _ACTIVE_LOCAL_COORDINATORS.get(self._root_key)
            if existing is not None and existing is not self and not existing._stop.is_set():
                return True
        old_pid = _read_pid(self._pid_path)
        if old_pid <= 0 or old_pid == os.getpid() or not _pid_alive(old_pid):
            return False
        resp = _socket_call(self._ipc_dir_path, {"cmd": "ping"}, timeout=0.3)
        return bool(resp and resp.get("ok"))

    def start(self) -> bool:
        if self._owns_socket and self._sock is not None and not self._stop.is_set():
            return True
        _ensure_private_dir(self._ipc_dir_path)
        if self._is_other_live_coordinator():
            return False

        sock: socket.socket | None = None
        info: dict[str, Any]
        try:
            if os.name == "nt":
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.bind(("127.0.0.1", 0))
                sock.listen(32)
                host, port = sock.getsockname()[:2]
                info = {"family": "AF_INET", "host": str(host), "port": int(port), "pid": os.getpid()}
            else:
                sock_path, used_tmp = _unix_socket_path(self.cfg, self._ipc_dir_path)
                self._sock_path = sock_path
                self._used_tmp_sock_dir = used_tmp
                _ensure_private_dir(sock_path.parent)
                try:
                    sock_path.unlink(missing_ok=True)
                except OSError:
                    pass
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                with _UMASK_LOCK:
                    old_umask = os.umask(0o177)
                    try:
                        sock.bind(str(sock_path))
                    finally:
                        os.umask(old_umask)
                try:
                    os.chmod(sock_path, 0o600)
                except OSError:
                    pass
                sock.listen(32)
                info = {"family": "AF_UNIX", "sock_path": str(sock_path), "pid": os.getpid()}

            token = secrets.token_hex(32)
            _atomic_write_bytes(self._token_path, token.encode("utf-8"), mode=0o600)
            _restrict_windows_acl(self._token_path, is_dir=False)
            _atomic_write_bytes(
                self._info_path,
                json.dumps(info, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
                mode=0o600,
            )
            _restrict_windows_acl(self._info_path, is_dir=False)
            _atomic_write_bytes(self._pid_path, str(os.getpid()).encode("utf-8"), mode=0o600)
        except Exception:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
            return False

        self._session_token = token
        self._sock = sock
        self._sock.settimeout(0.5)
        self._owns_socket = True
        with _COORDINATORS_LOCK:
            _ACTIVE_LOCAL_COORDINATORS[self._root_key] = self

        self._stop.clear()
        self._thread = threading.Thread(target=self._serve_loop, name="dv-vault-ipc", daemon=True)
        self._thread.start()
        return True

    def handle_command(self, req: dict[str, Any]) -> dict[str, Any]:
        from .crypto_vault import (
            clear_session_master_key,
            is_manually_locked,
            resolve_master_key_with_source,
            set_manual_lock,
            set_session_master_key,
        )

        cmd = str(req.get("cmd") or "")
        if cmd == "ping":
            return {"ok": True, "pid": os.getpid()}
        if cmd == "get_session_key":
            key, src = resolve_master_key_with_source(self.cfg, allow_ipc=False)
            return {"ok": bool(key), "key": key, "source": src}
        if cmd == "set_session_key":
            from .crypto_vault import verify_vault_passphrase

            key = str(req.get("key") or "")
            if not key:
                return {"ok": False, "error": "empty_key"}
            if getattr(self.cfg, "encrypt_vault", False) and not verify_vault_passphrase(self.cfg, key):
                return {"ok": False, "error": "invalid_passphrase"}
            set_session_master_key(self.cfg, key)
            return {"ok": True}
        if cmd == "clear_session_key":
            manual_lock = bool(req.get("manual_lock", False))
            clear_session_master_key(self.cfg, manual_lock=manual_lock)
            return {"ok": True, "manual_lock": manual_lock}
        if cmd == "get_status":
            key, src = resolve_master_key_with_source(self.cfg, allow_ipc=False)
            return {
                "ok": True,
                "locked": bool(getattr(self.cfg, "encrypt_vault", False) and not key),
                "manual_lock": is_manually_locked(self.cfg),
                "source": src,
                "pid": os.getpid(),
            }
        if cmd == "set_manual_lock":
            locked = bool(req.get("locked", False))
            set_manual_lock(self.cfg, locked)
            if locked:
                clear_session_master_key(self.cfg, manual_lock=True)
            return {"ok": True, "manual_lock": is_manually_locked(self.cfg)}
        if cmd == "get_manual_lock":
            return {"ok": True, "manual_lock": is_manually_locked(self.cfg)}
        if cmd == "notify_change":
            payload = req.get("payload")
            delivered = _emit_ipc_event(self.cfg, "change", payload if isinstance(payload, dict) else {})
            return {"ok": True, "subscribers": delivered}
        if cmd == "navigate":
            doc_id = str(req.get("doc_id") or "")
            try:
                page_num = max(1, int(req.get("page_num") or 1))
            except (TypeError, ValueError):
                page_num = 1
            delivered = _emit_ipc_event(self.cfg, "navigate", {"doc_id": doc_id, "page_num": page_num})
            return {"ok": True, "subscribers": delivered, "delivered": delivered > 0}
        return {"ok": False, "error": f"unknown_cmd:{cmd}"}

    def _handle_client(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(2.0)
            if not _verify_peer_uid(conn):
                try:
                    _send_msg(conn, {"ok": False, "error": "unauthorized_peer"})
                except Exception:
                    pass
                return
            req = _recv_msg(conn)
            req_token = str(req.get("token") or "")
            if not self._session_token or not hmac.compare_digest(req_token, self._session_token):
                _send_msg(conn, {"ok": False, "error": "invalid_token"})
                return
            resp = self.handle_command(req)
            _send_msg(conn, resp)
        except Exception:
            pass
        finally:
            self._client_sem.release()
            try:
                conn.close()
            except Exception:
                pass

    def _serve_loop(self) -> None:
        while not self._stop.is_set():
            sock = self._sock
            if sock is None:
                break
            try:
                conn, _addr = sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            if not self._client_sem.acquire(timeout=0.1):
                try:
                    conn.close()
                except Exception:
                    pass
                continue
            t = threading.Thread(target=self._handle_client, args=(conn,), name="dv-ipc-client", daemon=True)
            try:
                t.start()
            except Exception:
                self._client_sem.release()
                try:
                    conn.close()
                except Exception:
                    pass

    def stop(self) -> None:
        self._stop.set()
        with _COORDINATORS_LOCK:
            if _ACTIVE_LOCAL_COORDINATORS.get(self._root_key) is self:
                _ACTIVE_LOCAL_COORDINATORS.pop(self._root_key, None)

        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None

        if self._thread is not None and self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=1.5)
        self._thread = None

        if self._owns_socket:
            recorded_pid = _read_pid(self._pid_path)
            if recorded_pid == os.getpid():
                for p in (self._sock_path, self._info_path, self._token_path, self._pid_path):
                    if p is not None:
                        try:
                            p.unlink(missing_ok=True)
                        except OSError:
                            pass
                if self._used_tmp_sock_dir and self._sock_path is not None:
                    try:
                        self._sock_path.parent.rmdir()
                    except OSError:
                        pass
            self._owns_socket = False


def _ipc_call(cfg: Any, payload: dict[str, Any], timeout: float = 0.5) -> dict[str, Any] | None:
    rk = _root_key(cfg)
    with _COORDINATORS_LOCK:
        local = _ACTIVE_LOCAL_COORDINATORS.get(rk)
    if local is not None and not local._stop.is_set():
        return local.handle_command(payload)
    return _socket_call(_ipc_dir(cfg), payload, timeout=timeout)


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


def clear_key_in_coordinator(cfg: Any, *, manual_lock: bool = False) -> bool:
    resp = _ipc_call(cfg, {"cmd": "clear_session_key", "manual_lock": bool(manual_lock)})
    return bool(resp and resp.get("ok"))


def set_manual_lock_in_coordinator(cfg: Any, locked: bool) -> bool:
    resp = _ipc_call(cfg, {"cmd": "set_manual_lock", "locked": bool(locked)})
    return bool(resp and resp.get("ok"))


def get_manual_lock_from_coordinator(cfg: Any) -> bool:
    resp = _ipc_call(cfg, {"cmd": "get_manual_lock"})
    return bool(resp and resp.get("ok") and resp.get("manual_lock"))


def notify_coordinator_change(cfg: Any, payload: dict[str, Any] | None = None) -> bool:
    resp = _ipc_call(cfg, {"cmd": "notify_change", "payload": payload or {}})
    return bool(resp and resp.get("ok"))


def send_coordinator_navigate(cfg: Any, doc_id: str = "", page_num: int = 1) -> bool:
    resp = _ipc_call(cfg, {"cmd": "navigate", "doc_id": str(doc_id or ""), "page_num": int(page_num or 1)})
    return bool(resp and resp.get("ok") and int(resp.get("subscribers") or 0) > 0)
