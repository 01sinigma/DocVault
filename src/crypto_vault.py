"""AES-256-GCM encryption layer for DocVault's analytical core (in-memory SQLite + parsed + Obsidian + backups).

User-facing files in data/archive/ and data/originals/ remain plain and directly accessible in Finder/Explorer.
"""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterator

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

if os.name == "nt":
    import msvcrt
else:
    import fcntl

MAGIC = b"PDHENC1\x00"
MAGIC_V2 = b"PDHENC2\x00"
SALT_LEN = 16
NONCE_LEN = 12
PBKDF2_ITERS = 200_000
KEYRING_SERVICE = "DocVault"

_PROCESS_LOCKS_GUARD = threading.Lock()
_PROCESS_LOCKS: dict[str, threading.RLock] = {}
_UNLOCKED_KEYS: dict[str, str] = {}
_MANUALLY_LOCKED: dict[str, bool] = {}
_PROCESS_MASTER_SALT = os.urandom(SALT_LEN)
_FAST_KDF_KINDS = frozenset({"parsed_text", "parsed_md", "parsed_json", "parsed_png", "obsidian_bundle"})


def _get_thread_lock(path_key: str) -> threading.RLock:
    with _PROCESS_LOCKS_GUARD:
        lk = _PROCESS_LOCKS.get(path_key)
        if lk is None:
            lk = threading.RLock()
            _PROCESS_LOCKS[path_key] = lk
        return lk


