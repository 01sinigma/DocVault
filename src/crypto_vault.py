"""AES-256-GCM encryption layer for harness.db, parsed artifacts, Obsidian vault, and backups.

Originals in data/archive/ and data/originals/ remain plain and portable, while the
index DB, parsed markdown/json, knowledge graph, and backups can be encrypted at rest
using a passphrase from HARNESS_MASTER_KEY.
"""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterator

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

if os.name == "nt":
    import msvcrt
else:
    import fcntl

MAGIC = b"PDHENC1\x00"
SALT_LEN = 16
NONCE_LEN = 12
PBKDF2_ITERS = 200_000


def _file_sha256(path: Path) -> str:
    if not path.is_file():
        return ""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


@contextmanager
def vault_file_lock(lock_path: Path) -> Iterator[None]:
    """Cross-platform inter-process exclusive file lock protecting encrypted vault read/write."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as fh:
        if os.name == "nt":
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"0")
                fh.flush()
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                fh.seek(0)
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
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


def is_encrypted_blob(data: bytes) -> bool:
    return data.startswith(MAGIC)


def encrypt_bytes(data: bytes, passphrase: str) -> bytes:
    if not passphrase:
        raise VaultKeyError("Не задан мастер-ключ шифрования (HARNESS_MASTER_KEY).")
    salt = os.urandom(SALT_LEN)
    nonce = os.urandom(NONCE_LEN)
    key = _derive_key(passphrase, salt)
    ct = AESGCM(key).encrypt(nonce, data, MAGIC)
    return MAGIC + salt + nonce + ct


def decrypt_bytes(blob: bytes, passphrase: str) -> bytes:
    if not passphrase:
        raise VaultKeyError("Не задан мастер-ключ шифрования (HARNESS_MASTER_KEY).")
    if len(blob) < len(MAGIC) + SALT_LEN + NONCE_LEN + 16 or not is_encrypted_blob(blob):
        raise VaultKeyError("Повреждённый или незашифрованный формат файла хранилища.")
    pos = len(MAGIC)
    salt = blob[pos : pos + SALT_LEN]
    pos += SALT_LEN
    nonce = blob[pos : pos + NONCE_LEN]
    pos += NONCE_LEN
    ct = blob[pos:]
    key = _derive_key(passphrase, salt)
    try:
        return AESGCM(key).decrypt(nonce, ct, MAGIC)
    except InvalidTag as exc:
        raise VaultKeyError("Неверный мастер-ключ шифрования (HARNESS_MASTER_KEY).") from exc


def encrypt_file(src: Path, dst: Path, passphrase: str, *, delete_src: bool = False) -> Path:
    data = src.read_bytes()
    enc = data if is_encrypted_blob(data) else encrypt_bytes(data, passphrase)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(dst.suffix + ".part")
    tmp.write_bytes(enc)
    tmp.replace(dst)
    if delete_src and src.resolve() != dst.resolve():
        src.unlink(missing_ok=True)
    return dst


def decrypt_file(src: Path, dst: Path, passphrase: str) -> Path:
    raw = decrypt_bytes(src.read_bytes(), passphrase)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(dst.suffix + ".part")
    tmp.write_bytes(raw)
    tmp.replace(dst)
    return dst


def _enc_sibling(path: Path) -> Path:
    return path.with_name(path.name + ".enc")


def write_protected_text(path: Path, text: str, *, encrypt: bool, passphrase: str = "") -> Path:
    """Write text either plain or encrypted (<path>.enc), removing the opposite representation."""
    path.parent.mkdir(parents=True, exist_ok=True)
    enc_path = _enc_sibling(path)
    if encrypt:
        blob = encrypt_bytes(text.encode("utf-8"), passphrase)
        tmp = enc_path.with_suffix(enc_path.suffix + ".part")
        tmp.write_bytes(blob)
        tmp.replace(enc_path)
        path.unlink(missing_ok=True)
        return enc_path
    path.write_text(text, encoding="utf-8")
    enc_path.unlink(missing_ok=True)
    return path


def read_protected_text(path: Path, *, encrypt: bool = False, passphrase: str = "") -> str:
    """Read text transparently from plain path or encrypted .enc sibling."""
    enc_path = path if path.suffix == ".enc" else _enc_sibling(path)
    if path.exists():
        raw = path.read_bytes()
        if is_encrypted_blob(raw):
            return decrypt_bytes(raw, passphrase).decode("utf-8", errors="replace")
        if not encrypt or not enc_path.exists():
            return raw.decode("utf-8", errors="replace")
    if enc_path.exists():
        return decrypt_bytes(enc_path.read_bytes(), passphrase).decode("utf-8", errors="replace")
    raise FileNotFoundError(f"Protected text not found: {path}")


class VaultSession:
    """Manage a decrypted runtime SQLite DB in a private 0700 temp directory with inter-process locking."""

    def __init__(self, db_path: Path, passphrase: str) -> None:
        self.plain_db_path = db_path
        self.enc_db_path = _enc_sibling(db_path)
        self.lock_path = self.enc_db_path.with_name(self.enc_db_path.name + ".lock")
        self.passphrase = passphrase
        if not self.passphrase:
            raise VaultKeyError("Для работы с зашифрованной базой задайте HARNESS_MASTER_KEY.")

        self._tmp_dir = Path(tempfile.mkdtemp(prefix="pdh_vault_"))
        try:
            os.chmod(self._tmp_dir, 0o700)
        except OSError:
            pass
        self.runtime_db_path = self._tmp_dir / db_path.name
        self._loaded_enc_hash = ""
        self._loaded_runtime_hash = ""

        with vault_file_lock(self.lock_path):
            if self.enc_db_path.is_file():
                decrypt_file(self.enc_db_path, self.runtime_db_path, self.passphrase)
                self._loaded_enc_hash = _file_sha256(self.enc_db_path)
            elif self.plain_db_path.is_file():
                with sqlite3.connect(str(self.plain_db_path)) as conn:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                shutil.copy2(self.plain_db_path, self.runtime_db_path)
            if self.runtime_db_path.is_file():
                self._loaded_runtime_hash = _file_sha256(self.runtime_db_path)

        atexit.register(self.cleanup)

    def refresh_if_changed(self) -> bool:
        """Reload runtime DB from disk if another process updated harness.db.enc."""
        with vault_file_lock(self.lock_path):
            if not self.enc_db_path.is_file():
                return False
            cur_enc_hash = _file_sha256(self.enc_db_path)
            if cur_enc_hash and cur_enc_hash != self._loaded_enc_hash:
                decrypt_file(self.enc_db_path, self.runtime_db_path, self.passphrase)
                for suf in ("-wal", "-shm"):
                    Path(str(self.runtime_db_path) + suf).unlink(missing_ok=True)
                self._loaded_enc_hash = cur_enc_hash
                self._loaded_runtime_hash = _file_sha256(self.runtime_db_path)
                return True
        return False

    def seal(self, *, backups_dir: Path | None = None, keep_count: int = 3, force: bool = True) -> dict[str, Any]:
        """Checkpoint WAL, encrypt runtime DB back to .db.enc under flock, write backup, and remove plaintext."""
        backup_enc: Path | None = None
        skipped_unchanged = False
        with vault_file_lock(self.lock_path):
            if self.runtime_db_path.is_file():
                with sqlite3.connect(str(self.runtime_db_path)) as conn:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                cur_runtime_hash = _file_sha256(self.runtime_db_path)
                has_enc = self.enc_db_path.is_file()
                if not force and backups_dir is None and has_enc and cur_runtime_hash == self._loaded_runtime_hash:
                    skipped_unchanged = True
                else:
                    encrypt_file(self.runtime_db_path, self.enc_db_path, self.passphrase, delete_src=False)
                    self._loaded_enc_hash = _file_sha256(self.enc_db_path)
                    self._loaded_runtime_hash = cur_runtime_hash
                    if backups_dir is not None:
                        backups_dir.mkdir(parents=True, exist_ok=True)
                        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                        backup_enc = backups_dir / f"harness_{stamp}.db.enc"
                        idx = 1
                        while backup_enc.exists():
                            backup_enc = backups_dir / f"harness_{stamp}_{idx}.db.enc"
                            idx += 1
                        encrypt_file(self.runtime_db_path, backup_enc, self.passphrase, delete_src=False)
                        for old_plain in backups_dir.glob("harness_*.db"):
                            old_plain.unlink(missing_ok=True)
                        backups = sorted(backups_dir.glob("harness_*.db.enc"), key=lambda p: p.stat().st_mtime, reverse=True)
                        for old in backups[max(1, keep_count) :]:
                            old.unlink(missing_ok=True)
            self.plain_db_path.unlink(missing_ok=True)
            for suf in ("-wal", "-shm"):
                Path(str(self.plain_db_path) + suf).unlink(missing_ok=True)
        return {
            "ok": True,
            "enc_db": str(self.enc_db_path),
            "backup_enc": str(backup_enc) if backup_enc else "",
            "skipped_unchanged": skipped_unchanged,
        }

    def cleanup(self) -> None:
        if self._tmp_dir.exists():
            shutil.rmtree(self._tmp_dir, ignore_errors=True)


_ACTIVE_SESSIONS: dict[tuple[str, str], VaultSession] = {}


def get_active_vault_session(cfg: Any) -> VaultSession | None:
    """Return or open a decrypted VaultSession when cfg.encrypt_vault is enabled."""
    if not getattr(cfg, "encrypt_vault", False):
        return None
    passphrase = cfg.resolve_master_key()
    key = (str(cfg.db_path.resolve()), passphrase)
    sess = _ACTIVE_SESSIONS.get(key)
    if sess is None or not sess._tmp_dir.exists():
        sess = VaultSession(cfg.db_path, passphrase)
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
    """Return runtime SQLite DB path (decrypted temp DB when encrypt_vault=True, else cfg.db_path)."""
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
) -> dict[str, Any] | None:
    """Seal the active VaultSession for cfg.db_path back to harness.db.enc if open."""
    if not getattr(cfg, "encrypt_vault", False):
        return None
    passphrase = cfg.resolve_master_key()
    key = (str(cfg.db_path.resolve()), passphrase)
    sess = _ACTIVE_SESSIONS.get(key)
    if sess is None:
        return None
    return sess.seal(backups_dir=backups_dir, keep_count=keep_count, force=force)


def close_vault_sessions(*, seal: bool = True) -> None:
    """Seal unchanged-safe and clean up all active VaultSessions in this process."""
    for sess in list(_ACTIVE_SESSIONS.values()):
        if seal:
            try:
                sess.seal(force=False)
            except Exception:
                pass
        sess.cleanup()
    _ACTIVE_SESSIONS.clear()


atexit.register(close_vault_sessions, seal=True)


def seal_workspace(cfg: Any, passphrase: str) -> dict[str, Any]:
    """Encrypt existing harness.db, parsed/*.md|*.json, backups/*.db, and obsidian_vault/ in place."""
    if not passphrase:
        raise VaultKeyError("Не задан мастер-ключ шифрования (HARNESS_MASTER_KEY).")

    db_sealed = False
    enc_db = _enc_sibling(cfg.db_path)
    sess_key = (str(cfg.db_path.resolve()), passphrase)
    active_sess = _ACTIVE_SESSIONS.get(sess_key)
    if active_sess is not None and active_sess.runtime_db_path.is_file():
        active_sess.seal(force=True)
        db_sealed = enc_db.is_file()
    if cfg.db_path.is_file():
        with sqlite3.connect(str(cfg.db_path)) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        encrypt_file(cfg.db_path, enc_db, passphrase, delete_src=True)
        for suf in ("-wal", "-shm"):
            Path(str(cfg.db_path) + suf).unlink(missing_ok=True)
        db_sealed = True
    elif enc_db.is_file():
        db_sealed = True

    parsed_encrypted = 0
    if cfg.parsed_dir.exists():
        for f in list(cfg.parsed_dir.iterdir()):
            if f.is_file() and f.suffix.lower() in {".md", ".json"}:
                encrypt_file(f, _enc_sibling(f), passphrase, delete_src=True)
                parsed_encrypted += 1

    backups_encrypted = 0
    if cfg.backups_dir.exists():
        for f in list(cfg.backups_dir.glob("harness_*.db")):
            encrypt_file(f, _enc_sibling(f), passphrase, delete_src=True)
            backups_encrypted += 1

    vault_bundled = False
    if cfg.obsidian_export_dir.exists():
        bundle: dict[str, str] = {}
        for md in sorted(cfg.obsidian_export_dir.rglob("*.md")):
            rel = str(md.relative_to(cfg.obsidian_export_dir))
            bundle[rel] = md.read_text(encoding="utf-8", errors="replace")
            md.unlink(missing_ok=True)
        if bundle:
            enc_bundle = encrypt_bytes(json.dumps(bundle, ensure_ascii=False).encode("utf-8"), passphrase)
            (cfg.obsidian_export_dir / "vault_bundle.enc").write_bytes(enc_bundle)
            vault_bundled = True

    return {
        "ok": True,
        "db_sealed": db_sealed,
        "parsed_encrypted": parsed_encrypted,
        "backups_encrypted": backups_encrypted,
        "vault_bundled": vault_bundled,
    }
