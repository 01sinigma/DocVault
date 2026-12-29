"""Document ingestion pipeline, safe ZIP/EML unpacker, quarantine handler, and folder watcher."""

from __future__ import annotations

import argparse
import errno
import hashlib
import inspect
import io
import json
import os
import queue
import re
import shutil
import stat
import tempfile
import threading
import time
import zipfile
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterator

import numpy as np

from .config import (
    HarnessConfig,
    check_sensitive_system_path,
    folder_fold_key,
    normalize_folder_path,
    resolve_path,
    sanitize_windows_filename,
    to_portable_relpath,
)
from .hardware import _calibration_path, get_compute_plan, get_resource_guard
from .i18n import t as i18n_t
from .crypto_vault import (
    refresh_active_vault_session,
    resolve_runtime_db_path,
    seal_active_vault_session,
    vault_file_lock,
    write_protected_bytes,
    write_protected_text,
)
from .db import HarnessDB
from .embedder import LocalEmbedder
from .intake_channels import extract_reference_numbers, match_extraction_profile
from .logging_utils import log_event, log_stage, opaque_file_ref
from .parser import (
    CHUNK_PIPELINE_VERSION,
    SUPPORTED_EXTENSIONS,
    TAG_RULES_VERSION,
    VISUAL_OCR_EXTENSIONS,
    DocumentParser,
    build_chunk_header,
    build_parent_child_chunks,
    compute_image_dhash,
    extract_dynamic_tags_from_page_and_tables,
    get_parse_version_for_ext,
    normalize_multilingual_date,
    render_pdf_page_png,
    render_pdf_pages_to_bytes,
)

_INGEST_THREAD_LOCK = threading.RLock()
_WATCHED_SYNC_LOCK = threading.Lock()
_ARCHIVE_SCAN_LOCK = threading.Lock()
_ACTIVE_ARCHIVE_WRITES_LOCK = threading.Lock()
_ACTIVE_ARCHIVE_WRITES: dict[str, float] = {}
_INFLIGHT_LOCK = threading.Lock()
_INFLIGHT_COND = threading.Condition(_INFLIGHT_LOCK)
_INFLIGHT_DOC_IDS: set[str] = set()
_ACTIVE_INGEST_COUNT = 0
_ZIP_MAX_FILES = 500
_ZIP_MAX_TOTAL_BYTES = 256 * 1024 * 1024
_ZIP_MAX_RATIO = 100
_ZIP_MAX_DEPTH = 3
_MAX_RECURSION_DEPTH = 3
_MAX_RECURSION_BUDGET = 150


def _fmt_console_ref(name_or_path: str | Path, cfg: Any) -> str:
    if bool(getattr(cfg, "strict_privacy_redaction", True)):
        return opaque_file_ref(name_or_path)
    return str(name_or_path)


def _fmt_console_meta(val: str, cfg: Any) -> str:
    if not val:
        return ""
    if bool(getattr(cfg, "strict_privacy_redaction", True)):
        return f"[META:{hashlib.sha256(val.encode('utf-8', 'replace')).hexdigest()[:8]}]"
    return val
_TEMP_UPLOAD_SUFFIXES = (".crdownload", ".part", ".tmp", ".download", ".partial")
_IGNORED_FILENAMES = {".ds_store", "thumbs.db", "desktop.ini", "_как_загружать.txt", "_how_to_upload.txt"}
_IGNORED_SERVICE_DIRS = {
    "_archives",
    "_duplicates",
    "__macosx",
    ".uploading",
    "node_modules",
    "__pycache__",
    ".venv",
    ".venv-mac",
    ".venv-win",
    ".venv-linux",
    "venv",
    ".git",
}


def _norm_write_key(path: Path) -> str:
    try:
        return str(path.resolve())
    except OSError:
        return str(path)


def _archive_write_marker_path(path: Path) -> Path | None:
    """Locate a cross-process write-suppression marker inside <archive>/.uploading/.writes/."""
    try:
        resolved = path.resolve(strict=False)
    except OSError:
        resolved = path
    archive_root: Path | None = None
    for parent in (resolved, *resolved.parents):
        if parent.name == "archive":
            archive_root = parent
            break
    if archive_root is None:
        return None
    key = _norm_write_key(path)
    digest = hashlib.sha256(key.encode("utf-8", "replace")).hexdigest()[:20]
    return archive_root / ".uploading" / ".writes" / f"{digest}.lock"


def _write_archive_marker(marker: Path | None, expires_wall: float) -> None:
    if marker is None:
        return
    try:
        # Only create marker dir when archive root itself exists
        archive_root = marker.parent.parent.parent
        if not archive_root.is_dir():
            return
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(f"{expires_wall:.3f}", encoding="ascii")
        try:
            os.chmod(marker, 0o600)
        except OSError:
            pass
    except OSError:
        pass


@contextmanager
def mark_archive_write(path: Path, grace_sec: float = 2.5) -> Iterator[None]:
    """Suppress archive watchdog re-ingestion (in-process & cross-process) while DocVault writes a managed file."""
    key = _norm_write_key(path)
    marker = _archive_write_marker_path(path)
    enter_ttl = max(1.0, float(grace_sec)) + 30.0
    with _ACTIVE_ARCHIVE_WRITES_LOCK:
        _ACTIVE_ARCHIVE_WRITES[key] = time.monotonic() + enter_ttl
    _write_archive_marker(marker, time.time() + enter_ttl)
    try:
        yield
    finally:
        exit_ttl = max(0.5, float(grace_sec))
        with _ACTIVE_ARCHIVE_WRITES_LOCK:
            _ACTIVE_ARCHIVE_WRITES[key] = time.monotonic() + exit_ttl
        _write_archive_marker(marker, time.time() + exit_ttl)


def _is_active_archive_write(path: Path) -> bool:
    key = _norm_write_key(path)
    now_mono = time.monotonic()
    with _ACTIVE_ARCHIVE_WRITES_LOCK:
        stale = [k for k, exp in _ACTIVE_ARCHIVE_WRITES.items() if exp <= now_mono]
        for k in stale:
            _ACTIVE_ARCHIVE_WRITES.pop(k, None)
        exp = _ACTIVE_ARCHIVE_WRITES.get(key)
        if exp is not None and exp > now_mono:
            return True

    marker = _archive_write_marker_path(path)
    if marker is None:
        return False
    now_wall = time.time()
    active = False
    try:
        if marker.is_file():
            raw = marker.read_text(encoding="ascii", errors="ignore").strip()
            exp_wall = float(raw) if raw else 0.0
            if exp_wall > now_wall:
                active = True
            else:
                marker.unlink(missing_ok=True)
    except (OSError, ValueError):
        pass
    # Opportunistically prune stale cross-process markers
    try:
        writes_dir = marker.parent
        if writes_dir.is_dir():
            for item in list(writes_dir.iterdir())[:32]:
                if item == marker or item.suffix != ".lock":
                    continue
                try:
                    val = float(item.read_text(encoding="ascii", errors="ignore").strip() or "0")
                    if val <= now_wall:
                        item.unlink(missing_ok=True)
                except (OSError, ValueError):
                    item.unlink(missing_ok=True)
    except OSError:
        pass
    return active


def wait_for_active_ingests(timeout: float = 15.0) -> bool:
    """Wait until all active parallel ingestion tasks complete (used on graceful shutdown)."""
    deadline = time.monotonic() + max(0.1, float(timeout))
    with _INFLIGHT_COND:
        while _ACTIVE_INGEST_COUNT > 0:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            _INFLIGHT_COND.wait(timeout=remaining)
        return True


def _walk_supported_files(
    root: Path,
    *,
    recursive: bool = True,
    cfg: HarnessConfig | None = None,
    max_depth: int = 16,
) -> list[Path]:
    """Fast safe os.walk file discovery pruning hidden, service, build, symlink, and sensitive dirs."""
    if not root.exists() or not root.is_dir():
        return []
    try:
        root_res = root.resolve()
    except OSError:
        return []
    out: list[Path] = []
    if not recursive:
        try:
            entries = sorted(root.iterdir(), key=lambda p: p.name.casefold())
        except OSError:
            return []
        for item in entries:
            try:
                if item.is_symlink() or not item.is_file():
                    continue
            except OSError:
                continue
            if item.suffix.lower() in SUPPORTED_EXTENSIONS and not _is_ignored_inbox_file(item, root):
                out.append(item)
        return out

    for dirpath, dirnames, filenames in os.walk(str(root), topdown=True, followlinks=False):
        cur_dir = Path(dirpath)
        try:
            rel_parts = cur_dir.resolve().relative_to(root_res).parts
            depth = len(rel_parts)
        except Exception:
            depth = max_depth + 1
        if depth >= max_depth:
            dirnames[:] = []
        else:
            keep_dirs: list[str] = []
            for d in sorted(dirnames, key=str.casefold):
                d_low = d.lower()
                if d.startswith(".") or d_low in _IGNORED_SERVICE_DIRS:
                    continue
                cand = cur_dir / d
                try:
                    if cand.is_symlink():
                        continue
                except OSError:
                    continue
                if cfg is not None and check_sensitive_system_path(cand, cfg=cfg, for_watched_dir=True):
                    # Allow walking internal data/archive when root itself is archive_dir
                    try:
                        arch_res = cfg.archive_dir.resolve()
                        if not root_res.is_relative_to(arch_res):
                            continue
                    except Exception:
                        continue
                keep_dirs.append(d)
            dirnames[:] = keep_dirs

        for fn in sorted(filenames, key=str.casefold):
            item = cur_dir / fn
            if item.suffix.lower() not in SUPPORTED_EXTENSIONS:
                continue
            if _is_ignored_inbox_file(item, root):
                continue
            out.append(item)
    return sorted(out, key=lambda p: str(p).casefold())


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


_BIRTHDATE_CUE_RE = re.compile(
    r"(?i)\b(?:birthdate|birth_date|date\s+of\s+birth|dob|geboren|geburtsdatum)\b|дата\s+рождения",
)
_PRINT_TIMESTAMP_LINE_RE = re.compile(
    r"(?i)(?:https?://|about:blank|\bpage\s+\d+\s+of\s+\d+\b|\b\d{1,2}/\d{1,2}/\d{2,4},?\s+\d{1,2}:\d{2}\s*(?:am|pm)?\b)"
)
_DOC_DATE_LABEL_RE = re.compile(
    r"(?i)(?<!\w)(?:от|дата(?:\s+документа|\s+составления|\s+выставления)?|составлен[ао]?|date|dated|issued(?:\s+on)?|invoice\s+date|datum|vom|ausgestellt\s+am|fait\s+le|fecha)(?!\w)"
)
_HEADER_DATE_CUE_RE = re.compile(
    r"(?i)(?:\b(?:published|date|datum|issued|stand|issn|copyright)\b|\(c\)|дата)"
)
_HEADER_MONTH_NAMES: dict[str, int] = {
    "january": 1, "jan": 1, "januar": 1, "январь": 1, "января": 1, "janvier": 1, "enero": 1,
    "february": 2, "feb": 2, "februar": 2, "февраль": 2, "февраля": 2, "février": 2, "fevrier": 2, "febrero": 2,
    "march": 3, "mar": 3, "märz": 3, "maerz": 3, "март": 3, "марта": 3, "mars": 3, "marzo": 3,
    "april": 4, "apr": 4, "апрель": 4, "апреля": 4, "avril": 4, "abril": 4,
    "may": 5, "mai": 5, "май": 5, "мая": 5, "mayo": 5,
    "june": 6, "jun": 6, "juni": 6, "июнь": 6, "июня": 6, "juin": 6, "junio": 6,
    "july": 7, "jul": 7, "juli": 7, "июль": 7, "июля": 7, "juillet": 7, "julio": 7,
    "august": 8, "aug": 8, "август": 8, "августа": 8, "août": 8, "aout": 8, "agosto": 8,
    "september": 9, "sep": 9, "sept": 9, "сентябрь": 9, "сентября": 9, "septembre": 9, "septiembre": 9,
    "october": 10, "oct": 10, "oktober": 10, "октябрь": 10, "октября": 10, "octobre": 10, "octubre": 10,
    "november": 11, "nov": 11, "ноябрь": 11, "ноября": 11, "novembre": 11, "noviembre": 11,
    "december": 12, "dec": 12, "dezember": 12, "декабрь": 12, "декабря": 12, "décembre": 12, "decembre": 12, "diciembre": 12,
}
_HEADER_MONTH_YEAR_RE = re.compile(
    r"(?i)\b("
    + "|".join(sorted((re.escape(k) for k in _HEADER_MONTH_NAMES), key=len, reverse=True))
    + r")\.?[ \t]+((?:19|20)\d{2})\b"
)


