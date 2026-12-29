"""Configuration loader, folder path normalization, and portable path resolver."""

from __future__ import annotations

import copy
import ctypes
import os
import re
import shutil
import sys
import threading
import unicodedata
import uuid
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

from .i18n import normalize_locale, resolve_builtin_topic_alias, resolve_locale
from .i18n import t as i18n_t

try:
    import tomlkit  # type: ignore
except Exception:
    tomlkit = None  # type: ignore

import tomli_w

ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = ROOT_DIR / "config.toml"
DEFAULT_TEMPLATE_PATH = ROOT_DIR / "config.default.toml"

_WIN_RESERVED_NAMES = {
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}
_FORBIDDEN_FOLDER_SEGMENTS = {"_private", "_duplicates", "_archives", ".uploading", "__macosx", ".git", ".trash"}
_FORBIDDEN_WIN_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_CLOUD_SYNC_MARKERS = (
    ("Mobile Documents", "iCloud Drive"),
    ("CloudDocs", "iCloud Drive"),
    ("OneDrive", "OneDrive"),
    ("Dropbox", "Dropbox"),
    ("Google Drive", "Google Drive"),
    ("GoogleDrive", "Google Drive"),
    ("My Drive", "Google Drive"),
)


def _nfc(text: str) -> str:
    return unicodedata.normalize("NFC", str(text or ""))


def to_portable_relpath(path: Path, root_dir: Path) -> str:
    """Return a normalized NFC POSIX relative path string for portable SQLite storage across OSes."""
    try:
        rel = path.resolve().relative_to(root_dir.resolve()).as_posix()
    except Exception:
        try:
            rel = path.relative_to(root_dir).as_posix()
        except Exception:
            rel = str(path).replace("\\", "/")
    return _nfc(rel)


def resolve_path(rel_or_abs: str | Path, root: Path = ROOT_DIR) -> Path:
    """Resolve a portable POSIX or native path relative to the harness root unless already absolute."""
    if isinstance(rel_or_abs, Path):
        p = Path(_nfc(str(rel_or_abs)))
        return p if p.is_absolute() else (root / p).resolve()
    raw = _nfc(str(rel_or_abs or "").strip())
    if not raw:
        return root.resolve()
    # Convert Windows backslashes to POSIX separators unless it's a Windows drive path or UNC
    if "\\" in raw:
        raw = raw.replace("\\", "/")
    p = Path(raw)
    if p.is_absolute() or re.match(r"^[A-Za-z]:/", raw):
        return p
    return (root / p).resolve()


def sanitize_windows_filename(name: str, max_len: int = 120) -> str:
    """Sanitize a filename so it is safe on Windows NTFS, macOS APFS, and Linux ext4."""
    raw = _nfc(Path(str(name or "document")).name)
    stem_part = Path(raw).stem
    ext_part = Path(raw).suffix
    clean_stem = _FORBIDDEN_WIN_CHARS_RE.sub("_", stem_part).strip(" .")
    clean_stem = re.sub(r"\s+", " ", clean_stem).strip(" .")
    if not clean_stem or clean_stem.lower() in _WIN_RESERVED_NAMES:
        clean_stem = f"{clean_stem or 'file'}_item"
    clean_ext = _FORBIDDEN_WIN_CHARS_RE.sub("", ext_part).strip()
    if len(clean_stem) + len(clean_ext) > max_len:
        keep = max(8, max_len - len(clean_ext))
        clean_stem = clean_stem[:keep].rstrip(" ._") or "file"
    return f"{clean_stem}{clean_ext}"


def folder_fold_key(path_or_seg: str) -> str:
    """Compute case- and separator-insensitive canonical key for folder deduplication."""
    parts = [p for p in _nfc(path_or_seg).replace("\\", "/").split("/") if p.strip()]
    return "/".join(re.sub(r"[\s_\-]+", "", seg.casefold()) for seg in parts)


def normalize_folder_path(
    raw_path: str,
    *,
    default_topic: str = "Без_темы",
    max_depth: int = 4,
    max_segment_len: int = 40,
) -> tuple[str, list[str], str]:
    """Normalize a single or nested folder path ('Письма/Jobcenter') safely across OSes.

    Returns (normalized_posix_path, clean_segments, fold_key).
    """
    text = _nfc(str(raw_path or "")).replace("\\", "/")
    raw_parts = [p.strip() for p in text.split("/") if p.strip() and p.strip() not in {".", ".."}]
    clean_parts: list[str] = []
    for seg in raw_parts:
        s = _FORBIDDEN_WIN_CHARS_RE.sub("_", seg)
        s = re.sub(r"[\s]+", " ", s).strip(" .")
        s = re.sub(r"_+", "_", s).strip(" ._")
        if not s:
            continue
        low = s.lower()
        if low in _FORBIDDEN_FOLDER_SEGMENTS or s.startswith(".") or s.startswith("_"):
            if low == "_private":
                # Legacy _PRIVATE prefix is stripped cleanly under the new storage zone design
                continue
            s = s.lstrip("._") or "Folder"
        if s.lower() in _WIN_RESERVED_NAMES:
            s = f"{s}_dir"
        if len(s) > max_segment_len:
            s = s[:max_segment_len].rstrip(" ._") or "Folder"
        clean_parts.append(s)

    if max_depth > 0 and len(clean_parts) > max_depth:
        head = clean_parts[: max_depth - 1]
        tail = "_".join(clean_parts[max_depth - 1 :])[:max_segment_len].rstrip(" ._") or "Sub"
        clean_parts = [*head, tail]

    if not clean_parts:
        fallback = _nfc(default_topic or "Без_темы").strip() or "Без_темы"
        clean_parts = [fallback]

    norm = "/".join(clean_parts)
    return norm, clean_parts, folder_fold_key(norm)


def detect_cloud_sync_path(path: Path) -> str | None:
    """Detect whether path resides inside an OS cloud-sync folder (iCloud, OneDrive, Dropbox, GDrive)."""
    full = str(path.resolve())
    low = full.lower()
    for marker, label in _CLOUD_SYNC_MARKERS:
        if marker.lower() in low:
            return label
    return None


def _mark_no_index_dir(directory: Path) -> None:
    """Create Spotlight/OS exclusion marker (.metadata_never_index) and Windows attribute if applicable."""
    try:
        directory.mkdir(parents=True, exist_ok=True)
        marker = directory / ".metadata_never_index"
        if not marker.exists():
            marker.write_text("", encoding="utf-8")
        if os.name == "nt":
            # FILE_ATTRIBUTE_NOT_CONTENT_INDEXED = 0x2000
            try:
                attrs = ctypes.windll.kernel32.GetFileAttributesW(str(directory))
                if attrs != -1 and not (attrs & 0x2000):
                    ctypes.windll.kernel32.SetFileAttributesW(str(directory), attrs | 0x2000)
            except Exception:
                pass
    except Exception:
        pass


