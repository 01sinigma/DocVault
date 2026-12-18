"""Single-file SQLite database managing documents, FTS5 + trigram, sqlite-vec, entities, relations, memory, history, and backups."""

from __future__ import annotations

import json
import re
import sqlite3
import struct
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np

from .parser import (
    DEFAULT_TAG_DEFINITIONS,
    HEADING_RE,
    build_regex_from_example,
    extract_dynamic_tags_from_page_and_tables,
    extract_entities,
    normalize_tag_value,
    validate_tag_regex,
)

SCHEMA_VERSION = 2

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
    "agent_related": "Связь AI-агента",
    "semantic_similar": "Похожий смысл",
    "near_duplicate_scan": "Похожий скан",
    "entity_hub": "Общий реквизит",
    "topic_hub": "Раздел темы",
}


def _classify_relation(rtype: str) -> tuple[str, str]:
    rt = str(rtype or "")
    label = _RELATION_LABELS.get(rt) or rt.replace("shared_", "Общий ").replace("_", " ")
    if rt in {"has_attachment", "attachment_of"}:
        return "attachment", label
    if rt == "supersedes":
        return "version", label
    if rt in {"wikilink", "agent_related"}:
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


def serialize_f32(vector: np.ndarray | list[float]) -> bytes:
    """Serialize float vector into raw little-endian bytes for sqlite-vec / blob storage."""
    arr = np.asarray(vector, dtype=np.float32)
    return struct.pack(f"{len(arr)}f", *arr.tolist())


def deserialize_f32(blob: bytes) -> np.ndarray:
    """Deserialize raw float32 bytes back into numpy array."""
    count = len(blob) // 4
    return np.array(struct.unpack(f"{count}f", blob), dtype=np.float32)


