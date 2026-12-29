"""Single-file SQLite database (v4) managing documents, folders, FTS5+trigram, sqlite-vec, clean AI graph, memory, and encrypted backups."""

from __future__ import annotations

import hashlib
import inspect
import json
import math
import os
import re
import shutil
import sqlite3
import struct
import threading
import zipfile
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterator

import numpy as np

from . import crypto_vault
from .config import HarnessConfig, _nfc, folder_fold_key, normalize_folder_path
from .crypto_vault import (
    VaultKeyError,
    VaultSession,
    decrypt_bytes,
    encrypt_bytes,
    get_vault_session_by_runtime_path,
)
from .logging_utils import log_stage
from .parser import (
    DEFAULT_TAG_DEFINITIONS,
    build_parent_child_chunks,
    build_regex_from_example,
    extract_dynamic_tags_from_page_and_tables,
    extract_entities,
    extract_markdown_headings,
    normalize_tag_value,
    validate_tag_regex,
)
from .retrieval_filters import SearchTrace, compile_filter_sql

SCHEMA_VERSION = 6
MAX_CLIQUE_DOCS = 30
_SQL_IN_BATCH = 400
_BARE_YEAR_RE = re.compile(r"^\d{4}$")
_ISO_OR_DOT_DATE_RE = re.compile(r"^(?:\d{4}-\d{2}-\d{2}|\d{2}\.\d{2}\.\d{4}|\d{2}/\d{2}/\d{4})$")

_SEARCH_STOP_WORDS: frozenset[str] = frozenset(
    {
        # Russian
        "и", "в", "во", "не", "что", "он", "на", "я", "с", "со", "как", "а", "то",
        "все", "но", "да", "ты", "к", "у", "же", "вы", "за", "бы", "по", "только",
        "ее", "мне", "было", "вот", "от", "меня", "еще", "нет", "о", "об", "из",
        "если", "уже", "или", "ни", "быть", "был", "до", "для", "мы", "их", "чем",
        "без", "при", "под", "над", "про", "это", "тот", "эти", "так", "где",
        # English
        "the", "and", "of", "in", "to", "a", "an", "is", "are", "was", "were",
        "be", "been", "being", "for", "on", "with", "as", "by", "at", "from",
        "or", "that", "this", "it", "its", "not", "but", "have", "has", "had",
        "do", "does", "did", "will", "would", "can", "could", "should", "may",
        # German
        "der", "die", "das", "und", "zu", "den", "von", "mit", "ist", "des",
        "im", "für", "auf", "ein", "eine", "eines", "einem", "einen", "als",
        "auch", "es", "wird", "bei", "aus", "nach", "war", "über", "oder",
        "nicht", "sind", "wie", "um", "am", "durch",
    }
)

_SCHEMA_READY_LOCK = threading.Lock()
_SCHEMA_READY_KEYS: set[tuple[str, int, int]] = set()
_SCHEMA_META_CACHE: dict[tuple[str, int, int], tuple[bool, bool, int]] = {}

_PLAIN_LOCAL = threading.local()
_PLAIN_GEN_LOCK = threading.Lock()
_PLAIN_DB_GENS: dict[str, int] = {}
_VAULT_ULOWER_LOCK = threading.Lock()
_VAULT_ULOWER_KEYS: set[tuple[int, int, str]] = set()

_RELATION_LABELS: dict[str, str] = {
    "shared_inn": "Общий ИНН",
    "shared_phone": "Общий телефон",
    "shared_email": "Общий Email",
    "shared_iban": "Общий IBAN",
    "shared_doc_number": "Общий № документа",
    "shared_date": "Общая дата",
    "shared_event_date": "Общая дата события",
    "shared_counterparty": "Общий контрагент",
    "shared_organization": "Общая организация",
    "shared_person": "Общее физлицо",
    "shared_case_number": "Общий № дела",
    "shared_tax_id_eu": "Общий налоговый ID",
    "shared_cadastral_number": "Общий кадастровый №",
    "shared_sku": "Общий артикул",
    "shared_project_code": "Общий код проекта",
    "shared_bik": "Общий БИК",
    "shared_bank_account": "Общий расчётный счёт",
    "has_attachment": "Вложение",
    "attachment_of": "Вложение",
    "supersedes": "Новая версия",
    "wikilink": "Ссылка Obsidian",
    "email_thread": "Цепочка писем",
    "agent_related": "Связь AI-агента",
    "semantic_similar": "Похожий смысл",
    "near_duplicate_scan": "Похожий скан",
    "ref_link": "Точная ссылка",
    "entity_hub": "Общий реквизит",
    "topic_hub": "Раздел темы",
}

_SYMMETRIC_EXCLUDED = {"supersedes", "has_attachment", "attachment_of"}
_ENTITY_LINK_TYPES = {"phone", "inn", "kpp", "ogrn", "email", "doc_number", "iban", "case_number", "tax_id_eu"}


def _classify_relation(rtype: str) -> tuple[str, str]:
    rt = str(rtype or "")
    label = _RELATION_LABELS.get(rt) or rt.replace("shared_", "Общий ").replace("_", " ")
    if rt in {"has_attachment", "attachment_of"}:
        return "attachment", label
    if rt == "supersedes":
        return "version", label
    if rt in {"wikilink", "agent_related", "email_thread"}:
        return "wikilink", label
    if rt in {"semantic_similar", "near_duplicate_scan"}:
        return "semantic", label
    if rt == "entity_hub":
        return "entity_hub", label
    if rt == "topic_hub":
        return "topic_hub", label
    return "exact", label


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_json_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    if not raw:
        return []
    try:
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, list) else []
    except Exception:
        return []


def _portable_rel_str(val: str) -> str:
    s = _nfc(str(val or "").strip())
    if "\\" in s:
        s = s.replace("\\", "/")
    return s


def _u_lower(val: Any) -> str:
    return str(val).casefold() if val is not None else ""


def _atomic_write_bytes_safe(path: Path, data: bytes) -> None:
    atomic_fn = getattr(crypto_vault, "_atomic_write_bytes", None)
    if callable(atomic_fn):
        atomic_fn(path, data)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.{threading.get_ident()}.part")
    tmp.write_bytes(data)
    if os.name != "nt":
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
    tmp.replace(path)


def _decrypt_with_fallback(
    blob: bytes,
    passphrase: str,
    *,
    kind: str,
    fallback_kinds: tuple[str, ...] = (),
) -> bytes:
    if "fallback_kinds" in inspect.signature(decrypt_bytes).parameters:
        return decrypt_bytes(blob, passphrase, kind=kind, fallback_kinds=fallback_kinds)
    try:
        return decrypt_bytes(blob, passphrase, kind=kind)
    except VaultKeyError:
        for alt in fallback_kinds:
            try:
                return decrypt_bytes(blob, passphrase, kind=alt)
            except VaultKeyError:
                continue
        raise


def serialize_f32(vector: np.ndarray | list[float]) -> bytes:
    """Serialize float vector into raw little-endian bytes for sqlite-vec / blob storage."""
    arr = np.asarray(vector, dtype=np.float32)
    return struct.pack(f"{len(arr)}f", *arr.tolist())


def deserialize_f32(blob: bytes) -> np.ndarray:
    """Deserialize raw float32 bytes back into numpy array."""
    if not blob:
        return np.zeros((0,), dtype=np.float32)
    return np.frombuffer(blob, dtype=np.float32).copy()


def _norm_centroid(vecs: list[np.ndarray]) -> np.ndarray:
    mat = np.vstack(vecs).astype(np.float32)
    mean = mat.mean(axis=0)
    return (mean / (np.linalg.norm(mean) + 1e-9)).astype(np.float32)


class _PlainConnProxy:
    """Connection proxy keeping persistent thread-local SQLite connection open and suppressing nested commits."""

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
        if self._suppress_commit:
            return
        self._conn.rollback()

    def close(self) -> None:
        return

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


class HarnessDB:
    """SQLite v4 database with FTS5+trigram, sqlite-vec KNN, nested folders, AI graph, and encrypted sessions."""

    def __init__(self, db_path: Path, embedding_dim: int = 384) -> None:
        self.db_path = Path(db_path)
        self.embedding_dim = int(embedding_dim)
        self._vault_session: VaultSession | None = get_vault_session_by_runtime_path(self.db_path)
        self._vault_backed = (self._vault_session is not None) or self.db_path.name.startswith(".vault_mem_")
        if not self._vault_backed:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.vec_enabled = False
        self.trigram_enabled = False
        self._vec_checked = False
        self.schema_version = SCHEMA_VERSION
        self._init_schema()

    def _session(self) -> VaultSession | None:
        if self._vault_session is not None and self._vault_session._conn is not None:
            return self._vault_session
        found = get_vault_session_by_runtime_path(self.db_path)
        self._vault_session = found
        return found

    def _schema_cache_key(self) -> tuple[str, int, int]:
        sess = self._session()
        conn_id = id(sess._conn) if (sess is not None and sess._conn is not None) else 0
        return (str(self.db_path.resolve()), conn_id, self.embedding_dim)

    def _invalidate_schema_ready(self) -> None:
        db_str = str(self.db_path.resolve())
        with _SCHEMA_READY_LOCK:
            stale = [k for k in _SCHEMA_READY_KEYS if k[0] == db_str]
            for k in stale:
                _SCHEMA_READY_KEYS.discard(k)
                _SCHEMA_META_CACHE.pop(k, None)
        with _VAULT_ULOWER_LOCK:
            _VAULT_ULOWER_KEYS.clear()

    @staticmethod
    def _plain_states_map() -> dict[str, dict[str, Any]]:
        m = getattr(_PLAIN_LOCAL, "conns", None)
        if m is None:
            m = {}
            _PLAIN_LOCAL.conns = m
        return m

    def _close_thread_local_conn(self) -> None:
        db_key = str(self.db_path.resolve())
        with _PLAIN_GEN_LOCK:
            _PLAIN_DB_GENS[db_key] = _PLAIN_DB_GENS.get(db_key, 0) + 1
        states = self._plain_states_map()
        st = states.pop(db_key, None)
        if st is not None:
            conn = st.get("conn")
            if conn is not None:
                try:
                    if conn.in_transaction:
                        conn.rollback()
                except Exception:
                    pass
                try:
                    conn.close()
                except Exception:
                    pass

    def _get_or_open_plain_conn(self) -> tuple[sqlite3.Connection, dict[str, Any]]:
        db_key = str(self.db_path.resolve())
        with _PLAIN_GEN_LOCK:
            cur_gen = _PLAIN_DB_GENS.get(db_key, 0)
        states = self._plain_states_map()
        st = states.get(db_key)
        if st is not None and (st.get("gen") != cur_gen or st.get("conn") is None):
            old_conn = st.get("conn")
            if old_conn is not None:
                try:
                    old_conn.close()
                except Exception:
                    pass
            states.pop(db_key, None)
            st = None
        if st is None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.db_path), timeout=30.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA temp_store=MEMORY;")
            conn.execute("PRAGMA cache_size=-32000;")
            conn.execute("PRAGMA mmap_size=134217728;")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA busy_timeout=30000;")
            conn.create_function("u_lower", 1, _u_lower)
            vec_ok = False
            try:
                import sqlite_vec

                conn.enable_load_extension(True)
                sqlite_vec.load(conn)
                conn.enable_load_extension(False)
                vec_ok = True
            except Exception:
                vec_ok = False
            st = {
                "conn": conn,
                "gen": cur_gen,
                "tx_depth": 0,
                "batch_depth": 0,
                "vec_enabled": vec_ok,
            }
            states[db_key] = st
        self.vec_enabled = bool(st["vec_enabled"])
        self._vec_checked = True
        return st["conn"], st

    @contextmanager
    def _connect(self) -> Iterator[Any]:
        sess = self._session()
        if sess is not None:
            with sess.connection_context() as conn:
                raw_conn = getattr(conn, "_conn", conn)
                ukey = (id(sess), id(raw_conn), str(getattr(sess, "_loaded_enc_hash", "")))
                with _VAULT_ULOWER_LOCK:
                    need_reg = ukey not in _VAULT_ULOWER_KEYS
                if need_reg:
                    try:
                        raw_conn.execute("SELECT u_lower('')").fetchone()
                    except sqlite3.OperationalError:
                        raw_conn.create_function("u_lower", 1, _u_lower)
                    with _VAULT_ULOWER_LOCK:
                        if len(_VAULT_ULOWER_KEYS) > 512:
                            _VAULT_ULOWER_KEYS.clear()
                        _VAULT_ULOWER_KEYS.add(ukey)
                if not self._vec_checked:
                    try:
                        conn.execute("SELECT vec_version();").fetchone()
                        self.vec_enabled = True
                    except Exception:
                        self.vec_enabled = False
                    self._vec_checked = True
                yield conn
            return
        if self._vault_backed:
            raise VaultKeyError("Vault session is closed or locked")

        conn, st = self._get_or_open_plain_conn()
        suppress = st["batch_depth"] > 0 or st["tx_depth"] > 0
        st["tx_depth"] += 1
        proxy = _PlainConnProxy(conn, suppress_commit=suppress)
        try:
            yield proxy
            if not suppress and conn.in_transaction:
                conn.commit()
        except Exception:
            if not suppress and conn.in_transaction:
                try:
                    conn.rollback()
                except Exception:
                    pass
            raise
        finally:
            st["tx_depth"] = max(0, st["tx_depth"] - 1)
            if not suppress and st["batch_depth"] == 0:
                wal_path = Path(str(self.db_path) + "-wal")
                try:
                    if wal_path.is_file() and wal_path.stat().st_size > 16 * 1024 * 1024:
                        conn.execute("PRAGMA wal_checkpoint(PASSIVE);")
                except Exception:
                    pass

    @contextmanager
    def batch_write(self) -> Iterator[None]:
        """Coalesce bulk writes into a single transaction (or encrypted VaultSession seal cycle)."""
        sess = self._session()
        if sess is not None:
            with sess.batch_write():
                yield
            return
        if self._vault_backed:
            raise VaultKeyError("Vault session is closed or locked")

        conn, st = self._get_or_open_plain_conn()
        outer = st["batch_depth"] == 0
        if outer:
            if conn.in_transaction:
                conn.commit()
            conn.execute("BEGIN IMMEDIATE;")
            st["batch_depth"] += 1
            try:
                yield
                if conn.in_transaction:
                    conn.commit()
            except Exception:
                if conn.in_transaction:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                raise
            finally:
                st["batch_depth"] = max(0, st["batch_depth"] - 1)
        else:
            st["batch_depth"] += 1
            try:
                yield
            finally:
                st["batch_depth"] = max(0, st["batch_depth"] - 1)

    def _ensure_columns(self, conn: sqlite3.Connection) -> None:
        """Safely migrate existing tables by adding missing v1–v3 columns."""
        doc_cols = {r["name"] for r in conn.execute("PRAGMA table_info(documents)").fetchall()}
        for col_name, col_def in (
            ("parent_doc_id", "TEXT DEFAULT ''"),
            ("superseded_by", "TEXT DEFAULT ''"),
            ("is_active", "INTEGER DEFAULT 1"),
            ("privacy_level", "TEXT DEFAULT 'standard'"),
            ("original_filename", "TEXT DEFAULT ''"),
            ("original_path", "TEXT DEFAULT ''"),
            ("doc_date", "TEXT DEFAULT ''"),
            ("doc_date_source", "TEXT DEFAULT 'extracted'"),
            ("visual_hash", "TEXT DEFAULT ''"),
            ("doc_type", "TEXT DEFAULT 'document'"),
            ("sender", "TEXT DEFAULT ''"),
            ("recipient", "TEXT DEFAULT ''"),
            ("subject", "TEXT DEFAULT ''"),
            ("email_message_id", "TEXT DEFAULT ''"),
            ("email_in_reply_to", "TEXT DEFAULT ''"),
            ("analysis_status", "TEXT DEFAULT 'raw'"),
            ("analysis_updated_at", "TEXT DEFAULT ''"),
            ("locked_fields_json", "TEXT DEFAULT '[]'"),
            ("centroid_blob", "BLOB"),
            ("recheck_requested", "INTEGER DEFAULT 0"),
            ("recheck_reason", "TEXT DEFAULT ''"),
            ("parse_version", "INTEGER DEFAULT 0"),
            ("chunk_version", "INTEGER DEFAULT 0"),
            ("tag_version", "INTEGER DEFAULT 0"),
            ("embed_signature", "TEXT DEFAULT ''"),
            ("deleted_at", "TEXT DEFAULT ''"),
            ("sections_json", "TEXT DEFAULT '[]'"),
            ("exhibits_json", "TEXT DEFAULT '[]'"),
            ("prompt_injection_risk", "TEXT DEFAULT ''"),
            ("extraction_profile", "TEXT DEFAULT ''"),
            ("searchable_pdf_applied", "INTEGER DEFAULT 0"),
            ("display_title", "TEXT DEFAULT ''"),
            ("is_standalone", "INTEGER DEFAULT 0"),
        ):
            if col_name not in doc_cols:
                conn.execute(f"ALTER TABLE documents ADD COLUMN {col_name} {col_def};")

        page_cols = {r["name"] for r in conn.execute("PRAGMA table_info(pages)").fetchall()}
        for col_name, col_def in (
            ("needs_vlm_ocr", "INTEGER DEFAULT 0"),
            ("screenshot_path", "TEXT DEFAULT ''"),
            ("text_source", "TEXT DEFAULT 'parser'"),
            ("ocr_quality_score", "REAL DEFAULT -1.0"),
            ("native_text", "TEXT DEFAULT ''"),
            ("ocr_loop_detected", "INTEGER DEFAULT 0"),
        ):
            if col_name not in page_cols:
                conn.execute(f"ALTER TABLE pages ADD COLUMN {col_name} {col_def};")

        chunk_cols = {r["name"] for r in conn.execute("PRAGMA table_info(chunks)").fetchall()}
        if chunk_cols:
            for col_name, col_def in (
                ("section_id", "TEXT DEFAULT ''"),
                ("section_path", "TEXT DEFAULT ''"),
                ("bbox_json", "TEXT DEFAULT '[]'"),
            ):
                if col_name not in chunk_cols:
                    conn.execute(f"ALTER TABLE chunks ADD COLUMN {col_name} {col_def};")

        nb_cols = {r["name"] for r in conn.execute("PRAGMA table_info(notebooks)").fetchall()}
        if nb_cols:
            for col_name, col_def in (
                ("kind", "TEXT DEFAULT 'note'"),
                ("entity_key", "TEXT DEFAULT ''"),
                ("source_doc_ids_json", "TEXT DEFAULT '[]'"),
                ("source_hash", "TEXT DEFAULT ''"),
            ):
                if col_name not in nb_cols:
                    conn.execute(f"ALTER TABLE notebooks ADD COLUMN {col_name} {col_def};")

        rel_cols = {r["name"] for r in conn.execute("PRAGMA table_info(relations)").fetchall()}
        for col_name, col_def in (
            ("status", "TEXT DEFAULT 'auto'"),
            ("source", "TEXT DEFAULT 'system'"),
            ("verified_by", "TEXT DEFAULT ''"),
            ("evidence_note", "TEXT DEFAULT ''"),
            ("updated_at", "TEXT DEFAULT ''"),
        ):
            if col_name not in rel_cols:
                conn.execute(f"ALTER TABLE relations ADD COLUMN {col_name} {col_def};")

        td_cols = {r["name"] for r in conn.execute("PRAGMA table_info(tag_definitions)").fetchall()}
        if td_cols and "is_linkable" not in td_cols:
            conn.execute("ALTER TABLE tag_definitions ADD COLUMN is_linkable INTEGER DEFAULT 1;")

        for tbl_name in ("memory_log", "events", "history_log", "notebooks", "todo_items"):
            cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({tbl_name})").fetchall()}
            if cols and "privacy_level" not in cols:
                conn.execute(f"ALTER TABLE {tbl_name} ADD COLUMN privacy_level TEXT DEFAULT 'standard';")

    def _init_schema(self) -> None:
        key = self._schema_cache_key()
        sess = self._session()
        if sess is None and (not self.db_path.is_file() or self.db_path.stat().st_size == 0):
            with _SCHEMA_READY_LOCK:
                _SCHEMA_READY_KEYS.discard(key)
                _SCHEMA_META_CACHE.pop(key, None)
        else:
            with _SCHEMA_READY_LOCK:
                if key in _SCHEMA_READY_KEYS and key in _SCHEMA_META_CACHE:
                    vec_ok, tri_ok, ver = _SCHEMA_META_CACHE[key]
                    self.vec_enabled = vec_ok
                    self._vec_checked = True
                    self.trigram_enabled = tri_ok
                    self.schema_version = ver
                    return

        with self._connect() as conn:
            cur_ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if cur_ver > SCHEMA_VERSION:
                raise RuntimeError(
                    f"Database schema v{cur_ver} is newer than DocVault v{SCHEMA_VERSION}. "
                    "Обновите приложение перед запуском, чтобы не повредить данные."
                )

            has_existing_docs_tbl = bool(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='documents' LIMIT 1"
                ).fetchone()
            )
            needs_mig_backup = False
            if has_existing_docs_tbl and 0 <= cur_ver < SCHEMA_VERSION:
                if cur_ver == 0:
                    try:
                        needs_mig_backup = int(conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]) > 0
                    except Exception:
                        needs_mig_backup = True
                else:
                    needs_mig_backup = True
            if needs_mig_backup:
                try:
                    raw_conn = getattr(conn, "_conn", conn)
                    if sess is not None:
                        mig_bytes = raw_conn.serialize()
                    else:
                        mem_copy = sqlite3.connect(":memory:")
                        try:
                            raw_conn.backup(mem_copy)
                            mig_bytes = mem_copy.serialize()
                        finally:
                            mem_copy.close()
                    cfg_ref = getattr(sess, "_cfg", None) if sess is not None else None
                    if cfg_ref is not None and getattr(cfg_ref, "backups_dir", None) is not None:
                        mig_backups_dir = Path(cfg_ref.backups_dir)
                    else:
                        base_db_path = sess.enc_db_path if sess is not None else self.db_path
                        mig_backups_dir = (
                            base_db_path.parent.parent / "backups"
                            if base_db_path.parent.name == "db"
                            else base_db_path.parent / "backups"
                        )
                    mig_backups_dir.mkdir(parents=True, exist_ok=True)
                    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                    if sess is not None and sess.passphrase:
                        mig_target = mig_backups_dir / f"pre_migrate_v{cur_ver}_to_v{SCHEMA_VERSION}_{stamp}.db.enc"
                        idx = 1
                        while mig_target.exists():
                            mig_target = (
                                mig_backups_dir / f"pre_migrate_v{cur_ver}_to_v{SCHEMA_VERSION}_{stamp}_{idx}.db.enc"
                            )
                            idx += 1
                        _atomic_write_bytes_safe(
                            mig_target,
                            encrypt_bytes(mig_bytes, sess.passphrase, kind="sqlite_backup"),
                        )
                    else:
                        mig_target = mig_backups_dir / f"pre_migrate_v{cur_ver}_to_v{SCHEMA_VERSION}_{stamp}.db"
                        idx = 1
                        while mig_target.exists():
                            mig_target = (
                                mig_backups_dir / f"pre_migrate_v{cur_ver}_to_v{SCHEMA_VERSION}_{stamp}_{idx}.db"
                            )
                            idx += 1
                        _atomic_write_bytes_safe(mig_target, mig_bytes)
                    old_migs = sorted(
                        [
                            p
                            for p in mig_backups_dir.glob("pre_migrate_*")
                            if p.is_file() and (p.name.endswith(".db") or p.name.endswith(".db.enc"))
                        ],
                        key=lambda p: (p.stat().st_mtime_ns, p.name),
                        reverse=True,
                    )
                    for old in old_migs[5:]:
                        old.unlink(missing_ok=True)
                except Exception:
                    pass

            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS folders (
                    path TEXT PRIMARY KEY,
                    fold_key TEXT UNIQUE NOT NULL,
                    parent_path TEXT DEFAULT '',
                    name TEXT NOT NULL,
                    depth INTEGER NOT NULL DEFAULT 1,
                    description TEXT DEFAULT '',
                    created_by TEXT DEFAULT 'system',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_folders_parent ON folders(parent_path);

                CREATE TABLE IF NOT EXISTS documents (
                    doc_id TEXT PRIMARY KEY,
                    filename TEXT NOT NULL,
                    source_path TEXT NOT NULL,
                    archive_path TEXT NOT NULL,
                    md_path TEXT NOT NULL,
                    json_path TEXT NOT NULL,
                    topic TEXT NOT NULL,
                    summary TEXT DEFAULT '',
                    outline_json TEXT DEFAULT '[]',
                    page_count INTEGER DEFAULT 0,
                    parser_backend TEXT DEFAULT 'ocria-nano',
                    llm_profile TEXT DEFAULT 'external_agent',
                    quality_tier TEXT DEFAULT 'raw:no_llm',
                    quality_warning TEXT DEFAULT '',
                    status TEXT DEFAULT 'indexed',
                    parent_doc_id TEXT DEFAULT '',
                    superseded_by TEXT DEFAULT '',
                    is_active INTEGER DEFAULT 1,
                    privacy_level TEXT DEFAULT 'standard',
                    original_filename TEXT DEFAULT '',
                    original_path TEXT DEFAULT '',
                    doc_date TEXT DEFAULT '',
                    doc_date_source TEXT DEFAULT 'extracted',
                    visual_hash TEXT DEFAULT '',
                    doc_type TEXT DEFAULT 'document',
                    sender TEXT DEFAULT '',
                    recipient TEXT DEFAULT '',
                    subject TEXT DEFAULT '',
                    email_message_id TEXT DEFAULT '',
                    email_in_reply_to TEXT DEFAULT '',
                    analysis_status TEXT DEFAULT 'raw',
                    analysis_updated_at TEXT DEFAULT '',
                    locked_fields_json TEXT DEFAULT '[]',
                    centroid_blob BLOB,
                    recheck_requested INTEGER DEFAULT 0,
                    recheck_reason TEXT DEFAULT '',
                    parse_version INTEGER DEFAULT 0,
                    chunk_version INTEGER DEFAULT 0,
                    tag_version INTEGER DEFAULT 0,
                    embed_signature TEXT DEFAULT '',
                    deleted_at TEXT DEFAULT '',
                    sections_json TEXT DEFAULT '[]',
                    exhibits_json TEXT DEFAULT '[]',
                    prompt_injection_risk TEXT DEFAULT '',
                    extraction_profile TEXT DEFAULT '',
                    searchable_pdf_applied INTEGER DEFAULT 0,
                    display_title TEXT DEFAULT '',
                    is_standalone INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS pages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    doc_id TEXT NOT NULL REFERENCES documents(doc_id) ON DELETE CASCADE,
                    page_num INTEGER NOT NULL,
                    text TEXT NOT NULL,
                    blocks_json TEXT DEFAULT '[]',
                    embedding_blob BLOB,
                    needs_vlm_ocr INTEGER DEFAULT 0,
                    screenshot_path TEXT DEFAULT '',
                    text_source TEXT DEFAULT 'parser',
                    ocr_quality_score REAL DEFAULT -1.0,
                    native_text TEXT DEFAULT '',
                    ocr_loop_detected INTEGER DEFAULT 0,
                    UNIQUE(doc_id, page_num)
                );

                CREATE TABLE IF NOT EXISTS tables_data (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    doc_id TEXT NOT NULL REFERENCES documents(doc_id) ON DELETE CASCADE,
                    page_num INTEGER NOT NULL,
                    table_idx INTEGER NOT NULL,
                    markdown TEXT NOT NULL,
                    csv_text TEXT NOT NULL,
                    row_count INTEGER DEFAULT 0,
                    col_count INTEGER DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS entities (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    doc_id TEXT NOT NULL REFERENCES documents(doc_id) ON DELETE CASCADE,
                    page_num INTEGER NOT NULL,
                    entity_type TEXT NOT NULL,
                    value TEXT NOT NULL,
                    normalized_value TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_entities_norm ON entities(entity_type, normalized_value);
                CREATE INDEX IF NOT EXISTS idx_entities_doc ON entities(doc_id);

                CREATE TABLE IF NOT EXISTS relations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_doc_id TEXT NOT NULL REFERENCES documents(doc_id) ON DELETE CASCADE,
                    target_doc_id TEXT NOT NULL REFERENCES documents(doc_id) ON DELETE CASCADE,
                    relation_type TEXT NOT NULL,
                    shared_value TEXT NOT NULL,
                    confidence REAL DEFAULT 1.0,
                    status TEXT DEFAULT 'auto',
                    source TEXT DEFAULT 'system',
                    verified_by TEXT DEFAULT '',
                    evidence_note TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT DEFAULT '',
                    UNIQUE(source_doc_id, target_doc_id, relation_type, shared_value)
                );

                CREATE TABLE IF NOT EXISTS memory_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    topic TEXT NOT NULL,
                    doc_id TEXT DEFAULT '',
                    fact TEXT NOT NULL,
                    author_agent TEXT NOT NULL,
                    quality_tier TEXT DEFAULT 'high:external_agent',
                    quality_warning TEXT DEFAULT '',
                    privacy_level TEXT DEFAULT 'standard',
                    embedding_blob BLOB,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS history_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    doc_id TEXT DEFAULT '',
                    actor TEXT NOT NULL,
                    details_json TEXT DEFAULT '{}',
                    privacy_level TEXT DEFAULT 'standard',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS tag_definitions (
                    tag_type TEXT PRIMARY KEY,
                    label TEXT NOT NULL,
                    description TEXT DEFAULT '',
                    regex_pattern TEXT DEFAULT '',
                    table_column_hints_json TEXT DEFAULT '[]',
                    link_documents INTEGER DEFAULT 1,
                    is_linkable INTEGER DEFAULT 1,
                    is_builtin INTEGER DEFAULT 0,
                    created_by TEXT DEFAULT 'system',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS document_tags (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    doc_id TEXT NOT NULL REFERENCES documents(doc_id) ON DELETE CASCADE,
                    page_num INTEGER DEFAULT 1,
                    table_idx INTEGER DEFAULT 0,
                    row_idx INTEGER DEFAULT 0,
                    tag_type TEXT NOT NULL,
                    value TEXT NOT NULL,
                    normalized_value TEXT NOT NULL,
                    status TEXT DEFAULT 'auto',
                    confidence REAL DEFAULT 1.0,
                    source TEXT DEFAULT 'parser',
                    verified_by TEXT DEFAULT '',
                    note TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(doc_id, page_num, table_idx, tag_type, normalized_value)
                );

                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    event_date TEXT NOT NULL,
                    event_time TEXT DEFAULT '',
                    category TEXT DEFAULT 'meeting',
                    location TEXT DEFAULT '',
                    person_or_org TEXT DEFAULT '',
                    notes TEXT DEFAULT '',
                    doc_id TEXT DEFAULT '',
                    status TEXT DEFAULT 'planned',
                    reminder_days INTEGER DEFAULT 3,
                    privacy_level TEXT DEFAULT 'standard',
                    created_by TEXT DEFAULT 'user',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_events_date_status ON events(event_date, status);

                CREATE VIRTUAL TABLE IF NOT EXISTS pages_fts USING fts5(
                    doc_id UNINDEXED,
                    page_num UNINDEXED,
                    filename,
                    topic,
                    content
                );

                CREATE TABLE IF NOT EXISTS chunks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    doc_id TEXT NOT NULL REFERENCES documents(doc_id) ON DELETE CASCADE,
                    page_num INTEGER NOT NULL,
                    chunk_idx INTEGER NOT NULL,
                    header TEXT DEFAULT '',
                    text TEXT NOT NULL,
                    parent_text TEXT NOT NULL,
                    embedding_blob BLOB,
                    section_id TEXT DEFAULT '',
                    section_path TEXT DEFAULT '',
                    bbox_json TEXT DEFAULT '[]',
                    UNIQUE(doc_id, page_num, chunk_idx)
                );

                CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
                    doc_id UNINDEXED,
                    page_num UNINDEXED,
                    chunk_idx UNINDEXED,
                    header,
                    content
                );

                CREATE TABLE IF NOT EXISTS notebooks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    topic TEXT NOT NULL DEFAULT 'Заметки',
                    content TEXT NOT NULL DEFAULT '',
                    doc_id TEXT DEFAULT '',
                    pinned INTEGER DEFAULT 0,
                    privacy_level TEXT DEFAULT 'standard',
                    kind TEXT DEFAULT 'note',
                    entity_key TEXT DEFAULT '',
                    source_doc_ids_json TEXT DEFAULT '[]',
                    source_hash TEXT DEFAULT '',
                    created_by TEXT DEFAULT 'user',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS intake_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    channel TEXT NOT NULL,
                    status TEXT NOT NULL,
                    file_ref TEXT NOT NULL,
                    ext TEXT DEFAULT '',
                    doc_id TEXT DEFAULT '',
                    reason_code TEXT DEFAULT '',
                    details_json TEXT DEFAULT '{}',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS todo_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    done INTEGER NOT NULL DEFAULT 0,
                    priority TEXT NOT NULL DEFAULT 'normal',
                    due_date TEXT DEFAULT '',
                    topic TEXT NOT NULL DEFAULT 'Задачи',
                    notes TEXT DEFAULT '',
                    doc_id TEXT DEFAULT '',
                    notebook_id INTEGER DEFAULT 0,
                    privacy_level TEXT DEFAULT 'standard',
                    created_by TEXT DEFAULT 'user',
                    completed_at TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS watched_sync_state (
                    rule_id TEXT NOT NULL,
                    source_path TEXT NOT NULL,
                    mtime_ns INTEGER NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    doc_id TEXT DEFAULT '',
                    status TEXT DEFAULT 'ingested',
                    synced_at TEXT NOT NULL,
                    PRIMARY KEY (rule_id, source_path)
                );
                """
            )
            self._ensure_columns(conn)

            # Create indexes after _ensure_columns so legacy v1/v2 DBs always have all referenced columns
            conn.executescript(
                """
                CREATE INDEX IF NOT EXISTS idx_docs_date ON documents(doc_date);
                CREATE INDEX IF NOT EXISTS idx_docs_topic_updated ON documents(topic, updated_at);
                CREATE INDEX IF NOT EXISTS idx_docs_analysis_status ON documents(analysis_status, updated_at);
                CREATE INDEX IF NOT EXISTS idx_docs_updated ON documents(updated_at DESC, doc_id DESC);
                CREATE INDEX IF NOT EXISTS idx_docs_email_msgid ON documents(email_message_id);
                CREATE INDEX IF NOT EXISTS idx_docs_email_reply ON documents(email_in_reply_to);
                CREATE INDEX IF NOT EXISTS idx_pages_vlm ON pages(doc_id, page_num) WHERE needs_vlm_ocr = 1;
                CREATE INDEX IF NOT EXISTS idx_tables_doc_page ON tables_data(doc_id, page_num);
                CREATE INDEX IF NOT EXISTS idx_events_doc ON events(doc_id);
                CREATE INDEX IF NOT EXISTS idx_memory_doc ON memory_log(doc_id);
                CREATE INDEX IF NOT EXISTS idx_notebooks_doc ON notebooks(doc_id);
                CREATE INDEX IF NOT EXISTS idx_history_doc_id ON history_log(doc_id, id);
                CREATE INDEX IF NOT EXISTS idx_relations_status ON relations(status, relation_type);
                CREATE INDEX IF NOT EXISTS idx_relations_src ON relations(source_doc_id);
                CREATE INDEX IF NOT EXISTS idx_relations_dst ON relations(target_doc_id);
                CREATE INDEX IF NOT EXISTS idx_rel_src_status ON relations(source_doc_id, status, relation_type);
                CREATE INDEX IF NOT EXISTS idx_rel_tgt_status ON relations(target_doc_id, status, relation_type);
                CREATE INDEX IF NOT EXISTS idx_doc_tags_type_norm ON document_tags(tag_type, normalized_value, status);
                CREATE INDEX IF NOT EXISTS idx_doc_tags_doc ON document_tags(doc_id);
                CREATE INDEX IF NOT EXISTS idx_doc_tags_status ON document_tags(status);
                CREATE INDEX IF NOT EXISTS idx_notebooks_topic ON notebooks(topic, updated_at);
                CREATE INDEX IF NOT EXISTS idx_notebooks_kind ON notebooks(kind, entity_key);
                CREATE INDEX IF NOT EXISTS idx_todos_done_due ON todo_items(done, due_date, updated_at);
                CREATE INDEX IF NOT EXISTS idx_todos_doc ON todo_items(doc_id);
                CREATE INDEX IF NOT EXISTS idx_docs_deleted ON documents(deleted_at);
                CREATE INDEX IF NOT EXISTS idx_watched_sync_doc_id ON watched_sync_state(doc_id);
                CREATE INDEX IF NOT EXISTS idx_intake_log_created ON intake_log(created_at DESC);
                """
            )

            try:
                conn.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS pages_fts_trigram USING fts5(
                        doc_id UNINDEXED,
                        page_num UNINDEXED,
                        filename,
                        topic,
                        content,
                        tokenize='trigram'
                    );
                    """
                )
                self.trigram_enabled = True
            except sqlite3.OperationalError:
                self.trigram_enabled = False

            if self.vec_enabled:
                for tbl, pk_col in (("vec_pages", "page_id"), ("vec_chunks", "chunk_id")):
                    row_sql = conn.execute(
                        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
                        (tbl,),
                    ).fetchone()
                    if row_sql and row_sql[0]:
                        m = re.search(r"float\s*\[\s*(\d+)\s*\]", str(row_sql[0]), flags=re.IGNORECASE)
                        if m and int(m.group(1)) != self.embedding_dim:
                            conn.execute(f"DROP TABLE IF EXISTS {tbl};")
                    conn.execute(
                        f"""
                        CREATE VIRTUAL TABLE IF NOT EXISTS {tbl} USING vec0(
                            {pk_col} INTEGER PRIMARY KEY,
                            embedding float[{self.embedding_dim}]
                        );
                        """
                    )

            now = _utc_now()
            for td in DEFAULT_TAG_DEFINITIONS:
                link_val = 1 if td.get("link_documents", True) else 0
                conn.execute(
                    """
                    INSERT OR IGNORE INTO tag_definitions
                    (tag_type, label, description, regex_pattern, table_column_hints_json, link_documents, is_linkable, is_builtin, created_by, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'system', ?, ?)
                    """,
                    (
                        td["tag_type"],
                        td["label"],
                        td.get("description", ""),
                        td.get("regex_pattern", ""),
                        json.dumps(td.get("table_column_hints", []), ensure_ascii=False),
                        link_val,
                        link_val,
                        1 if td.get("is_builtin", True) else 0,
                        now,
                        now,
                    ),
                )

            self._run_migrations(conn)
            conn.commit()
            self.schema_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            ready_key = self._schema_cache_key()
            with _SCHEMA_READY_LOCK:
                _SCHEMA_READY_KEYS.add(ready_key)
                _SCHEMA_META_CACHE[ready_key] = (self.vec_enabled, self.trigram_enabled, self.schema_version)

    def _run_migrations(self, conn: sqlite3.Connection) -> None:
        cur_ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if cur_ver > SCHEMA_VERSION:
            raise RuntimeError(f"Database schema v{cur_ver} > app v{SCHEMA_VERSION}")
        if cur_ver < 1:
            cur_ver = 1
            conn.execute("PRAGMA user_version = 1;")
        if cur_ver < 2:
            cur_ver = 2
            conn.execute("PRAGMA user_version = 2;")
        if cur_ver < 3:
            now = _utc_now()
            # 1. Remove local_only segregation cleanly across all tables
            for tbl in ("documents", "memory_log", "events", "history_log", "notebooks", "todo_items"):
                conn.execute(f"UPDATE {tbl} SET privacy_level = 'standard' WHERE privacy_level != 'standard' OR privacy_level IS NULL;")

            # 2. Normalize stored paths to NFC POSIX
            doc_paths = conn.execute(
                "SELECT doc_id, archive_path, source_path, md_path, json_path, original_path, topic, quality_tier, recheck_requested, analysis_status, centroid_blob FROM documents"
            ).fetchall()
            for r in doc_paths:
                did = r["doc_id"]
                new_status = r["analysis_status"] or "raw"
                if int(r["recheck_requested"] or 0) == 1:
                    new_status = "needs_recheck"
                elif new_status == "raw" and str(r["quality_tier"] or "").startswith("high:") and "agent" in str(r["quality_tier"] or ""):
                    new_status = "verified_agent"
                norm_topic, parts, _ = normalize_folder_path(r["topic"] or "Без_темы")
                self._ensure_folder_in_conn(conn, norm_topic, created_by="system", now=now)

                # Backfill centroid_blob if missing
                cblob = r["centroid_blob"]
                if cblob is None:
                    prows = conn.execute("SELECT embedding_blob FROM pages WHERE doc_id = ? AND embedding_blob IS NOT NULL", (did,)).fetchall()
                    vecs = [deserialize_f32(pr["embedding_blob"]) for pr in prows if pr["embedding_blob"]]
                    if vecs:
                        cblob = serialize_f32(_norm_centroid(vecs))

                conn.execute(
                    """
                    UPDATE documents
                    SET archive_path = ?, source_path = ?, md_path = ?, json_path = ?, original_path = ?,
                        topic = ?, analysis_status = ?, centroid_blob = ?
                    WHERE doc_id = ?
                    """,
                    (
                        _portable_rel_str(r["archive_path"]),
                        _portable_rel_str(r["source_path"]),
                        _portable_rel_str(r["md_path"]),
                        _portable_rel_str(r["json_path"]),
                        _portable_rel_str(r["original_path"]),
                        norm_topic,
                        new_status,
                        cblob,
                        did,
                    ),
                )
            for p_row in conn.execute("SELECT id, screenshot_path FROM pages WHERE screenshot_path != ''").fetchall():
                norm_s = _portable_rel_str(p_row["screenshot_path"])
                if norm_s != p_row["screenshot_path"]:
                    conn.execute("UPDATE pages SET screenshot_path = ? WHERE id = ?", (norm_s, p_row["id"]))

            conn.execute("UPDATE relations SET status = 'auto' WHERE status IS NULL OR status = '';")
            conn.execute("UPDATE relations SET source = 'system' WHERE source IS NULL OR source = '';")
            conn.execute("UPDATE tag_definitions SET is_linkable = COALESCE(link_documents, 1) WHERE is_linkable IS NULL;")
            conn.execute("PRAGMA user_version = 3;")
            cur_ver = 3
        if cur_ver < 4:
            for old_idx in ("idx_pages_doc", "idx_chunks_doc", "idx_doc_tags_norm"):
                conn.execute(f"DROP INDEX IF EXISTS {old_idx};")
            for idx_ddl in (
                "CREATE INDEX IF NOT EXISTS idx_tables_doc_page ON tables_data(doc_id, page_num);",
                "CREATE INDEX IF NOT EXISTS idx_docs_updated ON documents(updated_at DESC, doc_id DESC);",
                "CREATE INDEX IF NOT EXISTS idx_events_doc ON events(doc_id);",
                "CREATE INDEX IF NOT EXISTS idx_memory_doc ON memory_log(doc_id);",
                "CREATE INDEX IF NOT EXISTS idx_notebooks_doc ON notebooks(doc_id);",
                "CREATE INDEX IF NOT EXISTS idx_history_doc_id ON history_log(doc_id, id);",
                "CREATE INDEX IF NOT EXISTS idx_pages_vlm ON pages(doc_id, page_num) WHERE needs_vlm_ocr = 1;",
                "CREATE INDEX IF NOT EXISTS idx_rel_src_status ON relations(source_doc_id, status, relation_type);",
                "CREATE INDEX IF NOT EXISTS idx_rel_tgt_status ON relations(target_doc_id, status, relation_type);",
                "CREATE INDEX IF NOT EXISTS idx_docs_email_reply ON documents(email_in_reply_to);",
            ):
                conn.execute(idx_ddl)
            conn.execute("UPDATE relations SET status = 'auto' WHERE status IS NULL;")
            conn.execute("PRAGMA user_version = 4;")
            cur_ver = 4
        if cur_ver < 5:
            conn.execute("UPDATE pages SET text_source = 'parser' WHERE text_source IS NULL OR text_source = '';")
            conn.execute(
                "UPDATE documents SET parse_version = 1 WHERE COALESCE(parse_version, 0) = 0 AND EXISTS (SELECT 1 FROM pages p WHERE p.doc_id = documents.doc_id);"
            )
            conn.execute(
                "UPDATE documents SET chunk_version = 1 WHERE COALESCE(chunk_version, 0) = 0 AND EXISTS (SELECT 1 FROM chunks c WHERE c.doc_id = documents.doc_id);"
            )
            conn.execute(
                "UPDATE documents SET tag_version = 1 WHERE COALESCE(tag_version, 0) = 0 AND EXISTS (SELECT 1 FROM pages p WHERE p.doc_id = documents.doc_id);"
            )
            conn.execute("PRAGMA user_version = 5;")
            cur_ver = 5
        if cur_ver < 6:
            conn.execute("UPDATE documents SET deleted_at = '' WHERE deleted_at IS NULL;")
            conn.execute("UPDATE documents SET sections_json = '[]' WHERE sections_json IS NULL OR sections_json = '';")
            conn.execute("UPDATE documents SET exhibits_json = '[]' WHERE exhibits_json IS NULL OR exhibits_json = '';")
            conn.execute("UPDATE documents SET prompt_injection_risk = '' WHERE prompt_injection_risk IS NULL;")
            conn.execute("UPDATE documents SET extraction_profile = '' WHERE extraction_profile IS NULL;")
            conn.execute("UPDATE documents SET searchable_pdf_applied = 0 WHERE searchable_pdf_applied IS NULL;")
            conn.execute("UPDATE pages SET ocr_quality_score = -1.0 WHERE ocr_quality_score IS NULL;")
            conn.execute("UPDATE pages SET native_text = '' WHERE native_text IS NULL;")
            conn.execute("UPDATE pages SET ocr_loop_detected = 0 WHERE ocr_loop_detected IS NULL;")
            conn.execute("UPDATE chunks SET section_id = '' WHERE section_id IS NULL;")
            conn.execute("UPDATE chunks SET section_path = '' WHERE section_path IS NULL;")
            conn.execute("UPDATE chunks SET bbox_json = '[]' WHERE bbox_json IS NULL OR bbox_json = '';")
            conn.execute("UPDATE notebooks SET kind = 'note' WHERE kind IS NULL OR kind = '';")
            conn.execute("UPDATE notebooks SET entity_key = '' WHERE entity_key IS NULL;")
            conn.execute("UPDATE notebooks SET source_doc_ids_json = '[]' WHERE source_doc_ids_json IS NULL OR source_doc_ids_json = '';")
            conn.execute("UPDATE notebooks SET source_hash = '' WHERE source_hash IS NULL;")
            for idx_ddl in (
                "CREATE INDEX IF NOT EXISTS idx_docs_deleted ON documents(deleted_at);",
                "CREATE INDEX IF NOT EXISTS idx_watched_sync_doc_id ON watched_sync_state(doc_id);",
                "CREATE INDEX IF NOT EXISTS idx_notebooks_kind ON notebooks(kind, entity_key);",
                "CREATE INDEX IF NOT EXISTS idx_intake_log_created ON intake_log(created_at DESC);",
            ):
                conn.execute(idx_ddl)
            conn.execute("PRAGMA user_version = 6;")

    # ------------------------------------------------------------------
    # Legacy privacy helpers preserved as no-op for caller compatibility
    # ------------------------------------------------------------------

    def _is_doc_blocked(self, conn: sqlite3.Connection, doc_id: str, allow_local_only: bool = True) -> bool:
        _ = (conn, doc_id, allow_local_only)
        return False

    def set_privacy_level(self, doc_id: str, privacy_level: str, actor: str = "user") -> bool:
        _ = (privacy_level, actor)
        return self.document_exists(doc_id)

    def document_exists(self, doc_id: str) -> bool:
        with self._connect() as conn:
            return conn.execute("SELECT 1 FROM documents WHERE doc_id = ?", (doc_id,)).fetchone() is not None

    def is_document_trashed(self, doc_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(deleted_at, '') AS deleted_at FROM documents WHERE doc_id = ?",
                (doc_id,),
            ).fetchone()
            return bool(row and str(row["deleted_at"]).strip())

    # ------------------------------------------------------------------
    # Nested folder management (v3)
    # ------------------------------------------------------------------

    def _ensure_folder_in_conn(
        self,
        conn: sqlite3.Connection,
        path: str,
        *,
        description: str = "",
        created_by: str = "system",
        now: str = "",
    ) -> dict[str, Any]:
        ts = now or _utc_now()
        norm, parts, _ = normalize_folder_path(path)
        canonical_parts: list[str] = []
        parent = ""
        for idx, seg in enumerate(parts, start=1):
            candidate = "/".join([*canonical_parts, seg])
            fk = folder_fold_key(candidate)
            existing = conn.execute("SELECT path, name, parent_path, depth, description, created_by FROM folders WHERE fold_key = ?", (fk,)).fetchone()
            if existing:
                resolved_seg = existing["name"]
                full_p = existing["path"]
                if idx == len(parts) and description.strip():
                    conn.execute(
                        "UPDATE folders SET description = ?, updated_at = ? WHERE path = ?",
                        (description.strip(), ts, full_p),
                    )
            else:
                full_p = candidate
                desc_val = description.strip() if idx == len(parts) else ""
                conn.execute(
                    """
                    INSERT OR IGNORE INTO folders (path, fold_key, parent_path, name, depth, description, created_by, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (full_p, fk, parent, seg, idx, desc_val, created_by, ts, ts),
                )
                resolved_seg = seg
            canonical_parts.append(resolved_seg)
            parent = full_p
        final_path = "/".join(canonical_parts)
        return {
            "ok": True,
            "path": final_path,
            "fold_key": folder_fold_key(final_path),
            "parent_path": "/".join(canonical_parts[:-1]),
            "name": canonical_parts[-1],
            "depth": len(canonical_parts),
        }

    def ensure_folder(
        self,
        path: str,
        *,
        description: str = "",
        created_by: str = "system",
        default_topic: str = "Без_темы",
    ) -> dict[str, Any]:
        norm, _, _ = normalize_folder_path(path, default_topic=default_topic)
        with self._connect() as conn:
            res = self._ensure_folder_in_conn(conn, norm, description=description, created_by=created_by)
            conn.commit()
            return res

    def list_folders_tree(self) -> list[dict[str, Any]]:
        """Return nested folders metadata with direct & recursive document counts and review queue counts."""
        with self._connect() as conn:
            folder_rows = {
                r["path"]: dict(r)
                for r in conn.execute("SELECT path, fold_key, parent_path, name, depth, description, created_by, created_at, updated_at FROM folders").fetchall()
            }
            doc_agg = conn.execute(
                """
                SELECT topic,
                       COUNT(*) AS direct_cnt,
                       SUM(CASE WHEN analysis_status IN ('raw', 'needs_recheck') OR quality_tier IN ('raw:no_llm', 'draft:local_llm') THEN 1 ELSE 0 END) AS review_cnt
                FROM documents
                WHERE COALESCE(deleted_at, '') = ''
                GROUP BY topic
                """
            ).fetchall()

            direct_counts: dict[str, int] = {}
            direct_reviews: dict[str, int] = {}
            for r in doc_agg:
                norm_t, parts, _ = normalize_folder_path(r["topic"] or "Без_темы")
                direct_counts[norm_t] = direct_counts.get(norm_t, 0) + int(r["direct_cnt"] or 0)
                direct_reviews[norm_t] = direct_reviews.get(norm_t, 0) + int(r["review_cnt"] or 0)
                for depth_i in range(1, len(parts) + 1):
                    prefix = "/".join(parts[:depth_i])
                    if prefix not in folder_rows:
                        folder_rows[prefix] = {
                            "path": prefix,
                            "fold_key": folder_fold_key(prefix),
                            "parent_path": "/".join(parts[: depth_i - 1]),
                            "name": parts[depth_i - 1],
                            "depth": depth_i,
                            "description": "",
                            "created_by": "system",
                            "created_at": "",
                            "updated_at": "",
                        }

            all_paths = sorted(folder_rows.keys(), key=lambda p: (p.count("/"), p.lower()))
            out: list[dict[str, Any]] = []
            for p in all_paths:
                item = dict(folder_rows[p])
                prefix = p + "/"
                total_docs = sum(cnt for tp, cnt in direct_counts.items() if tp == p or tp.startswith(prefix))
                total_rev = sum(cnt for tp, cnt in direct_reviews.items() if tp == p or tp.startswith(prefix))
                item["direct_doc_count"] = direct_counts.get(p, 0)
                item["total_doc_count"] = total_docs
                item["needs_review_count"] = total_rev
                out.append(item)
            return out

    def _folder_context_map_conn(self, conn: sqlite3.Connection, topics: list[str]) -> dict[str, str]:
        """Load ancestor folder descriptions for a batch of topic paths in one SQL query."""
        all_ancestors: set[str] = set()
        topic_chains: dict[str, list[str]] = {}
        for raw_t in topics:
            t = str(raw_t or "").strip()
            if not t or t in topic_chains:
                continue
            norm_t, parts, _ = normalize_folder_path(t)
            chain = ["/".join(parts[:i]) for i in range(1, len(parts) + 1)]
            topic_chains[t] = chain
            all_ancestors.update(chain)
            if norm_t != t:
                topic_chains[norm_t] = chain
        if not all_ancestors:
            return {}
        anc_list = list(all_ancestors)
        desc_map: dict[str, tuple[str, str]] = {}
        for idx in range(0, len(anc_list), _SQL_IN_BATCH):
            batch = anc_list[idx : idx + _SQL_IN_BATCH]
            ph = ",".join("?" for _ in batch)
            for r in conn.execute(
                f"SELECT path, name, description FROM folders WHERE path IN ({ph})",
                batch,
            ).fetchall():
                desc = str(r["description"] or "").strip()
                if desc:
                    desc_map[str(r["path"])] = (str(r["name"] or r["path"]), desc)
        out: dict[str, str] = {}
        for t, chain in topic_chains.items():
            segs = [f"{desc_map[p][0]}: {desc_map[p][1]}" for p in chain if p in desc_map]
            out[t] = " > ".join(segs)
        return out

    def get_folder_context_chain(self, topic: str) -> str:
        """Walk root-to-leaf ancestor folders and format non-empty descriptions as 'Root: desc > Sub: desc'."""
        raw_t = str(topic or "").strip()
        if not raw_t:
            return ""
        with self._connect() as conn:
            return self._folder_context_map_conn(conn, [raw_t]).get(raw_t, "")

    def rename_folder(
        self,
        old_path: str,
        new_path: str,
        *,
        cfg: HarnessConfig | None = None,
        actor: str = "user",
    ) -> dict[str, Any]:
        old_norm, _, old_fk = normalize_folder_path(old_path)
        new_norm, new_parts, new_fk = normalize_folder_path(new_path)
        if not old_norm or not new_norm:
            return {"ok": False, "error": "Путь папки не может быть пустым"}
        if new_norm.startswith(old_norm + "/"):
            return {"ok": False, "error": "Нельзя перенести папку внутрь самой себя"}

        now = _utc_now()
        with self._connect() as conn:
            row = conn.execute("SELECT path, fold_key FROM folders WHERE fold_key = ?", (old_fk,)).fetchone()
            actual_old = row["path"] if row else old_norm
            collision = conn.execute("SELECT path FROM folders WHERE fold_key = ? AND fold_key != ?", (new_fk, old_fk)).fetchone()
            if collision:
                return {"ok": False, "error": f"Папка '{collision['path']}' уже существует (совпадение без учёта регистра)."}
            if actual_old == new_norm:
                return {"ok": True, "old_path": actual_old, "new_path": new_norm, "updated_docs": 0}

            # Move archive directories cleanly (2-step rename for Windows / APFS case-only renames)
            disk_rollback: tuple[Path, Path, Path] | None = None
            if cfg is not None:
                arch_root = cfg.archive_dir.resolve()
                old_dir = arch_root.joinpath(*actual_old.split("/")).resolve()
                new_dir = arch_root.joinpath(*new_parts).resolve()
                if not old_dir.is_relative_to(arch_root) or not new_dir.is_relative_to(arch_root):
                    return {"ok": False, "error": "Некорректный путь папки архива"}
                if old_dir.exists() and old_dir != new_dir:
                    new_dir.parent.mkdir(parents=True, exist_ok=True)
                    if new_dir.exists() and old_fk != new_fk:
                        if any(new_dir.iterdir()):
                            return {"ok": False, "error": f"Целевая директория {new_norm} на диске не пуста."}
                        new_dir.rmdir()
                    digest = hashlib.sha1(actual_old.encode("utf-8")).hexdigest()[:10]
                    tmp_dir = arch_root / f"_ren_tmp_{os.getpid()}_{digest}"
                    if tmp_dir.exists():
                        shutil.rmtree(tmp_dir, ignore_errors=True)
                    old_dir.rename(tmp_dir)
                    try:
                        tmp_dir.rename(new_dir)
                        disk_rollback = (old_dir, new_dir, tmp_dir)
                    except Exception:
                        if tmp_dir.exists() and not old_dir.exists():
                            tmp_dir.rename(old_dir)
                        raise

            try:
                # Ensure parent chain of new_norm exists
                if len(new_parts) > 1:
                    self._ensure_folder_in_conn(conn, "/".join(new_parts[:-1]), created_by=actor, now=now)

                # Rename folder and all descendant folders in SQLite
                affected_folders = conn.execute(
                    "SELECT path, description, created_by, created_at FROM folders WHERE path = ? OR path LIKE ?",
                    (actual_old, actual_old + "/%"),
                ).fetchall()
                for fr in affected_folders:
                    conn.execute("DELETE FROM folders WHERE path = ?", (fr["path"],))
                for fr in affected_folders:
                    fp = str(fr["path"])
                    suffix = fp[len(actual_old) :]
                    updated_fp = new_norm + suffix
                    parts = updated_fp.split("/")
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO folders (path, fold_key, parent_path, name, depth, description, created_by, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            updated_fp,
                            folder_fold_key(updated_fp),
                            "/".join(parts[:-1]),
                            parts[-1],
                            len(parts),
                            fr["description"],
                            fr["created_by"],
                            fr["created_at"] or now,
                            now,
                        ),
                    )
                if not affected_folders:
                    self._ensure_folder_in_conn(conn, new_norm, created_by=actor, now=now)

                affected_docs = conn.execute(
                    "SELECT doc_id, topic, archive_path FROM documents WHERE topic = ? OR topic LIKE ?",
                    (actual_old, actual_old + "/%"),
                ).fetchall()
                for dr in affected_docs:
                    did = dr["doc_id"]
                    old_t = str(dr["topic"])
                    new_t = new_norm + old_t[len(actual_old) :]
                    arch = _portable_rel_str(dr["archive_path"])
                    old_prefix = f"data/archive/{actual_old}/"
                    new_prefix = f"data/archive/{new_norm}/"
                    if arch.startswith(old_prefix):
                        arch = new_prefix + arch[len(old_prefix) :]
                    elif f"/{actual_old}/" in arch:
                        arch = arch.replace(f"/{actual_old}/", f"/{new_norm}/", 1)
                    conn.execute(
                        "UPDATE documents SET topic = ?, archive_path = ?, updated_at = ? WHERE doc_id = ?",
                        (new_t, arch, now, did),
                    )
                    conn.execute("UPDATE pages_fts SET topic = ? WHERE doc_id = ?", (new_t, did))
                    if self.trigram_enabled:
                        conn.execute("UPDATE pages_fts_trigram SET topic = ? WHERE doc_id = ?", (new_t, did))
                conn.commit()
            except Exception:
                if disk_rollback is not None:
                    old_d, new_d, tmp_d = disk_rollback
                    try:
                        if new_d.exists():
                            new_d.rename(tmp_d)
                            tmp_d.rename(old_d)
                    except Exception:
                        pass
                raise

        if cfg is not None:
            new_root = new_parts[0]
            if not any(folder_fold_key(c) == folder_fold_key(new_root) for c in cfg.topic_categories):
                cfg.ensure_topic_registered(new_norm)

        self.log_history(
            event_type="folder_renamed",
            actor=actor,
            details={"old_path": actual_old, "new_path": new_norm, "updated_docs": len(affected_docs)},
        )
        return {"ok": True, "old_path": actual_old, "new_path": new_norm, "updated_docs": len(affected_docs)}

    def delete_folder(
        self,
        path: str,
        *,
        cfg: HarnessConfig | None = None,
        move_docs_to: str | None = None,
        actor: str = "user",
    ) -> dict[str, Any]:
        norm, parts, fkey = normalize_folder_path(path)
        now = _utc_now()
        with self._connect() as conn:
            row = conn.execute("SELECT path FROM folders WHERE fold_key = ?", (fkey,)).fetchone()
            actual_p = row["path"] if row else norm
            docs = conn.execute(
                "SELECT doc_id, filename, topic, archive_path FROM documents WHERE topic = ? OR topic LIKE ?",
                (actual_p, actual_p + "/%"),
            ).fetchall()
            moved = 0
            if docs:
                if not move_docs_to:
                    return {"ok": False, "error": f"Папка '{actual_p}' содержит {len(docs)} док. Укажите move_docs_to."}
                dst_info = self._ensure_folder_in_conn(conn, move_docs_to, created_by=actor, now=now)
                dst_topic = dst_info["path"]
                for dr in docs:
                    did = dr["doc_id"]
                    new_arch = _portable_rel_str(dr["archive_path"])
                    if cfg is not None:
                        arch_root = cfg.archive_dir.resolve()
                        cur_abs = (cfg.root_dir / new_arch).resolve() if new_arch else Path("")
                        dst_dir = arch_root.joinpath(*dst_topic.split("/")).resolve()
                        if dst_dir.is_relative_to(arch_root):
                            dst_dir.mkdir(parents=True, exist_ok=True)
                            if cur_abs.is_file() and cur_abs.is_relative_to(arch_root):
                                target_file = dst_dir / cur_abs.name
                                if target_file.exists() and target_file != cur_abs:
                                    target_file = dst_dir / f"{did[:6]}_{cur_abs.name}"
                                cur_abs.replace(target_file)
                                new_arch = f"data/archive/{dst_topic}/{target_file.name}"
                    conn.execute(
                        "UPDATE documents SET topic = ?, archive_path = ?, updated_at = ? WHERE doc_id = ?",
                        (dst_topic, new_arch, now, did),
                    )
                    conn.execute("UPDATE pages_fts SET topic = ? WHERE doc_id = ?", (dst_topic, did))
                    if self.trigram_enabled:
                        conn.execute("UPDATE pages_fts_trigram SET topic = ? WHERE doc_id = ?", (dst_topic, did))
                    moved += 1

            conn.execute("DELETE FROM folders WHERE path = ? OR path LIKE ?", (actual_p, actual_p + "/%"))
            conn.commit()

        if cfg is not None:
            arch_root = cfg.archive_dir.resolve()
            dir_p = arch_root.joinpath(*actual_p.split("/")).resolve()
            if dir_p.is_dir() and dir_p != arch_root and dir_p.is_relative_to(arch_root):
                try:
                    # Remove empty folder tree safely
                    for cur_sub in sorted(dir_p.rglob("*"), reverse=True):
                        if cur_sub.is_dir() and not any(cur_sub.iterdir()):
                            cur_sub.rmdir()
                    if not any(dir_p.iterdir()):
                        dir_p.rmdir()
                except OSError:
                    pass

        self.log_history(event_type="folder_deleted", actor=actor, details={"path": actual_p, "moved_docs": moved})
        return {"ok": True, "deleted": actual_p, "moved_docs": moved}

    # ------------------------------------------------------------------
    # Document upsert, pages, chunks & relations
    # ------------------------------------------------------------------

    def upsert_document(
        self,
        *,
        doc_id: str,
        filename: str,
        source_path: str,
        archive_path: str,
        md_path: str,
        json_path: str,
        topic: str,
        summary: str,
        outline: list[dict[str, Any]],
        page_count: int,
        parser_backend: str,
        llm_profile: str,
        quality_tier: str,
        quality_warning: str,
        status: str = "indexed",
        parent_doc_id: str = "",
        privacy_level: str = "standard",
        original_filename: str = "",
        original_path: str = "",
        doc_date: str = "",
        doc_date_source: str = "extracted",
        visual_hash: str = "",
        doc_type: str = "document",
        sender: str = "",
        recipient: str = "",
        subject: str = "",
        email_message_id: str = "",
        email_in_reply_to: str = "",
        analysis_status: str = "raw",
        centroid: np.ndarray | list[float] | None = None,
        parse_version: int | None = None,
        chunk_version: int | None = None,
        tag_version: int | None = None,
        embed_signature: str | None = None,
        display_title: str | None = None,
        is_standalone: bool | int | None = None,
        sections: list[dict[str, Any]] | None = None,
        exhibits: list[dict[str, Any]] | None = None,
        prompt_injection_risk: str | None = None,
        extraction_profile: str | None = None,
        searchable_pdf_applied: bool | int | None = None,
    ) -> None:
        _ = privacy_level
        now = _utc_now()
        norm_topic, _, _ = normalize_folder_path(topic or "Без_темы")
        with self._connect() as conn:
            self._ensure_folder_in_conn(conn, norm_topic, created_by="system", now=now)
            existing = conn.execute(
                """
                SELECT filename, topic, summary, outline_json, parent_doc_id, quality_tier, llm_profile,
                       created_at, superseded_by, is_active, original_filename, original_path,
                       doc_date, doc_date_source, visual_hash, doc_type, sender, recipient, subject,
                       email_message_id, email_in_reply_to, analysis_status, analysis_updated_at,
                       locked_fields_json, centroid_blob, recheck_requested, recheck_reason,
                       parse_version, chunk_version, tag_version, embed_signature,
                       deleted_at, sections_json, exhibits_json, prompt_injection_risk,
                       extraction_profile, searchable_pdf_applied
                FROM documents WHERE doc_id = ?
                """,
                (doc_id,),
            ).fetchone()

            existing_locked: set[str] = set()
            if existing and existing["locked_fields_json"]:
                try:
                    existing_locked = set(json.loads(existing["locked_fields_json"] or "[]") or [])
                except Exception:
                    existing_locked = set()

            created_at = existing["created_at"] if existing else now
            superseded_by = existing["superseded_by"] if existing else ""
            is_active = existing["is_active"] if existing else 1
            final_filename = existing["filename"] if (existing and "filename" in existing_locked) else _nfc(filename)
            final_topic = existing["topic"] if (existing and "topic" in existing_locked) else norm_topic
            if final_topic != norm_topic:
                self._ensure_folder_in_conn(conn, final_topic, created_by="system", now=now)
            final_summary = existing["summary"] if (existing and "summary" in existing_locked) else summary
            final_outline_json = (
                existing["outline_json"]
                if (existing and "outline" in existing_locked)
                else json.dumps(outline, ensure_ascii=False)
            )
            final_parent_doc_id = parent_doc_id or (existing["parent_doc_id"] if existing else "")
            final_orig_name = original_filename or (existing["original_filename"] if existing else filename)
            final_orig_path = _portable_rel_str(original_path or (existing["original_path"] if existing else ""))
            if existing and ("doc_date" in existing_locked or (existing["doc_date_source"] == "manual" and existing["doc_date"])):
                final_doc_date = existing["doc_date"]
                final_date_src = existing["doc_date_source"] or "manual"
            else:
                final_doc_date = doc_date or (existing["doc_date"] if existing else "")
                final_date_src = doc_date_source or (existing["doc_date_source"] if existing else "extracted")
            final_vhash = visual_hash or (existing["visual_hash"] if existing else "")
            final_doc_type = doc_type or (existing["doc_type"] if existing else "document")
            final_sender = sender or (existing["sender"] if existing else "")
            final_recipient = recipient or (existing["recipient"] if existing else "")
            final_subject = subject or (existing["subject"] if existing else "")
            final_msgid = email_message_id or (existing["email_message_id"] if existing else "")
            final_reply_to = email_in_reply_to or (existing["email_in_reply_to"] if existing else "")
            if existing and existing["analysis_status"] in {"verified_agent", "needs_recheck"} and analysis_status == "raw":
                final_analysis_status = existing["analysis_status"]
                final_quality_tier = existing["quality_tier"] if quality_tier == "raw:no_llm" else quality_tier
                final_llm_profile = existing["llm_profile"] or llm_profile
            else:
                final_analysis_status = analysis_status or (existing["analysis_status"] if existing else "raw")
                final_quality_tier = quality_tier
                final_llm_profile = llm_profile
            final_analysis_at = existing["analysis_updated_at"] if existing else ""
            final_locked = existing["locked_fields_json"] if existing else "[]"
            final_recheck_req = existing["recheck_requested"] if existing else 0
            final_recheck_reason = existing["recheck_reason"] if existing else ""
            final_centroid = serialize_f32(centroid) if centroid is not None else (existing["centroid_blob"] if existing else None)
            final_parse_ver = int(parse_version) if parse_version is not None else int((existing["parse_version"] if existing else 0) or 0)
            final_chunk_ver = int(chunk_version) if chunk_version is not None else int((existing["chunk_version"] if existing else 0) or 0)
            final_tag_ver = int(tag_version) if tag_version is not None else int((existing["tag_version"] if existing else 0) or 0)
            final_embed_sig = str(embed_signature) if embed_signature is not None else str((existing["embed_signature"] if existing else "") or "")
            final_deleted_at = str((existing["deleted_at"] if existing else "") or "")
            final_sections_json = (
                json.dumps(sections, ensure_ascii=False)
                if sections is not None
                else str((existing["sections_json"] if existing else "[]") or "[]")
            )
            final_exhibits_json = (
                json.dumps(exhibits, ensure_ascii=False)
                if exhibits is not None
                else str((existing["exhibits_json"] if existing else "[]") or "[]")
            )
            final_pi_risk = (
                str(prompt_injection_risk)
                if prompt_injection_risk is not None
                else str((existing["prompt_injection_risk"] if existing else "") or "")
            )
            final_ext_profile = (
                str(extraction_profile)
                if extraction_profile is not None
                else str((existing["extraction_profile"] if existing else "") or "")
            )
            final_searchable_pdf = (
                (1 if searchable_pdf_applied else 0)
                if searchable_pdf_applied is not None
                else int((existing["searchable_pdf_applied"] if existing else 0) or 0)
            )
            if existing and "display_title" in existing_locked:
                final_display_title = str(existing["display_title"] or "")
            elif display_title is not None:
                final_display_title = str(display_title or "")
            else:
                final_display_title = str((existing["display_title"] if existing and "display_title" in existing.keys() else "") or "")
            final_is_standalone = (
                (1 if is_standalone else 0)
                if is_standalone is not None
                else int((existing["is_standalone"] if existing and "is_standalone" in existing.keys() else 0) or 0)
            )

            conn.execute(
                """
                INSERT INTO documents (
                    doc_id, filename, source_path, archive_path, md_path, json_path,
                    topic, summary, outline_json, page_count, parser_backend,
                    llm_profile, quality_tier, quality_warning, status,
                    parent_doc_id, superseded_by, is_active, privacy_level,
                    original_filename, original_path, doc_date, doc_date_source,
                    visual_hash, doc_type, sender, recipient, subject,
                    email_message_id, email_in_reply_to,
                    analysis_status, analysis_updated_at, locked_fields_json,
                    centroid_blob, recheck_requested, recheck_reason,
                    parse_version, chunk_version, tag_version, embed_signature,
                    deleted_at, sections_json, exhibits_json, prompt_injection_risk,
                    extraction_profile, searchable_pdf_applied, display_title, is_standalone,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'standard', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(doc_id) DO UPDATE SET
                    filename = excluded.filename,
                    source_path = excluded.source_path,
                    archive_path = excluded.archive_path,
                    md_path = excluded.md_path,
                    json_path = excluded.json_path,
                    topic = excluded.topic,
                    summary = excluded.summary,
                    outline_json = excluded.outline_json,
                    page_count = excluded.page_count,
                    parser_backend = excluded.parser_backend,
                    llm_profile = excluded.llm_profile,
                    quality_tier = excluded.quality_tier,
                    quality_warning = excluded.quality_warning,
                    status = excluded.status,
                    parent_doc_id = excluded.parent_doc_id,
                    superseded_by = excluded.superseded_by,
                    is_active = excluded.is_active,
                    privacy_level = excluded.privacy_level,
                    original_filename = excluded.original_filename,
                    original_path = excluded.original_path,
                    doc_date = excluded.doc_date,
                    doc_date_source = excluded.doc_date_source,
                    visual_hash = excluded.visual_hash,
                    doc_type = excluded.doc_type,
                    sender = excluded.sender,
                    recipient = excluded.recipient,
                    subject = excluded.subject,
                    email_message_id = excluded.email_message_id,
                    email_in_reply_to = excluded.email_in_reply_to,
                    analysis_status = excluded.analysis_status,
                    analysis_updated_at = excluded.analysis_updated_at,
                    locked_fields_json = excluded.locked_fields_json,
                    centroid_blob = excluded.centroid_blob,
                    recheck_requested = excluded.recheck_requested,
                    recheck_reason = excluded.recheck_reason,
                    parse_version = excluded.parse_version,
                    chunk_version = excluded.chunk_version,
                    tag_version = excluded.tag_version,
                    embed_signature = excluded.embed_signature,
                    deleted_at = excluded.deleted_at,
                    sections_json = excluded.sections_json,
                    exhibits_json = excluded.exhibits_json,
                    prompt_injection_risk = excluded.prompt_injection_risk,
                    extraction_profile = excluded.extraction_profile,
                    searchable_pdf_applied = excluded.searchable_pdf_applied,
                    display_title = excluded.display_title,
                    is_standalone = excluded.is_standalone,
                    updated_at = excluded.updated_at
                """,
                (
                    doc_id,
                    final_filename,
                    _portable_rel_str(source_path),
                    _portable_rel_str(archive_path),
                    _portable_rel_str(md_path),
                    _portable_rel_str(json_path),
                    final_topic,
                    final_summary,
                    final_outline_json,
                    int(page_count),
                    parser_backend,
                    final_llm_profile,
                    final_quality_tier,
                    quality_warning,
                    status,
                    final_parent_doc_id,
                    superseded_by,
                    is_active,
                    _nfc(final_orig_name),
                    final_orig_path,
                    final_doc_date,
                    final_date_src,
                    final_vhash,
                    final_doc_type,
                    final_sender,
                    final_recipient,
                    final_subject,
                    final_msgid,
                    final_reply_to,
                    final_analysis_status,
                    final_analysis_at,
                    final_locked,
                    final_centroid,
                    final_recheck_req,
                    final_recheck_reason,
                    final_parse_ver,
                    final_chunk_ver,
                    final_tag_ver,
                    final_embed_sig,
                    final_deleted_at,
                    final_sections_json,
                    final_exhibits_json,
                    final_pi_risk,
                    final_ext_profile,
                    final_searchable_pdf,
                    final_display_title,
                    final_is_standalone,
                    created_at,
                    now,
                ),
            )
            conn.commit()

    def stamp_document_pipeline_versions(
        self,
        doc_id: str,
        *,
        parse_version: int | None = None,
        chunk_version: int | None = None,
        tag_version: int | None = None,
        embed_signature: str | None = None,
        display_title: str | None = None,
        is_standalone: bool | int | None = None,
    ) -> None:
        sets: list[str] = []
        params: list[Any] = []
        if parse_version is not None:
            sets.append("parse_version = ?")
            params.append(int(parse_version))
        if chunk_version is not None:
            sets.append("chunk_version = ?")
            params.append(int(chunk_version))
        if tag_version is not None:
            sets.append("tag_version = ?")
            params.append(int(tag_version))
        if embed_signature is not None:
            sets.append("embed_signature = ?")
            params.append(str(embed_signature))
        if not sets:
            return
        params.append(doc_id)
        with self._connect() as conn:
            conn.execute(f"UPDATE documents SET {', '.join(sets)} WHERE doc_id = ?", params)
            conn.commit()

    def add_pages_and_tables(
        self,
        *,
        doc_id: str,
        filename: str,
        topic: str,
        pages: list[dict[str, Any]],
        embeddings: list[np.ndarray],
        tables: list[dict[str, Any]],
        update_centroid: bool = True,
    ) -> None:
        with self._connect() as conn:
            old_ids = [r["id"] for r in conn.execute("SELECT id FROM pages WHERE doc_id = ?", (doc_id,)).fetchall()]
            if self.vec_enabled and old_ids:
                placeholders = ",".join("?" for _ in old_ids)
                conn.execute(f"DELETE FROM vec_pages WHERE page_id IN ({placeholders})", old_ids)
            conn.execute("DELETE FROM pages WHERE doc_id = ?", (doc_id,))
            conn.execute("DELETE FROM pages_fts WHERE doc_id = ?", (doc_id,))
            if self.trigram_enabled:
                conn.execute("DELETE FROM pages_fts_trigram WHERE doc_id = ?", (doc_id,))
            conn.execute("DELETE FROM tables_data WHERE doc_id = ?", (doc_id,))

            emb_vecs: list[np.ndarray] = []
            for page, emb in zip(pages, embeddings):
                arr = np.asarray(emb, dtype=np.float32)
                emb_vecs.append(arr)
                blob = serialize_f32(arr)
                p_num = int(page["page_num"])
                needs_vlm = 1 if page.get("needs_vlm_ocr") else 0
                shot_path = _portable_rel_str(str(page.get("screenshot_path", "") or ""))
                text_src = str(page.get("text_source") or "parser")
                ocr_q = float(page.get("ocr_quality_score", -1.0)) if page.get("ocr_quality_score") is not None else -1.0
                nat_txt = str(page.get("native_text") or "")
                ocr_loop = 1 if page.get("ocr_loop_detected") else 0
                cur = conn.execute(
                    """
                    INSERT INTO pages (
                        doc_id, page_num, text, blocks_json, embedding_blob,
                        needs_vlm_ocr, screenshot_path, text_source,
                        ocr_quality_score, native_text, ocr_loop_detected
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        doc_id,
                        p_num,
                        page["text"],
                        json.dumps(page.get("blocks", []), ensure_ascii=False),
                        blob,
                        needs_vlm,
                        shot_path,
                        text_src,
                        ocr_q,
                        nat_txt,
                        ocr_loop,
                    ),
                )
                page_id = cur.lastrowid
                conn.execute(
                    "INSERT INTO pages_fts (doc_id, page_num, filename, topic, content) VALUES (?, ?, ?, ?, ?)",
                    (doc_id, p_num, filename, topic, page["text"]),
                )
                if self.trigram_enabled:
                    conn.execute(
                        "INSERT INTO pages_fts_trigram (doc_id, page_num, filename, topic, content) VALUES (?, ?, ?, ?, ?)",
                        (doc_id, p_num, filename, topic, page["text"]),
                    )
                if self.vec_enabled and page_id is not None:
                    conn.execute("INSERT INTO vec_pages (page_id, embedding) VALUES (?, ?)", (page_id, blob))

            if emb_vecs:
                should_update_centroid = update_centroid
                if not should_update_centroid:
                    crow = conn.execute("SELECT centroid_blob FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
                    should_update_centroid = crow is None or crow["centroid_blob"] is None
                if should_update_centroid:
                    c_blob = serialize_f32(_norm_centroid(emb_vecs))
                    conn.execute("UPDATE documents SET centroid_blob = ? WHERE doc_id = ?", (c_blob, doc_id))

            for tbl in tables:
                conn.execute(
                    """
                    INSERT INTO tables_data (doc_id, page_num, table_idx, markdown, csv_text, row_count, col_count)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        doc_id,
                        int(tbl["page_num"]),
                        int(tbl["table_idx"]),
                        tbl["markdown"],
                        tbl["csv_text"],
                        int(tbl["row_count"]),
                        int(tbl["col_count"]),
                    ),
                )
            conn.commit()

    def get_protected_pages(self, doc_id: str) -> dict[int, dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT page_num, text, text_source, needs_vlm_ocr, screenshot_path, blocks_json,
                       ocr_quality_score, native_text, ocr_loop_detected
                FROM pages
                WHERE doc_id = ? AND COALESCE(text_source, 'parser') != 'parser'
                ORDER BY page_num ASC
                """,
                (doc_id,),
            ).fetchall()
            if not rows:
                return {}
            pnums = [int(r["page_num"]) for r in rows]
            ph = ",".join("?" for _ in pnums)
            tbl_rows = conn.execute(
                f"""
                SELECT page_num, table_idx, markdown, csv_text, row_count, col_count
                FROM tables_data
                WHERE doc_id = ? AND page_num IN ({ph})
                ORDER BY page_num ASC, table_idx ASC
                """,
                [doc_id, *pnums],
            ).fetchall()
            tables_by_page: dict[int, list[dict[str, Any]]] = {}
            for tr in tbl_rows:
                p_n = int(tr["page_num"])
                tables_by_page.setdefault(p_n, []).append(
                    {
                        "page_num": p_n,
                        "table_idx": int(tr["table_idx"]),
                        "markdown": tr["markdown"],
                        "csv_text": tr["csv_text"],
                        "row_count": int(tr["row_count"] or 0),
                        "col_count": int(tr["col_count"] or 0),
                    }
                )
            out: dict[int, dict[str, Any]] = {}
            for r in rows:
                p_n = int(r["page_num"])
                try:
                    blocks = json.loads(r["blocks_json"] or "[]")
                    if not isinstance(blocks, list):
                        blocks = []
                except Exception:
                    blocks = []
                out[p_n] = {
                    "page_num": p_n,
                    "text": str(r["text"] or ""),
                    "text_source": str(r["text_source"] or "parser"),
                    "needs_vlm_ocr": bool(r["needs_vlm_ocr"]),
                    "screenshot_path": str(r["screenshot_path"] or ""),
                    "blocks": blocks,
                    "tables": tables_by_page.get(p_n, []),
                    "ocr_quality_score": float(r["ocr_quality_score"]) if r["ocr_quality_score"] is not None else -1.0,
                    "native_text": str(r["native_text"] or ""),
                    "ocr_loop_detected": bool(r["ocr_loop_detected"]),
                }
            return out

    def update_page_embeddings(
        self,
        doc_id: str,
        page_embeddings: dict[int, np.ndarray],
        *,
        centroid: np.ndarray | None = None,
        embed_signature: str | None = None,
    ) -> None:
        with self._connect() as conn:
            if page_embeddings:
                page_rows = {
                    int(r["page_num"]): int(r["id"])
                    for r in conn.execute("SELECT id, page_num FROM pages WHERE doc_id = ?", (doc_id,)).fetchall()
                }
                for p_num, vec in page_embeddings.items():
                    page_id = page_rows.get(int(p_num))
                    if page_id is None:
                        continue
                    blob = serialize_f32(vec)
                    conn.execute("UPDATE pages SET embedding_blob = ? WHERE id = ?", (blob, page_id))
                    if self.vec_enabled:
                        conn.execute("DELETE FROM vec_pages WHERE page_id = ?", (page_id,))
                        conn.execute("INSERT INTO vec_pages (page_id, embedding) VALUES (?, ?)", (page_id, blob))
            if centroid is not None:
                conn.execute(
                    "UPDATE documents SET centroid_blob = ? WHERE doc_id = ?",
                    (serialize_f32(centroid), doc_id),
                )
            if embed_signature is not None:
                conn.execute(
                    "UPDATE documents SET embed_signature = ? WHERE doc_id = ?",
                    (str(embed_signature), doc_id),
                )
            conn.commit()

    def add_chunks(
        self,
        *,
        doc_id: str,
        chunks: list[dict[str, Any]],
        embeddings: list[np.ndarray],
    ) -> int:
        with self._connect() as conn:
            old_ids = [r["id"] for r in conn.execute("SELECT id FROM chunks WHERE doc_id = ?", (doc_id,)).fetchall()]
            if self.vec_enabled and old_ids:
                placeholders = ",".join("?" for _ in old_ids)
                conn.execute(f"DELETE FROM vec_chunks WHERE chunk_id IN ({placeholders})", old_ids)
            conn.execute("DELETE FROM chunks WHERE doc_id = ?", (doc_id,))
            conn.execute("DELETE FROM chunks_fts WHERE doc_id = ?", (doc_id,))

            added = 0
            for ch, emb in zip(chunks, embeddings):
                blob = serialize_f32(emb)
                p_num = int(ch["page_num"])
                c_idx = int(ch["chunk_idx"])
                header = str(ch.get("header") or "")
                txt = str(ch.get("text") or "")
                parent_txt = str(ch.get("parent_text") or txt)
                sec_id = str(ch.get("section_id") or "")
                sec_path = str(ch.get("section_path") or "")
                raw_bbox = ch.get("bbox")
                if isinstance(raw_bbox, list):
                    bbox_json = json.dumps(raw_bbox, ensure_ascii=False)
                elif isinstance(ch.get("bbox_json"), str) and ch.get("bbox_json"):
                    bbox_json = str(ch["bbox_json"])
                else:
                    bbox_json = "[]"
                cur = conn.execute(
                    """
                    INSERT INTO chunks (
                        doc_id, page_num, chunk_idx, header, text, parent_text,
                        embedding_blob, section_id, section_path, bbox_json
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (doc_id, p_num, c_idx, header, txt, parent_txt, blob, sec_id, sec_path, bbox_json),
                )
                chunk_id = cur.lastrowid
                conn.execute(
                    "INSERT INTO chunks_fts (doc_id, page_num, chunk_idx, header, content) VALUES (?, ?, ?, ?, ?)",
                    (doc_id, p_num, c_idx, header, txt),
                )
                if self.vec_enabled and chunk_id is not None:
                    conn.execute("INSERT INTO vec_chunks (chunk_id, embedding) VALUES (?, ?)", (chunk_id, blob))
                added += 1
            conn.commit()
        return added

    def get_document_sections(self, doc_id: str) -> list[dict[str, Any]]:
        """Return parsed document section outline JSON list."""
        with self._connect() as conn:
            row = conn.execute("SELECT sections_json FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
            return _parse_json_list(row["sections_json"]) if row else []

    def get_document_exhibits(self, doc_id: str) -> list[dict[str, Any]]:
        """Return extracted PDF exhibits metadata JSON list."""
        with self._connect() as conn:
            row = conn.execute("SELECT exhibits_json FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
            return _parse_json_list(row["exhibits_json"]) if row else []

    def get_document_chunks(self, doc_id: str) -> list[dict[str, Any]]:
        """Return ordered chunks for a document with section and bounding-box metadata."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, doc_id, page_num, chunk_idx, header, text, parent_text,
                       COALESCE(section_id, '') AS section_id,
                       COALESCE(section_path, '') AS section_path,
                       COALESCE(bbox_json, '[]') AS bbox_json
                FROM chunks
                WHERE doc_id = ?
                ORDER BY page_num ASC, chunk_idx ASC
                """,
                (doc_id,),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                d["bbox"] = _parse_json_list(d.pop("bbox_json", "[]"))
                out.append(d)
            return out

    def get_chunks_by_section(self, doc_id: str, section_id: str) -> list[dict[str, Any]]:
        """Return ordered chunks belonging to a specific document section_id."""
        clean_sid = str(section_id or "").strip()
        if not clean_sid:
            return []
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, doc_id, page_num, chunk_idx, header, text, parent_text,
                       COALESCE(section_id, '') AS section_id,
                       COALESCE(section_path, '') AS section_path,
                       COALESCE(bbox_json, '[]') AS bbox_json
                FROM chunks
                WHERE doc_id = ? AND section_id = ?
                ORDER BY page_num ASC, chunk_idx ASC
                """,
                (doc_id, clean_sid),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                d["bbox"] = _parse_json_list(d.pop("bbox_json", "[]"))
                out.append(d)
            return out

    def link_exact_reference_relations(
        self,
        doc_id: str,
        refs: list[dict[str, Any]],
        *,
        max_fanout: int = 8,
    ) -> int:
        """Create bidirectional ref_link edges for exact whole-value reference matches within max_fanout."""
        if not doc_id or not refs:
            return 0
        cap = max(1, int(max_fanout))
        skip_types = {"date", "due_date", "event_date", "year"}
        now = _utc_now()
        inserted = 0
        seen_norms: set[str] = set()
        with self._connect() as conn:
            src_row = conn.execute(
                "SELECT 1 FROM documents WHERE doc_id = ? AND is_active = 1 AND COALESCE(deleted_at, '') = ''",
                (doc_id,),
            ).fetchone()
            if not src_row:
                return 0
            for ref in refs:
                if not isinstance(ref, dict):
                    continue
                rtype = str(ref.get("tag_type") or ref.get("entity_type") or ref.get("ref_type") or "").strip().lower()
                if rtype in skip_types:
                    continue
                raw_val = str(ref.get("normalized_value") or ref.get("value") or "").strip()
                if not raw_val:
                    continue
                norm_val = (
                    normalize_tag_value(rtype, raw_val)
                    if rtype and not ref.get("normalized_value")
                    else raw_val
                ).strip()
                if len(norm_val) < 4 or _BARE_YEAR_RE.match(norm_val) or _ISO_OR_DOT_DATE_RE.match(norm_val):
                    continue
                norm_fold = norm_val.casefold()
                if norm_fold in seen_norms:
                    continue
                seen_norms.add(norm_fold)
                variants = tuple(dict.fromkeys([norm_val, norm_fold, norm_val.upper()]))
                v_ph = ",".join("?" for _ in variants)
                matches_tag = conn.execute(
                    f"""
                    SELECT DISTINCT dt.doc_id
                    FROM document_tags dt
                    JOIN documents d ON d.doc_id = dt.doc_id
                    WHERE dt.normalized_value IN ({v_ph})
                      AND COALESCE(dt.status, 'auto') != 'rejected'
                      AND d.is_active = 1
                      AND COALESCE(d.deleted_at, '') = ''
                      AND d.doc_id != ?
                    """,
                    (*variants, doc_id),
                ).fetchall()
                matches_ent = conn.execute(
                    f"""
                    SELECT DISTINCT e.doc_id
                    FROM entities e
                    JOIN documents d ON d.doc_id = e.doc_id
                    WHERE e.normalized_value IN ({v_ph})
                      AND d.is_active = 1
                      AND COALESCE(d.deleted_at, '') = ''
                      AND d.doc_id != ?
                    """,
                    (*variants, doc_id),
                ).fetchall()
                targets = sorted({str(r["doc_id"]) for r in (*matches_tag, *matches_ent)})
                if not targets or len(targets) > cap:
                    continue
                shared = norm_val[:120]
                for target_id in targets:
                    inserted += self._insert_relation_conn(
                        conn,
                        source_doc_id=doc_id,
                        target_doc_id=target_id,
                        relation_type="ref_link",
                        shared_value=shared,
                        confidence=1.0,
                        status="auto",
                        source="exact_ref_linker",
                        now=now,
                    )
                    inserted += self._insert_relation_conn(
                        conn,
                        source_doc_id=target_id,
                        target_doc_id=doc_id,
                        relation_type="ref_link",
                        shared_value=shared,
                        confidence=1.0,
                        status="auto",
                        source="exact_ref_linker",
                        now=now,
                    )
            if inserted:
                conn.commit()
        return inserted

    def _insert_relation_conn(
        self,
        conn: sqlite3.Connection,
        *,
        source_doc_id: str,
        target_doc_id: str,
        relation_type: str,
        shared_value: str,
        confidence: float = 1.0,
        status: str = "auto",
        source: str = "system",
        verified_by: str = "",
        evidence_note: str = "",
        unreject: bool = False,
        now: str = "",
    ) -> int:
        if not source_doc_id or not target_doc_id or source_doc_id == target_doc_id:
            return 0
        ts = now or _utc_now()
        existing = conn.execute(
            """
            SELECT id, status FROM relations
            WHERE source_doc_id = ? AND target_doc_id = ? AND relation_type = ? AND shared_value = ?
            """,
            (source_doc_id, target_doc_id, relation_type, shared_value),
        ).fetchone()
        if existing is None and relation_type in {"semantic_similar", "near_duplicate_scan"}:
            existing = conn.execute(
                """
                SELECT id, status FROM relations
                WHERE source_doc_id = ? AND target_doc_id = ? AND relation_type = ?
                ORDER BY CASE WHEN status = 'rejected' THEN 0 ELSE 1 END, id ASC
                LIMIT 1
                """,
                (source_doc_id, target_doc_id, relation_type),
            ).fetchone()
        if existing is not None:
            ex_status = str(existing["status"] or "auto")
            if ex_status == "rejected" and not (unreject or status == "verified"):
                return 0
            if status == "verified" or (unreject and ex_status == "rejected"):
                conn.execute(
                    """
                    UPDATE relations
                    SET status = ?, source = ?, verified_by = ?, evidence_note = ?, confidence = ?, shared_value = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (status, source, verified_by, evidence_note, float(confidence), shared_value, ts, int(existing["id"])),
                )
                return 1
            return 0
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO relations
            (source_doc_id, target_doc_id, relation_type, shared_value, confidence, status, source, verified_by, evidence_note, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                source_doc_id,
                target_doc_id,
                relation_type,
                shared_value,
                float(confidence),
                status,
                source,
                verified_by,
                evidence_note,
                ts,
                ts,
            ),
        )
        return int(cur.rowcount or 0)

    def add_relation(
        self,
        *,
        source_doc_id: str,
        target_doc_id: str,
        relation_type: str,
        shared_value: str,
        confidence: float = 1.0,
        status: str = "auto",
        source: str = "system",
        verified_by: str = "",
        evidence_note: str = "",
        unreject: bool = False,
        bidirectional: bool = False,
    ) -> int:
        if status not in {"auto", "proposed", "verified", "rejected"}:
            status = "auto"
        now = _utc_now()
        with self._connect() as conn:
            added = self._insert_relation_conn(
                conn,
                source_doc_id=source_doc_id,
                target_doc_id=target_doc_id,
                relation_type=relation_type,
                shared_value=shared_value,
                confidence=confidence,
                status=status,
                source=source,
                verified_by=verified_by,
                evidence_note=evidence_note,
                unreject=unreject,
                now=now,
            )
            if bidirectional and relation_type not in _SYMMETRIC_EXCLUDED:
                added += self._insert_relation_conn(
                    conn,
                    source_doc_id=target_doc_id,
                    target_doc_id=source_doc_id,
                    relation_type=relation_type,
                    shared_value=shared_value,
                    confidence=confidence,
                    status=status,
                    source=source,
                    verified_by=verified_by,
                    evidence_note=evidence_note,
                    unreject=unreject,
                    now=now,
                )
            conn.commit()
        return added

    def review_relation(
        self,
        relation_id: int,
        action: str,
        *,
        actor: str = "user",
        evidence_note: str = "",
    ) -> dict[str, Any]:
        act = (action or "").strip().lower()
        status_map = {"verify": "verified", "verified": "verified", "reject": "rejected", "rejected": "rejected", "reset": "auto", "auto": "auto"}
        new_status = status_map.get(act)
        if not new_status:
            raise ValueError("action must be verify, reject, or reset")
        now = _utc_now()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM relations WHERE id = ?", (int(relation_id),)).fetchone()
            if not row:
                return {"ok": False, "error": f"Связь {relation_id} не найдена"}
            src, dst, rtype, sval = row["source_doc_id"], row["target_doc_id"], row["relation_type"], row["shared_value"]
            note = evidence_note.strip() or (row["evidence_note"] or "")
            ver_by = actor if new_status in {"verified", "rejected"} else ""
            if rtype not in _SYMMETRIC_EXCLUDED:
                conn.execute(
                    """
                    UPDATE relations
                    SET status = ?, verified_by = ?, evidence_note = ?, updated_at = ?
                    WHERE relation_type = ? AND shared_value = ?
                      AND ((source_doc_id = ? AND target_doc_id = ?) OR (source_doc_id = ? AND target_doc_id = ?))
                    """,
                    (new_status, ver_by, note, now, rtype, sval, src, dst, dst, src),
                )
            else:
                conn.execute(
                    "UPDATE relations SET status = ?, verified_by = ?, evidence_note = ?, updated_at = ? WHERE id = ?",
                    (new_status, ver_by, note, now, int(relation_id)),
                )
            conn.commit()
        self.log_history(
            event_type="relation_reviewed",
            doc_id=src,
            actor=actor,
            details={"relation_id": relation_id, "target_doc_id": dst, "relation_type": rtype, "status": new_status},
        )
        return {"ok": True, "relation_id": relation_id, "status": new_status, "verified_by": ver_by}

    def link_wikilinks(self, doc_id: str, wikilinks: list[str]) -> int:
        if not wikilinks:
            return 0
        now = _utc_now()
        added = 0
        with self._connect() as conn:
            docs = conn.execute("SELECT doc_id, filename, original_filename FROM documents WHERE doc_id != ?", (doc_id,)).fetchall()
            lookup: dict[str, str] = {}
            for d in docs:
                for cand in (d["filename"], d["original_filename"]):
                    c = str(cand or "").strip()
                    if c:
                        lookup[c.lower()] = d["doc_id"]
                        lookup[Path(c).stem.lower()] = d["doc_id"]
            for wl in wikilinks:
                raw = Path(str(wl).strip().split("/")[-1]).name
                keys = [raw.lower(), Path(raw).stem.lower(), str(wl).strip().lower()]
                target_id = next((lookup[k] for k in keys if k in lookup), None)
                if target_id and target_id != doc_id:
                    for a, b in ((doc_id, target_id), (target_id, doc_id)):
                        added += self._insert_relation_conn(
                            conn,
                            source_doc_id=a,
                            target_doc_id=b,
                            relation_type="wikilink",
                            shared_value=wl[:80],
                            confidence=1.0,
                            status="auto",
                            source="wikilink",
                            now=now,
                        )
            conn.commit()
        return added

    def link_email_threads(
        self,
        doc_id: str,
        *,
        message_id: str = "",
        in_reply_to: str = "",
        references: list[str] | None = None,
    ) -> int:
        clean_mid = (message_id or "").strip().lower()
        clean_reply = (in_reply_to or "").strip().lower()
        ref_ids = [r.strip().lower() for r in (references or []) if r and r.strip()]
        parent_ids = sorted({x for x in [clean_reply, *ref_ids] if x and x != clean_mid})
        if not parent_ids and not clean_mid:
            return 0

        now = _utc_now()
        added = 0
        with self._connect() as conn:
            linked_targets: list[tuple[str, str]] = []
            if parent_ids:
                ph = ",".join("?" for _ in parent_ids)
                parents = conn.execute(
                    f"SELECT doc_id, email_message_id FROM documents WHERE doc_id != ? AND lower(email_message_id) IN ({ph})",
                    [doc_id, *parent_ids],
                ).fetchall()
                for pr in parents:
                    linked_targets.append((pr["doc_id"], pr["email_message_id"] or "thread"))
            if clean_mid:
                children = conn.execute(
                    "SELECT doc_id FROM documents WHERE doc_id != ? AND lower(email_in_reply_to) = ?",
                    (doc_id, clean_mid),
                ).fetchall()
                for ch in children:
                    linked_targets.append((ch["doc_id"], clean_mid))

            for other_id, thread_val in linked_targets:
                for a, b in ((doc_id, other_id), (other_id, doc_id)):
                    added += self._insert_relation_conn(
                        conn,
                        source_doc_id=a,
                        target_doc_id=b,
                        relation_type="email_thread",
                        shared_value=thread_val[:120],
                        confidence=1.0,
                        status="auto",
                        source="email_header",
                        now=now,
                    )
            conn.commit()
        return added

    def link_shared_event_dates(self, doc_id: str, event_dates: list[str]) -> int:
        clean_dates = sorted({d.strip() for d in event_dates if d and len(d.strip()) == 10})
        if not clean_dates:
            return 0
        now = _utc_now()
        added = 0
        with self._connect() as conn:
            cur_doc = conn.execute("SELECT doc_date_source FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
            cur_src = str(cur_doc["doc_date_source"] or "extracted") if cur_doc else "extracted"
            if cur_src == "mtime_fallback" and not conn.execute("SELECT 1 FROM events WHERE doc_id = ?", (doc_id,)).fetchone():
                # Still link if explicit extracted event dates exist in text, only skip pure mtime doc_date noise
                pass

            for dt in clean_dates:
                matches = conn.execute(
                    """
                    SELECT DISTINCT doc_id FROM (
                        SELECT doc_id FROM documents
                        WHERE doc_id != ? AND doc_date = ?
                          AND COALESCE(deleted_at, '') = ''
                          AND COALESCE(doc_date_source, 'extracted') != 'mtime_fallback'
                        UNION ALL
                        SELECT e.doc_id FROM events e
                        JOIN documents d ON d.doc_id = e.doc_id
                        WHERE e.doc_id != '' AND e.doc_id != ? AND e.event_date = ?
                          AND COALESCE(d.deleted_at, '') = ''
                    )
                    LIMIT ?
                    """,
                    (doc_id, dt, doc_id, dt, MAX_CLIQUE_DOCS),
                ).fetchall()
                if len(matches) >= MAX_CLIQUE_DOCS:
                    continue
                for m in matches:
                    other_id = m["doc_id"]
                    for a, b in ((doc_id, other_id), (other_id, doc_id)):
                        added += self._insert_relation_conn(
                            conn,
                            source_doc_id=a,
                            target_doc_id=b,
                            relation_type="shared_event_date",
                            shared_value=dt,
                            confidence=0.9,
                            status="auto",
                            source="parser",
                            now=now,
                        )
            conn.commit()
        return added

    def add_entities_and_build_relations(self, doc_id: str, entities: list[dict[str, Any]]) -> int:
        now = _utc_now()
        new_relations = 0
        with self._connect() as conn:
            conn.execute("DELETE FROM entities WHERE doc_id = ?", (doc_id,))
            for ent in entities:
                conn.execute(
                    "INSERT INTO entities (doc_id, page_num, entity_type, value, normalized_value) VALUES (?, ?, ?, ?, ?)",
                    (doc_id, int(ent["page_num"]), ent["entity_type"], ent["value"], ent["normalized_value"]),
                )

            rejected_pairs = {
                (r["tag_type"], r["normalized_value"])
                for r in conn.execute(
                    "SELECT tag_type, normalized_value FROM document_tags WHERE doc_id = ? AND status = 'rejected'",
                    (doc_id,),
                ).fetchall()
            }
            linkable_defs = {
                r["tag_type"]: bool(r["is_linkable"] if r["is_linkable"] is not None else r["link_documents"])
                for r in conn.execute("SELECT tag_type, link_documents, is_linkable FROM tag_definitions").fetchall()
            }

            seen_keys = {
                (e["entity_type"], e["normalized_value"])
                for e in entities
                if e["entity_type"] in _ENTITY_LINK_TYPES
                and len(e["normalized_value"]) >= 5
                and linkable_defs.get(e["entity_type"], True)
                and (e["entity_type"], e["normalized_value"]) not in rejected_pairs
            }
            for etype, norm_val in seen_keys:
                matches = conn.execute(
                    """
                    SELECT DISTINCT e.doc_id
                    FROM entities e
                    JOIN documents d ON d.doc_id = e.doc_id
                    WHERE e.entity_type = ? AND e.normalized_value = ? AND e.doc_id != ?
                      AND d.is_active = 1
                      AND COALESCE(d.deleted_at, '') = ''
                      AND NOT EXISTS (
                          SELECT 1 FROM document_tags dt
                          WHERE dt.doc_id = e.doc_id AND dt.tag_type = e.entity_type
                            AND dt.normalized_value = e.normalized_value AND dt.status = 'rejected'
                      )
                    LIMIT ?
                    """,
                    (etype, norm_val, doc_id, MAX_CLIQUE_DOCS),
                ).fetchall()
                if len(matches) >= MAX_CLIQUE_DOCS:
                    continue
                rel_type = f"shared_{etype}"
                for m in matches:
                    other_id = m["doc_id"]
                    for a, b in ((doc_id, other_id), (other_id, doc_id)):
                        new_relations += self._insert_relation_conn(
                            conn,
                            source_doc_id=a,
                            target_doc_id=b,
                            relation_type=rel_type,
                            shared_value=norm_val,
                            confidence=1.0,
                            status="auto",
                            source="entity_parser",
                            now=now,
                        )
            conn.commit()
        return new_relations

    def _collect_active_centroids_conn(self, conn: sqlite3.Connection) -> tuple[list[str], np.ndarray]:
        doc_rows = conn.execute(
            "SELECT doc_id, centroid_blob FROM documents WHERE is_active = 1 AND COALESCE(deleted_at, '') = ''"
        ).fetchall()
        missing_ids = [r["doc_id"] for r in doc_rows if not r["centroid_blob"]]
        pages_by_doc: dict[str, list[np.ndarray]] = {}
        if missing_ids:
            ph = ",".join("?" for _ in missing_ids)
            for pr in conn.execute(
                f"SELECT doc_id, embedding_blob FROM pages WHERE doc_id IN ({ph}) AND embedding_blob IS NOT NULL",
                missing_ids,
            ).fetchall():
                vec = deserialize_f32(pr["embedding_blob"])
                if vec.size == self.embedding_dim:
                    pages_by_doc.setdefault(pr["doc_id"], []).append(vec)

        ids: list[str] = []
        vecs: list[np.ndarray] = []
        for r in doc_rows:
            did = r["doc_id"]
            if r["centroid_blob"]:
                v = deserialize_f32(r["centroid_blob"])
            elif did in pages_by_doc:
                v = _norm_centroid(pages_by_doc[did])
                conn.execute("UPDATE documents SET centroid_blob = ? WHERE doc_id = ?", (serialize_f32(v), did))
            else:
                continue
            if v.size != self.embedding_dim:
                continue
            norm = float(np.linalg.norm(v))
            if norm > 1e-8:
                ids.append(did)
                vecs.append((v / norm).astype(np.float32))
        if not vecs:
            return [], np.zeros((0, self.embedding_dim), dtype=np.float32)
        return ids, np.vstack(vecs)

    def build_semantic_relations(self, doc_id: str, threshold: float = 0.93, top_k: int = 3) -> int:
        if top_k <= 0:
            return 0
        now = _utc_now()
        with self._connect() as conn:
            ids, mat = self._collect_active_centroids_conn(conn)
            if doc_id not in ids or len(ids) < 2:
                return 0
            idx = ids.index(doc_id)
            sims = mat @ mat[idx]
            sims[idx] = -1.0
            cand_indices = np.where(sims >= float(threshold))[0]
            if cand_indices.size == 0:
                return 0
            order = cand_indices[np.argsort(sims[cand_indices])[::-1]][:top_k]
            new_relations = 0
            for j in order:
                sim = float(sims[int(j)])
                other_id = ids[int(j)]
                shared = f"cosine:{sim:.2f}"
                conf = round(sim, 3)
                for a, b in ((doc_id, other_id), (other_id, doc_id)):
                    # Skip if exact semantic_similar tombstone exists
                    rej = conn.execute(
                        "SELECT 1 FROM relations WHERE source_doc_id = ? AND target_doc_id = ? AND relation_type = 'semantic_similar' AND status = 'rejected'",
                        (a, b),
                    ).fetchone()
                    if rej:
                        continue
                    new_relations += self._insert_relation_conn(
                        conn,
                        source_doc_id=a,
                        target_doc_id=b,
                        relation_type="semantic_similar",
                        shared_value=shared,
                        confidence=conf,
                        status="proposed",
                        source="embedding_centroid",
                        now=now,
                    )
            conn.commit()
        return new_relations

    def rebuild_all_semantic_relations(self, threshold: float = 0.86, top_k: int = 3) -> dict[str, int]:
        """Vectorized O(N*D) matrix similarity rebuild creating 'proposed' semantic edges cleanly."""
        now = _utc_now()
        with self._connect() as conn:
            ids, mat = self._collect_active_centroids_conn(conn)
            n = len(ids)
            if n < 2 or top_k <= 0:
                return {"documents_checked": n, "new_relations": 0}

            # Clear old auto-proposed semantic links before recomputing, preserving verified and rejected decisions
            conn.execute("DELETE FROM relations WHERE relation_type = 'semantic_similar' AND status = 'proposed'")

            rejected_pairs = {
                (r["source_doc_id"], r["target_doc_id"])
                for r in conn.execute(
                    "SELECT source_doc_id, target_doc_id FROM relations WHERE relation_type = 'semantic_similar' AND status = 'rejected'"
                ).fetchall()
            }

            chunk_size = 512
            added = 0
            k_eff = min(int(top_k), n - 1)
            thresh = float(threshold)
            for start in range(0, n, chunk_size):
                end = min(n, start + chunk_size)
                block = mat[start:end] @ mat.T
                for local_i in range(end - start):
                    i = start + local_i
                    row_sims = block[local_i]
                    row_sims[i] = -1.0
                    above = np.where(row_sims >= thresh)[0]
                    if above.size == 0:
                        continue
                    if above.size > k_eff:
                        top_local = above[np.argpartition(row_sims[above], -k_eff)[-k_eff:]]
                        order = top_local[np.argsort(row_sims[top_local])[::-1]]
                    else:
                        order = above[np.argsort(row_sims[above])[::-1]]

                    src = ids[i]
                    for j in order:
                        dst = ids[int(j)]
                        sim = float(row_sims[int(j)])
                        shared = f"cosine:{sim:.2f}"
                        conf = round(sim, 3)
                        for a, b in ((src, dst), (dst, src)):
                            if (a, b) in rejected_pairs:
                                continue
                            added += self._insert_relation_conn(
                                conn,
                                source_doc_id=a,
                                target_doc_id=b,
                                relation_type="semantic_similar",
                                shared_value=shared,
                                confidence=conf,
                                status="proposed",
                                source="embedding_centroid",
                                now=now,
                            )
            conn.commit()
        self.log_history(
            event_type="semantic_relations_rebuilt",
            actor="system",
            details={"documents_checked": n, "new_relations": added, "threshold": threshold},
        )
        return {"documents_checked": n, "new_relations": added}

    # ------------------------------------------------------------------
    # Search: Exact + Hybrid with sqlite-vec KNN
    # ------------------------------------------------------------------

    _YO_ROOT_SWAPS: tuple[tuple[str, str], ...] = (
        ("счет", "счёт"),
        ("расчет", "расчёт"),
        ("учет", "учёт"),
        ("отчет", "отчёт"),
        ("зачет", "зачёт"),
        ("платеж", "платёж"),
        ("прием", "приём"),
        ("заем", "заём"),
        ("объем", "объём"),
        ("подъем", "подъём"),
        ("съем", "съём"),
        ("жилье", "жильё"),
        ("договоренн", "договорённ"),
        ("истек", "истёк"),
        ("алена", "алёна"),
        ("артем", "артём"),
        ("федор", "фёдор"),
        ("семен", "семён"),
        ("петр", "пётр"),
    )

    @classmethod
    def _expand_yo_variants(cls, text: str) -> list[str]:
        raw = str(text or "").strip()
        if not raw:
            return []
        out: list[str] = [raw]
        seen: set[str] = {raw.casefold()}

        def _push(cand: str) -> None:
            cf = cand.casefold()
            if cand and cf not in seen:
                seen.add(cf)
                out.append(cand)

        if "ё" in raw or "Ё" in raw:
            _push(raw.replace("ё", "е").replace("Ё", "Е"))
        low = raw.casefold()
        for plain, yo in cls._YO_ROOT_SWAPS:
            if plain in low:
                _push(re.sub(re.escape(plain), yo, raw, flags=re.IGNORECASE))
            if yo in low:
                _push(re.sub(re.escape(yo), plain, raw, flags=re.IGNORECASE))
        return out

    @classmethod
    def _build_fts_or_expr(cls, tokens: list[str], *, prefix: bool = True) -> str:
        terms: list[str] = []
        seen: set[str] = set()
        for tok in tokens[:8]:
            for var in cls._expand_yo_variants(tok):
                clean = var.replace('"', "").strip()
                if not clean:
                    continue
                term = f'"{clean}"*' if (prefix and len(clean) >= 4) else f'"{clean}"'
                t_key = term.casefold()
                if t_key not in seen:
                    seen.add(t_key)
                    terms.append(term)
                # For longer inflected Cyrillic words (>=6 chars), also add trimmed 5+ char root prefix
                if (
                    prefix
                    and len(clean) >= 6
                    and clean.isalpha()
                    and clean[-1].casefold() in "аяыиуеоюё"
                    and any("а" <= ch.casefold() <= "я" or ch.casefold() == "ё" for ch in clean)
                ):
                    stem = clean[:-1]
                    if len(stem) >= 5:
                        st_term = f'"{stem}"*'
                        st_key = st_term.casefold()
                        if st_key not in seen:
                            seen.add(st_key)
                            terms.append(st_term)
        return " OR ".join(terms)

    def find_exact(
        self,
        query: str,
        limit: int = 20,
        allow_local_only: bool = True,
        include_trashed: bool = False,
    ) -> dict[str, Any]:
        _ = allow_local_only
        q = (query or "").strip()
        if not q:
            return {"query": "", "entity_matches": [], "text_matches": []}
        digits_only = "".join(ch for ch in q if ch.isdigit())
        q_variants = self._expand_yo_variants(q)[:4]
        q_folds = [v.casefold() for v in q_variants]
        q_fold_pats = [f"%{vf}%" for vf in q_folds]
        trash_sql = "" if include_trashed else " AND COALESCE(d.deleted_at, '') = ''"

        def _or_like(col_expr: str) -> str:
            return "(" + " OR ".join(f"{col_expr} LIKE ?" for _ in q_fold_pats) + ")"

        with self._connect() as conn:
            if digits_only and len(digits_only) >= 4:
                d_pat = f"%{digits_only[-9:] if len(digits_only) >= 10 else digits_only}%"
                ent_rows = conn.execute(
                    f"""
                    SELECT e.doc_id, d.filename, d.topic, e.page_num, e.entity_type, e.value, e.normalized_value
                    FROM entities e JOIN documents d ON d.doc_id = e.doc_id
                    WHERE (e.normalized_value LIKE ? OR {_or_like('u_lower(e.value)')}){trash_sql}
                      AND NOT EXISTS (
                          SELECT 1 FROM document_tags dt
                          WHERE dt.doc_id = e.doc_id AND dt.page_num = e.page_num
                            AND dt.tag_type = e.entity_type AND dt.normalized_value = e.normalized_value
                            AND dt.status = 'rejected'
                      )
                    LIMIT ?
                    """,
                    (d_pat, *q_fold_pats, limit),
                ).fetchall()
                tag_rows = conn.execute(
                    f"""
                    SELECT t.doc_id, d.filename, d.topic, t.page_num, t.table_idx, t.tag_type AS entity_type,
                           t.value, t.normalized_value, t.status
                    FROM document_tags t JOIN documents d ON d.doc_id = t.doc_id
                    WHERE t.status != 'rejected' AND (t.normalized_value LIKE ? OR {_or_like('u_lower(t.value)')}){trash_sql}
                    LIMIT ?
                    """,
                    (d_pat, *q_fold_pats, limit),
                ).fetchall()
            else:
                ent_rows = conn.execute(
                    f"""
                    SELECT e.doc_id, d.filename, d.topic, e.page_num, e.entity_type, e.value, e.normalized_value
                    FROM entities e JOIN documents d ON d.doc_id = e.doc_id
                    WHERE ({_or_like('u_lower(e.normalized_value)')} OR {_or_like('u_lower(e.value)')}){trash_sql}
                      AND NOT EXISTS (
                          SELECT 1 FROM document_tags dt
                          WHERE dt.doc_id = e.doc_id AND dt.page_num = e.page_num
                            AND dt.tag_type = e.entity_type AND dt.normalized_value = e.normalized_value
                            AND dt.status = 'rejected'
                      )
                    LIMIT ?
                    """,
                    (*q_fold_pats, *q_fold_pats, limit),
                ).fetchall()
                tag_rows = conn.execute(
                    f"""
                    SELECT t.doc_id, d.filename, d.topic, t.page_num, t.table_idx, t.tag_type AS entity_type,
                           t.value, t.normalized_value, t.status
                    FROM document_tags t JOIN documents d ON d.doc_id = t.doc_id
                    WHERE t.status != 'rejected' AND ({_or_like('u_lower(t.normalized_value)')} OR {_or_like('u_lower(t.value)')}){trash_sql}
                    LIMIT ?
                    """,
                    (*q_fold_pats, *q_fold_pats, limit),
                ).fetchall()

            merged_entities: dict[tuple[str, int, str, str], dict[str, Any]] = {}
            for r in ent_rows:
                d = dict(r)
                d.setdefault("table_idx", 0)
                d.setdefault("status", "auto")
                merged_entities[(d["doc_id"], int(d["page_num"]), d["entity_type"], d["normalized_value"])] = d
            for r in tag_rows:
                d = dict(r)
                key = (d["doc_id"], int(d["page_num"]), d["entity_type"], d["normalized_value"])
                prev = merged_entities.get(key)
                if prev is None or int(d.get("table_idx", 0)) > int(prev.get("table_idx", 0)) or d.get("status") == "verified":
                    merged_entities[key] = d

            fts_query = " OR ".join(f'"{v.replace(chr(34), chr(34) * 2)}"' for v in q_variants)
            seen_pages: set[tuple[str, int]] = set()
            text_matches: list[dict[str, Any]] = []

            def _collect_fts(table_name: str) -> None:
                try:
                    rows = conn.execute(
                        f"""
                        SELECT f.doc_id, f.page_num, f.filename, f.topic,
                               snippet({table_name}, 4, '[', ']', '...', 24) AS snippet
                        FROM {table_name} f
                        JOIN documents d ON d.doc_id = f.doc_id
                        WHERE {table_name} MATCH ?{trash_sql}
                        ORDER BY rank LIMIT ?
                        """,
                        (fts_query, limit),
                    ).fetchall()
                    for r in rows:
                        key = (r["doc_id"], int(r["page_num"]))
                        if key not in seen_pages:
                            seen_pages.add(key)
                            text_matches.append(dict(r))
                except sqlite3.OperationalError:
                    pass

            _collect_fts("pages_fts")
            if self.trigram_enabled and len(q) >= 3 and len(text_matches) < limit:
                _collect_fts("pages_fts_trigram")

            if not text_matches:
                for r in conn.execute(
                    f"""
                    SELECT p.doc_id, p.page_num, d.filename, d.topic, p.text
                    FROM pages p JOIN documents d ON d.doc_id = p.doc_id
                    WHERE {_or_like('u_lower(p.text)')}{trash_sql} LIMIT ?
                    """,
                    (*q_fold_pats, limit),
                ).fetchall():
                    key = (r["doc_id"], int(r["page_num"]))
                    if key not in seen_pages:
                        seen_pages.add(key)
                        ptxt = str(r["text"] or "")
                        ptxt_low = ptxt.casefold()
                        pos = -1
                        for qf in q_folds:
                            pos = ptxt_low.find(qf)
                            if pos >= 0:
                                break
                        if pos >= 0:
                            start = max(0, pos - 100)
                            end = min(len(ptxt), pos + len(q) + 100)
                            snip = ptxt[start:end]
                            if start > 0:
                                snip = "..." + snip
                            if end < len(ptxt):
                                snip = snip + "..."
                        else:
                            snip = ptxt[:200]
                        text_matches.append(
                            {
                                "doc_id": r["doc_id"],
                                "page_num": int(r["page_num"]),
                                "filename": r["filename"],
                                "topic": r["topic"],
                                "snippet": snip,
                            }
                        )

            for r in conn.execute(
                f"""
                SELECT d.doc_id, d.filename, d.topic, d.sender, d.recipient, d.subject
                FROM documents d
                WHERE ({_or_like('u_lower(d.sender)')} OR {_or_like('u_lower(d.recipient)')} OR {_or_like('u_lower(d.subject)')}){trash_sql}
                LIMIT ?
                """,
                (*q_fold_pats, *q_fold_pats, *q_fold_pats, limit),
            ).fetchall():
                key = (r["doc_id"], 1)
                if key not in seen_pages:
                    seen_pages.add(key)
                    text_matches.append(
                        {
                            "doc_id": r["doc_id"],
                            "page_num": 1,
                            "filename": r["filename"],
                            "topic": r["topic"],
                            "snippet": f"From: {r['sender']} | To: {r['recipient']} | Subject: {r['subject']}",
                        }
                    )

            return {
                "query": q,
                "entity_matches": list(merged_entities.values())[:limit],
                "text_matches": text_matches[:limit],
            }

    @staticmethod
    def _window_snippet(text: str, tokens: list[str], max_len: int = 260) -> str:
        if len(text) <= max_len:
            return text
        low = text.casefold()
        hit_pos = -1
        for tok in tokens:
            t_low = tok.casefold()
            if len(t_low) < 2:
                continue
            pos = low.find(t_low)
            if pos >= 0 and (hit_pos < 0 or pos < hit_pos):
                hit_pos = pos
        if hit_pos < 0:
            return text[:max_len]
        start = max(0, hit_pos - max_len // 2)
        if start + max_len > len(text):
            start = max(0, len(text) - max_len)
        return text[start : start + max_len]

    def search_hybrid(
        self,
        query: str,
        query_embedding: np.ndarray,
        topic: str | None = None,
        limit: int = 10,
        include_inactive: bool = False,
        allow_local_only: bool = True,
        reranker: Any = None,
        candidate_pool: int = 25,
        include_subfolders: bool = True,
        metadata_filter: dict[str, Any] | None = None,
        trace: SearchTrace | None = None,
        include_trashed: bool = False,
        min_rerank_score: float | None = None,
    ) -> list[dict[str, Any]]:
        """RRF over FTS5 + sqlite-vec KNN (chunks & pages), optional CrossEncoder rerank, and Parent-Child expansion."""
        _ = allow_local_only
        q_blob = serialize_f32(query_embedding)
        pool = max(int(candidate_pool), int(limit) * 3)
        page_scores: dict[tuple[str, int], dict[str, Any]] = {}
        chunk_scores: dict[tuple[str, int, int], dict[str, Any]] = {}
        selective_filter = bool(topic) or (metadata_filter is not None)

        def _stage(name: str):
            return trace.stage(name) if trace is not None else nullcontext()

        doc_filters: list[str] = []
        doc_params: list[Any] = []
        if topic:
            norm_t, _, _ = normalize_folder_path(topic)
            if include_subfolders:
                doc_filters.append("(d.topic = ? OR d.topic LIKE ?)")
                doc_params.extend([norm_t, f"{norm_t}/%"])
            else:
                doc_filters.append("d.topic = ?")
                doc_params.append(norm_t)
        if not include_inactive:
            doc_filters.append("d.is_active = 1")
        if not include_trashed:
            doc_filters.append("COALESCE(d.deleted_at, '') = ''")
        if metadata_filter is not None:
            mf_sql, mf_params = compile_filter_sql(metadata_filter, doc_alias="d")
            if mf_sql:
                doc_filters.append(f"({mf_sql})")
                doc_params.extend(mf_params)
        doc_where_suffix = (" AND " + " AND ".join(doc_filters)) if doc_filters else ""

        raw_tokens = [
            t.replace('"', "").strip()
            for t in re.findall(r"[^\s\"'`.,;:!?()\[\]{}«»]+", query)
            if t.replace('"', "").strip()
        ]
        fts_tokens = [t for t in raw_tokens if len(t) >= 2 and t.casefold() not in _SEARCH_STOP_WORDS]
        if not fts_tokens:
            fts_tokens = [t for t in raw_tokens if len(t) >= 2]
        tri_tokens = [t for t in fts_tokens if len(t) >= 3]

        with self._connect() as conn:
            if fts_tokens:
                fts_expr = self._build_fts_or_expr(fts_tokens, prefix=True)
                tri_expr = self._build_fts_or_expr(tri_tokens, prefix=False) if tri_tokens else ""
                for table_name, weight in (("pages_fts", 0.6), ("pages_fts_trigram", 0.35)):
                    stage_name = "fts_pages" if table_name == "pages_fts" else "trigram_pages"
                    if table_name == "pages_fts_trigram":
                        if not self.trigram_enabled or not tri_expr or len(query.strip()) < 3:
                            continue
                        expr = tri_expr
                    else:
                        expr = fts_expr
                    if not expr:
                        continue
                    sql = f"""
                        SELECT f.doc_id, f.page_num, f.filename, f.topic,
                               snippet({table_name}, 4, '[', ']', '...', 28) AS snippet
                        FROM {table_name} f
                        JOIN documents d ON d.doc_id = f.doc_id
                        WHERE {table_name} MATCH ?{doc_where_suffix}
                        ORDER BY rank LIMIT ?
                    """
                    u_rank = 0
                    with _stage(stage_name):
                        try:
                            seen_ret: set[tuple[str, int]] = set()
                            for row in conn.execute(sql, [expr, *doc_params, pool]).fetchall():
                                key = (row["doc_id"], int(row["page_num"]))
                                if key in seen_ret:
                                    continue
                                seen_ret.add(key)
                                u_rank += 1
                                entry = page_scores.setdefault(
                                    key,
                                    {
                                        "doc_id": row["doc_id"],
                                        "page_num": int(row["page_num"]),
                                        "chunk_idx": 0,
                                        "filename": row["filename"],
                                        "topic": row["topic"],
                                        "snippet": row["snippet"],
                                        "score": 0.0,
                                    },
                                )
                                entry["score"] += weight / (60 + u_rank)
                        except sqlite3.OperationalError:
                            pass
                    if trace is not None:
                        trace.set_count(stage_name, u_rank)

                u_rank = 0
                with _stage("fts_chunks"):
                    try:
                        sql_cf = f"""
                            SELECT cf.doc_id, cf.page_num, cf.chunk_idx, d.filename, d.topic,
                                   cf.header, snippet(chunks_fts, 4, '[', ']', '...', 28) AS snippet,
                                   COALESCE(c.text, '') AS chunk_text,
                                   COALESCE(c.parent_text, '') AS parent_text,
                                   COALESCE(c.section_id, '') AS section_id,
                                   COALESCE(c.section_path, '') AS section_path,
                                   COALESCE(c.bbox_json, '[]') AS bbox_json
                            FROM chunks_fts cf
                            JOIN documents d ON d.doc_id = cf.doc_id
                            LEFT JOIN chunks c ON c.doc_id = cf.doc_id AND c.page_num = cf.page_num AND c.chunk_idx = cf.chunk_idx
                            WHERE chunks_fts MATCH ?{doc_where_suffix}
                            ORDER BY rank LIMIT ?
                        """
                        seen_cf: set[tuple[str, int, int]] = set()
                        for row in conn.execute(sql_cf, [fts_expr, *doc_params, pool * 2]).fetchall():
                            ckey = (row["doc_id"], int(row["page_num"]), int(row["chunk_idx"] or 0))
                            if ckey in seen_cf:
                                continue
                            seen_cf.add(ckey)
                            u_rank += 1
                            contrib = 0.9 / (60 + u_rank)
                            entry = chunk_scores.setdefault(
                                ckey,
                                {
                                    "doc_id": row["doc_id"],
                                    "page_num": int(row["page_num"]),
                                    "chunk_idx": int(row["chunk_idx"] or 0),
                                    "filename": row["filename"],
                                    "topic": row["topic"],
                                    "snippet": row["snippet"],
                                    "header": row["header"],
                                    "score": 0.0,
                                },
                            )
                            if contrib > entry.get("_chunk_score", -1.0):
                                entry["_chunk_score"] = contrib
                                entry["snippet"] = row["snippet"]
                                if row["chunk_text"]:
                                    entry["chunk_text"] = row["chunk_text"]
                                    entry["text"] = row["chunk_text"]
                                if row["parent_text"]:
                                    entry["parent_text"] = row["parent_text"]
                                if row["header"]:
                                    entry["header"] = row["header"]
                                entry["section_id"] = str(row["section_id"] or "")
                                entry["section_path"] = str(row["section_path"] or "")
                                entry["bbox"] = _parse_json_list(row["bbox_json"])
                            entry["score"] += contrib
                    except sqlite3.OperationalError:
                        pass
                if trace is not None:
                    trace.set_count("fts_chunks", u_rank)

            # Vector KNN search on chunks via sqlite-vec MATCH index (with selective-filter recall fallback)
            chunk_vec_hits: list[tuple[str, int, int, str, str, str, str, str, str, str, str, float]] = []
            with _stage("vec_chunks"):
                has_chunks = conn.execute("SELECT 1 FROM chunks LIMIT 1").fetchone() is not None
                if has_chunks and self.vec_enabled:
                    knn_k = min(600, pool * (6 if doc_filters else 3))
                    sql_knn_c = f"""
                        SELECT c.doc_id, c.page_num, c.chunk_idx, d.filename, d.topic,
                               c.text AS chunk_text, c.header, c.parent_text,
                               COALESCE(c.section_id, '') AS section_id,
                               COALESCE(c.section_path, '') AS section_path,
                               COALESCE(c.bbox_json, '[]') AS bbox_json,
                               k_hits.distance AS dist
                        FROM (
                            SELECT chunk_id, distance FROM vec_chunks WHERE embedding MATCH ? AND k = ?
                        ) k_hits
                        JOIN chunks c ON c.id = k_hits.chunk_id
                        JOIN documents d ON d.doc_id = c.doc_id
                        WHERE 1=1{doc_where_suffix}
                        ORDER BY k_hits.distance ASC LIMIT ?
                    """
                    try:
                        for row in conn.execute(sql_knn_c, [q_blob, knn_k, *doc_params, pool * 2]).fetchall():
                            chunk_vec_hits.append(
                                (
                                    row["doc_id"],
                                    int(row["page_num"]),
                                    int(row["chunk_idx"] or 0),
                                    row["filename"],
                                    row["topic"],
                                    row["chunk_text"],
                                    row["header"],
                                    row["parent_text"],
                                    str(row["section_id"] or ""),
                                    str(row["section_path"] or ""),
                                    str(row["bbox_json"] or "[]"),
                                    float(row["dist"]),
                                )
                            )
                    except sqlite3.OperationalError:
                        chunk_vec_hits = []

                if has_chunks and (not chunk_vec_hits or (selective_filter and len(chunk_vec_hits) < limit)):
                    sql_cnp = f"""
                        SELECT c.doc_id, c.page_num, c.chunk_idx, d.filename, d.topic,
                               c.text AS chunk_text, c.header, c.parent_text,
                               COALESCE(c.section_id, '') AS section_id,
                               COALESCE(c.section_path, '') AS section_path,
                               COALESCE(c.bbox_json, '[]') AS bbox_json,
                               c.embedding_blob
                        FROM chunks c JOIN documents d ON d.doc_id = c.doc_id
                        WHERE c.embedding_blob IS NOT NULL{doc_where_suffix}
                        LIMIT 2000
                    """
                    q_norm = query_embedding / (np.linalg.norm(query_embedding) + 1e-9)
                    merged_c: dict[tuple[str, int, int], tuple[str, int, int, str, str, str, str, str, str, str, str, float]] = {
                        (h[0], h[1], h[2]): h for h in chunk_vec_hits
                    }
                    for row in conn.execute(sql_cnp, doc_params).fetchall():
                        ckey = (row["doc_id"], int(row["page_num"]), int(row["chunk_idx"] or 0))
                        if ckey in merged_c:
                            continue
                        vec = deserialize_f32(row["embedding_blob"])
                        if vec.shape != q_norm.shape:
                            continue
                        v_norm = vec / (np.linalg.norm(vec) + 1e-9)
                        dist = float(1.0 - np.dot(q_norm, v_norm))
                        merged_c[ckey] = (
                            row["doc_id"],
                            int(row["page_num"]),
                            int(row["chunk_idx"] or 0),
                            row["filename"],
                            row["topic"],
                            row["chunk_text"],
                            row["header"],
                            row["parent_text"],
                            str(row["section_id"] or ""),
                            str(row["section_path"] or ""),
                            str(row["bbox_json"] or "[]"),
                            dist,
                        )
                    chunk_vec_hits = sorted(merged_c.values(), key=lambda x: x[11])[: pool * 2]

                seen_vc: set[tuple[str, int, int]] = set()
                u_rank_vc = 0
                for (
                    doc_id,
                    page_num,
                    chunk_idx,
                    filename,
                    dtopic,
                    chunk_text,
                    header,
                    parent_text,
                    sec_id,
                    sec_path,
                    bbox_json,
                    _dist,
                ) in chunk_vec_hits:
                    ckey = (doc_id, page_num, chunk_idx)
                    if ckey in seen_vc:
                        continue
                    seen_vc.add(ckey)
                    u_rank_vc += 1
                    contrib = 1.0 / (60 + u_rank_vc)
                    snip = self._window_snippet(chunk_text, fts_tokens, 260)
                    parsed_bbox = _parse_json_list(bbox_json)
                    entry = chunk_scores.setdefault(
                        ckey,
                        {
                            "doc_id": doc_id,
                            "page_num": page_num,
                            "chunk_idx": chunk_idx,
                            "filename": filename,
                            "topic": dtopic,
                            "snippet": snip,
                            "text": chunk_text,
                            "chunk_text": chunk_text,
                            "header": header,
                            "parent_text": parent_text,
                            "section_id": sec_id,
                            "section_path": sec_path,
                            "bbox": parsed_bbox,
                            "score": 0.0,
                        },
                    )
                    if contrib > entry.get("_chunk_score", -1.0):
                        entry["_chunk_score"] = contrib
                        entry["snippet"] = snip
                        entry["text"] = chunk_text
                        entry["chunk_text"] = chunk_text
                        entry["header"] = header
                        entry["parent_text"] = parent_text
                        entry["section_id"] = sec_id
                        entry["section_path"] = sec_path
                        entry["bbox"] = parsed_bbox
                    entry["score"] += contrib
            if trace is not None:
                trace.set_count("vec_chunks", u_rank_vc)

            vec_hits: list[tuple[str, int, str, str, str, float]] = []
            with _stage("vec_pages"):
                if self.vec_enabled:
                    knn_k = min(600, pool * (6 if doc_filters else 2))
                    sql_knn_p = f"""
                        SELECT p.doc_id, p.page_num, d.filename, d.topic,
                               substr(p.text, 1, 260) AS snippet, k_hits.distance AS dist
                        FROM (
                            SELECT page_id, distance FROM vec_pages WHERE embedding MATCH ? AND k = ?
                        ) k_hits
                        JOIN pages p ON p.id = k_hits.page_id
                        JOIN documents d ON d.doc_id = p.doc_id
                        WHERE 1=1{doc_where_suffix}
                        ORDER BY k_hits.distance ASC LIMIT ?
                    """
                    try:
                        for row in conn.execute(sql_knn_p, [q_blob, knn_k, *doc_params, pool]).fetchall():
                            vec_hits.append(
                                (
                                    row["doc_id"],
                                    int(row["page_num"]),
                                    row["filename"],
                                    row["topic"],
                                    row["snippet"],
                                    float(row["dist"]),
                                )
                            )
                    except sqlite3.OperationalError:
                        vec_hits = []

                if not vec_hits or (selective_filter and len(vec_hits) < limit):
                    sql_np = f"""
                        SELECT p.doc_id, p.page_num, d.filename, d.topic, substr(p.text, 1, 260) AS snippet, p.embedding_blob
                        FROM pages p JOIN documents d ON d.doc_id = p.doc_id
                        WHERE p.embedding_blob IS NOT NULL{doc_where_suffix}
                        LIMIT 2000
                    """
                    q_norm = query_embedding / (np.linalg.norm(query_embedding) + 1e-9)
                    merged_p: dict[tuple[str, int], tuple[str, int, str, str, str, float]] = {
                        (h[0], h[1]): h for h in vec_hits
                    }
                    for row in conn.execute(sql_np, doc_params).fetchall():
                        pkey = (row["doc_id"], int(row["page_num"]))
                        if pkey in merged_p:
                            continue
                        vec = deserialize_f32(row["embedding_blob"])
                        if vec.shape != q_norm.shape:
                            continue
                        v_norm = vec / (np.linalg.norm(vec) + 1e-9)
                        dist = float(1.0 - np.dot(q_norm, v_norm))
                        merged_p[pkey] = (row["doc_id"], int(row["page_num"]), row["filename"], row["topic"], row["snippet"], dist)
                    vec_hits = sorted(merged_p.values(), key=lambda x: x[5])[:pool]

                seen_vp: set[tuple[str, int]] = set()
                u_rank_vp = 0
                for doc_id, page_num, filename, dtopic, snippet, _dist in vec_hits:
                    key = (doc_id, page_num)
                    if key in seen_vp:
                        continue
                    seen_vp.add(key)
                    u_rank_vp += 1
                    entry = page_scores.setdefault(
                        key,
                        {
                            "doc_id": doc_id,
                            "page_num": page_num,
                            "chunk_idx": 0,
                            "filename": filename,
                            "topic": dtopic,
                            "snippet": snippet,
                            "score": 0.0,
                        },
                    )
                    entry["score"] += 0.6 / (60 + u_rank_vp)
            if trace is not None:
                trace.set_count("vec_pages", u_rank_vp)

            # Combine chunk-level RRF entries (up to 2 chunks per page) with page-level scores
            chunks_by_page: dict[tuple[str, int], list[dict[str, Any]]] = {}
            for (did, p_num, _c_idx), item in chunk_scores.items():
                chunks_by_page.setdefault((did, p_num), []).append(item)
            merged_items: list[dict[str, Any]] = []
            for pkey, c_list in chunks_by_page.items():
                p_bonus = float(page_scores.get(pkey, {}).get("score") or 0.0)
                c_list.sort(key=lambda x: x["score"], reverse=True)
                for c_item in c_list[:2]:
                    c_item["score"] += p_bonus
                    merged_items.append(c_item)
            for pkey, p_item in page_scores.items():
                if pkey not in chunks_by_page:
                    merged_items.append(p_item)

            rerank_pool = min(pool, max(int(limit) * 2, 24)) if int(candidate_pool) <= 25 else pool
            cand_limit = rerank_pool if reranker is not None else limit
            all_ranked = sorted(merged_items, key=lambda x: x["score"], reverse=True)
            if len(all_ranked) > cand_limit:
                pool_doc_cap = max(3, math.ceil(cand_limit / 4))
                p1: list[dict[str, Any]] = []
                p2: list[dict[str, Any]] = []
                p_counts: dict[str, int] = {}
                for item in all_ranked:
                    did = str(item.get("doc_id") or "")
                    if p_counts.get(did, 0) < pool_doc_cap:
                        p1.append(item)
                        p_counts[did] = p_counts.get(did, 0) + 1
                    else:
                        p2.append(item)
                ranked = (p1 + p2)[:cand_limit]
            else:
                ranked = all_ranked[:cand_limit]
            with _stage("hydrate"):
                if ranked:
                    r_ids = list({item["doc_id"] for item in ranked})
                    meta_map: dict[str, Any] = {}
                    for idx in range(0, len(r_ids), _SQL_IN_BATCH):
                        batch = r_ids[idx : idx + _SQL_IN_BATCH]
                        ph = ",".join("?" for _ in batch)
                        for r in conn.execute(
                            f"""
                            SELECT doc_id, summary, quality_tier, quality_warning, is_active, superseded_by,
                                   doc_date, doc_type, sender, recipient, subject, analysis_status,
                                   COALESCE(prompt_injection_risk, '') AS prompt_injection_risk
                            FROM documents WHERE doc_id IN ({ph})
                            """,
                            batch,
                        ).fetchall():
                            meta_map[r["doc_id"]] = r
                    folder_ctx_map = self._folder_context_map_conn(
                        conn, [str(item.get("topic") or "") for item in ranked]
                    )
                    need_parent = [(item["doc_id"], item["page_num"]) for item in ranked if not item.get("parent_text")]
                    page_txt_map: dict[tuple[str, int], str] = {}
                    if need_parent:
                        need_dids = list({did for did, _ in need_parent})
                        need_set = set(need_parent)
                        for idx in range(0, len(need_dids), _SQL_IN_BATCH):
                            batch = need_dids[idx : idx + _SQL_IN_BATCH]
                            nph = ",".join("?" for _ in batch)
                            for prow in conn.execute(
                                f"SELECT doc_id, page_num, text FROM pages WHERE doc_id IN ({nph})",
                                batch,
                            ).fetchall():
                                k = (prow["doc_id"], int(prow["page_num"]))
                                if k in need_set:
                                    page_txt_map[k] = prow["text"][:4000]

                    for item in ranked:
                        item.pop("_chunk_score", None)
                        doc_meta = meta_map.get(item["doc_id"])
                        if doc_meta:
                            item["quality_tier"] = doc_meta["quality_tier"]
                            item["quality_warning"] = doc_meta["quality_warning"]
                            item["doc_summary"] = doc_meta["summary"]
                            item["is_active"] = bool(doc_meta["is_active"])
                            item["superseded_by"] = doc_meta["superseded_by"]
                            item["analysis_status"] = doc_meta["analysis_status"] or "raw"
                            item["privacy_level"] = "standard"
                            item["doc_date"] = doc_meta["doc_date"] or ""
                            item["doc_type"] = doc_meta["doc_type"] or "document"
                            item["sender"] = doc_meta["sender"] or ""
                            item["recipient"] = doc_meta["recipient"] or ""
                            item["subject"] = doc_meta["subject"] or ""
                            item["prompt_injection_risk"] = str(doc_meta["prompt_injection_risk"] or "")
                        else:
                            item.setdefault("prompt_injection_risk", "")
                        item["folder_context"] = folder_ctx_map.get(str(item.get("topic") or ""), "")
                        item.setdefault("section_id", "")
                        item.setdefault("section_path", "")
                        if not isinstance(item.get("bbox"), list):
                            item["bbox"] = []
                        if not item.get("parent_text"):
                            item["parent_text"] = page_txt_map.get((item["doc_id"], item["page_num"]), item["snippet"])
                        if not item.get("header"):
                            item["header"] = f"[Файл: {item['filename']} | Тема: {item['topic']} | Дата: {item.get('doc_date', '')}]"
            if trace is not None:
                trace.set_count("hydrated", len(ranked))

        if reranker is not None and ranked:
            with _stage("rerank"):
                ranked, was_reranked = reranker.rerank(query, ranked, top_k=len(ranked))
                if not was_reranked:
                    for item in ranked:
                        item.setdefault("reranked", False)
                        item.setdefault("rerank_score", None)
                elif min_rerank_score is not None:
                    floor_rr = float(min_rerank_score)
                    ranked = [
                        item
                        for item in ranked
                        if item.get("rerank_score") is not None and float(item["rerank_score"]) >= floor_rr
                    ]
                ranked = self._select_diverse_hits(ranked, limit, reranked=was_reranked)
            if trace is not None:
                trace.set_count("rerank", len(ranked))
        else:
            ranked = self._select_diverse_hits(ranked, limit, reranked=False)
            for item in ranked:
                item.setdefault("reranked", False)
                item.setdefault("rerank_score", None)
        return ranked

    @staticmethod
    def _select_diverse_hits(
        items: list[dict[str, Any]],
        limit: int,
        *,
        reranked: bool,
    ) -> list[dict[str, Any]]:
        """Apply score-aware per-document diversity while preserving rank #1 and competitive relevance."""
        if limit <= 0:
            return []
        if len(items) <= limit:
            return list(items)

        def _item_score(it: dict[str, Any]) -> float:
            if reranked and it.get("rerank_score") is not None:
                return float(it["rerank_score"])
            return float(it.get("score") or 0.0)

        top_score = _item_score(items[0])
        floor = max(-2.5, top_score - 5.5) if reranked else top_score * 0.40
        max_per_doc = 2 if 6 <= limit <= 12 else (3 if limit > 12 else limit)

        tier1: list[dict[str, Any]] = []
        tier2: list[dict[str, Any]] = []
        tier3: list[dict[str, Any]] = []
        counts: dict[str, int] = {}
        for it in items:
            s = _item_score(it)
            if s >= floor:
                did = str(it.get("doc_id") or "")
                if counts.get(did, 0) < max_per_doc:
                    tier1.append(it)
                    counts[did] = counts.get(did, 0) + 1
                else:
                    tier2.append(it)
            else:
                tier3.append(it)
        return (tier1 + tier2 + tier3)[:limit]

    # ------------------------------------------------------------------
    # Document listings, passport, analysis updates & recheck
    # ------------------------------------------------------------------

    def list_topics(self, allow_local_only: bool = True, include_trashed: bool = False) -> list[dict[str, Any]]:
        _ = allow_local_only
        trash_where = "" if include_trashed else "WHERE COALESCE(deleted_at, '') = ''"
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT topic, COUNT(*) AS doc_count, COALESCE(SUM(page_count), 0) AS total_pages
                FROM documents
                {trash_where}
                GROUP BY topic
                ORDER BY doc_count DESC, topic ASC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def _build_docs_where(
        self,
        *,
        topic: str | None = None,
        include_subfolders: bool = True,
        analysis_status: str | None = None,
        needs_review_only: bool = False,
        query: str | None = None,
        cursor: str | None = None,
        include_trashed: bool = False,
        trashed_only: bool = False,
    ) -> tuple[str, list[Any]]:
        clauses: list[str] = ["1=1"]
        params: list[Any] = []
        if trashed_only:
            clauses.append("COALESCE(deleted_at, '') != ''")
        elif not include_trashed:
            clauses.append("COALESCE(deleted_at, '') = ''")
        if topic:
            norm_t, _, _ = normalize_folder_path(topic)
            if include_subfolders:
                clauses.append("(topic = ? OR topic LIKE ?)")
                params.extend([norm_t, f"{norm_t}/%"])
            else:
                clauses.append("topic = ?")
                params.append(norm_t)
        if analysis_status in {"raw", "verified_agent", "needs_recheck"}:
            clauses.append("analysis_status = ?")
            params.append(analysis_status)
        if needs_review_only:
            clauses.append(
                "(analysis_status IN ('raw', 'needs_recheck') OR quality_tier IN ('raw:no_llm', 'draft:local_llm') OR status = 'truncated' OR recheck_requested = 1)"
            )
        if query and query.strip():
            qpat = f"%{query.strip().casefold()}%"
            clauses.append("(u_lower(filename) LIKE ? OR u_lower(original_filename) LIKE ? OR u_lower(summary) LIKE ? OR u_lower(topic) LIKE ?)")
            params.extend([qpat, qpat, qpat, qpat])
        if cursor and "|" in cursor:
            c_upd, c_id = cursor.split("|", 1)
            clauses.append("(updated_at < ? OR (updated_at = ? AND doc_id < ?))")
            params.extend([c_upd, c_upd, c_id])
        return " AND ".join(clauses), params

    def count_documents(
        self,
        *,
        topic: str | None = None,
        include_subfolders: bool = True,
        analysis_status: str | None = None,
        needs_review_only: bool = False,
        query: str | None = None,
        include_trashed: bool = False,
        trashed_only: bool = False,
    ) -> int:
        where_sql, params = self._build_docs_where(
            topic=topic,
            include_subfolders=include_subfolders,
            analysis_status=analysis_status,
            needs_review_only=needs_review_only,
            query=query,
            include_trashed=include_trashed,
            trashed_only=trashed_only,
        )
        with self._connect() as conn:
            row = conn.execute(f"SELECT COUNT(*) AS c FROM documents WHERE {where_sql}", params).fetchone()
            return int(row["c"]) if row else 0

    def list_documents(
        self,
        topic: str | None = None,
        limit: int = 100,
        allow_local_only: bool = True,
        privacy_level: str | None = None,
        include_subfolders: bool = True,
        analysis_status: str | None = None,
        needs_review_only: bool = False,
        query: str | None = None,
        offset: int = 0,
        cursor: str | None = None,
        include_trashed: bool = False,
        trashed_only: bool = False,
    ) -> list[dict[str, Any]]:
        _ = (allow_local_only, privacy_level)
        where_sql, params = self._build_docs_where(
            topic=topic,
            include_subfolders=include_subfolders,
            analysis_status=analysis_status,
            needs_review_only=needs_review_only,
            query=query,
            cursor=cursor,
            include_trashed=include_trashed,
            trashed_only=trashed_only,
        )
        sql = f"""
            SELECT doc_id, filename, original_filename, original_path, doc_date, doc_date_source,
                   doc_type, sender, recipient, subject,
                   topic, summary, page_count, quality_tier, quality_warning,
                   llm_profile, status, parent_doc_id, superseded_by, is_active,
                   'standard' AS privacy_level,
                   analysis_status, analysis_updated_at, locked_fields_json,
                   recheck_requested, recheck_reason,
                   COALESCE(deleted_at, '') AS deleted_at,
                   COALESCE(prompt_injection_risk, '') AS prompt_injection_risk,
                   COALESCE(extraction_profile, '') AS extraction_profile,
                   COALESCE(searchable_pdf_applied, 0) AS searchable_pdf_applied,
                   COALESCE(display_title, '') AS display_title,
                   COALESCE(is_standalone, 0) AS is_standalone,
                   archive_path, created_at, updated_at,
                   (SELECT COUNT(*) FROM pages p WHERE p.doc_id = documents.doc_id AND p.needs_vlm_ocr = 1) AS needs_vlm_pages_count
            FROM documents
            WHERE {where_sql}
            ORDER BY updated_at DESC, doc_id DESC
            LIMIT ? OFFSET ?
        """
        params.extend([max(1, int(limit)), max(0, int(offset))])
        with self._connect() as conn:
            rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
            for r in rows:
                try:
                    r["locked_fields"] = json.loads(r.pop("locked_fields_json", "[]") or "[]")
                except Exception:
                    r["locked_fields"] = []
                r["recheck_requested"] = bool(r.get("recheck_requested"))
                r["searchable_pdf_applied"] = bool(r.get("searchable_pdf_applied"))
                r["display_title"] = str(r.get("display_title") or "")
                r["is_standalone"] = bool(int(r.get("is_standalone") or 0))
            return rows

    def list_needs_review(
        self,
        limit: int = 50,
        allow_local_only: bool = True,
        *,
        topic: str | None = None,
        include_subfolders: bool = True,
        include_recheck: bool = True,
        cursor: str | None = None,
        include_trashed: bool = False,
    ) -> list[dict[str, Any]]:
        _ = allow_local_only
        clauses = ["(analysis_status = 'raw' OR quality_tier IN ('raw:no_llm', 'draft:local_llm') OR status = 'truncated'"]
        if include_recheck:
            clauses[0] += " OR analysis_status = 'needs_recheck' OR recheck_requested = 1)"
        else:
            clauses[0] += ")"
        if not include_trashed:
            clauses.append("COALESCE(deleted_at, '') = ''")
        params: list[Any] = []
        if topic:
            norm_t, _, _ = normalize_folder_path(topic)
            if include_subfolders:
                clauses.append("(topic = ? OR topic LIKE ?)")
                params.extend([norm_t, f"{norm_t}/%"])
            else:
                clauses.append("topic = ?")
                params.append(norm_t)
        if cursor and "|" in cursor:
            c_upd, c_id = cursor.split("|", 1)
            clauses.append("(updated_at < ? OR (updated_at = ? AND doc_id < ?))")
            params.extend([c_upd, c_upd, c_id])
        where_sql = " AND ".join(clauses)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT doc_id, filename, original_filename, doc_date, topic, summary, page_count, status,
                       quality_tier, quality_warning, analysis_status, recheck_requested, recheck_reason,
                       is_active, updated_at
                FROM documents
                WHERE {where_sql}
                ORDER BY recheck_requested DESC, updated_at DESC, doc_id DESC
                LIMIT ?
                """,
                [*params, max(1, int(limit))],
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["recheck_requested"] = bool(d.get("recheck_requested"))
                out.append(d)
            return out

    def get_document_passport(
        self,
        doc_id: str,
        allow_local_only: bool = True,
        *,
        include_proposed: bool = False,
    ) -> dict[str, Any] | None:
        _ = allow_local_only
        with self._connect() as conn:
            doc = conn.execute("SELECT * FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
            if not doc:
                return None
            result = dict(doc)
            result["privacy_level"] = "standard"
            result.pop("centroid_blob", None)
            result["outline"] = json.loads(result.pop("outline_json", "[]") or "[]")
            result["sections"] = _parse_json_list(result.pop("sections_json", "[]"))
            result["exhibits"] = _parse_json_list(result.pop("exhibits_json", "[]"))
            result["prompt_injection_risk"] = str(result.get("prompt_injection_risk") or "")
            result["extraction_profile"] = str(result.get("extraction_profile") or "")
            result["searchable_pdf_applied"] = bool(result.get("searchable_pdf_applied"))
            result["display_title"] = str(result.get("display_title") or "")
            result["is_standalone"] = bool(int(result.get("is_standalone") or 0))
            result["deleted_at"] = str(result.get("deleted_at") or "")
            try:
                result["locked_fields"] = json.loads(result.pop("locked_fields_json", "[]") or "[]")
            except Exception:
                result["locked_fields"] = []
            result["recheck_requested"] = bool(result.get("recheck_requested"))
            result["analysis_status"] = result.get("analysis_status") or "raw"

            ents = conn.execute(
                "SELECT entity_type, value, normalized_value, page_num FROM entities WHERE doc_id = ? ORDER BY entity_type, page_num",
                (doc_id,),
            ).fetchall()
            result["entities"] = [dict(e) for e in ents]

            tags = conn.execute(
                """
                SELECT t.id, t.page_num, t.table_idx, t.row_idx, t.tag_type, COALESCE(td.label, t.tag_type) AS label,
                       t.value, t.normalized_value, t.status, t.confidence, t.source, t.verified_by, t.note, t.updated_at
                FROM document_tags t
                LEFT JOIN tag_definitions td ON td.tag_type = t.tag_type
                WHERE t.doc_id = ?
                ORDER BY t.status = 'needs_review' DESC, t.table_idx ASC, t.tag_type ASC, t.page_num ASC
                """,
                (doc_id,),
            ).fetchall()
            result["tags"] = [dict(t) for t in tags]
            result["tags_needs_review_count"] = sum(
                1 for t in result["tags"] if t["status"] in {"auto", "proposed", "needs_review"}
            )
            tbl_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM tables_data WHERE doc_id = ?", (doc_id,)).fetchone()
            result["table_count"] = int(tbl_cnt["cnt"]) if tbl_cnt else 0
            vlm_rows = conn.execute(
                "SELECT page_num FROM pages WHERE doc_id = ? AND needs_vlm_ocr = 1 ORDER BY page_num ASC",
                (doc_id,),
            ).fetchall()
            result["needs_vlm_pages"] = [int(r["page_num"]) for r in vlm_rows]
            result["needs_vlm_pages_count"] = len(result["needs_vlm_pages"])

            rel_status_sql = "AND COALESCE(r.status, 'auto') != 'rejected'" if include_proposed else "AND COALESCE(r.status, 'auto') IN ('verified', 'auto')"
            rels = conn.execute(
                f"""
                SELECT r.id AS relation_id, r.target_doc_id, d.filename AS target_filename, d.topic AS target_topic,
                       r.relation_type, r.shared_value, r.confidence,
                       COALESCE(r.status, 'auto') AS status, COALESCE(r.source, 'system') AS source,
                       COALESCE(r.verified_by, '') AS verified_by, COALESCE(r.evidence_note, '') AS evidence_note
                FROM relations r
                JOIN documents d ON d.doc_id = r.target_doc_id
                WHERE r.source_doc_id = ? AND COALESCE(d.deleted_at, '') = '' {rel_status_sql}
                ORDER BY COALESCE(r.status, 'auto') = 'verified' DESC, r.relation_type, d.filename
                """,
                (doc_id,),
            ).fetchall()
            result["related_documents"] = [dict(r) for r in rels]

            prop_cnt_row = conn.execute(
                """
                SELECT COUNT(*) AS c
                FROM relations r
                JOIN documents d ON d.doc_id = r.target_doc_id
                WHERE r.source_doc_id = ? AND r.status = 'proposed' AND COALESCE(d.deleted_at, '') = ''
                """,
                (doc_id,),
            ).fetchone()
            result["proposed_relations_count"] = int(prop_cnt_row["c"]) if prop_cnt_row else 0

            chunk_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM chunks WHERE doc_id = ?", (doc_id,)).fetchone()
            chunks_count = int(chunk_cnt["cnt"]) if chunk_cnt else 0
            todos_rows = conn.execute("SELECT * FROM todo_items WHERE doc_id = ? ORDER BY done ASC, updated_at DESC", (doc_id,)).fetchall()
            nb_rows = conn.execute("SELECT * FROM notebooks WHERE doc_id = ? ORDER BY pinned DESC, updated_at DESC", (doc_id,)).fetchall()
            result["todos"] = [dict(t) for t in todos_rows]
            result["notebooks"] = [dict(n) for n in nb_rows]
            result["analysis_stages"] = {
                "parsed": int(result.get("page_count") or 0) > 0,
                "indexed_chunks": chunks_count,
                "tables_extracted": result["table_count"],
                "entities_extracted": len(result["entities"]),
                "tags_extracted": len(result["tags"]),
                "tags_verified": sum(1 for t in result["tags"] if t.get("status") == "verified"),
                "relations_linked": len(result["related_documents"]),
                "agent_reviewed": result["analysis_status"] == "verified_agent",
            }
            return result

    def read_pages(
        self,
        doc_id: str,
        start_page: int = 1,
        end_page: int = 10,
        allow_local_only: bool = True,
    ) -> list[dict[str, Any]]:
        _ = allow_local_only
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT page_num, text, blocks_json, needs_vlm_ocr, screenshot_path
                FROM pages
                WHERE doc_id = ? AND page_num BETWEEN ? AND ?
                ORDER BY page_num ASC
                """,
                (doc_id, start_page, end_page),
            ).fetchall()
            return [
                {
                    "page_num": r["page_num"],
                    "text": r["text"],
                    "blocks": json.loads(r["blocks_json"] or "[]"),
                    "needs_vlm_ocr": bool(r["needs_vlm_ocr"]),
                    "screenshot_path": r["screenshot_path"],
                }
                for r in rows
            ]

    def get_tables(self, doc_id: str, allow_local_only: bool = True) -> list[dict[str, Any]]:
        _ = allow_local_only
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, page_num, table_idx, markdown, csv_text, row_count, col_count
                FROM tables_data WHERE doc_id = ? ORDER BY page_num ASC, table_idx ASC
                """,
                (doc_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_related_documents(
        self,
        doc_id: str,
        allow_local_only: bool = True,
        *,
        include_proposed: bool = False,
    ) -> list[dict[str, Any]]:
        _ = allow_local_only
        status_sql = "COALESCE(r.status, 'auto') != 'rejected'" if include_proposed else "COALESCE(r.status, 'auto') IN ('verified', 'auto')"
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT r.id AS relation_id, r.target_doc_id AS doc_id, d.filename, d.topic, d.summary,
                       d.is_active, d.superseded_by, r.relation_type, r.shared_value, r.confidence,
                       COALESCE(r.status, 'auto') AS status, COALESCE(r.source, 'system') AS source,
                       COALESCE(r.verified_by, '') AS verified_by, COALESCE(r.evidence_note, '') AS evidence_note
                FROM relations r
                JOIN documents d ON d.doc_id = r.target_doc_id
                WHERE r.source_doc_id = ? AND COALESCE(d.deleted_at, '') = '' AND {status_sql}
                ORDER BY COALESCE(r.status, 'auto') = 'verified' DESC, r.relation_type, d.filename
                """,
                (doc_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def update_document_analysis(
        self,
        *,
        doc_id: str,
        topic: str | None = None,
        summary: str | None = None,
        outline: list[dict[str, Any]] | None = None,
        quality_tier: str = "high:external_agent",
        quality_warning: str = "",
        actor: str = "external_agent",
        new_archive_path: str | None = None,
        new_filename: str | None = None,
        doc_date: str | None = None,
        display_title: str | None = None,
        force_overwrite_locked: bool = False,
        locked_fields: list[str] | None = None,
        unlock_fields: list[str] | None = None,
        replace_locked_fields: bool = False,
        analysis_status: str | None = None,
    ) -> bool:
        now = _utc_now()
        with self._connect() as conn:
            doc = conn.execute("SELECT * FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
            if not doc:
                return False

            try:
                cur_locked = list(json.loads(doc["locked_fields_json"] or "[]") or [])
            except Exception:
                cur_locked = []
            locked_set = set(cur_locked)
            is_agent = actor not in {"web_ui_user", "user", "system", "maintenance"}

            def _apply(field_name: str, new_val: Any, old_val: Any) -> Any:
                if new_val is None:
                    return old_val
                if is_agent and not force_overwrite_locked and field_name in locked_set:
                    return old_val
                return new_val

            cand_topic = _apply("topic", topic, doc["topic"])
            final_topic, _, _ = normalize_folder_path(cand_topic or doc["topic"] or "Без_темы")
            self._ensure_folder_in_conn(conn, final_topic, created_by=actor, now=now)

            final_summary = _apply("summary", summary, doc["summary"])
            final_outline = (
                json.dumps(outline, ensure_ascii=False)
                if (outline is not None and not (is_agent and not force_overwrite_locked and "outline" in locked_set))
                else doc["outline_json"]
            )
            final_archive = _portable_rel_str(new_archive_path) if new_archive_path is not None else doc["archive_path"]
            final_filename = _nfc(_apply("filename", new_filename, doc["filename"]))
            final_doc_date = _apply("doc_date", doc_date, doc["doc_date"] if "doc_date" in doc.keys() else "")
            final_display_title = _apply(
                "display_title",
                display_title,
                doc["display_title"] if "display_title" in doc.keys() else "",
            )
            final_date_src = "manual" if (doc_date is not None and not is_agent) else (doc["doc_date_source"] or "extracted")

            if replace_locked_fields:
                locked_set = {str(f) for f in (locked_fields or []) if f}
            else:
                if locked_fields is not None:
                    locked_set.update(str(f) for f in locked_fields if f)
                if unlock_fields:
                    locked_set.difference_update(str(f) for f in unlock_fields if f)

            cur_a_status = str(doc["analysis_status"] or "raw")
            cur_qt = str(doc["quality_tier"] or "raw:no_llm")
            if analysis_status in {"raw", "verified_agent", "needs_recheck"}:
                final_a_status = analysis_status
                final_qt = quality_tier
                final_recheck = 1 if analysis_status == "needs_recheck" else 0
                final_recheck_reason = doc["recheck_reason"] if analysis_status == "needs_recheck" else ""
                final_a_at = now if analysis_status == "verified_agent" else (doc["analysis_updated_at"] or "")
            elif is_agent:
                final_a_status = "verified_agent" if str(quality_tier).startswith("high:") else cur_a_status
                final_qt = quality_tier
                final_recheck = 0
                final_recheck_reason = ""
                final_a_at = now
            else:
                # UI manual edits keep agent review state intact instead of faking high:user
                final_a_status = cur_a_status
                final_qt = cur_qt
                final_recheck = int(doc["recheck_requested"] or 0)
                final_recheck_reason = doc["recheck_reason"] or ""
                final_a_at = doc["analysis_updated_at"] or ""

            prev_topic = str(doc["topic"] or "")
            prev_filename = str(doc["filename"] or "")
            prev_doc_date = str((doc["doc_date"] if "doc_date" in doc.keys() else "") or "")
            prev_summary = str(doc["summary"] or "")
            prev_a_status = cur_a_status

            conn.execute(
                """
                UPDATE documents
                SET topic = ?, summary = ?, outline_json = ?, archive_path = ?,
                    filename = ?, doc_date = ?, doc_date_source = ?,
                    display_title = ?,
                    quality_tier = ?, quality_warning = ?,
                    analysis_status = ?, analysis_updated_at = ?,
                    locked_fields_json = ?, recheck_requested = ?, recheck_reason = ?,
                    updated_at = ?
                WHERE doc_id = ?
                """,
                (
                    final_topic,
                    final_summary,
                    final_outline,
                    final_archive,
                    final_filename,
                    final_doc_date,
                    final_date_src,
                    final_display_title,
                    final_qt,
                    quality_warning,
                    final_a_status,
                    final_a_at,
                    json.dumps(sorted(locked_set), ensure_ascii=False),
                    final_recheck,
                    final_recheck_reason,
                    now,
                    doc_id,
                ),
            )
            conn.execute("UPDATE pages_fts SET topic = ?, filename = ? WHERE doc_id = ?", (final_topic, final_filename, doc_id))
            if self.trigram_enabled:
                conn.execute("UPDATE pages_fts_trigram SET topic = ?, filename = ? WHERE doc_id = ?", (final_topic, final_filename, doc_id))
            conn.commit()
        changed_fields: list[str] = []
        if prev_topic != str(final_topic or ""):
            changed_fields.append("topic")
        if prev_filename != str(final_filename or ""):
            changed_fields.append("filename")
        if prev_doc_date != str(final_doc_date or ""):
            changed_fields.append("doc_date")
        if prev_summary.strip() != str(final_summary or "").strip():
            changed_fields.append("summary")
        if prev_a_status != str(final_a_status or ""):
            changed_fields.append("analysis_status")
        self.log_history(
            event_type="analysis_updated",
            doc_id=doc_id,
            actor=actor,
            details={
                "topic": final_topic,
                "prev_topic": prev_topic,
                "filename": final_filename,
                "prev_filename": prev_filename,
                "doc_date": final_doc_date,
                "prev_doc_date": prev_doc_date,
                "summary": str(final_summary or "")[:600],
                "prev_summary": prev_summary[:600],
                "quality_tier": final_qt,
                "analysis_status": final_a_status,
                "prev_analysis_status": prev_a_status,
                "changed_fields": changed_fields,
            },
        )
        return True

    def get_latest_ai_diff(self, doc_id: str) -> dict[str, Any] | None:
        """Return latest before->after AI analysis diff recorded for a document, or None."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT actor, details_json, created_at
                FROM history_log
                WHERE doc_id = ? AND event_type = 'analysis_updated'
                ORDER BY id DESC
                LIMIT 10
                """,
                (doc_id,),
            ).fetchall()
        non_agent = {"web_ui_user", "user", "system", "maintenance"}
        chosen: Any = None
        fallback: Any = None
        for r in rows:
            try:
                details = json.loads(str(r["details_json"] or "{}"))
            except Exception:
                details = {}
            if not isinstance(details, dict):
                continue
            actor = str(r["actor"] or "")
            if actor not in non_agent:
                chosen = (r, details)
                break
            if fallback is None and "changed_fields" in details:
                fallback = (r, details)
        target = chosen or fallback
        if target is None:
            return None
        row, det = target
        return {
            "checked_at": str(row["created_at"] or ""),
            "actor": str(row["actor"] or ""),
            "changed_fields": list(det.get("changed_fields") or []),
            "prev_topic": str(det.get("prev_topic") or ""),
            "topic": str(det.get("topic") or ""),
            "prev_filename": str(det.get("prev_filename") or ""),
            "filename": str(det.get("filename") or ""),
            "prev_doc_date": str(det.get("prev_doc_date") or ""),
            "doc_date": str(det.get("doc_date") or ""),
            "prev_summary": str(det.get("prev_summary") or ""),
            "summary": str(det.get("summary") or ""),
            "prev_analysis_status": str(det.get("prev_analysis_status") or ""),
            "analysis_status": str(det.get("analysis_status") or ""),
        }

    def set_document_standalone(self, doc_id: str, is_standalone: bool, *, actor: str = "web_ui_user") -> bool:
        """Mark/unmark a document as an intentionally standalone keeper excluded from orphan warnings."""
        now = _utc_now()
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE documents SET is_standalone = ?, updated_at = ? WHERE doc_id = ?",
                (1 if is_standalone else 0, now, doc_id),
            )
            conn.commit()
            ok = cur.rowcount > 0
        if ok:
            self.log_history(
                event_type="standalone_updated",
                doc_id=doc_id,
                actor=actor,
                details={"is_standalone": bool(is_standalone)},
            )
        return ok

    def update_document_display_title(self, doc_id: str, display_title: str, *, actor: str = "web_ui_user") -> bool:
        """Update human-friendly display_title and lock it when edited by the user."""
        now = _utc_now()
        with self._connect() as conn:
            row = conn.execute("SELECT locked_fields_json FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
            if not row:
                return False
            try:
                locked = set(json.loads(row["locked_fields_json"] or "[]") or [])
            except Exception:
                locked = set()
            if actor in {"web_ui_user", "user"}:
                locked.add("display_title")
            conn.execute(
                "UPDATE documents SET display_title = ?, locked_fields_json = ?, updated_at = ? WHERE doc_id = ?",
                (str(display_title or "").strip()[:120], json.dumps(sorted(locked), ensure_ascii=False), now, doc_id),
            )
            conn.commit()
        return True

    def request_recheck(
        self,
        doc_id: str | None = None,
        *,
        topic: str | None = None,
        include_subfolders: bool = True,
        all_docs: bool = False,
        reason: str = "",
        actor: str = "user",
    ) -> dict[str, Any]:
        now = _utc_now()
        clean_reason = (reason or "Запрошена перепроверка").strip()
        with self._connect() as conn:
            if doc_id:
                cur = conn.execute(
                    """
                    UPDATE documents
                    SET analysis_status = 'needs_recheck', recheck_requested = 1, recheck_reason = ?, updated_at = ?
                    WHERE doc_id = ?
                    """,
                    (clean_reason, now, doc_id),
                )
            elif topic:
                norm_t, _, _ = normalize_folder_path(topic)
                if include_subfolders:
                    cur = conn.execute(
                        """
                        UPDATE documents
                        SET analysis_status = 'needs_recheck', recheck_requested = 1, recheck_reason = ?, updated_at = ?
                        WHERE topic = ? OR topic LIKE ?
                        """,
                        (clean_reason, now, norm_t, f"{norm_t}/%"),
                    )
                else:
                    cur = conn.execute(
                        """
                        UPDATE documents
                        SET analysis_status = 'needs_recheck', recheck_requested = 1, recheck_reason = ?, updated_at = ?
                        WHERE topic = ?
                        """,
                        (clean_reason, now, norm_t),
                    )
            elif all_docs:
                cur = conn.execute(
                    """
                    UPDATE documents
                    SET analysis_status = 'needs_recheck', recheck_requested = 1, recheck_reason = ?, updated_at = ?
                    """,
                    (clean_reason, now),
                )
            else:
                return {"ok": False, "error": "Укажите doc_id, topic или all_docs=True"}
            count = int(cur.rowcount or 0)
            conn.commit()
        self.log_history(
            event_type="recheck_requested",
            doc_id=doc_id or "",
            actor=actor,
            details={"topic": topic or "", "all_docs": all_docs, "flagged": count, "reason": clean_reason},
        )
        return {"ok": True, "flagged_count": count, "reason": clean_reason}

    def mark_superseded(
        self,
        old_doc_id: str,
        new_doc_id: str,
        actor: str = "external_agent",
        evidence_note: str = "",
    ) -> bool:
        now = _utc_now()
        clean_note = str(evidence_note or "").strip()
        with self._connect() as conn:
            if not conn.execute("SELECT 1 FROM documents WHERE doc_id = ?", (old_doc_id,)).fetchone():
                return False
            if not conn.execute("SELECT 1 FROM documents WHERE doc_id = ?", (new_doc_id,)).fetchone():
                return False
            conn.execute(
                "UPDATE documents SET superseded_by = ?, is_active = 0, updated_at = ? WHERE doc_id = ?",
                (new_doc_id, now, old_doc_id),
            )
            self._insert_relation_conn(
                conn,
                source_doc_id=new_doc_id,
                target_doc_id=old_doc_id,
                relation_type="supersedes",
                shared_value=old_doc_id[:12],
                confidence=1.0,
                status="verified" if actor in {"external_agent", "user", "web_ui_user"} else "auto",
                source=actor,
                verified_by=actor,
                evidence_note=clean_note,
                now=now,
            )
            conn.commit()
        details: dict[str, Any] = {"superseded_by": new_doc_id}
        if clean_note:
            details["evidence_note"] = clean_note
        self.log_history(
            event_type="document_superseded",
            doc_id=old_doc_id,
            actor=actor,
            details=details,
        )
        return True

    def clear_superseded(
        self,
        doc_id: str,
        actor: str = "web_ui_user",
    ) -> bool:
        """Restore a superseded document back to active status and remove its supersedes link."""
        now = _utc_now()
        with self._connect() as conn:
            row = conn.execute("SELECT superseded_by FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
            if not row:
                return False
            prev_sup = str(row["superseded_by"] or "")
            conn.execute(
                "UPDATE documents SET superseded_by = '', is_active = 1, updated_at = ? WHERE doc_id = ?",
                (now, doc_id),
            )
            conn.execute(
                "DELETE FROM relations WHERE target_doc_id = ? AND relation_type = 'supersedes'",
                (doc_id,),
            )
            conn.commit()
        self.log_history(
            event_type="document_unsuperseded",
            doc_id=doc_id,
            actor=actor,
            details={"previous_superseded_by": prev_sup},
        )
        return True

    def list_needs_vlm_pages(self, limit: int = 50, allow_local_only: bool = True) -> list[dict[str, Any]]:
        _ = allow_local_only
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT p.doc_id, d.filename, d.topic, p.page_num, p.screenshot_path, length(trim(p.text)) AS char_count
                FROM pages p JOIN documents d ON d.doc_id = p.doc_id
                WHERE p.needs_vlm_ocr = 1 AND COALESCE(d.deleted_at, '') = ''
                ORDER BY d.updated_at DESC, p.page_num ASC LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_page_screenshot(self, doc_id: str, page_num: int, allow_local_only: bool = True) -> str | None:
        _ = allow_local_only
        with self._connect() as conn:
            row = conn.execute(
                "SELECT screenshot_path FROM pages WHERE doc_id = ? AND page_num = ?",
                (doc_id, page_num),
            ).fetchone()
            return str(row["screenshot_path"]) if row and row["screenshot_path"] else None

    # ------------------------------------------------------------------
    # Backups & recovery (plaintext + encrypted AES-256-GCM)
    # ------------------------------------------------------------------

    def checkpoint_and_backup(
        self,
        backups_dir: Path,
        keep_count: int = 3,
        encrypt_passphrase: str = "",
        *,
        prefix: str = "harness",
    ) -> Path:
        from .crypto_vault import _open_memory_sqlite

        clean_prefix = re.sub(r"[^A-Za-z0-9_-]", "_", (prefix or "harness").strip()) or "harness"
        backups_dir.mkdir(parents=True, exist_ok=True)
        sess = self._session()
        if sess is not None:
            sess.seal(backups_dir=None, force=True)

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_path = backups_dir / f"{clean_prefix}_{stamp}.db"
        suffix = 1
        while backup_path.exists() or backup_path.with_name(backup_path.name + ".enc").exists():
            backup_path = backups_dir / f"{clean_prefix}_{stamp}_{suffix}.db"
            suffix += 1

        with self._connect() as src:
            raw_src = getattr(src, "_conn", src)
            if sess is not None:
                raw_bytes = raw_src.serialize()
            else:
                try:
                    raw_src.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                except sqlite3.OperationalError:
                    raw_src.execute("PRAGMA wal_checkpoint(PASSIVE);")
                mem_conn = sqlite3.connect(":memory:")
                try:
                    raw_src.backup(mem_conn)
                    raw_bytes = mem_conn.serialize()
                finally:
                    mem_conn.close()

        if sess is None:
            self._close_thread_local_conn()

        use_key = encrypt_passphrase or (sess.passphrase if sess is not None else "")
        if use_key:
            enc_path = backup_path.with_name(backup_path.name + ".enc")
            enc_blob = encrypt_bytes(raw_bytes, use_key, kind="sqlite_backup")
            _atomic_write_bytes_safe(enc_path, enc_blob)
            try:
                chk_raw = _decrypt_with_fallback(
                    enc_path.read_bytes(),
                    use_key,
                    kind="sqlite_backup",
                    fallback_kinds=("sqlite_db",),
                )
                chk_conn = _open_memory_sqlite(chk_raw)
                try:
                    qc = str(chk_conn.execute("PRAGMA quick_check;").fetchone()[0])
                    if qc != "ok":
                        raise RuntimeError(f"Backup verification PRAGMA quick_check failed: {qc}")
                finally:
                    chk_conn.close()
            except Exception:
                enc_path.unlink(missing_ok=True)
                raise

            for old_plain in backups_dir.glob(f"{clean_prefix}_*.db"):
                old_plain.unlink(missing_ok=True)
            backups = sorted(
                backups_dir.glob(f"{clean_prefix}_*.db.enc"),
                key=lambda p: (p.stat().st_mtime_ns, p.name),
                reverse=True,
            )
            for old in backups[max(1, keep_count) :]:
                old.unlink(missing_ok=True)
            return enc_path

        _atomic_write_bytes_safe(backup_path, raw_bytes)
        try:
            chk_conn = _open_memory_sqlite(backup_path.read_bytes())
            try:
                qc = str(chk_conn.execute("PRAGMA quick_check;").fetchone()[0])
                if qc != "ok":
                    raise RuntimeError(f"Backup verification PRAGMA quick_check failed: {qc}")
            finally:
                chk_conn.close()
        except Exception:
            backup_path.unlink(missing_ok=True)
            raise

        backups = sorted(
            backups_dir.glob(f"{clean_prefix}_*.db"),
            key=lambda p: (p.stat().st_mtime_ns, p.name),
            reverse=True,
        )
        for old in backups[max(1, keep_count) :]:
            old.unlink(missing_ok=True)
        return backup_path

    def list_backups(self, backups_dir: Path) -> list[dict[str, Any]]:
        if not backups_dir.is_dir():
            return []
        files = sorted(
            [
                p
                for p in backups_dir.iterdir()
                if p.is_file()
                and (
                    p.name.endswith(".db")
                    or p.name.endswith(".db.enc")
                    or (p.name.endswith(".zip") and p.name.startswith(("full_backup_", "pre_reset_")))
                )
            ],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        out = []
        for f in files:
            st = f.stat()
            is_bundle = f.name.endswith(".zip")
            is_encrypted = f.name.endswith(".enc")
            if is_bundle:
                try:
                    with zipfile.ZipFile(f, "r") as zf:
                        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
                        is_encrypted = bool(manifest.get("encrypted_db", False))
                except Exception:
                    is_encrypted = False
            out.append(
                {
                    "name": f.name,
                    "path": str(f),
                    "size_bytes": st.st_size,
                    "encrypted": is_encrypted,
                    "kind": "full_bundle" if is_bundle else "db_only",
                    "modified_at": datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat(timespec="seconds"),
                }
            )
        return out

    def restore_backup(
        self,
        backup_path: Path,
        *,
        cfg: HarnessConfig,
        passphrase: str = "",
    ) -> dict[str, Any]:
        """Validate SQLite integrity of backup_path strictly in-memory and atomically restore it over active DB."""
        from .crypto_vault import _open_memory_sqlite

        backups_root = cfg.backups_dir.resolve()
        cand = Path(backup_path)
        if not cand.is_absolute():
            cand = backups_root / cand.name
        cand_res = cand.resolve()
        if not cand_res.is_relative_to(backups_root) or not cand_res.is_file():
            return {"ok": False, "error": "Файл резервной копии не найден в data/backups/."}

        is_bundle = cand_res.name.endswith(".zip")
        bundle_members: list[tuple[zipfile.ZipInfo, Path]] = []
        max_bundle_bytes = 10 * 1024 * 1024 * 1024  # 10 GiB cap
        max_bundle_entries = 50_000

        if is_bundle:
            root_map = {
                "archive": cfg.archive_dir.resolve(),
                "originals": cfg.originals_dir.resolve(),
                "parsed": cfg.parsed_dir.resolve(),
                "obsidian_vault": cfg.obsidian_export_dir.resolve(),
            }
            try:
                with zipfile.ZipFile(cand_res, "r") as zf:
                    infos = zf.infolist()
                    if len(infos) > max_bundle_entries:
                        return {"ok": False, "error": "Архив бэкапа содержит слишком много файлов."}
                    total_uncompressed = 0
                    for info in infos:
                        name = info.filename
                        if not name or "\x00" in name or "\\" in name or name.startswith("/"):
                            return {"ok": False, "error": "Недопустимый путь внутри ZIP-бэкапа."}
                        parts = PurePosixPath(name).parts
                        if any(p in ("", "..", ".") for p in parts) or (parts and ":" in parts[0]):
                            return {"ok": False, "error": "Недопустимый путь внутри ZIP-бэкапа."}
                        if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                            return {"ok": False, "error": "Символические ссылки в ZIP-бэкапе запрещены."}
                        total_uncompressed += int(info.file_size or 0)
                        if total_uncompressed > max_bundle_bytes:
                            return {"ok": False, "error": "Превышен безопасный лимит размера ZIP-бэкапа."}
                        if not info.is_dir() and len(parts) >= 2 and parts[0] in root_map:
                            target_root = root_map[parts[0]]
                            dest = (target_root.joinpath(*parts[1:])).resolve()
                            if not dest.is_relative_to(target_root):
                                return {"ok": False, "error": "Обнаружен выход за пределы каталога в ZIP-бэкапе."}
                            bundle_members.append((info, dest))

                    try:
                        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
                    except Exception:
                        return {"ok": False, "error": "В ZIP-бэкапе отсутствует или повреждён manifest.json."}
                    if not isinstance(manifest, dict) or manifest.get("format") != "docvault_full_backup_v1":
                        return {"ok": False, "error": "Неподдерживаемый формат ZIP-бэкапа."}
                    db_member = str(manifest.get("db_member") or "").strip()
                    if not db_member.startswith("db/") or db_member not in zf.namelist():
                        return {"ok": False, "error": "В ZIP-бэкапе отсутствует файл базы данных."}
                    db_blob = zf.read(db_member)
                    is_db_encrypted = db_member.endswith(".enc") or bool(manifest.get("encrypted_db"))
            except (zipfile.BadZipFile, OSError, KeyError) as exc:
                return {"ok": False, "error": f"Повреждённый ZIP-бэкап ({type(exc).__name__})."}

            if is_db_encrypted:
                key = passphrase or cfg.resolve_master_key()
                if not key:
                    return {"ok": False, "error": "Нужен мастер-ключ для расшифровки бэкапа."}
                try:
                    raw_bytes = _decrypt_with_fallback(
                        db_blob,
                        key,
                        kind="sqlite_backup",
                        fallback_kinds=("sqlite_db",),
                    )
                except Exception:
                    return {"ok": False, "error": "Не удалось расшифровать бэкап: неверный мастер-ключ или повреждённый файл."}
            else:
                raw_bytes = db_blob
        elif cand_res.name.endswith(".enc"):
            key = passphrase or cfg.resolve_master_key()
            if not key:
                return {"ok": False, "error": "Нужен мастер-ключ для расшифровки бэкапа."}
            try:
                raw_bytes = _decrypt_with_fallback(
                    cand_res.read_bytes(),
                    key,
                    kind="sqlite_backup",
                    fallback_kinds=("sqlite_db",),
                )
            except Exception:
                return {"ok": False, "error": "Не удалось расшифровать бэкап: неверный мастер-ключ или повреждённый файл."}
        else:
            raw_bytes = cand_res.read_bytes()

        if not raw_bytes.startswith(b"SQLite format 3\x00"):
            return {"ok": False, "error": "Файл не является корректной базой SQLite."}

        chk_conn: sqlite3.Connection | None = None
        try:
            chk_conn = _open_memory_sqlite(raw_bytes)
            integ = str(chk_conn.execute("PRAGMA integrity_check;").fetchone()[0])
            uv = int(chk_conn.execute("PRAGMA user_version;").fetchone()[0])
            if integ != "ok":
                return {"ok": False, "error": f"PRAGMA integrity_check failed: {integ}"}
            if uv > SCHEMA_VERSION:
                return {"ok": False, "error": f"Бэкап имеет схему v{uv} > v{SCHEMA_VERSION}."}
        except (sqlite3.Error, ValueError, OSError) as exc:
            return {"ok": False, "error": f"Повреждённый файл SQLite ({type(exc).__name__})."}
        finally:
            if chk_conn is not None:
                chk_conn.close()

        # Save emergency safety backup before overwriting live DB
        try:
            safety_key = passphrase or cfg.resolve_master_key()
            self.checkpoint_and_backup(
                cfg.backups_dir,
                keep_count=max(5, cfg.backup_keep_count),
                encrypt_passphrase=safety_key if cfg.encrypt_vault else "",
                prefix="pre_restore",
            )
        except Exception:
            pass

        restored_files = 0
        if is_bundle:
            cfg.ensure_directories()
            streamed_bytes = 0
            try:
                with zipfile.ZipFile(cand_res, "r") as zf:
                    for info, dest in bundle_members:
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        tmp_dest = dest.with_name(f".{dest.name}.{os.getpid()}.restore_part")
                        try:
                            with zf.open(info, "r") as src_fp, tmp_dest.open("wb") as dst_fp:
                                while True:
                                    chunk = src_fp.read(262144)
                                    if not chunk:
                                        break
                                    streamed_bytes += len(chunk)
                                    if streamed_bytes > max_bundle_bytes:
                                        raise ValueError("ZIP stream limit exceeded")
                                    dst_fp.write(chunk)
                            os.replace(tmp_dest, dest)
                            if dest.name.endswith(".enc") and os.name != "nt":
                                try:
                                    os.chmod(dest, 0o600)
                                except OSError:
                                    pass
                            restored_files += 1
                        except Exception:
                            tmp_dest.unlink(missing_ok=True)
                            raise
            except Exception as exc:
                return {"ok": False, "error": f"Не удалось распаковать файлы из ZIP-бэкапа ({type(exc).__name__})."}

        self._close_thread_local_conn()
        self._invalidate_schema_ready()

        sess = self._session()
        if sess is not None:
            sess.replace_from_raw_bytes(raw_bytes)
        elif cfg.encrypt_vault:
            key = passphrase or cfg.resolve_master_key()
            enc_db = cfg.db_path.with_name(cfg.db_path.name + ".enc")
            _atomic_write_bytes_safe(enc_db, encrypt_bytes(raw_bytes, key, kind="sqlite_db"))
        else:
            for suf in ("-wal", "-shm"):
                Path(str(self.db_path) + suf).unlink(missing_ok=True)
            _atomic_write_bytes_safe(self.db_path, raw_bytes)

        self._invalidate_schema_ready()
        # Run migrations if restoring an older v1/v2/v3 backup
        self._init_schema()
        out: dict[str, Any] = {
            "ok": True,
            "restored_from": cand_res.name,
            "schema_version": self.schema_version,
            "bundle_restored": is_bundle,
        }
        if is_bundle:
            out["files_restored"] = restored_files
        return out

    # ------------------------------------------------------------------
    # Memory & History
    # ------------------------------------------------------------------

    def memory_save(
        self,
        *,
        topic: str,
        fact: str,
        author_agent: str,
        doc_id: str = "",
        quality_tier: str = "high:external_agent",
        quality_warning: str = "",
        privacy_level: str = "standard",
        embedding: np.ndarray | None = None,
    ) -> int:
        _ = privacy_level
        now = _utc_now()
        blob = serialize_f32(embedding) if embedding is not None else None
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO memory_log
                (topic, doc_id, fact, author_agent, quality_tier, quality_warning, privacy_level, embedding_blob, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 'standard', ?, ?)
                """,
                (topic, doc_id, fact, author_agent, quality_tier, quality_warning, blob, now),
            )
            mem_id = int(cur.lastrowid or 0)
            conn.commit()
        self.log_history(
            event_type="memory_saved",
            doc_id=doc_id,
            actor=author_agent,
            details={"memory_id": mem_id, "topic": topic, "quality_tier": quality_tier},
        )
        return mem_id

    def memory_search(
        self,
        query: str,
        query_embedding: np.ndarray | None = None,
        topic: str | None = None,
        limit: int = 15,
        allow_local_only: bool = True,
        doc_id: str | None = None,
        privacy_level: str | None = None,
    ) -> list[dict[str, Any]]:
        _ = (allow_local_only, privacy_level)
        with self._connect() as conn:
            sql = """
                SELECT m.id, m.topic, m.doc_id, m.fact, m.author_agent, m.quality_tier, m.quality_warning,
                       m.embedding_blob, m.created_at,
                       COALESCE(d.filename, '') AS doc_filename, COALESCE(d.topic, '') AS doc_topic
                FROM memory_log m
                LEFT JOIN documents d ON d.doc_id = m.doc_id
                WHERE 1=1
            """
            params: list[Any] = []
            if topic:
                sql += " AND m.topic = ?"
                params.append(topic)
            if doc_id:
                sql += " AND m.doc_id = ?"
                params.append(doc_id)
            sql += " ORDER BY m.id DESC LIMIT 500"
            rows = conn.execute(sql, params).fetchall()

        q_lower = query.strip().lower()
        q_norm = query_embedding / (np.linalg.norm(query_embedding) + 1e-9) if query_embedding is not None else None
        scored: list[tuple[float, dict[str, Any]]] = []
        for r in rows:
            item = {
                "id": r["id"],
                "topic": r["topic"],
                "doc_id": r["doc_id"],
                "doc_filename": r["doc_filename"],
                "doc_topic": r["doc_topic"],
                "fact": r["fact"],
                "author_agent": r["author_agent"],
                "quality_tier": r["quality_tier"],
                "quality_warning": r["quality_warning"],
                "privacy_level": "standard",
                "created_at": r["created_at"],
            }
            score = 0.0
            if q_lower and q_lower in r["fact"].lower():
                score += 1.0
            if q_norm is not None and r["embedding_blob"] is not None:
                vec = deserialize_f32(r["embedding_blob"])
                score += float(np.dot(q_norm, vec / (np.linalg.norm(vec) + 1e-9)))
            elif not q_lower:
                score = 0.5
            scored.append((score, item))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [item for _s, item in scored[:limit]]

    def update_memory(
        self,
        memory_id: int,
        *,
        topic: str | None = None,
        fact: str | None = None,
        privacy_level: str | None = None,
        embedding: np.ndarray | None = None,
        actor: str = "web_ui_user",
    ) -> dict[str, Any]:
        _ = privacy_level
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM memory_log WHERE id = ?", (int(memory_id),)).fetchone()
            if not row:
                return {"ok": False, "error": f"Memory {memory_id} not found"}
            new_topic = topic.strip() if topic is not None and topic.strip() else row["topic"]
            new_fact = fact.strip() if fact is not None and fact.strip() else row["fact"]
            new_blob = serialize_f32(embedding) if embedding is not None else row["embedding_blob"]
            conn.execute(
                "UPDATE memory_log SET topic = ?, fact = ?, privacy_level = 'standard', embedding_blob = ? WHERE id = ?",
                (new_topic, new_fact, new_blob, int(memory_id)),
            )
            conn.commit()
            doc_id = row["doc_id"] or ""
            created_at = row["created_at"]
            author_agent = row["author_agent"]
            quality_tier = row["quality_tier"]
        self.log_history(
            event_type="memory_updated",
            doc_id=doc_id,
            actor=actor,
            details={"memory_id": int(memory_id), "topic": new_topic},
        )
        return {
            "ok": True,
            "memory": {
                "id": int(memory_id),
                "topic": new_topic,
                "doc_id": doc_id,
                "fact": new_fact,
                "author_agent": author_agent,
                "quality_tier": quality_tier,
                "privacy_level": "standard",
                "created_at": created_at,
            },
        }

    def delete_memory(self, memory_id: int, *, actor: str = "web_ui_user") -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT doc_id FROM memory_log WHERE id = ?", (int(memory_id),)).fetchone()
            if not row:
                return False
            cur = conn.execute("DELETE FROM memory_log WHERE id = ?", (int(memory_id),))
            conn.commit()
            deleted = cur.rowcount > 0
        if deleted:
            self.log_history(
                event_type="memory_deleted",
                doc_id=row["doc_id"] or "",
                actor=actor,
                details={"memory_id": int(memory_id)},
            )
        return deleted

    def log_history(
        self,
        *,
        event_type: str,
        doc_id: str = "",
        actor: str = "harness",
        details: dict[str, Any] | None = None,
        privacy_level: str = "standard",
    ) -> None:
        _ = privacy_level
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO history_log (event_type, doc_id, actor, details_json, privacy_level, created_at) VALUES (?, ?, ?, ?, 'standard', ?)",
                (event_type, doc_id, actor, json.dumps(details or {}, ensure_ascii=False), now),
            )
            conn.commit()

    def get_history(
        self,
        doc_id: str | None = None,
        limit: int = 50,
        allow_local_only: bool = True,
        event_type: str | None = None,
        event_types: tuple[str, ...] | list[str] | None = None,
    ) -> list[dict[str, Any]]:
        _ = allow_local_only
        with self._connect() as conn:
            sql = "SELECT id, event_type, doc_id, actor, details_json, created_at FROM history_log WHERE 1=1"
            params: list[Any] = []
            if doc_id:
                sql += " AND doc_id = ?"
                params.append(doc_id)
            event_type_clean = str(event_type).strip() if event_type is not None else ""
            if event_type_clean:
                sql += " AND event_type = ?"
                params.append(event_type_clean)
            elif event_types:
                types_list = [str(t).strip() for t in event_types if t is not None and str(t).strip()]
                if types_list:
                    placeholders = ",".join("?" for _ in types_list)
                    sql += f" AND event_type IN ({placeholders})"
                    params.extend(types_list)
            sql += " ORDER BY id DESC LIMIT ?"
            params.append(limit)
            return [
                {
                    "id": r["id"],
                    "event_type": r["event_type"],
                    "doc_id": r["doc_id"],
                    "actor": r["actor"],
                    "details": json.loads(r["details_json"] or "{}"),
                    "created_at": r["created_at"],
                }
                for r in conn.execute(sql, params).fetchall()
            ]

    def record_intake_event(
        self,
        channel: str,
        status: str,
        file_ref: str,
        ext: str = "",
        doc_id: str = "",
        reason_code: str = "",
        details: dict[str, Any] | None = None,
    ) -> int:
        """Record a privacy-safe intake audit event in intake_log."""
        now = _utc_now()
        payload_json = json.dumps(details or {}, ensure_ascii=False)
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO intake_log (channel, status, file_ref, ext, doc_id, reason_code, details_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(channel or "").strip(),
                    str(status or "").strip(),
                    str(file_ref or "").strip(),
                    str(ext or "").strip().lower(),
                    str(doc_id or "").strip(),
                    str(reason_code or "").strip(),
                    payload_json,
                    now,
                ),
            )
            row_id = int(cur.lastrowid or 0)
            conn.commit()
        return row_id

    def list_intake_log(
        self,
        limit: int = 50,
        status: str = "",
        channel: str = "",
    ) -> list[dict[str, Any]]:
        """List recent intake audit entries filtered optionally by status and channel."""
        clauses: list[str] = ["1=1"]
        params: list[Any] = []
        if status and status.strip():
            clauses.append("status = ?")
            params.append(status.strip())
        if channel and channel.strip():
            clauses.append("channel = ?")
            params.append(channel.strip())
        params.append(max(1, min(1000, int(limit))))
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT id, channel, status, file_ref, ext, doc_id, reason_code, details_json, created_at
                FROM intake_log
                WHERE {' AND '.join(clauses)}
                ORDER BY id DESC LIMIT ?
                """,
                params,
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                try:
                    det = json.loads(r["details_json"] or "{}")
                    if not isinstance(det, dict):
                        det = {}
                except Exception:
                    det = {}
                out.append(
                    {
                        "id": int(r["id"]),
                        "channel": r["channel"],
                        "status": r["status"],
                        "file_ref": r["file_ref"],
                        "ext": r["ext"],
                        "doc_id": r["doc_id"],
                        "reason_code": r["reason_code"],
                        "details": det,
                        "created_at": r["created_at"],
                    }
                )
            return out

    def get_stats(self) -> dict[str, Any]:
        """Compute archive metrics in minimal SQL round-trips matching visible graph counts."""
        with self._connect() as conn:
            d_row = conn.execute(
                """
                SELECT COUNT(*) AS docs,
                       SUM(CASE WHEN analysis_status IN ('raw', 'needs_recheck') OR quality_tier IN ('raw:no_llm', 'draft:local_llm') OR status = 'truncated' OR recheck_requested = 1 THEN 1 ELSE 0 END) AS rev,
                       SUM(CASE WHEN analysis_status = 'verified_agent' THEN 1 ELSE 0 END) AS verified_docs,
                       SUM(CASE WHEN analysis_status = 'needs_recheck' OR recheck_requested = 1 THEN 1 ELSE 0 END) AS recheck_docs,
                       SUM(CASE WHEN is_active = 0 THEN 1 ELSE 0 END) AS sup_docs,
                       COALESCE(MAX(updated_at), '') AS latest_upd
                FROM documents
                WHERE COALESCE(deleted_at, '') = ''
                """
            ).fetchone()
            trashed_row = conn.execute(
                "SELECT COUNT(*) AS c FROM documents WHERE COALESCE(deleted_at, '') != ''"
            ).fetchone()
            counts = conn.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM pages p JOIN documents d ON d.doc_id = p.doc_id WHERE COALESCE(d.deleted_at, '') = '') AS pages,
                    (SELECT COUNT(*) FROM pages p JOIN documents d ON d.doc_id = p.doc_id WHERE p.needs_vlm_ocr = 1 AND COALESCE(d.deleted_at, '') = '') AS vlm,
                    (SELECT COUNT(*) FROM chunks c JOIN documents d ON d.doc_id = c.doc_id WHERE COALESCE(d.deleted_at, '') = '') AS chunks,
                    (SELECT COUNT(*) FROM tables_data td JOIN documents d ON d.doc_id = td.doc_id WHERE COALESCE(d.deleted_at, '') = '') AS tables_cnt,
                    (SELECT COUNT(*) FROM entities e JOIN documents d ON d.doc_id = e.doc_id WHERE COALESCE(d.deleted_at, '') = '') AS entities,
                    (SELECT COUNT(*) FROM document_tags dt JOIN documents d ON d.doc_id = dt.doc_id WHERE dt.status != 'rejected' AND COALESCE(d.deleted_at, '') = '') AS tags,
                    (SELECT COUNT(*) FROM document_tags dt JOIN documents d ON d.doc_id = dt.doc_id WHERE dt.status IN ('auto', 'proposed', 'needs_review') AND COALESCE(d.deleted_at, '') = '') AS tags_rev,
                    (SELECT COUNT(*) FROM tag_definitions) AS tag_types,
                    (SELECT COUNT(*) FROM relations r JOIN documents ds ON ds.doc_id = r.source_doc_id JOIN documents dt ON dt.doc_id = r.target_doc_id WHERE COALESCE(r.status, 'auto') != 'rejected' AND COALESCE(ds.deleted_at, '') = '' AND COALESCE(dt.deleted_at, '') = '') AS rels_active,
                    (SELECT COUNT(*) FROM relations r JOIN documents ds ON ds.doc_id = r.source_doc_id JOIN documents dt ON dt.doc_id = r.target_doc_id WHERE r.status = 'proposed' AND COALESCE(ds.deleted_at, '') = '' AND COALESCE(dt.deleted_at, '') = '') AS rels_prop,
                    (SELECT COUNT(*) FROM folders) AS folders_cnt,
                    (SELECT COUNT(*) FROM memory_log) AS mems,
                    (SELECT COUNT(*) FROM events WHERE status = 'planned') AS ev_plan,
                    (SELECT COUNT(*) FROM events) AS ev_tot,
                    (SELECT COUNT(*) FROM todo_items WHERE done = 0) AS t_open,
                    (SELECT COUNT(*) FROM todo_items WHERE done = 1) AS t_done,
                    (SELECT COUNT(*) FROM notebooks) AS nbs,
                    (SELECT COALESCE(MAX(id), 0) FROM history_log) AS max_hist
                """
            ).fetchone()
            schema_ver = int(conn.execute("PRAGMA user_version").fetchone()[0])

            # Match default visible edges of get_graph_data(include_proposed=False) in pure SQL
            uniq_row = conn.execute(
                """
                SELECT COUNT(DISTINCT
                    quote(CASE
                        WHEN r.relation_type = 'attachment_of' THEN r.target_doc_id
                        WHEN r.relation_type IN ('supersedes', 'has_attachment') THEN r.source_doc_id
                        WHEN r.source_doc_id <= r.target_doc_id THEN r.source_doc_id
                        ELSE r.target_doc_id
                    END) || ',' ||
                    quote(CASE
                        WHEN r.relation_type = 'attachment_of' THEN r.source_doc_id
                        WHEN r.relation_type IN ('supersedes', 'has_attachment') THEN r.target_doc_id
                        WHEN r.source_doc_id <= r.target_doc_id THEN r.target_doc_id
                        ELSE r.source_doc_id
                    END) || ',' ||
                    quote(CASE
                        WHEN r.relation_type = 'attachment_of' THEN 'has_attachment'
                        ELSE COALESCE(r.relation_type, '')
                    END) || ',' ||
                    quote(COALESCE(r.shared_value, ''))
                ) AS uniq_rels
                FROM relations r
                JOIN documents ds ON ds.doc_id = r.source_doc_id
                JOIN documents dt ON dt.doc_id = r.target_doc_id
                WHERE COALESCE(r.status, 'auto') IN ('verified', 'auto')
                  AND r.source_doc_id != r.target_doc_id
                  AND COALESCE(ds.deleted_at, '') = ''
                  AND COALESCE(dt.deleted_at, '') = ''
                """
            ).fetchone()
            unique_rel_cnt = int(uniq_row["uniq_rels"] or 0) if uniq_row else 0

        doc_cnt = int(d_row["docs"] or 0)
        rel_cnt = int(counts["rels_active"] or 0)
        tag_cnt = int(counts["tags"] or 0)
        mem_cnt = int(counts["mems"] or 0)
        ev_total = int(counts["ev_tot"] or 0)
        todo_open = int(counts["t_open"] or 0)
        todo_done = int(counts["t_done"] or 0)
        nb_cnt = int(counts["nbs"] or 0)
        max_hist = int(counts["max_hist"] or 0)
        latest_upd = str(d_row["latest_upd"] or "")
        state_ver = f"{max_hist}:{doc_cnt}:{rel_cnt}:{tag_cnt}:{mem_cnt}:{ev_total}:{todo_open + todo_done}:{nb_cnt}:{latest_upd}"
        return {
            "documents": doc_cnt,
            "trashed_docs": int(trashed_row["c"] or 0) if trashed_row else 0,
            "verified_docs": int(d_row["verified_docs"] or 0),
            "recheck_docs": int(d_row["recheck_docs"] or 0),
            "folders": int(counts["folders_cnt"] or 0),
            "pages": int(counts["pages"] or 0),
            "chunks": int(counts["chunks"] or 0),
            "tables": int(counts["tables_cnt"] or 0),
            "entities": int(counts["entities"] or 0),
            "tags": tag_cnt,
            "tag_types": int(counts["tag_types"] or 0),
            "tags_needs_review": int(counts["tags_rev"] or 0),
            "relations": rel_cnt,
            "proposed_relations": int(counts["rels_prop"] or 0),
            "unique_relations": unique_rel_cnt,
            "memories": mem_cnt,
            "events_planned": int(counts["ev_plan"] or 0),
            "todos_open": todo_open,
            "todos_done": todo_done,
            "notebooks": nb_cnt,
            "schema_version": schema_ver,
            "state_version": state_ver,
            "needs_review": int(d_row["rev"] or 0),
            "needs_vlm_pages": int(counts["vlm"] or 0),
            "superseded_docs": int(d_row["sup_docs"] or 0),
            "sqlite_vec_enabled": self.vec_enabled,
            "trigram_enabled": self.trigram_enabled,
        }

    # ------------------------------------------------------------------
    # Near-duplicates, Events & Calendar
    # ------------------------------------------------------------------

    def link_near_duplicate_scans(self, doc_id: str, visual_hash: str, max_distance: int = 3) -> list[dict[str, Any]]:
        if not visual_hash:
            return []
        from .parser import hamming_distance_hex

        now = _utc_now()
        matches: list[dict[str, Any]] = []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT doc_id, filename, topic, visual_hash FROM documents WHERE doc_id != ? AND is_active = 1 AND visual_hash != ''",
                (doc_id,),
            ).fetchall()
            for r in rows:
                dist = hamming_distance_hex(visual_hash, str(r["visual_hash"]))
                if dist <= max_distance:
                    other_id = r["doc_id"]
                    shared = f"dhash_dist:{dist}"
                    conf = round(max(0.5, 1.0 - dist / 64.0), 3)
                    for a, b in ((doc_id, other_id), (other_id, doc_id)):
                        self._insert_relation_conn(
                            conn,
                            source_doc_id=a,
                            target_doc_id=b,
                            relation_type="near_duplicate_scan",
                            shared_value=shared,
                            confidence=conf,
                            status="proposed",
                            source="dhash",
                            now=now,
                        )
                    matches.append(
                        {"doc_id": other_id, "filename": r["filename"], "topic": r["topic"], "hamming_distance": dist}
                    )
            conn.commit()
        return matches

    def add_event(
        self,
        *,
        title: str,
        event_date: str,
        event_time: str = "",
        category: str = "meeting",
        location: str = "",
        person_or_org: str = "",
        notes: str = "",
        doc_id: str = "",
        reminder_days: int = 3,
        privacy_level: str = "standard",
        created_by: str = "user",
    ) -> dict[str, Any]:
        _ = privacy_level
        now = _utc_now()
        clean_title = (title or "").strip()
        clean_date = (event_date or "").strip()
        if not clean_title or not clean_date:
            raise ValueError("title and event_date are required")
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO events (
                    title, event_date, event_time, category, location, person_or_org,
                    notes, doc_id, status, reminder_days, privacy_level, created_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'planned', ?, 'standard', ?, ?, ?)
                """,
                (
                    clean_title,
                    clean_date,
                    (event_time or "").strip(),
                    (category or "meeting").strip(),
                    (location or "").strip(),
                    (person_or_org or "").strip(),
                    (notes or "").strip(),
                    (doc_id or "").strip(),
                    int(reminder_days),
                    created_by,
                    now,
                    now,
                ),
            )
            ev_id = int(cur.lastrowid)
            conn.commit()
        self.log_history(
            event_type="event_created",
            doc_id=doc_id,
            actor=created_by,
            details={"event_id": ev_id, "title": clean_title, "event_date": clean_date, "category": category},
        )
        return {
            "id": ev_id,
            "title": clean_title,
            "event_date": clean_date,
            "event_time": (event_time or "").strip(),
            "category": (category or "meeting").strip(),
            "location": (location or "").strip(),
            "person_or_org": (person_or_org or "").strip(),
            "notes": (notes or "").strip(),
            "doc_id": (doc_id or "").strip(),
            "status": "planned",
            "reminder_days": int(reminder_days),
            "privacy_level": "standard",
            "created_by": created_by,
        }

    def list_events(
        self,
        *,
        status: str | None = None,
        category: str | None = None,
        days_ahead: int | None = None,
        include_past: bool = False,
        allow_local_only: bool = True,
        doc_id: str | None = None,
        privacy_level: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        _ = (allow_local_only, privacy_level)
        # Use local OS date for "today" checks so late-night users don't miss same-day events
        local_today = datetime.now().date()
        today_str = local_today.strftime("%Y-%m-%d")
        sql = """
            SELECT e.*, COALESCE(d.filename, '') AS doc_filename
            FROM events e
            LEFT JOIN documents d ON d.doc_id = e.doc_id
            WHERE 1=1
        """
        params: list[Any] = []
        if status:
            sql += " AND e.status = ?"
            params.append(status)
        if category:
            sql += " AND e.category = ?"
            params.append(category)
        if doc_id:
            sql += " AND e.doc_id = ?"
            params.append(doc_id)
        if not include_past:
            sql += " AND e.event_date >= ?"
            params.append(today_str)
        if days_ahead is not None and days_ahead >= 0:
            end_str = (local_today + timedelta(days=int(days_ahead))).strftime("%Y-%m-%d")
            sql += " AND e.event_date <= ?"
            params.append(end_str)
        sql += " ORDER BY e.event_date ASC, e.event_time ASC, e.id ASC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def update_event_status(self, event_id: int, status: str, notes: str | None = None) -> bool:
        if status not in {"planned", "done", "cancelled"}:
            raise ValueError("status must be planned, done, or cancelled")
        now = _utc_now()
        with self._connect() as conn:
            if notes is not None:
                cur = conn.execute("UPDATE events SET status = ?, notes = ?, updated_at = ? WHERE id = ?", (status, notes, now, event_id))
            else:
                cur = conn.execute("UPDATE events SET status = ?, updated_at = ? WHERE id = ?", (status, now, event_id))
            conn.commit()
            ok = cur.rowcount > 0
        if ok:
            self.log_history(event_type="event_updated", actor="user", details={"event_id": event_id, "status": status})
        return ok

    def update_event(
        self,
        event_id: int,
        *,
        title: str | None = None,
        event_date: str | None = None,
        event_time: str | None = None,
        category: str | None = None,
        location: str | None = None,
        person_or_org: str | None = None,
        notes: str | None = None,
        doc_id: str | None = None,
        status: str | None = None,
        reminder_days: int | None = None,
        actor: str = "user",
    ) -> dict[str, Any]:
        now = _utc_now()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM events WHERE id = ?", (int(event_id),)).fetchone()
            if not row:
                return {"ok": False, "error": f"Событие {event_id} не найдено"}
            new_status = status if status is not None else row["status"]
            if new_status not in {"planned", "done", "cancelled"}:
                raise ValueError("status must be planned, done, or cancelled")
            new_title = title.strip() if (title is not None and title.strip()) else row["title"]
            new_date = event_date.strip() if (event_date is not None and event_date.strip()) else row["event_date"]
            new_time = event_time.strip() if event_time is not None else row["event_time"]
            new_cat = (category.strip() or "meeting") if category is not None else row["category"]
            new_loc = location.strip() if location is not None else row["location"]
            new_person = person_or_org.strip() if person_or_org is not None else row["person_or_org"]
            new_notes = notes.strip() if notes is not None else row["notes"]
            new_doc_id = doc_id.strip() if doc_id is not None else row["doc_id"]
            new_rem = int(reminder_days) if reminder_days is not None else int(row["reminder_days"])
            conn.execute(
                """
                UPDATE events
                SET title = ?, event_date = ?, event_time = ?, category = ?, location = ?,
                    person_or_org = ?, notes = ?, doc_id = ?, status = ?, reminder_days = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    new_title,
                    new_date,
                    new_time,
                    new_cat,
                    new_loc,
                    new_person,
                    new_notes,
                    new_doc_id,
                    new_status,
                    new_rem,
                    now,
                    int(event_id),
                ),
            )
            conn.commit()
            updated = conn.execute(
                "SELECT e.*, COALESCE(d.filename, '') AS doc_filename FROM events e LEFT JOIN documents d ON d.doc_id = e.doc_id WHERE e.id = ?",
                (int(event_id),),
            ).fetchone()
        self.log_history(event_type="event_updated", doc_id=new_doc_id, actor=actor, details={"event_id": int(event_id), "status": new_status})
        return {"ok": True, "event": dict(updated) if updated else {}}

    def delete_event(self, event_id: int, *, actor: str = "user") -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT doc_id FROM events WHERE id = ?", (int(event_id),)).fetchone()
            if not row:
                return {"ok": False, "error": f"Событие {event_id} не найдено"}
            conn.execute("DELETE FROM events WHERE id = ?", (int(event_id),))
            conn.commit()
        self.log_history(event_type="event_deleted", doc_id=row["doc_id"] or "", actor=actor, details={"event_id": int(event_id)})
        return {"ok": True, "deleted": int(event_id)}

    def export_events_ics(self, status: str = "planned") -> str:
        rows = self.list_events(status=status or None, include_past=True, limit=500)
        lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//DocVault//Calendar//RU", "CALSCALE:GREGORIAN"]
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        for ev in rows:
            d_clean = str(ev["event_date"]).replace("-", "")
            t_clean = str(ev.get("event_time") or "").replace(":", "").strip()
            dt_start = f"DTSTART:{d_clean}T{t_clean}00" if (len(t_clean) == 4 and t_clean.isdigit()) else f"DTSTART;VALUE=DATE:{d_clean}"
            summary = str(ev["title"]).replace("\n", " ")
            desc = " | ".join(p for p in (ev.get("person_or_org"), ev.get("notes")) if p).replace("\n", " ")
            loc = str(ev.get("location") or "").replace("\n", " ")
            lines.extend(["BEGIN:VEVENT", f"UID:pdh-event-{ev['id']}@docvault", f"DTSTAMP:{stamp}", dt_start, f"SUMMARY:{summary}"])
            if loc:
                lines.append(f"LOCATION:{loc}")
            if desc:
                lines.append(f"DESCRIPTION:{desc}")
            lines.append("END:VEVENT")
        lines.append("END:VCALENDAR")
        return "\r\n".join(lines) + "\r\n"

    def get_daily_brief(self, days_ahead: int = 14, allow_local_only: bool = True) -> dict[str, Any]:
        _ = allow_local_only
        return {
            "upcoming_events": self.list_events(status="planned", days_ahead=days_ahead, include_past=False, limit=30),
            "open_todos": self.list_todos(done=False, limit=25),
            "needs_review_docs": self.list_needs_review(limit=20),
            "needs_vlm_pages": self.list_needs_vlm_pages(limit=20),
            "recent_memories": self.memory_search("", limit=10),
            "stats": self.get_stats(),
        }

    def find_by_date(
        self,
        *,
        date_from: str = "",
        date_to: str = "",
        exact_date: str = "",
        include_events: bool = True,
        include_documents: bool = True,
        allow_local_only: bool = True,
        limit: int = 50,
    ) -> dict[str, Any]:
        _ = allow_local_only
        d_exact = exact_date.strip()
        d_from = date_from.strip() or (d_exact if d_exact else "")
        d_to = date_to.strip() or (d_exact if d_exact else "")
        events_out: list[dict[str, Any]] = []
        docs_out: list[dict[str, Any]] = []
        date_mentions: list[dict[str, Any]] = []

        with self._connect() as conn:
            if include_events:
                ev_sql = "SELECT * FROM events WHERE 1=1"
                ev_params: list[Any] = []
                if d_exact:
                    ev_sql += " AND event_date = ?"
                    ev_params.append(d_exact)
                else:
                    if d_from:
                        ev_sql += " AND event_date >= ?"
                        ev_params.append(d_from)
                    if d_to:
                        ev_sql += " AND event_date <= ?"
                        ev_params.append(d_to)
                ev_sql += " ORDER BY event_date ASC, event_time ASC LIMIT ?"
                ev_params.append(limit)
                events_out = [dict(r) for r in conn.execute(ev_sql, ev_params).fetchall()]

            if include_documents:
                doc_sql = "SELECT doc_id, filename, original_filename, doc_date, doc_type, topic, summary, sender, subject FROM documents WHERE doc_date != '' AND COALESCE(deleted_at, '') = ''"
                doc_params: list[Any] = []
                if d_exact:
                    doc_sql += " AND doc_date = ?"
                    doc_params.append(d_exact)
                else:
                    if d_from:
                        doc_sql += " AND doc_date >= ?"
                        doc_params.append(d_from)
                    if d_to:
                        doc_sql += " AND doc_date <= ?"
                        doc_params.append(d_to)
                doc_sql += " ORDER BY doc_date DESC LIMIT ?"
                doc_params.append(limit)
                docs_out = [dict(r) for r in conn.execute(doc_sql, doc_params).fetchall()]

                ent_sql = """
                    SELECT e.doc_id, d.filename, d.topic, e.page_num, e.value, e.normalized_value
                    FROM entities e JOIN documents d ON d.doc_id = e.doc_id
                    WHERE e.entity_type = 'date' AND length(e.normalized_value) = 10
                      AND COALESCE(d.deleted_at, '') = ''
                """
                ent_params: list[Any] = []
                if d_exact:
                    ent_sql += " AND e.normalized_value = ?"
                    ent_params.append(d_exact)
                else:
                    if d_from:
                        ent_sql += " AND e.normalized_value >= ?"
                        ent_params.append(d_from)
                    if d_to:
                        ent_sql += " AND e.normalized_value <= ?"
                        ent_params.append(d_to)
                ent_sql += " ORDER BY e.normalized_value DESC LIMIT ?"
                ent_params.append(limit)
                date_mentions = [dict(r) for r in conn.execute(ent_sql, ent_params).fetchall()]

        return {
            "exact_date": d_exact,
            "date_from": d_from,
            "date_to": d_to,
            "events": events_out,
            "documents": docs_out,
            "date_mentions": date_mentions,
        }

    def get_graph_context(
        self,
        doc_id: str,
        depth: int = 2,
        allow_local_only: bool = True,
        *,
        max_nodes: int = 25,
        max_edges: int = 40,
        include_proposed: bool = False,
    ) -> dict[str, Any]:
        _ = allow_local_only
        passport = self.get_document_passport(doc_id, include_proposed=include_proposed)
        if not passport:
            return {"ok": False, "error": f"Document {doc_id} not found"}

        max_depth = max(1, min(3, int(depth)))
        status_sql = "COALESCE(r.status, 'auto') != 'rejected'" if include_proposed else "COALESCE(r.status, 'auto') IN ('verified', 'auto')"
        visited_docs: dict[str, int] = {doc_id: 0}
        frontier = [doc_id]
        collected_edges: list[dict[str, Any]] = []
        seen_edge_keys: set[tuple[str, str, str, str]] = set()
        rank_priority = {"verified": 0, "auto": 1, "proposed": 2}

        with self._connect() as conn:
            for hop in range(1, max_depth + 1):
                if not frontier or len(visited_docs) >= max_nodes:
                    break
                frontier_set = set(frontier)
                hop_rows: list[Any] = []
                for idx in range(0, len(frontier), 400):
                    batch = frontier[idx : idx + 400]
                    fph = ",".join("?" for _ in batch)
                    hop_rows.extend(
                        conn.execute(
                            f"""
                            SELECT r.id, r.source_doc_id, r.target_doc_id, r.relation_type, r.shared_value, r.confidence,
                                   COALESCE(r.status, 'auto') AS status, COALESCE(r.source, 'system') AS source
                            FROM relations r
                            JOIN documents ds ON ds.doc_id = r.source_doc_id
                            JOIN documents dt ON dt.doc_id = r.target_doc_id
                            WHERE r.source_doc_id IN ({fph}) AND {status_sql}
                              AND COALESCE(ds.deleted_at, '') = '' AND COALESCE(dt.deleted_at, '') = ''
                            UNION ALL
                            SELECT r.id, r.source_doc_id, r.target_doc_id, r.relation_type, r.shared_value, r.confidence,
                                   COALESCE(r.status, 'auto') AS status, COALESCE(r.source, 'system') AS source
                            FROM relations r
                            JOIN documents ds ON ds.doc_id = r.source_doc_id
                            JOIN documents dt ON dt.doc_id = r.target_doc_id
                            WHERE r.target_doc_id IN ({fph}) AND {status_sql}
                              AND COALESCE(ds.deleted_at, '') = '' AND COALESCE(dt.deleted_at, '') = ''
                            """,
                            [*batch, *batch],
                        ).fetchall()
                    )
                hop_rows.sort(key=lambda r: (rank_priority.get(str(r["status"]), 9), -float(r["confidence"])))

                next_frontier: list[str] = []
                next_frontier_set: set[str] = set()
                for r in hop_rows:
                    src, dst = r["source_doc_id"], r["target_doc_id"]
                    ekey = (min(src, dst), max(src, dst), r["relation_type"], r["shared_value"])
                    if ekey not in seen_edge_keys:
                        seen_edge_keys.add(ekey)
                        collected_edges.append(
                            {
                                "relation_id": r["id"],
                                "source_doc_id": src,
                                "target_doc_id": dst,
                                "relation_type": r["relation_type"],
                                "shared_value": r["shared_value"],
                                "confidence": float(r["confidence"]),
                                "status": r["status"],
                                "source": r["source"],
                                "hop": hop,
                            }
                        )
                    for cand in ((dst if src in frontier_set else ""), (src if dst in frontier_set else "")):
                        if cand and cand not in visited_docs and len(visited_docs) < max_nodes:
                            visited_docs[cand] = hop
                            if cand not in next_frontier_set:
                                next_frontier_set.add(cand)
                                next_frontier.append(cand)
                frontier = next_frontier

            # Rank edges: verified > auto > proposed, lower hop, higher confidence
            collected_edges.sort(key=lambda e: (rank_priority.get(e["status"], 9), e["hop"], -e["confidence"]))
            collected_edges = [
                e for e in collected_edges if e["source_doc_id"] in visited_docs and e["target_doc_id"] in visited_docs
            ][: max(1, int(max_edges))]

            node_ids = list(visited_docs.keys())
            placeholders = ",".join("?" for _ in node_ids)
            node_rows = conn.execute(
                f"""
                SELECT doc_id, filename, original_filename, topic, doc_type, doc_date,
                       summary, sender, subject, quality_tier, analysis_status
                FROM documents WHERE doc_id IN ({placeholders})
                """,
                node_ids,
            ).fetchall()
            nodes = []
            for r in node_rows:
                d = dict(r)
                d["hop"] = visited_docs.get(r["doc_id"], 0)
                nodes.append(d)
            nodes.sort(key=lambda x: (x["hop"], x["filename"]))
            ev_rows = conn.execute(f"SELECT * FROM events WHERE doc_id IN ({placeholders}) ORDER BY event_date ASC", node_ids).fetchall()

        tags = self.list_tags(doc_id=doc_id, limit=50)
        return {
            "ok": True,
            "center_doc_id": doc_id,
            "depth": max_depth,
            "center": {
                "doc_id": passport["doc_id"],
                "filename": passport["filename"],
                "topic": passport["topic"],
                "doc_date": passport.get("doc_date", ""),
                "doc_type": passport.get("doc_type", "document"),
                "summary": passport.get("summary", ""),
                "analysis_status": passport.get("analysis_status", "raw"),
            },
            "nodes": nodes,
            "edges": collected_edges,
            "tags": tags,
            "events": [dict(r) for r in ev_rows],
        }

    # ------------------------------------------------------------------
    # Dynamic tag definitions, extraction sync, review & fast recheck
    # ------------------------------------------------------------------

    @staticmethod
    def _slugify_tag_type(raw_type: str) -> str:
        slug = re.sub(r"[^a-zа-я0-9_]+", "_", (raw_type or "").strip().lower()).strip("_")
        if not slug:
            raise ValueError("tag_type не должен быть пустым.")
        return slug

    def list_tag_definitions(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT td.tag_type, td.label, td.description, td.regex_pattern, td.table_column_hints_json,
                       td.link_documents, COALESCE(td.is_linkable, td.link_documents) AS is_linkable,
                       td.is_builtin, td.created_by, td.created_at, td.updated_at,
                       (SELECT COUNT(*) FROM document_tags dt WHERE dt.tag_type = td.tag_type AND dt.status != 'rejected') AS usage_count,
                       (SELECT COUNT(*) FROM document_tags dt WHERE dt.tag_type = td.tag_type AND dt.status IN ('auto', 'proposed', 'needs_review')) AS unverified_count
                FROM tag_definitions td
                ORDER BY td.is_builtin DESC, usage_count DESC, td.tag_type ASC
                """
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                d["table_column_hints"] = json.loads(d.pop("table_column_hints_json", "[]") or "[]")
                d["link_documents"] = bool(d["link_documents"])
                d["is_linkable"] = bool(d["is_linkable"])
                d["is_builtin"] = bool(d["is_builtin"])
                out.append(d)
            return out

    def define_tag(
        self,
        *,
        tag_type: str,
        label: str,
        description: str = "",
        regex_pattern: str = "",
        table_column_hints: list[str] | None = None,
        link_documents: bool = True,
        actor: str = "user",
        rescan_existing: bool = True,
        allow_local_only: bool = True,
    ) -> dict[str, Any]:
        _ = allow_local_only
        slug = self._slugify_tag_type(tag_type)
        validate_tag_regex(regex_pattern)
        hints = [str(h).strip() for h in (table_column_hints or []) if str(h).strip()]
        now = _utc_now()
        link_val = 1 if link_documents else 0
        with self._connect() as conn:
            existing = conn.execute("SELECT created_at, is_builtin FROM tag_definitions WHERE tag_type = ?", (slug,)).fetchone()
            created_at = existing["created_at"] if existing else now
            is_builtin = existing["is_builtin"] if existing else 0
            conn.execute(
                """
                INSERT OR REPLACE INTO tag_definitions
                (tag_type, label, description, regex_pattern, table_column_hints_json, link_documents, is_linkable, is_builtin, created_by, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (slug, label.strip() or slug, description.strip(), regex_pattern.strip(), json.dumps(hints, ensure_ascii=False), link_val, link_val, is_builtin, actor, created_at, now),
            )
            conn.commit()
        self.log_history(event_type="tag_defined", actor=actor, details={"tag_type": slug, "label": label})
        rescan_summary = {"documents_checked": 0, "added": 0, "flagged_needs_review": 0, "new_relations": 0}
        if rescan_existing:
            rescan_summary = self.recheck_tags(mark_stale_needs_review=False, actor=actor)
        return {"ok": True, "tag_type": slug, "label": label.strip() or slug, **rescan_summary}

    def _build_relations_for_tag(
        self,
        conn: sqlite3.Connection,
        doc_id: str,
        tag_type: str,
        normalized_value: str,
        now: str,
        *,
        status: str = "auto",
        source: str = "tag_auto",
        linkable_cache: dict[str, bool] | None = None,
    ) -> int:
        if len(normalized_value) < 4:
            return 0
        if linkable_cache is not None and tag_type in linkable_cache:
            if not linkable_cache[tag_type]:
                return 0
        else:
            td = conn.execute("SELECT link_documents, is_linkable FROM tag_definitions WHERE tag_type = ?", (tag_type,)).fetchone()
            if td is not None and not (td["is_linkable"] if td["is_linkable"] is not None else td["link_documents"]):
                return 0
        matches = conn.execute(
            """
            SELECT DISTINCT doc_id FROM document_tags
            WHERE tag_type = ? AND normalized_value = ? AND doc_id != ? AND status != 'rejected'
            LIMIT ?
            """,
            (tag_type, normalized_value, doc_id, MAX_CLIQUE_DOCS),
        ).fetchall()
        if len(matches) >= MAX_CLIQUE_DOCS:
            return 0
        added = 0
        rel_type = f"shared_{tag_type}"
        for m in matches:
            other_id = m["doc_id"]
            for a, b in ((doc_id, other_id), (other_id, doc_id)):
                added += self._insert_relation_conn(
                    conn,
                    source_doc_id=a,
                    target_doc_id=b,
                    relation_type=rel_type,
                    shared_value=normalized_value,
                    confidence=1.0,
                    status=status,
                    source=source,
                    now=now,
                )
        return added

    def _sync_extracted_tags_conn(
        self,
        conn: sqlite3.Connection,
        doc_id: str,
        extracted_tags: list[dict[str, Any]],
        *,
        mark_missing_auto_for_review: bool,
        now: str,
        linkable_cache: dict[str, bool] | None = None,
        existing_rows: list[dict[str, Any]] | None = None,
    ) -> dict[str, int]:
        if existing_rows is None:
            raw_rows = conn.execute(
                "SELECT id, page_num, table_idx, tag_type, normalized_value, status, source FROM document_tags WHERE doc_id = ?",
                (doc_id,),
            ).fetchall()
            existing_rows = [dict(r) for r in raw_rows]
        existing_map = {
            (int(r["page_num"]), int(r["table_idx"]), r["tag_type"], r["normalized_value"]): r
            for r in existing_rows
        }
        added = 0
        flagged = 0
        new_relations = 0
        extracted_keys: set[tuple[int, int, str, str]] = set()
        link_pairs: set[tuple[str, str]] = set()

        for t in extracted_tags:
            p_num = int(t.get("page_num", 1) or 1)
            t_idx = int(t.get("table_idx", 0) or 0)
            r_idx = int(t.get("row_idx", 0) or 0)
            ttype = str(t["tag_type"]).strip()
            val = str(t["value"]).strip()
            norm = str(t.get("normalized_value") or normalize_tag_value(ttype, val))
            src = str(t.get("source") or "parser")
            t_status = str(t.get("status") or "auto")
            if t_status not in {"auto", "proposed", "verified", "needs_review"}:
                t_status = "auto"
            conf = float(t.get("confidence", 1.0) or 1.0)
            if not ttype or not val or not norm:
                continue
            key = (p_num, t_idx, ttype, norm)
            extracted_keys.add(key)

            prev = existing_map.get(key)
            if prev is not None:
                if prev["status"] in {"verified", "rejected"}:
                    continue
                if prev["status"] == "needs_review":
                    conn.execute(
                        "UPDATE document_tags SET status = ?, value = ?, note = '', updated_at = ? WHERE id = ?",
                        (t_status, val, now, prev["id"]),
                    )
                if t_status != "proposed":
                    link_pairs.add((ttype, norm))
                continue

            conn.execute(
                """
                INSERT INTO document_tags
                (doc_id, page_num, table_idx, row_idx, tag_type, value, normalized_value, status, confidence, source, verified_by, note, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '', ?, ?)
                """,
                (doc_id, p_num, t_idx, r_idx, ttype, val, norm, t_status, conf, src, now, now),
            )
            added += 1
            if t_status != "proposed":
                link_pairs.add((ttype, norm))

        if mark_missing_auto_for_review:
            for key, prev in existing_map.items():
                if (
                    prev["status"] == "auto"
                    and prev["source"] in {"parser", "table_parser", "table_header", "custom_rule"}
                    and key not in extracted_keys
                ):
                    conn.execute(
                        "UPDATE document_tags SET status = 'needs_review', note = ?, updated_at = ? WHERE id = ?",
                        ("Не найден при повторной проверке правил", now, prev["id"]),
                    )
                    flagged += 1

        for ttype, norm in link_pairs:
            new_relations += self._build_relations_for_tag(conn, doc_id, ttype, norm, now, linkable_cache=linkable_cache)
        return {"added": added, "flagged_needs_review": flagged, "new_relations": new_relations}

    def sync_extracted_tags(
        self,
        doc_id: str,
        extracted_tags: list[dict[str, Any]],
        mark_missing_auto_for_review: bool = False,
    ) -> dict[str, int]:
        now = _utc_now()
        with self._connect() as conn:
            res = self._sync_extracted_tags_conn(
                conn,
                doc_id,
                extracted_tags,
                mark_missing_auto_for_review=mark_missing_auto_for_review,
                now=now,
            )
            conn.commit()
        return res

    def upsert_manual_tags(
        self,
        doc_id: str,
        tags: list[dict[str, Any]],
        actor: str = "external_agent",
        allow_local_only: bool = True,
    ) -> dict[str, Any]:
        _ = allow_local_only
        now = _utc_now()
        with self._connect() as conn:
            if not conn.execute("SELECT 1 FROM documents WHERE doc_id = ?", (doc_id,)).fetchone():
                return {"ok": False, "error": f"Document {doc_id} not found"}

            saved: list[dict[str, Any]] = []
            new_relations = 0
            for item in tags:
                ttype = self._slugify_tag_type(str(item["tag_type"]))
                val = str(item.get("value") or "").strip()
                if not val:
                    continue
                norm = normalize_tag_value(ttype, val)
                p_num = int(item.get("page_num", 1) or 1)
                t_idx = int(item.get("table_idx", 0) or 0)
                r_idx = int(item.get("row_idx", 0) or 0)
                status = str(item.get("status") or "verified")
                if status not in {"auto", "proposed", "verified", "needs_review", "rejected"}:
                    raise ValueError(f"Invalid tag status: {status}")
                note = str(item.get("note") or "")
                label = str(item.get("label") or ttype).strip()
                raw_conf = item.get("confidence")
                conf = float(raw_conf) if raw_conf is not None else 1.0
                src = str(item.get("source") or ("ner:gliner" if actor == "ner:gliner" else "agent")).strip() or "agent"

                if actor == "ner:gliner":
                    existing_tag = conn.execute(
                        "SELECT id, status FROM document_tags WHERE doc_id = ? AND page_num = ? AND table_idx = ? AND tag_type = ? AND normalized_value = ?",
                        (doc_id, p_num, t_idx, ttype, norm),
                    ).fetchone()
                    if existing_tag is not None and existing_tag["status"] in {"verified", "rejected"}:
                        continue

                conn.execute(
                    """
                    INSERT OR IGNORE INTO tag_definitions
                    (tag_type, label, description, regex_pattern, table_column_hints_json, link_documents, is_linkable, is_builtin, created_by, created_at, updated_at)
                    VALUES (?, ?, '', '', '[]', 1, 1, 0, ?, ?, ?)
                    """,
                    (ttype, label, actor, now, now),
                )
                conn.execute(
                    """
                    INSERT INTO document_tags
                    (doc_id, page_num, table_idx, row_idx, tag_type, value, normalized_value, status, confidence, source, verified_by, note, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(doc_id, page_num, table_idx, tag_type, normalized_value)
                    DO UPDATE SET value=excluded.value, status=excluded.status, confidence=excluded.confidence, source=excluded.source, verified_by=excluded.verified_by, note=excluded.note, updated_at=excluded.updated_at
                    """,
                    (doc_id, p_num, t_idx, r_idx, ttype, val, norm, status, conf, src, actor if status == "verified" else "", note, now, now),
                )
                row = conn.execute(
                    "SELECT id FROM document_tags WHERE doc_id = ? AND page_num = ? AND table_idx = ? AND tag_type = ? AND normalized_value = ?",
                    (doc_id, p_num, t_idx, ttype, norm),
                ).fetchone()
                if status not in {"rejected", "proposed"}:
                    new_relations += self._build_relations_for_tag(conn, doc_id, ttype, norm, now)
                saved.append({"id": row["id"] if row else None, "tag_type": ttype, "value": val, "status": status, "table_idx": t_idx})
            conn.commit()
        self.log_history(event_type="tags_upserted", doc_id=doc_id, actor=actor, details={"count": len(saved), "new_relations": new_relations})
        return {"ok": True, "doc_id": doc_id, "saved": saved, "new_relations": new_relations}

    def list_tags(
        self,
        *,
        doc_id: str | None = None,
        tag_type: str | None = None,
        status: str | None = None,
        only_tables: bool = False,
        limit: int = 100,
        allow_local_only: bool = True,
    ) -> list[dict[str, Any]]:
        _ = allow_local_only
        with self._connect() as conn:
            sql = """
                SELECT t.id, t.doc_id, d.filename, d.topic, t.page_num, t.table_idx, t.row_idx,
                       t.tag_type, COALESCE(td.label, t.tag_type) AS label, t.value, t.normalized_value,
                       t.status, t.confidence, t.source, t.verified_by, t.note, t.created_at, t.updated_at
                FROM document_tags t
                JOIN documents d ON d.doc_id = t.doc_id
                LEFT JOIN tag_definitions td ON td.tag_type = t.tag_type
                WHERE 1=1
            """
            params: list[Any] = []
            if doc_id:
                sql += " AND t.doc_id = ?"
                params.append(doc_id)
            if tag_type:
                sql += " AND t.tag_type = ?"
                params.append(tag_type)
            if status:
                sql += " AND t.status = ?"
                params.append(status)
            if only_tables:
                sql += " AND t.table_idx > 0"
            sql += " ORDER BY t.status = 'needs_review' DESC, t.updated_at DESC, t.id DESC LIMIT ?"
            params.append(limit)
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def review_tag(
        self,
        *,
        tag_id: int,
        status: str,
        new_value: str | None = None,
        note: str | None = None,
        actor: str = "external_agent",
        allow_local_only: bool = True,
    ) -> dict[str, Any]:
        _ = allow_local_only
        if status not in {"auto", "proposed", "verified", "needs_review", "rejected"}:
            raise ValueError("Invalid tag status")
        now = _utc_now()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM document_tags WHERE id = ?", (tag_id,)).fetchone()
            if not row:
                return {"ok": False, "error": f"Tag {tag_id} not found"}
            doc_id = row["doc_id"]

            final_val = str(new_value).strip() if new_value is not None and str(new_value).strip() else row["value"]
            final_norm = normalize_tag_value(row["tag_type"], final_val)
            final_note = note if note is not None else row["note"]
            verified_by = actor if status in {"verified", "rejected"} else row["verified_by"]

            dup = conn.execute(
                """
                SELECT id FROM document_tags
                WHERE doc_id = ? AND page_num = ? AND table_idx = ? AND tag_type = ? AND normalized_value = ? AND id != ?
                """,
                (doc_id, row["page_num"], row["table_idx"], row["tag_type"], final_norm, tag_id),
            ).fetchone()
            if dup:
                conn.execute("DELETE FROM document_tags WHERE id = ?", (dup["id"],))

            conn.execute(
                """
                UPDATE document_tags
                SET value = ?, normalized_value = ?, status = ?, verified_by = ?, note = ?, updated_at = ?
                WHERE id = ?
                """,
                (final_val, final_norm, status, verified_by, final_note, now, tag_id),
            )

            if status == "rejected":
                still_active = conn.execute(
                    """
                    SELECT 1 FROM document_tags
                    WHERE doc_id = ? AND tag_type = ? AND normalized_value = ? AND status != 'rejected'
                    """,
                    (doc_id, row["tag_type"], row["normalized_value"]),
                ).fetchone()
                if not still_active:
                    rel_type = f"shared_{row['tag_type']}"
                    # Mark derived auto relations as rejected tombstones so re-scans never recreate them
                    conn.execute(
                        """
                        UPDATE relations
                        SET status = 'rejected', verified_by = ?, updated_at = ?
                        WHERE relation_type = ? AND shared_value = ?
                          AND (source_doc_id = ? OR target_doc_id = ?)
                          AND COALESCE(status, 'auto') != 'verified'
                        """,
                        (actor, now, rel_type, row["normalized_value"], doc_id, doc_id),
                    )
            else:
                self._build_relations_for_tag(conn, doc_id, row["tag_type"], final_norm, now)
            conn.commit()

        self.log_history(
            event_type="tag_reviewed",
            doc_id=doc_id,
            actor=actor,
            details={"tag_id": tag_id, "tag_type": row["tag_type"], "status": status, "value": final_val},
        )
        return {"ok": True, "tag_id": tag_id, "doc_id": doc_id, "status": status, "value": final_val}

    def recheck_tags(
        self,
        doc_id: str | None = None,
        mark_stale_needs_review: bool = True,
        actor: str = "system",
        allow_local_only: bool = True,
    ) -> dict[str, int]:
        """Batch-loaded re-application of tag rules across documents (<1s on 1000+ docs)."""
        _ = allow_local_only
        tag_defs = self.list_tag_definitions()
        linkable_cache = {td["tag_type"]: bool(td.get("is_linkable", td.get("link_documents", True))) for td in tag_defs}
        now = _utc_now()
        checked = 0
        total_added = 0
        total_flagged = 0
        total_rels = 0

        with self._connect() as conn:
            if doc_id:
                doc_ids = [r["doc_id"] for r in conn.execute("SELECT doc_id FROM documents WHERE doc_id = ?", (doc_id,)).fetchall()]
                pages_all = conn.execute("SELECT doc_id, page_num, text FROM pages WHERE doc_id = ? ORDER BY page_num ASC", (doc_id,)).fetchall()
                tables_all = conn.execute(
                    "SELECT doc_id, page_num, table_idx, markdown, csv_text FROM tables_data WHERE doc_id = ? ORDER BY page_num ASC, table_idx ASC",
                    (doc_id,),
                ).fetchall()
                tags_all = conn.execute(
                    "SELECT id, doc_id, page_num, table_idx, tag_type, normalized_value, status, source FROM document_tags WHERE doc_id = ?",
                    (doc_id,),
                ).fetchall()
            else:
                doc_ids = [r["doc_id"] for r in conn.execute("SELECT doc_id FROM documents").fetchall()]
                pages_all = conn.execute("SELECT doc_id, page_num, text FROM pages ORDER BY doc_id, page_num ASC").fetchall()
                tables_all = conn.execute(
                    "SELECT doc_id, page_num, table_idx, markdown, csv_text FROM tables_data ORDER BY doc_id, page_num ASC, table_idx ASC"
                ).fetchall()
                tags_all = conn.execute(
                    "SELECT id, doc_id, page_num, table_idx, tag_type, normalized_value, status, source FROM document_tags"
                ).fetchall()

            pages_by_doc: dict[str, list[sqlite3.Row]] = {}
            for p in pages_all:
                pages_by_doc.setdefault(p["doc_id"], []).append(p)
            tables_by_doc_page: dict[str, dict[int, list[dict[str, Any]]]] = {}
            for t in tables_all:
                tables_by_doc_page.setdefault(t["doc_id"], {}).setdefault(int(t["page_num"]), []).append(dict(t))
            tags_by_doc: dict[str, list[dict[str, Any]]] = {}
            for tg in tags_all:
                tags_by_doc.setdefault(tg["doc_id"], []).append(dict(tg))

            for did in doc_ids:
                tmap = tables_by_doc_page.get(did, {})
                extracted: list[dict[str, Any]] = []
                for p in pages_by_doc.get(did, []):
                    p_num = int(p["page_num"])
                    base_ents = extract_entities(p["text"], p_num)
                    extracted.extend(
                        extract_dynamic_tags_from_page_and_tables(
                            p_num,
                            p["text"],
                            tmap.get(p_num, []),
                            tag_defs,
                            base_entities=base_ents,
                        )
                    )
                res = self._sync_extracted_tags_conn(
                    conn,
                    did,
                    extracted,
                    mark_missing_auto_for_review=mark_stale_needs_review,
                    now=now,
                    linkable_cache=linkable_cache,
                    existing_rows=tags_by_doc.get(did, []),
                )
                checked += 1
                total_added += res["added"]
                total_flagged += res["flagged_needs_review"]
                total_rels += res["new_relations"]
            conn.commit()

        if checked > 0:
            self.log_history(
                event_type="tags_rechecked",
                doc_id=doc_id or "",
                actor=actor,
                details={
                    "documents_checked": checked,
                    "added": total_added,
                    "flagged_needs_review": total_flagged,
                    "new_relations": total_rels,
                },
            )
        return {
            "ok": True,
            "documents_checked": checked,
            "added": total_added,
            "flagged_needs_review": total_flagged,
            "new_relations": total_rels,
        }

    def update_page_content(
        self,
        *,
        doc_id: str,
        page_num: int,
        text: str,
        embedding: np.ndarray,
        tables: list[dict[str, Any]],
        entities: list[dict[str, Any]],
        clear_vlm_flag: bool = True,
        actor: str = "external_agent",
        allow_local_only: bool = True,
        embedder: Any = None,
        text_source: str | None = None,
    ) -> dict[str, Any]:
        """Update page markdown, re-index FTS5/trigram/chunks/vec/centroid/tables/entities/tags."""
        _ = allow_local_only
        effective_source = text_source if text_source is not None else ("user_edit" if actor in {"web_ui_user", "user"} else "vlm_agent")
        now = _utc_now()
        arr_emb = np.asarray(embedding, dtype=np.float32)
        blob = serialize_f32(arr_emb)
        with self._connect() as conn:
            doc = conn.execute("SELECT filename, topic, doc_type, doc_date FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
            if not doc:
                return {"ok": False, "error": f"Document {doc_id} not found"}
            filename = doc["filename"]
            topic = doc["topic"]
            doc_type = doc["doc_type"] or "document"
            doc_date = doc["doc_date"] or ""

        # Compute chunks and embeddings outside DB lock so ML inference never stalls SQLite/VaultSession
        new_chunks = build_parent_child_chunks(
            [{"page_num": page_num, "text": text}],
            filename=filename,
            doc_type=doc_type,
            topic=topic,
            doc_date=doc_date,
        )
        c_embs: list[np.ndarray] = []
        if new_chunks:
            if embedder is not None:
                c_embs = embedder.embed_passages([c["header"] + "\n" + c["text"] for c in new_chunks])
            else:
                c_embs = [arr_emb] * len(new_chunks)

        with self._connect() as conn:
            doc_now = conn.execute("SELECT filename, topic FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
            if not doc_now:
                return {"ok": False, "error": f"Document {doc_id} not found"}
            filename = doc_now["filename"]
            topic = doc_now["topic"]

            existing = conn.execute("SELECT id, needs_vlm_ocr FROM pages WHERE doc_id = ? AND page_num = ?", (doc_id, page_num)).fetchone()
            if existing:
                page_id = int(existing["id"])
                vlm_val = 0 if clear_vlm_flag else int(existing["needs_vlm_ocr"])
                conn.execute(
                    "UPDATE pages SET text = ?, embedding_blob = ?, needs_vlm_ocr = ?, text_source = ? WHERE id = ?",
                    (text, blob, vlm_val, effective_source, page_id),
                )
            else:
                vlm_val = 0 if clear_vlm_flag else 1
                cur = conn.execute(
                    "INSERT INTO pages (doc_id, page_num, text, blocks_json, embedding_blob, needs_vlm_ocr, screenshot_path, text_source) VALUES (?, ?, ?, '[]', ?, ?, '', ?)",
                    (doc_id, page_num, text, blob, vlm_val, effective_source),
                )
                page_id = int(cur.lastrowid or 0)

            if self.vec_enabled and page_id:
                conn.execute("DELETE FROM vec_pages WHERE page_id = ?", (page_id,))
                conn.execute("INSERT INTO vec_pages (page_id, embedding) VALUES (?, ?)", (page_id, blob))

            conn.execute("DELETE FROM pages_fts WHERE doc_id = ? AND page_num = ?", (doc_id, page_num))
            conn.execute("INSERT INTO pages_fts (doc_id, page_num, filename, topic, content) VALUES (?, ?, ?, ?, ?)", (doc_id, page_num, filename, topic, text))
            if self.trigram_enabled:
                conn.execute("DELETE FROM pages_fts_trigram WHERE doc_id = ? AND page_num = ?", (doc_id, page_num))
                conn.execute(
                    "INSERT INTO pages_fts_trigram (doc_id, page_num, filename, topic, content) VALUES (?, ?, ?, ?, ?)",
                    (doc_id, page_num, filename, topic, text),
                )

            # Re-chunk this page so RAG search finds updated OCR transcription
            old_cids = [r["id"] for r in conn.execute("SELECT id FROM chunks WHERE doc_id = ? AND page_num = ?", (doc_id, page_num)).fetchall()]
            if self.vec_enabled and old_cids:
                ph = ",".join("?" for _ in old_cids)
                conn.execute(f"DELETE FROM vec_chunks WHERE chunk_id IN ({ph})", old_cids)
            conn.execute("DELETE FROM chunks WHERE doc_id = ? AND page_num = ?", (doc_id, page_num))
            conn.execute("DELETE FROM chunks_fts WHERE doc_id = ? AND page_num = ?", (doc_id, page_num))

            for ch, c_emb in zip(new_chunks, c_embs):
                c_blob = serialize_f32(c_emb)
                ccur = conn.execute(
                    "INSERT INTO chunks (doc_id, page_num, chunk_idx, header, text, parent_text, embedding_blob) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (doc_id, page_num, int(ch["chunk_idx"]), ch["header"], ch["text"], ch["parent_text"], c_blob),
                )
                cid = ccur.lastrowid
                conn.execute(
                    "INSERT INTO chunks_fts (doc_id, page_num, chunk_idx, header, content) VALUES (?, ?, ?, ?, ?)",
                    (doc_id, page_num, int(ch["chunk_idx"]), ch["header"], ch["text"]),
                )
                if self.vec_enabled and cid is not None:
                    conn.execute("INSERT INTO vec_chunks (chunk_id, embedding) VALUES (?, ?)", (cid, c_blob))

            conn.execute("DELETE FROM tables_data WHERE doc_id = ? AND page_num = ?", (doc_id, page_num))
            for tbl in tables:
                conn.execute(
                    "INSERT INTO tables_data (doc_id, page_num, table_idx, markdown, csv_text, row_count, col_count) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (doc_id, page_num, int(tbl["table_idx"]), tbl["markdown"], tbl["csv_text"], int(tbl["row_count"]), int(tbl["col_count"])),
                )

            conn.execute("DELETE FROM entities WHERE doc_id = ? AND page_num = ?", (doc_id, page_num))
            for ent in entities:
                conn.execute(
                    "INSERT INTO entities (doc_id, page_num, entity_type, value, normalized_value) VALUES (?, ?, ?, ?, ?)",
                    (doc_id, page_num, ent["entity_type"], ent["value"], ent["normalized_value"]),
                )

            all_pages = conn.execute("SELECT page_num, text, embedding_blob FROM pages WHERE doc_id = ? ORDER BY page_num ASC", (doc_id,)).fetchall()
            outline: list[dict[str, Any]] = []
            md_parts: list[str] = []
            vecs: list[np.ndarray] = []
            for p_row in all_pages:
                p_n = int(p_row["page_num"])
                p_txt = p_row["text"]
                md_parts.append(f"<!-- Page {p_n} -->\n{p_txt}")
                for level, title in extract_markdown_headings(p_txt):
                    outline.append({"level": level, "title": title, "page": p_n})
                if p_row["embedding_blob"]:
                    vecs.append(deserialize_f32(p_row["embedding_blob"]))

            from .security_guard import scan_prompt_injection

            full_md_joined = "\n\n".join(md_parts)
            pi_scan = scan_prompt_injection(full_md_joined)
            pi_risk = str(pi_scan.get("risk") or "")
            pi_signals = list(pi_scan.get("signals") or [])
            c_blob = serialize_f32(_norm_centroid(vecs)) if vecs else blob
            conn.execute(
                "UPDATE documents SET outline_json = ?, page_count = ?, centroid_blob = ?, prompt_injection_risk = ?, updated_at = ? WHERE doc_id = ?",
                (json.dumps(outline, ensure_ascii=False), len(all_pages), c_blob, pi_risk, now, doc_id),
            )
            conn.commit()

        recheck_res = self.recheck_tags(doc_id=doc_id, mark_stale_needs_review=True, actor=actor)
        self.log_history(
            event_type="page_markdown_updated",
            doc_id=doc_id,
            actor=actor,
            details={"page_num": page_num, "tables": len(tables), "clear_vlm_flag": clear_vlm_flag, "prompt_injection_risk": pi_risk},
        )
        return {
            "ok": True,
            "doc_id": doc_id,
            "page_num": page_num,
            "tables_on_page": len(tables),
            "needs_vlm_ocr": not clear_vlm_flag,
            "full_markdown": full_md_joined,
            "prompt_injection_risk": pi_risk,
            "prompt_injection_signals": pi_signals,
            "tags_recheck": recheck_res,
        }

    def preview_tag_rule(
        self,
        *,
        example: str = "",
        regex_pattern: str = "",
        table_column_hints: list[str] | None = None,
        limit: int = 25,
        allow_local_only: bool = True,
    ) -> dict[str, Any]:
        _ = allow_local_only
        pat = (regex_pattern or "").strip()
        if not pat and (example or "").strip():
            pat = build_regex_from_example(example)
        validate_tag_regex(pat)
        hints = [str(h).strip() for h in (table_column_hints or []) if str(h).strip()]
        if not pat and not hints:
            raise ValueError("Укажите пример значения, регулярное выражение или названия колонок таблиц.")
        temp_def = [{"tag_type": "_preview", "label": "Preview", "regex_pattern": pat, "table_column_hints": hints, "is_builtin": False}]
        samples: list[dict[str, Any]] = []
        matched_docs: set[str] = set()
        total_matches = 0
        with self._connect() as conn:
            docs_map = {r["doc_id"]: r["filename"] for r in conn.execute("SELECT doc_id, filename FROM documents").fetchall()}
            pages_all = conn.execute("SELECT doc_id, page_num, text FROM pages ORDER BY doc_id, page_num ASC").fetchall()
            tables_all = conn.execute("SELECT doc_id, page_num, table_idx, markdown, csv_text FROM tables_data").fetchall()
            t_map: dict[tuple[str, int], list[dict[str, Any]]] = {}
            for t in tables_all:
                t_map.setdefault((t["doc_id"], int(t["page_num"])), []).append(dict(t))
            for p in pages_all:
                did = p["doc_id"]
                p_num = int(p["page_num"])
                hits = extract_dynamic_tags_from_page_and_tables(p_num, p["text"], t_map.get((did, p_num), []), temp_def, base_entities=[])
                if hits:
                    matched_docs.add(did)
                    total_matches += len(hits)
                    for h in hits:
                        if len(samples) < limit:
                            samples.append(
                                {
                                    "doc_id": did,
                                    "filename": docs_map.get(did, did),
                                    "page_num": h["page_num"],
                                    "table_idx": h["table_idx"],
                                    "value": h["value"],
                                }
                            )
        return {
            "ok": True,
            "generated_regex": pat,
            "table_column_hints": hints,
            "match_count": total_matches,
            "documents_matched": len(matched_docs),
            "sample_matches": samples,
        }

    def verify_all_document_tags(self, doc_id: str, actor: str = "web_ui_user", allow_local_only: bool = True) -> dict[str, Any]:
        _ = allow_local_only
        now = _utc_now()
        with self._connect() as conn:
            if not conn.execute("SELECT 1 FROM documents WHERE doc_id = ?", (doc_id,)).fetchone():
                return {"ok": False, "error": f"Document {doc_id} not found"}
            cur = conn.execute(
                "UPDATE document_tags SET status = 'verified', verified_by = ?, updated_at = ? WHERE doc_id = ? AND status IN ('auto', 'proposed', 'needs_review')",
                (actor, now, doc_id),
            )
            conn.commit()
            count = int(cur.rowcount or 0)
        self.log_history(event_type="tags_verified_all", doc_id=doc_id, actor=actor, details={"verified_count": count})
        return {"ok": True, "doc_id": doc_id, "verified_count": count}

    def build_registry_rows(self, topic: str | None = None, allow_local_only: bool = True, include_subfolders: bool = True) -> list[dict[str, Any]]:
        _ = allow_local_only
        with self._connect() as conn:
            sql = """
                SELECT doc_id, filename, topic, quality_tier, analysis_status, page_count, summary, archive_path, updated_at,
                       (SELECT COUNT(*) FROM tables_data td WHERE td.doc_id = documents.doc_id) AS table_count
                FROM documents WHERE is_active = 1 AND COALESCE(deleted_at, '') = ''
            """
            params: list[Any] = []
            if topic:
                norm_t, _, _ = normalize_folder_path(topic)
                if include_subfolders:
                    sql += " AND (topic = ? OR topic LIKE ?)"
                    params.extend([norm_t, f"{norm_t}/%"])
                else:
                    sql += " AND topic = ?"
                    params.append(norm_t)
            sql += " ORDER BY updated_at DESC"
            docs = conn.execute(sql, params).fetchall()
            tags_by_doc: dict[str, list[sqlite3.Row]] = {}
            for tg in conn.execute("SELECT doc_id, tag_type, value FROM document_tags WHERE status != 'rejected' ORDER BY tag_type, page_num").fetchall():
                tags_by_doc.setdefault(tg["doc_id"], []).append(tg)

            rows_out: list[dict[str, Any]] = []
            known = {"date", "doc_number", "counterparty", "inn", "phone", "money", "sku"}
            for d in docs:
                did = d["doc_id"]
                buckets: dict[str, list[str]] = {}
                for t in tags_by_doc.get(did, []):
                    vals = buckets.setdefault(t["tag_type"], [])
                    if t["value"] not in vals:
                        vals.append(t["value"])
                other_parts = [f"{k}: {', '.join(v)}" for k, v in buckets.items() if k not in known]
                rows_out.append(
                    {
                        "doc_id": did,
                        "filename": d["filename"],
                        "topic": d["topic"],
                        "quality_tier": d["quality_tier"],
                        "analysis_status": d["analysis_status"] or "raw",
                        "page_count": int(d["page_count"]),
                        "table_count": int(d["table_count"]),
                        "dates": "; ".join(buckets.get("date", [])),
                        "doc_numbers": "; ".join(buckets.get("doc_number", [])),
                        "counterparties": "; ".join(buckets.get("counterparty", [])),
                        "inns": "; ".join(buckets.get("inn", [])),
                        "phones": "; ".join(buckets.get("phone", [])),
                        "amounts": "; ".join(buckets.get("money", [])),
                        "skus": "; ".join(buckets.get("sku", [])),
                        "other_tags": " | ".join(other_parts),
                        "summary": d["summary"],
                        "archive_path": d["archive_path"],
                    }
                )
            return rows_out

    # ------------------------------------------------------------------
    # Integrity, Reconcile & Encrypted Artifact Verification
    # ------------------------------------------------------------------

    @staticmethod
    def _artifact_exists(target: Path, *, may_be_encrypted: bool) -> bool:
        if target.is_file():
            return True
        if may_be_encrypted and target.with_name(target.name + ".enc").is_file():
            return True
        return False

    def check_integrity(self, root_dir: Path | None = None, *, encrypt_vault: bool | None = None) -> dict[str, Any]:
        with self._connect() as conn:
            integ = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
            fk_rows = conn.execute("PRAGMA foreign_key_check").fetchall()
            docs_cnt = int(conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0])
            pages_cnt = int(conn.execute("SELECT COUNT(*) FROM pages").fetchone()[0])
            fts_cnt = int(conn.execute("SELECT COUNT(*) FROM pages_fts").fetchone()[0])
            tri_cnt = int(conn.execute("SELECT COUNT(*) FROM pages_fts_trigram").fetchone()[0]) if self.trigram_enabled else pages_cnt
            vec_cnt = int(conn.execute("SELECT COUNT(*) FROM vec_pages").fetchone()[0]) if self.vec_enabled else None

            missing_files: list[str] = []
            if root_dir is not None:
                root_res = root_dir.resolve()
                enc_mode = (self._session() is not None) if encrypt_vault is None else bool(encrypt_vault)
                for row in conn.execute("SELECT doc_id, filename, archive_path, md_path, json_path FROM documents").fetchall():
                    for key in ("archive_path", "md_path", "json_path"):
                        rel = _portable_rel_str(row[key] or "")
                        if not rel:
                            continue
                        p = Path(rel)
                        target = p if p.is_absolute() else (root_res / p).resolve()
                        check_enc = key in {"md_path", "json_path"} or enc_mode
                        if not self._artifact_exists(target, may_be_encrypted=check_enc):
                            missing_files.append(f"{row['filename']}:{key}")

                for srow in conn.execute("SELECT doc_id, page_num, screenshot_path FROM pages WHERE screenshot_path != ''").fetchall():
                    rel = _portable_rel_str(srow["screenshot_path"] or "")
                    p = Path(rel)
                    target = p if p.is_absolute() else (root_res / p).resolve()
                    if not self._artifact_exists(target, may_be_encrypted=True):
                        missing_files.append(f"{str(srow['doc_id'])[:8]}:p{srow['page_num']}.png")

        parity_ok = (pages_cnt == fts_cnt) and (not self.trigram_enabled or pages_cnt == tri_cnt) and (vec_cnt is None or vec_cnt == pages_cnt)
        ok = integ == "ok" and len(fk_rows) == 0 and parity_ok and len(missing_files) == 0
        return {
            "ok": ok,
            "integrity_check": integ,
            "fk_violations": len(fk_rows),
            "parity_ok": parity_ok,
            "documents": docs_cnt,
            "pages": pages_cnt,
            "pages_fts": fts_cnt,
            "pages_fts_trigram": tri_cnt,
            "vec_pages": vec_cnt,
            "missing_files": missing_files,
        }

    def reconcile_archive(self, cfg: HarnessConfig) -> dict[str, Any]:
        """Audit & repair DB-vs-filesystem sync across archive/, originals/, parsed/, and folders."""
        root_res = cfg.root_dir.resolve()
        arch_res = cfg.archive_dir.resolve()
        parsed_res = cfg.parsed_dir.resolve()
        now = _utc_now()

        missing_archive: list[dict[str, str]] = []
        missing_original: list[dict[str, str]] = []
        missing_parsed: list[dict[str, str]] = []
        tracked_archive_files: set[Path] = set()
        tracked_doc_ids: set[str] = set()
        repaired_paths = 0
        folders_synced = 0

        with self._connect() as conn:
            docs = conn.execute(
                "SELECT doc_id, filename, topic, archive_path, original_path, md_path, json_path FROM documents"
            ).fetchall()
            for r in docs:
                did = r["doc_id"]
                tracked_doc_ids.add(did)
                norm_t, _, _ = normalize_folder_path(r["topic"] or cfg.default_topic)
                if not conn.execute("SELECT 1 FROM folders WHERE path = ?", (norm_t,)).fetchone():
                    self._ensure_folder_in_conn(conn, norm_t, created_by="reconcile", now=now)
                    folders_synced += 1

                arch_rel = _portable_rel_str(r["archive_path"] or "")
                arch_abs = (root_res / arch_rel).resolve() if arch_rel else Path("")
                if not arch_abs or not arch_abs.is_file():
                    # Try finding file by filename or doc_id prefix in archive/
                    found: Path | None = None
                    if arch_res.is_dir():
                        cand = next((p for p in arch_res.rglob(r["filename"]) if p.is_file() and "_duplicates" not in p.parts), None)
                        if cand is None:
                            cand = next((p for p in arch_res.rglob(f"*{did[:8]}*") if p.is_file()), None)
                        if cand is not None:
                            found = cand.resolve()
                    if found is not None:
                        new_rel = found.relative_to(root_res).as_posix()
                        conn.execute("UPDATE documents SET archive_path = ?, updated_at = ? WHERE doc_id = ?", (new_rel, now, did))
                        tracked_archive_files.add(found)
                        repaired_paths += 1
                    else:
                        missing_archive.append({"doc_id": did, "filename": r["filename"], "expected": arch_rel})
                else:
                    tracked_archive_files.add(arch_abs)

                orig_rel = _portable_rel_str(r["original_path"] or "")
                if orig_rel:
                    orig_abs = (root_res / orig_rel).resolve()
                    if not orig_abs.is_file():
                        missing_original.append({"doc_id": did, "filename": r["filename"], "expected": orig_rel})

                for key in ("md_path", "json_path"):
                    prel = _portable_rel_str(r[key] or "")
                    if prel:
                        pabs = (root_res / prel).resolve()
                        if not self._artifact_exists(pabs, may_be_encrypted=True):
                            missing_parsed.append({"doc_id": did, "field": key, "expected": prel})
            conn.commit()

        orphan_archive: list[str] = []
        if arch_res.is_dir():
            for f in arch_res.rglob("*"):
                if not f.is_file():
                    continue
                if "_duplicates" in f.parts or f.name.startswith("."):
                    continue
                if f.resolve() not in tracked_archive_files:
                    orphan_archive.append(f.relative_to(root_res).as_posix())

        orphan_parsed: list[str] = []
        if parsed_res.is_dir():
            for f in parsed_res.iterdir():
                if not f.is_file() or f.name.startswith("."):
                    continue
                base_name = f.name[:-4] if f.name.endswith(".enc") else f.name
                stem_id = Path(base_name).stem.split("_p")[0]
                if stem_id and len(stem_id) >= 32 and stem_id not in tracked_doc_ids:
                    orphan_parsed.append(f.name)

        integrity = self.check_integrity(cfg.root_dir, encrypt_vault=cfg.encrypt_vault)
        return {
            "ok": len(missing_archive) == 0 and bool(integrity.get("ok")),
            "documents_checked": len(tracked_doc_ids),
            "repaired_paths": repaired_paths,
            "folders_synced": folders_synced,
            "missing_archive": missing_archive,
            "missing_original": missing_original,
            "missing_parsed": missing_parsed,
            "orphan_archive_files": orphan_archive,
            "orphan_parsed_files": orphan_parsed,
            "integrity": integrity,
        }

    # ------------------------------------------------------------------
    # Knowledge Graph Visualization Data & Bulk Export Helper
    # ------------------------------------------------------------------

    def get_graph_data(
        self,
        *,
        topic: str | None = None,
        include_subfolders: bool = True,
        relation_type: str | None = None,
        allow_local_only: bool = True,
        limit_nodes: int = 120,
        include_entities: bool = False,
        include_topics: bool = False,
        hide_semantic: bool = False,
        include_proposed: bool = False,
        status_filter: str | None = None,
    ) -> dict[str, Any]:
        """Build multi-layer nodes and deduplicated edges respecting relation verification status."""
        _ = allow_local_only
        with self._connect() as conn:
            sql = """
                SELECT doc_id, filename, original_filename, COALESCE(display_title, '') AS display_title,
                       COALESCE(is_standalone, 0) AS is_standalone,
                       doc_date, doc_type, updated_at,
                       topic, summary, page_count, quality_tier,
                       analysis_status, recheck_requested, is_active, superseded_by
                FROM documents WHERE COALESCE(deleted_at, '') = ''
            """
            params: list[Any] = []
            if topic:
                norm_t, _, _ = normalize_folder_path(topic)
                if include_subfolders:
                    sql += " AND (topic = ? OR topic LIKE ?)"
                    params.extend([norm_t, f"{norm_t}/%"])
                else:
                    sql += " AND topic = ?"
                    params.append(norm_t)
            sql += " ORDER BY is_active DESC, updated_at DESC LIMIT ?"
            params.append(max(1, int(limit_nodes)))
            doc_rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
            node_ids = {r["doc_id"] for r in doc_rows}
            by_id = {r["doc_id"]: r for r in doc_rows}

            rel_rows: list[Any] = []
            mem_counts: dict[str, int] = {}
            ev_counts: dict[str, int] = {}
            ent_counts: dict[str, int] = {}
            tag_counts: dict[str, int] = {}
            tbl_counts: dict[str, int] = {}
            todo_counts: dict[str, int] = {}
            ent_tag_rows: list[sqlite3.Row] = []
            tag_labels: dict[str, str] = {}

            if node_ids:
                id_list = list(node_ids)
                if len(id_list) <= 450:
                    ph = ",".join("?" for _ in id_list)
                    rel_rows = conn.execute(
                        f"""
                        SELECT id, source_doc_id, target_doc_id, relation_type, shared_value, confidence,
                               COALESCE(status, 'auto') AS status, COALESCE(source, 'system') AS source,
                               COALESCE(verified_by, '') AS verified_by, COALESCE(evidence_note, '') AS evidence_note
                        FROM relations
                        WHERE source_doc_id IN ({ph}) AND target_doc_id IN ({ph})
                          AND COALESCE(status, 'auto') != 'rejected'
                        ORDER BY id ASC
                        """,
                        [*id_list, *id_list],
                    ).fetchall()
                else:
                    for idx in range(0, len(id_list), 400):
                        batch = id_list[idx : idx + 400]
                        bph = ",".join("?" for _ in batch)
                        rel_rows.extend(
                            conn.execute(
                                f"""
                                SELECT id, source_doc_id, target_doc_id, relation_type, shared_value, confidence,
                                       COALESCE(status, 'auto') AS status, COALESCE(source, 'system') AS source,
                                       COALESCE(verified_by, '') AS verified_by, COALESCE(evidence_note, '') AS evidence_note
                                FROM relations
                                WHERE source_doc_id IN ({bph}) AND COALESCE(status, 'auto') != 'rejected'
                                ORDER BY id ASC
                                """,
                                batch,
                            ).fetchall()
                        )

                def _count_by_ids(table: str, extra: str = "") -> dict[str, int]:
                    res: dict[str, int] = {}
                    tail = f" AND {extra}" if extra else ""
                    for idx in range(0, len(id_list), 400):
                        batch = id_list[idx : idx + 400]
                        bph = ",".join("?" for _ in batch)
                        for r in conn.execute(
                            f"SELECT doc_id, COUNT(*) AS c FROM {table} WHERE doc_id IN ({bph}){tail} GROUP BY doc_id",
                            batch,
                        ).fetchall():
                            res[r["doc_id"]] = res.get(r["doc_id"], 0) + int(r["c"])
                    return res

                mem_counts = _count_by_ids("memory_log")
                ev_counts = _count_by_ids("events")
                ent_counts = _count_by_ids("entities")
                tag_counts = _count_by_ids("document_tags", "status != 'rejected'")
                tbl_counts = _count_by_ids("tables_data")
                todo_counts = _count_by_ids("todo_items", "done = 0")

                if include_entities:
                    tag_labels = {r["tag_type"]: str(r["label"]) for r in conn.execute("SELECT tag_type, label FROM tag_definitions").fetchall()}
                    for idx in range(0, len(id_list), 400):
                        batch = id_list[idx : idx + 400]
                        bph = ",".join("?" for _ in batch)
                        ent_tag_rows.extend(
                            conn.execute(
                                f"""
                                SELECT DISTINCT doc_id, tag_type, value, normalized_value
                                FROM document_tags
                                WHERE doc_id IN ({bph}) AND status != 'rejected'
                                  AND tag_type IN ('inn','phone','email','iban','doc_number','counterparty','organization','person','case_number','tax_id_eu','cadastral_number','sku','project_code')
                                ORDER BY doc_id, tag_type
                                """,
                                batch,
                            ).fetchall()
                        )
            raw_relations_total = len(rel_rows)

        directed_types = {"supersedes", "has_attachment", "attachment_of"}
        seen: set[tuple[str, str, str, str]] = set()
        edges: list[dict[str, Any]] = []
        rel_types_all: set[str] = set()
        degree: dict[str, int] = {did: 0 for did in node_ids}
        edge_breakdown: dict[str, int] = {}
        proposed_hidden = 0

        for r in rel_rows:
            src, dst = r["source_doc_id"], r["target_doc_id"]
            if src not in node_ids or dst not in node_ids or src == dst:
                continue
            rstatus = str(r["status"] or "auto")
            rtype = str(r["relation_type"])
            sval = str(r["shared_value"] or "")
            if rtype == "attachment_of":
                src, dst, rtype = dst, src, "has_attachment"

            if rstatus == "proposed":
                proposed_hidden += 1
                if not include_proposed and status_filter != "proposed":
                    continue
            if status_filter in {"verified", "auto", "proposed"} and rstatus != status_filter:
                continue

            rel_types_all.add(rtype)
            if hide_semantic and rtype == "semantic_similar":
                continue
            if relation_type and rtype != relation_type:
                continue
            if rtype in directed_types:
                key, u, v = (src, dst, rtype, sval), src, dst
            else:
                a, b = (src, dst) if src <= dst else (dst, src)
                key, u, v = (a, b, rtype, sval), a, b
            if key in seen:
                continue
            seen.add(key)
            degree[u] = degree.get(u, 0) + 1
            degree[v] = degree.get(v, 0) + 1
            cat, rlabel = _classify_relation(rtype)
            edge_breakdown[cat] = edge_breakdown.get(cat, 0) + 1
            edges.append(
                {
                    "relation_id": r["id"],
                    "source": u,
                    "target": v,
                    "source_filename": by_id[u]["filename"],
                    "target_filename": by_id[v]["filename"],
                    "relation_type": rtype,
                    "relation_label": rlabel,
                    "category": cat,
                    "shared_value": sval,
                    "directed": rtype in directed_types,
                    "confidence": float(r["confidence"]),
                    "status": rstatus,
                    "source_kind": r["source"],
                    "verified_by": r["verified_by"],
                    "evidence_note": r["evidence_note"],
                }
            )

        nodes: list[dict[str, Any]] = [
            {
                "id": r["doc_id"],
                "node_type": "document",
                "label": r["filename"],
                "display_title": str(r.get("display_title") or ""),
                "is_standalone": bool(int(r.get("is_standalone") or 0)),
                "filename": r["filename"],
                "original_filename": r["original_filename"] or "",
                "doc_date": r["doc_date"] or "",
                "doc_type": r["doc_type"] or "document",
                "updated_at": r["updated_at"] or "",
                "topic": r["topic"],
                "summary": r["summary"],
                "page_count": int(r["page_count"]),
                "quality_tier": r["quality_tier"],
                "analysis_status": r["analysis_status"] or "raw",
                "recheck_requested": bool(r["recheck_requested"]),
                "is_active": bool(r["is_active"]),
                "superseded_by": r["superseded_by"] or "",
                "privacy_level": "standard",
                "degree": degree.get(r["doc_id"], 0),
                "memory_count": mem_counts.get(r["doc_id"], 0),
                "event_count": ev_counts.get(r["doc_id"], 0),
                "entity_count": ent_counts.get(r["doc_id"], 0),
                "tag_count": tag_counts.get(r["doc_id"], 0),
                "table_count": tbl_counts.get(r["doc_id"], 0),
                "todo_count": todo_counts.get(r["doc_id"], 0),
            }
            for r in doc_rows
        ]

        entity_nodes_count = 0
        if include_entities and ent_tag_rows:
            ent_buckets: dict[tuple[str, str], dict[str, Any]] = {}
            for er in ent_tag_rows:
                ttype = str(er["tag_type"])
                norm = str(er["normalized_value"] or "").strip()
                val = str(er["value"] or "").strip()
                if not norm or len(norm) < 3:
                    continue
                b = ent_buckets.setdefault((ttype, norm), {"tag_type": ttype, "value": val, "norm": norm, "docs": []})
                if er["doc_id"] not in b["docs"]:
                    b["docs"].append(er["doc_id"])
            priority_types = {"inn": 0, "phone": 1, "doc_number": 2, "iban": 3, "email": 4, "counterparty": 5}
            for b in sorted(ent_buckets.values(), key=lambda x: (-len(x["docs"]), priority_types.get(x["tag_type"], 9), x["value"]))[:40]:
                ent_id = f"ent:{b['tag_type']}:{b['norm']}"
                tlabel = tag_labels.get(b["tag_type"], b["tag_type"])
                nodes.append(
                    {
                        "id": ent_id,
                        "node_type": "entity",
                        "label": f"{tlabel}: {b['value']}",
                        "filename": b["value"],
                        "original_filename": "",
                        "doc_date": "",
                        "doc_type": "",
                        "updated_at": "",
                        "topic": tlabel,
                        "summary": f"Реквизит «{b['value']}» встречается в {len(b['docs'])} док.",
                        "page_count": 0,
                        "quality_tier": b["tag_type"],
                        "analysis_status": "verified_agent",
                        "is_active": True,
                        "superseded_by": "",
                        "privacy_level": "standard",
                        "degree": len(b["docs"]),
                        "memory_count": 0,
                        "event_count": 0,
                        "entity_count": len(b["docs"]),
                        "tag_count": len(b["docs"]),
                        "table_count": 0,
                        "todo_count": 0,
                    }
                )
                entity_nodes_count += 1
                for did in b["docs"]:
                    edges.append(
                        {
                            "relation_id": 0,
                            "source": did,
                            "target": ent_id,
                            "source_filename": by_id[did]["filename"],
                            "target_filename": b["value"],
                            "relation_type": "entity_hub",
                            "relation_label": tlabel,
                            "category": "entity_hub",
                            "shared_value": b["value"],
                            "directed": False,
                            "confidence": 1.0,
                            "status": "auto",
                            "source_kind": "tag_hub",
                            "verified_by": "",
                            "evidence_note": "",
                        }
                    )
                    edge_breakdown["entity_hub"] = edge_breakdown.get("entity_hub", 0) + 1

        topic_nodes_count = 0
        if include_topics and doc_rows:
            topics_map: dict[str, list[dict[str, Any]]] = {}
            for r in doc_rows:
                topics_map.setdefault(str(r["topic"] or "Разное"), []).append(r)
            for tname, tdocs in sorted(topics_map.items()):
                tid = f"topic:{tname}"
                nodes.append(
                    {
                        "id": tid,
                        "node_type": "topic",
                        "label": tname,
                        "filename": tname,
                        "original_filename": "",
                        "doc_date": "",
                        "doc_type": "",
                        "updated_at": "",
                        "topic": tname,
                        "summary": f"Тематический раздел: {len(tdocs)} док.",
                        "page_count": sum(int(d["page_count"]) for d in tdocs),
                        "quality_tier": "topic",
                        "analysis_status": "verified_agent",
                        "is_active": True,
                        "superseded_by": "",
                        "privacy_level": "standard",
                        "degree": len(tdocs),
                        "memory_count": 0,
                        "event_count": 0,
                        "entity_count": 0,
                        "tag_count": 0,
                        "table_count": 0,
                        "todo_count": 0,
                    }
                )
                topic_nodes_count += 1
                for d in tdocs:
                    edges.append(
                        {
                            "relation_id": 0,
                            "source": d["doc_id"],
                            "target": tid,
                            "source_filename": d["filename"],
                            "target_filename": tname,
                            "relation_type": "topic_hub",
                            "relation_label": "Раздел темы",
                            "category": "topic_hub",
                            "shared_value": tname,
                            "directed": False,
                            "confidence": 1.0,
                            "status": "auto",
                            "source_kind": "topic_hub",
                            "verified_by": "",
                            "evidence_note": "",
                        }
                    )
                    edge_breakdown["topic_hub"] = edge_breakdown.get("topic_hub", 0) + 1

        return {
            "nodes": nodes,
            "edges": edges,
            "relation_types": sorted(rel_types_all),
            "edge_breakdown": edge_breakdown,
            "node_count": len(nodes),
            "doc_node_count": len(doc_rows),
            "entity_node_count": entity_nodes_count,
            "topic_node_count": topic_nodes_count,
            "edge_count": len(edges),
            "raw_relations_total": raw_relations_total,
            "proposed_edge_count": proposed_hidden,
        }

    def get_bulk_export_data(self, limit: int | None = None) -> dict[str, Any]:
        """Fetch documents, tags, relations, memories, notebooks, and todos in <=6 SQL queries for fast Obsidian export."""
        with self._connect() as conn:
            doc_sql = "SELECT doc_id, filename, original_filename, topic, summary, page_count, quality_tier, analysis_status, is_active, md_path, updated_at FROM documents ORDER BY updated_at DESC"
            doc_params: tuple[Any, ...] = ()
            if limit is not None:
                doc_sql += " LIMIT ?"
                doc_params = (max(1, int(limit)),)
            docs = [dict(r) for r in conn.execute(doc_sql, doc_params).fetchall()]
            tags_by_doc: dict[str, list[dict[str, Any]]] = {}
            for t in conn.execute(
                """
                SELECT t.doc_id, t.tag_type, COALESCE(td.label, t.tag_type) AS label, t.value, t.normalized_value, t.status
                FROM document_tags t LEFT JOIN tag_definitions td ON td.tag_type = t.tag_type
                WHERE t.status != 'rejected'
                ORDER BY t.doc_id, t.tag_type
                """
            ).fetchall():
                tags_by_doc.setdefault(t["doc_id"], []).append(dict(t))

            rels_by_doc: dict[str, list[dict[str, Any]]] = {}
            for r in conn.execute(
                """
                SELECT r.source_doc_id, r.target_doc_id, d.filename AS target_filename, r.relation_type, r.shared_value,
                       COALESCE(r.status, 'auto') AS status
                FROM relations r
                JOIN documents d ON d.doc_id = r.target_doc_id
                WHERE COALESCE(r.status, 'auto') != 'rejected'
                ORDER BY r.source_doc_id, COALESCE(r.status, 'auto') = 'verified' DESC
                """
            ).fetchall():
                rels_by_doc.setdefault(r["source_doc_id"], []).append(dict(r))

            memories = [
                dict(r)
                for r in conn.execute("SELECT id, topic, doc_id, fact, author_agent, created_at FROM memory_log ORDER BY id DESC").fetchall()
            ]
            notebooks = [
                dict(r)
                for r in conn.execute(
                    "SELECT n.*, COALESCE(d.filename, '') AS doc_filename FROM notebooks n LEFT JOIN documents d ON d.doc_id = n.doc_id ORDER BY n.pinned DESC, n.updated_at DESC"
                ).fetchall()
            ]
            todos = [
                dict(r)
                for r in conn.execute(
                    "SELECT t.*, COALESCE(d.filename, '') AS doc_filename FROM todo_items t LEFT JOIN documents d ON d.doc_id = t.doc_id ORDER BY t.done ASC, t.due_date ASC"
                ).fetchall()
            ]
        return {
            "documents": docs,
            "tags_by_doc": tags_by_doc,
            "rels_by_doc": rels_by_doc,
            "memories": memories,
            "notebooks": notebooks,
            "todos": todos,
        }

    def get_bulk_pages_text(self, doc_ids: list[str]) -> dict[str, str]:
        """Batch-fetch assembled page markdown text per doc_id directly from SQLite pages table."""
        clean_ids = list(dict.fromkeys(str(did).strip() for did in doc_ids if str(did).strip()))
        if not clean_ids:
            return {}
        parts_by_doc: dict[str, list[str]] = {}
        with self._connect() as conn:
            for idx in range(0, len(clean_ids), 200):
                batch = clean_ids[idx : idx + 200]
                ph = ",".join("?" for _ in batch)
                for r in conn.execute(
                    f"SELECT doc_id, page_num, text FROM pages WHERE doc_id IN ({ph}) ORDER BY doc_id, page_num ASC",
                    batch,
                ).fetchall():
                    parts_by_doc.setdefault(r["doc_id"], []).append(
                        f"<!-- Page {int(r['page_num'])} -->\n{r['text'] or ''}"
                    )
        return {did: "\n\n".join(parts) for did, parts in parts_by_doc.items()}

    def get_doc_paths_map(self, doc_ids: list[str]) -> dict[str, dict[str, Any]]:
        clean_ids = list(dict.fromkeys(str(did).strip() for did in doc_ids if str(did).strip()))
        if not clean_ids:
            return {}
        out: dict[str, dict[str, Any]] = {}
        with self._connect() as conn:
            for idx in range(0, len(clean_ids), 200):
                batch = clean_ids[idx : idx + 200]
                ph = ",".join("?" for _ in batch)
                for r in conn.execute(
                    f"""
                    SELECT doc_id, filename, original_filename, archive_path, original_path, doc_type, topic, doc_date, analysis_status
                    FROM documents WHERE doc_id IN ({ph})
                    """,
                    batch,
                ).fetchall():
                    d = dict(r)
                    d["privacy_level"] = "standard"
                    out[r["doc_id"]] = d
        return out

    def prune_non_vlm_screenshots(self, root_dir: Path, parsed_dir: Path | None = None) -> dict[str, Any]:
        root_res = root_dir.resolve()
        parsed_res = (parsed_dir or (root_res / "data" / "parsed")).resolve()
        deleted_files = 0
        cleared_rows = 0
        kept_vlm = 0
        freed_bytes = 0

        with self._connect() as conn:
            keep_abs: set[Path] = set()
            for r in conn.execute("SELECT screenshot_path FROM pages WHERE needs_vlm_ocr = 1 AND screenshot_path != ''").fetchall():
                rel = _portable_rel_str(r["screenshot_path"] or "")
                if rel:
                    p = Path(rel)
                    abs_p = (p if p.is_absolute() else (root_res / p)).resolve()
                    keep_abs.add(abs_p)
                    keep_abs.add(abs_p.with_name(abs_p.name + ".enc"))
            kept_vlm = len(keep_abs) // 2

            for r in conn.execute("SELECT id, screenshot_path FROM pages WHERE needs_vlm_ocr = 0 AND screenshot_path != ''").fetchall():
                rel = _portable_rel_str(r["screenshot_path"] or "")
                if rel:
                    p = Path(rel)
                    base_target = (p if p.is_absolute() else (root_res / p)).resolve()
                    for cand in (base_target, base_target.with_name(base_target.name + ".enc")):
                        if cand.is_relative_to(parsed_res) and cand.is_file() and cand not in keep_abs:
                            try:
                                freed_bytes += cand.stat().st_size
                                cand.unlink(missing_ok=True)
                                deleted_files += 1
                            except OSError:
                                pass
                conn.execute("UPDATE pages SET screenshot_path = '' WHERE id = ?", (int(r["id"]),))
                cleared_rows += 1
            conn.commit()

        if parsed_res.is_dir():
            for png in list(parsed_res.glob("*_p*.png")) + list(parsed_res.glob("*_p*.png.enc")):
                if png.resolve() not in keep_abs:
                    try:
                        freed_bytes += png.stat().st_size
                        png.unlink(missing_ok=True)
                        deleted_files += 1
                    except OSError:
                        pass

        self.log_history(event_type="screenshots_pruned", actor="maintenance", details={"deleted_files": deleted_files, "cleared_rows": cleared_rows, "kept_vlm": kept_vlm})
        return {"ok": True, "deleted_files": deleted_files, "cleared_rows": cleared_rows, "kept_vlm_screenshots": kept_vlm, "freed_bytes": freed_bytes}

    # ------------------------------------------------------------------
    # To-Dos & Notebooks
    # ------------------------------------------------------------------

    def add_todo(
        self,
        *,
        title: str,
        priority: str = "normal",
        due_date: str = "",
        topic: str = "Задачи",
        notes: str = "",
        doc_id: str = "",
        notebook_id: int = 0,
        privacy_level: str = "standard",
        created_by: str = "user",
        allow_local_only: bool = True,
    ) -> dict[str, Any]:
        _ = (privacy_level, allow_local_only)
        clean_title = (title or "").strip()
        if not clean_title:
            raise ValueError("Название задачи не может быть пустым")
        if priority not in {"low", "normal", "high"}:
            priority = "normal"
        now = _utc_now()
        clean_doc_id = (doc_id or "").strip()
        nb_id = int(notebook_id or 0)
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO todo_items
                (title, done, priority, due_date, topic, notes, doc_id, notebook_id, privacy_level, created_by, completed_at, created_at, updated_at)
                VALUES (?, 0, ?, ?, ?, ?, ?, ?, 'standard', ?, '', ?, ?)
                """,
                (clean_title, priority, (due_date or "").strip(), (topic or "Задачи").strip(), (notes or "").strip(), clean_doc_id, nb_id, created_by, now, now),
            )
            todo_id = int(cur.lastrowid or 0)
            conn.commit()
            row = conn.execute(
                "SELECT t.*, COALESCE(d.filename, '') AS doc_filename FROM todo_items t LEFT JOIN documents d ON d.doc_id = t.doc_id WHERE t.id = ?",
                (todo_id,),
            ).fetchone()
        self.log_history(event_type="todo_created", doc_id=clean_doc_id, actor=created_by, details={"todo_id": todo_id, "title": clean_title[:120]})
        return dict(row) if row else {"id": todo_id, "title": clean_title, "done": 0}

    def list_todos(
        self,
        *,
        done: bool | None = None,
        topic: str | None = None,
        doc_id: str | None = None,
        notebook_id: int | None = None,
        query: str | None = None,
        privacy_level: str | None = None,
        allow_local_only: bool = True,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        _ = (privacy_level, allow_local_only)
        sql = """
            SELECT t.*, COALESCE(d.filename, '') AS doc_filename, COALESCE(n.title, '') AS notebook_title
            FROM todo_items t
            LEFT JOIN documents d ON d.doc_id = t.doc_id
            LEFT JOIN notebooks n ON n.id = t.notebook_id
            WHERE 1=1
        """
        params: list[Any] = []
        if done is not None:
            sql += " AND t.done = ?"
            params.append(1 if done else 0)
        if topic:
            sql += " AND t.topic = ?"
            params.append(topic)
        if doc_id:
            sql += " AND t.doc_id = ?"
            params.append(doc_id)
        if notebook_id:
            sql += " AND t.notebook_id = ?"
            params.append(int(notebook_id))
        if query and query.strip():
            qpat = f"%{query.strip().lower()}%"
            sql += " AND (lower(t.title) LIKE ? OR lower(t.notes) LIKE ?)"
            params.extend([qpat, qpat])
        sql += " ORDER BY t.done ASC, CASE t.priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END, t.due_date ASC, t.updated_at DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def get_todo(self, todo_id: int, *, allow_local_only: bool = True) -> dict[str, Any] | None:
        _ = allow_local_only
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT t.*, COALESCE(d.filename, '') AS doc_filename, COALESCE(n.title, '') AS notebook_title
                FROM todo_items t
                LEFT JOIN documents d ON d.doc_id = t.doc_id
                LEFT JOIN notebooks n ON n.id = t.notebook_id
                WHERE t.id = ?
                """,
                (int(todo_id),),
            ).fetchone()
            return dict(row) if row else None

    def update_todo(
        self,
        todo_id: int,
        *,
        title: str | None = None,
        done: bool | None = None,
        priority: str | None = None,
        due_date: str | None = None,
        topic: str | None = None,
        notes: str | None = None,
        doc_id: str | None = None,
        privacy_level: str | None = None,
        actor: str = "user",
        allow_local_only: bool = True,
    ) -> dict[str, Any]:
        _ = (privacy_level, allow_local_only)
        now = _utc_now()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM todo_items WHERE id = ?", (todo_id,)).fetchone()
            if not row:
                return {"ok": False, "error": f"Задача {todo_id} не найдена"}
            new_title = title.strip() if (title is not None and title.strip()) else row["title"]
            new_done = (1 if done else 0) if done is not None else int(row["done"])
            new_prio = priority if priority in {"low", "normal", "high"} else row["priority"]
            new_due = due_date.strip() if due_date is not None else row["due_date"]
            new_topic = (topic.strip() or "Задачи") if topic is not None else row["topic"]
            new_notes = notes.strip() if notes is not None else row["notes"]
            new_doc_id = doc_id.strip() if doc_id is not None else row["doc_id"]
            completed_at = now if (new_done == 1 and int(row["done"]) == 0) else ("" if new_done == 0 else row["completed_at"])

            conn.execute(
                """
                UPDATE todo_items
                SET title = ?, done = ?, priority = ?, due_date = ?, topic = ?, notes = ?,
                    doc_id = ?, privacy_level = 'standard', completed_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_title, new_done, new_prio, new_due, new_topic, new_notes, new_doc_id, completed_at, now, todo_id),
            )
            conn.commit()
            updated = conn.execute(
                "SELECT t.*, COALESCE(d.filename, '') AS doc_filename FROM todo_items t LEFT JOIN documents d ON d.doc_id = t.doc_id WHERE t.id = ?",
                (todo_id,),
            ).fetchone()
        self.log_history(event_type="todo_updated", doc_id=new_doc_id, actor=actor, details={"todo_id": todo_id, "done": bool(new_done)})
        return {"ok": True, "todo": dict(updated) if updated else {}}

    def delete_todo(self, todo_id: int, *, actor: str = "user", allow_local_only: bool = True) -> dict[str, Any]:
        _ = allow_local_only
        with self._connect() as conn:
            row = conn.execute("SELECT 1 FROM todo_items WHERE id = ?", (todo_id,)).fetchone()
            if not row:
                return {"ok": False, "error": "Задача не найдена"}
            conn.execute("DELETE FROM todo_items WHERE id = ?", (todo_id,))
            conn.commit()
        self.log_history(event_type="todo_deleted", actor=actor, details={"todo_id": todo_id})
        return {"ok": True, "deleted": todo_id}

    def save_notebook(
        self,
        *,
        notebook_id: int | None = None,
        title: str = "",
        topic: str = "Заметки",
        content: str = "",
        append: bool = False,
        doc_id: str = "",
        pinned: bool | None = None,
        privacy_level: str = "standard",
        created_by: str = "user",
        allow_local_only: bool = True,
    ) -> dict[str, Any]:
        _ = (privacy_level, allow_local_only)
        now = _utc_now()
        clean_doc_id = (doc_id or "").strip()
        with self._connect() as conn:
            if notebook_id:
                existing = conn.execute("SELECT * FROM notebooks WHERE id = ?", (int(notebook_id),)).fetchone()
                if not existing:
                    return {"ok": False, "error": f"Блокнот {notebook_id} не найден"}
                new_title = title.strip() or existing["title"]
                new_topic = topic.strip() or existing["topic"]
                if append and content.strip():
                    prev = existing["content"].rstrip()
                    new_content = f"{prev}\n\n{content.strip()}" if prev else content.strip()
                else:
                    new_content = content if content != "" or not append else existing["content"]
                new_doc = clean_doc_id if doc_id != "" else existing["doc_id"]
                new_pinned = (1 if pinned else 0) if pinned is not None else int(existing["pinned"])
                conn.execute(
                    "UPDATE notebooks SET title = ?, topic = ?, content = ?, doc_id = ?, pinned = ?, privacy_level = 'standard', updated_at = ? WHERE id = ?",
                    (new_title, new_topic, new_content, new_doc, new_pinned, now, int(notebook_id)),
                )
                conn.commit()
                nb_id = int(notebook_id)
                ev_type = "notebook_updated"
            else:
                clean_title = (title or "").strip() or "Новый блокнот"
                cur = conn.execute(
                    "INSERT INTO notebooks (title, topic, content, doc_id, pinned, privacy_level, created_by, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'standard', ?, ?, ?)",
                    (clean_title, (topic or "Заметки").strip(), content or "", clean_doc_id, 1 if pinned else 0, created_by, now, now),
                )
                nb_id = int(cur.lastrowid or 0)
                conn.commit()
                ev_type = "notebook_created"
                new_doc = clean_doc_id

            row = conn.execute(
                "SELECT n.*, COALESCE(d.filename, '') AS doc_filename FROM notebooks n LEFT JOIN documents d ON d.doc_id = n.doc_id WHERE n.id = ?",
                (nb_id,),
            ).fetchone()
        self.log_history(event_type=ev_type, doc_id=new_doc, actor=created_by, details={"notebook_id": nb_id})
        return {"ok": True, "notebook": dict(row) if row else {}}

    def list_notebooks(
        self,
        *,
        topic: str | None = None,
        doc_id: str | None = None,
        query: str | None = None,
        privacy_level: str | None = None,
        allow_local_only: bool = True,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        _ = (privacy_level, allow_local_only)
        sql = """
            SELECT n.*, COALESCE(d.filename, '') AS doc_filename
            FROM notebooks n
            LEFT JOIN documents d ON d.doc_id = n.doc_id
            WHERE 1=1
        """
        params: list[Any] = []
        if topic:
            sql += " AND n.topic = ?"
            params.append(topic)
        if doc_id:
            sql += " AND n.doc_id = ?"
            params.append(doc_id)
        if query and query.strip():
            q = f"%{query.strip().lower()}%"
            sql += " AND (lower(n.title) LIKE ? OR lower(n.content) LIKE ?)"
            params.extend([q, q])
        sql += " ORDER BY n.pinned DESC, n.updated_at DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def get_notebook(self, notebook_id: int, *, allow_local_only: bool = True) -> dict[str, Any] | None:
        _ = allow_local_only
        with self._connect() as conn:
            row = conn.execute(
                "SELECT n.*, COALESCE(d.filename, '') AS doc_filename FROM notebooks n LEFT JOIN documents d ON d.doc_id = n.doc_id WHERE n.id = ?",
                (int(notebook_id),),
            ).fetchone()
            return dict(row) if row else None

    def delete_notebook(self, notebook_id: int, *, actor: str = "user", allow_local_only: bool = True) -> dict[str, Any]:
        _ = allow_local_only
        with self._connect() as conn:
            row = conn.execute("SELECT 1 FROM notebooks WHERE id = ?", (int(notebook_id),)).fetchone()
            if not row:
                return {"ok": False, "error": "Блокнот не найден"}
            conn.execute("DELETE FROM notebooks WHERE id = ?", (int(notebook_id),))
            conn.commit()
        self.log_history(event_type="notebook_deleted", actor=actor, details={"notebook_id": notebook_id})
        return {"ok": True, "deleted": notebook_id}

    def _hydrate_dossier_row(self, row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        d = dict(row)
        d["source_doc_ids"] = _parse_json_list(d.get("source_doc_ids_json", "[]"))
        return d

    def upsert_dossier(
        self,
        entity_key: str,
        title: str,
        content: str,
        *,
        topic: str = "Досье",
        source_doc_ids: list[str] | None = None,
        source_hash: str = "",
        created_by: str = "external_agent",
    ) -> dict[str, Any]:
        """Create or update an entity dossier stored in notebooks with kind='dossier'."""
        ek = str(entity_key or "").strip()
        if not ek:
            raise ValueError("entity_key is required")
        now = _utc_now()
        src_ids = list(dict.fromkeys(str(x).strip() for x in (source_doc_ids or []) if str(x).strip()))
        src_json = json.dumps(src_ids, ensure_ascii=False)
        clean_title = str(title or ek).strip()
        clean_topic = str(topic or "Досье").strip()
        clean_hash = str(source_hash or "").strip()
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT id FROM notebooks WHERE kind = 'dossier' AND entity_key = ? LIMIT 1",
                (ek,),
            ).fetchone()
            if existing:
                nb_id = int(existing["id"])
                conn.execute(
                    """
                    UPDATE notebooks
                    SET title = ?, topic = ?, content = ?, source_doc_ids_json = ?,
                        source_hash = ?, created_by = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (clean_title, clean_topic, str(content or ""), src_json, clean_hash, created_by, now, nb_id),
                )
                ev_type = "dossier_updated"
            else:
                cur = conn.execute(
                    """
                    INSERT INTO notebooks (
                        title, topic, content, doc_id, pinned, privacy_level,
                        kind, entity_key, source_doc_ids_json, source_hash,
                        created_by, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 0, 'standard', 'dossier', ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        clean_title,
                        clean_topic,
                        str(content or ""),
                        src_ids[0] if src_ids else "",
                        ek,
                        src_json,
                        clean_hash,
                        created_by,
                        now,
                        now,
                    ),
                )
                nb_id = int(cur.lastrowid or 0)
                ev_type = "dossier_created"
            conn.commit()
            row = conn.execute(
                "SELECT n.*, COALESCE(d.filename, '') AS doc_filename FROM notebooks n LEFT JOIN documents d ON d.doc_id = n.doc_id WHERE n.id = ?",
                (nb_id,),
            ).fetchone()
        self.log_history(event_type=ev_type, actor=created_by, details={"notebook_id": nb_id, "entity_key": ek})
        return {"ok": True, "dossier": self._hydrate_dossier_row(row) if row else {}}

    def list_dossiers(self, limit: int = 100) -> list[dict[str, Any]]:
        """List dossiers stored in notebooks ordered by pin status and recency."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT n.*, COALESCE(d.filename, '') AS doc_filename
                FROM notebooks n
                LEFT JOIN documents d ON d.doc_id = n.doc_id
                WHERE n.kind = 'dossier'
                ORDER BY n.pinned DESC, n.updated_at DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
            return [self._hydrate_dossier_row(r) for r in rows]

    def get_dossier(self, entity_key_or_id: str | int) -> dict[str, Any] | None:
        """Fetch a single dossier by numeric notebook id or entity_key."""
        with self._connect() as conn:
            if isinstance(entity_key_or_id, int) or (
                isinstance(entity_key_or_id, str) and entity_key_or_id.strip().isdigit()
            ):
                row = conn.execute(
                    """
                    SELECT n.*, COALESCE(d.filename, '') AS doc_filename
                    FROM notebooks n
                    LEFT JOIN documents d ON d.doc_id = n.doc_id
                    WHERE n.kind = 'dossier' AND n.id = ?
                    """,
                    (int(entity_key_or_id),),
                ).fetchone()
                if row:
                    return self._hydrate_dossier_row(row)
            key_s = str(entity_key_or_id or "").strip()
            if not key_s:
                return None
            row = conn.execute(
                """
                SELECT n.*, COALESCE(d.filename, '') AS doc_filename
                FROM notebooks n
                LEFT JOIN documents d ON d.doc_id = n.doc_id
                WHERE n.kind = 'dossier' AND n.entity_key = ?
                LIMIT 1
                """,
                (key_s,),
            ).fetchone()
            return self._hydrate_dossier_row(row) if row else None

    def get_tracked_archive_paths(self) -> set[str]:
        """Return normalized POSIX archive_path values for all indexed documents."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT archive_path FROM documents WHERE archive_path IS NOT NULL AND archive_path != ''"
            ).fetchall()
            return {_portable_rel_str(str(r["archive_path"])) for r in rows if str(r["archive_path"] or "").strip()}

    def is_archive_path_tracked(self, rel_path: str) -> bool:
        """Return True when the given portable relative archive path belongs to an indexed document."""
        norm = _portable_rel_str(rel_path)
        if not norm:
            return False
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM documents WHERE archive_path = ? LIMIT 1",
                (norm,),
            ).fetchone()
            return row is not None

    def get_watched_sync_entry(self, rule_id: str, source_path: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM watched_sync_state WHERE rule_id = ? AND source_path = ?",
                (str(rule_id), str(source_path)),
            ).fetchone()
            return dict(row) if row else None

    def upsert_watched_sync_entry(
        self,
        *,
        rule_id: str,
        source_path: str,
        mtime_ns: int,
        size_bytes: int,
        sha256: str,
        doc_id: str = "",
        status: str = "ingested",
    ) -> None:
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO watched_sync_state (rule_id, source_path, mtime_ns, size_bytes, sha256, doc_id, status, synced_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(rule_id, source_path) DO UPDATE SET
                    mtime_ns = excluded.mtime_ns,
                    size_bytes = excluded.size_bytes,
                    sha256 = excluded.sha256,
                    doc_id = excluded.doc_id,
                    status = excluded.status,
                    synced_at = excluded.synced_at
                """,
                (str(rule_id), str(source_path), int(mtime_ns), int(size_bytes), str(sha256), str(doc_id), str(status), now),
            )
            conn.commit()

    def _safe_unlink_doc_artifacts(
        self,
        row: dict[str, Any],
        cfg: Any,
        *,
        delete_archive_files: bool,
        delete_original_files: bool,
    ) -> int:
        """Delete encrypted parsed artifacts and optional open user files within safe Vault roots."""
        removed = 0
        did = str(row.get("doc_id") or "")
        root = cfg.root_dir.resolve()
        parsed_root = cfg.parsed_dir.resolve()
        arch_root = cfg.archive_dir.resolve()
        orig_root = cfg.originals_dir.resolve()

        if did and parsed_root.is_dir():
            for cand in parsed_root.glob(f"{did}*"):
                try:
                    rc = cand.resolve()
                    if not rc.is_relative_to(parsed_root):
                        continue
                    if cand.is_dir():
                        shutil.rmtree(cand, ignore_errors=True)
                    elif cand.is_file():
                        cand.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    pass
            pages_dir = parsed_root / "pages" / did
            if pages_dir.is_dir() and pages_dir.resolve().is_relative_to(parsed_root):
                shutil.rmtree(pages_dir, ignore_errors=True)

        if delete_archive_files and row.get("archive_path"):
            arch_cand = (root / _portable_rel_str(str(row["archive_path"]))).resolve()
            if arch_cand.is_file() and arch_cand.is_relative_to(arch_root):
                try:
                    arch_cand.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    pass

        if delete_original_files and row.get("original_path"):
            orig_cand = (root / _portable_rel_str(str(row["original_path"]))).resolve()
            if orig_cand.is_file() and orig_cand.is_relative_to(orig_root):
                try:
                    orig_cand.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    pass

        return removed

    def soft_delete_documents(
        self,
        doc_ids: list[str],
        *,
        actor: str = "web_ui_user",
    ) -> dict[str, Any]:
        """Move documents into the soft-delete trash by stamping deleted_at without removing files."""
        clean_ids = list(dict.fromkeys(str(d).strip() for d in doc_ids if str(d).strip()))
        if not clean_ids:
            return {"ok": True, "trashed_count": 0, "trashed_ids": []}
        now = _utc_now()
        trashed_ids: list[str] = []
        with self._connect() as conn:
            for idx in range(0, len(clean_ids), _SQL_IN_BATCH):
                batch = clean_ids[idx : idx + _SQL_IN_BATCH]
                ph = ",".join("?" for _ in batch)
                found = conn.execute(
                    f"SELECT doc_id FROM documents WHERE doc_id IN ({ph}) AND COALESCE(deleted_at, '') = ''",
                    batch,
                ).fetchall()
                b_ids = [str(r["doc_id"]) for r in found]
                if not b_ids:
                    continue
                bph = ",".join("?" for _ in b_ids)
                conn.execute(
                    f"UPDATE documents SET deleted_at = ?, updated_at = ? WHERE doc_id IN ({bph})",
                    [now, now, *b_ids],
                )
                trashed_ids.extend(b_ids)
            conn.commit()
        if trashed_ids:
            self.log_history(
                event_type="documents_trashed",
                actor=actor,
                details={"count": len(trashed_ids), "doc_ids": trashed_ids[:20]},
            )
        return {"ok": True, "trashed_count": len(trashed_ids), "trashed_ids": trashed_ids}

    def restore_documents(
        self,
        doc_ids: list[str],
        *,
        actor: str = "web_ui_user",
    ) -> dict[str, Any]:
        """Restore soft-deleted documents from trash back to active archive visibility."""
        clean_ids = list(dict.fromkeys(str(d).strip() for d in doc_ids if str(d).strip()))
        if not clean_ids:
            return {"ok": True, "restored_count": 0, "restored_ids": []}
        now = _utc_now()
        restored_ids: list[str] = []
        with self._connect() as conn:
            for idx in range(0, len(clean_ids), _SQL_IN_BATCH):
                batch = clean_ids[idx : idx + _SQL_IN_BATCH]
                ph = ",".join("?" for _ in batch)
                found = conn.execute(
                    f"SELECT doc_id FROM documents WHERE doc_id IN ({ph}) AND COALESCE(deleted_at, '') != ''",
                    batch,
                ).fetchall()
                b_ids = [str(r["doc_id"]) for r in found]
                if not b_ids:
                    continue
                bph = ",".join("?" for _ in b_ids)
                conn.execute(
                    f"UPDATE documents SET deleted_at = '', updated_at = ? WHERE doc_id IN ({bph})",
                    [now, *b_ids],
                )
                restored_ids.extend(b_ids)
            conn.commit()
        if restored_ids:
            self.log_history(
                event_type="documents_restored",
                actor=actor,
                details={"count": len(restored_ids), "doc_ids": restored_ids[:20]},
            )
        return {"ok": True, "restored_count": len(restored_ids), "restored_ids": restored_ids}

    def list_trashed_documents(self, limit: int = 200) -> list[dict[str, Any]]:
        """Return documents currently in soft-delete trash ordered newest deleted first."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT doc_id, filename, original_filename, topic, page_count, doc_date,
                       deleted_at, archive_path, original_path, is_active, updated_at
                FROM documents
                WHERE COALESCE(deleted_at, '') != ''
                ORDER BY deleted_at DESC, doc_id DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
            return [dict(r) for r in rows]

    def purge_expired_trash(
        self,
        retention_days: int = 30,
        cfg: Any = None,
        delete_archive_files: bool = True,
        delete_original_files: bool = False,
    ) -> dict[str, Any]:
        """Permanently purge trashed documents older than retention_days."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=max(0, int(retention_days)))).isoformat(timespec="seconds")
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT doc_id FROM documents WHERE COALESCE(deleted_at, '') != '' AND deleted_at <= ?",
                (cutoff,),
            ).fetchall()
            expired_ids = [str(r["doc_id"]) for r in rows]
        if not expired_ids:
            return {"ok": True, "deleted_count": 0, "deleted_ids": [], "files_removed": 0}
        return self.delete_documents(
            expired_ids,
            cfg=cfg,
            delete_archive_files=delete_archive_files,
            delete_original_files=delete_original_files,
            actor="trash_gc",
        )

    def purge_trash_documents(
        self,
        *,
        doc_ids: list[str] | None = None,
        purge_all: bool = False,
        retention_days: int = 30,
        cfg: Any = None,
        delete_archive_files: bool = True,
        delete_original_files: bool = False,
        actor: str = "web_ui_user",
    ) -> dict[str, Any]:
        """Permanently delete selected trashed docs, all trashed docs, or expired trashed docs only."""
        if doc_ids:
            clean_ids = list(dict.fromkeys(str(d).strip() for d in doc_ids if str(d).strip()))
            if not clean_ids:
                return {"ok": True, "deleted_count": 0, "deleted_ids": [], "files_removed": 0}
            trashed_ids: list[str] = []
            with self._connect() as conn:
                for idx in range(0, len(clean_ids), _SQL_IN_BATCH):
                    batch = clean_ids[idx : idx + _SQL_IN_BATCH]
                    ph = ",".join("?" for _ in batch)
                    rows = conn.execute(
                        f"SELECT doc_id FROM documents WHERE doc_id IN ({ph}) AND COALESCE(deleted_at, '') != ''",
                        batch,
                    ).fetchall()
                    trashed_ids.extend(str(r["doc_id"]) for r in rows)
            if not trashed_ids:
                return {"ok": True, "deleted_count": 0, "deleted_ids": [], "files_removed": 0}
            return self.delete_documents(
                trashed_ids,
                cfg=cfg,
                delete_archive_files=delete_archive_files,
                delete_original_files=delete_original_files,
                actor=actor,
            )
        if purge_all:
            with self._connect() as conn:
                rows = conn.execute("SELECT doc_id FROM documents WHERE COALESCE(deleted_at, '') != ''").fetchall()
                all_trashed = [str(r["doc_id"]) for r in rows]
            if not all_trashed:
                return {"ok": True, "deleted_count": 0, "deleted_ids": [], "files_removed": 0}
            return self.delete_documents(
                all_trashed,
                cfg=cfg,
                delete_archive_files=delete_archive_files,
                delete_original_files=delete_original_files,
                actor=actor,
            )
        return self.purge_expired_trash(
            retention_days=retention_days,
            cfg=cfg,
            delete_archive_files=delete_archive_files,
            delete_original_files=delete_original_files,
        )

    def delete_documents(
        self,
        doc_ids: list[str],
        *,
        cfg: Any = None,
        delete_archive_files: bool = True,
        delete_original_files: bool = False,
        actor: str = "web_ui_user",
    ) -> dict[str, Any]:
        """Atomically delete documents and all indexed FTS/trigram/vector/relation rows in safe SQL batches."""
        clean_ids = list(dict.fromkeys(str(d).strip() for d in doc_ids if str(d).strip()))
        if not clean_ids:
            return {"ok": True, "deleted_count": 0, "deleted_ids": [], "files_removed": 0}

        rows_to_clean: list[dict[str, Any]] = []
        deleted_ids: list[str] = []
        superseded_affected: list[str] = []
        with self._connect() as conn:
            for idx in range(0, len(clean_ids), _SQL_IN_BATCH):
                batch = clean_ids[idx : idx + _SQL_IN_BATCH]
                ph = ",".join("?" for _ in batch)
                rows = conn.execute(
                    f"SELECT doc_id, filename, archive_path, original_path, md_path, json_path FROM documents WHERE doc_id IN ({ph})",
                    batch,
                ).fetchall()
                for r in rows:
                    rows_to_clean.append(dict(r))
                    deleted_ids.append(str(r["doc_id"]))
            if not deleted_ids:
                return {"ok": True, "deleted_count": 0, "deleted_ids": [], "files_removed": 0}

            deleted_set = set(deleted_ids)
            for idx in range(0, len(deleted_ids), _SQL_IN_BATCH):
                batch = deleted_ids[idx : idx + _SQL_IN_BATCH]
                dph = ",".join("?" for _ in batch)
                for sr in conn.execute(
                    f"SELECT doc_id FROM documents WHERE superseded_by IN ({dph})",
                    batch,
                ).fetchall():
                    sid = str(sr["doc_id"])
                    if sid not in deleted_set:
                        superseded_affected.append(sid)

            for idx in range(0, len(deleted_ids), _SQL_IN_BATCH):
                batch = deleted_ids[idx : idx + _SQL_IN_BATCH]
                dph = ",".join("?" for _ in batch)
                if self.vec_enabled:
                    conn.execute(
                        f"DELETE FROM vec_pages WHERE page_id IN (SELECT id FROM pages WHERE doc_id IN ({dph}))",
                        batch,
                    )
                    conn.execute(
                        f"DELETE FROM vec_chunks WHERE chunk_id IN (SELECT id FROM chunks WHERE doc_id IN ({dph}))",
                        batch,
                    )
                conn.execute(f"DELETE FROM pages_fts WHERE doc_id IN ({dph})", batch)
                if self.trigram_enabled:
                    conn.execute(f"DELETE FROM pages_fts_trigram WHERE doc_id IN ({dph})", batch)
                conn.execute(f"DELETE FROM chunks_fts WHERE doc_id IN ({dph})", batch)
                conn.execute(f"DELETE FROM chunks WHERE doc_id IN ({dph})", batch)
                conn.execute(f"DELETE FROM document_tags WHERE doc_id IN ({dph})", batch)
                conn.execute(f"DELETE FROM tables_data WHERE doc_id IN ({dph})", batch)
                conn.execute(f"DELETE FROM entities WHERE doc_id IN ({dph})", batch)
                conn.execute(f"DELETE FROM relations WHERE source_doc_id IN ({dph})", batch)
                conn.execute(f"DELETE FROM relations WHERE target_doc_id IN ({dph})", batch)
                conn.execute(f"DELETE FROM pages WHERE doc_id IN ({dph})", batch)
                conn.execute(f"DELETE FROM watched_sync_state WHERE doc_id IN ({dph})", batch)
                conn.execute(f"UPDATE memory_log SET doc_id = '' WHERE doc_id IN ({dph})", batch)
                conn.execute(f"UPDATE events SET doc_id = '' WHERE doc_id IN ({dph})", batch)
                conn.execute(f"UPDATE todo_items SET doc_id = '' WHERE doc_id IN ({dph})", batch)
                conn.execute(f"UPDATE notebooks SET doc_id = '' WHERE doc_id IN ({dph})", batch)
                conn.execute(f"UPDATE documents SET superseded_by = '' WHERE superseded_by IN ({dph})", batch)
                conn.execute(f"UPDATE documents SET parent_doc_id = '' WHERE parent_doc_id IN ({dph})", batch)
                conn.execute(f"DELETE FROM documents WHERE doc_id IN ({dph})", batch)

            for old_id in dict.fromkeys(superseded_affected):
                alt_sup = conn.execute(
                    """
                    SELECT r.source_doc_id
                    FROM relations r
                    JOIN documents s ON s.doc_id = r.source_doc_id
                    WHERE r.relation_type = 'supersedes'
                      AND r.target_doc_id = ?
                      AND COALESCE(r.status, 'auto') != 'rejected'
                      AND COALESCE(s.deleted_at, '') = ''
                    ORDER BY s.updated_at DESC, s.doc_id DESC
                    LIMIT 1
                    """,
                    (old_id,),
                ).fetchone()
                if alt_sup:
                    conn.execute(
                        "UPDATE documents SET superseded_by = ?, is_active = 0 WHERE doc_id = ?",
                        (str(alt_sup["source_doc_id"]), old_id),
                    )
                else:
                    conn.execute(
                        "UPDATE documents SET superseded_by = '', is_active = 1 WHERE doc_id = ?",
                        (old_id,),
                    )
            conn.commit()

        files_removed = 0
        if cfg is not None:
            for r in rows_to_clean:
                files_removed += self._safe_unlink_doc_artifacts(
                    r,
                    cfg,
                    delete_archive_files=delete_archive_files,
                    delete_original_files=delete_original_files,
                )

        if cfg is not None and getattr(cfg, "logs_dir", None) is not None:
            log_stage(
                cfg.logs_dir,
                "db",
                "delete_documents",
                "ok",
                details={"count": len(deleted_ids), "files_removed": files_removed},
            )
        self.log_history(
            event_type="documents_deleted",
            actor=actor,
            details={"count": len(deleted_ids), "doc_ids": deleted_ids[:20], "files_removed": files_removed},
        )
        return {
            "ok": True,
            "deleted_count": len(deleted_ids),
            "deleted_ids": deleted_ids,
            "files_removed": files_removed,
        }

    def reset_all_vault_data(
        self,
        cfg: Any,
        *,
        actor: str = "web_ui_user",
        reset_custom_topics: bool = True,
    ) -> dict[str, Any]:
        """Reset documents, graph, memories, tasks, notebooks, and open/parsed files while keeping config & backups."""
        with self._connect() as conn:
            doc_cnt = int(conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0])
            if self.vec_enabled:
                conn.execute("DELETE FROM vec_pages")
                conn.execute("DELETE FROM vec_chunks")
            conn.execute("DELETE FROM pages_fts")
            conn.execute("INSERT INTO pages_fts(pages_fts) VALUES('rebuild')")
            if self.trigram_enabled:
                conn.execute("DELETE FROM pages_fts_trigram")
                conn.execute("INSERT INTO pages_fts_trigram(pages_fts_trigram) VALUES('rebuild')")
            conn.execute("DELETE FROM chunks_fts")
            conn.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('rebuild')")
            for tbl in (
                "chunks",
                "document_tags",
                "tables_data",
                "entities",
                "relations",
                "pages",
                "watched_sync_state",
                "memory_log",
                "events",
                "todo_items",
                "notebooks",
                "documents",
                "folders",
                "intake_log",
                "history_log",
            ):
                conn.execute(f"DELETE FROM {tbl}")
            conn.commit()
            try:
                conn.execute("VACUUM")
            except Exception:
                pass

        for d in (
            cfg.archive_dir,
            cfg.originals_dir,
            cfg.parsed_dir,
            cfg.quarantine_dir,
            cfg.obsidian_export_dir,
            *getattr(cfg, "extra_inbox_dirs", []),
        ):
            if d.is_dir():
                for child in list(d.iterdir()):
                    if child.name in {".gitkeep", ".metadata_never_index"}:
                        continue
                    if child.is_dir():
                        shutil.rmtree(child, ignore_errors=True)
                    else:
                        child.unlink(missing_ok=True)
        if reset_custom_topics and hasattr(cfg, "reset_topics_to_defaults"):
            cfg.reset_topics_to_defaults()
        cfg.ensure_directories()
        self.log_history(event_type="vault_reset", actor=actor, details={"previous_documents": doc_cnt})
        self._close_thread_local_conn()
        self._invalidate_schema_ready()
        return {"ok": True, "previous_documents": doc_cnt}


_ZIP_STORED_EXTS = frozenset(
    {
        ".enc",
        ".zip",
        ".pdf",
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".heic",
        ".heif",
        ".docx",
        ".xlsx",
        ".pptx",
        ".gz",
        ".bz2",
        ".xz",
        ".7z",
    }
)


def create_full_archive_backup(
    cfg: HarnessConfig,
    db: HarnessDB,
    *,
    prefix: str = "full_backup",
) -> dict[str, Any]:
    """Create a verified SQLite backup plus an atomic full-archive ZIP bundle (DB + config + user & parsed files)."""
    clean_prefix = re.sub(r"[^A-Za-z0-9_-]", "_", (prefix or "full_backup").strip()) or "full_backup"
    cfg.backups_dir.mkdir(parents=True, exist_ok=True)

    db_bak: Path | None = None
    if cfg.encrypt_vault:
        sealed = crypto_vault.seal_active_vault_session(
            cfg,
            backups_dir=cfg.backups_dir,
            keep_count=cfg.backup_keep_count,
            backup_prefix=clean_prefix,
        )
        if sealed is not None:
            bpath = str(sealed.get("backup_enc") or "").strip()
            if not bpath:
                raise RuntimeError("Database integrity check failed; full archive backup aborted.")
            db_bak = Path(bpath)
    if db_bak is None:
        passphrase = cfg.resolve_master_key() if cfg.encrypt_vault else ""
        db_bak = db.checkpoint_and_backup(
            cfg.backups_dir,
            keep_count=cfg.backup_keep_count,
            encrypt_passphrase=passphrase,
            prefix=clean_prefix,
        )

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    zip_path = cfg.backups_dir / f"{clean_prefix}_{stamp}.zip"
    idx = 1
    while zip_path.exists():
        zip_path = cfg.backups_dir / f"{clean_prefix}_{stamp}_{idx}.zip"
        idx += 1
    tmp_zip = cfg.backups_dir / f".{zip_path.name}.{os.getpid()}.part"

    files_archived = 0
    manifest = {
        "format": "docvault_full_backup_v1",
        "created_at": _utc_now(),
        "schema_version": int(getattr(db, "schema_version", SCHEMA_VERSION)),
        "encrypted_db": bool(db_bak.name.endswith(".enc")),
        "db_member": f"db/{db_bak.name}",
        "vault_id": str(getattr(cfg, "vault_id", "") or ""),
    }

    try:
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
            zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"))
            db_compress = zipfile.ZIP_STORED if db_bak.name.endswith(".enc") else zipfile.ZIP_DEFLATED
            zf.write(db_bak, arcname=f"db/{db_bak.name}", compress_type=db_compress)
            files_archived += 1

            cfg_file = getattr(cfg, "config_path", None)
            if cfg_file is not None and Path(cfg_file).is_file() and not Path(cfg_file).is_symlink():
                zf.write(Path(cfg_file), arcname="config.toml", compress_type=zipfile.ZIP_DEFLATED)
                files_archived += 1

            tree_roots = [
                ("archive", cfg.archive_dir),
                ("originals", cfg.originals_dir),
                ("parsed", cfg.parsed_dir),
                ("obsidian_vault", cfg.obsidian_export_dir),
            ]
            for label, root_dir in tree_roots:
                if not root_dir.is_dir():
                    continue
                resolved_root = root_dir.resolve()
                for dirpath, dirnames, filenames in os.walk(resolved_root, followlinks=False):
                    # Skip symlinked subdirectories
                    dirnames[:] = [
                        d for d in sorted(dirnames) if not (Path(dirpath) / d).is_symlink()
                    ]
                    for fname in sorted(filenames):
                        if fname in {".DS_Store", "Thumbs.db"} or fname.endswith((".lock", ".part", ".restore_part")):
                            continue
                        fp = Path(dirpath) / fname
                        if fp.is_symlink() or not fp.is_file():
                            continue
                        try:
                            rel = fp.relative_to(resolved_root)
                        except ValueError:
                            continue
                        arcname = f"{label}/{rel.as_posix()}"
                        ctype = zipfile.ZIP_STORED if fp.suffix.lower() in _ZIP_STORED_EXTS else zipfile.ZIP_DEFLATED
                        zf.write(fp, arcname=arcname, compress_type=ctype)
                        files_archived += 1

        os.replace(tmp_zip, zip_path)
        if os.name != "nt":
            try:
                os.chmod(zip_path, 0o600)
            except OSError:
                pass
    except Exception:
        tmp_zip.unlink(missing_ok=True)
        raise

    keep_zips = max(3, int(getattr(cfg, "backup_keep_count", 3) or 3))
    old_zips = sorted(
        cfg.backups_dir.glob(f"{clean_prefix}_*.zip"),
        key=lambda p: (p.stat().st_mtime_ns, p.name),
        reverse=True,
    )
    for old in old_zips[keep_zips:]:
        old.unlink(missing_ok=True)

    return {
        "ok": True,
        "bundle_path": str(zip_path),
        "backup_path": str(db_bak),
        "encrypted": bool(db_bak.name.endswith(".enc")),
        "files_archived": files_archived,
    }