_SENSITIVE_DIR_PARTS = {".ssh", ".aws", ".gnupg", ".kube", ".docker", ".azure", "gcloud"}
_SENSITIVE_FILENAMES = {
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "mcp_config.json",
    "credentials.json",
    "secrets.json",
    "claude_desktop_config.json",
    "config.toml.user_bak",
    ".config.toml.lock",
}
_SENSITIVE_HOME_REL_SUFFIXES = (
    ".claude.json",
    ".cursor/mcp.json",
    ".codex/config.toml",
    ".config/gcloud",
    ".config/gh",
    "library/mail",
    "library/messages",
    "library/cookies",
    "library/keychains",
)
_SENSITIVE_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".kdbx"}
_SENSITIVE_PREFIXES = (
    "/etc",
    "/private/etc",
    "/var/db",
    "/system",
    "/proc",
    "/sys",
    "/root",
    "c:\\windows",
    "c:\\windows\\system32",
    "c:\\programdata",
)


def _normalize_check_path_str(raw: str) -> str:
    s = str(raw or "").replace("\\", "/").lower()
    while True:
        if s.startswith("//?/unc/"):
            s = "//" + s[8:]
        elif s.startswith(("//?/", "/??/", "//./")):
            s = s[4:]
        else:
            break
    return s


def check_sensitive_system_path(path: Path, cfg: Any = None, *, for_watched_dir: bool = False) -> str | None:
    """Block sensitive system/credential paths, symlinks, and internal DocVault directories."""
    raw_in_norm = _normalize_check_path_str(str(path))
    expanded = path.expanduser()
    try:
        if expanded.is_symlink():
            return "Symlink paths are blocked by security policy"
        cur = Path(expanded.anchor) if expanded.is_absolute() else Path(".")
        start_idx = 1 if expanded.is_absolute() and expanded.parts else 0
        for part in expanded.parts[start_idx:]:
            cur = cur / part
            # On macOS, /tmp -> private/tmp and /var -> private/var are OS root symlinks along normal temp paths
            if sys.platform == "darwin" and cur != expanded and str(cur) in {"/tmp", "/var"}:
                continue
            if cur.is_symlink():
                return "Symlink paths are blocked by security policy"
    except OSError:
        pass
    try:
        resolved = expanded.resolve()
    except Exception:
        resolved = expanded

    if cfg is not None:
        internal_data = (cfg.root_dir / "data").resolve()
        if resolved.is_relative_to(internal_data):
            return "Blocked direct access to internal DocVault data/ directory"
        cfg_root = cfg.root_dir.resolve()
        if not for_watched_dir and resolved in {
            (cfg_root / "config.toml").resolve(),
            (cfg_root / "config.toml.user_bak").resolve(),
            (cfg_root / ".config.toml.lock").resolve(),
            cfg.config_path.resolve(),
        }:
            return "Blocked direct access to DocVault config.toml"
        if for_watched_dir:
            if resolved == cfg_root or cfg_root.is_relative_to(resolved):
                return "Cannot watch DocVault root directory or its ancestor"
            for ex in getattr(cfg, "all_inbox_dirs", []):
                if resolved == ex.resolve():
                    return "Inbox directory is already monitored automatically"

    raw_lower = _normalize_check_path_str(str(expanded))
    res_lower = _normalize_check_path_str(str(resolved))
    candidates = (raw_in_norm, raw_lower, res_lower)
    parts_lower = {p.lower() for p in (*expanded.parts, *resolved.parts)}
    for cand in candidates:
        parts_lower.update(seg for seg in cand.split("/") if seg)
    hit_dir = parts_lower & _SENSITIVE_DIR_PARTS
    if hit_dir:
        return f"Blocked sensitive directory ({sorted(hit_dir)[0]})"
    for pfx in _SENSITIVE_PREFIXES:
        norm_pfx = pfx.replace("\\", "/")
        if any(c == norm_pfx or c.startswith(norm_pfx + "/") for c in candidates):
            return f"Blocked system path ({pfx})"
    try:
        home_res = Path.home().resolve()
    except Exception:
        home_res = None
    for rel_suf in _SENSITIVE_HOME_REL_SUFFIXES:
        needle = "/" + rel_suf
        if home_res is not None:
            rel_target = (home_res / rel_suf).resolve()
            if resolved == rel_target or resolved.is_relative_to(rel_target):
                return f"Blocked sensitive/credential path ({rel_suf})"
        if any(c.endswith(needle) or (needle + "/") in c for c in candidates):
            return f"Blocked sensitive/credential path ({rel_suf})"
    if not for_watched_dir:
        fname = resolved.name.lower()
        if fname == ".env" or fname.startswith(".env.") or fname in _SENSITIVE_FILENAMES or resolved.suffix.lower() in _SENSITIVE_SUFFIXES:
            return f"Blocked sensitive/credential file ({resolved.name})"
    if any("/keychain" in c for c in candidates):
        return "Blocked system keychain path"
    return None


def _deep_merge_defaults(target: dict[str, Any], defaults: dict[str, Any]) -> bool:
    """Recursively fill missing keys from defaults into target without overwriting existing values."""
    changed = False
    for k, v in defaults.items():
        if k not in target:
            target[k] = copy.deepcopy(v)
            changed = True
        elif isinstance(target[k], dict) and isinstance(v, dict):
            if _deep_merge_defaults(target[k], v):
                changed = True
    return changed


def _sync_toml_doc(doc: Any, data: dict[str, Any]) -> None:
    """Recursively update a tomlkit document in-place from a plain dict while keeping comments."""
    for k, v in data.items():
        if isinstance(v, dict):
            if k not in doc or not isinstance(doc[k], dict):
                doc[k] = tomlkit.table()
            _sync_toml_doc(doc[k], v)
        else:
            doc[k] = v
    for k in list(doc.keys()):
        if k not in data:
            del doc[k]


_CONFIG_CACHE_LOCK = threading.RLock()
_CONFIG_CACHE: dict[tuple[str, int, int], "HarnessConfig"] = {}


def invalidate_config_cache(config_path: Path | None = None) -> None:
    """Clear cached HarnessConfig entries (all paths or a specific config path)."""
    with _CONFIG_CACHE_LOCK:
        if config_path is None:
            _CONFIG_CACHE.clear()
            return
        target = str(config_path.resolve())
        for key in [k for k in _CONFIG_CACHE if k[0] == target]:
            _CONFIG_CACHE.pop(key, None)


@lru_cache(maxsize=1024)
def _compile_sorting_rule(pattern: str) -> re.Pattern[str] | None:
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error:
        return None


