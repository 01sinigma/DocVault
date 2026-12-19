"""Document ingestion pipeline, safe ZIP/EML unpacker, quarantine handler, and folder watcher."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import queue
import re
import shutil
import tempfile
import threading
import time
import zipfile
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

import numpy as np

from .config import (
    HarnessConfig,
    check_sensitive_system_path,
    normalize_folder_path,
    sanitize_windows_filename,
    to_portable_relpath,
)
from .i18n import t as i18n_t
from .crypto_vault import (
    get_active_vault_session,
    refresh_active_vault_session,
    resolve_runtime_db_path,
    seal_active_vault_session,
    write_protected_bytes,
    write_protected_text,
)
from .db import HarnessDB
from .embedder import LocalEmbedder
from .logging_utils import log_event
from .parser import (
    SUPPORTED_EXTENSIONS,
    DocumentParser,
    build_chunk_header,
    build_parent_child_chunks,
    compute_image_dhash,
    extract_dynamic_tags_from_page_and_tables,
    normalize_multilingual_date,
    render_pdf_page_png,
)

_INGEST_THREAD_LOCK = threading.RLock()
_WATCHED_SYNC_LOCK = threading.Lock()
_ZIP_MAX_FILES = 500
_ZIP_MAX_TOTAL_BYTES = 256 * 1024 * 1024
_ZIP_MAX_RATIO = 100
_ZIP_MAX_DEPTH = 3
_TEMP_UPLOAD_SUFFIXES = (".crdownload", ".part", ".tmp", ".download", ".partial")
_IGNORED_FILENAMES = {".ds_store", "thumbs.db", "desktop.ini"}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _safe_topic_folder(archive_dir: Path, topic: str, *, max_depth: int = 4) -> Path:
    _, clean_parts, _ = normalize_folder_path(topic, default_topic="Без_темы", max_depth=max_depth)
    arch_root = archive_dir.resolve()
    target = arch_root.joinpath(*clean_parts).resolve()
    if not target.is_relative_to(arch_root):
        target = arch_root / "Без_темы"
    target.mkdir(parents=True, exist_ok=True)
    return target


def extract_best_doc_date_with_source(entities: list[dict[str, Any]], fallback_path: Path) -> tuple[str, str]:
    """Extract normalized YYYY-MM-DD document date with provenance ('content' vs 'mtime_fallback')."""
    for ent in entities:
        if ent.get("entity_type") == "date":
            norm = str(ent.get("normalized_value") or "").strip()
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", norm):
                return norm, "content"
            m = re.match(r"^(\d{2})[./-](\d{2})[./-](\d{4})$", str(ent.get("value") or "").strip())
            if m:
                return f"{m.group(3)}-{m.group(2)}-{m.group(1)}", "content"
    try:
        ts = fallback_path.stat().st_mtime
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d"), "mtime_fallback"
    except Exception:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d"), "mtime_fallback"


def extract_best_doc_date(entities: list[dict[str, Any]], fallback_path: Path) -> str:
    """Extract normalized YYYY-MM-DD document date from entities or fallback to file mtime."""
    dt, _ = extract_best_doc_date_with_source(entities, fallback_path)
    return dt


def build_canonical_filename(
    original_name: str,
    topic: str,
    doc_date: str | None = None,
    custom_stem: str | None = None,
    *,
    topic_mode: str = "leaf",
    max_rel_path_len: int = 180,
) -> str:
    """Build portable Windows/macOS/Linux filename YYYY-MM-DD_<Topic>_<CleanStem>.ext respecting MAX_PATH budget."""
    p = Path(original_name)
    ext = p.suffix.lower()
    stem = (custom_stem or p.stem).strip()
    stem = re.sub(r"^\d{4}[-_.]\d{2}[-_.]\d{2}[_\s-]+", "", stem)

    norm_topic, parts, _ = normalize_folder_path(topic or "Без_темы")
    if topic_mode == "top":
        topic_label = parts[0]
    elif topic_mode == "full":
        topic_label = "_".join(parts)
    else:
        topic_label = parts[-1]

    clean_topic = re.sub(r"[^\w\-]+", "_", topic_label, flags=re.UNICODE).strip("_") or "Без_темы"
    # Strip any topic prefix already present to avoid doubling prefixes on folder moves
    for seg in (clean_topic, "_".join(parts), parts[0]):
        seg_clean = re.sub(r"[^\w\-]+", "_", seg, flags=re.UNICODE).strip("_")
        if seg_clean and stem.lower().startswith(seg_clean.lower() + "_"):
            stem = stem[len(seg_clean) + 1 :]

    clean_stem = re.sub(r"[^\w\-]+", "_", stem, flags=re.UNICODE)
    clean_stem = re.sub(r"_+", "_", clean_stem).strip("_")[:90] or "document"
    date_part = doc_date if (doc_date and re.fullmatch(r"\d{4}-\d{2}-\d{2}", doc_date)) else datetime.now(timezone.utc).strftime("%Y-%m-%d")

    prefix = f"{date_part}_{clean_topic}_"
    budget_for_file = max(36, int(max_rel_path_len) - len(f"data/archive/{norm_topic}/"))
    avail_stem = max(12, budget_for_file - len(prefix) - len(ext))
    if len(clean_stem) > avail_stem:
        clean_stem = clean_stem[:avail_stem].rstrip("_-") or "doc"

    candidate = f"{prefix}{clean_stem}{ext}"
    return sanitize_windows_filename(candidate, max_len=max(40, budget_for_file))


def preserve_original_file(src: Path, originals_dir: Path, doc_id: str, doc_date: str) -> Path:
    """Save an untouched copy of the original file under data/originals/<YYYY>/<doc_id8>_<orig>."""
    year = doc_date[:4] if len(doc_date) >= 4 and doc_date[:4].isdigit() else datetime.now(timezone.utc).strftime("%Y")
    dest_dir = originals_dir / year
    dest_dir.mkdir(parents=True, exist_ok=True)
    safe_name = sanitize_windows_filename(src.name, max_len=110)
    dest = dest_dir / f"{doc_id[:8]}_{safe_name}"
    if not dest.exists():
        shutil.copy2(str(src), str(dest))
    return dest


def move_to_topic_folder(
    current_path: Path,
    archive_dir: Path,
    topic: str,
    doc_id: str,
    target_name: str | None = None,
) -> Path:
    dest_dir = _safe_topic_folder(archive_dir, topic)
    safe_target = sanitize_windows_filename(target_name or current_path.name, max_len=130)
    dest = dest_dir / safe_target
    if dest.exists() and dest.resolve() != current_path.resolve():
        p = Path(safe_target)
        dest = dest_dir / f"{p.stem[:96]}_{doc_id[:8]}{p.suffix}"
    if current_path.resolve() != dest.resolve():
        shutil.move(str(current_path), str(dest))
    return dest


def _quarantine_file(
    file_path: Path,
    cfg: HarnessConfig,
    db: HarnessDB,
    reason: str,
    *,
    move_from_inbox: bool,
) -> dict[str, Any]:
    cfg.quarantine_dir.mkdir(parents=True, exist_ok=True)
    safe_name = sanitize_windows_filename(file_path.name, max_len=120)
    dest = cfg.quarantine_dir / safe_name
    if dest.exists():
        dest = cfg.quarantine_dir / f"{int(time.time())}_{safe_name}"
    if move_from_inbox:
        shutil.move(str(file_path), str(dest))
    else:
        shutil.copy2(str(file_path), str(dest))
    err_note = dest.with_name(f"{dest.name}.error.txt")
    err_note.write_text(f"File: {file_path.name}\nError: {reason}\n", encoding="utf-8")
    db.log_history(
        event_type="quarantined",
        doc_id="",
        actor="ingest",
        details={"filename": safe_name, "quarantine_path": to_portable_relpath(dest, cfg.root_dir), "reason": reason},
    )
    log_event(
        cfg.logs_dir,
        "ingest",
        "quarantined",
        {"filename": safe_name, "quarantine_path": to_portable_relpath(dest, cfg.root_dir), "reason": reason},
        level="WARNING",
    )
    return {"status": "quarantined", "filename": file_path.name, "reason": reason, "quarantine_path": str(dest)}


def _decode_zip_member_name(info: zipfile.ZipInfo) -> str:
    """Recover UTF-8 or Windows CP866 member names when flag bit 0x800 is absent."""
    if info.flag_bits & 0x800:
        return info.filename
    try:
        raw_bytes = info.filename.encode("cp437")
    except UnicodeEncodeError:
        return info.filename
    for enc in ("utf-8", "cp866", "cp1251"):
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return info.filename


def _extract_zip_safely(
    zip_path: Path,
    dest_dir: Path,
    *,
    logs_dir: Path | None = None,
    max_files: int = _ZIP_MAX_FILES,
    max_total_bytes: int = _ZIP_MAX_TOTAL_BYTES,
    max_ratio: int = _ZIP_MAX_RATIO,
    _depth: int = 0,
    _max_depth: int = _ZIP_MAX_DEPTH,
    _state: dict[str, int] | None = None,
) -> list[Path]:
    """Safely extract ZIP contents with zip-slip, zip-bomb, CP866 filename, and nested ZIP support."""
    if _depth > _max_depth:
        raise ValueError(f"Превышена максимальная глубина вложенных ZIP-архивов ({_max_depth}).")

    state = _state if _state is not None else {"files": 0, "bytes": 0}
    extracted: list[Path] = []
    dest_root = dest_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            # Reject symlinks inside ZIP (Unix external_attr S_IFLNK = 0o120000)
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                log_event(logs_dir, "ingest", "zip_symlink_blocked", {"zip": zip_path.name, "member": info.filename}, level="WARNING")
                continue

            member_raw = _decode_zip_member_name(info)
            raw_posix = member_raw.replace("\\", "/")
            posix_parts = PurePosixPath(raw_posix).parts
            if (
                raw_posix.startswith("/")
                or (posix_parts and ":" in posix_parts[0])
                or ".." in posix_parts
            ):
                log_event(
                    logs_dir,
                    "ingest",
                    "zip_slip_blocked",
                    {"zip": zip_path.name, "member": member_raw},
                    level="WARNING",
                )
                continue
            rel_parts = [p for p in posix_parts if p not in ("", ".", "/")]
            if not rel_parts:
                continue
            member_name = rel_parts[-1]
            if (
                not member_name
                or member_name.startswith(".")
                or member_name.startswith("._")
                or member_name.lower() in _IGNORED_FILENAMES
                or any(seg == "__MACOSX" or seg.startswith(".") for seg in rel_parts[:-1])
            ):
                continue

            # Pre-check declared header bounds against zip-bomb
            comp_sz = max(1, int(info.compress_size or 0))
            if info.file_size > max_total_bytes or (info.file_size > 1024 * 1024 and (info.file_size / comp_sz) > max_ratio):
                raise ValueError(f"ZIP bomb blocked (declared size/ratio exceeded): {member_name}")

            state["files"] += 1
            if state["files"] > max_files:
                raise ValueError(f"Превышен лимит файлов в ZIP ({max_files}).")

            safe_parts = [sanitize_windows_filename(seg, max_len=90) for seg in rel_parts[:-1]] + [
                sanitize_windows_filename(member_name, max_len=110)
            ]
            target = (dest_root / Path(*safe_parts)).resolve()
            if not target.is_relative_to(dest_root):
                log_event(
                    logs_dir,
                    "ingest",
                    "zip_slip_blocked",
                    {"zip": zip_path.name, "member": member_raw},
                    level="WARNING",
                )
                continue
            target.parent.mkdir(parents=True, exist_ok=True)

            written_for_entry = 0
            with zf.open(info, "r") as src, target.open("wb") as dst:
                while True:
                    chunk = src.read(65536)
                    if not chunk:
                        break
                    written_for_entry += len(chunk)
                    state["bytes"] += len(chunk)
                    if state["bytes"] > max_total_bytes:
                        raise ValueError(f"Превышен суммарный лимит распаковки ZIP ({max_total_bytes // (1024 * 1024)} MB).")
                    if written_for_entry > 1024 * 1024 and (written_for_entry / comp_sz) > max_ratio:
                        raise ValueError(f"ZIP bomb blocked (stream ratio > {max_ratio}x): {member_name}")
                    dst.write(chunk)

            if target.suffix.lower() == ".zip":
                nested_dir = target.parent / f"{target.stem}_zip"
                nested_dir.mkdir(parents=True, exist_ok=True)
                try:
                    extracted.extend(
                        _extract_zip_safely(
                            target,
                            nested_dir,
                            logs_dir=logs_dir,
                            max_files=max_files,
                            max_total_bytes=max_total_bytes,
                            max_ratio=max_ratio,
                            _depth=_depth + 1,
                            _max_depth=_max_depth,
                            _state=state,
                        )
                    )
                finally:
                    target.unlink(missing_ok=True)
            else:
                extracted.append(target)
    return extracted


def _is_ignored_inbox_file(path: Path, inbox_root: Path | None = None) -> bool:
    name = path.name
    low = name.lower()
    if (
        name.startswith(".")
        or name.startswith("_")
        or name.startswith("~$")
        or low in _IGNORED_FILENAMES
        or any(low.endswith(suf) for suf in _TEMP_UPLOAD_SUFFIXES)
    ):
        return True
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True

    check_parts: tuple[str, ...] = ()
    if inbox_root is not None:
        try:
            rel = path.relative_to(inbox_root)
            check_parts = rel.parts[:-1]
            cur = inbox_root
            for part in rel.parts[:-1]:
                cur = cur / part
                if cur.is_symlink():
                    return True
        except ValueError:
            check_parts = path.parts[:-1]
    else:
        check_parts = path.parts[:-1]

    for seg in check_parts:
        s_low = seg.lower()
        if seg.startswith(".") or seg.startswith("_") or s_low == "__macosx":
            if s_low == "_private":
                # Keep _private discoverable if any legacy files exist there so they migrate cleanly into standard archive
                continue
            return True
    return False


def _detect_inbox_hints(file_path: Path, cfg: HarnessConfig) -> tuple[str | None, str]:
    """Return (topic_hint, 'standard') based on inbox subfolder path (supports nested folders)."""
    resolved = file_path.resolve()
    for root in cfg.all_inbox_dirs:
        root_res = root.resolve()
        if resolved.is_relative_to(root_res):
            rel = resolved.relative_to(root_res)
            dir_parts = [p.strip() for p in rel.parts[:-1] if p.strip()]
            dir_parts = [p for p in dir_parts if p.lower() != "_private"]
            if dir_parts:
                raw_topic = "/".join(dir_parts)
                return cfg.resolve_existing_topic(raw_topic), "standard"
            return None, "standard"
    return None, "standard"


def _detect_inbox_topic_hint(file_path: Path, cfg: HarnessConfig) -> str | None:
    topic_hint, _ = _detect_inbox_hints(file_path, cfg)
    return topic_hint


def _is_inside_any_inbox(file_path: Path, cfg: HarnessConfig) -> bool:
    resolved = file_path.resolve()
    return any(resolved.is_relative_to(d.resolve()) for d in cfg.all_inbox_dirs)


def _cleanup_empty_inbox_subdirs(orig_path: Path, cfg: HarnessConfig) -> None:
    """Remove empty temporary user subfolders (depth > drop depth) inside INBOX_DROP_HERE/ after ingestion."""
    keep_roots = {d.resolve() for d in cfg.all_inbox_dirs}
    # Keep depth=1 configured topic drop folders
    keep_drop: set[Path] = set()
    for extra_dir in cfg.extra_inbox_dirs:
        er = extra_dir.resolve()
        for t in cfg.topic_categories:
            if t != cfg.default_topic:
                top = t.split("/")[0]
                keep_drop.add((er / top).resolve())

    cur = orig_path.parent
    for _ in range(8):
        try:
            cur_res = cur.resolve()
        except OSError:
            break
        if cur_res in keep_roots or cur_res in keep_drop:
            break
        if not any(cur_res.is_relative_to(r) for r in keep_roots):
            break
        try:
            if any(cur.iterdir()):
                break
            cur.rmdir()
        except OSError:
            break
        cur = cur.parent


def count_pending_inbox_files(cfg: HarnessConfig) -> int:
    seen: set[Path] = set()
    count = 0
    for inbox_dir in cfg.all_inbox_dirs:
        if not inbox_dir.exists():
            continue
        for item in inbox_dir.rglob("*"):
            if item.is_file() and not _is_ignored_inbox_file(item, inbox_dir):
                rp = item.resolve()
                if rp not in seen:
                    seen.add(rp)
                    count += 1
    return count


def _ingest_zip(
    zip_path: Path,
    cfg: HarnessConfig,
    db: HarnessDB,
    parser: DocumentParser,
    embedder: LocalEmbedder,
    *,
    move_from_inbox: bool,
    forced_topic: str | None = None,
    privacy_level: str = "standard",
    defer_obsidian_export: bool = False,
) -> dict[str, Any]:
    if zip_path.stat().st_size == 0:
        return _quarantine_file(zip_path, cfg, db, "Пустой ZIP-архив (0 байт)", move_from_inbox=move_from_inbox)
    zip_id = sha256_file(zip_path)
    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="harness_zip_") as tmpdir:
        tmp_root = Path(tmpdir).resolve()
        try:
            files = _extract_zip_safely(zip_path, tmp_root, logs_dir=cfg.logs_dir)
        except Exception as exc:
            log_event(cfg.logs_dir, "ingest", "zip_extract_failed", {"filename": zip_path.name, "error": str(exc)}, level="WARNING")
            return _quarantine_file(zip_path, cfg, db, _safe_exc_summary(exc), move_from_inbox=move_from_inbox)

        for item in files:
            if item.suffix.lower() in SUPPORTED_EXTENSIONS and item.suffix.lower() != ".zip":
                rel_sub = ""
                try:
                    parent_rel = item.resolve().relative_to(tmp_root).parent
                    parts = [p for p in parent_rel.parts if p not in (".", "") and not p.endswith("_zip")]
                    if parts:
                        rel_sub = "/".join(parts)
                except Exception:
                    rel_sub = ""
                combined_topic = forced_topic
                if rel_sub:
                    combined_topic = f"{forced_topic}/{rel_sub}" if forced_topic else rel_sub
                res = ingest_file(
                    item,
                    cfg,
                    db,
                    parser,
                    embedder,
                    move_from_inbox=True,
                    parent_doc_id=zip_id,
                    forced_topic=combined_topic,
                    defer_obsidian_export=True,
                )
                results.append(res)

    arch_zip_dir = cfg.archive_dir / "_archives"
    arch_zip_dir.mkdir(parents=True, exist_ok=True)
    safe_zip_name = sanitize_windows_filename(zip_path.name, max_len=110)
    dest_zip = arch_zip_dir / f"{zip_id[:8]}_{safe_zip_name}"
    if move_from_inbox:
        shutil.move(str(zip_path), str(dest_zip))
    elif not dest_zip.exists():
        shutil.copy2(str(zip_path), str(dest_zip))

    db.log_history(
        event_type="zip_unpacked",
        doc_id=zip_id,
        actor="ingest",
        details={"filename": safe_zip_name, "children_count": len(results)},
    )
    log_event(
        cfg.logs_dir,
        "ingest",
        "zip_unpacked",
        {"filename": safe_zip_name, "zip_id": zip_id[:12], "children_count": len(results)},
    )
    if not defer_obsidian_export and cfg.auto_export_obsidian and results:
        try:
            from .obsidian_export import export_obsidian_vault

            export_obsidian_vault(cfg, db, export_plain=False)
        except Exception:
            pass
    if cfg.encrypt_vault:
        seal_active_vault_session(cfg)
    return {"status": "zip_unpacked", "filename": zip_path.name, "children": results}


def _unique_duplicate_dest(dup_dir: Path, doc_id: str, orig_name: str) -> Path:
    safe_name = sanitize_windows_filename(orig_name, max_len=110)
    base = dup_dir / f"{doc_id[:8]}_{safe_name}"
    if not base.exists():
        return base
    p = Path(safe_name)
    idx = 2
    while True:
        cand = dup_dir / f"{doc_id[:8]}_{p.stem}_{idx}{p.suffix}"
        if not cand.exists():
            return cand
        idx += 1


def _safe_exc_summary(exc: BaseException) -> str:
    """Return a concise error category without exposing raw tracebacks or internal paths."""
    if isinstance(exc, PermissionError):
        return "Permission denied"
    if isinstance(exc, FileNotFoundError):
        return "File not found"
    if isinstance(exc, OSError):
        return f"I/O error ({type(exc).__name__})"
    if "password" in str(exc).lower():
        return "Password required or invalid password"
    return f"Processing failed ({type(exc).__name__})"


def ingest_file(
    file_path: Path,
    cfg: HarnessConfig,
    db: HarnessDB,
    parser: DocumentParser,
    embedder: LocalEmbedder,
    *,
    move_from_inbox: bool = True,
    force: bool = False,
    parent_doc_id: str = "",
    password: str | None = None,
    forced_topic: str | None = None,
    privacy_level: str = "standard",  # Deprecated no-op kept for signature compatibility
    defer_obsidian_export: bool = False,
) -> dict[str, Any]:
    """Ingest a single file: unpack ZIP/EML, quarantine 0-byte, deduplicate, parse, embed, and store atomically."""
    del privacy_level
    if not file_path.exists() or not file_path.is_file():
        return {"status": "skipped", "reason": "not_found", "path": str(file_path)}
    if file_path.is_symlink():
        return {"status": "blocked", "reason": "symlink_blocked", "path": str(file_path)}
    ext = file_path.suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        return {"status": "skipped", "reason": f"unsupported_ext:{ext}", "path": str(file_path)}

    with _INGEST_THREAD_LOCK:
        # Check 0-byte files BEFORE sha256_file so empty corrupt PDFs/DOCXs go to quarantine instead of _duplicates
        try:
            fsize = file_path.stat().st_size
        except OSError as exc:
            log_event(cfg.logs_dir, "ingest", "file_stat_failed", {"filename": file_path.name, "error": str(exc)}, level="WARNING")
            return {"status": "skipped", "reason": _safe_exc_summary(exc), "path": str(file_path)}
        if fsize == 0:
            res_q = _quarantine_file(file_path, cfg, db, "Пустой файл (0 байт)", move_from_inbox=move_from_inbox)
            if move_from_inbox:
                _cleanup_empty_inbox_subdirs(file_path, cfg)
            return res_q

        if ext == ".zip":
            res_z = _ingest_zip(
                file_path,
                cfg,
                db,
                parser,
                embedder,
                move_from_inbox=move_from_inbox,
                forced_topic=forced_topic,
                defer_obsidian_export=defer_obsidian_export,
            )
            if move_from_inbox:
                _cleanup_empty_inbox_subdirs(file_path, cfg)
            return res_z

        t_start = time.monotonic()
        doc_id = sha256_file(file_path)
        if db.document_exists(doc_id) and not force:
            if move_from_inbox and _is_inside_any_inbox(file_path, cfg):
                dup_dir = cfg.archive_dir / "_duplicates"
                dup_dir.mkdir(parents=True, exist_ok=True)
                shutil.move(str(file_path), str(_unique_duplicate_dest(dup_dir, doc_id, file_path.name)))
                _cleanup_empty_inbox_subdirs(file_path, cfg)
            log_event(cfg.logs_dir, "ingest", "duplicate_skipped", {"doc_id": doc_id[:12], "filename": file_path.name})
            return {"status": "duplicate", "doc_id": doc_id, "filename": file_path.name}

        log_event(
            cfg.logs_dir,
            "ingest",
            "ingest_started",
            {"doc_id": doc_id[:12], "filename": file_path.name, "ext": ext, "forced_topic": forced_topic or ""},
        )
        try:
            parsed = parser.parse(file_path, password=password)
        except Exception as exc:
            log_event(cfg.logs_dir, "ingest", "parse_failed", {"doc_id": doc_id[:12], "filename": file_path.name, "error": str(exc)}, level="WARNING")
            res_q = _quarantine_file(file_path, cfg, db, _safe_exc_summary(exc), move_from_inbox=move_from_inbox)
            if move_from_inbox:
                _cleanup_empty_inbox_subdirs(file_path, cfg)
            return res_q

        vault_pass = cfg.resolve_master_key() if cfg.encrypt_vault else ""

        # Render PNG screenshots for low-OCR/complex PDF pages before moving the original file
        if ext == ".pdf" and cfg.enable_vlm_page_screenshots:
            for p in parsed.pages:
                if p.get("needs_vlm_ocr"):
                    shot_file = cfg.parsed_dir / f"{doc_id}_p{p['page_num']}.png"
                    if cfg.encrypt_vault:
                        with tempfile.TemporaryDirectory(prefix="pdh_png_") as tmp_png_dir:
                            tmp_shot = Path(tmp_png_dir) / shot_file.name
                            if render_pdf_page_png(file_path, int(p["page_num"]), tmp_shot):
                                write_protected_bytes(
                                    shot_file,
                                    tmp_shot.read_bytes(),
                                    encrypt=True,
                                    passphrase=vault_pass,
                                    kind="parsed_png",
                                )
                                p["screenshot_path"] = to_portable_relpath(shot_file, cfg.root_dir)
                    else:
                        if render_pdf_page_png(file_path, int(p["page_num"]), shot_file):
                            p["screenshot_path"] = to_portable_relpath(shot_file, cfg.root_dir)

        visual_hash = ""
        if ext in {".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp"}:
            visual_hash = compute_image_dhash(file_path)
        elif ext == ".pdf":
            pdf_doc = None
            try:
                import pypdfium2 as pdfium

                pdf_doc = pdfium.PdfDocument(str(file_path))
                if len(pdf_doc) > 0:
                    pil_p1 = pdf_doc[0].render(scale=1.0).to_pil()
                    visual_hash = compute_image_dhash(pil_p1)
            except Exception:
                visual_hash = ""
            finally:
                if pdf_doc is not None:
                    try:
                        pdf_doc.close()
                    except Exception:
                        pass

        page_texts = [p["text"] for p in parsed.pages]
        preview = "\n\n".join(page_texts[:3])
        quality_tier = "raw:no_llm"
        quality_warning = parsed.quality_warning or "Ожидает анализа внешним AI-агентом по MCP."
        first_line = next((ln.strip() for ln in preview.splitlines() if ln.strip()), "")[:220]
        auto_summary = (
            f"[raw:no_llm] {first_line}"
            if first_line
            else "[raw:no_llm] Пустой или отсканированный документ (требуется анализ агентом по MCP)."
        )

        resolved_topic = cfg.default_topic
        topic_source = "default"
        if forced_topic and forced_topic.strip():
            resolved_topic = forced_topic.strip()
            topic_source = "folder_hint"
        elif cfg.auto_sort_by_keywords:
            rule_topic = cfg.classify_topic_by_rules(file_path.name, preview)
            if rule_topic:
                resolved_topic = rule_topic
                topic_source = "keyword_rule"

        resolved_topic = cfg.ensure_topic_registered(resolved_topic, sync_root_only=True)

        orig_name = file_path.name
        yaml_date = ""
        doc_date_source = ""
        if parsed.yaml_meta:
            yaml_date = normalize_multilingual_date(str(parsed.yaml_meta.get("email_date") or parsed.yaml_meta.get("date") or ""))
            if yaml_date:
                doc_date_source = "email_header" if ext in {".eml", ".msg"} else "content"
        if yaml_date:
            doc_date = yaml_date
        else:
            doc_date, doc_date_source = extract_best_doc_date_with_source(parsed.entities, file_path)

        counterparty = parsed.sender or next(
            (e["value"] for e in parsed.entities if e.get("entity_type") in {"email", "inn", "iban"}),
            "",
        )
        chunk_header = build_chunk_header(
            filename=orig_name,
            doc_type=parsed.doc_type,
            topic=resolved_topic,
            doc_date=doc_date,
            counterparty=counterparty,
            subject=parsed.subject,
        )

        # Compute embeddings in ONE unified ONNX call (page vecs + child chunks + clean text for semantic centroid)
        child_chunks = build_parent_child_chunks(
            parsed.pages,
            filename=orig_name,
            doc_type=parsed.doc_type,
            topic=resolved_topic,
            doc_date=doc_date,
            counterparty=counterparty,
            subject=parsed.subject,
            max_chars=cfg.chunk_max_chars,
            overlap_chars=cfg.chunk_overlap_chars,
        )
        clean_samples = [t[:2000] for t in page_texts[:5] if t.strip()]
        batch_texts = (
            [f"{chunk_header}\n{t}" for t in page_texts]
            + [ch["embed_text"] for ch in child_chunks]
            + clean_samples
        )
        batch_vecs = embedder.embed_passages(batch_texts) if batch_texts else []
        n_pages = len(page_texts)
        n_chunks = len(child_chunks)
        embeddings = batch_vecs[:n_pages]
        chunk_embeddings = batch_vecs[n_pages : n_pages + n_chunks]
        clean_vecs = batch_vecs[n_pages + n_chunks :]
        centroid_vec: np.ndarray | None = None
        if clean_vecs:
            mat = np.vstack(clean_vecs)
            mean = mat.mean(axis=0)
            centroid_vec = (mean / (np.linalg.norm(mean) + 1e-9)).astype(np.float32)

        rel_original = ""
        if cfg.keep_original_copy:
            orig_copy = preserve_original_file(file_path, cfg.originals_dir, doc_id, doc_date)
            rel_original = to_portable_relpath(orig_copy, cfg.root_dir)

        target_filename = (
            build_canonical_filename(
                orig_name,
                resolved_topic,
                doc_date,
                topic_mode=cfg.filename_topic_mode,
                max_rel_path_len=cfg.max_archive_rel_path_len,
            )
            if cfg.canonical_rename
            else sanitize_windows_filename(orig_name, max_len=130)
        )

        # Keep rollback reference if moving from inbox so SQLite failure doesn't strand the file
        orig_inbox_path = file_path
        if move_from_inbox:
            archived_path = move_to_topic_folder(file_path, cfg.archive_dir, resolved_topic, doc_id, target_name=target_filename)
        else:
            dest_dir = _safe_topic_folder(cfg.archive_dir, resolved_topic, max_depth=cfg.max_folder_depth)
            archived_path = dest_dir / target_filename
            if archived_path.exists() and archived_path.resolve() != file_path.resolve():
                tp = Path(target_filename)
                archived_path = dest_dir / f"{tp.stem[:96]}_{doc_id[:8]}{tp.suffix}"
            if archived_path.resolve() != file_path.resolve():
                shutil.copy2(str(file_path), str(archived_path))
        final_filename = archived_path.name

        cfg.parsed_dir.mkdir(parents=True, exist_ok=True)
        md_path = cfg.parsed_dir / f"{doc_id}.md"
        json_path = cfg.parsed_dir / f"{doc_id}.json"

        rel_archive = to_portable_relpath(archived_path, cfg.root_dir)
        rel_md = to_portable_relpath(md_path, cfg.root_dir)
        rel_json = to_portable_relpath(json_path, cfg.root_dir)

        email_msg_id = str((parsed.yaml_meta or {}).get("message_id") or "")
        email_in_reply_to = str((parsed.yaml_meta or {}).get("in_reply_to") or "")
        email_refs = list((parsed.yaml_meta or {}).get("references") or [])

        # Run all SQLite operations inside a single batch_write if VaultSession is active
        sess = get_active_vault_session(cfg) if cfg.encrypt_vault else None
        batch_ctx = sess.batch_write() if sess is not None else nullcontext()
        try:
            with batch_ctx:
                db.ensure_folder(resolved_topic, created_by="system")
                db.upsert_document(
                    doc_id=doc_id,
                    filename=final_filename,
                    source_path=to_portable_relpath(orig_inbox_path, cfg.root_dir),
                    archive_path=rel_archive,
                    md_path=rel_md,
                    json_path=rel_json,
                    topic=resolved_topic,
                    summary=auto_summary,
                    outline=parsed.outline,
                    page_count=parsed.page_count,
                    parser_backend=cfg.ocr_backend,
                    llm_profile="external_agent",
                    quality_tier=quality_tier,
                    quality_warning=quality_warning,
                    status="truncated" if parsed.truncated else "indexed",
                    parent_doc_id=parent_doc_id,
                    privacy_level="standard",
                    original_filename=orig_name,
                    original_path=rel_original,
                    doc_date=doc_date,
                    visual_hash=visual_hash,
                    doc_type=parsed.doc_type,
                    sender=parsed.sender,
                    recipient=parsed.recipient,
                    subject=parsed.subject,
                    analysis_status="raw",
                    doc_date_source=doc_date_source,
                    email_message_id=email_msg_id,
                    email_in_reply_to=email_in_reply_to,
                    centroid=centroid_vec,
                )
                db.add_pages_and_tables(
                    doc_id=doc_id,
                    filename=final_filename,
                    topic=resolved_topic,
                    pages=parsed.pages,
                    embeddings=embeddings,
                    tables=parsed.tables,
                )
                if child_chunks and chunk_embeddings:
                    db.add_chunks(doc_id=doc_id, chunks=child_chunks, embeddings=chunk_embeddings)
                new_relations = db.add_entities_and_build_relations(doc_id, parsed.entities)

                tag_defs = db.list_tag_definitions()
                tables_by_page: dict[int, list[dict[str, Any]]] = {}
                for tbl in parsed.tables:
                    tables_by_page.setdefault(int(tbl["page_num"]), []).append(tbl)
                ents_by_page: dict[int, list[dict[str, Any]]] = {}
                for ent in parsed.entities:
                    ents_by_page.setdefault(int(ent["page_num"]), []).append(ent)
                dynamic_tags: list[dict[str, Any]] = []
                for p in parsed.pages:
                    p_num = int(p["page_num"])
                    dynamic_tags.extend(
                        extract_dynamic_tags_from_page_and_tables(
                            p_num,
                            p["text"],
                            tables_by_page.get(p_num, []),
                            tag_defs,
                            base_entities=ents_by_page.get(p_num, []),
                        )
                    )
                tag_sync = db.sync_extracted_tags(doc_id, dynamic_tags)
                new_relations += tag_sync["new_relations"]

                if cfg.ner_enabled:
                    from .runtime import get_model_manager

                    ner = get_model_manager().get_ner(cfg)
                    ner_tags_all: list[dict[str, Any]] = []
                    for p in parsed.pages[:5]:
                        ntags, _ = ner.extract_tags_and_type(p["text"], page_num=int(p["page_num"]))
                        ner_tags_all.extend(ntags)
                    if ner_tags_all:
                        ner_res = db.upsert_manual_tags(doc_id, ner_tags_all, actor="ner:gliner")
                        new_relations += int(ner_res.get("new_relations", 0))

                # Only link real event dates (NEVER mtime_fallback!)
                event_dates_for_link: list[str] = []
                if doc_date and doc_date_source != "mtime_fallback":
                    event_dates_for_link.append(doc_date)
                for ev in parsed.parsed_events:
                    try:
                        db.add_event(
                            title=ev["title"],
                            event_date=ev["event_date"],
                            event_time=ev.get("event_time", ""),
                            category=ev.get("category", "calendar"),
                            location=ev.get("location", ""),
                            person_or_org=ev.get("person_or_org", ""),
                            notes=ev.get("notes", ""),
                            doc_id=doc_id,
                            created_by="parser:ics",
                        )
                        event_dates_for_link.append(ev["event_date"])
                    except Exception:
                        pass

                new_relations += db.link_wikilinks(doc_id, parsed.wikilinks)
                new_relations += db.link_email_threads(
                    doc_id,
                    message_id=email_msg_id,
                    in_reply_to=email_in_reply_to,
                    references=email_refs,
                )
                if event_dates_for_link:
                    new_relations += db.link_shared_event_dates(doc_id, event_dates_for_link)
                new_relations += db.build_semantic_relations(
                    doc_id,
                    threshold=cfg.semantic_link_threshold,
                    top_k=cfg.semantic_link_top_k,
                )
                near_dups = db.link_near_duplicate_scans(doc_id, visual_hash)
                new_relations += len(near_dups) * 2

                if parent_doc_id and db.document_exists(parent_doc_id):
                    new_relations += db.add_relation(
                        source_doc_id=doc_id,
                        target_doc_id=parent_doc_id,
                        relation_type="attachment_of",
                        shared_value=parent_doc_id[:12],
                        status="auto",
                        source="parser",
                    )
                    new_relations += db.add_relation(
                        source_doc_id=parent_doc_id,
                        target_doc_id=doc_id,
                        relation_type="has_attachment",
                        shared_value=parsed.filename,
                        status="auto",
                        source="parser",
                    )
        except Exception:
            if move_from_inbox and archived_path.exists() and not orig_inbox_path.exists():
                try:
                    shutil.move(str(archived_path), str(orig_inbox_path))
                except Exception:
                    pass
            raise

        write_protected_text(md_path, parsed.full_markdown, encrypt=cfg.encrypt_vault, passphrase=vault_pass, kind="parsed_text")
        write_protected_text(
            json_path,
            json.dumps(
                {
                    "doc_id": doc_id,
                    "filename": parsed.filename,
                    "page_count": parsed.page_count,
                    "truncated": parsed.truncated,
                    "outline": parsed.outline,
                    "tables": parsed.tables,
                    "entities": parsed.entities,
                    "pages": parsed.pages,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encrypt=cfg.encrypt_vault,
            passphrase=vault_pass,
            kind="parsed_json",
        )

        if move_from_inbox:
            _cleanup_empty_inbox_subdirs(orig_inbox_path, cfg)

        vlm_pages = sum(1 for p in parsed.pages if p.get("needs_vlm_ocr"))
        duration_ms = round((time.monotonic() - t_start) * 1000, 1)
        db.log_history(
            event_type="document_ingested",
            doc_id=doc_id,
            actor="ingest:external_agent",
            details={
                "filename": final_filename,
                "topic": resolved_topic,
                "topic_source": topic_source,
                "pages": parsed.page_count,
                "tables": len(parsed.tables),
                "entities": len(parsed.entities),
                "tags_added": tag_sync["added"],
                "new_relations": new_relations,
                "needs_vlm_pages": vlm_pages,
                "quality_tier": quality_tier,
                "duration_ms": duration_ms,
            },
        )
        log_event(
            cfg.logs_dir,
            "ingest",
            "ingest_completed",
            {
                "doc_id": doc_id[:12],
                "filename": final_filename,
                "topic": resolved_topic,
                "topic_source": topic_source,
                "pages": parsed.page_count,
                "truncated": parsed.truncated,
                "tables": len(parsed.tables),
                "entities": len(parsed.entities),
                "tags_added": tag_sync["added"],
                "new_relations": new_relations,
                "needs_vlm_pages": vlm_pages,
                "duration_ms": duration_ms,
            },
        )

        # Ingest email attachments automatically and link them to this EML document
        child_results: list[dict[str, Any]] = []
        if parsed.attachments:
            with tempfile.TemporaryDirectory(prefix="harness_eml_") as tmpdir:
                for att_name, att_bytes in parsed.attachments:
                    safe_att = sanitize_windows_filename(att_name, max_len=110)
                    att_path = Path(tmpdir) / safe_att
                    if att_path.suffix.lower() in SUPPORTED_EXTENSIONS:
                        att_path.write_bytes(att_bytes)
                        child_results.append(
                            ingest_file(
                                att_path,
                                cfg,
                                db,
                                parser,
                                embedder,
                                move_from_inbox=True,
                                parent_doc_id=doc_id,
                                forced_topic=resolved_topic,
                                defer_obsidian_export=True,
                            )
                        )

        if not defer_obsidian_export and cfg.auto_export_obsidian:
            try:
                from .obsidian_export import export_obsidian_vault

                export_obsidian_vault(cfg, db, export_plain=False)
            except Exception:
                pass
        if cfg.encrypt_vault and not defer_obsidian_export:
            seal_active_vault_session(cfg)

        return {
            "status": "ingested",
            "doc_id": doc_id,
            "filename": final_filename,
            "original_filename": orig_name,
            "original_path": rel_original,
            "doc_date": doc_date,
            "doc_date_source": doc_date_source,
            "topic": resolved_topic,
            "topic_source": topic_source,
            "privacy_level": "standard",
            "page_count": parsed.page_count,
            "tables": len(parsed.tables),
            "entities": len(parsed.entities),
            "tags_added": tag_sync["added"],
            "new_relations": new_relations,
            "needs_vlm_pages": vlm_pages,
            "quality_tier": quality_tier,
            "analysis_status": "raw",
            "quality_warning": quality_warning,
            "archive_path": rel_archive,
            "attachments_ingested": len(child_results),
            "near_duplicates": near_dups,
        }


def list_quarantine_files(cfg: HarnessConfig) -> list[dict[str, Any]]:
    """List files currently in data/quarantine/ along with their error descriptions."""
    cfg.quarantine_dir.mkdir(parents=True, exist_ok=True)
    items: list[dict[str, Any]] = []
    for p in sorted(cfg.quarantine_dir.iterdir()):
        if not p.is_file() or p.name.startswith(".") or p.name.endswith(".error.txt"):
            continue
        err_file = p.with_name(f"{p.name}.error.txt")
        err_text = err_file.read_text(encoding="utf-8", errors="replace").strip() if err_file.exists() else ""
        items.append({"filename": p.name, "size_bytes": p.stat().st_size, "error": err_text})
    return items


def retry_quarantine_file(
    filename: str,
    cfg: HarnessConfig,
    db: HarnessDB,
    parser: DocumentParser,
    embedder: LocalEmbedder,
    *,
    password: str | None = None,
) -> dict[str, Any]:
    """Retry ingesting a quarantined file (optionally supplying a PDF password)."""
    safe_name = Path(filename).name
    q_dir = cfg.quarantine_dir.resolve()
    q_path = (q_dir / safe_name).resolve()
    if not q_path.is_relative_to(q_dir) or not q_path.is_file() or safe_name.endswith(".error.txt"):
        return {"status": "error", "error": f"Файл в карантине не найден: {safe_name}"}

    err_file = q_path.with_name(f"{q_path.name}.error.txt")
    res = ingest_file(
        q_path,
        cfg,
        db,
        parser,
        embedder,
        move_from_inbox=True,
        force=True,
        password=password or None,
    )
    if res.get("status") != "quarantined" and err_file.exists():
        err_file.unlink(missing_ok=True)
    return res


def build_pipeline(cfg: HarnessConfig | None = None) -> tuple[HarnessConfig, HarnessDB, DocumentParser, LocalEmbedder]:
    from .runtime import get_shared_pipeline

    return get_shared_pipeline(cfg)


def ingest_pending_inbox(cfg: HarnessConfig | None = None) -> list[dict[str, Any]]:
    t0 = time.monotonic()
    c, db, parser, embedder = build_pipeline(cfg)
    results: list[dict[str, Any]] = []
    seen_paths: set[Path] = set()
    for inbox_dir in c.all_inbox_dirs:
        if not inbox_dir.exists():
            continue
        for item in sorted(inbox_dir.rglob("*")):
            if not item.is_file() or _is_ignored_inbox_file(item, inbox_dir):
                continue
            rp = item.resolve()
            if rp in seen_paths:
                continue
            seen_paths.add(rp)
            topic_hint, _ = _detect_inbox_hints(item, c)
            try:
                res = ingest_file(
                    item,
                    c,
                    db,
                    parser,
                    embedder,
                    move_from_inbox=True,
                    forced_topic=topic_hint,
                    defer_obsidian_export=True,
                )
                results.append(res)
                print(f"[ingest] {res.get('status')}: {item.name} -> {res.get('topic', '')}")
            except Exception as exc:
                print(f"[ingest:error] {item.name}: {exc}")
                log_event(c.logs_dir, "ingest", "inbox_item_error", {"filename": item.name, "error": str(exc)}, level="WARNING")
                results.append(_quarantine_file(item, c, db, _safe_exc_summary(exc), move_from_inbox=True))

    if results and c.auto_export_obsidian:
        try:
            from .obsidian_export import export_obsidian_vault

            export_obsidian_vault(c, db, export_plain=False)
        except Exception:
            pass
    if results and c.encrypt_vault:
        seal_active_vault_session(c)

    log_event(
        c.logs_dir,
        "ingest",
        "inbox_scan_completed",
        {"processed": len(results), "duration_ms": round((time.monotonic() - t0) * 1000, 1)},
    )
    return results


def validate_watched_folder_path(
    raw_path: str,
    cfg: HarnessConfig,
    *,
    locale: str = "en",
) -> tuple[Path | None, str | None]:
    """Validate an external watched folder path for existence and security policy."""
    raw = str(raw_path or "").strip()
    if not raw:
        return None, i18n_t("watched_invalid_path", locale, path=raw_path)
    cand = Path(raw).expanduser()
    try:
        if cand.is_symlink():
            return None, i18n_t("watched_symlink_forbidden", locale)
    except OSError:
        return None, i18n_t("watched_invalid_path", locale, path=raw_path)
    if not cand.exists() or not cand.is_dir():
        return None, i18n_t("watched_invalid_path", locale, path=raw_path)
    blocked = check_sensitive_system_path(cand, cfg=cfg, for_watched_dir=True)
    if blocked:
        return None, i18n_t("watched_forbidden_path", locale, path=raw_path)
    return cand.resolve(), None


def _resolve_watched_target_topic(rule: dict[str, Any], file_path: Path, watch_root: Path, cfg: HarnessConfig) -> str | None:
    base_topic = str(rule.get("target_topic") or "").strip()
    rel_parent = ""
    if rule.get("recursive", True):
        try:
            rel_p = file_path.resolve().parent.relative_to(watch_root.resolve())
            if str(rel_p) not in {".", ""}:
                rel_parent = rel_p.as_posix()
        except Exception:
            rel_parent = ""
    combined = f"{base_topic}/{rel_parent}".strip("/") if (base_topic and rel_parent) else (base_topic or rel_parent)
    if not combined:
        return None
    return cfg.resolve_existing_topic(combined)


def _ingest_watched_file(
    file_path: Path,
    rule: dict[str, Any],
    watch_root: Path,
    cfg: HarnessConfig,
    db: HarnessDB,
    parser: DocumentParser,
    embedder: LocalEmbedder,
    *,
    defer_obsidian: bool = False,
) -> dict[str, Any] | None:
    if not file_path.is_file() or file_path.is_symlink():
        return None
    if _is_ignored_inbox_file(file_path, watch_root) or file_path.suffix.lower() not in SUPPORTED_EXTENSIONS:
        return None
    if check_sensitive_system_path(file_path, cfg=cfg, for_watched_dir=False):
        return None
    try:
        st = file_path.stat()
    except OSError:
        return None

    cached = db.get_watched_sync_entry(str(rule["id"]), str(file_path.resolve()))
    if cached and int(cached["mtime_ns"]) == int(st.st_mtime_ns) and int(cached["size_bytes"]) == int(st.st_size):
        st_name = str(cached.get("status") or "")
        if (cached.get("doc_id") and db.document_exists(str(cached["doc_id"]))) or st_name in {"quarantined", "zip_unpacked"}:
            return None

    sha = sha256_file(file_path)
    move_file = str(rule.get("mode") or "copy").lower() == "move"
    topic_hint = _resolve_watched_target_topic(rule, file_path, watch_root, cfg)
    res = ingest_file(
        file_path,
        cfg,
        db,
        parser,
        embedder,
        move_from_inbox=move_file,
        forced_topic=topic_hint,
        defer_obsidian_export=defer_obsidian,
    )
    if not move_file:
        db.upsert_watched_sync_entry(
            rule_id=str(rule["id"]),
            source_path=str(file_path.resolve()),
            mtime_ns=int(st.st_mtime_ns),
            size_bytes=int(st.st_size),
            sha256=sha,
            doc_id=str(res.get("doc_id") or ""),
            status=str(res.get("status") or "ingested"),
        )
    return res


def sync_watched_folders(
    cfg: HarnessConfig | None = None,
    *,
    rule_id: str | None = None,
    locale: str = "en",
) -> dict[str, Any]:
    """Scan configured local watched folders and ingest new/modified supported files."""
    with _WATCHED_SYNC_LOCK:
        c, db, parser, embedder = build_pipeline(cfg)
        rules = [
            r
            for r in c.watched_folders
            if r.get("enabled", True) and (not rule_id or r.get("id") == rule_id)
        ]
        summary: dict[str, Any] = {
            "ok": True,
            "folders_checked": len(rules),
            "processed": 0,
            "skipped_unchanged": 0,
            "errors": [],
            "results": [],
        }
        for rule in rules:
            watch_root, err = validate_watched_folder_path(str(rule["path"]), c, locale=locale)
            if err or watch_root is None:
                summary["errors"].append({"id": rule["id"], "path": rule["path"], "error": err or "invalid path"})
                continue
            iterator = watch_root.rglob("*") if rule.get("recursive", True) else watch_root.iterdir()
            for item in sorted(iterator):
                if not item.is_file() or item.is_symlink():
                    continue
                if _is_ignored_inbox_file(item, watch_root) or item.suffix.lower() not in SUPPORTED_EXTENSIONS:
                    continue
                try:
                    res = _ingest_watched_file(
                        item,
                        rule,
                        watch_root,
                        c,
                        db,
                        parser,
                        embedder,
                        defer_obsidian=True,
                    )
                    if res is None:
                        summary["skipped_unchanged"] += 1
                    else:
                        summary["processed"] += 1
                        summary["results"].append(
                            {
                                "rule_id": rule["id"],
                                "filename": item.name,
                                "status": res.get("status"),
                                "doc_id": res.get("doc_id", ""),
                                "topic": res.get("topic", ""),
                            }
                        )
                except Exception as exc:
                    log_event(c.logs_dir, "watched_folders", "item_error", {"id": rule["id"], "file": item.name, "error": str(exc)}, level="WARNING")
                    summary["errors"].append({"id": rule["id"], "file": item.name, "error": _safe_exc_summary(exc)})

        if summary["processed"] > 0:
            if c.auto_export_obsidian:
                try:
                    from .obsidian_export import export_obsidian_vault

                    export_obsidian_vault(c, db, export_plain=False)
                except Exception:
                    pass
            if c.encrypt_vault:
                seal_active_vault_session(c)
        log_event(
            c.logs_dir,
            "watched_folders",
            "sync_completed",
            {"folders": len(rules), "processed": summary["processed"], "errors": len(summary["errors"])},
        )
        return summary


def _wait_until_file_stable(path: Path, checks: int | None = None, interval: float | None = None, max_wait: float = 15.0) -> bool:
    """Wait until dropped/copied file stops changing size and can be opened exclusively for reading."""
    deadline = time.monotonic() + max_wait
    last_size: int | None = None
    stable = 0
    while time.monotonic() < deadline:
        if not path.exists() or not path.is_file() or path.is_symlink():
            return False
        try:
            cur_size = path.stat().st_size
            # Check readable handle (catches Windows exclusive locks by browsers/Acrobat)
            with path.open("rb"):
                pass
        except OSError:
            stable = 0
            time.sleep(0.5)
            continue

        req_checks = checks if checks is not None else (3 if cur_size > 1_048_576 else 2)
        sleep_iv = interval if interval is not None else (0.7 if cur_size > 1_048_576 else 0.4)
        if last_size is not None and cur_size == last_size and cur_size >= 0:
            stable += 1
            if stable >= req_checks:
                return True
        else:
            stable = 0
            last_size = cur_size
        time.sleep(sleep_iv)
    return path.exists() and path.is_file()


def watch_inbox(cfg: HarnessConfig | None = None, stop_event: threading.Event | None = None) -> None:
    from watchdog.events import FileSystemEventHandler
    from watchdog.observers import Observer

    c, db, parser, embedder = build_pipeline(cfg)
    ingest_pending_inbox(c)
    sync_watched_folders(c, locale=c.effective_locale())

    work_q: queue.Queue[tuple[Path, dict[str, Any] | None, Path | None]] = queue.Queue()
    pending_lock = threading.Lock()
    pending_paths: set[str] = set()
    ev_stop = stop_event or threading.Event()
    watched_rules_by_id: dict[str, tuple[dict[str, Any], Path]] = {}

    def _find_watched_match(p: Path) -> tuple[dict[str, Any], Path] | None:
        try:
            rp = p.resolve()
        except Exception:
            return None
        for _, (rule, wroot) in list(watched_rules_by_id.items()):
            if rp.is_relative_to(wroot):
                if rule.get("recursive", True) or rp.parent == wroot:
                    return rule, wroot
        return None

    def _process_path(p: Path, watched_rule: dict[str, Any] | None = None, watch_root: Path | None = None) -> None:
        if watched_rule is not None and watch_root is not None:
            if not _wait_until_file_stable(p):
                return
            try:
                res = _ingest_watched_file(p, watched_rule, watch_root, c, db, parser, embedder)
                if res is not None:
                    print(f"[watch:synced] {res.get('status')}: {p.name} -> {res.get('topic', '')}")
            except Exception as exc:
                print(f"[watch:synced:error] {p.name}: {exc}")
            return

        inbox_root = next((r for r in c.all_inbox_dirs if p.resolve().is_relative_to(r.resolve())), None)
        if _is_ignored_inbox_file(p, inbox_root) or p.suffix.lower() not in SUPPORTED_EXTENSIONS:
            return
        if not _wait_until_file_stable(p):
            return
        topic_hint, _ = _detect_inbox_hints(p, c)
        try:
            res = ingest_file(
                p,
                c,
                db,
                parser,
                embedder,
                move_from_inbox=True,
                forced_topic=topic_hint,
            )
            print(f"[watch] {res.get('status')}: {p.name} -> {res.get('topic', '')}")
        except Exception as exc:
            print(f"[watch:error] {p.name}: {exc}")
            log_event(c.logs_dir, "watch", "item_error", {"filename": p.name, "error": str(exc)}, level="WARNING")
            _quarantine_file(p, c, db, _safe_exc_summary(exc), move_from_inbox=True)

    def _worker() -> None:
        while not ev_stop.is_set() or not work_q.empty():
            try:
                p, w_rule, w_root = work_q.get(timeout=0.4)
            except queue.Empty:
                continue
            try:
                _process_path(p, w_rule, w_root)
            finally:
                with pending_lock:
                    pending_paths.discard(str(p))
                work_q.task_done()

    worker_thread = threading.Thread(target=_worker, name="pdh-sequential-ingest-worker", daemon=True)
    worker_thread.start()

    class _Handler(FileSystemEventHandler):
        def _enqueue(self, p: Path) -> None:
            w_match = _find_watched_match(p)
            w_rule, w_root = w_match if w_match else (None, None)
            root_ref = w_root or next((r for r in c.all_inbox_dirs if p.resolve().is_relative_to(r.resolve())), None)
            if _is_ignored_inbox_file(p, root_ref) or p.suffix.lower() not in SUPPORTED_EXTENSIONS:
                return
            if not c.ingest_sequential:
                _process_path(p, w_rule, w_root)
                return
            key = str(p)
            with pending_lock:
                if key in pending_paths:
                    return
                pending_paths.add(key)
            work_q.put((p, w_rule, w_root))

        def on_created(self, event):
            if event.is_directory:
                return
            self._enqueue(Path(event.src_path))

        def on_moved(self, event):
            if event.is_directory or not getattr(event, "dest_path", ""):
                return
            self._enqueue(Path(event.dest_path))

        def on_modified(self, event):
            if event.is_directory:
                return
            self._enqueue(Path(event.src_path))

    observer = Observer()
    watched_handles: dict[str, Any] = {}
    watched_inbox: list[str] = []
    for inbox_dir in c.all_inbox_dirs:
        inbox_dir.mkdir(parents=True, exist_ok=True)
        observer.schedule(_Handler(), str(inbox_dir), recursive=True)
        watched_inbox.append(str(inbox_dir))

    def _refresh_watched_observers() -> bool:
        added_new = False
        desired: dict[str, tuple[dict[str, Any], Path]] = {}
        for rule in c.watched_folders:
            if not rule.get("enabled", True):
                continue
            wroot, err = validate_watched_folder_path(str(rule["path"]), c, locale=c.effective_locale())
            if err or wroot is None:
                continue
            desired[str(rule["id"])] = (rule, wroot)

        for rid in list(watched_handles.keys()):
            old_rule, old_root = watched_rules_by_id.get(rid, (None, None))
            new_pair = desired.get(rid)
            if new_pair is None or new_pair[1] != old_root or bool(new_pair[0].get("recursive", True)) != bool((old_rule or {}).get("recursive", True)):
                try:
                    observer.unschedule(watched_handles.pop(rid))
                except Exception:
                    watched_handles.pop(rid, None)
                watched_rules_by_id.pop(rid, None)

        for rid, (rule, wroot) in desired.items():
            if rid not in watched_handles:
                try:
                    watched_handles[rid] = observer.schedule(_Handler(), str(wroot), recursive=bool(rule.get("recursive", True)))
                    watched_rules_by_id[rid] = (rule, wroot)
                    added_new = True
                except Exception:
                    pass
            else:
                watched_rules_by_id[rid] = (rule, wroot)
        return added_new

    _refresh_watched_observers()
    observer.start()
    last_cfg_mtime = c.config_path.stat().st_mtime if c.config_path.is_file() else 0.0
    print(f"[watch] Monitoring inboxes (sequential={c.ingest_sequential}): {', '.join(watched_inbox)}")
    try:
        interval = max(0.5, float(c.raw.get("server", {}).get("watch_interval_sec", 2)))
        while not ev_stop.wait(interval):
            try:
                cur_mtime = c.config_path.stat().st_mtime if c.config_path.is_file() else 0.0
                if cur_mtime > last_cfg_mtime:
                    last_cfg_mtime = cur_mtime
                    c = HarnessConfig.load(c.config_path)
                    if _refresh_watched_observers():
                        sync_watched_folders(c, locale=c.effective_locale())
            except Exception:
                pass
    except KeyboardInterrupt:
        ev_stop.set()
    finally:
        observer.stop()
        observer.join(timeout=5.0)
        worker_thread.join(timeout=15.0)


def main() -> None:
    ap = argparse.ArgumentParser(description="DocVault Ingest & Maintenance")
    ap.add_argument("--once", action="store_true", help="Process current files in all inbox folders and exit")
    ap.add_argument("--watch", action="store_true", help="Continuously watch data/inbox and INBOX_DROP_HERE")
    ap.add_argument("--file", type=str, help="Ingest a specific file path (copy into archive)")
    ap.add_argument("--backup", action="store_true", help="Run SQLite WAL checkpoint and rotated hot backup")
    ap.add_argument("--quarantine", action="store_true", help="List files currently in data/quarantine")
    ap.add_argument("--export-obsidian", action="store_true", help="Export clean Obsidian knowledge graph")
    ap.add_argument("--export-plain", action="store_true", help="Write plain .md files to data/obsidian_vault")
    args = ap.parse_args()

    if args.backup:
        cfg = HarnessConfig.load()
        cfg.ensure_directories()
        if cfg.encrypt_vault:
            refresh_active_vault_session(cfg)
            sealed = seal_active_vault_session(cfg, backups_dir=cfg.backups_dir, keep_count=cfg.backup_keep_count, force=True)
            bpath = (sealed or {}).get("backup_enc") or ""
        else:
            db = HarnessDB(resolve_runtime_db_path(cfg), embedding_dim=cfg.embedding_dimensions)
            bpath = str(db.checkpoint_and_backup(cfg.backups_dir, keep_count=cfg.backup_keep_count))
        log_event(cfg.logs_dir, "db", "backup_completed", {"backup_path": bpath})
        print(f"[backup] WAL checkpointed and backup saved: {bpath}")
    elif args.export_obsidian:
        from .obsidian_export import export_obsidian_vault

        cfg = HarnessConfig.load()
        cfg.ensure_directories()
        if cfg.encrypt_vault:
            refresh_active_vault_session(cfg)
        db = HarnessDB(resolve_runtime_db_path(cfg), embedding_dim=cfg.embedding_dimensions)
        res = export_obsidian_vault(cfg, db, export_plain=bool(args.export_plain))
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.quarantine:
        cfg = HarnessConfig.load()
        cfg.ensure_directories()
        items = [p.name for p in sorted(cfg.quarantine_dir.iterdir()) if not p.name.startswith(".")]
        print(json.dumps({"quarantine_dir": str(cfg.quarantine_dir), "files": items}, ensure_ascii=False, indent=2))
    elif args.file:
        c, db, parser, embedder = build_pipeline()
        res = ingest_file(Path(args.file), c, db, parser, embedder, move_from_inbox=False)
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.once:
        results = ingest_pending_inbox()
        print(json.dumps(results, ensure_ascii=False, indent=2))
    else:
        watch_inbox()


if __name__ == "__main__":
    main()