def _fsync_dir(parent_dir: Path) -> None:
    if os.name == "nt":
        return
    try:
        dir_fd = os.open(str(parent_dir), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


def _stage_bytes_temp(path: Path, data: bytes, *, mode: int = 0o600, suffix: str = "part") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.{suffix}")
    try:
        with tmp.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if os.name != "nt":
            os.chmod(tmp, mode)
        return tmp
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _atomic_write_bytes(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    """Atomically write bytes via unique temp file, fsync, POSIX chmod, replace, and best-effort dir fsync."""
    tmp = _stage_bytes_temp(path, data, mode=mode, suffix="part")
    try:
        tmp.replace(path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    _fsync_dir(path.parent)


def _file_sha256(path: Path) -> str:
    if not path.is_file():
        return ""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


@contextmanager
def vault_file_lock(lock_path: Path, timeout: float = 60.0) -> Iterator[None]:
    """Thread-safe + cross-platform inter-process exclusive lock."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    tlock = _get_thread_lock(str(lock_path.resolve()))
    with tlock:
        with lock_path.open("a+b") as fh:
            if os.name == "nt":
                fh.seek(0, os.SEEK_END)
                if fh.tell() == 0:
                    fh.write(b"0")
                    fh.flush()
                deadline = time.monotonic() + max(1.0, float(timeout))
                acquired = False
                while time.monotonic() < deadline:
                    fh.seek(0)
                    try:
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                        acquired = True
                        break
                    except OSError:
                        time.sleep(0.02)
                if not acquired:
                    raise TimeoutError(f"Timeout waiting for Windows file lock: {lock_path}")
                try:
                    yield
                finally:
                    fh.seek(0)
                    try:
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
            else:
                if timeout > 0:
                    deadline = time.monotonic() + float(timeout)
                    delay = 0.005
                    while True:
                        try:
                            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                            break
                        except BlockingIOError:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                raise TimeoutError(f"Timed out waiting for file lock: {lock_path}") from None
                            time.sleep(min(delay, remaining))
                            delay = min(delay * 2, 0.05)
                else:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    try:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass


class VaultKeyError(RuntimeError):
    """Raised when vault encryption key is missing or invalid."""


@lru_cache(maxsize=64)
def _derive_key(passphrase: str, salt: bytes) -> bytes:
    if not passphrase:
        raise VaultKeyError("Не задан мастер-ключ шифрования (HARNESS_MASTER_KEY).")
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=PBKDF2_ITERS,
    )
    return kdf.derive(passphrase.encode("utf-8"))


@lru_cache(maxsize=16)
def _derive_master_root_key(passphrase: str, master_salt: bytes) -> bytes:
    if not passphrase:
        raise VaultKeyError("Не задан мастер-ключ шифрования (HARNESS_MASTER_KEY).")
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=master_salt,
        iterations=PBKDF2_ITERS,
    )
    return kdf.derive(passphrase.encode("utf-8"))


def _aad_for_kind(kind: str) -> bytes:
    clean = (kind or "generic").strip().encode("ascii", errors="ignore") or b"generic"
    return MAGIC + b":" + clean


def is_encrypted_blob(data: bytes) -> bool:
    return data.startswith(MAGIC) or data.startswith(MAGIC_V2)


def encrypt_bytes(
    data: bytes,
    passphrase: str,
    *,
    kind: str = "generic",
    salt: bytes | None = None,
    fast_kdf: bool = False,
) -> bytes:
    if not passphrase:
        raise VaultKeyError("Не задан мастер-ключ шифрования (HARNESS_MASTER_KEY).")
    nonce = os.urandom(NONCE_LEN)
    aad = _aad_for_kind(kind)
    if fast_kdf:
        master_salt = salt if (salt and len(salt) == SALT_LEN) else _PROCESS_MASTER_SALT
        file_salt = os.urandom(SALT_LEN)
        root_key = _derive_master_root_key(passphrase, master_salt)
        file_key = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=file_salt,
            info=aad,
        ).derive(root_key)
        ct = AESGCM(file_key).encrypt(nonce, data, aad)
        return MAGIC_V2 + master_salt + file_salt + nonce + ct
    use_salt = salt if (salt and len(salt) == SALT_LEN) else os.urandom(SALT_LEN)
    key = _derive_key(passphrase, use_salt)
    ct = AESGCM(key).encrypt(nonce, data, aad)
    return MAGIC + use_salt + nonce + ct


def decrypt_bytes(
    blob: bytes,
    passphrase: str,
    *,
    kind: str = "generic",
    fallback_kinds: tuple[str, ...] = (),
) -> bytes:
    if not passphrase:
        raise VaultKeyError("Не задан мастер-ключ шифрования (HARNESS_MASTER_KEY).")
    cand_kinds = tuple(dict.fromkeys((kind, *fallback_kinds)))
    if blob.startswith(MAGIC_V2):
        min_len_v2 = len(MAGIC_V2) + SALT_LEN + SALT_LEN + NONCE_LEN + 16
        if len(blob) < min_len_v2:
            raise VaultKeyError("Повреждённый или незашифрованный формат файла хранилища.")
        pos = len(MAGIC_V2)
        master_salt = blob[pos : pos + SALT_LEN]
        pos += SALT_LEN
        file_salt = blob[pos : pos + SALT_LEN]
        pos += SALT_LEN
        nonce = blob[pos : pos + NONCE_LEN]
        pos += NONCE_LEN
        ct = blob[pos:]
        root_key = _derive_master_root_key(passphrase, master_salt)
        for cand_kind in cand_kinds:
            aad = _aad_for_kind(cand_kind)
            file_key = HKDF(
                algorithm=hashes.SHA256(),
                length=32,
                salt=file_salt,
                info=aad,
            ).derive(root_key)
            try:
                return AESGCM(file_key).decrypt(nonce, ct, aad)
            except InvalidTag:
                continue
        raise VaultKeyError("Неверный мастер-ключ шифрования (HARNESS_MASTER_KEY).")

    if not blob.startswith(MAGIC) or len(blob) < len(MAGIC) + SALT_LEN + NONCE_LEN + 16:
        raise VaultKeyError("Повреждённый или незашифрованный формат файла хранилища.")
    pos = len(MAGIC)
    salt = blob[pos : pos + SALT_LEN]
    pos += SALT_LEN
    nonce = blob[pos : pos + NONCE_LEN]
    pos += NONCE_LEN
    ct = blob[pos:]
    key = _derive_key(passphrase, salt)
    aes = AESGCM(key)
    for cand_kind in cand_kinds:
        try:
            return aes.decrypt(nonce, ct, _aad_for_kind(cand_kind))
        except InvalidTag:
            continue
    # Backward compatibility with legacy v1 blobs encrypted with static MAGIC AAD
    try:
        return aes.decrypt(nonce, ct, MAGIC)
    except InvalidTag as exc:
        raise VaultKeyError("Неверный мастер-ключ шифрования (HARNESS_MASTER_KEY).") from exc


def encrypt_file(
    src: Path,
    dst: Path,
    passphrase: str,
    *,
    delete_src: bool = False,
    kind: str = "generic",
    mode: int = 0o600,
    fast_kdf: bool = False,
) -> Path:
    data = src.read_bytes()
    enc = data if is_encrypted_blob(data) else encrypt_bytes(data, passphrase, kind=kind, fast_kdf=fast_kdf)
    _atomic_write_bytes(dst, enc, mode=mode)
    if delete_src and src.resolve() != dst.resolve():
        src.unlink(missing_ok=True)
    return dst


def decrypt_file(
    src: Path,
    dst: Path,
    passphrase: str,
    *,
    kind: str = "generic",
    mode: int = 0o600,
) -> Path:
    raw = decrypt_bytes(src.read_bytes(), passphrase, kind=kind)
    _atomic_write_bytes(dst, raw, mode=mode)
    return dst


def _enc_sibling(path: Path) -> Path:
    return path.with_name(path.name + ".enc")


def write_protected_bytes(
    path: Path,
    data: bytes,
    *,
    encrypt: bool,
    passphrase: str = "",
    kind: str = "parsed_bin",
    fast_kdf: bool | None = None,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    enc_path = _enc_sibling(path)
    if encrypt:
        use_fast = bool(fast_kdf) if fast_kdf is not None else (kind in _FAST_KDF_KINDS)
        blob = encrypt_bytes(data, passphrase, kind=kind, fast_kdf=use_fast)
        _atomic_write_bytes(enc_path, blob, mode=0o600)
        path.unlink(missing_ok=True)
        return enc_path
    _atomic_write_bytes(path, data, mode=0o600)
    enc_path.unlink(missing_ok=True)
    return path


def read_protected_bytes(
    path: Path,
    *,
    encrypt: bool = False,
    passphrase: str = "",
    kind: str = "parsed_bin",
    fallback_kinds: tuple[str, ...] = (),
) -> bytes:
    enc_path = path if path.suffix == ".enc" else _enc_sibling(path)
    if path.exists():
        raw = path.read_bytes()
        if is_encrypted_blob(raw):
            return decrypt_bytes(raw, passphrase, kind=kind, fallback_kinds=fallback_kinds)
        if not encrypt or not enc_path.exists():
            return raw
    if enc_path.exists():
        return decrypt_bytes(enc_path.read_bytes(), passphrase, kind=kind, fallback_kinds=fallback_kinds)
    raise FileNotFoundError(f"Protected binary not found: {path}")


def write_protected_text(path: Path, text: str, *, encrypt: bool, passphrase: str = "", kind: str = "parsed_text") -> Path:
    """Write text either plain or encrypted (<path>.enc), removing the opposite representation."""
    return write_protected_bytes(path, text.encode("utf-8"), encrypt=encrypt, passphrase=passphrase, kind=kind)


def read_protected_text(path: Path, *, encrypt: bool = False, passphrase: str = "", kind: str = "parsed_text") -> str:
    """Read text transparently from plain path or encrypted .enc sibling."""
    fallback = ("parsed_md",) if kind == "parsed_text" else ()
    return read_protected_bytes(
        path,
        encrypt=encrypt,
        passphrase=passphrase,
        kind=kind,
        fallback_kinds=fallback,
    ).decode("utf-8", errors="replace")


def _vault_scope_id(cfg: Any) -> str:
    vid = str(getattr(cfg, "vault_id", "") or "").strip()
    if vid:
        return vid
    return hashlib.sha256(str(cfg.root_dir.resolve()).encode("utf-8")).hexdigest()[:16]


def set_manual_lock(cfg: Any, locked: bool) -> None:
    vid = _vault_scope_id(cfg)
    if locked:
        _MANUALLY_LOCKED[vid] = True
    else:
        _MANUALLY_LOCKED.pop(vid, None)


def is_manually_locked(cfg: Any) -> bool:
    return bool(_MANUALLY_LOCKED.get(_vault_scope_id(cfg), False))


def set_session_master_key(cfg: Any, passphrase: str, *, persist_keyring: bool = False) -> None:
    vid = _vault_scope_id(cfg)
    if passphrase:
        set_manual_lock(cfg, False)
        _UNLOCKED_KEYS[vid] = passphrase
        if persist_keyring and getattr(cfg, "use_system_keyring", True) and os.environ.get("HARNESS_DISABLE_KEYRING") != "1":
            try:
                import keyring

                keyring.set_password(KEYRING_SERVICE, vid, passphrase)
            except Exception:
                pass


def _cleanup_temp_vlm_files() -> None:
    """Remove temporary decrypted VLM page PNGs left in the OS temp directory."""
    try:
        tmp_root = Path(tempfile.gettempdir())
        for f in tmp_root.glob("dv_vlm_*.png"):
            if f.is_file():
                try:
                    f.unlink(missing_ok=True)
                except OSError:
                    pass
    except Exception:
        pass


def clear_session_master_key(cfg: Any, *, manual_lock: bool = False) -> None:
    vid = _vault_scope_id(cfg)
    _UNLOCKED_KEYS.pop(vid, None)
    if manual_lock:
        set_manual_lock(cfg, True)
        _cleanup_temp_vlm_files()


def resolve_master_key_with_source(cfg: Any, *, allow_ipc: bool = True) -> tuple[str, str]:
    """Resolve master passphrase via cascade: manual_lock -> env -> in-memory session -> IPC coordinator -> OS keyring."""
    if is_manually_locked(cfg):
        return "", "locked"

    if allow_ipc:
        try:
            from .vault_ipc import get_manual_lock_from_coordinator

            if get_manual_lock_from_coordinator(cfg):
                return "", "locked"
        except Exception:
            pass

    env_name = str(getattr(cfg, "master_key_env", "HARNESS_MASTER_KEY") or "HARNESS_MASTER_KEY")
    env_key = os.environ.get(env_name, "").strip()
    if env_key:
        return env_key, "env"

    vid = _vault_scope_id(cfg)
    sess_key = _UNLOCKED_KEYS.get(vid, "")
    if sess_key:
        return sess_key, "session"

    if allow_ipc:
        try:
            from .vault_ipc import fetch_key_from_coordinator

            ipc_key = fetch_key_from_coordinator(cfg)
            if ipc_key:
                _UNLOCKED_KEYS[vid] = ipc_key
                return ipc_key, "ipc"
        except Exception:
            pass

    if getattr(cfg, "use_system_keyring", True) and os.environ.get("HARNESS_DISABLE_KEYRING") != "1":
        try:
            import keyring

            kr_key = keyring.get_password(KEYRING_SERVICE, vid)
            if kr_key:
                _UNLOCKED_KEYS[vid] = kr_key
                return kr_key, "keyring"
        except Exception:
            pass

    return "", "missing"


def verify_vault_passphrase(cfg: Any, passphrase: str) -> bool:
    """Verify passphrase against encrypted DB or existing encrypted vault artifacts without mutating state."""
    if not passphrase:
        return False
    enc_db = _enc_sibling(cfg.db_path)
    if enc_db.is_file():
        try:
            decrypt_bytes(enc_db.read_bytes(), passphrase, kind="sqlite_db")
            return True
        except VaultKeyError:
            return False

    # Fail closed if harness.db.enc is absent while other encrypted vault artifacts exist on disk.
    obs_dir = getattr(cfg, "obsidian_export_dir", None)
    if obs_dir is not None:
        obs_bundle = Path(obs_dir) / "vault_bundle.enc"
        if obs_bundle.is_file():
            try:
                decrypt_bytes(
                    obs_bundle.read_bytes(),
                    passphrase,
                    kind="obsidian_bundle",
                    fallback_kinds=("generic",),
                )
                return True
            except VaultKeyError:
                return False

    backups_dir = getattr(cfg, "backups_dir", None)
    if backups_dir is not None and Path(backups_dir).is_dir():
        for bkp in sorted(Path(backups_dir).glob("*.db.enc")):
            if bkp.is_file():
                try:
                    decrypt_bytes(
                        bkp.read_bytes(),
                        passphrase,
                        kind="sqlite_backup",
                        fallback_kinds=("sqlite_db",),
                    )
                    return True
                except VaultKeyError:
                    return False

    parsed_dir = getattr(cfg, "parsed_dir", None)
    if parsed_dir is not None and Path(parsed_dir).is_dir():
        for pf in sorted(Path(parsed_dir).glob("*.enc")):
            if not pf.is_file():
                continue
            low = pf.name.lower()
            primary = (
                "parsed_text"
                if low.endswith(".md.enc")
                else ("parsed_json" if low.endswith(".json.enc") else "parsed_png")
            )
            try:
                decrypt_bytes(
                    pf.read_bytes(),
                    passphrase,
                    kind=primary,
                    fallback_kinds=("parsed_text", "parsed_json", "parsed_png", "parsed_bin", "generic"),
                )
                return True
            except VaultKeyError:
                return False

    return True


def get_vault_key_status(cfg: Any) -> dict[str, Any]:
    """Return diagnostic status of vault encryption key resolution, manual lock, and keyring."""
    vid = _vault_scope_id(cfg)
    encrypt_vault = bool(getattr(cfg, "encrypt_vault", False))
    env_name = str(getattr(cfg, "master_key_env", "HARNESS_MASTER_KEY") or "HARNESS_MASTER_KEY")
    env_key_set = bool(os.environ.get(env_name, "").strip())
    keyring_enabled = bool(getattr(cfg, "use_system_keyring", True) and os.environ.get("HARNESS_DISABLE_KEYRING") != "1")
    keyring_has_key = False
    if keyring_enabled:
        try:
            import keyring

            keyring_has_key = bool(keyring.get_password(KEYRING_SERVICE, vid))
        except Exception:
            keyring_has_key = False
    key, src = resolve_master_key_with_source(cfg)
    enc_db = _enc_sibling(cfg.db_path)
    plain_db = getattr(cfg, "db_path", None)
    return {
        "encrypt_vault": encrypt_vault,
        "vault_locked": bool(encrypt_vault and not key),
        "key_source": src if encrypt_vault else "disabled",
        "has_key_in_memory": bool(key),
        "manual_lock": is_manually_locked(cfg) or src == "locked",
        "enc_db_exists": enc_db.is_file(),
        "plain_db_exists": bool(plain_db and plain_db.is_file()),
        "keyring_enabled": keyring_enabled,
        "keyring_has_key": keyring_has_key,
        "env_key_set": env_key_set,
        "vault_id": vid,
    }


def ensure_or_init_master_key(cfg: Any) -> tuple[str, str, bool]:
    """Return (key, source, vault_locked). Auto-provisions OS keyring key on first encrypted run when empty."""
    if not getattr(cfg, "encrypt_vault", False):
        return "", "disabled", False

    key, src = resolve_master_key_with_source(cfg)
    if key:
        return key, src, False
    if src == "locked":
        return "", "locked", True

    enc_db = _enc_sibling(cfg.db_path)
    if not enc_db.is_file() and getattr(cfg, "use_system_keyring", True) and os.environ.get("HARNESS_DISABLE_KEYRING") != "1":
        try:
            import keyring

            vid = _vault_scope_id(cfg)
            new_key = secrets.token_urlsafe(32)
            keyring.set_password(KEYRING_SERVICE, vid, new_key)
            if keyring.get_password(KEYRING_SERVICE, vid) == new_key:
                _UNLOCKED_KEYS[vid] = new_key
                # If plain DB/parsed artifacts exist from an earlier unencrypted run, seal them immediately
                if cfg.db_path.is_file() or any(cfg.parsed_dir.glob("*.md")) or any(cfg.parsed_dir.glob("*.png")):
                    seal_workspace(cfg, new_key)
                return new_key, "keyring", False
        except Exception:
            pass

    return "", "locked", True


def cleanup_orphaned_temp_vaults() -> int:
    """Remove leftover pdh_vault_* temp directories from previous unclean exits."""
    removed = 0
    tmp_root = Path(tempfile.gettempdir())
    try:
        for p in tmp_root.glob("pdh_vault_*"):
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
                removed += 1
    except Exception:
        pass
    return removed


def _open_memory_sqlite(raw_bytes: bytes | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        try:
            import sqlite_vec

            conn.enable_load_extension(True)
            sqlite_vec.load(conn)
            conn.enable_load_extension(False)
        except Exception:
            pass
        if raw_bytes:
            # In-memory SQLite cannot deserialize WAL format version (bytes 18-19 == 2); switch header to rollback mode (1, 1).
            if len(raw_bytes) >= 100 and raw_bytes[:16] == b"SQLite format 3\x00" and (raw_bytes[18] == 2 or raw_bytes[19] == 2):
                buf = bytearray(raw_bytes)
                buf[18] = 1
                buf[19] = 1
                raw_bytes = bytes(buf)
            conn.deserialize(raw_bytes)
        else:
            # Materialize page 1 so conn.serialize() works on SQLite <3.46 (e.g. Windows Python 3.11.9).
            conn.execute("CREATE TABLE _dv_init(x INTEGER);")
            conn.execute("DROP TABLE _dv_init;")
            conn.commit()
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn
    except Exception:
        conn.close()
        raise


class _VaultConnProxy:
    """Connection proxy exposing sqlite3.Connection API while keeping in-memory VaultSession open."""

    def __init__(self, conn: sqlite3.Connection, *, suppress_commit: bool = False) -> None:
        self._conn = conn
        self._suppress_commit = suppress_commit

    def execute(self, sql: str, params: Any = ()) -> sqlite3.Cursor:
        return self._conn.execute(sql, params)

    def executemany(self, sql: str, seq: Any) -> sqlite3.Cursor:
        return self._conn.executemany(sql, seq)

    def executescript(self, sql: str) -> sqlite3.Cursor:
        return self._conn.executescript(sql)

    def commit(self) -> None:
        if self._suppress_commit:
            return
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        # In-memory connection lifecycle is managed by VaultSession
        return

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


class VaultSession:
    """In-memory SQLite session backed by AES-256-GCM harness.db.enc (zero plaintext DB on disk)."""

    def __init__(self, db_path: Path, passphrase: str, *, cfg: Any = None) -> None:
        self.plain_db_path = db_path
        self.enc_db_path = _enc_sibling(db_path)
        self.lock_path = self.enc_db_path.with_name(self.enc_db_path.name + ".lock")
        self.passphrase = passphrase
        self._cfg = cfg
        self._rekeyed_old_key = ""
        if not self.passphrase:
            raise VaultKeyError("Для работы с зашифрованной базой задайте HARNESS_MASTER_KEY или разблокируйте хранилище.")

        self._session_salt = os.urandom(SALT_LEN)
        self._mem_lock = threading.RLock()
        self._tx_depth = 0
        self._batch_depth = 0
        self._file_lock_ctx: Any = None
        self._dirty = False
        self._changes_before = 0
        self._schema_before = 0
        self._user_ver_before = 0

        # Sentinel path kept strictly in memory registry — never written to disk
        self.runtime_db_path = db_path.parent / f".vault_mem_{uuid.uuid4().hex[:12]}.db"
        self._loaded_enc_hash = ""
        self._loaded_enc_stat: tuple[int, int, int] = (0, 0, 0)
        self._conn: sqlite3.Connection | None = None

        with vault_file_lock(self.lock_path):
            raw_bytes: bytes | None = None
            if self.enc_db_path.is_file():
                enc_raw = self.enc_db_path.read_bytes()
                st = self.enc_db_path.stat()
                raw_bytes = decrypt_bytes(enc_raw, self.passphrase, kind="sqlite_db")
                self._loaded_enc_hash = hashlib.sha256(enc_raw).hexdigest()
                self._loaded_enc_stat = (st.st_mtime_ns, st.st_size, getattr(st, "st_ino", 0))
            elif self.plain_db_path.is_file():
                with sqlite3.connect(str(self.plain_db_path)) as pconn:
                    pconn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                    pconn.execute("PRAGMA journal_mode=DELETE;")
                raw_bytes = self.plain_db_path.read_bytes()
            self._conn = _open_memory_sqlite(raw_bytes)
            if raw_bytes and not self.enc_db_path.is_file():
                # Immediately seal imported plaintext DB
                self._write_encrypted_locked()
                self._remove_plain_db_files()

        _SESSION_BY_RUNTIME_PATH[str(self.runtime_db_path.resolve())] = self

    def _remove_plain_db_files(self) -> None:
        self.plain_db_path.unlink(missing_ok=True)
        for suf in ("-wal", "-shm"):
            Path(str(self.plain_db_path) + suf).unlink(missing_ok=True)

    def _sync_active_session_key(self) -> None:
        old_key = self._rekeyed_old_key
        if not old_key:
            return
        with _SESSIONS_GUARD:
            old_key = self._rekeyed_old_key
            if not old_key:
                return
            db_key = str(self.plain_db_path.resolve())
            if _ACTIVE_SESSIONS.get((db_key, old_key)) is self:
                _ACTIVE_SESSIONS.pop((db_key, old_key), None)
                _ACTIVE_SESSIONS[(db_key, self.passphrase)] = self
            self._rekeyed_old_key = ""

    def _reload_from_disk_locked(self) -> bool:
        if not self.enc_db_path.is_file():
            return False
        st = self.enc_db_path.stat()
        cur_stat = (st.st_mtime_ns, st.st_size, getattr(st, "st_ino", 0))
        if self._loaded_enc_hash and cur_stat == self._loaded_enc_stat:
            return False
        enc_raw = self.enc_db_path.read_bytes()
        cur_hash = hashlib.sha256(enc_raw).hexdigest()
        if cur_hash and cur_hash != self._loaded_enc_hash:
            try:
                raw_bytes = decrypt_bytes(enc_raw, self.passphrase, kind="sqlite_db")
            except VaultKeyError:
                if self._cfg is None or is_manually_locked(self._cfg):
                    raise
                try:
                    from .vault_ipc import fetch_key_from_coordinator, get_manual_lock_from_coordinator

                    if get_manual_lock_from_coordinator(self._cfg):
                        raise VaultKeyError("Хранилище заблокировано: введите мастер-ключ (HARNESS_MASTER_KEY).")
                    new_key = fetch_key_from_coordinator(self._cfg)
                except VaultKeyError:
                    raise
                except Exception:
                    new_key = ""
                if not new_key or new_key == self.passphrase:
                    raise
                raw_bytes = decrypt_bytes(enc_raw, new_key, kind="sqlite_db")
                if not self._rekeyed_old_key:
                    self._rekeyed_old_key = self.passphrase
                self.passphrase = new_key
                set_session_master_key(self._cfg, new_key, persist_keyring=False)
            old = self._conn
            self._conn = _open_memory_sqlite(raw_bytes)
            if old is not None:
                try:
                    old.close()
                except Exception:
                    pass
            self._loaded_enc_hash = cur_hash
            self._loaded_enc_stat = cur_stat
            self._dirty = False
            return True
        self._loaded_enc_stat = cur_stat
        return False

    def _write_encrypted_locked(self) -> None:
        assert self._conn is not None
        self._conn.commit()
        raw_bytes = self._conn.serialize()
        enc_blob = encrypt_bytes(raw_bytes, self.passphrase, kind="sqlite_db", salt=self._session_salt)
        _atomic_write_bytes(self.enc_db_path, enc_blob, mode=0o600)
        self._loaded_enc_hash = hashlib.sha256(enc_blob).hexdigest()
        st = self.enc_db_path.stat()
        self._loaded_enc_stat = (st.st_mtime_ns, st.st_size, getattr(st, "st_ino", 0))
        self._dirty = False
        self._remove_plain_db_files()

    def refresh_if_changed(self) -> bool:
        """Reload in-memory SQLite DB if another process updated harness.db.enc."""
        try:
            with self._mem_lock:
                if self._tx_depth > 0:
                    return False
                with vault_file_lock(self.lock_path):
                    return self._reload_from_disk_locked()
        finally:
            self._sync_active_session_key()

    @contextmanager
    def connection_context(self) -> Iterator[_VaultConnProxy]:
        """Thread- and process-safe transaction context with automatic atomic refresh & seal on mutation."""
        try:
            with self._mem_lock:
                outer = self._tx_depth == 0
                lock_entered = False
                tx_entered = False
                failed = False
                try:
                    if outer:
                        self._file_lock_ctx = vault_file_lock(self.lock_path)
                        self._file_lock_ctx.__enter__()
                        lock_entered = True
                        if self._batch_depth == 0:
                            self._reload_from_disk_locked()
                        assert self._conn is not None
                        self._changes_before = self._conn.total_changes
                        self._schema_before = int(self._conn.execute("PRAGMA schema_version").fetchone()[0])
                        self._user_ver_before = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
                    self._tx_depth += 1
                    tx_entered = True
                    assert self._conn is not None
                    yield _VaultConnProxy(self._conn, suppress_commit=self._batch_depth > 0)
                except BaseException:
                    failed = True
                    if outer and tx_entered and self._conn is not None:
                        try:
                            self._conn.rollback()
                        except Exception:
                            pass
                        if self.enc_db_path.is_file():
                            self._loaded_enc_hash = ""
                            try:
                                self._reload_from_disk_locked()
                            except Exception:
                                pass
                    raise
                finally:
                    if tx_entered:
                        self._tx_depth -= 1
                    if outer and lock_entered:
                        try:
                            if tx_entered and not failed and self._conn is not None:
                                ch_after = self._conn.total_changes
                                sc_after = int(self._conn.execute("PRAGMA schema_version").fetchone()[0])
                                uv_after = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
                                mutated = (
                                    ch_after > self._changes_before
                                    or sc_after != self._schema_before
                                    or uv_after != self._user_ver_before
                                )
                                if mutated:
                                    self._conn.commit()
                                    self._dirty = True
                                    if self._batch_depth == 0:
                                        self._write_encrypted_locked()
                        finally:
                            ctx = self._file_lock_ctx
                            self._file_lock_ctx = None
                            if ctx is not None:
                                ctx.__exit__(None, None, None)
        finally:
            self._sync_active_session_key()

    @contextmanager
    def batch_write(self) -> Iterator[None]:
        """Coalesce multiple DB writes into a single decrypt-refresh + encrypt-seal cycle."""
        with self._mem_lock:
            outer_batch = self._batch_depth == 0
            if outer_batch:
                # Enter connection_context while _batch_depth == 0 so disk refresh always runs first
                with self.connection_context():
                    self._batch_depth += 1
                    try:
                        yield
                    finally:
                        self._batch_depth -= 1
            else:
                self._batch_depth += 1
                try:
                    yield
                finally:
                    self._batch_depth -= 1

    def replace_from_raw_bytes(self, raw_sqlite_bytes: bytes) -> None:
        """Replace live in-memory DB from validated sqlite bytes (used by restore_backup)."""
        with self._mem_lock:
            with vault_file_lock(self.lock_path):
                old = self._conn
                self._conn = _open_memory_sqlite(raw_sqlite_bytes)
                if old is not None:
                    try:
                        old.close()
                    except Exception:
                        pass
                self._write_encrypted_locked()

    def seal(
        self,
        *,
        backups_dir: Path | None = None,
        keep_count: int = 3,
        force: bool = True,
        backup_prefix: str = "harness",
    ) -> dict[str, Any]:
        """Encrypt in-memory DB back to .db.enc under lock, optionally write encrypted backup."""
        backup_enc: Path | None = None
        skipped_unchanged = False
        clean_prefix = re.sub(r"[^A-Za-z0-9_-]", "_", (backup_prefix or "harness").strip()) or "harness"
        try:
            with self._mem_lock:
                with vault_file_lock(self.lock_path):
                    if self._conn is not None:
                        has_enc = self.enc_db_path.is_file()
                        if not self._dirty and has_enc:
                            # Refresh before sealing/backing up so stale in-memory DB never overwrites another process's writes.
                            self._reload_from_disk_locked()
                        if not self._dirty and has_enc and backups_dir is None:
                            skipped_unchanged = True
                        else:
                            if self._dirty or not has_enc:
                                self._write_encrypted_locked()
                            if backups_dir is not None:
                                qc = "ok"
                                try:
                                    qc_row = self._conn.execute("PRAGMA quick_check;").fetchone()
                                    qc = str(qc_row[0]) if qc_row else "error"
                                except Exception:
                                    qc = "error"
                                if qc == "ok":
                                    backups_dir.mkdir(parents=True, exist_ok=True)
                                    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                                    backup_enc = backups_dir / f"{clean_prefix}_{stamp}.db.enc"
                                    idx = 1
                                    while backup_enc.exists():
                                        backup_enc = backups_dir / f"{clean_prefix}_{stamp}_{idx}.db.enc"
                                        idx += 1
                                    raw_bytes = self._conn.serialize()
                                    _atomic_write_bytes(
                                        backup_enc,
                                        encrypt_bytes(raw_bytes, self.passphrase, kind="sqlite_backup"),
                                        mode=0o600,
                                    )
                                    for old_plain in backups_dir.glob(f"{clean_prefix}_*.db"):
                                        old_plain.unlink(missing_ok=True)
                                    backups = sorted(
                                        backups_dir.glob(f"{clean_prefix}_*.db.enc"),
                                        key=lambda p: (p.stat().st_mtime_ns, p.name),
                                        reverse=True,
                                    )
                                    for old in backups[max(1, keep_count) :]:
                                        old.unlink(missing_ok=True)
                    self._remove_plain_db_files()
        finally:
            self._sync_active_session_key()
        return {
            "ok": True,
            "enc_db": str(self.enc_db_path),
            "backup_enc": str(backup_enc) if backup_enc else "",
            "skipped_unchanged": skipped_unchanged,
        }

    def cleanup(self) -> None:
        _SESSION_BY_RUNTIME_PATH.pop(str(self.runtime_db_path.resolve()), None)
        with self._mem_lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None


_ACTIVE_SESSIONS: dict[tuple[str, str], VaultSession] = {}
_SESSION_BY_RUNTIME_PATH: dict[str, VaultSession] = {}
_SESSIONS_GUARD = threading.RLock()


def get_vault_session_by_runtime_path(runtime_path: Path) -> VaultSession | None:
    return _SESSION_BY_RUNTIME_PATH.get(str(runtime_path.resolve()))


def get_active_vault_session(cfg: Any) -> VaultSession | None:
    """Return or open an in-memory VaultSession when cfg.encrypt_vault is enabled."""
    if not getattr(cfg, "encrypt_vault", False):
        return None
    passphrase, _, locked = ensure_or_init_master_key(cfg)
    if locked or not passphrase:
        raise VaultKeyError("Хранилище заблокировано: введите мастер-ключ (HARNESS_MASTER_KEY).")
    with _SESSIONS_GUARD:
        key = (str(cfg.db_path.resolve()), passphrase)
        sess = _ACTIVE_SESSIONS.get(key)
        if sess is None or sess._conn is None:
            sess = VaultSession(cfg.db_path, passphrase, cfg=cfg)
            _ACTIVE_SESSIONS[key] = sess
        return sess


def refresh_active_vault_session(cfg: Any) -> bool:
    """Refresh active VaultSession if another process wrote a newer harness.db.enc."""
    if not getattr(cfg, "encrypt_vault", False):
        return False
    sess = get_active_vault_session(cfg)
    if sess is None:
        return False
    return sess.refresh_if_changed()


def resolve_runtime_db_path(cfg: Any) -> Path:
    """Return runtime SQLite DB path (in-memory sentinel when encrypt_vault=True, else cfg.db_path)."""
    sess = get_active_vault_session(cfg)
    if sess is not None:
        sess.refresh_if_changed()
        return sess.runtime_db_path
    return cfg.db_path


def seal_active_vault_session(
    cfg: Any,
    *,
    backups_dir: Path | None = None,
    keep_count: int = 3,
    force: bool = True,
    backup_prefix: str = "harness",
) -> dict[str, Any] | None:
    """Seal the active VaultSession for cfg.db_path back to harness.db.enc if open."""
    if not getattr(cfg, "encrypt_vault", False):
        return None
    passphrase = cfg.resolve_master_key()
    if not passphrase:
        return None
    with _SESSIONS_GUARD:
        key = (str(cfg.db_path.resolve()), passphrase)
        sess = _ACTIVE_SESSIONS.get(key)
    if sess is None:
        return None
    return sess.seal(backups_dir=backups_dir, keep_count=keep_count, force=force, backup_prefix=backup_prefix)


def close_vault_sessions(*, seal: bool = True) -> None:
    """Seal unchanged-safe, wipe cached derived keys, and clean up all active VaultSessions."""
    with _SESSIONS_GUARD:
        for sess in list(_ACTIVE_SESSIONS.values()):
            if seal:
                try:
                    sess.seal(force=False)
                except Exception:
                    pass
            sess.cleanup()
        _ACTIVE_SESSIONS.clear()
        _SESSION_BY_RUNTIME_PATH.clear()
    _derive_key.cache_clear()
    _derive_master_root_key.cache_clear()
    _UNLOCKED_KEYS.clear()
    _MANUALLY_LOCKED.clear()
    _cleanup_temp_vlm_files()


atexit.register(close_vault_sessions, seal=True)
cleanup_orphaned_temp_vaults()


def seal_workspace(cfg: Any, passphrase: str) -> dict[str, Any]:
    """Encrypt existing harness.db, parsed/*.md|*.json|*.png, backups/*.db, and obsidian_vault/ in place."""
    if not passphrase:
        raise VaultKeyError("Не задан мастер-ключ шифрования (HARNESS_MASTER_KEY).")

    db_sealed = False
    enc_db = _enc_sibling(cfg.db_path)
    with _SESSIONS_GUARD:
        sess_key = (str(cfg.db_path.resolve()), passphrase)
        active_sess = _ACTIVE_SESSIONS.get(sess_key)
    if active_sess is not None and active_sess._conn is not None:
        active_sess.seal(force=True)
        db_sealed = enc_db.is_file()
    if cfg.db_path.is_file():
        with sqlite3.connect(str(cfg.db_path)) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            conn.execute("PRAGMA journal_mode=DELETE;")
        encrypt_file(cfg.db_path, enc_db, passphrase, delete_src=True, kind="sqlite_db")
        for suf in ("-wal", "-shm"):
            Path(str(cfg.db_path) + suf).unlink(missing_ok=True)
        db_sealed = True
    elif enc_db.is_file():
        db_sealed = True

    parsed_encrypted = 0
    if cfg.parsed_dir.exists():
        for f in list(cfg.parsed_dir.iterdir()):
            if not f.is_file():
                continue
            suf = f.suffix.lower()
            if suf in {".md", ".json", ".png"}:
                kind = "parsed_text" if suf == ".md" else ("parsed_json" if suf == ".json" else "parsed_png")
                encrypt_file(f, _enc_sibling(f), passphrase, delete_src=True, kind=kind, fast_kdf=True)
                parsed_encrypted += 1

    backups_encrypted = 0
    if cfg.backups_dir.exists():
        for f in list(cfg.backups_dir.glob("harness_*.db")):
            encrypt_file(f, _enc_sibling(f), passphrase, delete_src=True, kind="sqlite_backup")
            backups_encrypted += 1

    vault_bundled = False
    if cfg.obsidian_export_dir.exists():
        bundle: dict[str, str] = {}
        for md in sorted(cfg.obsidian_export_dir.rglob("*.md")):
            rel = md.relative_to(cfg.obsidian_export_dir).as_posix()
            bundle[rel] = md.read_text(encoding="utf-8", errors="replace")
            md.unlink(missing_ok=True)
        if bundle:
            enc_bundle = encrypt_bytes(
                json.dumps(bundle, ensure_ascii=False).encode("utf-8"),
                passphrase,
                kind="obsidian_bundle",
                fast_kdf=True,
            )
            _atomic_write_bytes(cfg.obsidian_export_dir / "vault_bundle.enc", enc_bundle, mode=0o600)
            vault_bundled = True

    return {
        "ok": True,
        "db_sealed": db_sealed,
        "parsed_encrypted": parsed_encrypted,
        "backups_encrypted": backups_encrypted,
        "vault_bundled": vault_bundled,
    }


def _rekey_target_spec(path: Path) -> tuple[str, tuple[str, ...], bool]:
    name = path.name.lower()
    if name.endswith(".md.enc"):
        return "parsed_text", ("parsed_md", "parsed_bin", "generic"), True
    if name.endswith(".json.enc"):
        return "parsed_json", ("parsed_bin", "generic"), True
    if name.endswith(".png.enc"):
        return "parsed_png", ("parsed_bin", "generic"), True
    return "parsed_bin", ("parsed_text", "parsed_md", "parsed_json", "parsed_png", "generic"), True


def _snapshot_rekey_backup(target: Path) -> Path:
    bak = target.with_name(f"{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.rekey.bak")
    try:
        with target.open("rb") as src, bak.open("wb") as dst:
            shutil.copyfileobj(src, dst)
            dst.flush()
            os.fsync(dst.fileno())
        if os.name != "nt":
            os.chmod(bak, 0o600)
        return bak
    except Exception:
        try:
            bak.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def rekey_vault(cfg: Any, old_passphrase: str, new_passphrase: str) -> dict[str, Any]:
    """Atomically re-encrypt DB, parsed artifacts, Obsidian bundle, and backups under a new passphrase."""
    if not new_passphrase or not str(new_passphrase).strip():
        raise VaultKeyError("Новый мастер-ключ шифрования не может быть пустым.")
    if not verify_vault_passphrase(cfg, old_passphrase):
        raise VaultKeyError("Неверный текущий мастер-ключ шифрования.")

    db_resolved = str(cfg.db_path.resolve())
    with _SESSIONS_GUARD:
        for (sess_db_path, _), sess in list(_ACTIVE_SESSIONS.items()):
            if sess_db_path == db_resolved and sess._conn is not None:
                try:
                    sess.seal(force=False)
                except Exception:
                    pass
    close_vault_sessions(seal=False)

    enc_db = _enc_sibling(cfg.db_path)
    lock_path = enc_db.with_name(enc_db.name + ".lock")
    staged: list[tuple[Path, Path, str]] = []
    backups: list[tuple[Path, Path]] = []
    db_rekeyed = False
    parsed_rekeyed = 0
    backups_rekeyed = 0
    obsidian_rekeyed = False

    with vault_file_lock(lock_path):
        targets: list[tuple[Path, str, tuple[str, ...], bool, str]] = []
        if enc_db.is_file():
            targets.append((enc_db, "sqlite_db", (), False, "db"))
        if cfg.parsed_dir.is_dir():
            for p in sorted(cfg.parsed_dir.rglob("*.enc")):
                if p.is_file():
                    kind, fb, fast = _rekey_target_spec(p)
                    targets.append((p, kind, fb, fast, "parsed"))
        bundle_path = cfg.obsidian_export_dir / "vault_bundle.enc"
        if bundle_path.is_file():
            targets.append((bundle_path, "obsidian_bundle", ("generic",), True, "obsidian"))
        if cfg.backups_dir.is_dir():
            for b in sorted(cfg.backups_dir.glob("*.db.enc")):
                if b.is_file():
                    targets.append((b, "sqlite_backup", ("sqlite_db", "generic"), False, "backup"))

        try:
            for target, kind, fallback_kinds, fast_kdf, category in targets:
                raw_plain = decrypt_bytes(
                    target.read_bytes(),
                    old_passphrase,
                    kind=kind,
                    fallback_kinds=fallback_kinds,
                )
                new_blob = encrypt_bytes(raw_plain, new_passphrase, kind=kind, fast_kdf=fast_kdf)
                tmp = _stage_bytes_temp(target, new_blob, mode=0o600, suffix="rekey.part")
                staged.append((tmp, target, category))
            for _, target, _ in staged:
                backups.append((_snapshot_rekey_backup(target), target))
        except Exception:
            for tmp, _, _ in staged:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
            for bak, _ in backups:
                try:
                    bak.unlink(missing_ok=True)
                except OSError:
                    pass
            raise

        touched_dirs: set[Path] = set()
        replaced: list[tuple[Path, Path]] = []
        try:
            for (tmp, target, category), (bak, _) in zip(staged, backups):
                tmp.replace(target)
                replaced.append((bak, target))
                touched_dirs.add(target.parent)
                if category == "db":
                    db_rekeyed = True
                elif category == "parsed":
                    parsed_rekeyed += 1
                elif category == "backup":
                    backups_rekeyed += 1
                elif category == "obsidian":
                    obsidian_rekeyed = True
        except Exception:
            for bak, target in reversed(replaced):
                try:
                    bak.replace(target)
                    touched_dirs.add(target.parent)
                except OSError:
                    pass
            for tmp, _, _ in staged:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
            for bak, _ in backups:
                try:
                    bak.unlink(missing_ok=True)
                except OSError:
                    pass
            for parent_dir in touched_dirs:
                _fsync_dir(parent_dir)
            raise

        for bak, _ in backups:
            try:
                bak.unlink(missing_ok=True)
            except OSError:
                pass
        for parent_dir in touched_dirs:
            _fsync_dir(parent_dir)

    vid = _vault_scope_id(cfg)
    keyring_updated = False
    if getattr(cfg, "use_system_keyring", True) and os.environ.get("HARNESS_DISABLE_KEYRING") != "1":
        try:
            import keyring

            existing_kr = keyring.get_password(KEYRING_SERVICE, vid)
            if existing_kr:
                keyring.set_password(KEYRING_SERVICE, vid, new_passphrase)
                keyring_updated = True
        except Exception:
            pass

    set_session_master_key(cfg, new_passphrase, persist_keyring=False)
    try:
        from .vault_ipc import push_key_to_coordinator

        push_key_to_coordinator(cfg, new_passphrase)
    except Exception:
        pass

    return {
        "ok": True,
        "rekeyed_files": len(staged),
        "db_rekeyed": db_rekeyed,
        "parsed_rekeyed": parsed_rekeyed,
        "backups_rekeyed": backups_rekeyed,
        "obsidian_rekeyed": obsidian_rekeyed,
        "keyring_updated": keyring_updated,
    }