@dataclass
class HarnessConfig:
    """Runtime configuration backed by config.toml + config.default.toml."""

    raw: dict[str, Any]
    config_path: Path = DEFAULT_CONFIG_PATH
    root_dir: Path = ROOT_DIR

    @classmethod
    def load_cached(cls, config_path: Path | None = None) -> "HarnessConfig":
        """Load configuration with thread-safe mtime_ns/size caching."""
        cfg_path = (config_path or DEFAULT_CONFIG_PATH).resolve()
        try:
            st = cfg_path.stat()
            cache_key = (str(cfg_path), int(st.st_mtime_ns), int(st.st_size))
            with _CONFIG_CACHE_LOCK:
                cached = _CONFIG_CACHE.get(cache_key)
                if cached is not None:
                    return cls(raw=copy.deepcopy(cached.raw), config_path=cached.config_path, root_dir=cached.root_dir)
        except OSError:
            cache_key = None

        inst = cls.load(cfg_path)
        try:
            st = cfg_path.stat()
            cache_key = (str(cfg_path), int(st.st_mtime_ns), int(st.st_size))
            with _CONFIG_CACHE_LOCK:
                if len(_CONFIG_CACHE) >= 32:
                    _CONFIG_CACHE.clear()
                _CONFIG_CACHE[cache_key] = cls(raw=copy.deepcopy(inst.raw), config_path=inst.config_path, root_dir=inst.root_dir)
        except OSError:
            pass
        return inst

    @classmethod
    def load(cls, path: Path | None = None) -> "HarnessConfig":
        cfg_path = (path or DEFAULT_CONFIG_PATH).resolve()
        root_dir = cfg_path.parent
        tpl_path = root_dir / "config.default.toml"
        if not tpl_path.is_file() and DEFAULT_TEMPLATE_PATH.is_file():
            tpl_path = DEFAULT_TEMPLATE_PATH

        defaults: dict[str, Any] = {}
        if tpl_path.is_file():
            with tpl_path.open("rb") as tfh:
                defaults = tomllib.load(tfh)

        if not cfg_path.is_file():
            if tpl_path.is_file():
                cfg_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(tpl_path, cfg_path)
            else:
                raise FileNotFoundError(f"Config not found: {cfg_path}")

        with cfg_path.open("rb") as fh:
            raw = tomllib.load(fh)

        if defaults:
            perf_had_profile = isinstance(raw.get("performance"), dict) and "profile" in raw.get("performance", {})
            cur_ver = int(raw.get("config_version") or 0)
            _deep_merge_defaults(raw, defaults)
            def_ver = int(defaults.get("config_version") or 0)
            if cur_ver < 6 and not perf_had_profile:
                perf_tbl = raw.setdefault("performance", {})
                if isinstance(perf_tbl, dict) and perf_tbl.get("ingest_sequential") is True:
                    perf_tbl["ingest_sequential"] = False
            if def_ver > cur_ver:
                raw["config_version"] = def_ver
            # Clean deprecated local_only security keys if migrating from v1/v2
            sec = raw.get("security")
            if isinstance(sec, dict):
                for legacy_key in (
                    "enforce_local_only_in_mcp",
                    "allow_offline_mcp_override",
                    "export_local_only_to_obsidian",
                ):
                    sec.pop(legacy_key, None)

        sec = raw.setdefault("security", {})
        if not str(sec.get("vault_id") or "").strip():
            vid_file = resolve_path(raw.get("paths", {}).get("db_path", "data/db/harness.db"), root_dir).parent / ".vault_id"
            vid = ""
            if vid_file.is_file():
                vid = vid_file.read_text(encoding="utf-8", errors="ignore").strip()
            if not vid:
                vid = uuid.uuid4().hex[:16]
                try:
                    vid_file.parent.mkdir(parents=True, exist_ok=True)
                    vid_file.write_text(vid, encoding="utf-8")
                except Exception:
                    pass
            sec["vault_id"] = vid

        return cls(raw=raw, config_path=cfg_path, root_dir=root_dir)

    def save(self) -> None:
        from .crypto_vault import vault_file_lock

        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.config_path.with_name(f".{self.config_path.name}.lock")
        tmp_path = self.config_path.with_name(
            f"{self.config_path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
        )
        with vault_file_lock(lock_path, timeout=30.0):
            try:
                if tomlkit is not None and self.config_path.is_file():
                    try:
                        doc = tomlkit.parse(self.config_path.read_text(encoding="utf-8"))
                        _sync_toml_doc(doc, self.raw)
                        tmp_path.write_text(tomlkit.dumps(doc), encoding="utf-8")
                        os.replace(tmp_path, self.config_path)
                        invalidate_config_cache(self.config_path)
                        return
                    except Exception:
                        tmp_path.unlink(missing_ok=True)
                with tmp_path.open("wb") as fh:
                    tomli_w.dump(self.raw, fh)
                os.replace(tmp_path, self.config_path)
                invalidate_config_cache(self.config_path)
            finally:
                tmp_path.unlink(missing_ok=True)

    def path(self, key: str) -> Path:
        return resolve_path(self.raw["paths"][key], self.root_dir)

    @property
    def inbox_dir(self) -> Path:
        return self.path("inbox_dir")

    @property
    def archive_dir(self) -> Path:
        return self.path("archive_dir")

    @property
    def originals_dir(self) -> Path:
        return resolve_path(self.raw.get("paths", {}).get("originals_dir", "data/originals"), self.root_dir)

    @property
    def parsed_dir(self) -> Path:
        return self.path("parsed_dir")

    @property
    def db_path(self) -> Path:
        return self.path("db_path")

    @property
    def ocria_cache_dir(self) -> Path:
        return self.path("ocria_cache_dir")

    @property
    def embedder_cache_dir(self) -> Path:
        return self.path("embedder_cache_dir")

    @property
    def reranker_cache_dir(self) -> Path:
        return resolve_path(self.raw.get("paths", {}).get("reranker_cache_dir", "models/reranker"), self.root_dir)

    @property
    def mcp_configs_dir(self) -> Path:
        return self.path("mcp_configs_dir")

    @property
    def quarantine_dir(self) -> Path:
        return resolve_path(self.raw.get("paths", {}).get("quarantine_dir", "data/quarantine"), self.root_dir)

    @property
    def backups_dir(self) -> Path:
        return resolve_path(self.raw.get("paths", {}).get("backups_dir", "data/backups"), self.root_dir)

    @property
    def logs_dir(self) -> Path:
        return resolve_path(self.raw.get("paths", {}).get("logs_dir", "data/logs"), self.root_dir)

    @property
    def extra_inbox_dirs(self) -> list[Path]:
        items = self.raw.get("paths", {}).get("extra_inbox_dirs", ["INBOX_DROP_HERE"])
        out: list[Path] = []
        for item in items:
            s = str(item or "").strip()
            if s:
                out.append(resolve_path(s, self.root_dir))
        return out

    @property
    def all_inbox_dirs(self) -> list[Path]:
        seen: set[Path] = set()
        out: list[Path] = []
        for p in [self.inbox_dir, *self.extra_inbox_dirs]:
            rp = p.resolve()
            if rp not in seen:
                seen.add(rp)
                out.append(p)
        return out

    @property
    def obsidian_export_dir(self) -> Path:
        return resolve_path(self.raw.get("paths", {}).get("obsidian_export_dir", "data/obsidian_vault"), self.root_dir)

    @property
    def auto_sort_by_keywords(self) -> bool:
        return bool(self.raw.get("sorting", {}).get("auto_sort_by_keywords", True))

    @property
    def create_topic_subfolders_in_drop(self) -> bool:
        return bool(self.raw.get("sorting", {}).get("create_topic_subfolders_in_drop", True))

    @property
    def auto_create_drop_subfolders_depth(self) -> int:
        return max(0, int(self.raw.get("sorting", {}).get("auto_create_drop_subfolders_depth", 1)))

    @property
    def keep_original_copy(self) -> bool:
        return bool(self.raw.get("sorting", {}).get("keep_original_copy", True))

    @property
    def canonical_rename(self) -> bool:
        return bool(self.raw.get("sorting", {}).get("canonical_rename", True))

    @property
    def filename_topic_mode(self) -> str:
        mode = str(self.raw.get("sorting", {}).get("filename_topic_mode", "leaf")).strip().lower()
        return mode if mode in {"leaf", "top", "full"} else "leaf"

    @property
    def max_archive_rel_path_len(self) -> int:
        return max(90, int(self.raw.get("sorting", {}).get("max_archive_rel_path_len", 180)))

    @property
    def auto_export_obsidian(self) -> bool:
        return bool(self.raw.get("sorting", {}).get("auto_export_obsidian", True))

    @property
    def semantic_link_threshold(self) -> float:
        return float(self.raw.get("sorting", {}).get("semantic_link_threshold", 0.93))

    @property
    def semantic_link_top_k(self) -> int:
        return int(self.raw.get("sorting", {}).get("semantic_link_top_k", 3))

    @property
    def max_folder_depth(self) -> int:
        return max(1, min(8, int(self.raw.get("sorting", {}).get("max_folder_depth", 4))))

    @property
    def max_top_level_topics(self) -> int:
        return max(5, int(self.raw.get("sorting", {}).get("max_top_level_topics", 25)))

    @property
    def allow_agent_create_subfolders(self) -> bool:
        return bool(self.raw.get("sorting", {}).get("allow_agent_create_subfolders", True))

    @property
    def sorting_rules(self) -> dict[str, list[str]]:
        raw_rules = self.raw.get("sorting", {}).get("rules", {})
        if not isinstance(raw_rules, dict):
            return {}
        return {str(k): [str(p) for p in v if str(p).strip()] for k, v in raw_rules.items() if isinstance(v, list)}

    def classify_topic_by_rules(self, filename: str, text: str) -> str | None:
        """Score filename and text preview against keyword/regex sorting rules and pick the strongest match."""
        fn_lower = _nfc(filename).lower()
        body_lower = _nfc(text[:6000]).lower()
        allowed = set(self.topic_categories)
        best_topic: str | None = None
        best_score = 0
        for topic, patterns in self.sorting_rules.items():
            top_root = topic.split("/")[0]
            if topic not in allowed and top_root not in allowed:
                continue
            score = 0
            for pat in patterns:
                comp = _compile_sorting_rule(pat)
                if comp is None:
                    continue
                if comp.search(fn_lower):
                    score += 2
                if comp.search(body_lower):
                    score += 1
            if score > 0:
                depth_bonus = max(0, topic.count("/"))
                score += depth_bonus
            if score > best_score:
                best_score = score
                best_topic = topic
        return best_topic

    @property
    def ocr_backend(self) -> str:
        return str(self.raw.get("ocr", {}).get("backend", "ocria-nano"))

    @property
    def ocr_extract_tables(self) -> bool:
        return bool(self.raw.get("ocr", {}).get("extract_tables", True))

    @property
    def ocr_extract_entities(self) -> bool:
        return bool(self.raw.get("ocr", {}).get("extract_entities", True))

    @property
    def apple_vision_enabled(self) -> bool:
        return bool(self.raw.get("ocr", {}).get("apple_vision_enabled", False))

    @property
    def windows_ocr_enabled(self) -> bool:
        return bool(self.raw.get("ocr", {}).get("windows_ocr_enabled", False))

    @property
    def preserve_better_native_text(self) -> bool:
        return bool(self.raw.get("ocr", {}).get("preserve_better_native_text", True))

    @property
    def detect_repetition_loops(self) -> bool:
        return bool(self.raw.get("ocr", {}).get("detect_repetition_loops", True))

    @property
    def write_searchable_pdf_on_ocr(self) -> bool:
        return bool(self.raw.get("ocr", {}).get("write_searchable_pdf_on_ocr", False))

    @property
    def extract_pdf_exhibits(self) -> bool:
        return bool(self.raw.get("ocr", {}).get("extract_pdf_exhibits", True))

    @property
    def max_pages(self) -> int:
        return int(self.raw.get("ocr", {}).get("max_pages", 100))

    @property
    def enable_vlm_page_screenshots(self) -> bool:
        return bool(self.raw.get("ocr", {}).get("enable_vlm_page_screenshots", True))

    @property
    def min_chars_per_page(self) -> int:
        return int(self.raw.get("ocr", {}).get("min_chars_per_page", 30))

    @property
    def restrict_ingest_sensitive_paths(self) -> bool:
        return bool(self.raw.get("security", {}).get("restrict_ingest_sensitive_paths", True))

    def set_security_option(self, key: str, value: Any) -> None:
        self.raw.setdefault("security", {})[key] = value
        self.save()

    @property
    def encrypt_vault(self) -> bool:
        return bool(self.raw.get("security", {}).get("encrypt_vault", True))

    @property
    def master_key_env(self) -> str:
        return str(self.raw.get("security", {}).get("master_key_env", "HARNESS_MASTER_KEY"))

    @property
    def use_system_keyring(self) -> bool:
        return bool(self.raw.get("security", {}).get("use_system_keyring", True))

    @property
    def vault_id(self) -> str:
        return str(self.raw.get("security", {}).get("vault_id", "") or "").strip()

    def resolve_master_key(self) -> str:
        from .crypto_vault import resolve_master_key_with_source

        key, _ = resolve_master_key_with_source(self)
        return key

    @property
    def reranker_enabled(self) -> bool:
        return bool(self.raw.get("reranker", {}).get("enabled", True))

    @property
    def reranker_backend(self) -> str:
        return str(self.raw.get("reranker", {}).get("backend", "fastembed"))

    @property
    def reranker_model_name(self) -> str:
        return str(self.raw.get("reranker", {}).get("model_name", "BAAI/bge-reranker-v2-m3-int8"))

    @property
    def reranker_llama_url(self) -> str:
        return str(self.raw.get("reranker", {}).get("llama_rerank_url", "http://127.0.0.1:8080/v1/rerank"))

    @property
    def reranker_candidate_pool(self) -> int:
        return int(self.raw.get("reranker", {}).get("candidate_pool", 25))

    @property
    def ner_enabled(self) -> bool:
        return bool(self.raw.get("ner", {}).get("enabled", False))

    @property
    def ner_model_name(self) -> str:
        return str(self.raw.get("ner", {}).get("model_name", "fastino/gliner2.5-multi-v1"))

    @property
    def ner_threshold(self) -> float:
        return float(self.raw.get("ner", {}).get("threshold", 0.4))

    @property
    def ner_labels(self) -> list[str]:
        raw = self.raw.get("ner", {}).get("labels", ["organization", "person", "deadline", "doctor", "clinic", "project", "address"])
        return [str(x) for x in raw]

    @property
    def model_idle_ttl_sec(self) -> float:
        return float(self.raw.get("performance", {}).get("model_idle_ttl_sec", 180))

    @property
    def performance_profile(self) -> str:
        val = str(self.raw.get("performance", {}).get("profile", "auto") or "auto").strip().lower()
        return val if val in {"auto", "max", "balanced", "eco"} else "auto"

    @property
    def performance_device(self) -> str:
        val = str(self.raw.get("performance", {}).get("device", "auto") or "auto").strip().lower()
        return val if val in {"auto", "cpu", "gpu"} else "auto"

    @property
    def ingest_sequential(self) -> bool:
        return bool(self.raw.get("performance", {}).get("ingest_sequential", False))

    @property
    def max_workers(self) -> int:
        return max(0, int(self.raw.get("performance", {}).get("max_workers", 0) or 0))

    @property
    def ocr_workers(self) -> int:
        return max(0, int(self.raw.get("performance", {}).get("ocr_workers", 0) or 0))

    @property
    def ocr_pool_size(self) -> int:
        return int(self.raw.get("performance", {}).get("ocr_pool_size", 0) or 0)

    @property
    def onnx_threads(self) -> int:
        return max(0, int(self.raw.get("performance", {}).get("onnx_threads", 0) or 0))

    @property
    def embed_batch_size(self) -> int:
        return max(0, int(self.raw.get("performance", {}).get("embed_batch_size", 0) or 0))

    @property
    def rerank_batch_size(self) -> int:
        return max(0, int(self.raw.get("performance", {}).get("rerank_batch_size", 0) or 0))

    @property
    def vram_limit_ratio(self) -> float:
        return float(self.raw.get("performance", {}).get("vram_limit_ratio", 0.0) or 0.0)

    @property
    def min_free_ram_mb(self) -> int:
        return max(128, int(self.raw.get("performance", {}).get("min_free_ram_mb", 1536) or 1536))

    @property
    def large_file_mb(self) -> int:
        return max(5, int(self.raw.get("performance", {}).get("large_file_mb", 25) or 25))

    @property
    def parse_timeout_sec(self) -> int:
        return max(15, int(self.raw.get("performance", {}).get("parse_timeout_sec", 180) or 180))

    @property
    def gpu_oom_fallback(self) -> bool:
        return bool(self.raw.get("performance", {}).get("gpu_oom_fallback", True))

    def set_performance_settings(
        self,
        *,
        profile: str | None = None,
        device: str | None = None,
        ingest_sequential: bool | None = None,
        max_workers: int | None = None,
        parse_timeout_sec: int | None = None,
        min_free_ram_mb: int | None = None,
        gpu_oom_fallback: bool | None = None,
    ) -> dict[str, Any]:
        perf_tbl = self.raw.setdefault("performance", {})
        if profile is not None:
            p = str(profile).strip().lower()
            if p not in {"auto", "max", "balanced", "eco"}:
                raise ValueError(f"Invalid performance profile: {profile!r}")
            perf_tbl["profile"] = p
        if device is not None:
            d = str(device).strip().lower()
            if d not in {"auto", "cpu", "gpu"}:
                raise ValueError(f"Invalid performance device: {device!r}")
            perf_tbl["device"] = d
        if ingest_sequential is not None:
            perf_tbl["ingest_sequential"] = bool(ingest_sequential)
        if max_workers is not None:
            perf_tbl["max_workers"] = max(0, min(32, int(max_workers)))
        if parse_timeout_sec is not None:
            perf_tbl["parse_timeout_sec"] = max(15, min(3600, int(parse_timeout_sec)))
        if min_free_ram_mb is not None:
            perf_tbl["min_free_ram_mb"] = max(128, min(65536, int(min_free_ram_mb)))
        if gpu_oom_fallback is not None:
            perf_tbl["gpu_oom_fallback"] = bool(gpu_oom_fallback)
        self.save()
        return {
            "profile": self.performance_profile,
            "device": self.performance_device,
            "ingest_sequential": self.ingest_sequential,
            "max_workers": self.max_workers,
            "parse_timeout_sec": self.parse_timeout_sec,
            "min_free_ram_mb": self.min_free_ram_mb,
            "gpu_oom_fallback": self.gpu_oom_fallback,
        }

    @property
    def chunk_max_chars(self) -> int:
        return int(self.raw.get("performance", {}).get("chunk_max_chars", 1400))

    @property
    def chunk_overlap_chars(self) -> int:
        return int(self.raw.get("performance", {}).get("chunk_overlap_chars", 200))

    @property
    def backup_keep_count(self) -> int:
        return int(self.raw.get("server", {}).get("backup_keep_count", 3))

    @property
    def web_host(self) -> str:
        return str(self.raw.get("server", {}).get("web_host", "127.0.0.1"))

    @property
    def web_port(self) -> int:
        return int(self.raw.get("server", {}).get("web_port", 8765))

    @property
    def github_repo(self) -> str:
        raw_val = self.raw.get("server", {}).get("github_repo", "01sinigma/DocVault")
        return str("" if raw_val is None else raw_val).strip()

    @property
    def mcp_http_enabled(self) -> bool:
        return bool(self.raw.get("mcp", {}).get("http_enabled", True))

    @property
    def mcp_http_path(self) -> str:
        raw_path = str(self.raw.get("mcp", {}).get("http_path", "/mcp") or "/mcp").strip()
        return raw_path if raw_path.startswith("/") else f"/{raw_path}"

    @property
    def mcp_http_require_token(self) -> bool:
        return bool(self.raw.get("mcp", {}).get("http_require_token", False))

    @property
    def mcp_http_token_env(self) -> str:
        return str(self.raw.get("mcp", {}).get("http_token_env", "DOCVAULT_MCP_HTTP_TOKEN") or "DOCVAULT_MCP_HTTP_TOKEN").strip()

    @property
    def mcp_strict_taxonomy(self) -> bool:
        return bool(self.raw.get("mcp", {}).get("strict_taxonomy", True))

    @property
    def trash_enabled(self) -> bool:
        return bool(self.raw.get("trash", {}).get("enabled", True))

    @property
    def trash_retention_days(self) -> int:
        try:
            return max(1, int(self.raw.get("trash", {}).get("retention_days", 30)))
        except Exception:
            return 30

    @property
    def imap_enabled(self) -> bool:
        return bool(self.raw.get("imap", {}).get("enabled", False))

    @property
    def imap_accounts(self) -> list[dict[str, Any]]:
        raw_accts = self.raw.get("imap", {}).get("accounts", [])
        if not isinstance(raw_accts, list):
            return []
        return [dict(item) for item in raw_accts if isinstance(item, dict)]

    @property
    def mobile_qr_upload_ttl_sec(self) -> int:
        try:
            return max(60, min(86400, int(self.raw.get("mobile", {}).get("qr_upload_ttl_sec", 600))))
        except Exception:
            return 600

    @property
    def modules_flags(self) -> dict[str, bool]:
        tbl = self.raw.get("modules", {})
        if not isinstance(tbl, dict):
            tbl = {}
        defaults = {
            "smart_titles": True,
            "orphan_triage": True,
            "semantic_graph": True,
            "audio_local": True,
            "github_update_modal": True,
        }
        return {k: bool(tbl.get(k, default_val)) for k, default_val in defaults.items()}

    def is_module_enabled(self, module_id: str) -> bool:
        return bool(self.modules_flags.get(str(module_id or "").strip(), True))

    @property
    def audio_backend(self) -> str:
        return str(self.raw.get("audio", {}).get("backend", "auto") or "auto").strip().lower()

    @property
    def audio_model_size(self) -> str:
        return str(self.raw.get("audio", {}).get("model_size", "small") or "small").strip().lower()

    @property
    def audio_language(self) -> str:
        return str(self.raw.get("audio", {}).get("language", "auto") or "auto").strip().lower()

    @property
    def audio_compute_type(self) -> str:
        return str(self.raw.get("audio", {}).get("compute_type", "int8") or "int8").strip().lower()

    @property
    def audio_max_duration_sec(self) -> int:
        try:
            return max(30, min(86400, int(self.raw.get("audio", {}).get("max_duration_sec", 7200) or 7200)))
        except Exception:
            return 7200

    @property
    def audio_cache_dir(self) -> Path:
        raw_p = str(self.raw.get("audio", {}).get("cache_dir", "models/whisper") or "models/whisper").strip()
        return resolve_path(raw_p, self.root_dir)

    def set_module_settings(
        self,
        *,
        modules: dict[str, bool] | None = None,
        audio: dict[str, Any] | None = None,
        ner_enabled: bool | None = None,
    ) -> dict[str, Any]:
        allowed_modules = {"smart_titles", "orphan_triage", "semantic_graph", "audio_local", "github_update_modal"}
        if modules is not None:
            m_tbl = self.raw.setdefault("modules", {})
            for k, v in modules.items():
                if k not in allowed_modules:
                    raise ValueError(f"Unknown module id: {k!r}")
                m_tbl[k] = bool(v)
        if audio is not None:
            a_tbl = self.raw.setdefault("audio", {})
            if "backend" in audio:
                b = str(audio["backend"] or "auto").strip().lower()
                if b not in {"auto", "faster_whisper", "mlx_whisper", "metadata_only"}:
                    raise ValueError(f"Invalid audio backend: {b!r}")
                a_tbl["backend"] = b
            if "model_size" in audio:
                ms = str(audio["model_size"] or "small").strip().lower()
                if ms not in {"tiny", "base", "small", "medium", "large-v3", "turbo"}:
                    raise ValueError(f"Invalid audio model_size: {ms!r}")
                a_tbl["model_size"] = ms
            if "language" in audio:
                a_tbl["language"] = str(audio["language"] or "auto").strip().lower()[:12]
            if "max_duration_sec" in audio:
                a_tbl["max_duration_sec"] = max(30, min(86400, int(audio["max_duration_sec"])))
        if ner_enabled is not None:
            self.raw.setdefault("ner", {})["enabled"] = bool(ner_enabled)
        self.save()
        return {"modules": self.modules_flags, "ner_enabled": bool(self.raw.get("ner", {}).get("enabled", False))}

    @property
    def logging_strict_privacy_redaction(self) -> bool:
        return bool(self.raw.get("logging", {}).get("strict_privacy_redaction", True))

    @property
    def embedding_model_name(self) -> str:
        return str(self.raw.get("embeddings", {}).get("model_name", "intfloat/multilingual-e5-small"))

    @property
    def embedding_dimensions(self) -> int:
        return int(self.raw.get("embeddings", {}).get("dimensions", 384))

    @property
    def embed_signature(self) -> str:
        return f"{self.embedding_model_name}:{self.embedding_dimensions}"

    @property
    def updates_auto_check(self) -> bool:
        return bool(self.raw.get("updates", {}).get("auto_check", True))

    @property
    def updates_check_interval_hours(self) -> int:
        try:
            return max(1, min(168, int(self.raw.get("updates", {}).get("check_interval_hours", 24))))
        except Exception:
            return 24

    @property
    def updates_auto_apply_lightweight(self) -> bool:
        return bool(self.raw.get("updates", {}).get("auto_apply_lightweight_upgrades", False))

    @property
    def preserve_structure_on_reparse(self) -> bool:
        return bool(self.raw.get("updates", {}).get("preserve_structure_on_reparse", True))

    def set_update_settings(
        self,
        *,
        auto_check: bool | None = None,
        check_interval_hours: int | None = None,
        auto_apply_lightweight_upgrades: bool | None = None,
        preserve_structure_on_reparse: bool | None = None,
    ) -> None:
        upd_tbl = self.raw.setdefault("updates", {})
        if auto_check is not None:
            upd_tbl["auto_check"] = bool(auto_check)
        if check_interval_hours is not None:
            upd_tbl["check_interval_hours"] = max(1, min(168, int(check_interval_hours)))
        if auto_apply_lightweight_upgrades is not None:
            upd_tbl["auto_apply_lightweight_upgrades"] = bool(auto_apply_lightweight_upgrades)
        if preserve_structure_on_reparse is not None:
            upd_tbl["preserve_structure_on_reparse"] = bool(preserve_structure_on_reparse)
        self.save()

    @property
    def ui_language(self) -> str:
        raw_lang = str(self.raw.get("ui", {}).get("language", "auto") or "auto").strip()
        if raw_lang.lower() == "auto":
            return "auto"
        return normalize_locale(raw_lang) or "auto"

    @property
    def auto_open_ui(self) -> bool:
        return bool(self.raw.get("ui", {}).get("auto_open_ui", True))

    @property
    def auto_open_ui_cooldown_sec(self) -> int:
        try:
            return max(0, min(86400, int(self.raw.get("ui", {}).get("auto_open_ui_cooldown_sec", 1800))))
        except Exception:
            return 1800

    def effective_locale(self, preferred: str | None = None, accept_language: str | None = None) -> str:
        return resolve_locale(preferred=preferred, accept_language=accept_language, cfg=self)

    def set_ui_language(self, language: str) -> str:
        clean = str(language or "auto").strip().lower()
        target = "auto" if clean == "auto" else (normalize_locale(clean) or "en")
        self.raw.setdefault("ui", {})["language"] = target
        self.save()
        return target

    def set_ui_behavior(
        self,
        *,
        auto_open_ui: bool | None = None,
        cooldown_sec: int | None = None,
    ) -> dict[str, Any]:
        ui_tbl = self.raw.setdefault("ui", {})
        if auto_open_ui is not None:
            ui_tbl["auto_open_ui"] = bool(auto_open_ui)
        if cooldown_sec is not None:
            ui_tbl["auto_open_ui_cooldown_sec"] = max(0, min(86400, int(cooldown_sec)))
        self.save()
        return {
            "auto_open_ui": self.auto_open_ui,
            "auto_open_ui_cooldown_sec": self.auto_open_ui_cooldown_sec,
        }

    @property
    def auto_watch_archive(self) -> bool:
        return bool(self.raw.get("watched", {}).get("auto_watch_archive", True))

    @property
    def fallback_scan_interval_sec(self) -> int:
        try:
            return max(5, min(3600, int(self.raw.get("watched", {}).get("fallback_scan_interval_sec", 30))))
        except Exception:
            return 30

    def set_watched_settings(
        self,
        *,
        auto_watch_archive: bool | None = None,
        fallback_scan_interval_sec: int | None = None,
    ) -> dict[str, Any]:
        wt = self.raw.setdefault("watched", {})
        if auto_watch_archive is not None:
            wt["auto_watch_archive"] = bool(auto_watch_archive)
        if fallback_scan_interval_sec is not None:
            wt["fallback_scan_interval_sec"] = max(5, min(3600, int(fallback_scan_interval_sec)))
        self.save()
        return {
            "auto_watch_archive": self.auto_watch_archive,
            "fallback_scan_interval_sec": self.fallback_scan_interval_sec,
        }

    @property
    def watched_folders(self) -> list[dict[str, Any]]:
        raw_rules = self.raw.get("watched", {}).get("rules", [])
        if not isinstance(raw_rules, list):
            return []
        out: list[dict[str, Any]] = []
        for idx, item in enumerate(raw_rules):
            if not isinstance(item, dict):
                continue
            path_str = str(item.get("path") or "").strip()
            if not path_str:
                continue
            mode = str(item.get("mode") or "copy").strip().lower()
            out.append(
                {
                    "id": str(item.get("id") or f"wf_{idx + 1}"),
                    "path": path_str,
                    "target_topic": str(item.get("target_topic") or "").strip(),
                    "mode": "move" if mode == "move" else "copy",
                    "recursive": bool(item.get("recursive", True)),
                    "preserve_subfolders": bool(item.get("preserve_subfolders", False)),
                    "enabled": bool(item.get("enabled", True)),
                }
            )
        return out

    def save_watched_folders(self, rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
        clean: list[dict[str, Any]] = []
        for item in rules:
            p = str(item.get("path") or "").strip()
            if not p:
                continue
            clean.append(
                {
                    "id": str(item.get("id") or uuid.uuid4().hex[:10]),
                    "path": p,
                    "target_topic": str(item.get("target_topic") or "").strip(),
                    "mode": "move" if str(item.get("mode") or "").lower() == "move" else "copy",
                    "recursive": bool(item.get("recursive", True)),
                    "preserve_subfolders": bool(item.get("preserve_subfolders", False)),
                    "enabled": bool(item.get("enabled", True)),
                }
            )
        self.raw.setdefault("watched", {})["rules"] = clean
        self.save()
        return self.watched_folders

    @property
    def topic_categories(self) -> list[str]:
        return list(self.raw.get("topics", {}).get("categories", ["Без_темы"]))

    @property
    def default_topic(self) -> str:
        return str(self.raw.get("topics", {}).get("default_topic", "Без_темы"))

    def resolve_existing_topic(self, raw_topic: str) -> str:
        """Normalize raw_topic and match existing category or localized built-in alias."""
        norm, _, fkey = normalize_folder_path(
            raw_topic,
            default_topic=self.default_topic,
            max_depth=self.max_folder_depth,
        )
        by_fold = {folder_fold_key(c): c for c in self.topic_categories}
        if fkey in by_fold:
            return by_fold[fkey]
        parts = norm.split("/")
        top_fk = folder_fold_key(parts[0])
        if top_fk in by_fold:
            if len(parts) > 1:
                parts[0] = by_fold[top_fk].split("/")[0]
                return "/".join(parts)
            return by_fold[top_fk]
        # Resolve localized labels of built-in categories back to canonical folder keys
        top_alias = resolve_builtin_topic_alias(parts[0])
        alias_fk = folder_fold_key(top_alias)
        if alias_fk in by_fold:
            parts[0] = by_fold[alias_fk].split("/")[0]
            return "/".join(parts)
        return norm

    def ensure_topic_registered(self, topic: str, *, sync_root_only: bool = True) -> str:
        """Normalize nested 'Topic/Subtopic', deduplicate via fold_key, sync root to config.toml, and create folder."""
        normalized = self.resolve_existing_topic(topic)
        _, clean_parts, _ = normalize_folder_path(
            normalized,
            default_topic=self.default_topic,
            max_depth=self.max_folder_depth,
        )
        normalized = "/".join(clean_parts)

        cats = self.raw.setdefault("topics", {}).setdefault("categories", [self.default_topic])
        top_root = clean_parts[0]
        if sync_root_only:
            # Keep config.toml clean: root topics only (subfolders live in SQLite `folders` + archive dir)
            existing_folds = {folder_fold_key(c): c for c in cats}
            if folder_fold_key(top_root) not in existing_folds and len(cats) < self.max_top_level_topics:
                cats.append(top_root)
                self.save()
        else:
            existing_folds = {folder_fold_key(c): c for c in cats}
            if folder_fold_key(normalized) not in existing_folds:
                cats.append(normalized)
                self.save()

        arch_root = self.archive_dir.resolve()
        arch_target = (arch_root.joinpath(*clean_parts)).resolve()
        if not arch_target.is_relative_to(arch_root):
            arch_target = arch_root / self.default_topic
        arch_target.mkdir(parents=True, exist_ok=True)

        if self.create_topic_subfolders_in_drop and normalized != self.default_topic:
            drop_depth = self.auto_create_drop_subfolders_depth
            if drop_depth >= 1:
                drop_parts = clean_parts[:drop_depth]
                for extra_dir in self.extra_inbox_dirs:
                    extra_res = extra_dir.resolve()
                    drop_target = extra_res.joinpath(*drop_parts).resolve()
                    if drop_target.is_relative_to(extra_res):
                        drop_target.mkdir(parents=True, exist_ok=True)
        return normalized

    def reset_topics_to_defaults(self) -> list[str]:
        """Restore [topics].categories back to built-in template categories on vault reset."""
        tpl_path = self.root_dir / "config.default.toml"
        if not tpl_path.is_file() and DEFAULT_TEMPLATE_PATH.is_file():
            tpl_path = DEFAULT_TEMPLATE_PATH
        defaults = [
            "Договоры",
            "Финансы",
            "Госорганы_и_Справки",
            "Техдокументация",
            "Кадры",
            "Переписка",
            "Справочники",
            "Без_темы",
            "Медицина",
        ]
        if tpl_path.is_file():
            try:
                with tpl_path.open("rb") as fh:
                    parsed = tomllib.load(fh)
                cats = parsed.get("topics", {}).get("categories")
                if isinstance(cats, list) and cats:
                    defaults = [str(c) for c in cats if str(c).strip()]
            except Exception:
                pass
        self.raw.setdefault("topics", {})["categories"] = list(defaults)
        self.save()
        return list(defaults)

    def validate(self, *, strict: bool = False) -> list[str]:
        """Validate configuration value types and allowed ranges; returns list of error messages."""
        errors: list[str] = []

        def _check_num(section: str, key: str, lo: float, hi: float, *, as_int: bool = False) -> float | None:
            sec = self.raw.get(section)
            if not isinstance(sec, dict) or key not in sec:
                return None
            raw_val = sec[key]
            if isinstance(raw_val, bool):
                errors.append(f"{section}.{key} must be numeric, got bool")
                return None
            try:
                num = int(raw_val) if as_int else float(raw_val)
                if as_int and isinstance(raw_val, float) and not raw_val.is_integer():
                    errors.append(f"{section}.{key} must be an integer, got {raw_val!r}")
                    return None
            except (TypeError, ValueError):
                errors.append(f"{section}.{key} must be numeric, got {raw_val!r}")
                return None
            if not (lo <= num <= hi):
                errors.append(f"{section}.{key}={num} out of range [{lo}, {hi}]")
            return float(num)

        _check_num("server", "web_port", 1, 65535, as_int=True)
        _check_num("server", "watch_interval_sec", 0.2, 3600.0)
        _check_num("server", "backup_keep_count", 1, 100, as_int=True)
        _check_num("ocr", "max_pages", 1, 5000, as_int=True)
        _check_num("ocr", "min_chars_per_page", 0, 10000, as_int=True)
        _check_num("embeddings", "dimensions", 1, 4096, as_int=True)
        _check_num("sorting", "semantic_link_threshold", 0.0, 1.0)
        _check_num("sorting", "semantic_link_top_k", 0, 50, as_int=True)
        _check_num("sorting", "max_folder_depth", 1, 8, as_int=True)
        _check_num("sorting", "max_top_level_topics", 5, 200, as_int=True)
        _check_num("sorting", "max_archive_rel_path_len", 90, 255, as_int=True)
        _check_num("sorting", "auto_create_drop_subfolders_depth", 0, 8, as_int=True)
        _check_num("reranker", "candidate_pool", 1, 500, as_int=True)
        _check_num("ner", "threshold", 0.0, 1.0)
        _check_num("performance", "model_idle_ttl_sec", 0.0, 86400.0)
        _check_num("performance", "max_workers", 0, 32, as_int=True)
        _check_num("performance", "ocr_workers", 0, 64, as_int=True)
        _check_num("performance", "ocr_pool_size", -1, 16, as_int=True)
        _check_num("performance", "onnx_threads", 0, 64, as_int=True)
        _check_num("performance", "embed_batch_size", 0, 1024, as_int=True)
        _check_num("performance", "rerank_batch_size", 0, 256, as_int=True)
        _check_num("performance", "vram_limit_ratio", 0.0, 0.95)
        _check_num("performance", "min_free_ram_mb", 128, 65536, as_int=True)
        _check_num("performance", "large_file_mb", 5, 4096, as_int=True)
        _check_num("performance", "parse_timeout_sec", 15, 3600, as_int=True)
        _check_num("watched", "fallback_scan_interval_sec", 5, 3600, as_int=True)
        _check_num("ui", "auto_open_ui_cooldown_sec", 0, 86400, as_int=True)
        _check_num("updates", "check_interval_hours", 1, 168, as_int=True)

        perf_profile = str(self.raw.get("performance", {}).get("profile", "auto")).strip().lower()
        if perf_profile not in {"auto", "max", "balanced", "eco"}:
            errors.append(f"performance.profile={perf_profile!r} must be one of auto/max/balanced/eco")
        perf_device = str(self.raw.get("performance", {}).get("device", "auto")).strip().lower()
        if perf_device not in {"auto", "cpu", "gpu"}:
            errors.append(f"performance.device={perf_device!r} must be one of auto/cpu/gpu")

        cmax = _check_num("performance", "chunk_max_chars", 200, 32000, as_int=True)
        coverlap = _check_num("performance", "chunk_overlap_chars", 0, 31999, as_int=True)
        eff_max = cmax if cmax is not None else float(self.chunk_max_chars)
        if coverlap is not None and coverlap >= eff_max:
            errors.append(f"performance.chunk_overlap_chars ({int(coverlap)}) must be < chunk_max_chars ({int(eff_max)})")

        mode = str(self.raw.get("sorting", {}).get("filename_topic_mode", "leaf")).strip().lower()
        if mode not in {"leaf", "top", "full"}:
            errors.append(f"sorting.filename_topic_mode={mode!r} must be one of leaf/top/full")

        cats = self.raw.get("topics", {}).get("categories")
        if cats is not None and (not isinstance(cats, list) or not any(str(c).strip() for c in cats)):
            errors.append("topics.categories must be a non-empty list")
        if not str(self.default_topic or "").strip():
            errors.append("topics.default_topic must be non-empty")

        for topic, pats in self.sorting_rules.items():
            for pat in pats:
                try:
                    re.compile(pat, re.IGNORECASE)
                except re.error as exc:
                    errors.append(f"Invalid sorting rule regex for {topic!r} ({pat!r}): {exc}")

        if strict and errors:
            raise ValueError("; ".join(errors))
        return errors

    def ensure_directories(self) -> None:
        for key in (
            "inbox_dir",
            "archive_dir",
            "parsed_dir",
            "ocria_cache_dir",
            "embedder_cache_dir",
            "mcp_configs_dir",
        ):
            self.path(key).mkdir(parents=True, exist_ok=True)

        for extra_dir in self.extra_inbox_dirs:
            extra_dir.mkdir(parents=True, exist_ok=True)
            if self.create_topic_subfolders_in_drop:
                drop_depth = max(1, self.auto_create_drop_subfolders_depth)
                for topic in self.topic_categories:
                    if topic == self.default_topic:
                        continue
                    _, parts, _ = normalize_folder_path(topic, default_topic=self.default_topic, max_depth=self.max_folder_depth)
                    sub = extra_dir.joinpath(*parts[:drop_depth]).resolve()
                    if sub.is_relative_to(extra_dir.resolve()):
                        sub.mkdir(parents=True, exist_ok=True)
                loc = self.effective_locale()
                guide_name = "_КАК_ЗАГРУЖАТЬ.txt" if loc == "ru" else "_HOW_TO_UPLOAD.txt"
                stale_name = "_HOW_TO_UPLOAD.txt" if loc == "ru" else "_КАК_ЗАГРУЖАТЬ.txt"
                stale_path = extra_dir / stale_name
                if stale_path.exists():
                    stale_path.unlink(missing_ok=True)
                guide = extra_dir / guide_name
                guide_text = i18n_t("inbox_guide_text", locale=loc)
                try:
                    existing_guide = guide.read_text(encoding="utf-8") if guide.is_file() else None
                except Exception:
                    existing_guide = None
                if existing_guide != guide_text:
                    guide.write_text(guide_text, encoding="utf-8")

        self.quarantine_dir.mkdir(parents=True, exist_ok=True)
        self.reranker_cache_dir.mkdir(parents=True, exist_ok=True)
        self.originals_dir.mkdir(parents=True, exist_ok=True)
        self.backups_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.obsidian_export_dir.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

        # Protect analytical core from OS search indexers (Spotlight / Windows Search)
        for core_dir in (
            self.db_path.parent,
            self.parsed_dir,
            self.obsidian_export_dir,
            self.backups_dir,
            self.logs_dir,
        ):
            _mark_no_index_dir(core_dir)

        arch_root = self.archive_dir.resolve()
        for topic in self.topic_categories:
            _, parts, _ = normalize_folder_path(topic, default_topic=self.default_topic, max_depth=self.max_folder_depth)
            target = arch_root.joinpath(*parts).resolve()
            if target.is_relative_to(arch_root):
                target.mkdir(parents=True, exist_ok=True)