def _normalize_date_entity(ent: dict[str, Any]) -> str:
    norm = str(ent.get("normalized_value") or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", norm):
        return norm
    m = re.match(r"^(\d{1,2})[./-](\d{1,2})[./-](\d{4})$", str(ent.get("value") or "").strip())
    if m:
        return f"{int(m.group(3)):04d}-{int(m.group(2)):02d}-{int(m.group(1)):02d}"
    return ""


def _matching_date_lines(ent: dict[str, Any], text_lines: list[str]) -> list[str]:
    raw_val = str(ent.get("value") or "").strip()
    norm_val = str(ent.get("normalized_value") or "").strip()
    probes = [p for p in (raw_val, norm_val) if len(p) >= 6]
    if not probes or not text_lines:
        return []
    return [line for line in text_lines if any(p in line for p in probes)]


def _is_birthdate_entity(ent: dict[str, Any], text_lines: list[str]) -> bool:
    ctx = str(ent.get("context") or ent.get("snippet") or "")
    if ctx and _BIRTHDATE_CUE_RE.search(ctx):
        return True
    for line in _matching_date_lines(ent, text_lines):
        if _BIRTHDATE_CUE_RE.search(line):
            return True
    return False


def _is_print_timestamp_entity(ent: dict[str, Any], text_lines: list[str]) -> bool:
    ctx = str(ent.get("context") or ent.get("snippet") or "")
    if ctx and _PRINT_TIMESTAMP_LINE_RE.search(ctx):
        return True
    matched = _matching_date_lines(ent, text_lines)
    if matched and all(_PRINT_TIMESTAMP_LINE_RE.search(line) for line in matched):
        return True
    return False


def _is_labeled_doc_date(ent: dict[str, Any], text_lines: list[str]) -> bool:
    ctx = str(ent.get("context") or ent.get("snippet") or "")
    if ctx and _DOC_DATE_LABEL_RE.search(ctx) and not _PRINT_TIMESTAMP_LINE_RE.search(ctx):
        return True
    for line in _matching_date_lines(ent, text_lines):
        if _DOC_DATE_LABEL_RE.search(line) and not _PRINT_TIMESTAMP_LINE_RE.search(line):
            return True
    return False


def _extract_header_month_year(first_pages_text: str) -> str:
    if not first_pages_text:
        return ""
    page1 = first_pages_text.split("\f", 1)[0][:1500]
    if not _HEADER_DATE_CUE_RE.search(page1):
        return ""
    m = _HEADER_MONTH_YEAR_RE.search(page1)
    if not m:
        return ""
    month = _HEADER_MONTH_NAMES.get(m.group(1).casefold())
    year = int(m.group(2))
    if month and 1900 <= year <= 2100:
        return f"{year:04d}-{month:02d}-01"
    return ""


def extract_best_doc_date_with_source(
    entities: list[dict[str, Any]],
    fallback_path: Path,
    *,
    first_pages_text: str = "",
) -> tuple[str, str]:
    """Extract normalized YYYY-MM-DD document date preferring labeled page-1 dates over print/birth noise."""
    text_lines = [ln for ln in first_pages_text.splitlines() if ln.strip()] if first_pages_text else []
    page1_lines = (
        [ln for ln in first_pages_text.split("\f", 1)[0].splitlines() if ln.strip()]
        if first_pages_text
        else []
    )
    candidates: list[tuple[int, str, bool]] = []
    for ent in entities:
        if ent.get("entity_type") != "date":
            continue
        norm = _normalize_date_entity(ent)
        if not norm:
            continue
        pg = int(ent.get("page_num") or 1)
        scope_lines = page1_lines if (pg == 1 and page1_lines) else text_lines
        if _is_birthdate_entity(ent, scope_lines):
            continue
        if _is_print_timestamp_entity(ent, scope_lines):
            continue
        labeled = _is_labeled_doc_date(ent, scope_lines)
        candidates.append((pg, norm, labeled))

    # 1a. Labeled document date on page 1
    for pg, norm, labeled in candidates:
        if pg == 1 and labeled:
            return norm, "content"

    # 1b. Unlabeled full date on page 1
    for pg, norm, _labeled in candidates:
        if pg == 1:
            return norm, "content"

    # 2. Explicit Month Year in page-1 header window (e.g. RFC "Published: ... January 2025")
    hdr_date = _extract_header_month_year(first_pages_text)
    if hdr_date:
        return hdr_date, "content"

    # 3. Full date on pages 2-3 (labeled first, then unlabeled)
    for pg, norm, labeled in candidates:
        if 2 <= pg <= 3 and labeled:
            return norm, "content"
    for pg, norm, _labeled in candidates:
        if 2 <= pg <= 3:
            return norm, "content"

    # 4. Earliest-page remaining full date
    if candidates:
        candidates.sort(key=lambda triple: (triple[0], 0 if triple[2] else 1))
        return candidates[0][1], "content"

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


def _atomic_copy_to(src: Path, dest: Path) -> Path:
    """Copy src to dest atomically using a .part staging file and os.replace."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_part = dest.with_name(f".{dest.name}.{os.getpid()}.{threading.get_ident()}.part")
    try:
        shutil.copy2(str(src), str(tmp_part))
        os.replace(str(tmp_part), str(dest))
    finally:
        tmp_part.unlink(missing_ok=True)
    return dest


def _supports_kwarg(fn: Any, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
        return name in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    except Exception:
        return False


def preserve_original_file(src: Path, originals_dir: Path, doc_id: str, doc_date: str) -> Path:
    """Save an untouched copy of the original file under data/originals/<YYYY>/<doc_id8>_<orig>."""
    year = doc_date[:4] if len(doc_date) >= 4 and doc_date[:4].isdigit() else datetime.now(timezone.utc).strftime("%Y")
    dest_dir = originals_dir / year
    dest_dir.mkdir(parents=True, exist_ok=True)
    safe_name = sanitize_windows_filename(src.name, max_len=110)
    dest = dest_dir / f"{doc_id[:8]}_{safe_name}"
    if not dest.exists():
        _atomic_copy_to(src, dest)
    return dest


def move_to_topic_folder(
    current_path: Path,
    archive_dir: Path,
    topic: str,
    doc_id: str,
    target_name: str | None = None,
    *,
    max_depth: int = 4,
) -> Path:
    dest_dir = _safe_topic_folder(archive_dir, topic, max_depth=max_depth)
    safe_target = sanitize_windows_filename(target_name or current_path.name, max_len=130)
    dest = dest_dir / safe_target
    if dest.exists() and dest.resolve() != current_path.resolve():
        p = Path(safe_target)
        dest = dest_dir / f"{p.stem[:96]}_{doc_id[:8]}{p.suffix}"
    if current_path.resolve() != dest.resolve():
        with mark_archive_write(dest):
            _atomic_copy_to(current_path, dest)
        current_path.unlink(missing_ok=True)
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
    q_dir_res = cfg.quarantine_dir.resolve()
    try:
        src_res = file_path.resolve()
    except OSError:
        src_res = file_path

    if src_res.parent == q_dir_res:
        dest = file_path
    else:
        dest = cfg.quarantine_dir / safe_name
        if dest.exists():
            try:
                if dest.resolve() != src_res:
                    dest = cfg.quarantine_dir / f"{int(time.time())}_{safe_name}"
            except OSError:
                dest = cfg.quarantine_dir / f"{int(time.time())}_{safe_name}"
        if not file_path.exists():
            return {"status": "skipped", "reason": "not_found", "filename": file_path.name}
        try:
            dest_res = dest.resolve()
        except OSError:
            dest_res = dest
        if dest_res != src_res:
            if move_from_inbox:
                shutil.move(str(file_path), str(dest))
            else:
                _atomic_copy_to(file_path, dest)
    err_note = dest.with_name(f"{dest.name}.error.txt")
    err_note.write_text(f"File: {dest.name}\nError: {reason}\n", encoding="utf-8")
    db.log_history(
        event_type="quarantined",
        doc_id="",
        actor="ingest",
        details={"filename": dest.name, "quarantine_path": to_portable_relpath(dest, cfg.root_dir), "reason": reason},
    )
    log_event(
        cfg.logs_dir,
        "ingest",
        "quarantined",
        {"filename": dest.name, "quarantine_path": to_portable_relpath(dest, cfg.root_dir), "reason": reason},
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
    password: str = "",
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
    pwd_bytes = password.encode("utf-8") if password else None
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
            if target.exists():
                p_tgt = target
                c_idx = 2
                while True:
                    cand = p_tgt.with_name(f"{p_tgt.stem}_{c_idx}{p_tgt.suffix}")
                    if not cand.exists():
                        target = cand
                        break
                    c_idx += 1
            target.parent.mkdir(parents=True, exist_ok=True)

            written_for_entry = 0
            with zf.open(info, "r", pwd=pwd_bytes) as src, target.open("wb") as dst:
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
                            password=password,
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
        if seg.startswith(".") or s_low in _IGNORED_SERVICE_DIRS:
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
        for item in _walk_supported_files(inbox_dir, recursive=True, cfg=cfg):
            try:
                rp = item.resolve()
            except OSError:
                continue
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
    force: bool = False,
    password: str = "",
    forced_topic: str | None = None,
    privacy_level: str = "standard",
    defer_obsidian_export: bool = False,
    _recursion_depth: int = 0,
    _recursion_budget: list[int] | None = None,
) -> dict[str, Any]:
    del privacy_level
    budget = _recursion_budget if _recursion_budget is not None else [0]
    if _recursion_depth > _MAX_RECURSION_DEPTH:
        log_event(cfg.logs_dir, "ingest", "recursion_depth_exceeded", {"filename": zip_path.name, "depth": _recursion_depth}, level="WARNING")
        return {"status": "skipped", "reason": "max_recursion_depth", "filename": zip_path.name, "children": []}
    if budget[0] >= _MAX_RECURSION_BUDGET:
        log_event(cfg.logs_dir, "ingest", "recursion_budget_exceeded", {"filename": zip_path.name, "budget": budget[0]}, level="WARNING")
        return {"status": "skipped", "reason": "max_recursion_budget", "filename": zip_path.name, "children": []}
    if zip_path.stat().st_size == 0:
        with _INGEST_THREAD_LOCK:
            return _quarantine_file(zip_path, cfg, db, "Пустой ZIP-архив (0 байт)", move_from_inbox=move_from_inbox)
    zip_id = sha256_file(zip_path)
    claimed_zip_id = ""
    with _INFLIGHT_COND:
        while zip_id in _INFLIGHT_DOC_IDS:
            _INFLIGHT_COND.wait(timeout=0.5)
        _INFLIGHT_DOC_IDS.add(zip_id)
        claimed_zip_id = zip_id
    try:
        if not force:
            already_unpacked = False
            try:
                with db._connect() as conn:
                    already_unpacked = (
                        conn.execute(
                            "SELECT 1 FROM history_log WHERE event_type = 'zip_unpacked' AND doc_id = ? LIMIT 1",
                            (zip_id,),
                        ).fetchone()
                        is not None
                    )
            except Exception:
                already_unpacked = False
            if already_unpacked:
                with _INGEST_THREAD_LOCK:
                    if move_from_inbox and (
                        _is_inside_any_inbox(zip_path, cfg)
                        or zip_path.resolve().is_relative_to(cfg.quarantine_dir.resolve())
                    ):
                        dup_dir = cfg.archive_dir / "_duplicates"
                        dup_dir.mkdir(parents=True, exist_ok=True)
                        dup_dest = _unique_duplicate_dest(dup_dir, zip_id, zip_path.name)
                        with mark_archive_write(dup_dest):
                            shutil.move(str(zip_path), str(dup_dest))
                        _cleanup_empty_inbox_subdirs(zip_path, cfg)
                log_event(cfg.logs_dir, "ingest", "zip_duplicate_skipped", {"zip_id": zip_id[:12], "filename": zip_path.name})
                return {"status": "duplicate", "doc_id": zip_id, "filename": zip_path.name, "children": []}

        existing_top_folds = {folder_fold_key(c.split("/")[0]) for c in cfg.topic_categories}
        results: list[dict[str, Any]] = []
        with tempfile.TemporaryDirectory(prefix="harness_zip_") as tmpdir:
            tmp_root = Path(tmpdir).resolve()
            try:
                files = _extract_zip_safely(
                    zip_path,
                    tmp_root,
                    logs_dir=cfg.logs_dir,
                    password=password,
                    _depth=_recursion_depth,
                )
            except Exception as exc:
                log_event(cfg.logs_dir, "ingest", "zip_extract_failed", {"filename": zip_path.name, "error": str(exc)}, level="WARNING")
                with _INGEST_THREAD_LOCK:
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

                    # Never register arbitrary internal ZIP directories as top-level config.toml categories
                    item_topic = forced_topic
                    if not item_topic and rel_sub:
                        resolved_rel = cfg.resolve_existing_topic(rel_sub)
                        if folder_fold_key(resolved_rel.split("/")[0]) in existing_top_folds:
                            item_topic = resolved_rel

                    res = ingest_file(
                        item,
                        cfg,
                        db,
                        parser,
                        embedder,
                        move_from_inbox=True,
                        force=force,
                        parent_doc_id=zip_id,
                        forced_topic=item_topic,
                        defer_obsidian_export=True,
                        _recursion_depth=_recursion_depth + 1,
                        _recursion_budget=budget,
                    )
                    results.append(res)
                    if res.get("reason") == "max_recursion_budget":
                        break

        with _INGEST_THREAD_LOCK:
            arch_zip_dir = cfg.archive_dir / "_archives"
            arch_zip_dir.mkdir(parents=True, exist_ok=True)
            safe_zip_name = sanitize_windows_filename(zip_path.name, max_len=110)
            dest_zip = arch_zip_dir / f"{zip_id[:8]}_{safe_zip_name}"
            if move_from_inbox:
                with mark_archive_write(dest_zip):
                    _atomic_copy_to(zip_path, dest_zip)
                zip_path.unlink(missing_ok=True)
            elif not dest_zip.exists():
                with mark_archive_write(dest_zip):
                    _atomic_copy_to(zip_path, dest_zip)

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
        if cfg.encrypt_vault and not defer_obsidian_export:
            seal_active_vault_session(cfg)
        return {"status": "zip_unpacked", "doc_id": zip_id, "filename": zip_path.name, "children": results}
    finally:
        with _INFLIGHT_COND:
            if claimed_zip_id:
                _INFLIGHT_DOC_IDS.discard(claimed_zip_id)
            _INFLIGHT_COND.notify_all()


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


def _cleanup_empty_archive_subdirs(orig_path: Path, cfg: HarnessConfig, db: HarnessDB | None = None) -> None:
    """Remove empty unregistered drop folders inside data/archive/ while preserving known topic folders."""
    try:
        arch_root = cfg.archive_dir.resolve()
    except OSError:
        return
    keep_dirs: set[Path] = {arch_root}
    for topic in cfg.topic_categories:
        _, parts, _ = normalize_folder_path(topic, default_topic=cfg.default_topic, max_depth=cfg.max_folder_depth)
        keep_dirs.add(arch_root.joinpath(*parts).resolve())
    if db is not None:
        try:
            for folder in db.list_folders():
                fpath = str(folder.get("path") or "").strip()
                if fpath:
                    _, parts, _ = normalize_folder_path(fpath, default_topic=cfg.default_topic, max_depth=cfg.max_folder_depth)
                    keep_dirs.add(arch_root.joinpath(*parts).resolve())
        except Exception:
            pass
    cur = orig_path.parent
    for _ in range(12):
        try:
            cur_res = cur.resolve()
        except OSError:
            break
        if cur_res in keep_dirs or not cur_res.is_relative_to(arch_root):
            break
        if cur.name.lower() in {"_archives", "_duplicates"}:
            break
        try:
            if any(cur.iterdir()):
                break
            cur.rmdir()
        except OSError:
            break
        cur = cur.parent


def _cleanup_source_after_move(orig_path: Path, cfg: HarnessConfig, db: HarnessDB | None = None) -> None:
    if _is_inside_any_inbox(orig_path, cfg):
        _cleanup_empty_inbox_subdirs(orig_path, cfg)
    else:
        try:
            if orig_path.resolve().is_relative_to(cfg.archive_dir.resolve()):
                _cleanup_empty_archive_subdirs(orig_path, cfg, db=db)
        except OSError:
            pass


def _record_intake_ledger(
    cfg: HarnessConfig,
    db: Any,
    *,
    channel: str,
    status: str,
    file_name: str,
    ext: str = "",
    doc_id: str = "",
    reason_code: str = "",
    details: dict[str, Any] | None = None,
) -> None:
    fref = opaque_file_ref(file_name)
    fn = getattr(db, "record_intake_event", None)
    ledger_status = "ok"
    if callable(fn):
        try:
            fn(
                channel,
                status,
                fref,
                ext=ext,
                doc_id=doc_id,
                reason_code=reason_code,
                details=details or {},
            )
        except Exception:
            ledger_status = "fallback"
    else:
        ledger_status = "skipped"
    log_stage(
        cfg.logs_dir,
        "ingest",
        "intake_ledger",
        ledger_status,
        doc_id=doc_id,
        ext=ext,
        details={"channel": str(channel or "inbox"), "outcome": status, "reason_code": reason_code},
    )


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
    precomputed_sha256: str | None = None,
    channel: str = "inbox",
    _recursion_depth: int = 0,
    _recursion_budget: list[int] | None = None,
) -> dict[str, Any]:
    """Ingest a single file with parallel Stage-1 compute and serialized Stage-2 vault commit."""
    global _ACTIVE_INGEST_COUNT
    del privacy_level
    eff_channel = str(channel or "inbox").strip() or "inbox"
    ext = file_path.suffix.lower()
    budget = _recursion_budget if _recursion_budget is not None else [0]
    if _recursion_depth > _MAX_RECURSION_DEPTH:
        _record_intake_ledger(cfg, db, channel=eff_channel, status="skipped", file_name=file_path.name, ext=ext, reason_code="max_recursion_depth")
        return {"status": "skipped", "reason": "max_recursion_depth", "path": str(file_path)}
    if _recursion_depth > 0:
        if budget[0] >= _MAX_RECURSION_BUDGET:
            _record_intake_ledger(cfg, db, channel=eff_channel, status="skipped", file_name=file_path.name, ext=ext, reason_code="max_recursion_budget")
            return {"status": "skipped", "reason": "max_recursion_budget", "path": str(file_path)}
        budget[0] += 1
    try:
        lst = os.lstat(file_path)
    except OSError:
        _record_intake_ledger(cfg, db, channel=eff_channel, status="skipped", file_name=file_path.name, ext=ext, reason_code="not_found")
        return {"status": "skipped", "reason": "not_found", "path": str(file_path)}
    if stat.S_ISLNK(lst.st_mode):
        _record_intake_ledger(cfg, db, channel=eff_channel, status="skipped", file_name=file_path.name, ext=ext, reason_code="symlink_blocked")
        return {"status": "blocked", "reason": "symlink_blocked", "path": str(file_path)}
    if not stat.S_ISREG(lst.st_mode):
        _record_intake_ledger(cfg, db, channel=eff_channel, status="skipped", file_name=file_path.name, ext=ext, reason_code="not_found")
        return {"status": "skipped", "reason": "not_found", "path": str(file_path)}
    if lst.st_nlink > 1:
        _record_intake_ledger(cfg, db, channel=eff_channel, status="skipped", file_name=file_path.name, ext=ext, reason_code="hardlink_blocked")
        return {"status": "blocked", "reason": "hardlink_blocked", "path": str(file_path)}
    if ext not in SUPPORTED_EXTENSIONS:
        _record_intake_ledger(cfg, db, channel=eff_channel, status="skipped", file_name=file_path.name, ext=ext, reason_code="unsupported_ext")
        return {"status": "skipped", "reason": f"unsupported_ext:{ext}", "path": str(file_path)}

    with _INFLIGHT_COND:
        _ACTIVE_INGEST_COUNT += 1
    claimed_doc_id = ""
    stage_td: tempfile.TemporaryDirectory[str] | None = None
    try:
        # Check 0-byte files BEFORE sha256_file so empty corrupt PDFs/DOCXs go to quarantine instead of _duplicates
        fsize = int(lst.st_size)
        if fsize == 0:
            _record_intake_ledger(cfg, db, channel=eff_channel, status="error", file_name=file_path.name, ext=ext, reason_code="empty_file")
            with _INGEST_THREAD_LOCK:
                res_q = _quarantine_file(file_path, cfg, db, "Пустой файл (0 байт)", move_from_inbox=move_from_inbox)
                if move_from_inbox:
                    _cleanup_source_after_move(file_path, cfg, db=db)
                return res_q

        if ext == ".zip":
            res_z = _ingest_zip(
                file_path,
                cfg,
                db,
                parser,
                embedder,
                move_from_inbox=move_from_inbox,
                force=force,
                password=password or "",
                forced_topic=forced_topic,
                defer_obsidian_export=defer_obsidian_export,
                _recursion_depth=_recursion_depth,
                _recursion_budget=budget,
            )
            if move_from_inbox:
                with _INGEST_THREAD_LOCK:
                    _cleanup_source_after_move(file_path, cfg, db=db)
            return res_z

        t_start = time.monotonic()

        # Single O_NOFOLLOW open + fstat verification + immutable staging snapshot defeats TOCTOU/symlink-swap
        open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(str(file_path), open_flags)
        except OSError as exc:
            if exc.errno in {errno.ELOOP, getattr(errno, "EMLINK", -1)}:
                _record_intake_ledger(cfg, db, channel=eff_channel, status="skipped", file_name=file_path.name, ext=ext, reason_code="symlink_blocked")
                return {"status": "blocked", "reason": "symlink_blocked", "path": str(file_path)}
            _record_intake_ledger(cfg, db, channel=eff_channel, status="error", file_name=file_path.name, ext=ext, reason_code=type(exc).__name__)
            return {"status": "skipped", "reason": _safe_exc_summary(exc), "path": str(file_path)}

        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode) or fst.st_nlink > 1 or (fst.st_dev, fst.st_ino) != (lst.st_dev, lst.st_ino):
                os.close(fd)
                _record_intake_ledger(cfg, db, channel=eff_channel, status="skipped", file_name=file_path.name, ext=ext, reason_code="toctou_blocked")
                return {"status": "blocked", "reason": "symlink_blocked" if fst.st_nlink <= 1 else "hardlink_blocked", "path": str(file_path)}
            stage_td = tempfile.TemporaryDirectory(prefix="dv_stage_")
            staged_name = sanitize_windows_filename(file_path.name, max_len=140) or f"file{ext}"
            staged_path = Path(stage_td.name) / staged_name
            h = hashlib.sha256()
            staged_bytes = 0
            with os.fdopen(fd, "rb") as src_fh, staged_path.open("wb") as dst_fh:
                while True:
                    chunk = src_fh.read(262144)
                    if not chunk:
                        break
                    h.update(chunk)
                    dst_fh.write(chunk)
                    staged_bytes += len(chunk)
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise

        fsize = staged_bytes
        verified_sha = h.hexdigest()
        doc_id = (
            precomputed_sha256.strip().lower()
            if precomputed_sha256 and precomputed_sha256.strip() and precomputed_sha256.strip().lower() == verified_sha
            else verified_sha
        )

        # Claim in-flight doc_id so concurrent workers never double-parse the same payload
        while True:
            with _INFLIGHT_COND:
                if db.document_exists(doc_id) and not force:
                    dup_now = True
                    break
                if doc_id not in _INFLIGHT_DOC_IDS:
                    _INFLIGHT_DOC_IDS.add(doc_id)
                    claimed_doc_id = doc_id
                    dup_now = False
                    break
                _INFLIGHT_COND.wait(timeout=0.5)

        if dup_now:
            restored_from_trash = False
            restored_filename = file_path.name
            with _INGEST_THREAD_LOCK:
                if db.is_document_trashed(doc_id):
                    db.restore_documents([doc_id], actor=f"reingest:{eff_channel}")
                    passport = db.get_document_passport(doc_id) or {}
                    locked_fields = {str(x) for x in (passport.get("locked_fields") or [])}
                    cur_topic = str(passport.get("topic") or cfg.default_topic)
                    eff_topic = cur_topic
                    if forced_topic and "topic" not in locked_fields:
                        eff_topic = cfg.resolve_existing_topic(forced_topic)
                    arch_root = cfg.archive_dir.resolve()
                    arch_abs: Path | None = None
                    arch_rel = str(passport.get("archive_path") or "")
                    if arch_rel:
                        cand = resolve_path(arch_rel, cfg.root_dir)
                        try:
                            if not cand.is_symlink():
                                cand_res = cand.resolve()
                                if cand_res.is_relative_to(arch_root):
                                    arch_abs = cand_res
                        except OSError:
                            arch_abs = None

                    final_arch: Path | None = arch_abs
                    if final_arch is None or not final_arch.is_file():
                        dest_dir = _safe_topic_folder(cfg.archive_dir, eff_topic, max_depth=cfg.folder_max_depth)
                        target_name = str(passport.get("filename") or "").strip() or build_canonical_filename(
                            file_path.name,
                            eff_topic,
                            doc_date=str(passport.get("doc_date") or "") or None,
                            topic_mode=cfg.filename_topic_mode,
                            max_rel_path_len=cfg.max_rel_path_len,
                        )
                        target_name = sanitize_windows_filename(target_name, max_len=130)
                        cand_dest = dest_dir / target_name
                        if cand_dest.exists():
                            p_t = Path(target_name)
                            cand_dest = dest_dir / f"{p_t.stem[:96]}_{doc_id[:8]}{p_t.suffix}"
                        with mark_archive_write(cand_dest):
                            _atomic_copy_to(staged_path, cand_dest)
                        final_arch = cand_dest
                    elif forced_topic and "topic" not in locked_fields and eff_topic != cur_topic:
                        new_name = build_canonical_filename(
                            str(passport.get("original_filename") or passport.get("filename") or file_path.name),
                            eff_topic,
                            doc_date=str(passport.get("doc_date") or "") or None,
                            topic_mode=cfg.filename_topic_mode,
                            max_rel_path_len=cfg.max_rel_path_len,
                        )
                        final_arch = move_to_topic_folder(
                            final_arch,
                            cfg.archive_dir,
                            eff_topic,
                            doc_id,
                            target_name=new_name,
                            max_depth=cfg.folder_max_depth,
                        )

                    if final_arch is not None:
                        new_rel = to_portable_relpath(final_arch, cfg.root_dir)
                        restored_filename = final_arch.name
                        if (
                            eff_topic != cur_topic
                            or new_rel != arch_rel
                            or final_arch.name != str(passport.get("filename") or "")
                        ):
                            db.update_document_analysis(
                                doc_id=doc_id,
                                topic=eff_topic,
                                quality_tier=str(passport.get("quality_tier") or "raw:no_llm"),
                                quality_warning=str(passport.get("quality_warning") or ""),
                                actor=f"reingest:{eff_channel}",
                                new_archive_path=new_rel,
                                new_filename=final_arch.name,
                                analysis_status=str(passport.get("analysis_status") or "raw"),
                            )

                    if move_from_inbox:
                        try:
                            src_res = file_path.resolve()
                            if (
                                (final_arch is None or src_res != final_arch.resolve())
                                and (
                                    _is_inside_any_inbox(file_path, cfg)
                                    or src_res.is_relative_to(cfg.quarantine_dir.resolve())
                                )
                            ):
                                file_path.unlink(missing_ok=True)
                                _cleanup_source_after_move(file_path, cfg, db=db)
                        except OSError:
                            pass
                    restored_from_trash = True
                elif move_from_inbox and (
                    _is_inside_any_inbox(file_path, cfg)
                    or file_path.resolve().is_relative_to(cfg.archive_dir.resolve())
                    or file_path.resolve().is_relative_to(cfg.quarantine_dir.resolve())
                ):
                    dup_dir = cfg.archive_dir / "_duplicates"
                    dup_dir.mkdir(parents=True, exist_ok=True)
                    dup_dest = _unique_duplicate_dest(dup_dir, doc_id, file_path.name)
                    with mark_archive_write(dup_dest):
                        shutil.move(str(file_path), str(dup_dest))
                    _cleanup_source_after_move(file_path, cfg, db=db)
            if restored_from_trash:
                _record_intake_ledger(
                    cfg,
                    db,
                    channel=eff_channel,
                    status="ingested",
                    file_name=file_path.name,
                    ext=ext,
                    doc_id=doc_id,
                    reason_code="restored_from_trash",
                )
                return {
                    "status": "restored",
                    "doc_id": doc_id,
                    "filename": restored_filename,
                    "restored_from_trash": True,
                }
            _record_intake_ledger(cfg, db, channel=eff_channel, status="duplicate", file_name=file_path.name, ext=ext, doc_id=doc_id, reason_code="duplicate_sha256")
            return {"status": "duplicate", "doc_id": doc_id, "filename": file_path.name}

        plan = get_compute_plan(cfg)
        guard = get_resource_guard()
        guard.wait_for_ram_headroom(plan.min_free_ram_mb)

        log_stage(cfg.logs_dir, "ingest", "parse", "ok", doc_id=doc_id, ext=ext, details={"phase": "start"})
        t_parse = time.monotonic()
        try:
            with guard.large_file_gate(fsize, plan.large_file_mb, plan.large_file_concurrency):
                parsed = parser.parse(staged_path, password=password)
        except Exception as exc:
            parse_ms = round((time.monotonic() - t_parse) * 1000.0, 2)
            log_stage(cfg.logs_dir, "ingest", "parse", "error", doc_id=doc_id, ext=ext, duration_ms=parse_ms, details={"reason_code": type(exc).__name__})
            _record_intake_ledger(cfg, db, channel=eff_channel, status="error", file_name=file_path.name, ext=ext, doc_id=doc_id, reason_code=type(exc).__name__)
            with _INGEST_THREAD_LOCK:
                res_q = _quarantine_file(file_path, cfg, db, _safe_exc_summary(exc), move_from_inbox=move_from_inbox)
                if move_from_inbox:
                    _cleanup_source_after_move(file_path, cfg, db=db)
                return res_q
        parse_ms = round((time.monotonic() - t_parse) * 1000.0, 2)
        log_stage(
            cfg.logs_dir,
            "ingest",
            "parse",
            "ok",
            doc_id=doc_id,
            ext=ext,
            duration_ms=parse_ms,
            details={"pages": parsed.page_count, "tables": len(parsed.tables), "entities": len(parsed.entities)},
        )
        ocr_scores = [float(p["ocr_quality_score"]) for p in parsed.pages if p.get("ocr_quality_score") is not None]
        loop_pages = sum(1 for p in parsed.pages if p.get("ocr_loop_detected"))
        if ocr_scores or loop_pages:
            log_stage(
                cfg.logs_dir,
                "ingest",
                "ocr_quality",
                "fallback" if loop_pages else "ok",
                doc_id=doc_id,
                ext=ext,
                details={
                    "scored_pages": len(ocr_scores),
                    "avg_score": round(sum(ocr_scores) / len(ocr_scores), 2) if ocr_scores else 0.0,
                    "loop_pages": loop_pages,
                },
            )
        log_stage(
            cfg.logs_dir,
            "ingest",
            "section_tree",
            "ok",
            doc_id=doc_id,
            ext=ext,
            details={"sections": len(parsed.sections), "outline": len(parsed.outline)},
        )
        if ext == ".pdf":
            log_stage(
                cfg.logs_dir,
                "ingest",
                "exhibit_extract",
                "ok" if cfg.extract_pdf_exhibits else "skipped",
                doc_id=doc_id,
                ext=ext,
                details={"exhibits": len(parsed.exhibits)},
            )
        log_stage(
            cfg.logs_dir,
            "ingest",
            "prompt_injection_scan",
            "fallback" if parsed.prompt_injection_risk else "ok",
            doc_id=doc_id,
            ext=ext,
            details={"risk": parsed.prompt_injection_risk or "none", "signals": len(parsed.prompt_injection_signals)},
        )

        vault_pass = cfg.resolve_master_key() if cfg.encrypt_vault else ""

        # Render PNG screenshots once in memory for low-OCR/complex PDF pages and skip truly blank pages
        images_by_page: dict[int, bytes] = {}
        blank_pages_map: dict[int, bool] = {}
        if ext == ".pdf":
            vlm_page_nums = [int(p["page_num"]) for p in parsed.pages if p.get("needs_vlm_ocr")]
            if vlm_page_nums:
                images_by_page, blank_pages_map = render_pdf_pages_to_bytes(
                    staged_path,
                    vlm_page_nums,
                    password=password or "",
                )
            for p in parsed.pages:
                p_num = int(p["page_num"])
                if p.get("needs_vlm_ocr"):
                    if blank_pages_map.get(p_num):
                        p["needs_vlm_ocr"] = False
                    elif cfg.enable_vlm_page_screenshots and p_num in images_by_page:
                        shot_file = cfg.parsed_dir / f"{doc_id}_p{p_num}.png"
                        write_protected_bytes(
                            shot_file,
                            images_by_page[p_num],
                            encrypt=cfg.encrypt_vault,
                            passphrase=vault_pass,
                            kind="parsed_png",
                        )
                        p["screenshot_path"] = to_portable_relpath(shot_file, cfg.root_dir)

        visual_hash = ""
        if ext in {".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp"}:
            visual_hash = compute_image_dhash(staged_path)
        elif ext == ".pdf":
            if 1 in images_by_page:
                try:
                    from PIL import Image

                    with Image.open(io.BytesIO(images_by_page[1])) as pil_p1:
                        visual_hash = compute_image_dhash(pil_p1)
                except Exception:
                    visual_hash = ""
            else:
                from .parser import _PDFIUM_LOCK

                pdf_doc = None
                pil_p1 = None
                try:
                    import pypdfium2 as pdfium

                    with _PDFIUM_LOCK:
                        pdf_doc = pdfium.PdfDocument(str(staged_path), password=password or None)
                        page = None
                        bitmap = None
                        try:
                            if len(pdf_doc) > 0:
                                page = pdf_doc[0]
                                bitmap = page.render(scale=1.0)
                                rendered = bitmap.to_pil()
                                pil_p1 = rendered.copy()
                                if rendered is not pil_p1 and hasattr(rendered, "close"):
                                    rendered.close()
                        finally:
                            if bitmap is not None and hasattr(bitmap, "close"):
                                try:
                                    bitmap.close()
                                except Exception:
                                    pass
                            if page is not None and hasattr(page, "close"):
                                try:
                                    page.close()
                                except Exception:
                                    pass
                            try:
                                pdf_doc.close()
                            except Exception:
                                pass
                    if pil_p1 is not None:
                        visual_hash = compute_image_dhash(pil_p1)
                except Exception:
                    visual_hash = ""
                finally:
                    if pil_p1 is not None and hasattr(pil_p1, "close"):
                        try:
                            pil_p1.close()
                        except Exception:
                            pass
        images_by_page.clear()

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
            doc_date, doc_date_source = extract_best_doc_date_with_source(
                parsed.entities,
                file_path,
                first_pages_text="\f".join(page_texts[:3]),
            )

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
        t_chunk = time.monotonic()
        child_chunks = build_parent_child_chunks(
            parsed.pages,
            sections=parsed.sections,
            filename=orig_name,
            doc_type=parsed.doc_type,
            topic=resolved_topic,
            doc_date=doc_date,
            counterparty=counterparty,
            subject=parsed.subject,
            max_chars=cfg.chunk_max_chars,
            overlap_chars=cfg.chunk_overlap_chars,
        )
        log_stage(
            cfg.logs_dir,
            "ingest",
            "section_chunk",
            "ok",
            doc_id=doc_id,
            ext=ext,
            duration_ms=(time.monotonic() - t_chunk) * 1000.0,
            details={"chunks": len(child_chunks)},
        )
        extraction_profile = match_extraction_profile(
            topic=resolved_topic,
            doc_type=parsed.doc_type,
            text="\n\n".join(page_texts[:5]),
        )
        all_refs: list[dict[str, Any]] = []
        for p in parsed.pages:
            all_refs.extend(extract_reference_numbers(str(p.get("text") or ""), int(p.get("page_num", 1) or 1)))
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

        # Run OptionalGLiNER inference BEFORE opening the SQLite/VaultSession write transaction
        ner_tags_all: list[dict[str, Any]] = []
        if cfg.ner_enabled:
            from .runtime import get_model_manager

            ner = get_model_manager().get_ner(cfg)
            for p in parsed.pages[:5]:
                ntags, _ = ner.extract_tags_and_type(p["text"], page_num=int(p["page_num"]))
                ner_tags_all.extend(ntags)

        # Stage 2: short serialized commit to filesystem + encrypted SQLite vault
        # Lock order strictly: _INGEST_THREAD_LOCK -> .ingest_commit.lock -> harness.db.enc.lock
        with _INGEST_THREAD_LOCK:
            with vault_file_lock(cfg.db_path.parent / ".ingest_commit.lock", timeout=60.0):
                if cfg.encrypt_vault:
                    refresh_active_vault_session(cfg)
                if db.document_exists(doc_id) and not force:
                    if move_from_inbox and (
                        _is_inside_any_inbox(file_path, cfg)
                        or file_path.resolve().is_relative_to(cfg.archive_dir.resolve())
                        or file_path.resolve().is_relative_to(cfg.quarantine_dir.resolve())
                    ):
                        dup_dir = cfg.archive_dir / "_duplicates"
                        dup_dir.mkdir(parents=True, exist_ok=True)
                        dup_dest = _unique_duplicate_dest(dup_dir, doc_id, file_path.name)
                        with mark_archive_write(dup_dest):
                            shutil.move(str(file_path), str(dup_dest))
                        _cleanup_source_after_move(file_path, cfg, db=db)
                    _record_intake_ledger(cfg, db, channel=eff_channel, status="duplicate", file_name=file_path.name, ext=ext, doc_id=doc_id, reason_code="duplicate_sha256")
                    return {"status": "duplicate", "doc_id": doc_id, "filename": file_path.name}

                resolved_topic = cfg.ensure_topic_registered(resolved_topic, sync_root_only=True)

                # Stage originals/ and archive/ copies atomically via .part + os.replace; remove source only AFTER commit + parsed write
                orig_inbox_path = file_path
                created_orig: Path | None = None
                rel_original = ""
                if cfg.keep_original_copy:
                    year = doc_date[:4] if len(doc_date) >= 4 and doc_date[:4].isdigit() else datetime.now(timezone.utc).strftime("%Y")
                    orig_dest_dir = cfg.originals_dir / year
                    orig_safe_name = sanitize_windows_filename(orig_name, max_len=110)
                    orig_copy = orig_dest_dir / f"{doc_id[:8]}_{orig_safe_name}"
                    if not orig_copy.exists():
                        _atomic_copy_to(staged_path, orig_copy)
                        created_orig = orig_copy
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

                dest_dir = _safe_topic_folder(cfg.archive_dir, resolved_topic, max_depth=cfg.max_folder_depth)
                archived_path = dest_dir / target_filename
                if archived_path.exists() and archived_path.resolve() != file_path.resolve():
                    tp = Path(target_filename)
                    archived_path = dest_dir / f"{tp.stem[:96]}_{doc_id[:8]}{tp.suffix}"
                created_archive: Path | None = None
                if archived_path.resolve() != file_path.resolve():
                    with mark_archive_write(archived_path):
                        _atomic_copy_to(staged_path, archived_path)
                    created_archive = archived_path
                final_filename = archived_path.name

                searchable_pdf_applied = 0
                if (
                    cfg.write_searchable_pdf_on_ocr
                    and ext == ".pdf"
                    and any(
                        p.get("ocr_quality_score", -1) >= 0 and not str(p.get("native_text") or "").strip()
                        for p in parsed.pages
                    )
                ):
                    t_pdfa = time.monotonic()
                    try:
                        from .scan_ops import write_searchable_pdf

                        with mark_archive_write(archived_path):
                            wb_res = write_searchable_pdf(archived_path, parsed.pages, archived_path)
                        if wb_res.get("ok"):
                            searchable_pdf_applied = 1
                            log_stage(
                                cfg.logs_dir,
                                "ingest",
                                "pdfa_writeback",
                                "ok",
                                doc_id=doc_id,
                                ext=ext,
                                duration_ms=(time.monotonic() - t_pdfa) * 1000.0,
                                details={
                                    "backend": str(wb_res.get("backend") or ""),
                                    "pages_layered": int(wb_res.get("pages_layered") or 0),
                                    "verified_chars": int(wb_res.get("verified_chars") or 0),
                                },
                            )
                        else:
                            log_stage(
                                cfg.logs_dir,
                                "ingest",
                                "pdfa_writeback",
                                "fallback",
                                doc_id=doc_id,
                                ext=ext,
                                duration_ms=(time.monotonic() - t_pdfa) * 1000.0,
                                details={"reason_code": "no_verified_chars"},
                            )
                    except Exception as exc:
                        log_stage(
                            cfg.logs_dir,
                            "ingest",
                            "pdfa_writeback",
                            "fallback",
                            doc_id=doc_id,
                            ext=ext,
                            duration_ms=(time.monotonic() - t_pdfa) * 1000.0,
                            details={"reason_code": type(exc).__name__},
                        )

                cfg.parsed_dir.mkdir(parents=True, exist_ok=True)
                md_path = cfg.parsed_dir / f"{doc_id}.md"
                json_path = cfg.parsed_dir / f"{doc_id}.json"

                rel_archive = to_portable_relpath(archived_path, cfg.root_dir)
                rel_md = to_portable_relpath(md_path, cfg.root_dir)
                rel_json = to_portable_relpath(json_path, cfg.root_dir)

                email_msg_id = str((parsed.yaml_meta or {}).get("message_id") or "")
                email_in_reply_to = str((parsed.yaml_meta or {}).get("in_reply_to") or "")
                email_refs = list((parsed.yaml_meta or {}).get("references") or [])
                vlm_pages = sum(1 for p in parsed.pages if p.get("needs_vlm_ocr"))
                written_parsed: list[Path] = []

                # Commit SQLite mutations and parsed cache writes together inside db.batch_write()
                auto_display_title = ""
                if cfg.is_module_enabled("smart_titles"):
                    try:
                        from .modules.smart_titles import generate_display_title

                        auto_display_title = generate_display_title(
                            filename=final_filename,
                            original_filename=orig_name,
                            doc_type=parsed.doc_type,
                            topic=resolved_topic,
                            summary=auto_summary,
                            subject=parsed.subject,
                            doc_date=doc_date,
                            entities=parsed.entities,
                        )
                    except Exception:
                        auto_display_title = ""

                try:
                    with db.batch_write():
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
                            parse_version=get_parse_version_for_ext(ext),
                            chunk_version=CHUNK_PIPELINE_VERSION if (child_chunks and chunk_embeddings) or not any(t.strip() for t in page_texts) else 0,
                            tag_version=TAG_RULES_VERSION,
                            embed_signature=cfg.embed_signature,
                            sections=parsed.sections,
                            exhibits=parsed.exhibits,
                            prompt_injection_risk=parsed.prompt_injection_risk,
                            extraction_profile=extraction_profile,
                            searchable_pdf_applied=searchable_pdf_applied,
                            display_title=auto_display_title,
                        )
                        add_pages_kwargs: dict[str, Any] = {
                            "doc_id": doc_id,
                            "filename": final_filename,
                            "topic": resolved_topic,
                            "pages": parsed.pages,
                            "embeddings": embeddings,
                            "tables": parsed.tables,
                        }
                        if centroid_vec is not None and _supports_kwarg(db.add_pages_and_tables, "update_centroid"):
                            add_pages_kwargs["update_centroid"] = False
                        db.add_pages_and_tables(**add_pages_kwargs)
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
                        for ref in all_refs:
                            dynamic_tags.append(
                                {
                                    "page_num": int(ref.get("page_num", 1) or 1),
                                    "table_idx": 0,
                                    "row_idx": 0,
                                    "tag_type": str(ref.get("ref_type") or "ref_no"),
                                    "value": str(ref.get("value") or ""),
                                    "normalized_value": str(ref.get("normalized_value") or ""),
                                    "source": "ref_extractor",
                                    "confidence": 0.95,
                                }
                            )
                        tag_sync = db.sync_extracted_tags(doc_id, dynamic_tags)
                        new_relations += tag_sync["new_relations"]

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
                        ref_rels = 0
                        if all_refs and hasattr(db, "link_exact_reference_relations"):
                            try:
                                ref_rels = int(db.link_exact_reference_relations(doc_id, all_refs) or 0)
                                new_relations += ref_rels
                            except Exception:
                                ref_rels = 0
                        log_stage(
                            cfg.logs_dir,
                            "ingest",
                            "ref_link",
                            "ok" if all_refs else "skipped",
                            doc_id=doc_id,
                            ext=ext,
                            details={"refs_found": len(all_refs), "relations_added": ref_rels},
                        )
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

                        md_expected = md_path.with_name(f"{md_path.name}.enc") if cfg.encrypt_vault else md_path
                        md_existed = md_expected.exists()
                        md_written = write_protected_text(
                            md_path,
                            parsed.full_markdown,
                            encrypt=cfg.encrypt_vault,
                            passphrase=vault_pass,
                            kind="parsed_text",
                        )
                        if not md_existed:
                            written_parsed.append(md_written)
                        json_expected = json_path.with_name(f"{json_path.name}.enc") if cfg.encrypt_vault else json_path
                        json_existed = json_expected.exists()
                        json_written = write_protected_text(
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
                        if not json_existed:
                            written_parsed.append(json_written)
                except Exception:
                    for p_tmp in (created_archive, created_orig, *written_parsed):
                        if p_tmp is not None:
                            try:
                                p_tmp.unlink(missing_ok=True)
                            except Exception:
                                pass
                    raise

                if move_from_inbox and orig_inbox_path.resolve() != archived_path.resolve():
                    orig_inbox_path.unlink(missing_ok=True)
                    _cleanup_source_after_move(orig_inbox_path, cfg, db=db)

            _record_intake_ledger(
                cfg,
                db,
                channel=eff_channel,
                status="ingested",
                file_name=orig_name,
                ext=ext,
                doc_id=doc_id,
                details={"pages": parsed.page_count, "chunks": len(child_chunks), "vlm_pages": vlm_pages},
            )
            log_stage(
                cfg.logs_dir,
                "ingest",
                "commit",
                "ok",
                doc_id=doc_id,
                ext=ext,
                duration_ms=duration_ms,
                details={
                    "pages": parsed.page_count,
                    "truncated": parsed.truncated,
                    "tables": len(parsed.tables),
                    "entities": len(parsed.entities),
                    "tags_added": tag_sync["added"],
                    "new_relations": new_relations,
                    "needs_vlm_pages": vlm_pages,
                    "searchable_pdf_applied": searchable_pdf_applied,
                },
            )

        # Ingest email attachments automatically and link them to this EML document
        child_results: list[dict[str, Any]] = []
        if parsed.attachments and _recursion_depth < _MAX_RECURSION_DEPTH:
            with tempfile.TemporaryDirectory(prefix="harness_eml_") as tmpdir:
                for att_name, att_bytes in parsed.attachments:
                    safe_att = sanitize_windows_filename(att_name, max_len=110)
                    att_path = Path(tmpdir) / safe_att
                    if att_path.suffix.lower() in SUPPORTED_EXTENSIONS:
                        if att_path.exists():
                            c_idx = 2
                            while True:
                                cand = att_path.with_name(f"{att_path.stem}_{c_idx}{att_path.suffix}")
                                if not cand.exists():
                                    att_path = cand
                                    break
                                c_idx += 1
                        att_path.write_bytes(att_bytes)
                        child_res = ingest_file(
                            att_path,
                            cfg,
                            db,
                            parser,
                            embedder,
                            move_from_inbox=True,
                            parent_doc_id=doc_id,
                            forced_topic=resolved_topic,
                            defer_obsidian_export=True,
                            channel="email_attachment",
                            _recursion_depth=_recursion_depth + 1,
                            _recursion_budget=budget,
                        )
                        child_results.append(child_res)
                        if child_res.get("reason") == "max_recursion_budget":
                            break

        if not defer_obsidian_export and cfg.auto_export_obsidian:
            try:
                from .obsidian_export import export_obsidian_vault

                export_obsidian_vault(cfg, db, export_plain=False)
            except Exception:
                pass
        if cfg.encrypt_vault and not defer_obsidian_export:
            seal_active_vault_session(cfg)
        if plan.batch_cooldown_ms > 0:
            time.sleep(plan.batch_cooldown_ms / 1000.0)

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
    finally:
        if stage_td is not None:
            try:
                stage_td.cleanup()
            except Exception:
                pass
        with _INFLIGHT_COND:
            if claimed_doc_id:
                _INFLIGHT_DOC_IDS.discard(claimed_doc_id)
            _ACTIVE_INGEST_COUNT = max(0, _ACTIVE_INGEST_COUNT - 1)
            _INFLIGHT_COND.notify_all()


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
    force: bool = True,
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
        force=bool(force),
        password=password or None,
    )
    if res.get("status") != "quarantined" and err_file.exists():
        err_file.unlink(missing_ok=True)
    return res


def delete_quarantine_file(filename: str, cfg: HarnessConfig) -> dict[str, Any]:
    """Safely remove a quarantined file (and its .error.txt sidecar) strictly inside data/quarantine/."""
    raw = str(filename or "").strip()
    if not raw or "/" in raw or "\\" in raw or raw in {".", ".."} or raw.startswith(".") or raw.endswith(".error.txt"):
        return {"ok": False, "deleted": False, "error": "Invalid quarantine filename"}
    q_dir = cfg.quarantine_dir.resolve()
    q_dir.mkdir(parents=True, exist_ok=True)
    cand = q_dir / raw
    if cand.is_symlink():
        return {"ok": False, "deleted": False, "error": "Symlinks are not allowed in quarantine"}
    resolved = cand.resolve()
    if not resolved.is_relative_to(q_dir) or resolved == q_dir:
        return {"ok": False, "deleted": False, "error": "Path escapes quarantine directory"}
    deleted = False
    if resolved.is_file():
        resolved.unlink(missing_ok=True)
        deleted = True
    err_sidecar = resolved.with_name(f"{resolved.name}.error.txt")
    if err_sidecar.is_file() and not err_sidecar.is_symlink() and err_sidecar.resolve().is_relative_to(q_dir):
        err_sidecar.unlink(missing_ok=True)
    if deleted:
        log_stage(cfg.logs_dir, "ingest", "quarantine_delete", "ok", ext=resolved.suffix.lower())
    return {"ok": True, "deleted": deleted, "filename": raw}


def clear_quarantine_files(cfg: HarnessConfig, *, empty_only: bool = False) -> dict[str, Any]:
    """Remove quarantined files (all or only 0-byte empty files) safely inside data/quarantine/."""
    deleted_files: list[str] = []
    for item in list_quarantine_files(cfg):
        if empty_only and int(item.get("size_bytes") or 0) > 0:
            continue
        fname = str(item.get("filename") or "")
        res = delete_quarantine_file(fname, cfg)
        if res.get("deleted"):
            deleted_files.append(fname)
    return {"ok": True, "deleted_count": len(deleted_files), "deleted_files": deleted_files}


def build_pipeline(cfg: HarnessConfig | None = None) -> tuple[HarnessConfig, HarnessDB, DocumentParser, LocalEmbedder]:
    from .runtime import get_shared_pipeline

    return get_shared_pipeline(cfg)


def _classify_ingest_lane(path: Path) -> tuple[bool, int]:
    """Sort key placing fast non-OCR files ahead of heavy visual/OCR files, smallest first."""
    is_ocr = path.suffix.lower() in VISUAL_OCR_EXTENSIONS
    try:
        size = int(path.stat().st_size)
    except OSError:
        size = 0
    return (is_ocr, size)


def _run_parallel_ingest(
    tasks: list[tuple[Path, Callable[[Path], dict[str, Any] | None]]],
    cfg: HarnessConfig,
    *,
    seal_every: int = 25,
) -> list[dict[str, Any]]:
    """Execute ingestion tasks sequentially or in a bounded thread pool sized by ComputePlan."""
    if not tasks:
        return []
    ordered_tasks = sorted(tasks, key=lambda item: _classify_ingest_lane(item[0]))
    plan = get_compute_plan(cfg)
    guard = get_resource_guard()
    workers = max(1, int(plan.ingest_workers))
    results: list[dict[str, Any]] = []
    processed_since_seal = 0

    def _exec_one(p: Path, fn: Callable[[Path], dict[str, Any] | None]) -> dict[str, Any] | None:
        is_heavy = p.suffix.lower() in VISUAL_OCR_EXTENSIONS
        guard.wait_for_ram_headroom(plan.min_free_ram_mb)
        with guard.dynamic_slot(plan, is_heavy=is_heavy):
            return fn(p)

    def _maybe_seal() -> None:
        nonlocal processed_since_seal
        if cfg.encrypt_vault and seal_every > 0 and processed_since_seal >= seal_every:
            processed_since_seal = 0
            try:
                seal_active_vault_session(cfg)
            except Exception:
                pass

    if workers <= 1 or len(ordered_tasks) <= 1:
        for path, fn in ordered_tasks:
            res = _exec_one(path, fn)
            if res is not None:
                results.append(res)
                processed_since_seal += 1
                _maybe_seal()
        return results

    fast_q = deque(item for item in ordered_tasks if item[0].suffix.lower() not in VISUAL_OCR_EXTENSIONS)
    heavy_q = deque(item for item in ordered_tasks if item[0].suffix.lower() in VISUAL_OCR_EXTENSIONS)
    heavy_cap = max(
        1,
        min(
            workers,
            plan.ocr_pool_size if plan.ocr_pool_size > 0 else max(1, workers // 2),
        ),
    )

    def _pop_next(cur_heavy: int) -> tuple[Path, Callable[[Path], dict[str, Any] | None], bool] | None:
        target_heavy = max(1, min(heavy_cap, workers - 1)) if fast_q else heavy_cap
        if heavy_q and cur_heavy < target_heavy:
            p, fn = heavy_q.popleft()
            return p, fn, True
        if fast_q:
            p, fn = fast_q.popleft()
            return p, fn, False
        if heavy_q:
            p, fn = heavy_q.popleft()
            return p, fn, True
        return None

    max_in_flight = workers * 2
    in_flight: dict[Any, bool] = {}
    heavy_in_flight = 0
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="pdh-ingest-worker") as pool:
        while len(in_flight) < max_in_flight:
            nxt = _pop_next(heavy_in_flight)
            if nxt is None:
                break
            p, fn, is_h = nxt
            in_flight[pool.submit(_exec_one, p, fn)] = is_h
            if is_h:
                heavy_in_flight += 1
        while in_flight:
            done, _ = wait(list(in_flight.keys()), return_when=FIRST_COMPLETED)
            for fut in done:
                was_h = in_flight.pop(fut, False)
                if was_h:
                    heavy_in_flight = max(0, heavy_in_flight - 1)
                res = fut.result()
                if res is not None:
                    results.append(res)
                    processed_since_seal += 1
                    _maybe_seal()
                while len(in_flight) < max_in_flight:
                    nxt = _pop_next(heavy_in_flight)
                    if nxt is None:
                        break
                    p_next, fn_next, is_h_next = nxt
                    in_flight[pool.submit(_exec_one, p_next, fn_next)] = is_h_next
                    if is_h_next:
                        heavy_in_flight += 1
    return results


def ingest_pending_inbox(cfg: HarnessConfig | None = None) -> list[dict[str, Any]]:
    t0 = time.monotonic()
    c_chk = cfg or HarnessConfig.load_cached()
    if count_pending_inbox_files(c_chk) == 0:
        return []
    c, db, parser, embedder = build_pipeline(c_chk)
    seen_paths: set[Path] = set()
    items: list[Path] = []
    for inbox_dir in c.all_inbox_dirs:
        if not inbox_dir.exists():
            continue
        for item in _walk_supported_files(inbox_dir, recursive=True, cfg=c):
            try:
                rp = item.resolve()
            except OSError:
                continue
            if rp in seen_paths:
                continue
            seen_paths.add(rp)
            items.append(item)

    def _run_one(item: Path) -> dict[str, Any]:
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
            print(f"[ingest] {res.get('status')}: {_fmt_console_ref(item.name, c)} -> {_fmt_console_meta(str(res.get('topic', '')), c)}")
            return res
        except Exception as exc:
            print(f"[ingest:error] {_fmt_console_ref(item.name, c)}: {type(exc).__name__}")
            log_event(c.logs_dir, "ingest", "inbox_item_error", {"filename": item.name, "error": str(exc)}, level="WARNING")
            with _INGEST_THREAD_LOCK:
                return _quarantine_file(item, c, db, _safe_exc_summary(exc), move_from_inbox=True)

    results = _run_parallel_ingest([(it, _run_one) for it in items], c)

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
    preserve_sub = bool(rule.get("preserve_subfolders", False))
    rel_parent = ""
    if preserve_sub and rule.get("recursive", True):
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
        if (cached.get("doc_id") and db.document_exists(str(cached["doc_id"]))) or st_name in {"quarantined", "zip_unpacked", "duplicate"}:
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
        precomputed_sha256=sha,
    )
    if move_file and res.get("status") == "duplicate" and file_path.exists():
        try:
            dup_dir = cfg.archive_dir / "_duplicates"
            dup_dest = _unique_duplicate_dest(dup_dir, str(res.get("doc_id") or sha), file_path.name)
            _atomic_copy_to(file_path, dup_dest)
            file_path.unlink(missing_ok=True)
        except Exception:
            pass

    if file_path.exists():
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
    """Scan configured local watched folders and ingest new/modified supported files in parallel."""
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
        res_lock = threading.Lock()
        for rule in rules:
            watch_root, err = validate_watched_folder_path(str(rule["path"]), c, locale=locale)
            if err or watch_root is None:
                summary["errors"].append({"id": rule["id"], "path": rule["path"], "error": err or "invalid path"})
                continue
            items = _walk_supported_files(watch_root, recursive=bool(rule.get("recursive", True)), cfg=c)
            rid = str(rule["id"])
            pending_items: list[Path] = []
            for item in items:
                try:
                    if not item.is_file() or item.is_symlink():
                        summary["skipped_unchanged"] += 1
                        continue
                    st = item.stat()
                    cached = db.get_watched_sync_entry(rid, str(item.resolve()))
                except OSError:
                    summary["skipped_unchanged"] += 1
                    continue
                if cached and int(cached["mtime_ns"]) == int(st.st_mtime_ns) and int(cached["size_bytes"]) == int(st.st_size):
                    st_name = str(cached.get("status") or "")
                    if (cached.get("doc_id") and db.document_exists(str(cached["doc_id"]))) or st_name in {"quarantined", "zip_unpacked", "duplicate"}:
                        summary["skipped_unchanged"] += 1
                        continue
                pending_items.append(item)

            def _run_watched(item: Path, _rule: dict[str, Any] = rule, _root: Path = watch_root) -> dict[str, Any] | None:
                try:
                    res = _ingest_watched_file(
                        item,
                        _rule,
                        _root,
                        c,
                        db,
                        parser,
                        embedder,
                        defer_obsidian=True,
                    )
                    if res is None:
                        with res_lock:
                            summary["skipped_unchanged"] += 1
                        return None
                    entry = {
                        "rule_id": _rule["id"],
                        "filename": item.name,
                        "status": res.get("status"),
                        "doc_id": res.get("doc_id", ""),
                        "topic": res.get("topic", ""),
                    }
                    with res_lock:
                        summary["processed"] += 1
                        summary["results"].append(entry)
                    return entry
                except Exception as exc:
                    log_event(c.logs_dir, "watched_folders", "item_error", {"id": _rule["id"], "file": item.name, "error": str(exc)}, level="WARNING")
                    with res_lock:
                        summary["errors"].append({"id": _rule["id"], "file": item.name, "error": _safe_exc_summary(exc)})
                    return None

            _run_parallel_ingest([(it, _run_watched) for it in pending_items], c)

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


def scan_archive_for_new_files(
    cfg: HarnessConfig | None = None,
    *,
    locale: str = "en",
) -> dict[str, Any]:
    """Detect untracked files dropped directly into data/archive/ (incl. subfolders) and auto-sort/index them."""
    _ = locale
    with _ARCHIVE_SCAN_LOCK:
        c, db, parser, embedder = build_pipeline(cfg)
        arch_root = c.archive_dir
        if not arch_root.is_dir():
            return {"ok": True, "processed": 0, "skipped_tracked": 0, "errors": [], "results": []}
        tracked = db.get_tracked_archive_paths()
        candidates = _walk_supported_files(arch_root, recursive=True, cfg=c)
        untracked: list[Path] = []
        skipped_tracked = 0
        for item in candidates:
            if _is_active_archive_write(item):
                skipped_tracked += 1
                continue
            rel = to_portable_relpath(item, c.root_dir)
            if rel in tracked:
                skipped_tracked += 1
                continue
            untracked.append(item)

        summary: dict[str, Any] = {
            "ok": True,
            "processed": 0,
            "skipped_tracked": skipped_tracked,
            "errors": [],
            "results": [],
        }
        if not untracked:
            return summary

        res_lock = threading.Lock()

        def _run_arch(item: Path) -> dict[str, Any] | None:
            if _is_active_archive_write(item):
                return None
            rel_now = to_portable_relpath(item, c.root_dir)
            if db.is_archive_path_tracked(rel_now):
                return None
            try:
                res = ingest_file(
                    item,
                    c,
                    db,
                    parser,
                    embedder,
                    move_from_inbox=True,
                    forced_topic=None,
                    defer_obsidian_export=True,
                )
                with res_lock:
                    summary["processed"] += 1
                    summary["results"].append(res)
                return res
            except Exception as exc:
                log_event(c.logs_dir, "archive_watch", "item_error", {"file": item.name, "error": str(exc)}, level="WARNING")
                with res_lock:
                    summary["errors"].append({"file": item.name, "error": _safe_exc_summary(exc)})
                return None

        _run_parallel_ingest([(it, _run_arch) for it in untracked], c)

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
            "archive_watch",
            "scan_completed",
            {"processed": summary["processed"], "skipped_tracked": skipped_tracked, "errors": len(summary["errors"])},
        )
        return summary


def scan_all_sources(
    cfg: HarnessConfig | None = None,
    *,
    include_inboxes: bool = True,
    include_watched: bool = True,
    include_archive: bool = True,
    locale: str = "en",
) -> dict[str, Any]:
    """Run unified scan across inboxes, external watched folders, and untracked data/archive/ drops."""
    c = cfg or HarnessConfig.load_cached()
    eff_loc = locale or c.effective_locale()
    inbox_results: list[dict[str, Any]] = []
    watched_res: dict[str, Any] = {"folders_checked": 0, "processed": 0, "skipped_unchanged": 0, "errors": [], "results": []}
    archive_res: dict[str, Any] = {"processed": 0, "skipped_tracked": 0, "errors": [], "results": []}

    if include_inboxes:
        inbox_results = ingest_pending_inbox(c)
    if include_watched and any(r.get("enabled", True) for r in c.watched_folders):
        watched_res = sync_watched_folders(c, locale=eff_loc)
    if include_archive and c.auto_watch_archive:
        archive_res = scan_archive_for_new_files(c, locale=eff_loc)

    combined_results = [
        *inbox_results,
        *watched_res.get("results", []),
        *archive_res.get("results", []),
    ]
    combined_errors = [
        *watched_res.get("errors", []),
        *archive_res.get("errors", []),
    ]
    total_processed = len(inbox_results) + int(watched_res.get("processed", 0)) + int(archive_res.get("processed", 0))
    return {
        "ok": True,
        "processed": total_processed,
        "inbox_processed": len(inbox_results),
        "watched_processed": int(watched_res.get("processed", 0)),
        "archive_processed": int(archive_res.get("processed", 0)),
        "watched_folders_checked": int(watched_res.get("folders_checked", 0)),
        "skipped_unchanged": int(watched_res.get("skipped_unchanged", 0)),
        "skipped_tracked": int(archive_res.get("skipped_tracked", 0)),
        "errors": combined_errors,
        "results": combined_results,
    }


def _wait_until_file_stable(path: Path, checks: int | None = None, interval: float | None = None, max_wait: float = 15.0) -> bool:
    """Wait until dropped/copied file stops changing size/mtime and can be opened for reading."""
    deadline = time.monotonic() + max_wait
    last_sig: tuple[int, int] | None = None
    stable = 0
    while time.monotonic() < deadline:
        try:
            if path.is_symlink() or not path.exists() or not path.is_file():
                return False
            st = path.stat()
            cur_size = int(st.st_size)
            cur_mtime_ns = int(st.st_mtime_ns)
            # Check readable handle (catches Windows exclusive locks by browsers/Acrobat)
            with path.open("rb"):
                pass
        except OSError:
            stable = 0
            last_sig = None
            time.sleep(0.5)
            continue

        cur_sig = (cur_size, cur_mtime_ns)
        req_checks = checks if checks is not None else (3 if cur_size > 1_048_576 else 2)
        sleep_iv = interval if interval is not None else (0.7 if cur_size > 1_048_576 else 0.4)
        if last_sig is not None and cur_sig == last_sig:
            if cur_size == 0:
                age_sec = time.time() - (cur_mtime_ns / 1_000_000_000.0)
                if age_sec < 3.0:
                    time.sleep(min(sleep_iv, max(0.2, 3.0 - age_sec)))
                    continue
            stable += 1
            if stable >= req_checks:
                try:
                    return path.exists() and path.is_file() and not path.is_symlink()
                except OSError:
                    return False
        else:
            stable = 0
            last_sig = cur_sig
        time.sleep(sleep_iv)
    return False


def watch_inbox(cfg: HarnessConfig | None = None, stop_event: threading.Event | None = None) -> None:
    from watchdog.events import FileSystemEventHandler
    from watchdog.observers import Observer

    c, db, parser, embedder = build_pipeline(cfg)
    ingest_pending_inbox(c)
    sync_watched_folders(c, locale=c.effective_locale())
    if c.auto_watch_archive:
        scan_archive_for_new_files(c, locale=c.effective_locale())

    plan = get_compute_plan(c)
    work_q: queue.Queue[tuple[Path, dict[str, Any] | None, Path | None, str]] = queue.Queue()
    state_lock = threading.RLock()
    pending_lock = threading.Lock()
    pending_paths: set[str] = set()
    dir_timers_lock = threading.Lock()
    dir_timers: dict[str, threading.Timer] = {}
    obsidian_lock = threading.Lock()
    obsidian_timer: threading.Timer | None = None
    ev_stop = stop_event or threading.Event()
    watched_rules_by_id: dict[str, tuple[dict[str, Any], Path]] = {}
    current_workers = max(1, int(plan.ingest_workers))
    executor = ThreadPoolExecutor(max_workers=current_workers, thread_name_prefix="pdh-watch-ingest")
    archive_handle: Any = None

    def _run_debounced_obsidian_export() -> None:
        with state_lock:
            cur_c = c
            cur_db = db
        if ev_stop.is_set() or not cur_c.auto_export_obsidian:
            return
        try:
            from .obsidian_export import export_obsidian_vault

            export_obsidian_vault(cur_c, cur_db, export_plain=False)
            if cur_c.encrypt_vault:
                seal_active_vault_session(cur_c)
        except Exception as exc:
            log_event(cur_c.logs_dir, "watch", "obsidian_export_error", {"error": str(exc)}, level="WARNING")

    def _schedule_obsidian_export() -> None:
        nonlocal obsidian_timer
        with state_lock:
            if not c.auto_export_obsidian or ev_stop.is_set():
                return
        with obsidian_lock:
            if obsidian_timer is not None:
                obsidian_timer.cancel()
            if ev_stop.is_set():
                return
            timer = threading.Timer(5.0, _run_debounced_obsidian_export)
            timer.daemon = True
            timer.start()
            obsidian_timer = timer

    def _find_watched_match(p: Path) -> tuple[dict[str, Any], Path] | None:
        try:
            rp = p.resolve()
        except Exception:
            return None
        with state_lock:
            for _, (rule, wroot) in list(watched_rules_by_id.items()):
                if rp.is_relative_to(wroot):
                    if rule.get("recursive", True) or rp.parent == wroot:
                        return rule, wroot
        return None

    def _is_archive_path(p: Path, cur_c: HarnessConfig) -> bool:
        try:
            rp = p.resolve()
            return rp.is_relative_to(cur_c.archive_dir.resolve())
        except OSError:
            return False

    def _process_path(
        p: Path,
        watched_rule: dict[str, Any] | None = None,
        watch_root: Path | None = None,
        kind: str = "inbox",
        *,
        stability_checked: bool = False,
    ) -> None:
        from .runtime import get_model_manager

        with state_lock:
            cur_c = c
            fallback_db = db
            fallback_parser = parser
            fallback_embedder = embedder

        mgr = get_model_manager()
        cur_db = fallback_db
        cur_parser = fallback_parser
        cur_embedder = fallback_embedder
        if type(fallback_db) is HarnessDB:
            try:
                cur_db = mgr.get_db(cur_c)
            except Exception as exc:
                log_event(cur_c.logs_dir, "watch", "db_refresh_error", {"error": str(exc)}, level="WARNING")
                return
        if type(fallback_parser) is DocumentParser:
            cur_parser = mgr.get_parser(cur_c)
        if type(fallback_embedder) is LocalEmbedder:
            cur_embedder = mgr.get_embedder(cur_c)

        if kind == "archive":
            if _is_active_archive_write(p):
                return
            try:
                rp = p.resolve()
            except OSError:
                return
            if _is_ignored_inbox_file(p, cur_c.archive_dir) or p.suffix.lower() not in SUPPORTED_EXTENSIONS:
                return
            if cur_db.is_archive_path_tracked(to_portable_relpath(rp, cur_c.root_dir)):
                return
            if not stability_checked and not _wait_until_file_stable(p):
                return
            if _is_active_archive_write(p) or cur_db.is_archive_path_tracked(to_portable_relpath(p, cur_c.root_dir)):
                return
            try:
                res = ingest_file(
                    p,
                    cur_c,
                    cur_db,
                    cur_parser,
                    cur_embedder,
                    move_from_inbox=True,
                    forced_topic=None,
                    defer_obsidian_export=True,
                )
                print(f"[watch:archive] {res.get('status')}: {_fmt_console_ref(p.name, cur_c)} -> {_fmt_console_meta(str(res.get('topic', '')), cur_c)}")
                if res.get("status") in {"ingested", "zip_unpacked"}:
                    _schedule_obsidian_export()
            except Exception as exc:
                print(f"[watch:archive:error] {_fmt_console_ref(p.name, cur_c)}: {type(exc).__name__}")
                log_event(cur_c.logs_dir, "watch", "archive_item_error", {"filename": p.name, "error": str(exc)}, level="WARNING")
            return

        if watched_rule is not None and watch_root is not None:
            if not stability_checked and not _wait_until_file_stable(p):
                return
            try:
                res = _ingest_watched_file(
                    p,
                    watched_rule,
                    watch_root,
                    cur_c,
                    cur_db,
                    cur_parser,
                    cur_embedder,
                    defer_obsidian=True,
                )
                if res is not None:
                    print(f"[watch:synced] {res.get('status')}: {_fmt_console_ref(p.name, cur_c)} -> {_fmt_console_meta(str(res.get('topic', '')), cur_c)}")
                    if res.get("status") in {"ingested", "zip_unpacked"}:
                        _schedule_obsidian_export()
            except Exception as exc:
                print(f"[watch:synced:error] {_fmt_console_ref(p.name, cur_c)}: {type(exc).__name__}")
                log_event(cur_c.logs_dir, "watch", "synced_item_error", {"filename": p.name, "error": str(exc)}, level="WARNING")
            return

        try:
            rp = p.resolve()
        except OSError:
            return
        inbox_root = next((r for r in cur_c.all_inbox_dirs if rp.is_relative_to(r.resolve())), None)
        if _is_ignored_inbox_file(p, inbox_root) or p.suffix.lower() not in SUPPORTED_EXTENSIONS:
            return
        if not stability_checked and not _wait_until_file_stable(p):
            return
        topic_hint, _ = _detect_inbox_hints(p, cur_c)
        try:
            res = ingest_file(
                p,
                cur_c,
                cur_db,
                cur_parser,
                cur_embedder,
                move_from_inbox=True,
                forced_topic=topic_hint,
                defer_obsidian_export=True,
            )
            print(f"[watch] {res.get('status')}: {_fmt_console_ref(p.name, cur_c)} -> {_fmt_console_meta(str(res.get('topic', '')), cur_c)}")
            if res.get("status") in {"ingested", "zip_unpacked"}:
                _schedule_obsidian_export()
        except Exception as exc:
            print(f"[watch:error] {_fmt_console_ref(p.name, cur_c)}: {type(exc).__name__}")
            log_event(cur_c.logs_dir, "watch", "item_error", {"filename": p.name, "error": str(exc)}, level="WARNING")
            with _INGEST_THREAD_LOCK:
                _quarantine_file(p, cur_c, cur_db, _safe_exc_summary(exc), move_from_inbox=True)

    def _run_item_guarded(
        p: Path,
        w_rule: dict[str, Any] | None,
        w_root: Path | None,
        kind: str = "inbox",
    ) -> None:
        try:
            with state_lock:
                cur_c = c
            if kind == "archive":
                if _is_active_archive_write(p) or _is_ignored_inbox_file(p, cur_c.archive_dir) or p.suffix.lower() not in SUPPORTED_EXTENSIONS:
                    return
            elif kind == "inbox":
                try:
                    rp = p.resolve()
                except OSError:
                    return
                inbox_root = next((r for r in cur_c.all_inbox_dirs if rp.is_relative_to(r.resolve())), None)
                if _is_ignored_inbox_file(p, inbox_root) or p.suffix.lower() not in SUPPORTED_EXTENSIONS:
                    return
            if not _wait_until_file_stable(p):
                return
            cur_plan = get_compute_plan(cur_c)
            is_heavy = p.suffix.lower() in VISUAL_OCR_EXTENSIONS
            guard = get_resource_guard()
            guard.wait_for_ram_headroom(cur_plan.min_free_ram_mb)
            with guard.dynamic_slot(cur_plan, is_heavy=is_heavy):
                _process_path(p, w_rule, w_root, kind=kind, stability_checked=True)
        except Exception as exc:
            with state_lock:
                cur_logs = c.logs_dir
            log_event(cur_logs, "watch", "worker_error", {"path": str(p), "error": str(exc)}, level="ERROR")
        finally:
            with pending_lock:
                pending_paths.discard(str(p))

    def _worker() -> None:
        while not ev_stop.is_set() or not work_q.empty():
            try:
                p, w_rule, w_root, kind = work_q.get(timeout=0.4)
            except queue.Empty:
                continue
            try:
                _run_item_guarded(p, w_rule, w_root, kind=kind)
            finally:
                work_q.task_done()

    worker_thread = threading.Thread(target=_worker, name="pdh-sequential-ingest-worker", daemon=True)
    worker_thread.start()

    class _Handler(FileSystemEventHandler):
        def _enqueue(self, p: Path) -> None:
            w_match = _find_watched_match(p)
            w_rule, w_root = w_match if w_match else (None, None)
            with state_lock:
                cur_c = c
                cur_workers = current_workers
                cur_exec = executor
            try:
                rp = p.resolve()
            except OSError:
                return
            kind = "inbox"
            if w_rule is not None:
                kind = "watched"
                root_ref = w_root
            elif cur_c.auto_watch_archive and _is_archive_path(rp, cur_c):
                if _is_active_archive_write(rp):
                    return
                kind = "archive"
                root_ref = cur_c.archive_dir
            else:
                root_ref = next((r for r in cur_c.all_inbox_dirs if rp.is_relative_to(r.resolve())), None)
                if root_ref is None:
                    return
            if _is_ignored_inbox_file(p, root_ref) or p.suffix.lower() not in SUPPORTED_EXTENSIONS:
                return
            key = str(p)
            with pending_lock:
                if key in pending_paths:
                    return
                pending_paths.add(key)
            if cur_workers > 1:
                try:
                    cur_exec.submit(_run_item_guarded, p, w_rule, w_root, kind)
                except RuntimeError:
                    with pending_lock:
                        pending_paths.discard(key)
                return
            work_q.put((p, w_rule, w_root, kind))

        def _schedule_dir_scan(self, dir_path: Path) -> None:
            if ev_stop.is_set():
                return
            if dir_path.name.startswith(".") or dir_path.name.lower() in _IGNORED_SERVICE_DIRS:
                return
            try:
                rp = dir_path.resolve()
            except OSError:
                return
            with state_lock:
                cur_c = c
                in_inbox = any(rp.is_relative_to(r.resolve()) for r in cur_c.all_inbox_dirs)
                in_archive = bool(cur_c.auto_watch_archive) and _is_archive_path(rp, cur_c)
                in_recursive_watched = any(
                    bool(rule.get("recursive", True)) and rp.is_relative_to(wroot)
                    for _, (rule, wroot) in list(watched_rules_by_id.items())
                )
            if not (in_inbox or in_archive or in_recursive_watched):
                return
            key = _norm_write_key(dir_path)

            def _scan_dir() -> None:
                with dir_timers_lock:
                    dir_timers.pop(key, None)
                if ev_stop.is_set() or not dir_path.is_dir():
                    return
                with state_lock:
                    cur_c = c
                for item in _walk_supported_files(dir_path, recursive=True, cfg=cur_c):
                    self._enqueue(item)

            with dir_timers_lock:
                old = dir_timers.pop(key, None)
                if old is not None:
                    old.cancel()
                t = threading.Timer(0.6, _scan_dir)
                t.daemon = True
                dir_timers[key] = t
                t.start()

        def on_created(self, event):
            p = Path(event.src_path)
            if event.is_directory:
                self._schedule_dir_scan(p)
                return
            self._enqueue(p)

        def on_moved(self, event):
            if not getattr(event, "dest_path", ""):
                return
            p = Path(event.dest_path)
            if event.is_directory:
                self._schedule_dir_scan(p)
                return
            self._enqueue(p)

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

    def _refresh_archive_observer() -> bool:
        nonlocal archive_handle
        with state_lock:
            want = bool(c.auto_watch_archive)
            arch_dir = c.archive_dir
            if want and archive_handle is None:
                arch_dir.mkdir(parents=True, exist_ok=True)
                try:
                    archive_handle = observer.schedule(_Handler(), str(arch_dir), recursive=True)
                    return True
                except Exception:
                    archive_handle = None
            elif not want and archive_handle is not None:
                try:
                    observer.unschedule(archive_handle)
                except Exception:
                    pass
                archive_handle = None
        return False

    def _refresh_watched_observers() -> bool:
        added_new = False
        with state_lock:
            cur_c = c
            loc = cur_c.effective_locale()
            desired: dict[str, tuple[dict[str, Any], Path]] = {}
            for rule in cur_c.watched_folders:
                if not rule.get("enabled", True):
                    continue
                wroot, err = validate_watched_folder_path(str(rule["path"]), cur_c, locale=loc)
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

    def _file_mtime_ns(p: Path | None) -> int:
        if p is None:
            return 0
        try:
            return int(p.stat().st_mtime_ns) if p.is_file() else 0
        except OSError:
            return 0

    _refresh_watched_observers()
    _refresh_archive_observer()
    observer.start()
    last_cfg_mtime_ns = _file_mtime_ns(c.config_path)
    last_cal_mtime_ns = _file_mtime_ns(_calibration_path(c))
    last_fallback_scan = time.monotonic()
    print(f"[watch] Monitoring inboxes (workers={current_workers}, archive_watch={c.auto_watch_archive}, dirs={len(watched_inbox)})")
    old_executors: list[ThreadPoolExecutor] = []
    try:
        interval = max(0.5, float(c.raw.get("server", {}).get("watch_interval_sec", 2)))
        fallback_sec = float(c.fallback_scan_interval_sec)
        while not ev_stop.wait(interval):
            try:
                cur_mtime_ns = _file_mtime_ns(c.config_path)
                cur_cal_mtime_ns = _file_mtime_ns(_calibration_path(c))
                if cur_mtime_ns != last_cfg_mtime_ns or cur_cal_mtime_ns != last_cal_mtime_ns:
                    cfg_changed = cur_mtime_ns != last_cfg_mtime_ns
                    last_cfg_mtime_ns = cur_mtime_ns
                    last_cal_mtime_ns = cur_cal_mtime_ns
                    from .runtime import get_model_manager

                    with state_lock:
                        new_c = HarnessConfig.load(c.config_path) if cfg_changed else c
                        if cfg_changed:
                            new_c.ensure_directories()
                        mgr = get_model_manager()
                        c = new_c
                        last_cal_mtime_ns = _file_mtime_ns(_calibration_path(c))
                        parser = mgr.get_parser(c)
                        embedder = mgr.get_embedder(c)
                        new_plan = get_compute_plan(c)
                        new_workers = max(1, int(new_plan.ingest_workers))
                        if new_workers != current_workers:
                            old_executors.append(executor)
                            executor = ThreadPoolExecutor(max_workers=new_workers, thread_name_prefix="pdh-watch-ingest")
                            current_workers = new_workers
                        interval = max(0.5, float(c.raw.get("server", {}).get("watch_interval_sec", 2)))
                        fallback_sec = float(c.fallback_scan_interval_sec)
                        added_w = _refresh_watched_observers() if cfg_changed else False
                        added_a = _refresh_archive_observer() if cfg_changed else False
                        cur_c_snap = c
                    if added_w:
                        sync_watched_folders(cur_c_snap, locale=cur_c_snap.effective_locale())
                    if added_a:
                        scan_archive_for_new_files(cur_c_snap, locale=cur_c_snap.effective_locale())
            except Exception as exc:
                log_event(c.logs_dir, "watch", "hot_reload_error", {"error": str(exc)}, level="WARNING")

            if time.monotonic() - last_fallback_scan >= fallback_sec:
                last_fallback_scan = time.monotonic()
                try:
                    with state_lock:
                        cur_c_snap = c
                    if count_pending_inbox_files(cur_c_snap) > 0:
                        ingest_pending_inbox(cur_c_snap)
                    if any(r.get("enabled", True) for r in cur_c_snap.watched_folders):
                        sync_watched_folders(cur_c_snap, locale=cur_c_snap.effective_locale())
                    if cur_c_snap.auto_watch_archive:
                        scan_archive_for_new_files(cur_c_snap, locale=cur_c_snap.effective_locale())
                except Exception as exc:
                    log_event(c.logs_dir, "watch", "fallback_scan_error", {"error": str(exc)}, level="WARNING")
    except KeyboardInterrupt:
        ev_stop.set()
    finally:
        with dir_timers_lock:
            for t in dir_timers.values():
                t.cancel()
            dir_timers.clear()
        with obsidian_lock:
            if obsidian_timer is not None:
                obsidian_timer.cancel()
        observer.stop()
        observer.join(timeout=5.0)
        worker_thread.join(timeout=15.0)
        executor.shutdown(wait=True)
        for old_ex in old_executors:
            old_ex.shutdown(wait=True)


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