class HarnessDB:
    """Portable SQLite storage with FTS5 (unicode61 + trigram), sqlite-vec, versioning, privacy, and backups."""

    def __init__(self, db_path: Path, embedding_dim: int = 384) -> None:
        self.db_path = db_path
        self.embedding_dim = embedding_dim
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.vec_enabled = False
        self.trigram_enabled = False
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        try:
            import sqlite_vec

            conn.enable_load_extension(True)
            sqlite_vec.load(conn)
            conn.enable_load_extension(False)
            self.vec_enabled = True
        except Exception:
            self.vec_enabled = False
        return conn

    def _ensure_columns(self, conn: sqlite3.Connection) -> None:
        """Safely migrate existing SQLite databases by adding new columns if missing."""
        doc_cols = {r["name"] for r in conn.execute("PRAGMA table_info(documents)").fetchall()}
        for col_name, col_def in (
            ("parent_doc_id", "TEXT DEFAULT ''"),
            ("superseded_by", "TEXT DEFAULT ''"),
            ("is_active", "INTEGER DEFAULT 1"),
            ("privacy_level", "TEXT DEFAULT 'standard'"),
            ("original_filename", "TEXT DEFAULT ''"),
            ("original_path", "TEXT DEFAULT ''"),
            ("doc_date", "TEXT DEFAULT ''"),
            ("visual_hash", "TEXT DEFAULT ''"),
            ("doc_type", "TEXT DEFAULT 'document'"),
            ("sender", "TEXT DEFAULT ''"),
            ("recipient", "TEXT DEFAULT ''"),
            ("subject", "TEXT DEFAULT ''"),
        ):
            if col_name not in doc_cols:
                conn.execute(f"ALTER TABLE documents ADD COLUMN {col_name} {col_def};")

        page_cols = {r["name"] for r in conn.execute("PRAGMA table_info(pages)").fetchall()}
        for col_name, col_def in (
            ("needs_vlm_ocr", "INTEGER DEFAULT 0"),
            ("screenshot_path", "TEXT DEFAULT ''"),
        ):
            if col_name not in page_cols:
                conn.execute(f"ALTER TABLE pages ADD COLUMN {col_name} {col_def};")

        for tbl_name in ("memory_log", "events", "history_log"):
            cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({tbl_name})").fetchall()}
            if cols and "privacy_level" not in cols:
                conn.execute(f"ALTER TABLE {tbl_name} ADD COLUMN privacy_level TEXT DEFAULT 'standard';")

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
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
                    visual_hash TEXT DEFAULT '',
                    doc_type TEXT DEFAULT 'document',
                    sender TEXT DEFAULT '',
                    recipient TEXT DEFAULT '',
                    subject TEXT DEFAULT '',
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
                    created_at TEXT NOT NULL,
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
                CREATE INDEX IF NOT EXISTS idx_doc_tags_norm ON document_tags(tag_type, normalized_value);
                CREATE INDEX IF NOT EXISTS idx_doc_tags_doc ON document_tags(doc_id);
                CREATE INDEX IF NOT EXISTS idx_doc_tags_status ON document_tags(status);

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
                    UNIQUE(doc_id, page_num, chunk_idx)
                );
                CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(doc_id);

                CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
                    doc_id UNINDEXED,
                    page_num UNINDEXED,
                    chunk_idx UNINDEXED,
                    header,
                    content
                );
                """
            )
            self._ensure_columns(conn)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_docs_date ON documents(doc_date);")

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
                conn.execute(
                    f"""
                    CREATE VIRTUAL TABLE IF NOT EXISTS vec_pages USING vec0(
                        page_id INTEGER PRIMARY KEY,
                        embedding float[{self.embedding_dim}]
                    );
                    """
                )
                conn.execute(
                    f"""
                    CREATE VIRTUAL TABLE IF NOT EXISTS vec_chunks USING vec0(
                        chunk_id INTEGER PRIMARY KEY,
                        embedding float[{self.embedding_dim}]
                    );
                    """
                )
            now = _utc_now()
            for td in DEFAULT_TAG_DEFINITIONS:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO tag_definitions
                    (tag_type, label, description, regex_pattern, table_column_hints_json, link_documents, is_builtin, created_by, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'system', ?, ?)
                    """,
                    (
                        td["tag_type"],
                        td["label"],
                        td.get("description", ""),
                        td.get("regex_pattern", ""),
                        json.dumps(td.get("table_column_hints", []), ensure_ascii=False),
                        1 if td.get("link_documents", True) else 0,
                        1 if td.get("is_builtin", True) else 0,
                        now,
                        now,
                    ),
                )
            self._run_migrations(conn)
            conn.commit()
            self.schema_version = int(conn.execute("PRAGMA user_version").fetchone()[0])

    def _run_migrations(self, conn: sqlite3.Connection) -> None:
        """Apply sequential non-destructive schema migrations using PRAGMA user_version."""
        cur_ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if cur_ver < 1:
            conn.execute("PRAGMA user_version = 1;")
            cur_ver = 1
        if cur_ver < 2:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS notebooks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    topic TEXT NOT NULL DEFAULT 'Заметки',
                    content TEXT NOT NULL DEFAULT '',
                    doc_id TEXT DEFAULT '',
                    pinned INTEGER DEFAULT 0,
                    privacy_level TEXT DEFAULT 'standard',
                    created_by TEXT DEFAULT 'user',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_notebooks_topic ON notebooks(topic, updated_at);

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
                CREATE INDEX IF NOT EXISTS idx_todos_done_due ON todo_items(done, due_date, updated_at);
                CREATE INDEX IF NOT EXISTS idx_todos_doc ON todo_items(doc_id);
                """
            )
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")

    def _is_doc_blocked(self, conn: sqlite3.Connection, doc_id: str, allow_local_only: bool) -> bool:
        if allow_local_only:
            return False
        row = conn.execute("SELECT privacy_level FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
        return bool(row and row["privacy_level"] == "local_only")

    def document_exists(self, doc_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT 1 FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
            return row is not None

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
        visual_hash: str = "",
        doc_type: str = "document",
        sender: str = "",
        recipient: str = "",
        subject: str = "",
    ) -> None:
        now = _utc_now()
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT created_at, superseded_by, is_active, privacy_level, original_filename, original_path, doc_date, visual_hash, doc_type, sender, recipient, subject FROM documents WHERE doc_id = ?",
                (doc_id,),
            ).fetchone()
            created_at = existing["created_at"] if existing else now
            superseded_by = existing["superseded_by"] if existing else ""
            is_active = existing["is_active"] if existing else 1
            final_privacy = existing["privacy_level"] if existing else privacy_level
            final_orig_name = original_filename or (existing["original_filename"] if existing else filename)
            final_orig_path = original_path or (existing["original_path"] if existing else "")
            final_doc_date = doc_date or (existing["doc_date"] if existing else "")
            final_vhash = visual_hash or (existing["visual_hash"] if existing and "visual_hash" in existing.keys() else "")
            final_doc_type = doc_type or (existing["doc_type"] if existing and "doc_type" in existing.keys() else "document")
            final_sender = sender or (existing["sender"] if existing and "sender" in existing.keys() else "")
            final_recipient = recipient or (existing["recipient"] if existing and "recipient" in existing.keys() else "")
            final_subject = subject or (existing["subject"] if existing and "subject" in existing.keys() else "")
            conn.execute(
                """
                INSERT OR REPLACE INTO documents (
                    doc_id, filename, source_path, archive_path, md_path, json_path,
                    topic, summary, outline_json, page_count, parser_backend,
                    llm_profile, quality_tier, quality_warning, status,
                    parent_doc_id, superseded_by, is_active, privacy_level,
                    original_filename, original_path, doc_date, visual_hash,
                    doc_type, sender, recipient, subject,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    doc_id,
                    filename,
                    source_path,
                    archive_path,
                    md_path,
                    json_path,
                    topic,
                    summary,
                    json.dumps(outline, ensure_ascii=False),
                    page_count,
                    parser_backend,
                    llm_profile,
                    quality_tier,
                    quality_warning,
                    status,
                    parent_doc_id,
                    superseded_by,
                    is_active,
                    final_privacy,
                    final_orig_name,
                    final_orig_path,
                    final_doc_date,
                    final_vhash,
                    final_doc_type,
                    final_sender,
                    final_recipient,
                    final_subject,
                    created_at,
                    now,
                ),
            )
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

            for page, emb in zip(pages, embeddings):
                blob = serialize_f32(emb)
                p_num = int(page["page_num"])
                needs_vlm = 1 if page.get("needs_vlm_ocr") else 0
                shot_path = str(page.get("screenshot_path", "") or "")
                cur = conn.execute(
                    """
                    INSERT INTO pages (doc_id, page_num, text, blocks_json, embedding_blob, needs_vlm_ocr, screenshot_path)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        doc_id,
                        p_num,
                        page["text"],
                        json.dumps(page.get("blocks", []), ensure_ascii=False),
                        blob,
                        needs_vlm,
                        shot_path,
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
                    conn.execute(
                        "INSERT INTO vec_pages (page_id, embedding) VALUES (?, ?)",
                        (page_id, blob),
                    )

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

    def add_chunks(
        self,
        *,
        doc_id: str,
        chunks: list[dict[str, Any]],
        embeddings: list[np.ndarray],
    ) -> int:
        """Store parent-child chunks with contextual headers in chunks, chunks_fts, and vec_chunks."""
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
                cur = conn.execute(
                    """
                    INSERT INTO chunks (doc_id, page_num, chunk_idx, header, text, parent_text, embedding_blob)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (doc_id, p_num, c_idx, header, txt, parent_txt, blob),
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

    def link_wikilinks(self, doc_id: str, wikilinks: list[str]) -> int:
        """Resolve Obsidian [[wikilinks]] against indexed documents and create graph edges."""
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
                        cur = conn.execute(
                            """
                            INSERT OR IGNORE INTO relations
                            (source_doc_id, target_doc_id, relation_type, shared_value, confidence, created_at)
                            VALUES (?, ?, 'wikilink', ?, 1.0, ?)
                            """,
                            (a, b, wl[:80], now),
                        )
                        added += cur.rowcount
            conn.commit()
        return added

    def link_shared_event_dates(self, doc_id: str, event_dates: list[str]) -> int:
        """Link documents sharing event or appointment dates (YYYY-MM-DD)."""
        clean_dates = sorted({d.strip() for d in event_dates if d and len(d.strip()) == 10})
        if not clean_dates:
            return 0
        now = _utc_now()
        added = 0
        with self._connect() as conn:
            for dt in clean_dates:
                matches = conn.execute(
                    """
                    SELECT DISTINCT doc_id FROM (
                        SELECT doc_id FROM documents WHERE doc_id != ? AND doc_date = ?
                        UNION ALL
                        SELECT doc_id FROM events WHERE doc_id != '' AND doc_id != ? AND event_date = ?
                    )
                    """,
                    (doc_id, dt, doc_id, dt),
                ).fetchall()
                for m in matches:
                    other_id = m["doc_id"]
                    for a, b in ((doc_id, other_id), (other_id, doc_id)):
                        cur = conn.execute(
                            """
                            INSERT OR IGNORE INTO relations
                            (source_doc_id, target_doc_id, relation_type, shared_value, confidence, created_at)
                            VALUES (?, ?, 'shared_event_date', ?, 0.9, ?)
                            """,
                            (a, b, dt, now),
                        )
                        added += cur.rowcount
            conn.commit()
        return added

    def add_relation(
        self,
        *,
        source_doc_id: str,
        target_doc_id: str,
        relation_type: str,
        shared_value: str,
        confidence: float = 1.0,
    ) -> int:
        if not source_doc_id or not target_doc_id or source_doc_id == target_doc_id:
            return 0
        now = _utc_now()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO relations
                (source_doc_id, target_doc_id, relation_type, shared_value, confidence, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (source_doc_id, target_doc_id, relation_type, shared_value, confidence, now),
            )
            conn.commit()
            return cur.rowcount

    def add_entities_and_build_relations(self, doc_id: str, entities: list[dict[str, Any]]) -> int:
        """Store extracted entities and automatically link documents sharing key identifiers."""
        now = _utc_now()
        link_types = {"phone", "inn", "kpp", "ogrn", "email", "doc_number", "iban", "case_number", "tax_id_eu"}
        new_relations = 0
        with self._connect() as conn:
            conn.execute("DELETE FROM entities WHERE doc_id = ?", (doc_id,))
            for ent in entities:
                conn.execute(
                    """
                    INSERT INTO entities (doc_id, page_num, entity_type, value, normalized_value)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        doc_id,
                        int(ent["page_num"]),
                        ent["entity_type"],
                        ent["value"],
                        ent["normalized_value"],
                    ),
                )

            seen_keys = {
                (e["entity_type"], e["normalized_value"])
                for e in entities
                if e["entity_type"] in link_types and len(e["normalized_value"]) >= 5
            }
            for etype, norm_val in seen_keys:
                matches = conn.execute(
                    """
                    SELECT DISTINCT doc_id FROM entities
                    WHERE entity_type = ? AND normalized_value = ? AND doc_id != ?
                    """,
                    (etype, norm_val, doc_id),
                ).fetchall()
                for m in matches:
                    other_id = m["doc_id"]
                    rel_type = f"shared_{etype}"
                    for a, b in ((doc_id, other_id), (other_id, doc_id)):
                        cur = conn.execute(
                            """
                            INSERT OR IGNORE INTO relations
                            (source_doc_id, target_doc_id, relation_type, shared_value, confidence, created_at)
                            VALUES (?, ?, ?, ?, 1.0, ?)
                            """,
                            (a, b, rel_type, norm_val, now),
                        )
                        new_relations += cur.rowcount
            conn.commit()
        return new_relations

    def build_semantic_relations(self, doc_id: str, threshold: float = 0.78, top_k: int = 3) -> int:
        """Link doc_id with top-k semantically similar active documents via page-embedding centroids."""
        if top_k <= 0:
            return 0
        now = _utc_now()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT p.doc_id, p.embedding_blob
                FROM pages p
                JOIN documents d ON d.doc_id = p.doc_id
                WHERE d.is_active = 1 AND p.embedding_blob IS NOT NULL
                """
            ).fetchall()
            if not rows:
                return 0
            by_doc: dict[str, list[np.ndarray]] = {}
            for r in rows:
                vec = deserialize_f32(r["embedding_blob"])
                if vec.size > 0:
                    by_doc.setdefault(r["doc_id"], []).append(vec)
            if doc_id not in by_doc:
                return 0

            def _centroid(vecs: list[np.ndarray]) -> np.ndarray:
                mat = np.vstack(vecs)
                mean = mat.mean(axis=0)
                return mean / (np.linalg.norm(mean) + 1e-9)

            target_vec = _centroid(by_doc[doc_id])
            scored: list[tuple[float, str]] = []
            for other_id, vecs in by_doc.items():
                if other_id == doc_id:
                    continue
                sim = float(np.dot(target_vec, _centroid(vecs)))
                if sim >= threshold:
                    scored.append((sim, other_id))
            scored.sort(key=lambda x: x[0], reverse=True)

            new_relations = 0
            for sim, other_id in scored[:top_k]:
                shared = f"cosine:{sim:.2f}"
                conf = round(sim, 3)
                for a, b in ((doc_id, other_id), (other_id, doc_id)):
                    cur = conn.execute(
                        """
                        INSERT OR IGNORE INTO relations
                        (source_doc_id, target_doc_id, relation_type, shared_value, confidence, created_at)
                        VALUES (?, ?, 'semantic_similar', ?, ?, ?)
                        """,
                        (a, b, shared, conf, now),
                    )
                    new_relations += cur.rowcount
            conn.commit()
        return new_relations

    def rebuild_all_semantic_relations(self, threshold: float = 0.78, top_k: int = 3) -> dict[str, int]:
        """Recompute semantic_similar relations across all active documents."""
        with self._connect() as conn:
            doc_ids = [r["doc_id"] for r in conn.execute("SELECT doc_id FROM documents WHERE is_active = 1").fetchall()]
        added = 0
        for did in doc_ids:
            added += self.build_semantic_relations(did, threshold=threshold, top_k=top_k)
        self.log_history(
            event_type="semantic_relations_rebuilt",
            actor="system",
            details={"documents_checked": len(doc_ids), "new_relations": added, "threshold": threshold},
        )
        return {"documents_checked": len(doc_ids), "new_relations": added}

    def find_exact(self, query: str, limit: int = 20, allow_local_only: bool = True) -> dict[str, Any]:
        """Exact search across normalized entities, FTS5 unicode61, and FTS5 trigram (for Russian inflections)."""
        q = query.strip()
        digits_only = "".join(ch for ch in q if ch.isdigit())
        privacy_clause = "" if allow_local_only else " AND d.privacy_level != 'local_only'"

        with self._connect() as conn:
            if digits_only and len(digits_only) >= 4:
                ent_rows = conn.execute(
                    f"""
                    SELECT e.doc_id, d.filename, d.topic, e.page_num, e.entity_type, e.value, e.normalized_value
                    FROM entities e
                    JOIN documents d ON d.doc_id = e.doc_id
                    WHERE (e.normalized_value LIKE ? OR e.value LIKE ?){privacy_clause}
                    LIMIT ?
                    """,
                    (f"%{digits_only[-9:] if len(digits_only) >= 10 else digits_only}%", f"%{q}%", limit),
                ).fetchall()
                tag_rows = conn.execute(
                    f"""
                    SELECT t.doc_id, d.filename, d.topic, t.page_num, t.table_idx, t.tag_type AS entity_type,
                           t.value, t.normalized_value, t.status
                    FROM document_tags t
                    JOIN documents d ON d.doc_id = t.doc_id
                    WHERE t.status != 'rejected' AND (t.normalized_value LIKE ? OR t.value LIKE ?){privacy_clause}
                    LIMIT ?
                    """,
                    (f"%{digits_only[-9:] if len(digits_only) >= 10 else digits_only}%", f"%{q}%", limit),
                ).fetchall()
            else:
                ent_rows = conn.execute(
                    f"""
                    SELECT e.doc_id, d.filename, d.topic, e.page_num, e.entity_type, e.value, e.normalized_value
                    FROM entities e
                    JOIN documents d ON d.doc_id = e.doc_id
                    WHERE (e.normalized_value LIKE ? OR e.value LIKE ?){privacy_clause}
                    LIMIT ?
                    """,
                    (f"%{q.lower()}%", f"%{q}%", limit),
                ).fetchall()
                tag_rows = conn.execute(
                    f"""
                    SELECT t.doc_id, d.filename, d.topic, t.page_num, t.table_idx, t.tag_type AS entity_type,
                           t.value, t.normalized_value, t.status
                    FROM document_tags t
                    JOIN documents d ON d.doc_id = t.doc_id
                    WHERE t.status != 'rejected' AND (t.normalized_value LIKE ? OR t.value LIKE ?){privacy_clause}
                    LIMIT ?
                    """,
                    (f"%{q.lower()}%", f"%{q}%", limit),
                ).fetchall()

            merged_entities: dict[tuple[str, int, str, str], dict[str, Any]] = {}
            for r in ent_rows:
                d = dict(r)
                d.setdefault("table_idx", 0)
                d.setdefault("status", "auto")
                key = (d["doc_id"], int(d["page_num"]), d["entity_type"], d["normalized_value"])
                merged_entities[key] = d
            for r in tag_rows:
                d = dict(r)
                key = (d["doc_id"], int(d["page_num"]), d["entity_type"], d["normalized_value"])
                prev = merged_entities.get(key)
                if prev is None or int(d.get("table_idx", 0)) > int(prev.get("table_idx", 0)) or d.get("status") == "verified":
                    merged_entities[key] = d
            # Exclude entity rows explicitly marked rejected in document_tags
            rejected_rows = conn.execute(
                "SELECT doc_id, page_num, tag_type, normalized_value FROM document_tags WHERE status = 'rejected'"
            ).fetchall()
            for r in rejected_rows:
                merged_entities.pop((r["doc_id"], int(r["page_num"]), r["tag_type"], r["normalized_value"]), None)

            escaped = q.replace('"', '""')
            fts_query = f'"{escaped}"'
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
                        WHERE {table_name} MATCH ?{privacy_clause}
                        ORDER BY rank
                        LIMIT ?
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
                like_rows = conn.execute(
                    f"""
                    SELECT p.doc_id, p.page_num, d.filename, d.topic, substr(p.text, 1, 240) AS snippet
                    FROM pages p
                    JOIN documents d ON d.doc_id = p.doc_id
                    WHERE p.text LIKE ?{privacy_clause}
                    LIMIT ?
                    """,
                    (f"%{q}%", limit),
                ).fetchall()
                text_matches = [dict(r) for r in like_rows]

            email_meta_rows = conn.execute(
                f"""
                SELECT d.doc_id, d.filename, d.topic, d.doc_type, d.doc_date, d.sender, d.recipient, d.subject
                FROM documents d
                WHERE (d.sender LIKE ? OR d.recipient LIKE ? OR d.subject LIKE ?){privacy_clause}
                LIMIT ?
                """,
                (f"%{q}%", f"%{q}%", f"%{q}%", limit),
            ).fetchall()
            for r in email_meta_rows:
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
    ) -> list[dict[str, Any]]:
        """RRF over FTS5 (unicode61 + trigram + chunks_fts) and sqlite-vec (chunks + pages), optional CrossEncoder rerank, and Parent-Child expansion."""
        q_blob = serialize_f32(query_embedding)
        pool = max(int(candidate_pool), int(limit) * 3)
        scores: dict[tuple[str, int], dict[str, Any]] = {}

        doc_filters: list[str] = []
        doc_params: list[Any] = []
        if topic:
            doc_filters.append("d.topic = ?")
            doc_params.append(topic)
        if not include_inactive:
            doc_filters.append("d.is_active = 1")
        if not allow_local_only:
            doc_filters.append("d.privacy_level != 'local_only'")
        doc_where_suffix = (" AND " + " AND ".join(doc_filters)) if doc_filters else ""

        with self._connect() as conn:
            tokens = [t.strip() for t in query.replace('"', " ").split() if len(t.strip()) >= 2]
            if tokens:
                fts_expr = " OR ".join(f'"{t}"' for t in tokens[:8])
                for table_name in ("pages_fts", "pages_fts_trigram"):
                    if table_name == "pages_fts_trigram" and (not self.trigram_enabled or len(query.strip()) < 3):
                        continue
                    sql = f"""
                        SELECT f.doc_id, f.page_num, f.filename, f.topic,
                               snippet({table_name}, 4, '[', ']', '...', 28) AS snippet
                        FROM {table_name} f
                        JOIN documents d ON d.doc_id = f.doc_id
                        WHERE {table_name} MATCH ?{doc_where_suffix}
                        ORDER BY rank LIMIT ?
                    """
                    params: list[Any] = [fts_expr, *doc_params, pool]
                    try:
                        for rank_idx, row in enumerate(conn.execute(sql, params).fetchall(), start=1):
                            key = (row["doc_id"], int(row["page_num"]))
                            entry = scores.setdefault(
                                key,
                                {
                                    "doc_id": row["doc_id"],
                                    "page_num": int(row["page_num"]),
                                    "filename": row["filename"],
                                    "topic": row["topic"],
                                    "snippet": row["snippet"],
                                    "score": 0.0,
                                },
                            )
                            weight = 1.0 if table_name == "pages_fts" else 0.7
                            entry["score"] += weight / (60 + rank_idx)
                    except sqlite3.OperationalError:
                        pass

                # Also search child chunks FTS5
                try:
                    sql_cf = f"""
                        SELECT cf.doc_id, cf.page_num, d.filename, d.topic,
                               cf.header, snippet(chunks_fts, 4, '[', ']', '...', 28) AS snippet
                        FROM chunks_fts cf
                        JOIN documents d ON d.doc_id = cf.doc_id
                        WHERE chunks_fts MATCH ?{doc_where_suffix}
                        ORDER BY rank LIMIT ?
                    """
                    for rank_idx, row in enumerate(conn.execute(sql_cf, [fts_expr, *doc_params, pool]).fetchall(), start=1):
                        key = (row["doc_id"], int(row["page_num"]))
                        entry = scores.setdefault(
                            key,
                            {
                                "doc_id": row["doc_id"],
                                "page_num": int(row["page_num"]),
                                "filename": row["filename"],
                                "topic": row["topic"],
                                "snippet": row["snippet"],
                                "header": row["header"],
                                "score": 0.0,
                            },
                        )
                        entry.setdefault("header", row["header"])
                        entry["score"] += 1.0 / (60 + rank_idx)
                except sqlite3.OperationalError:
                    pass

            # Vector search on child chunks first (if populated), plus pages fallback/merge
            chunk_vec_hits: list[tuple[str, int, str, str, str, str, str, float]] = []
            has_chunks = conn.execute("SELECT 1 FROM chunks LIMIT 1").fetchone() is not None
            if has_chunks:
                if self.vec_enabled:
                    sql_cv = f"""
                        SELECT c.doc_id, c.page_num, d.filename, d.topic,
                               substr(c.text, 1, 260) AS snippet, c.header, c.parent_text,
                               vec_distance_cosine(vc.embedding, ?) AS dist
                        FROM vec_chunks vc
                        JOIN chunks c ON c.id = vc.chunk_id
                        JOIN documents d ON d.doc_id = c.doc_id
                        WHERE 1=1{doc_where_suffix}
                        ORDER BY dist ASC LIMIT ?
                    """
                    try:
                        for row in conn.execute(sql_cv, [q_blob, *doc_params, pool]).fetchall():
                            chunk_vec_hits.append(
                                (
                                    row["doc_id"],
                                    int(row["page_num"]),
                                    row["filename"],
                                    row["topic"],
                                    row["snippet"],
                                    row["header"],
                                    row["parent_text"],
                                    float(row["dist"]),
                                )
                            )
                    except sqlite3.OperationalError:
                        chunk_vec_hits = []
                if not chunk_vec_hits:
                    sql_cnp = f"""
                        SELECT c.doc_id, c.page_num, d.filename, d.topic,
                               substr(c.text, 1, 260) AS snippet, c.header, c.parent_text, c.embedding_blob
                        FROM chunks c
                        JOIN documents d ON d.doc_id = c.doc_id
                        WHERE c.embedding_blob IS NOT NULL{doc_where_suffix}
                    """
                    q_norm = query_embedding / (np.linalg.norm(query_embedding) + 1e-9)
                    temp_c: list[tuple[str, int, str, str, str, str, str, float]] = []
                    for row in conn.execute(sql_cnp, doc_params).fetchall():
                        vec = deserialize_f32(row["embedding_blob"])
                        v_norm = vec / (np.linalg.norm(vec) + 1e-9)
                        dist = float(1.0 - np.dot(q_norm, v_norm))
                        temp_c.append(
                            (
                                row["doc_id"],
                                int(row["page_num"]),
                                row["filename"],
                                row["topic"],
                                row["snippet"],
                                row["header"],
                                row["parent_text"],
                                dist,
                            )
                        )
                    temp_c.sort(key=lambda x: x[7])
                    chunk_vec_hits = temp_c[:pool]

            for rank_idx, (doc_id, page_num, filename, dtopic, snippet, header, parent_text, _dist) in enumerate(chunk_vec_hits, start=1):
                key = (doc_id, page_num)
                entry = scores.setdefault(
                    key,
                    {
                        "doc_id": doc_id,
                        "page_num": page_num,
                        "filename": filename,
                        "topic": dtopic,
                        "snippet": snippet,
                        "header": header,
                        "parent_text": parent_text,
                        "score": 0.0,
                    },
                )
                entry.setdefault("header", header)
                entry.setdefault("parent_text", parent_text)
                entry["score"] += 1.0 / (60 + rank_idx)

            vec_hits: list[tuple[str, int, str, str, str, float]] = []
            if self.vec_enabled:
                sql_vec = f"""
                    SELECT p.doc_id, p.page_num, d.filename, d.topic, substr(p.text, 1, 260) AS snippet,
                           vec_distance_cosine(v.embedding, ?) AS dist
                    FROM vec_pages v
                    JOIN pages p ON p.id = v.page_id
                    JOIN documents d ON d.doc_id = p.doc_id
                    WHERE 1=1{doc_where_suffix}
                    ORDER BY dist ASC LIMIT ?
                """
                vparams: list[Any] = [q_blob, *doc_params, pool]
                for row in conn.execute(sql_vec, vparams).fetchall():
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
            else:
                sql_np = f"""
                    SELECT p.doc_id, p.page_num, d.filename, d.topic, substr(p.text, 1, 260) AS snippet, p.embedding_blob
                    FROM pages p
                    JOIN documents d ON d.doc_id = p.doc_id
                    WHERE p.embedding_blob IS NOT NULL{doc_where_suffix}
                """
                q_norm = query_embedding / (np.linalg.norm(query_embedding) + 1e-9)
                temp: list[tuple[str, int, str, str, str, float]] = []
                for row in conn.execute(sql_np, doc_params).fetchall():
                    vec = deserialize_f32(row["embedding_blob"])
                    v_norm = vec / (np.linalg.norm(vec) + 1e-9)
                    dist = float(1.0 - np.dot(q_norm, v_norm))
                    temp.append((row["doc_id"], int(row["page_num"]), row["filename"], row["topic"], row["snippet"], dist))
                temp.sort(key=lambda x: x[5])
                vec_hits = temp[:pool]

            for rank_idx, (doc_id, page_num, filename, dtopic, snippet, _dist) in enumerate(vec_hits, start=1):
                key = (doc_id, page_num)
                entry = scores.setdefault(
                    key,
                    {
                        "doc_id": doc_id,
                        "page_num": page_num,
                        "filename": filename,
                        "topic": dtopic,
                        "snippet": snippet,
                        "score": 0.0,
                    },
                )
                entry["score"] += 0.9 / (60 + rank_idx)

            cand_limit = pool if reranker is not None else limit
            ranked = sorted(scores.values(), key=lambda x: x["score"], reverse=True)[:cand_limit]
            for item in ranked:
                doc_meta = conn.execute(
                    """
                    SELECT summary, quality_tier, quality_warning, is_active, superseded_by, privacy_level,
                           doc_date, doc_type, sender, recipient, subject
                    FROM documents WHERE doc_id = ?
                    """,
                    (item["doc_id"],),
                ).fetchone()
                if doc_meta:
                    item["quality_tier"] = doc_meta["quality_tier"]
                    item["quality_warning"] = doc_meta["quality_warning"]
                    item["doc_summary"] = doc_meta["summary"]
                    item["is_active"] = bool(doc_meta["is_active"])
                    item["superseded_by"] = doc_meta["superseded_by"]
                    item["privacy_level"] = doc_meta["privacy_level"]
                    item["doc_date"] = doc_meta["doc_date"] or ""
                    item["doc_type"] = doc_meta["doc_type"] or "document"
                    item["sender"] = doc_meta["sender"] or ""
                    item["recipient"] = doc_meta["recipient"] or ""
                    item["subject"] = doc_meta["subject"] or ""
                if "parent_text" not in item or not item["parent_text"]:
                    p_row = conn.execute(
                        "SELECT text FROM pages WHERE doc_id = ? AND page_num = ?",
                        (item["doc_id"], item["page_num"]),
                    ).fetchone()
                    item["parent_text"] = (p_row["text"][:4000] if p_row else item["snippet"])
                if "header" not in item or not item["header"]:
                    item["header"] = f"[Файл: {item['filename']} | Тип: {item.get('doc_type', 'document')} | Тема: {item['topic']} | Дата: {item.get('doc_date', '')}]"

            if reranker is not None and ranked:
                ranked, _ = reranker.rerank(query, ranked, top_k=limit)
            else:
                ranked = ranked[:limit]
            return ranked

    def list_topics(self, allow_local_only: bool = True) -> list[dict[str, Any]]:
        with self._connect() as conn:
            where = "" if allow_local_only else "WHERE privacy_level != 'local_only'"
            rows = conn.execute(
                f"""
                SELECT topic, COUNT(*) AS doc_count, COALESCE(SUM(page_count), 0) AS total_pages
                FROM documents
                {where}
                GROUP BY topic
                ORDER BY doc_count DESC, topic ASC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def list_documents(
        self,
        topic: str | None = None,
        limit: int = 100,
        allow_local_only: bool = True,
        privacy_level: str | None = None,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            sql = """
                SELECT doc_id, filename, original_filename, original_path, doc_date,
                       doc_type, sender, recipient, subject,
                       topic, summary, page_count, quality_tier, quality_warning,
                       llm_profile, status, parent_doc_id, superseded_by, is_active, privacy_level,
                       archive_path, created_at, updated_at,
                       (SELECT COUNT(*) FROM pages p WHERE p.doc_id = documents.doc_id AND p.needs_vlm_ocr = 1) AS needs_vlm_pages_count
                FROM documents
                WHERE 1=1
            """
            params: list[Any] = []
            if topic:
                sql += " AND topic = ?"
                params.append(topic)
            if not allow_local_only:
                sql += " AND privacy_level != 'local_only'"
            elif privacy_level in {"standard", "local_only"}:
                sql += " AND privacy_level = ?"
                params.append(privacy_level)
            sql += " ORDER BY updated_at DESC LIMIT ?"
            params.append(limit)
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def list_needs_review(self, limit: int = 50, allow_local_only: bool = True) -> list[dict[str, Any]]:
        """List documents tagged raw:no_llm, draft:local_llm, or truncated."""
        with self._connect() as conn:
            privacy_clause = "" if allow_local_only else " AND privacy_level != 'local_only'"
            rows = conn.execute(
                f"""
                SELECT doc_id, filename, original_filename, doc_date, topic, summary, page_count, status,
                       quality_tier, quality_warning, is_active, updated_at
                FROM documents
                WHERE (quality_tier IN ('raw:no_llm', 'draft:local_llm') OR status = 'truncated'){privacy_clause}
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_document_passport(self, doc_id: str, allow_local_only: bool = True) -> dict[str, Any] | None:
        with self._connect() as conn:
            doc = conn.execute("SELECT * FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
            if not doc:
                return None
            if not allow_local_only and doc["privacy_level"] == "local_only":
                return {
                    "doc_id": doc_id,
                    "blocked": True,
                    "privacy_level": "local_only",
                    "error": "Доступ заблокирован политикой приватности: документ помечен как local_only.",
                }
            result = dict(doc)
            result["outline"] = json.loads(result.pop("outline_json", "[]") or "[]")
            ents = conn.execute(
                """
                SELECT entity_type, value, normalized_value, page_num
                FROM entities WHERE doc_id = ?
                ORDER BY entity_type, page_num
                """,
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
            result["table_count"] = tbl_cnt["cnt"] if tbl_cnt else 0
            vlm_cnt = conn.execute(
                "SELECT COUNT(*) AS cnt FROM pages WHERE doc_id = ? AND needs_vlm_ocr = 1", (doc_id,)
            ).fetchone()
            result["needs_vlm_pages_count"] = vlm_cnt["cnt"] if vlm_cnt else 0
            privacy_rel = "" if allow_local_only else " AND d.privacy_level != 'local_only'"
            rels = conn.execute(
                f"""
                SELECT r.target_doc_id, d.filename AS target_filename, d.topic AS target_topic,
                       r.relation_type, r.shared_value
                FROM relations r
                JOIN documents d ON d.doc_id = r.target_doc_id
                WHERE r.source_doc_id = ?{privacy_rel}
                """,
                (doc_id,),
            ).fetchall()
            result["related_documents"] = [dict(r) for r in rels]

            chunk_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM chunks WHERE doc_id = ?", (doc_id,)).fetchone()
            chunks_count = int(chunk_cnt["cnt"]) if chunk_cnt else 0
            todo_priv = "" if allow_local_only else " AND COALESCE(privacy_level, 'standard') != 'local_only'"
            todos_rows = conn.execute(
                f"SELECT * FROM todo_items WHERE doc_id = ?{todo_priv} ORDER BY done ASC, updated_at DESC",
                (doc_id,),
            ).fetchall()
            nb_rows = conn.execute(
                f"SELECT * FROM notebooks WHERE doc_id = ?{todo_priv} ORDER BY pinned DESC, updated_at DESC",
                (doc_id,),
            ).fetchall()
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
                "agent_reviewed": str(result.get("quality_tier") or "").startswith("high:"),
            }
            return result

    def read_pages(
        self,
        doc_id: str,
        start_page: int = 1,
        end_page: int = 10,
        allow_local_only: bool = True,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if self._is_doc_blocked(conn, doc_id, allow_local_only):
                return [{"error": "Доступ заблокирован политикой приватности (local_only)."}]
            rows = conn.execute(
                """
                SELECT page_num, text, blocks_json, needs_vlm_ocr, screenshot_path
                FROM pages
                WHERE doc_id = ? AND page_num BETWEEN ? AND ?
                ORDER BY page_num ASC
                """,
                (doc_id, start_page, end_page),
            ).fetchall()
            out = []
            for r in rows:
                out.append(
                    {
                        "page_num": r["page_num"],
                        "text": r["text"],
                        "blocks": json.loads(r["blocks_json"] or "[]"),
                        "needs_vlm_ocr": bool(r["needs_vlm_ocr"]),
                        "screenshot_path": r["screenshot_path"],
                    }
                )
            return out

    def get_tables(self, doc_id: str, allow_local_only: bool = True) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if self._is_doc_blocked(conn, doc_id, allow_local_only):
                return [{"error": "Доступ заблокирован политикой приватности (local_only)."}]
            rows = conn.execute(
                """
                SELECT id, page_num, table_idx, markdown, csv_text, row_count, col_count
                FROM tables_data
                WHERE doc_id = ?
                ORDER BY page_num ASC, table_idx ASC
                """,
                (doc_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_related_documents(self, doc_id: str, allow_local_only: bool = True) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if self._is_doc_blocked(conn, doc_id, allow_local_only):
                return []
            privacy_clause = "" if allow_local_only else " AND d.privacy_level != 'local_only'"
            rows = conn.execute(
                f"""
                SELECT r.target_doc_id AS doc_id, d.filename, d.topic, d.summary,
                       d.is_active, d.superseded_by, r.relation_type, r.shared_value, r.confidence
                FROM relations r
                JOIN documents d ON d.doc_id = r.target_doc_id
                WHERE r.source_doc_id = ?{privacy_clause}
                ORDER BY r.relation_type, d.filename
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
    ) -> bool:
        now = _utc_now()
        with self._connect() as conn:
            doc = conn.execute("SELECT * FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
            if not doc:
                return False
            final_topic = topic if topic is not None else doc["topic"]
            final_summary = summary if summary is not None else doc["summary"]
            final_outline = json.dumps(outline, ensure_ascii=False) if outline is not None else doc["outline_json"]
            final_archive = new_archive_path if new_archive_path is not None else doc["archive_path"]
            final_filename = new_filename if new_filename is not None else doc["filename"]
            final_doc_date = doc_date if doc_date is not None else (doc["doc_date"] if "doc_date" in doc.keys() else "")

            conn.execute(
                """
                UPDATE documents
                SET topic = ?, summary = ?, outline_json = ?, archive_path = ?,
                    filename = ?, doc_date = ?,
                    quality_tier = ?, quality_warning = ?, updated_at = ?
                WHERE doc_id = ?
                """,
                (
                    final_topic,
                    final_summary,
                    final_outline,
                    final_archive,
                    final_filename,
                    final_doc_date,
                    quality_tier,
                    quality_warning,
                    now,
                    doc_id,
                ),
            )
            conn.execute("UPDATE pages_fts SET topic = ?, filename = ? WHERE doc_id = ?", (final_topic, final_filename, doc_id))
            if self.trigram_enabled:
                conn.execute("UPDATE pages_fts_trigram SET topic = ?, filename = ? WHERE doc_id = ?", (final_topic, final_filename, doc_id))
            conn.commit()
        self.log_history(
            event_type="analysis_updated",
            doc_id=doc_id,
            actor=actor,
            details={"topic": final_topic, "quality_tier": quality_tier},
        )
        return True

    def mark_superseded(self, old_doc_id: str, new_doc_id: str, actor: str = "external_agent") -> bool:
        """Mark an older document version as superseded by a newer document."""
        now = _utc_now()
        with self._connect() as conn:
            old_row = conn.execute("SELECT 1 FROM documents WHERE doc_id = ?", (old_doc_id,)).fetchone()
            new_row = conn.execute("SELECT 1 FROM documents WHERE doc_id = ?", (new_doc_id,)).fetchone()
            if not old_row or not new_row:
                return False
            conn.execute(
                "UPDATE documents SET superseded_by = ?, is_active = 0, updated_at = ? WHERE doc_id = ?",
                (new_doc_id, now, old_doc_id),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO relations
                (source_doc_id, target_doc_id, relation_type, shared_value, confidence, created_at)
                VALUES (?, ?, 'supersedes', ?, 1.0, ?)
                """,
                (new_doc_id, old_doc_id, old_doc_id[:12], now),
            )
            conn.commit()
        self.log_history(
            event_type="document_superseded",
            doc_id=old_doc_id,
            actor=actor,
            details={"superseded_by": new_doc_id},
        )
        return True

    def set_privacy_level(self, doc_id: str, privacy_level: str, actor: str = "user") -> bool:
        if privacy_level not in {"standard", "local_only"}:
            raise ValueError("privacy_level must be 'standard' or 'local_only'")
        now = _utc_now()
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE documents SET privacy_level = ?, updated_at = ? WHERE doc_id = ?",
                (privacy_level, now, doc_id),
            )
            conn.commit()
            updated = cur.rowcount > 0
        if updated:
            self.log_history(
                event_type="privacy_changed",
                doc_id=doc_id,
                actor=actor,
                details={"privacy_level": privacy_level},
            )
        return updated

    def list_needs_vlm_pages(self, limit: int = 50, allow_local_only: bool = True) -> list[dict[str, Any]]:
        with self._connect() as conn:
            privacy_clause = "" if allow_local_only else " AND d.privacy_level != 'local_only'"
            rows = conn.execute(
                f"""
                SELECT p.doc_id, d.filename, d.topic, p.page_num, p.screenshot_path, length(trim(p.text)) AS char_count
                FROM pages p
                JOIN documents d ON d.doc_id = p.doc_id
                WHERE p.needs_vlm_ocr = 1{privacy_clause}
                ORDER BY d.updated_at DESC, p.page_num ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_page_screenshot(self, doc_id: str, page_num: int, allow_local_only: bool = True) -> str | None:
        with self._connect() as conn:
            if self._is_doc_blocked(conn, doc_id, allow_local_only):
                return None
            row = conn.execute(
                "SELECT screenshot_path FROM pages WHERE doc_id = ? AND page_num = ?",
                (doc_id, page_num),
            ).fetchone()
            return str(row["screenshot_path"]) if row and row["screenshot_path"] else None

    def checkpoint_and_backup(self, backups_dir: Path, keep_count: int = 3, encrypt_passphrase: str = "") -> Path:
        """Flush SQLite WAL safely (for flash drive eject) and write a rotated hot backup (encrypted if passphrase is set)."""
        backups_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_path = backups_dir / f"harness_{stamp}.db"
        suffix = 1
        while backup_path.exists() or backup_path.with_name(backup_path.name + ".enc").exists():
            backup_path = backups_dir / f"harness_{stamp}_{suffix}.db"
            suffix += 1
        with self._connect() as src:
            src.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            with sqlite3.connect(str(backup_path)) as dst:
                src.backup(dst)
        if encrypt_passphrase:
            from .crypto_vault import encrypt_file

            enc_path = backup_path.with_name(backup_path.name + ".enc")
            encrypt_file(backup_path, enc_path, encrypt_passphrase, delete_src=True)
            for old_plain in backups_dir.glob("harness_*.db"):
                old_plain.unlink(missing_ok=True)
            backups = sorted(backups_dir.glob("harness_*.db.enc"), key=lambda p: p.stat().st_mtime, reverse=True)
            for old in backups[max(1, keep_count) :]:
                old.unlink(missing_ok=True)
            return enc_path
        backups = sorted(backups_dir.glob("harness_*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in backups[max(1, keep_count) :]:
            old.unlink(missing_ok=True)
        return backup_path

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
        if privacy_level not in {"standard", "local_only"}:
            raise ValueError("privacy_level must be 'standard' or 'local_only'")
        now = _utc_now()
        blob = serialize_f32(embedding) if embedding is not None else None
        final_privacy = privacy_level
        with self._connect() as conn:
            if doc_id:
                d_row = conn.execute("SELECT privacy_level FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
                if d_row and d_row["privacy_level"] == "local_only":
                    final_privacy = "local_only"
            cur = conn.execute(
                """
                INSERT INTO memory_log
                (topic, doc_id, fact, author_agent, quality_tier, quality_warning, privacy_level, embedding_blob, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (topic, doc_id, fact, author_agent, quality_tier, quality_warning, final_privacy, blob, now),
            )
            mem_id = int(cur.lastrowid or 0)
            conn.commit()
        self.log_history(
            event_type="memory_saved",
            doc_id=doc_id,
            actor=author_agent,
            privacy_level=final_privacy,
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
        with self._connect() as conn:
            sql = """
                SELECT m.id, m.topic, m.doc_id, m.fact, m.author_agent, m.quality_tier, m.quality_warning,
                       COALESCE(m.privacy_level, 'standard') AS privacy_level, m.embedding_blob, m.created_at,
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
            if not allow_local_only:
                sql += " AND COALESCE(m.privacy_level, 'standard') != 'local_only' AND COALESCE(d.privacy_level, 'standard') != 'local_only'"
            elif privacy_level == "local_only":
                sql += " AND (COALESCE(m.privacy_level, 'standard') = 'local_only' OR COALESCE(d.privacy_level, 'standard') = 'local_only')"
            elif privacy_level == "standard":
                sql += " AND COALESCE(m.privacy_level, 'standard') != 'local_only' AND COALESCE(d.privacy_level, 'standard') != 'local_only'"
            sql += " ORDER BY m.id DESC LIMIT 500"
            rows = conn.execute(sql, params).fetchall()

        q_lower = query.strip().lower()
        q_norm = None
        if query_embedding is not None:
            q_norm = query_embedding / (np.linalg.norm(query_embedding) + 1e-9)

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
                "privacy_level": r["privacy_level"],
                "created_at": r["created_at"],
            }
            score = 0.0
            if q_lower and q_lower in r["fact"].lower():
                score += 1.0
            if q_norm is not None and r["embedding_blob"] is not None:
                vec = deserialize_f32(r["embedding_blob"])
                v_norm = vec / (np.linalg.norm(vec) + 1e-9)
                score += float(np.dot(q_norm, v_norm))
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
        if privacy_level is not None and privacy_level not in {"standard", "local_only"}:
            raise ValueError("privacy_level must be 'standard' or 'local_only'")
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM memory_log WHERE id = ?", (int(memory_id),)).fetchone()
            if not row:
                return {"ok": False, "error": f"Memory {memory_id} not found"}
            new_topic = topic.strip() if topic is not None and topic.strip() else row["topic"]
            new_fact = fact.strip() if fact is not None and fact.strip() else row["fact"]
            new_priv = privacy_level if privacy_level is not None else (row["privacy_level"] or "standard")
            new_blob = serialize_f32(embedding) if embedding is not None else row["embedding_blob"]
            conn.execute(
                """
                UPDATE memory_log
                SET topic = ?, fact = ?, privacy_level = ?, embedding_blob = ?
                WHERE id = ?
                """,
                (new_topic, new_fact, new_priv, new_blob, int(memory_id)),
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
            privacy_level=new_priv,
            details={"memory_id": int(memory_id), "topic": new_topic, "privacy_level": new_priv},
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
                "privacy_level": new_priv,
                "created_at": created_at,
            },
        }

    def delete_memory(self, memory_id: int, *, actor: str = "web_ui_user") -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT doc_id, privacy_level FROM memory_log WHERE id = ?", (int(memory_id),)).fetchone()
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
                privacy_level=row["privacy_level"] or "standard",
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
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO history_log (event_type, doc_id, actor, details_json, privacy_level, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (event_type, doc_id, actor, json.dumps(details or {}, ensure_ascii=False), privacy_level, now),
            )
            conn.commit()

    def get_history(
        self,
        doc_id: str | None = None,
        limit: int = 50,
        allow_local_only: bool = True,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if doc_id and self._is_doc_blocked(conn, doc_id, allow_local_only):
                return []
            sql = """
                SELECT h.id, h.event_type, h.doc_id, h.actor, h.details_json, h.created_at
                FROM history_log h
                LEFT JOIN documents d ON d.doc_id = h.doc_id
                WHERE 1=1
            """
            params: list[Any] = []
            if doc_id:
                sql += " AND h.doc_id = ?"
                params.append(doc_id)
            if not allow_local_only:
                sql += " AND COALESCE(h.privacy_level, 'standard') != 'local_only' AND COALESCE(d.privacy_level, 'standard') != 'local_only'"
            sql += " ORDER BY h.id DESC LIMIT ?"
            params.append(limit)
            rows = conn.execute(sql, params).fetchall()
            out = []
            for r in rows:
                out.append(
                    {
                        "id": r["id"],
                        "event_type": r["event_type"],
                        "doc_id": r["doc_id"],
                        "actor": r["actor"],
                        "details": json.loads(r["details_json"] or "{}"),
                        "created_at": r["created_at"],
                    }
                )
            return out

    def get_stats(self) -> dict[str, Any]:
        with self._connect() as conn:
            doc_cnt = conn.execute("SELECT COUNT(*) AS c FROM documents").fetchone()["c"]
            page_cnt = conn.execute("SELECT COUNT(*) AS c FROM pages").fetchone()["c"]
            tbl_cnt = conn.execute("SELECT COUNT(*) AS c FROM tables_data").fetchone()["c"]
            ent_cnt = conn.execute("SELECT COUNT(*) AS c FROM entities").fetchone()["c"]
            rel_cnt = conn.execute("SELECT COUNT(*) AS c FROM relations").fetchone()["c"]
            mem_cnt = conn.execute("SELECT COUNT(*) AS c FROM memory_log").fetchone()["c"]
            rev_cnt = conn.execute(
                "SELECT COUNT(*) AS c FROM documents WHERE quality_tier IN ('raw:no_llm', 'draft:local_llm') OR status = 'truncated'"
            ).fetchone()["c"]
            vlm_cnt = conn.execute("SELECT COUNT(*) AS c FROM pages WHERE needs_vlm_ocr = 1").fetchone()["c"]
            sup_cnt = conn.execute("SELECT COUNT(*) AS c FROM documents WHERE is_active = 0").fetchone()["c"]
            loc_cnt = conn.execute("SELECT COUNT(*) AS c FROM documents WHERE privacy_level = 'local_only'").fetchone()["c"]
            tag_cnt = conn.execute("SELECT COUNT(*) AS c FROM document_tags WHERE status != 'rejected'").fetchone()["c"]
            tag_type_cnt = conn.execute("SELECT COUNT(*) AS c FROM tag_definitions").fetchone()["c"]
            tag_rev_cnt = conn.execute(
                "SELECT COUNT(*) AS c FROM document_tags WHERE status IN ('auto', 'proposed', 'needs_review')"
            ).fetchone()["c"]
            ev_cnt = conn.execute("SELECT COUNT(*) AS c FROM events WHERE status = 'planned'").fetchone()["c"]
            ev_total = conn.execute("SELECT COUNT(*) AS c FROM events").fetchone()["c"]
            chunk_cnt = conn.execute("SELECT COUNT(*) AS c FROM chunks").fetchone()["c"]
            todo_open = conn.execute("SELECT COUNT(*) AS c FROM todo_items WHERE done = 0").fetchone()["c"]
            todo_done = conn.execute("SELECT COUNT(*) AS c FROM todo_items WHERE done = 1").fetchone()["c"]
            nb_cnt = conn.execute("SELECT COUNT(*) AS c FROM notebooks").fetchone()["c"]
            schema_ver = int(conn.execute("PRAGMA user_version").fetchone()[0])

            # Compute deduplicated undirected graph edge count matching get_graph_data()
            directed_types = {"supersedes", "has_attachment", "attachment_of"}
            seen_edges: set[tuple[str, str, str, str]] = set()
            for r in conn.execute(
                """
                SELECT r.source_doc_id, r.target_doc_id, r.relation_type, r.shared_value
                FROM relations r
                JOIN documents ds ON ds.doc_id = r.source_doc_id
                JOIN documents dt ON dt.doc_id = r.target_doc_id
                """
            ).fetchall():
                src = r["source_doc_id"]
                dst = r["target_doc_id"]
                if src == dst:
                    continue
                rtype = str(r["relation_type"] or "")
                sval = str(r["shared_value"] or "")
                if rtype == "attachment_of":
                    src, dst, rtype = dst, src, "has_attachment"
                if rtype in directed_types:
                    seen_edges.add((src, dst, rtype, sval))
                else:
                    a, b = (src, dst) if src <= dst else (dst, src)
                    seen_edges.add((a, b, rtype, sval))
            unique_rel_cnt = len(seen_edges)

            max_hist = conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM history_log").fetchone()["m"]
            latest_upd = conn.execute("SELECT COALESCE(MAX(updated_at), '') AS u FROM documents").fetchone()["u"]
            state_ver = f"{max_hist}:{doc_cnt}:{rel_cnt}:{tag_cnt}:{mem_cnt}:{ev_total}:{todo_open + todo_done}:{nb_cnt}:{latest_upd}"
            return {
                "documents": doc_cnt,
                "pages": page_cnt,
                "chunks": chunk_cnt,
                "tables": tbl_cnt,
                "entities": ent_cnt,
                "tags": tag_cnt,
                "tag_types": tag_type_cnt,
                "tags_needs_review": tag_rev_cnt,
                "relations": rel_cnt,
                "unique_relations": unique_rel_cnt,
                "memories": mem_cnt,
                "events_planned": ev_cnt,
                "todos_open": todo_open,
                "todos_done": todo_done,
                "notebooks": nb_cnt,
                "schema_version": schema_ver,
                "state_version": state_ver,
                "needs_review": rev_cnt,
                "needs_vlm_pages": vlm_cnt,
                "superseded_docs": sup_cnt,
                "local_only_docs": loc_cnt,
                "sqlite_vec_enabled": self.vec_enabled,
                "trigram_enabled": self.trigram_enabled,
            }

    # ------------------------------------------------------------------
    # Near-duplicate visual scan detection (dHash) & Events / Calendar
    # ------------------------------------------------------------------

    def link_near_duplicate_scans(self, doc_id: str, visual_hash: str, max_distance: int = 6) -> list[dict[str, Any]]:
        """Find visually similar active documents by perceptual dHash and link them."""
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
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO relations
                            (source_doc_id, target_doc_id, relation_type, shared_value, confidence, created_at)
                            VALUES (?, ?, 'near_duplicate_scan', ?, ?, ?)
                            """,
                            (a, b, shared, conf, now),
                        )
                    matches.append(
                        {
                            "doc_id": other_id,
                            "filename": r["filename"],
                            "topic": r["topic"],
                            "hamming_distance": dist,
                        }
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
        """Create a planned appointment, doctor visit, deadline, or reminder."""
        if privacy_level not in {"standard", "local_only"}:
            raise ValueError("privacy_level must be 'standard' or 'local_only'")
        now = _utc_now()
        clean_title = (title or "").strip()
        clean_date = (event_date or "").strip()
        if not clean_title or not clean_date:
            raise ValueError("title and event_date are required")
        final_privacy = privacy_level
        with self._connect() as conn:
            if doc_id:
                d_row = conn.execute("SELECT privacy_level FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
                if d_row and d_row["privacy_level"] == "local_only":
                    final_privacy = "local_only"
            cur = conn.execute(
                """
                INSERT INTO events (
                    title, event_date, event_time, category, location, person_or_org,
                    notes, doc_id, status, reminder_days, privacy_level, created_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'planned', ?, ?, ?, ?, ?)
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
                    final_privacy,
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
            privacy_level=final_privacy,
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
            "privacy_level": final_privacy,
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
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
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
            from datetime import timedelta

            end_str = (datetime.now(timezone.utc) + timedelta(days=int(days_ahead))).strftime("%Y-%m-%d")
            sql += " AND e.event_date <= ?"
            params.append(end_str)
        if not allow_local_only:
            sql += " AND COALESCE(e.privacy_level, 'standard') != 'local_only' AND COALESCE(d.privacy_level, 'standard') != 'local_only'"
        elif privacy_level == "local_only":
            sql += " AND (COALESCE(e.privacy_level, 'standard') = 'local_only' OR COALESCE(d.privacy_level, 'standard') = 'local_only')"
        elif privacy_level == "standard":
            sql += " AND COALESCE(e.privacy_level, 'standard') != 'local_only' AND COALESCE(d.privacy_level, 'standard') != 'local_only'"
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
                cur = conn.execute(
                    "UPDATE events SET status = ?, notes = ?, updated_at = ? WHERE id = ?",
                    (status, notes, now, event_id),
                )
            else:
                cur = conn.execute(
                    "UPDATE events SET status = ?, updated_at = ? WHERE id = ?",
                    (status, now, event_id),
                )
            conn.commit()
            ok = cur.rowcount > 0
        if ok:
            self.log_history(event_type="event_updated", actor="user", details={"event_id": event_id, "status": status})
        return ok

    def export_events_ics(self, status: str = "planned") -> str:
        """Export events as an RFC 5545 iCalendar (.ics) string for Apple/Google/Outlook Calendar."""
        rows = self.list_events(status=status or None, include_past=True, limit=500)
        lines = [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "PRODID:-//Portable Document Harness//Calendar//RU",
            "CALSCALE:GREGORIAN",
        ]
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        for ev in rows:
            d_clean = str(ev["event_date"]).replace("-", "")
            t_clean = str(ev.get("event_time") or "").replace(":", "").strip()
            if len(t_clean) == 4 and t_clean.isdigit():
                dt_start = f"DTSTART:{d_clean}T{t_clean}00"
            else:
                dt_start = f"DTSTART;VALUE=DATE:{d_clean}"
            summary = str(ev["title"]).replace("\n", " ")
            desc_parts = [p for p in (ev.get("person_or_org"), ev.get("notes")) if p]
            desc = " | ".join(desc_parts).replace("\n", " ")
            loc = str(ev.get("location") or "").replace("\n", " ")
            lines.extend(
                [
                    "BEGIN:VEVENT",
                    f"UID:pdh-event-{ev['id']}@portable-doc-harness",
                    f"DTSTAMP:{stamp}",
                    dt_start,
                    f"SUMMARY:{summary}",
                ]
            )
            if loc:
                lines.append(f"LOCATION:{loc}")
            if desc:
                lines.append(f"DESCRIPTION:{desc}")
            lines.append("END:VEVENT")
        lines.append("END:VCALENDAR")
        return "\r\n".join(lines) + "\r\n"

    def get_daily_brief(self, days_ahead: int = 14, allow_local_only: bool = True) -> dict[str, Any]:
        """Return compact operational brief: upcoming appointments/deadlines, open todos, pending review, VLM pages, and stats."""
        return {
            "upcoming_events": self.list_events(
                status="planned",
                days_ahead=days_ahead,
                include_past=False,
                allow_local_only=allow_local_only,
                limit=30,
            ),
            "open_todos": self.list_todos(done=False, allow_local_only=allow_local_only, limit=25),
            "needs_review_docs": self.list_needs_review(limit=20, allow_local_only=allow_local_only),
            "needs_vlm_pages": self.list_needs_vlm_pages(limit=20, allow_local_only=allow_local_only),
            "recent_memories": self.memory_search("", limit=10, allow_local_only=allow_local_only),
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
        """Query normalized YYYY-MM-DD timeline across events, documents.doc_date, and extracted date entities."""
        d_exact = exact_date.strip()
        d_from = date_from.strip() or (d_exact if d_exact else "")
        d_to = date_to.strip() or (d_exact if d_exact else "")
        privacy_clause = "" if allow_local_only else " AND d.privacy_level != 'local_only'"

        events_out: list[dict[str, Any]] = []
        docs_out: list[dict[str, Any]] = []
        date_mentions: list[dict[str, Any]] = []

        with self._connect() as conn:
            if include_events:
                ev_sql = """
                    SELECT e.*
                    FROM events e
                    LEFT JOIN documents d ON d.doc_id = e.doc_id
                    WHERE 1=1
                """
                ev_params: list[Any] = []
                if not allow_local_only:
                    ev_sql += " AND COALESCE(e.privacy_level, 'standard') != 'local_only' AND COALESCE(d.privacy_level, 'standard') != 'local_only'"
                if d_exact:
                    ev_sql += " AND e.event_date = ?"
                    ev_params.append(d_exact)
                else:
                    if d_from:
                        ev_sql += " AND e.event_date >= ?"
                        ev_params.append(d_from)
                    if d_to:
                        ev_sql += " AND e.event_date <= ?"
                        ev_params.append(d_to)
                ev_sql += " ORDER BY e.event_date ASC, e.event_time ASC LIMIT ?"
                ev_params.append(limit)
                events_out = [dict(r) for r in conn.execute(ev_sql, ev_params).fetchall()]

            if include_documents:
                doc_sql = f"""
                    SELECT doc_id, filename, original_filename, doc_date, doc_type, topic, summary, sender, subject
                    FROM documents d
                    WHERE doc_date != ''{privacy_clause}
                """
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

                ent_sql = f"""
                    SELECT e.doc_id, d.filename, d.topic, e.page_num, e.value, e.normalized_value
                    FROM entities e
                    JOIN documents d ON d.doc_id = e.doc_id
                    WHERE e.entity_type = 'date' AND length(e.normalized_value) = 10{privacy_clause}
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

    def get_graph_context(self, doc_id: str, depth: int = 2, allow_local_only: bool = True) -> dict[str, Any]:
        """Traverse 1-2 hops of Obsidian wikilinks, entity links, and semantic relations around doc_id."""
        passport = self.get_document_passport(doc_id, allow_local_only=allow_local_only)
        if not passport:
            return {"ok": False, "error": f"Document {doc_id} not found"}
        if passport.get("blocked"):
            return {"ok": False, "blocked": True, "error": passport.get("error", "Blocked by local_only policy")}

        max_depth = max(1, min(3, int(depth)))
        visited_docs: dict[str, int] = {doc_id: 0}
        frontier = [doc_id]
        collected_edges: list[dict[str, Any]] = []
        seen_edge_keys: set[tuple[str, str, str, str]] = set()

        with self._connect() as conn:
            for hop in range(1, max_depth + 1):
                if not frontier:
                    break
                next_frontier: list[str] = []
                for cur_id in frontier:
                    rows = conn.execute(
                        """
                        SELECT r.source_doc_id, r.target_doc_id, r.relation_type, r.shared_value, r.confidence,
                               ds.privacy_level AS src_priv, dt.privacy_level AS dst_priv
                        FROM relations r
                        JOIN documents ds ON ds.doc_id = r.source_doc_id
                        JOIN documents dt ON dt.doc_id = r.target_doc_id
                        WHERE (r.source_doc_id = ? OR r.target_doc_id = ?)
                        """,
                        (cur_id, cur_id),
                    ).fetchall()
                    for r in rows:
                        if not allow_local_only and (r["src_priv"] == "local_only" or r["dst_priv"] == "local_only"):
                            continue
                        src = r["source_doc_id"]
                        dst = r["target_doc_id"]
                        other = dst if src == cur_id else src
                        ekey = (min(src, dst), max(src, dst), r["relation_type"], r["shared_value"])
                        if ekey not in seen_edge_keys:
                            seen_edge_keys.add(ekey)
                            collected_edges.append(
                                {
                                    "source_doc_id": src,
                                    "target_doc_id": dst,
                                    "relation_type": r["relation_type"],
                                    "shared_value": r["shared_value"],
                                    "confidence": float(r["confidence"]),
                                    "hop": hop,
                                }
                            )
                        if other not in visited_docs:
                            visited_docs[other] = hop
                            next_frontier.append(other)
                frontier = next_frontier

            node_ids = list(visited_docs.keys())
            placeholders = ",".join("?" for _ in node_ids)
            node_rows = conn.execute(
                f"""
                SELECT doc_id, filename, original_filename, topic, doc_type, doc_date, summary, sender, subject, quality_tier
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

            ev_priv = "" if allow_local_only else " AND COALESCE(privacy_level, 'standard') != 'local_only'"
            ev_rows = conn.execute(
                f"SELECT * FROM events WHERE doc_id IN ({placeholders}){ev_priv} ORDER BY event_date ASC",
                node_ids,
            ).fetchall()

        tags = self.list_tags(doc_id=doc_id, limit=100, allow_local_only=allow_local_only)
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
            },
            "nodes": nodes,
            "edges": collected_edges,
            "tags": tags,
            "events": [dict(r) for r in ev_rows],
        }

    # ------------------------------------------------------------------
    # Dynamic tag definitions, extraction sync, review & recheck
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
                       td.link_documents, td.is_builtin, td.created_by, td.created_at, td.updated_at,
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
        slug = self._slugify_tag_type(tag_type)
        validate_tag_regex(regex_pattern)
        hints = [str(h).strip() for h in (table_column_hints or []) if str(h).strip()]
        now = _utc_now()
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT created_at, is_builtin FROM tag_definitions WHERE tag_type = ?",
                (slug,),
            ).fetchone()
            created_at = existing["created_at"] if existing else now
            is_builtin = existing["is_builtin"] if existing else 0
            conn.execute(
                """
                INSERT OR REPLACE INTO tag_definitions
                (tag_type, label, description, regex_pattern, table_column_hints_json, link_documents, is_builtin, created_by, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    slug,
                    label.strip() or slug,
                    description.strip(),
                    regex_pattern.strip(),
                    json.dumps(hints, ensure_ascii=False),
                    1 if link_documents else 0,
                    is_builtin,
                    actor,
                    created_at,
                    now,
                ),
            )
            conn.commit()

        self.log_history(
            event_type="tag_defined",
            doc_id="",
            actor=actor,
            details={"tag_type": slug, "label": label, "has_regex": bool(regex_pattern.strip()), "hints": hints},
        )
        rescan_summary = {"documents_checked": 0, "added": 0, "flagged_needs_review": 0, "new_relations": 0}
        if rescan_existing:
            rescan_summary = self.recheck_tags(mark_stale_needs_review=False, actor=actor, allow_local_only=allow_local_only)
        return {"ok": True, "tag_type": slug, "label": label.strip() or slug, **rescan_summary}

    def _build_relations_for_tag(
        self,
        conn: sqlite3.Connection,
        doc_id: str,
        tag_type: str,
        normalized_value: str,
        now: str,
    ) -> int:
        if len(normalized_value) < 4:
            return 0
        td = conn.execute("SELECT link_documents FROM tag_definitions WHERE tag_type = ?", (tag_type,)).fetchone()
        if td is not None and not td["link_documents"]:
            return 0
        matches = conn.execute(
            """
            SELECT DISTINCT doc_id FROM document_tags
            WHERE tag_type = ? AND normalized_value = ? AND doc_id != ? AND status != 'rejected'
            """,
            (tag_type, normalized_value, doc_id),
        ).fetchall()
        added = 0
        rel_type = f"shared_{tag_type}"
        for m in matches:
            other_id = m["doc_id"]
            for a, b in ((doc_id, other_id), (other_id, doc_id)):
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO relations
                    (source_doc_id, target_doc_id, relation_type, shared_value, confidence, created_at)
                    VALUES (?, ?, ?, ?, 1.0, ?)
                    """,
                    (a, b, rel_type, normalized_value, now),
                )
                added += cur.rowcount
        return added

    def sync_extracted_tags(
        self,
        doc_id: str,
        extracted_tags: list[dict[str, Any]],
        mark_missing_auto_for_review: bool = False,
    ) -> dict[str, int]:
        """Sync parser/table-extracted tags while preserving verified & rejected decisions."""
        now = _utc_now()
        added = 0
        flagged = 0
        new_relations = 0
        extracted_keys: set[tuple[int, int, str, str]] = set()

        with self._connect() as conn:
            existing_rows = conn.execute(
                """
                SELECT id, page_num, table_idx, tag_type, normalized_value, status, source
                FROM document_tags WHERE doc_id = ?
                """,
                (doc_id,),
            ).fetchall()
            existing_map = {
                (int(r["page_num"]), int(r["table_idx"]), r["tag_type"], r["normalized_value"]): dict(r)
                for r in existing_rows
            }

            link_pairs: set[tuple[str, str]] = set()
            for t in extracted_tags:
                p_num = int(t.get("page_num", 1) or 1)
                t_idx = int(t.get("table_idx", 0) or 0)
                r_idx = int(t.get("row_idx", 0) or 0)
                ttype = str(t["tag_type"]).strip()
                val = str(t["value"]).strip()
                norm = str(t.get("normalized_value") or normalize_tag_value(ttype, val))
                src = str(t.get("source") or "parser")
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
                            "UPDATE document_tags SET status = 'auto', value = ?, note = '', updated_at = ? WHERE id = ?",
                            (val, now, prev["id"]),
                        )
                    link_pairs.add((ttype, norm))
                    continue

                conn.execute(
                    """
                    INSERT INTO document_tags
                    (doc_id, page_num, table_idx, row_idx, tag_type, value, normalized_value, status, confidence, source, verified_by, note, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'auto', 1.0, ?, '', '', ?, ?)
                    """,
                    (doc_id, p_num, t_idx, r_idx, ttype, val, norm, src, now, now),
                )
                added += 1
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
                new_relations += self._build_relations_for_tag(conn, doc_id, ttype, norm, now)
            conn.commit()
        return {"added": added, "flagged_needs_review": flagged, "new_relations": new_relations}

    def upsert_manual_tags(
        self,
        doc_id: str,
        tags: list[dict[str, Any]],
        actor: str = "external_agent",
        allow_local_only: bool = True,
    ) -> dict[str, Any]:
        """Add or update tags manually (auto-registering new tag types if needed)."""
        now = _utc_now()
        with self._connect() as conn:
            doc = conn.execute("SELECT 1 FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
            if not doc:
                return {"ok": False, "error": f"Document {doc_id} not found"}
            if self._is_doc_blocked(conn, doc_id, allow_local_only):
                return {"ok": False, "error": "Доступ заблокирован политикой приватности (local_only)."}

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

                conn.execute(
                    """
                    INSERT OR IGNORE INTO tag_definitions
                    (tag_type, label, description, regex_pattern, table_column_hints_json, link_documents, is_builtin, created_by, created_at, updated_at)
                    VALUES (?, ?, '', '', '[]', 1, 0, ?, ?, ?)
                    """,
                    (ttype, label, actor, now, now),
                )
                conn.execute(
                    """
                    INSERT INTO document_tags
                    (doc_id, page_num, table_idx, row_idx, tag_type, value, normalized_value, status, confidence, source, verified_by, note, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1.0, 'agent', ?, ?, ?, ?)
                    ON CONFLICT(doc_id, page_num, table_idx, tag_type, normalized_value)
                    DO UPDATE SET value=excluded.value, status=excluded.status, verified_by=excluded.verified_by, note=excluded.note, updated_at=excluded.updated_at
                    """,
                    (doc_id, p_num, t_idx, r_idx, ttype, val, norm, status, actor if status == "verified" else "", note, now, now),
                )
                row = conn.execute(
                    "SELECT id FROM document_tags WHERE doc_id = ? AND page_num = ? AND table_idx = ? AND tag_type = ? AND normalized_value = ?",
                    (doc_id, p_num, t_idx, ttype, norm),
                ).fetchone()
                if status != "rejected":
                    new_relations += self._build_relations_for_tag(conn, doc_id, ttype, norm, now)
                saved.append({"id": row["id"] if row else None, "tag_type": ttype, "value": val, "status": status, "table_idx": t_idx})
            conn.commit()
        self.log_history(
            event_type="tags_upserted",
            doc_id=doc_id,
            actor=actor,
            details={"count": len(saved), "new_relations": new_relations},
        )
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
            if not allow_local_only:
                sql += " AND d.privacy_level != 'local_only'"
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
        if status not in {"auto", "proposed", "verified", "needs_review", "rejected"}:
            raise ValueError("Invalid tag status")
        now = _utc_now()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM document_tags WHERE id = ?", (tag_id,)).fetchone()
            if not row:
                return {"ok": False, "error": f"Tag {tag_id} not found"}
            doc_id = row["doc_id"]
            if self._is_doc_blocked(conn, doc_id, allow_local_only):
                return {"ok": False, "error": "Доступ заблокирован политикой приватности (local_only)."}

            final_val = str(new_value).strip() if new_value is not None and str(new_value).strip() else row["value"]
            final_norm = normalize_tag_value(row["tag_type"], final_val)
            final_note = note if note is not None else row["note"]
            verified_by = actor if status in {"verified", "rejected"} else row["verified_by"]

            # Avoid UNIQUE collision if edited value already exists on same (doc_id, page_num, table_idx, tag_type)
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
                    conn.execute(
                        """
                        DELETE FROM relations
                        WHERE relation_type = ? AND shared_value = ? AND (source_doc_id = ? OR target_doc_id = ?)
                        """,
                        (rel_type, row["normalized_value"], doc_id, doc_id),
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
        """Re-apply current tag rules across existing documents & tables and flag stale auto tags."""
        tag_defs = self.list_tag_definitions()
        with self._connect() as conn:
            if doc_id:
                if self._is_doc_blocked(conn, doc_id, allow_local_only):
                    return {"documents_checked": 0, "added": 0, "flagged_needs_review": 0, "new_relations": 0}
                doc_rows = conn.execute("SELECT doc_id FROM documents WHERE doc_id = ?", (doc_id,)).fetchall()
            elif allow_local_only:
                doc_rows = conn.execute("SELECT doc_id FROM documents").fetchall()
            else:
                doc_rows = conn.execute("SELECT doc_id FROM documents WHERE privacy_level != 'local_only'").fetchall()
            doc_ids = [r["doc_id"] for r in doc_rows]

        checked = 0
        total_added = 0
        total_flagged = 0
        total_rels = 0
        for did in doc_ids:
            with self._connect() as conn:
                pages = conn.execute(
                    "SELECT page_num, text FROM pages WHERE doc_id = ? ORDER BY page_num ASC", (did,)
                ).fetchall()
                tables = conn.execute(
                    "SELECT page_num, table_idx, markdown, csv_text FROM tables_data WHERE doc_id = ? ORDER BY page_num ASC, table_idx ASC",
                    (did,),
                ).fetchall()

            tables_by_page: dict[int, list[dict[str, Any]]] = {}
            for t in tables:
                tables_by_page.setdefault(int(t["page_num"]), []).append(dict(t))

            extracted: list[dict[str, Any]] = []
            for p in pages:
                p_num = int(p["page_num"])
                base_ents = extract_entities(p["text"], p_num)
                extracted.extend(
                    extract_dynamic_tags_from_page_and_tables(
                        p_num,
                        p["text"],
                        tables_by_page.get(p_num, []),
                        tag_defs,
                        base_entities=base_ents,
                    )
                )
            res = self.sync_extracted_tags(did, extracted, mark_missing_auto_for_review=mark_stale_needs_review)
            checked += 1
            total_added += res["added"]
            total_flagged += res["flagged_needs_review"]
            total_rels += res["new_relations"]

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
    ) -> dict[str, Any]:
        """Update transcribed Markdown for one page, re-index FTS5/vec/tables/entities/tags, and clear needs_vlm_ocr."""
        now = _utc_now()
        blob = serialize_f32(embedding)
        with self._connect() as conn:
            doc = conn.execute("SELECT filename, topic, page_count FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
            if not doc:
                return {"ok": False, "error": f"Document {doc_id} not found"}
            if self._is_doc_blocked(conn, doc_id, allow_local_only):
                return {"ok": False, "error": "Доступ заблокирован политикой приватности (local_only)."}

            filename = doc["filename"]
            topic = doc["topic"]
            existing = conn.execute(
                "SELECT id, needs_vlm_ocr FROM pages WHERE doc_id = ? AND page_num = ?",
                (doc_id, page_num),
            ).fetchone()
            if existing:
                page_id = int(existing["id"])
                vlm_val = 0 if clear_vlm_flag else int(existing["needs_vlm_ocr"])
                conn.execute(
                    "UPDATE pages SET text = ?, embedding_blob = ?, needs_vlm_ocr = ? WHERE id = ?",
                    (text, blob, vlm_val, page_id),
                )
            else:
                vlm_val = 0 if clear_vlm_flag else 1
                cur = conn.execute(
                    "INSERT INTO pages (doc_id, page_num, text, blocks_json, embedding_blob, needs_vlm_ocr, screenshot_path) VALUES (?, ?, ?, '[]', ?, ?, '')",
                    (doc_id, page_num, text, blob, vlm_val),
                )
                page_id = int(cur.lastrowid or 0)

            if self.vec_enabled and page_id:
                conn.execute("DELETE FROM vec_pages WHERE page_id = ?", (page_id,))
                conn.execute("INSERT INTO vec_pages (page_id, embedding) VALUES (?, ?)", (page_id, blob))

            conn.execute("DELETE FROM pages_fts WHERE doc_id = ? AND page_num = ?", (doc_id, page_num))
            conn.execute(
                "INSERT INTO pages_fts (doc_id, page_num, filename, topic, content) VALUES (?, ?, ?, ?, ?)",
                (doc_id, page_num, filename, topic, text),
            )
            if self.trigram_enabled:
                conn.execute("DELETE FROM pages_fts_trigram WHERE doc_id = ? AND page_num = ?", (doc_id, page_num))
                conn.execute(
                    "INSERT INTO pages_fts_trigram (doc_id, page_num, filename, topic, content) VALUES (?, ?, ?, ?, ?)",
                    (doc_id, page_num, filename, topic, text),
                )

            conn.execute("DELETE FROM tables_data WHERE doc_id = ? AND page_num = ?", (doc_id, page_num))
            for tbl in tables:
                conn.execute(
                    """
                    INSERT INTO tables_data (doc_id, page_num, table_idx, markdown, csv_text, row_count, col_count)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        doc_id,
                        page_num,
                        int(tbl["table_idx"]),
                        tbl["markdown"],
                        tbl["csv_text"],
                        int(tbl["row_count"]),
                        int(tbl["col_count"]),
                    ),
                )

            conn.execute("DELETE FROM entities WHERE doc_id = ? AND page_num = ?", (doc_id, page_num))
            for ent in entities:
                conn.execute(
                    """
                    INSERT INTO entities (doc_id, page_num, entity_type, value, normalized_value)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (doc_id, page_num, ent["entity_type"], ent["value"], ent["normalized_value"]),
                )

            all_pages = conn.execute(
                "SELECT page_num, text FROM pages WHERE doc_id = ? ORDER BY page_num ASC", (doc_id,)
            ).fetchall()
            outline: list[dict[str, Any]] = []
            md_parts: list[str] = []
            for p_row in all_pages:
                p_n = int(p_row["page_num"])
                p_txt = p_row["text"]
                md_parts.append(f"<!-- Page {p_n} -->\n{p_txt}")
                for m in HEADING_RE.finditer(p_txt):
                    outline.append({"level": len(m.group(1)), "title": m.group(2).strip(), "page": p_n})

            conn.execute(
                "UPDATE documents SET outline_json = ?, page_count = ?, updated_at = ? WHERE doc_id = ?",
                (json.dumps(outline, ensure_ascii=False), len(all_pages), now, doc_id),
            )
            conn.commit()

        recheck_res = self.recheck_tags(doc_id=doc_id, mark_stale_needs_review=True, actor=actor)
        self.log_history(
            event_type="page_markdown_updated",
            doc_id=doc_id,
            actor=actor,
            details={"page_num": page_num, "tables": len(tables), "clear_vlm_flag": clear_vlm_flag},
        )
        return {
            "ok": True,
            "doc_id": doc_id,
            "page_num": page_num,
            "tables_on_page": len(tables),
            "needs_vlm_ocr": not clear_vlm_flag,
            "full_markdown": "\n\n".join(md_parts),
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
        """Generate regex from example (if needed) and preview matches across existing documents and tables without saving."""
        pat = (regex_pattern or "").strip()
        if not pat and (example or "").strip():
            pat = build_regex_from_example(example)
        validate_tag_regex(pat)
        hints = [str(h).strip() for h in (table_column_hints or []) if str(h).strip()]
        if not pat and not hints:
            raise ValueError("Укажите пример значения, регулярное выражение или названия колонок таблиц.")

        temp_def = [
            {
                "tag_type": "_preview",
                "label": "Preview",
                "regex_pattern": pat,
                "table_column_hints": hints,
                "is_builtin": False,
            }
        ]
        samples: list[dict[str, Any]] = []
        matched_docs: set[str] = set()
        total_matches = 0
        with self._connect() as conn:
            doc_sql = (
                "SELECT doc_id, filename FROM documents"
                if allow_local_only
                else "SELECT doc_id, filename FROM documents WHERE privacy_level != 'local_only'"
            )
            doc_rows = conn.execute(doc_sql).fetchall()
            for doc in doc_rows:
                did = doc["doc_id"]
                pages = conn.execute("SELECT page_num, text FROM pages WHERE doc_id = ? ORDER BY page_num ASC", (did,)).fetchall()
                tables = conn.execute("SELECT page_num, table_idx, markdown, csv_text FROM tables_data WHERE doc_id = ?", (did,)).fetchall()
                tables_by_page: dict[int, list[dict[str, Any]]] = {}
                for t in tables:
                    tables_by_page.setdefault(int(t["page_num"]), []).append(dict(t))
                for p in pages:
                    p_num = int(p["page_num"])
                    hits = extract_dynamic_tags_from_page_and_tables(
                        p_num,
                        p["text"],
                        tables_by_page.get(p_num, []),
                        temp_def,
                        base_entities=[],
                    )
                    if hits:
                        matched_docs.add(did)
                        total_matches += len(hits)
                        for h in hits:
                            if len(samples) < limit:
                                samples.append(
                                    {
                                        "doc_id": did,
                                        "filename": doc["filename"],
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

    def verify_all_document_tags(
        self,
        doc_id: str,
        actor: str = "web_ui_user",
        allow_local_only: bool = True,
    ) -> dict[str, Any]:
        """Batch-verify all pending/auto tags on a document."""
        now = _utc_now()
        with self._connect() as conn:
            doc = conn.execute("SELECT 1 FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
            if not doc:
                return {"ok": False, "error": f"Document {doc_id} not found"}
            if self._is_doc_blocked(conn, doc_id, allow_local_only):
                return {"ok": False, "error": "Доступ заблокирован политикой приватности (local_only)."}
            cur = conn.execute(
                """
                UPDATE document_tags
                SET status = 'verified', verified_by = ?, updated_at = ?
                WHERE doc_id = ? AND status IN ('auto', 'proposed', 'needs_review')
                """,
                (actor, now, doc_id),
            )
            conn.commit()
            count = int(cur.rowcount or 0)
        self.log_history(
            event_type="tags_verified_all",
            doc_id=doc_id,
            actor=actor,
            details={"verified_count": count},
        )
        return {"ok": True, "doc_id": doc_id, "verified_count": count}

    def build_registry_rows(self, topic: str | None = None, allow_local_only: bool = True) -> list[dict[str, Any]]:
        """Build consolidated active-document registry rows for CSV/XLSX export."""
        with self._connect() as conn:
            sql = """
                SELECT doc_id, filename, topic, quality_tier, page_count, summary, archive_path, updated_at,
                       (SELECT COUNT(*) FROM tables_data td WHERE td.doc_id = documents.doc_id) AS table_count
                FROM documents
                WHERE is_active = 1
            """
            params: list[Any] = []
            if topic:
                sql += " AND topic = ?"
                params.append(topic)
            if not allow_local_only:
                sql += " AND privacy_level != 'local_only'"
            sql += " ORDER BY updated_at DESC"
            docs = conn.execute(sql, params).fetchall()

            rows_out: list[dict[str, Any]] = []
            for d in docs:
                did = d["doc_id"]
                tags = conn.execute(
                    "SELECT tag_type, value FROM document_tags WHERE doc_id = ? AND status != 'rejected' ORDER BY tag_type, page_num",
                    (did,),
                ).fetchall()
                buckets: dict[str, list[str]] = {}
                for t in tags:
                    vals = buckets.setdefault(t["tag_type"], [])
                    if t["value"] not in vals:
                        vals.append(t["value"])

                known = {"date", "doc_number", "counterparty", "inn", "phone", "money", "sku"}
                other_parts = [f"{k}: {', '.join(v)}" for k, v in buckets.items() if k not in known]
                rows_out.append(
                    {
                        "doc_id": did,
                        "filename": d["filename"],
                        "topic": d["topic"],
                        "quality_tier": d["quality_tier"],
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

    def check_integrity(self, root_dir: Path | None = None) -> dict[str, Any]:
        """Run SQLite PRAGMA integrity_check/foreign_key_check, index parity counts, and disk artifact checks."""
        with self._connect() as conn:
            integ = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
            fk_rows = conn.execute("PRAGMA foreign_key_check").fetchall()
            docs_cnt = int(conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0])
            pages_cnt = int(conn.execute("SELECT COUNT(*) FROM pages").fetchone()[0])
            fts_cnt = int(conn.execute("SELECT COUNT(*) FROM pages_fts").fetchone()[0])
            tri_cnt = int(conn.execute("SELECT COUNT(*) FROM pages_fts_trigram").fetchone()[0]) if self.trigram_enabled else pages_cnt
            vec_cnt: int | None = None
            if self.vec_enabled:
                vec_cnt = int(conn.execute("SELECT COUNT(*) FROM vec_pages").fetchone()[0])

            missing_files: list[str] = []
            if root_dir is not None:
                root_res = root_dir.resolve()
                doc_rows = conn.execute(
                    "SELECT doc_id, filename, archive_path, md_path, json_path FROM documents"
                ).fetchall()
                for row in doc_rows:
                    for key in ("archive_path", "md_path", "json_path"):
                        rel = str(row[key] or "").strip()
                        if not rel:
                            continue
                        p = Path(rel)
                        target = p if p.is_absolute() else (root_res / p).resolve()
                        if not target.is_file():
                            missing_files.append(f"{row['filename']}:{key}")

                shot_rows = conn.execute(
                    "SELECT doc_id, page_num, screenshot_path FROM pages WHERE screenshot_path != ''"
                ).fetchall()
                for srow in shot_rows:
                    rel = str(srow["screenshot_path"] or "").strip()
                    p = Path(rel)
                    target = p if p.is_absolute() else (root_res / p).resolve()
                    if not target.is_file():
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

    def get_graph_data(
        self,
        *,
        topic: str | None = None,
        relation_type: str | None = None,
        allow_local_only: bool = True,
        limit_nodes: int = 120,
        include_entities: bool = False,
        include_topics: bool = False,
        hide_semantic: bool = False,
    ) -> dict[str, Any]:
        """Build deduplicated multi-layer nodes (documents, entities, topics) and edges for Web UI."""
        with self._connect() as conn:
            sql = """
                SELECT doc_id, filename, topic, summary, page_count, quality_tier,
                       is_active, superseded_by, privacy_level
                FROM documents
                WHERE 1=1
            """
            params: list[Any] = []
            if topic:
                sql += " AND topic = ?"
                params.append(topic)
            if not allow_local_only:
                sql += " AND privacy_level != 'local_only'"
            sql += " ORDER BY is_active DESC, updated_at DESC LIMIT ?"
            params.append(max(1, int(limit_nodes)))
            doc_rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
            node_ids = {r["doc_id"] for r in doc_rows}
            by_id = {r["doc_id"]: r for r in doc_rows}

            rel_rows = conn.execute(
                "SELECT source_doc_id, target_doc_id, relation_type, shared_value, confidence FROM relations ORDER BY id ASC"
            ).fetchall()
            raw_relations_total = len(rel_rows)
            mem_counts = {
                r["doc_id"]: int(r["c"])
                for r in conn.execute("SELECT doc_id, COUNT(*) AS c FROM memory_log WHERE doc_id != '' GROUP BY doc_id").fetchall()
            }
            ev_counts = {
                r["doc_id"]: int(r["c"])
                for r in conn.execute("SELECT doc_id, COUNT(*) AS c FROM events WHERE doc_id != '' GROUP BY doc_id").fetchall()
            }
            ent_counts = {
                r["doc_id"]: int(r["c"])
                for r in conn.execute("SELECT doc_id, COUNT(*) AS c FROM entities GROUP BY doc_id").fetchall()
            }
            tag_counts = {
                r["doc_id"]: int(r["c"])
                for r in conn.execute("SELECT doc_id, COUNT(*) AS c FROM document_tags WHERE status != 'rejected' GROUP BY doc_id").fetchall()
            }
            tbl_counts = {
                r["doc_id"]: int(r["c"])
                for r in conn.execute("SELECT doc_id, COUNT(*) AS c FROM tables_data GROUP BY doc_id").fetchall()
            }
            todo_counts = {
                r["doc_id"]: int(r["c"])
                for r in conn.execute("SELECT doc_id, COUNT(*) AS c FROM todo_items WHERE doc_id != '' AND done = 0 GROUP BY doc_id").fetchall()
            }

            ent_tag_rows: list[sqlite3.Row] = []
            tag_labels: dict[str, str] = {}
            if include_entities and node_ids:
                tag_labels = {
                    r["tag_type"]: str(r["label"])
                    for r in conn.execute("SELECT tag_type, label FROM tag_definitions").fetchall()
                }
                ph = ",".join("?" for _ in node_ids)
                ent_tag_rows = conn.execute(
                    f"""
                    SELECT DISTINCT doc_id, tag_type, value, normalized_value
                    FROM document_tags
                    WHERE doc_id IN ({ph})
                      AND status != 'rejected'
                      AND tag_type IN (
                        'inn', 'phone', 'email', 'iban', 'doc_number',
                        'counterparty', 'organization', 'person',
                        'case_number', 'tax_id_eu', 'cadastral_number', 'sku', 'project_code'
                      )
                    ORDER BY doc_id, tag_type
                    """,
                    list(node_ids),
                ).fetchall()

        directed_types = {"supersedes", "has_attachment", "attachment_of"}
        seen: set[tuple[str, str, str, str]] = set()
        edges: list[dict[str, Any]] = []
        rel_types_all: set[str] = set()
        degree: dict[str, int] = {did: 0 for did in node_ids}
        edge_breakdown: dict[str, int] = {}

        for r in rel_rows:
            src = r["source_doc_id"]
            dst = r["target_doc_id"]
            if src not in node_ids or dst not in node_ids or src == dst:
                continue
            rtype = str(r["relation_type"])
            sval = str(r["shared_value"] or "")
            if rtype == "attachment_of":
                src, dst, rtype = dst, src, "has_attachment"
            rel_types_all.add(rtype)
            if hide_semantic and rtype == "semantic_similar":
                continue
            if relation_type and rtype != relation_type:
                continue
            if rtype in directed_types:
                key = (src, dst, rtype, sval)
                u, v = src, dst
            else:
                a, b = (src, dst) if src <= dst else (dst, src)
                key = (a, b, rtype, sval)
                u, v = a, b
            if key in seen:
                continue
            seen.add(key)
            degree[u] = degree.get(u, 0) + 1
            degree[v] = degree.get(v, 0) + 1
            cat, rlabel = _classify_relation(rtype)
            edge_breakdown[cat] = edge_breakdown.get(cat, 0) + 1
            edges.append(
                {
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
                }
            )

        nodes: list[dict[str, Any]] = [
            {
                "id": r["doc_id"],
                "node_type": "document",
                "label": r["filename"],
                "filename": r["filename"],
                "topic": r["topic"],
                "summary": r["summary"],
                "page_count": int(r["page_count"]),
                "quality_tier": r["quality_tier"],
                "is_active": bool(r["is_active"]),
                "superseded_by": r["superseded_by"] or "",
                "privacy_level": r["privacy_level"],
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
                bucket = ent_buckets.setdefault(
                    (ttype, norm),
                    {"tag_type": ttype, "value": val, "norm": norm, "docs": []},
                )
                if er["doc_id"] not in bucket["docs"]:
                    bucket["docs"].append(er["doc_id"])

            # Prioritize shared entities (>= 2 docs) first, then key identifiers, up to 40 entity hubs
            priority_types = {"inn": 0, "phone": 1, "doc_number": 2, "iban": 3, "email": 4, "counterparty": 5}
            ranked_ents = sorted(
                ent_buckets.values(),
                key=lambda b: (-len(b["docs"]), priority_types.get(b["tag_type"], 9), b["value"]),
            )[:40]
            for b in ranked_ents:
                ent_id = f"ent:{b['tag_type']}:{b['norm']}"
                tlabel = tag_labels.get(b["tag_type"], b["tag_type"])
                all_priv = all(by_id[did]["privacy_level"] == "local_only" for did in b["docs"] if did in by_id)
                nodes.append(
                    {
                        "id": ent_id,
                        "node_type": "entity",
                        "label": f"{tlabel}: {b['value']}",
                        "filename": b["value"],
                        "topic": tlabel,
                        "summary": f"Реквизит «{b['value']}» встречается в {len(b['docs'])} док.",
                        "page_count": 0,
                        "quality_tier": b["tag_type"],
                        "is_active": True,
                        "superseded_by": "",
                        "privacy_level": "local_only" if all_priv else "standard",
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
                all_priv = all(d["privacy_level"] == "local_only" for d in tdocs)
                nodes.append(
                    {
                        "id": tid,
                        "node_type": "topic",
                        "label": tname,
                        "filename": tname,
                        "topic": tname,
                        "summary": f"Тематический раздел: {len(tdocs)} док.",
                        "page_count": sum(int(d["page_count"]) for d in tdocs),
                        "quality_tier": "topic",
                        "is_active": True,
                        "superseded_by": "",
                        "privacy_level": "local_only" if all_priv else "standard",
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
        }

    def get_doc_paths_map(self, doc_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Batch-fetch archive/original path metadata for building evidence links without N+1 queries."""
        clean_ids = list(dict.fromkeys(str(did).strip() for did in doc_ids if str(did).strip()))
        if not clean_ids:
            return {}
        out: dict[str, dict[str, Any]] = {}
        with self._connect() as conn:
            for idx in range(0, len(clean_ids), 200):
                batch = clean_ids[idx : idx + 200]
                placeholders = ",".join("?" for _ in batch)
                rows = conn.execute(
                    f"""
                    SELECT doc_id, filename, original_filename, archive_path, original_path,
                           doc_type, topic, doc_date, privacy_level
                    FROM documents
                    WHERE doc_id IN ({placeholders})
                    """,
                    batch,
                ).fetchall()
                for r in rows:
                    out[r["doc_id"]] = dict(r)
        return out

    def prune_non_vlm_screenshots(self, root_dir: Path, parsed_dir: Path | None = None) -> dict[str, Any]:
        """Remove cached PNGs for non-VLM pages while keeping active needs_vlm_ocr=1 screenshots."""
        root_res = root_dir.resolve()
        parsed_res = (parsed_dir or (root_res / "data" / "parsed")).resolve()
        deleted_files = 0
        cleared_rows = 0
        kept_vlm = 0
        freed_bytes = 0

        with self._connect() as conn:
            vlm_rows = conn.execute(
                "SELECT screenshot_path FROM pages WHERE needs_vlm_ocr = 1 AND screenshot_path != ''"
            ).fetchall()
            keep_abs: set[Path] = set()
            for r in vlm_rows:
                rel = str(r["screenshot_path"] or "").strip()
                if rel:
                    p = Path(rel)
                    keep_abs.add((p if p.is_absolute() else (root_res / p)).resolve())
            kept_vlm = len(keep_abs)

            non_vlm_rows = conn.execute(
                "SELECT id, screenshot_path FROM pages WHERE needs_vlm_ocr = 0 AND screenshot_path != ''"
            ).fetchall()
            for r in non_vlm_rows:
                rel = str(r["screenshot_path"] or "").strip()
                if rel:
                    p = Path(rel)
                    target = (p if p.is_absolute() else (root_res / p)).resolve()
                    if target.is_relative_to(parsed_res) and target.is_file() and target not in keep_abs:
                        try:
                            freed_bytes += target.stat().st_size
                            target.unlink(missing_ok=True)
                            deleted_files += 1
                        except OSError:
                            pass
                conn.execute("UPDATE pages SET screenshot_path = '' WHERE id = ?", (int(r["id"]),))
                cleared_rows += 1
            conn.commit()

        if parsed_res.is_dir():
            for png in parsed_res.glob("*_p*.png"):
                rp = png.resolve()
                if rp not in keep_abs:
                    try:
                        freed_bytes += png.stat().st_size
                        png.unlink(missing_ok=True)
                        deleted_files += 1
                    except OSError:
                        pass

        self.log_history(
            event_type="screenshots_pruned",
            doc_id="",
            actor="maintenance",
            details={"deleted_files": deleted_files, "cleared_rows": cleared_rows, "kept_vlm": kept_vlm},
        )
        return {
            "ok": True,
            "deleted_files": deleted_files,
            "cleared_rows": cleared_rows,
            "kept_vlm_screenshots": kept_vlm,
            "freed_bytes": freed_bytes,
        }

    # ------------------------------------------------------------------
    # Notebooks & To-Do checklists (v2) with local_only privacy isolation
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
        clean_title = (title or "").strip()
        if not clean_title:
            raise ValueError("Название задачи не может быть пустым")
        if priority not in {"low", "normal", "high"}:
            priority = "normal"
        if privacy_level not in {"standard", "local_only"}:
            raise ValueError("privacy_level must be 'standard' or 'local_only'")
        now = _utc_now()
        final_privacy = privacy_level
        clean_doc_id = (doc_id or "").strip()
        nb_id = int(notebook_id or 0)
        with self._connect() as conn:
            if clean_doc_id:
                d_row = conn.execute("SELECT privacy_level FROM documents WHERE doc_id = ?", (clean_doc_id,)).fetchone()
                if d_row and d_row["privacy_level"] == "local_only":
                    if not allow_local_only:
                        return {"ok": False, "blocked": True, "error": "Документ помечен как local_only."}
                    final_privacy = "local_only"
            if nb_id:
                n_row = conn.execute("SELECT privacy_level FROM notebooks WHERE id = ?", (nb_id,)).fetchone()
                if n_row and n_row["privacy_level"] == "local_only":
                    if not allow_local_only:
                        return {"ok": False, "blocked": True, "error": "Блокнот помечен как local_only."}
                    final_privacy = "local_only"
            if not allow_local_only and final_privacy == "local_only":
                return {"ok": False, "blocked": True, "error": "Создание local_only задач запрещено в cloud-safe MCP."}

            cur = conn.execute(
                """
                INSERT INTO todo_items
                (title, done, priority, due_date, topic, notes, doc_id, notebook_id, privacy_level, created_by, completed_at, created_at, updated_at)
                VALUES (?, 0, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?)
                """,
                (
                    clean_title,
                    priority,
                    (due_date or "").strip(),
                    (topic or "Задачи").strip(),
                    (notes or "").strip(),
                    clean_doc_id,
                    nb_id,
                    final_privacy,
                    created_by,
                    now,
                    now,
                ),
            )
            todo_id = int(cur.lastrowid or 0)
            conn.commit()
            row = conn.execute(
                """
                SELECT t.*, COALESCE(d.filename, '') AS doc_filename
                FROM todo_items t
                LEFT JOIN documents d ON d.doc_id = t.doc_id
                WHERE t.id = ?
                """,
                (todo_id,),
            ).fetchone()
        self.log_history(
            event_type="todo_created",
            doc_id=clean_doc_id,
            actor=created_by,
            privacy_level=final_privacy,
            details={"todo_id": todo_id, "title": clean_title[:120]},
        )
        return dict(row) if row else {"id": todo_id, "title": clean_title, "done": 0}

    def list_todos(
        self,
        *,
        done: bool | None = None,
        topic: str | None = None,
        doc_id: str | None = None,
        notebook_id: int | None = None,
        privacy_level: str | None = None,
        allow_local_only: bool = True,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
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
        if not allow_local_only:
            sql += (
                " AND COALESCE(t.privacy_level, 'standard') != 'local_only'"
                " AND COALESCE(d.privacy_level, 'standard') != 'local_only'"
                " AND COALESCE(n.privacy_level, 'standard') != 'local_only'"
            )
        elif privacy_level in {"standard", "local_only"}:
            sql += " AND COALESCE(t.privacy_level, 'standard') = ?"
            params.append(privacy_level)
        sql += " ORDER BY t.done ASC, CASE t.priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END, t.due_date ASC, t.updated_at DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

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
        now = _utc_now()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM todo_items WHERE id = ?", (todo_id,)).fetchone()
            if not row:
                return {"ok": False, "error": f"Задача {todo_id} не найдена"}
            if not allow_local_only and (
                row["privacy_level"] == "local_only"
                or (row["doc_id"] and self._is_doc_blocked(conn, row["doc_id"], False))
            ):
                return {"ok": False, "blocked": True, "error": "Доступ заблокирован политикой приватности (local_only)."}

            new_title = title.strip() if (title is not None and title.strip()) else row["title"]
            new_done = (1 if done else 0) if done is not None else int(row["done"])
            new_prio = priority if priority in {"low", "normal", "high"} else row["priority"]
            new_due = due_date.strip() if due_date is not None else row["due_date"]
            new_topic = (topic.strip() or "Задачи") if topic is not None else row["topic"]
            new_notes = notes.strip() if notes is not None else row["notes"]
            new_doc_id = doc_id.strip() if doc_id is not None else row["doc_id"]
            new_priv = privacy_level if privacy_level in {"standard", "local_only"} else row["privacy_level"]
            if new_doc_id and self._is_doc_blocked(conn, new_doc_id, False):
                if not allow_local_only:
                    return {"ok": False, "blocked": True, "error": "Документ помечен как local_only."}
                new_priv = "local_only"
            completed_at = now if (new_done == 1 and int(row["done"]) == 0) else ("" if new_done == 0 else row["completed_at"])

            conn.execute(
                """
                UPDATE todo_items
                SET title = ?, done = ?, priority = ?, due_date = ?, topic = ?, notes = ?,
                    doc_id = ?, privacy_level = ?, completed_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_title, new_done, new_prio, new_due, new_topic, new_notes, new_doc_id, new_priv, completed_at, now, todo_id),
            )
            conn.commit()
            updated = conn.execute(
                """
                SELECT t.*, COALESCE(d.filename, '') AS doc_filename
                FROM todo_items t
                LEFT JOIN documents d ON d.doc_id = t.doc_id
                WHERE t.id = ?
                """,
                (todo_id,),
            ).fetchone()
        self.log_history(
            event_type="todo_updated",
            doc_id=new_doc_id,
            actor=actor,
            privacy_level=new_priv,
            details={"todo_id": todo_id, "done": bool(new_done)},
        )
        return {"ok": True, "todo": dict(updated) if updated else {}}

    def delete_todo(self, todo_id: int, *, actor: str = "user", allow_local_only: bool = True) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT privacy_level, doc_id FROM todo_items WHERE id = ?", (todo_id,)).fetchone()
            if not row:
                return {"ok": False, "error": "Задача не найдена"}
            if not allow_local_only and row["privacy_level"] == "local_only":
                return {"ok": False, "blocked": True, "error": "Доступ заблокирован политикой приватности (local_only)."}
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
        if privacy_level not in {"standard", "local_only"}:
            raise ValueError("privacy_level must be 'standard' or 'local_only'")
        now = _utc_now()
        clean_doc_id = (doc_id or "").strip()
        with self._connect() as conn:
            if notebook_id:
                existing = conn.execute("SELECT * FROM notebooks WHERE id = ?", (int(notebook_id),)).fetchone()
                if not existing:
                    return {"ok": False, "error": f"Блокнот {notebook_id} не найден"}
                if not allow_local_only and existing["privacy_level"] == "local_only":
                    return {"ok": False, "blocked": True, "error": "Доступ заблокирован политикой приватности (local_only)."}
                new_title = title.strip() or existing["title"]
                new_topic = topic.strip() or existing["topic"]
                if append and content.strip():
                    prev = existing["content"].rstrip()
                    new_content = f"{prev}\n\n{content.strip()}" if prev else content.strip()
                else:
                    new_content = content if content != "" or not append else existing["content"]
                new_doc = clean_doc_id if doc_id != "" else existing["doc_id"]
                new_pinned = (1 if pinned else 0) if pinned is not None else int(existing["pinned"])
                new_priv = privacy_level if privacy_level in {"standard", "local_only"} else existing["privacy_level"]
                if new_doc and self._is_doc_blocked(conn, new_doc, False):
                    if not allow_local_only:
                        return {"ok": False, "blocked": True, "error": "Документ помечен как local_only."}
                    new_priv = "local_only"
                conn.execute(
                    """
                    UPDATE notebooks
                    SET title = ?, topic = ?, content = ?, doc_id = ?, pinned = ?, privacy_level = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (new_title, new_topic, new_content, new_doc, new_pinned, new_priv, now, int(notebook_id)),
                )
                conn.commit()
                nb_id = int(notebook_id)
                ev_type = "notebook_updated"
            else:
                clean_title = (title or "").strip() or "Новый блокнот"
                final_priv = privacy_level
                if clean_doc_id and self._is_doc_blocked(conn, clean_doc_id, False):
                    if not allow_local_only:
                        return {"ok": False, "blocked": True, "error": "Документ помечен как local_only."}
                    final_priv = "local_only"
                if not allow_local_only and final_priv == "local_only":
                    return {"ok": False, "blocked": True, "error": "Создание local_only блокнотов запрещено в cloud-safe MCP."}
                cur = conn.execute(
                    """
                    INSERT INTO notebooks
                    (title, topic, content, doc_id, pinned, privacy_level, created_by, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        clean_title,
                        (topic or "Заметки").strip(),
                        content or "",
                        clean_doc_id,
                        1 if pinned else 0,
                        final_priv,
                        created_by,
                        now,
                        now,
                    ),
                )
                nb_id = int(cur.lastrowid or 0)
                conn.commit()
                ev_type = "notebook_created"
                new_doc = clean_doc_id
                new_priv = final_priv

            row = conn.execute(
                """
                SELECT n.*, COALESCE(d.filename, '') AS doc_filename
                FROM notebooks n
                LEFT JOIN documents d ON d.doc_id = n.doc_id
                WHERE n.id = ?
                """,
                (nb_id,),
            ).fetchone()
        self.log_history(event_type=ev_type, doc_id=new_doc, actor=created_by, privacy_level=new_priv, details={"notebook_id": nb_id})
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
        if not allow_local_only:
            sql += " AND COALESCE(n.privacy_level, 'standard') != 'local_only' AND COALESCE(d.privacy_level, 'standard') != 'local_only'"
        elif privacy_level in {"standard", "local_only"}:
            sql += " AND COALESCE(n.privacy_level, 'standard') = ?"
            params.append(privacy_level)
        sql += " ORDER BY n.pinned DESC, n.updated_at DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def get_notebook(self, notebook_id: int, *, allow_local_only: bool = True) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT n.*, COALESCE(d.filename, '') AS doc_filename
                FROM notebooks n
                LEFT JOIN documents d ON d.doc_id = n.doc_id
                WHERE n.id = ?
                """,
                (int(notebook_id),),
            ).fetchone()
            if not row:
                return None
            if not allow_local_only and row["privacy_level"] == "local_only":
                return {"blocked": True, "error": "Доступ заблокирован политикой приватности (local_only)."}
            return dict(row)

    def delete_notebook(self, notebook_id: int, *, actor: str = "user", allow_local_only: bool = True) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT privacy_level FROM notebooks WHERE id = ?", (int(notebook_id),)).fetchone()
            if not row:
                return {"ok": False, "error": "Блокнот не найден"}
            if not allow_local_only and row["privacy_level"] == "local_only":
                return {"ok": False, "blocked": True, "error": "Доступ заблокирован политикой приватности (local_only)."}
            conn.execute("DELETE FROM notebooks WHERE id = ?", (int(notebook_id),))
            conn.commit()
        self.log_history(event_type="notebook_deleted", actor=actor, details={"notebook_id": notebook_id})
        return {"ok": True, "deleted": notebook_id}
