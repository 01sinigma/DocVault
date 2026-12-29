"""Dual-mode safe auto-updater (git fast-forward & SHA-256 verified Release ZIP) with rollback."""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import urllib.parse
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib  # type: ignore[no-redef]

from .config import HarnessConfig, normalize_folder_path
from .i18n import resolve_locale
from .i18n import t as i18n_t
from .crypto_vault import (
    VaultKeyError,
    _atomic_write_bytes,
    decrypt_bytes,
    encrypt_bytes,
    ensure_or_init_master_key,
    get_active_vault_session,
    resolve_runtime_db_path,
    seal_active_vault_session,
)

_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
_ALLOWED_ZIP_PREFIXES = (
    "src/",
    "frontend/dist/",
    "tests/",
    "assets/",
    ".agents/",
    ".cursor/rules/",
    ".github/copilot-instructions.md",
)
_ALLOWED_ZIP_ROOT_FILES = {
    "pyproject.toml",
    ".docvault_version.json",
    "config.default.toml",
    "setup.py",
    "AGENTS.md",
    "CLAUDE.md",
    "GEMINI.md",
    "CONTRIBUTING.md",
    "README.md",
    "LICENSE",
    "THIRD_PARTY_NOTICES.md",
    "SECURITY.md",
    "CHANGELOG.md",
    "install.sh",
    "start.sh",
    "install.ps1",
    "install.bat",
    "start.ps1",
    "start.bat",
}
_PROTECTED_PREFIXES = (
    "data/",
    "INBOX_DROP_HERE/",
    "models/",
    ".venv",
    "config.toml",
    ".mcp.json",
    ".cursor/mcp.json",
    ".vscode/mcp.json",
    ".agents/plugins/docvault-workspace/",
    ".gemini/settings.json",
    ".codex/config.toml",
)
_ALLOWED_GITHUB_DOWNLOAD_HOSTS = frozenset({
    "github.com",
    "api.github.com",
    "objects.githubusercontent.com",
    "codeload.github.com",
    "release-assets.githubusercontent.com",
})
_MAX_RELEASE_ZIP_BYTES = 100 * 1024 * 1024
_ZIP_MAX_FILES = 5000
_ZIP_MAX_TOTAL_BYTES = 250 * 1024 * 1024
_ZIP_MAX_RATIO = 100


def _file_sha256(path: Path) -> str:
    if not path.is_file():
        return ""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _validate_github_download_url(raw_url: str) -> str:
    clean = str(raw_url or "").strip()
    parsed = urllib.parse.urlparse(clean)
    host = (parsed.hostname or "").strip().lower()
    if parsed.scheme.lower() != "https" or host not in _ALLOWED_GITHUB_DOWNLOAD_HOSTS:
        raise ValueError(f"Blocked untrusted GitHub download URL: {raw_url}")
    return clean


def _enforce_github_redirect(resp: httpx.Response) -> None:
    if resp.is_redirect:
        loc = resp.headers.get("location")
        if loc:
            target = urllib.parse.urljoin(str(resp.request.url), loc)
            _validate_github_download_url(target)


def _venv_python(root: Path) -> str:
    if os.name == "nt":
        cands = [root / ".venv-win" / "Scripts" / "python.exe", root / ".venv" / "Scripts" / "python.exe"]
    elif sys.platform == "darwin":
        cands = [root / ".venv-mac" / "bin" / "python", root / ".venv" / "bin" / "python"]
    else:
        cands = [root / ".venv-linux" / "bin" / "python", root / ".venv" / "bin" / "python"]
    for c in cands:
        if c.is_file():
            return str(c)
    return sys.executable


def _git_run(args: list[str], cwd: Path, timeout: int = 20) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        env=env,
    )


_VER_CONST_RE = re.compile(
    r"^(SCHEMA_VERSION|PARSE_PIPELINE_VERSION|CHUNK_PIPELINE_VERSION|TAG_RULES_VERSION)\s*=\s*(\d+)",
    re.MULTILINE,
)


def _extract_version_constants(py_text: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for m in _VER_CONST_RE.finditer(py_text or ""):
        out[m.group(1)] = int(m.group(2))
    return out


def _extract_pyproject_version(toml_text: str) -> str:
    if not toml_text.strip():
        return ""
    try:
        data = tomllib.loads(toml_text)
        return str(data.get("project", {}).get("version", "") or "").strip()
    except Exception:
        return ""


def _extract_pyproject_deps(path: Path) -> tuple[str, ...]:
    if not path.is_file():
        return ()
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        deps = data.get("project", {}).get("dependencies", [])
        if not isinstance(deps, list):
            return ()
        return tuple(sorted(str(d).strip() for d in deps if str(d).strip()))
    except Exception:
        return ()


_URL_CRED_RE = re.compile(r"(https?://)([^/\s@'\"]+)@")


def _redact_url_credentials(raw_url: str) -> str:
    s = str(raw_url or "").strip()
    if not s or "://" not in s:
        return s
    return _URL_CRED_RE.sub(r"\1", s)


def _has_working_git(repo: Path) -> bool:
    if not (repo / ".git").exists():
        return False
    git_bin = shutil.which("git")
    if not git_bin:
        return False
    if sys.platform == "darwin" and git_bin == "/usr/bin/git":
        try:
            chk_clt = subprocess.run(["xcode-select", "-p"], capture_output=True, timeout=3, check=False)
            if chk_clt.returncode != 0:
                return False
        except Exception:
            return False
    inside = _git_run(["rev-parse", "--is-inside-work-tree"], repo)
    return inside.returncode == 0 and inside.stdout.strip().lower() == "true"


def _untracked_code_files(repo: Path) -> list[str]:
    proc = _git_run(
        ["ls-files", "--others", "--exclude-standard", "--", "src", "frontend/dist", "tests", "assets"],
        repo,
        timeout=15,
    )
    if proc.returncode != 0 or not proc.stdout:
        return []
    out: list[str] = []
    for raw in proc.stdout.splitlines():
        rel = raw.strip().replace("\\", "/")
        if not rel:
            continue
        if any(rel == p.rstrip("/") or rel.startswith(p) for p in _PROTECTED_PREFIXES):
            continue
        out.append(rel)
    return out


def _local_pipeline_versions(repo: Path) -> dict[str, int]:
    vals: dict[str, int] = {}
    for rel in ("src/parser.py", "src/db.py"):
        p = repo / rel
        if p.is_file():
            try:
                vals.update(_extract_version_constants(p.read_text(encoding="utf-8", errors="replace")))
            except OSError:
                pass
    return {
        "schema_version": vals.get("SCHEMA_VERSION", 0),
        "parse_version": vals.get("PARSE_PIPELINE_VERSION", 0),
        "chunk_version": vals.get("CHUNK_PIPELINE_VERSION", 0),
        "tag_version": vals.get("TAG_RULES_VERSION", 0),
    }


def _remote_pipeline_versions(repo: Path, upstream: str) -> dict[str, int]:
    vals: dict[str, int] = {}
    for rel in ("src/parser.py", "src/db.py"):
        p = _git_run(["show", f"{upstream}:{rel}"], repo, timeout=15)
        if p.returncode == 0 and p.stdout:
            vals.update(_extract_version_constants(p.stdout))
    if not vals:
        return {}
    return {
        "schema_version": vals.get("SCHEMA_VERSION", 0),
        "parse_version": vals.get("PARSE_PIPELINE_VERSION", 0),
        "chunk_version": vals.get("CHUNK_PIPELINE_VERSION", 0),
        "tag_version": vals.get("TAG_RULES_VERSION", 0),
    }


def _parse_porcelain_paths(raw_stdout: str) -> list[str]:
    files: list[str] = []
    for ln in (raw_stdout or "").splitlines():
        if len(ln) < 4:
            continue
        path_part = ln[3:].strip()
        if " -> " in path_part:
            path_part = path_part.split(" -> ", 1)[1].strip()
        path_part = path_part.strip('"')
        if path_part:
            files.append(path_part)
    return files


def _read_app_version(root: Path) -> str:
    pp_ver = ""
    pp = root / "pyproject.toml"
    if pp.is_file():
        try:
            data = tomllib.loads(pp.read_text(encoding="utf-8"))
            pp_ver = str(data.get("project", {}).get("version", "") or "").strip()
        except Exception:
            pp_ver = ""
    vj_ver = ""
    ver_json = root / ".docvault_version.json"
    if ver_json.is_file():
        try:
            data = json.loads(ver_json.read_text(encoding="utf-8") or "{}")
            vj_ver = str(data.get("version", "") or "").strip()
        except Exception:
            vj_ver = ""
    if pp_ver and vj_ver:
        return vj_ver if _semver_tuple(vj_ver) > _semver_tuple(pp_ver) else pp_ver
    return pp_ver or vj_ver or "0.1.0"


def _semver_tuple(ver: str) -> tuple[int, ...]:
    cleaned = str(ver or "").strip().lstrip("vV").split("+", 1)[0].split("-", 1)[0]
    nums: list[int] = []
    for part in cleaned.split("."):
        m = re.match(r"^\d+", part.strip())
        nums.append(int(m.group(0)) if m else 0)
    while len(nums) < 3:
        nums.append(0)
    return tuple(nums)


def _read_schema_version_safe(cfg: HarnessConfig) -> tuple[int, bool]:
    from .db import SCHEMA_VERSION, HarnessDB

    try:
        rt_db = resolve_runtime_db_path(cfg)
        db = HarnessDB(rt_db, embedding_dim=cfg.embedding_dimensions)
        return int(getattr(db, "schema_version", SCHEMA_VERSION)), False
    except VaultKeyError:
        return int(SCHEMA_VERSION), True
    except Exception:
        return int(SCHEMA_VERSION), False


def create_pre_update_backup(cfg: HarnessConfig, *, tag: str = "pre_update") -> dict[str, Any]:
    """Create timestamped pre-update snapshot of SQLite DB (.enc when encrypted) and config.toml.user_bak."""
    cfg.backups_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    prefix = re.sub(r"[^A-Za-z0-9_-]", "_", tag) or "pre_update"

    config_bak = cfg.root_dir / "config.toml.user_bak"
    if cfg.config_path.is_file():
        shutil.copy2(cfg.config_path, config_bak)

    aad_kind = ""
    backup_file: Path | None = None
    if cfg.encrypt_vault:
        passphrase, _, locked = ensure_or_init_master_key(cfg)
        enc_db = cfg.db_path.with_name(cfg.db_path.name + ".enc")
        raw_bytes = b""
        if not locked and passphrase:
            sess = get_active_vault_session(cfg)
            if sess is not None and sess._conn is not None:
                with sess._mem_lock:
                    sess._conn.commit()
                    raw_bytes = sess._conn.serialize()
            elif enc_db.is_file():
                raw_bytes = decrypt_bytes(enc_db.read_bytes(), passphrase, kind="sqlite_db")
        if raw_bytes and passphrase:
            backup_file = cfg.backups_dir / f"{prefix}_{stamp}.db.enc"
            idx = 1
            while backup_file.exists():
                backup_file = cfg.backups_dir / f"{prefix}_{stamp}_{idx}.db.enc"
                idx += 1
            tmp = backup_file.with_suffix(backup_file.suffix + f".{os.getpid()}.part")
            tmp.write_bytes(encrypt_bytes(raw_bytes, passphrase, kind="sqlite_backup"))
            tmp.replace(backup_file)
            aad_kind = "sqlite_backup"
        elif enc_db.is_file():
            backup_file = cfg.backups_dir / f"{prefix}_{stamp}.db.enc"
            idx = 1
            while backup_file.exists():
                backup_file = cfg.backups_dir / f"{prefix}_{stamp}_{idx}.db.enc"
                idx += 1
            shutil.copy2(enc_db, backup_file)
            aad_kind = "sqlite_db"
    elif cfg.db_path.is_file():
        backup_file = cfg.backups_dir / f"{prefix}_{stamp}.db"
        idx = 1
        while backup_file.exists():
            backup_file = cfg.backups_dir / f"{prefix}_{stamp}_{idx}.db"
            idx += 1
        src_conn = sqlite3.connect(str(cfg.db_path))
        dst_conn = sqlite3.connect(str(backup_file))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()

    for pattern in (f"{prefix}_*.db.enc", f"{prefix}_*.db"):
        existing = sorted(cfg.backups_dir.glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in existing[3:]:
            old.unlink(missing_ok=True)

    meta = {
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "tag": prefix,
        "version": _read_app_version(cfg.root_dir),
        "aad_kind": aad_kind,
        "db_backup": str(backup_file) if backup_file else "",
        "config_backup": str(config_bak) if config_bak.is_file() else "",
    }
    meta_path = cfg.backups_dir / f"{prefix}_latest_meta.json"
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return meta


def _resolve_git_upstream(repo: Path, branch: str, detached: bool) -> str:
    if not detached:
        up = _git_run(["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], repo)
        if up.returncode == 0 and up.stdout.strip():
            return up.stdout.strip()
        cand = f"origin/{branch}"
        chk = _git_run(["rev-parse", "--verify", "--quiet", cand], repo)
        if chk.returncode == 0:
            return cand
    head_sym = _git_run(["symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"], repo)
    if head_sym.returncode == 0 and head_sym.stdout.strip():
        return head_sym.stdout.strip()
    for fallback in ("origin/main", "origin/master"):
        chk = _git_run(["rev-parse", "--verify", "--quiet", fallback], repo)
        if chk.returncode == 0:
            return fallback
    return ""


def _parse_github_release(repo_slug: str) -> dict[str, Any]:
    url = f"https://api.github.com/repos/{repo_slug}/releases/latest"
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "DocVault-Updater/1.0"}
    with httpx.Client(timeout=10.0, follow_redirects=True, event_hooks={"response": [_enforce_github_redirect]}) as client:
        resp = client.get(url, headers=headers)
        if resp.status_code != 200:
            raise RuntimeError(f"GitHub API HTTP {resp.status_code}: {resp.text[:200]}")
        data = resp.json()

        tag_name = str(data.get("tag_name") or "").strip()
        assets = data.get("assets") or []
        zip_asset: dict[str, Any] | None = None
        checksum_asset: dict[str, Any] | None = None
        for a in assets:
            name = str(a.get("name") or "")
            low = name.lower()
            if low.endswith(".zip") and zip_asset is None:
                zip_asset = a
            elif low in {"sha256sums", "sha256sums.txt"} or low.endswith(".sha256"):
                checksum_asset = a

        zip_url = str(zip_asset.get("browser_download_url") or "") if zip_asset else str(data.get("zipball_url") or "")
        zip_name = str(zip_asset.get("name") or f"{tag_name}.zip") if zip_asset else f"{tag_name}.zip"
        sha256_hex = ""
        if zip_asset and str(zip_asset.get("digest") or "").startswith("sha256:"):
            sha256_hex = str(zip_asset["digest"]).split(":", 1)[1].strip().lower()
        elif checksum_asset and checksum_asset.get("browser_download_url"):
            cs_url = _validate_github_download_url(str(checksum_asset["browser_download_url"]))
            cs_resp = client.get(cs_url, headers=headers)
            if getattr(cs_resp, "url", None):
                _validate_github_download_url(str(cs_resp.url))
            if cs_resp.status_code == 200:
                for line in cs_resp.text.splitlines():
                    parts = line.strip().split()
                    if not parts:
                        continue
                    cand_hash = parts[0].strip().lower()
                    if re.fullmatch(r"[0-9a-f]{64}", cand_hash):
                        if len(parts) == 1 or parts[-1].lstrip("*").endswith(zip_name):
                            sha256_hex = cand_hash
                            break
        if not sha256_hex:
            body_txt = str(data.get("body") or "")
            m = re.search(rf"(?im)\b([0-9a-f]{{64}})`?\s+\*?`?{re.escape(zip_name)}`?\b", body_txt)
            if m:
                sha256_hex = m.group(1).lower()

        raw_body = str(data.get("body") or "")
        body_lines = [ln.strip() for ln in raw_body.splitlines() if ln.strip()][:10]
        from .modules.release_manifest import parse_pipeline_manifest_from_release

        remote_pipeline = parse_pipeline_manifest_from_release(raw_body)
        return {
            "tag_name": tag_name,
            "zip_url": zip_url,
            "zip_name": zip_name,
            "sha256": sha256_hex,
            "changelog": body_lines,
            "remote_pipeline": remote_pipeline,
            "html_url": str(data.get("html_url") or ""),
        }


def _relocalize_cached_update(cached: dict[str, Any], loc: str, **overrides: Any) -> dict[str, Any]:
    out = {**cached, **overrides}
    if cached.get("locale") != loc:
        out["locale"] = loc
        if cached.get("status") == "not_checked":
            out["message"] = i18n_t("updater_not_checked", loc)
        elif cached.get("update_available"):
            out["message"] = i18n_t("updater_available", loc)
        elif cached.get("ok") and not cached.get("detached_head") and int(cached.get("commits_ahead") or 0) == 0 and cached.get("has_remote", True):
            out["message"] = i18n_t("updater_up_to_date", loc)
    return out


def _pending_restart_path(cfg: HarnessConfig) -> Path:
    return cfg.logs_dir / ".pending_restart.json"


def mark_restart_required(
    cfg: HarnessConfig,
    *,
    from_version: str = "",
    to_version: str = "",
    mode: str = "",
    suggest_reanalyze: bool = False,
) -> dict[str, Any]:
    """Atomically write the pending-restart marker JSON under logs_dir."""
    cfg.logs_dir.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "restart_required": True,
        "pid": os.getpid(),
        "from_version": str(from_version or ""),
        "to_version": str(to_version or ""),
        "mode": str(mode or ""),
        "suggest_reanalyze": bool(suggest_reanalyze),
        "marked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    target = _pending_restart_path(cfg)
    fd, tmp_name = tempfile.mkstemp(dir=str(cfg.logs_dir), prefix=".pending_restart.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.flush()
        tmp_path.replace(target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return payload


def get_pending_restart(cfg: HarnessConfig) -> dict[str, Any] | None:
    """Return pending-restart marker dict if present and truthy, else None."""
    p = _pending_restart_path(cfg)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8") or "{}")
    except Exception:
        return None
    if isinstance(data, dict) and data.get("restart_required"):
        return data
    return None


def clear_pending_restart(cfg: HarnessConfig) -> None:
    """Remove the pending-restart marker file if it exists."""
    try:
        _pending_restart_path(cfg).unlink(missing_ok=True)
    except OSError:
        pass


def get_cached_update_status(cfg: HarnessConfig) -> dict[str, Any]:
    """Fast local read of cached update_check.json without network or git calls."""
    cache_file = cfg.logs_dir / "update_check.json"
    cached: dict[str, Any] = {}
    if cache_file.is_file():
        try:
            loaded = json.loads(cache_file.read_text(encoding="utf-8") or "{}")
            if isinstance(loaded, dict):
                cached = loaded
        except Exception:
            cached = {}
    return {
        "update_available": bool(cached.get("update_available")),
        "remote_version": str(cached.get("remote_version") or ""),
        "remote_commit": str(cached.get("remote_commit") or ""),
        "checked_at": str(cached.get("checked_at") or ""),
        "suggest_reanalyze": bool(cached.get("suggest_reanalyze")),
        "can_auto_update": bool(cached.get("can_auto_update")),
    }


def maybe_background_update_check(cfg: HarnessConfig, *, locale: str | None = None) -> dict[str, Any]:
    """Run check_github_updates when auto-check is enabled and cached result is stale."""
    status = get_cached_update_status(cfg)
    if not getattr(cfg, "updates_auto_check", True):
        return status
    interval_sec = max(1, int(getattr(cfg, "updates_check_interval_hours", 24))) * 3600
    checked_at = status.get("checked_at") or ""
    if checked_at:
        try:
            prev_dt = datetime.fromisoformat(checked_at)
            if prev_dt.tzinfo is None:
                prev_dt = prev_dt.replace(tzinfo=timezone.utc)
            if (datetime.now(timezone.utc) - prev_dt).total_seconds() < interval_sec:
                return {**status, "skipped": True}
        except Exception:
            pass
    try:
        return check_github_updates(cfg, fetch=True, locale=locale)
    except Exception as exc:
        return {**status, "error": str(exc)}


def check_github_updates(cfg: HarnessConfig, *, fetch: bool = True, locale: str | None = None) -> dict[str, Any]:
    """Check updates via Git (fast-forward) or GitHub Releases (portable ZIP + SHA-256)."""
    loc = resolve_locale(preferred=locale, cfg=cfg)
    repo = cfg.root_dir
    schema_ver, vault_locked = _read_schema_version_safe(cfg)
    current_version = _read_app_version(repo)
    cache_file = cfg.logs_dir / "update_check.json"
    interval_sec = max(1, int(getattr(cfg, "updates_check_interval_hours", 24))) * 3600
    restart_required = bool(get_pending_restart(cfg))

    cached: dict[str, Any] = {}
    if cache_file.is_file():
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8") or "{}")
        except Exception:
            cached = {}

    has_git = _has_working_git(repo)

    if has_git:
        branch = _git_run(["rev-parse", "--abbrev-ref", "HEAD"], repo).stdout.strip() or "HEAD"
        detached_head = branch == "HEAD"
        commit = _git_run(["rev-parse", "--short", "HEAD"], repo).stdout.strip()
        porcelain_out = _git_run(["status", "--porcelain", "--untracked-files=no"], repo).stdout
        dirty_files = _parse_porcelain_paths(porcelain_out)
        dirty_tracked = len(dirty_files) > 0
        remote_url = _redact_url_credentials(_git_run(["remote", "get-url", "origin"], repo).stdout.strip())
        local_pipe = _local_pipeline_versions(repo)

        if not remote_url:
            res = {
                "ok": True,
                "mode": "git",
                "has_git": True,
                "has_remote": False,
                "branch": branch,
                "detached_head": detached_head,
                "upstream": "",
                "current_version": current_version,
                "remote_version": "",
                "current_commit": commit,
                "remote_commit": "",
                "dirty_tracked": dirty_tracked,
                "dirty_files": dirty_files[:50],
                "remote_changed_files": [],
                "conflicting_files": [],
                "local_pipeline": local_pipe,
                "remote_pipeline": {},
                "pipeline_changes": [],
                "update_kind": "up_to_date",
                "update_available": False,
                "can_auto_update": False,
                "can_autostash_update": False,
                "knowledge_base_protected": True,
                "commits_behind": 0,
                "commits_ahead": 0,
                "changelog": [],
                "suggest_reanalyze": False,
                "restart_required": restart_required,
                "schema_version": schema_ver,
                "vault_locked": vault_locked,
                "fetch_error": "",
                "error": "",
                "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "locale": loc,
                "message": "Remote origin is not configured. Configure origin remote or server.github_repo to enable updates.",
            }
            cfg.logs_dir.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
            return res

        fetch_ok = True
        fetch_err = ""
        if fetch:
            try:
                p = _git_run(["fetch", "--prune", "--quiet", "origin"], repo, timeout=20)
                if p.returncode != 0:
                    fetch_ok = False
                    fetch_err = _redact_url_credentials((p.stderr or p.stdout or "git fetch failed").strip())
            except Exception as exc:
                fetch_ok = False
                fetch_err = _redact_url_credentials(str(exc))
        elif cached.get("checked_at") and cached.get("mode") == "git":
            try:
                prev_dt = datetime.fromisoformat(str(cached["checked_at"]))
                if prev_dt.tzinfo is None:
                    prev_dt = prev_dt.replace(tzinfo=timezone.utc)
                age_sec = (datetime.now(timezone.utc) - prev_dt).total_seconds()
                if (
                    age_sec < interval_sec
                    and cached.get("current_commit") == commit
                    and "update_kind" in cached
                    and cached.get("dirty_tracked") == dirty_tracked
                ):
                    return _relocalize_cached_update(
                        cached,
                        loc,
                        schema_version=schema_ver,
                        current_version=current_version,
                        restart_required=restart_required,
                    )
            except Exception:
                pass

        upstream = _resolve_git_upstream(repo, branch, detached_head)
        commits_behind = 0
        commits_ahead = 0
        remote_commit = ""
        remote_version = ""
        changelog: list[str] = []
        remote_changed_files: list[str] = []
        conflicting_files: list[str] = []
        remote_pipe: dict[str, int] = {}
        pipeline_changes: list[str] = []
        suggest_reanalyze = False
        if upstream:
            remote_commit = _git_run(["rev-parse", "--short", upstream], repo).stdout.strip()
            rem_pp = _git_run(["show", f"{upstream}:pyproject.toml"], repo, timeout=10)
            if rem_pp.returncode == 0 and rem_pp.stdout:
                remote_version = _extract_pyproject_version(rem_pp.stdout)
            b_proc = _git_run(["rev-list", "--count", f"HEAD..{upstream}"], repo)
            a_proc = _git_run(["rev-list", "--count", f"{upstream}..HEAD"], repo)
            if b_proc.returncode == 0 and b_proc.stdout.strip().isdigit():
                commits_behind = int(b_proc.stdout.strip())
            if a_proc.returncode == 0 and a_proc.stdout.strip().isdigit():
                commits_ahead = int(a_proc.stdout.strip())
            if commits_behind > 0:
                log_out = _git_run(["log", "--oneline", "-n", "10", f"HEAD..{upstream}"], repo).stdout.splitlines()
                changelog = [ln.strip() for ln in log_out if ln.strip()]
                diff_files = [
                    f.strip()
                    for f in _git_run(["diff", "--name-only", f"HEAD..{upstream}"], repo).stdout.splitlines()
                    if f.strip()
                ]
                remote_changed_files = diff_files[:50]
                untracked_collisions = sorted(set(_untracked_code_files(repo)) & set(diff_files))
                if untracked_collisions:
                    dirty_files = sorted(set(dirty_files) | set(untracked_collisions))
                    dirty_tracked = len(dirty_files) > 0
                conflicting_files = sorted(set(dirty_files) & set(diff_files))
                remote_pipe = _remote_pipeline_versions(repo, upstream)
                for key in ("schema_version", "parse_version", "chunk_version", "tag_version"):
                    lv = int(local_pipe.get(key, 0) or 0)
                    rv = int(remote_pipe.get(key, 0) or 0)
                    if rv > lv:
                        pipeline_changes.append(f"{key}: {lv} -> {rv}")
                        if key != "schema_version":
                            suggest_reanalyze = True
                if not suggest_reanalyze and "src/parser.py" in diff_files:
                    # Also detect per-format PARSE_FORMAT_VERSIONS dict bump inside src/parser.py
                    p_diff = _git_run(["diff", f"HEAD..{upstream}", "--", "src/parser.py"], repo).stdout
                    if "PARSE_FORMAT_VERSIONS" in p_diff and any(
                        ln.startswith("+") and not ln.startswith("+++") and ":" in ln and "." in ln
                        for ln in p_diff.splitlines()
                    ):
                        pipeline_changes.append("parse_format_versions updated")
                        suggest_reanalyze = True

        can_auto = bool(fetch_ok and not detached_head and not dirty_tracked and commits_ahead == 0 and upstream)
        can_autostash = bool(
            fetch_ok and not detached_head and dirty_tracked and commits_ahead == 0 and upstream and commits_behind > 0
        )
        update_kind = (
            "up_to_date"
            if commits_behind == 0
            else ("pipeline_upgrade" if pipeline_changes else "software_only")
        )
        if not fetch_ok:
            msg = f"Failed to check GitHub: {fetch_err}"
        elif detached_head:
            msg = f"Detached HEAD ({commit}). Auto-update requires a branch; compared against {upstream or 'origin'}."
        elif commits_behind > 0:
            msg = f"{i18n_t('updater_available', loc)} ({commits_behind} commits: {commit} -> {remote_commit})."
        elif commits_ahead > 0:
            msg = f"Local branch is {commits_ahead} commits ahead of {upstream}."
        else:
            msg = i18n_t("updater_up_to_date", loc)

        res = {
            "ok": fetch_ok,
            "mode": "git",
            "has_git": True,
            "has_remote": True,
            "remote_url": remote_url,
            "branch": branch,
            "detached_head": detached_head,
            "upstream": upstream,
            "current_version": current_version,
            "remote_version": remote_version,
            "current_commit": commit,
            "remote_commit": remote_commit,
            "dirty_tracked": dirty_tracked,
            "dirty_files": dirty_files[:50],
            "remote_changed_files": remote_changed_files,
            "conflicting_files": conflicting_files,
            "local_pipeline": local_pipe,
            "remote_pipeline": remote_pipe,
            "pipeline_changes": pipeline_changes,
            "update_kind": update_kind,
            "update_available": bool(fetch_ok and commits_behind > 0),
            "can_auto_update": can_auto,
            "can_autostash_update": can_autostash,
            "knowledge_base_protected": True,
            "commits_behind": commits_behind,
            "commits_ahead": commits_ahead,
            "changelog": changelog,
            "suggest_reanalyze": suggest_reanalyze,
            "restart_required": restart_required,
            "schema_version": schema_ver,
            "vault_locked": vault_locked,
            "fetch_error": fetch_err,
            "error": fetch_err,
            "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "locale": loc,
            "message": msg,
        }
        cfg.logs_dir.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
        return res

    # Mode B: Portable installation without .git (GitHub Releases ZIP)
    slug = cfg.github_repo
    if not slug or not _REPO_SLUG_RE.match(slug):
        return {
            "ok": True,
            "mode": "none",
            "has_git": False,
            "has_remote": False,
            "current_version": current_version,
            "current_commit": "",
            "remote_version": "",
            "update_available": False,
            "can_auto_update": False,
            "commits_behind": 0,
            "changelog": [],
            "restart_required": restart_required,
            "schema_version": schema_ver,
            "vault_locked": vault_locked,
            "fetch_error": "",
            "error": "",
            "message": i18n_t("updater_disabled", loc),
        }

    if not fetch and cached.get("mode") == "release_zip" and cached.get("current_version") == current_version:
        return _relocalize_cached_update(
            cached,
            loc,
            schema_version=schema_ver,
            restart_required=restart_required,
        )

    if not fetch:
        return {
            "ok": True,
            "mode": "release_zip",
            "status": "not_checked",
            "has_git": False,
            "has_remote": True,
            "github_repo": slug,
            "current_version": current_version,
            "update_available": False,
            "can_auto_update": False,
            "commits_behind": 0,
            "changelog": [],
            "restart_required": restart_required,
            "schema_version": schema_ver,
            "vault_locked": vault_locked,
            "fetch_error": "",
            "error": "",
            "locale": loc,
            "message": i18n_t("updater_not_checked", loc),
        }

    try:
        rel = _parse_github_release(slug)
    except Exception as exc:
        err = _redact_url_credentials(str(exc))
        err_res = {
            "ok": False,
            "mode": "release_zip",
            "has_git": False,
            "has_remote": True,
            "github_repo": slug,
            "current_version": current_version,
            "update_available": False,
            "can_auto_update": False,
            "commits_behind": 0,
            "changelog": [],
            "restart_required": restart_required,
            "schema_version": schema_ver,
            "vault_locked": vault_locked,
            "fetch_error": err,
            "error": err,
            "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "locale": loc,
            "message": f"Failed to check GitHub Releases ({slug}): {err}",
        }
        try:
            cfg.logs_dir.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(json.dumps(err_res, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
        return err_res

    remote_tag = rel["tag_name"]
    is_newer = bool(remote_tag and _semver_tuple(remote_tag) > _semver_tuple(current_version))
    has_sha = bool(rel.get("sha256"))
    local_pipe = _local_pipeline_versions(repo)
    remote_pipe = dict(rel.get("remote_pipeline") or {})
    from .modules.release_manifest import compare_pipeline_manifests

    pipeline_changes, update_kind, suggest_re = compare_pipeline_manifests(
        local_pipe,
        remote_pipe,
        is_newer=is_newer,
    )
    res = {
        "ok": True,
        "mode": "release_zip",
        "has_git": False,
        "has_remote": True,
        "github_repo": slug,
        "current_version": current_version,
        "remote_version": remote_tag,
        "zip_url": rel["zip_url"],
        "expected_sha256": rel["sha256"],
        "local_pipeline": local_pipe,
        "remote_pipeline": remote_pipe,
        "pipeline_changes": pipeline_changes,
        "update_kind": update_kind,
        "knowledge_base_protected": True,
        "update_available": is_newer,
        "can_auto_update": is_newer and has_sha,
        "commits_behind": 1 if is_newer else 0,
        "changelog": rel["changelog"],
        "suggest_reanalyze": suggest_re,
        "restart_required": restart_required,
        "schema_version": schema_ver,
        "vault_locked": vault_locked,
        "fetch_error": "",
        "error": "",
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "locale": loc,
        "message": (
            f"{i18n_t('updater_available', loc)} {remote_tag} ({current_version})"
            + ("" if has_sha else " — missing SHA-256 checksum, manual update required")
            if is_newer
            else i18n_t("updater_up_to_date", loc) + f" ({current_version})"
        ),
    }
    cfg.logs_dir.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    return res


def _snapshot_code_files(root: Path, snap_dir: Path) -> None:
    snap_dir.mkdir(parents=True, exist_ok=True)
    for rel_prefix in _ALLOWED_ZIP_PREFIXES:
        rel_clean = rel_prefix.rstrip("/")
        src_p = root / rel_clean
        dst_p = snap_dir / rel_clean
        if src_p.is_dir():
            shutil.copytree(src_p, dst_p, dirs_exist_ok=True)
        elif src_p.is_file():
            dst_p.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_p, dst_p)
    for fname in _ALLOWED_ZIP_ROOT_FILES:
        f = root / fname
        if f.is_file():
            shutil.copy2(f, snap_dir / fname)


def _restore_code_snapshot(root: Path, snap_dir: Path) -> None:
    for rel_prefix in _ALLOWED_ZIP_PREFIXES:
        rel_clean = rel_prefix.rstrip("/")
        snap_p = snap_dir / rel_clean
        dst_p = root / rel_clean
        if snap_p.is_dir():
            if dst_p.exists():
                shutil.rmtree(dst_p, ignore_errors=True)
            dst_p.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(snap_p, dst_p, dirs_exist_ok=True)
        elif snap_p.is_file():
            if dst_p.is_dir():
                shutil.rmtree(dst_p, ignore_errors=True)
            dst_p.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(snap_p, dst_p)
        elif dst_p.exists():
            if dst_p.is_dir():
                shutil.rmtree(dst_p, ignore_errors=True)
            else:
                dst_p.unlink(missing_ok=True)
    for fname in _ALLOWED_ZIP_ROOT_FILES:
        sf = snap_dir / fname
        df = root / fname
        if sf.is_file():
            shutil.copy2(sf, df)
        elif not sf.exists() and df.is_file():
            df.unlink(missing_ok=True)


def _decrypt_backup_bytes(blob: bytes, passphrase: str, *, primary_kind: str) -> bytes:
    fallback_kinds = ("sqlite_db",)
    try:
        sig = inspect.signature(decrypt_bytes)
        if "fallback_kinds" in sig.parameters:
            return decrypt_bytes(blob, passphrase, kind=primary_kind, fallback_kinds=fallback_kinds)
    except (TypeError, ValueError):
        pass
    try:
        return decrypt_bytes(blob, passphrase, kind=primary_kind)
    except VaultKeyError:
        for fb in ("sqlite_db", "sqlite_backup"):
            if fb == primary_kind:
                continue
            try:
                return decrypt_bytes(blob, passphrase, kind=fb)
            except VaultKeyError:
                continue
        raise


def _restore_db_and_config_backup(cfg: HarnessConfig, backup_meta: dict[str, Any]) -> None:
    cfg_bak = Path(str(backup_meta.get("config_backup") or ""))
    if cfg_bak.is_file():
        shutil.copy2(cfg_bak, cfg.config_path)

    db_bak_str = str(backup_meta.get("db_backup") or "")
    if not db_bak_str:
        return
    db_bak = Path(db_bak_str)
    if not db_bak.is_file():
        return
    if cfg.encrypt_vault and db_bak.name.endswith(".db.enc"):
        passphrase = cfg.resolve_master_key()
        aad_kind = str(backup_meta.get("aad_kind") or "sqlite_backup")
        if passphrase:
            raw_bytes = _decrypt_backup_bytes(db_bak.read_bytes(), passphrase, primary_kind=aad_kind)
            sess = get_active_vault_session(cfg)
            if sess is not None:
                sess.replace_from_raw_bytes(raw_bytes)
            else:
                enc_db = cfg.db_path.with_name(cfg.db_path.name + ".enc")
                _atomic_write_bytes(enc_db, encrypt_bytes(raw_bytes, passphrase, kind="sqlite_db"))
        elif aad_kind == "sqlite_db":
            enc_db = cfg.db_path.with_name(cfg.db_path.name + ".enc")
            _atomic_write_bytes(enc_db, db_bak.read_bytes(), mode=0o600)
    elif db_bak.name.endswith(".db"):
        for suf in ("-wal", "-shm"):
            Path(str(cfg.db_path) + suf).unlink(missing_ok=True)
        shutil.copy2(db_bak, cfg.db_path)


def _safe_extract_release_zip(zip_path: Path, root_dir: Path, expected_sha256: str) -> int:
    actual_sha = _file_sha256(zip_path).lower()
    if not expected_sha256 or actual_sha != expected_sha256.strip().lower():
        raise ValueError(f"SHA-256 контрольная сумма релиза не совпала (expected={expected_sha256}, actual={actual_sha})")

    root_res = root_dir.resolve()
    extracted = 0
    new_frontend_assets: set[str] = set()
    staged_entries: list[tuple[str, int]] = []
    staged_src_code_files: set[str] = set()

    with tempfile.TemporaryDirectory(prefix="dv_zip_stage_") as stage_s:
        stage_root = Path(stage_s).resolve()
        total_actual = 0

        with zipfile.ZipFile(zip_path, "r") as zf:
            infos = [i for i in zf.infolist() if not i.is_dir()]
            if len(infos) > _ZIP_MAX_FILES:
                raise ValueError(f"Release ZIP exceeds file count limit ({len(infos)} > {_ZIP_MAX_FILES})")

            raw_names = [i.filename.replace("\\", "/").lstrip("/") for i in infos]
            # Strip optional GitHub zipball top-level directory prefix if every entry shares it
            common_prefix = ""
            if raw_names and all("/" in n for n in raw_names):
                first_seg = raw_names[0].split("/", 1)[0]
                if all(n.startswith(first_seg + "/") for n in raw_names):
                    if first_seg not in {"src", "frontend", "tests", ".agents", "assets", ".cursor", ".github"}:
                        common_prefix = first_seg + "/"

            for info, raw_name in zip(infos, raw_names):
                rel = raw_name[len(common_prefix) :] if common_prefix and raw_name.startswith(common_prefix) else raw_name
                if not rel or ".." in Path(rel).parts:
                    raise ValueError(f"Zip-Slip traversal blocked: {info.filename}")
                if any(rel == p.rstrip("/") or rel.startswith(p) for p in _PROTECTED_PREFIXES):
                    continue
                allowed = rel in _ALLOWED_ZIP_ROOT_FILES or any(rel.startswith(p) for p in _ALLOWED_ZIP_PREFIXES)
                if not allowed:
                    continue
                # Reject symlinks inside zip (external_attr >> 16 == S_IFLNK 0o120000)
                if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                    continue

                comp_sz = max(1, int(info.compress_size or 0))
                if info.file_size > _ZIP_MAX_TOTAL_BYTES or (
                    info.file_size > 1024 * 1024 and (info.file_size / comp_sz) > _ZIP_MAX_RATIO
                ):
                    raise ValueError(f"ZIP bomb blocked (declared size/ratio exceeded): {rel}")

                stage_target = (stage_root / rel).resolve()
                if not stage_target.is_relative_to(stage_root):
                    raise ValueError(f"Zip-Slip target escaped staging root: {rel}")
                target = (root_res / rel).resolve()
                if not target.is_relative_to(root_res):
                    raise ValueError(f"Zip-Slip target escaped root_dir: {rel}")

                stage_target.parent.mkdir(parents=True, exist_ok=True)
                entry_actual = 0
                with zf.open(info, "r") as src_f, stage_target.open("wb") as dst_f:
                    while True:
                        chunk = src_f.read(65536)
                        if not chunk:
                            break
                        entry_actual += len(chunk)
                        total_actual += len(chunk)
                        if total_actual > _ZIP_MAX_TOTAL_BYTES:
                            raise ValueError(f"Release ZIP exceeds uncompressed size limit ({_ZIP_MAX_TOTAL_BYTES} bytes)")
                        if entry_actual > 1024 * 1024 and (entry_actual / comp_sz) > _ZIP_MAX_RATIO:
                            raise ValueError(f"ZIP bomb blocked (stream ratio > {_ZIP_MAX_RATIO}x): {rel}")
                        dst_f.write(chunk)

                staged_entries.append((rel, int(info.external_attr or 0)))
                if rel.startswith("src/"):
                    sub_rel = rel[len("src/") :]
                    if Path(sub_rel).suffix.lower() in {".py", ".ts"}:
                        staged_src_code_files.add(sub_rel)

        # Staging succeeded cleanly; apply files to root_dir
        for rel, ext_attr in staged_entries:
            src_staged = stage_root / rel
            target = (root_res / rel).resolve()
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_staged, target)
            if os.name != "nt":
                unix_mode = (ext_attr >> 16) & 0o777
                if rel.endswith(".sh") or (unix_mode & 0o111):
                    os.chmod(target, 0o755)
            if rel.startswith("frontend/dist/assets/"):
                new_frontend_assets.add(target.name)
            extracted += 1

        # Remove .py/.ts files under src/ that were deleted in this release (only when ZIP ships src/ code)
        src_dir = root_res / "src"
        if staged_src_code_files and src_dir.is_dir():
            for old_code in list(src_dir.rglob("*")):
                if not old_code.is_file() or old_code.suffix.lower() not in {".py", ".ts"}:
                    continue
                if "__pycache__" in old_code.parts:
                    continue
                rel_src = old_code.relative_to(src_dir).as_posix()
                if rel_src not in staged_src_code_files:
                    old_code.unlink(missing_ok=True)

    # Remove stale built JS/CSS chunks so old frontend assets don't linger
    assets_dir = root_res / "frontend" / "dist" / "assets"
    if new_frontend_assets and assets_dir.is_dir():
        for old_asset in assets_dir.iterdir():
            if old_asset.is_file() and old_asset.name not in new_frontend_assets:
                old_asset.unlink(missing_ok=True)

    return extracted


def _run_post_update_subprocess(cfg: HarnessConfig, *, install_deps: bool = False) -> tuple[bool, str]:
    py_bin = _venv_python(cfg.root_dir)
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONPATH"] = str(cfg.root_dir)
    cmd = [py_bin, "-m", "src.setup_cli", "--post-update", "--config", str(cfg.config_path)]
    if install_deps:
        cmd.append("--install-deps")
    proc = subprocess.run(
        cmd,
        cwd=str(cfg.root_dir),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        check=False,
        env=env,
    )
    out = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
    return proc.returncode == 0, out.strip()


def _restore_untracked_collisions(repo: Path, bak_dir: Path | None, moved_rels: list[str]) -> None:
    if bak_dir is None or not bak_dir.is_dir():
        return
    for rel in moved_rels:
        src = bak_dir / rel
        dst = (repo / rel).resolve()
        if src.is_file() and dst.is_relative_to(repo.resolve()):
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
    shutil.rmtree(bak_dir, ignore_errors=True)


def apply_safe_github_update(
    cfg: HarnessConfig,
    *,
    target_zip_url: str | None = None,
    expected_sha256: str | None = None,
    locale: str | None = None,
    autostash: bool = False,
) -> dict[str, Any]:
    """Safely update DocVault via git fast-forward or SHA-256-verified Release ZIP with full rollback."""
    loc = resolve_locale(preferred=locale, cfg=cfg)
    repo = cfg.root_dir

    if target_zip_url:
        chk: dict[str, Any] = {
            "ok": True,
            "mode": "release_zip",
            "update_available": True,
            "can_auto_update": True,
            "zip_url": target_zip_url,
            "expected_sha256": expected_sha256 or "",
            "remote_version": "custom-zip",
            "suggest_reanalyze": True,
        }
    else:
        chk = check_github_updates(cfg, fetch=True, locale=loc)
        if not chk.get("ok"):
            return {
                "ok": False,
                "updated": False,
                "backup_path": "",
                "error": chk.get("fetch_error") or chk.get("message") or "Ошибка проверки обновлений.",
            }

    mode = str(chk.get("mode") or "none")
    if mode == "none":
        return {
            "ok": True,
            "updated": False,
            "backup_path": "",
            "schema_version": chk.get("schema_version"),
            "message": str(chk.get("message", "")),
        }

    if mode == "git":
        if chk.get("detached_head"):
            return {
                "ok": False,
                "updated": False,
                "backup_path": "",
                "error": "Репозиторий в состоянии Detached HEAD. Переключитесь на ветку (например git checkout main).",
            }
        if chk.get("dirty_tracked") and not autostash:
            return {
                "ok": False,
                "updated": False,
                "backup_path": "",
                "error": i18n_t("updater_dirty", loc),
            }
        if int(chk.get("commits_ahead") or 0) > 0:
            return {
                "ok": False,
                "updated": False,
                "backup_path": "",
                "error": "В локальной ветке есть неотправленные коммиты (commits_ahead > 0). Автообновление остановлено.",
            }
        if int(chk.get("commits_behind") or 0) == 0:
            from .setup_cli import generate_mcp_configs

            generate_mcp_configs(cfg)
            return {
                "ok": True,
                "updated": False,
                "backup_path": "",
                "schema_version": chk.get("schema_version"),
                "message": i18n_t("updater_up_to_date", loc),
            }

        seal_active_vault_session(cfg, force=False)
        backup_meta = create_pre_update_backup(cfg, tag="pre_update")

        deps_before = _extract_pyproject_deps(repo / "pyproject.toml")
        prev_commit = _git_run(["rev-parse", "HEAD"], repo).stdout.strip()
        old_ver = _read_app_version(repo) or prev_commit[:7]
        branch = str(chk.get("branch") or "main")

        stashed_ref = ""
        untracked_bak_dir: Path | None = None
        moved_untracked: list[str] = []
        if chk.get("dirty_tracked") and autostash:
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            tracked_dirty = _parse_porcelain_paths(
                _git_run(["status", "--porcelain", "--untracked-files=no"], repo).stdout
            )
            if tracked_dirty:
                stash_msg = f"docvault_pre_update_{stamp}"
                st_proc = _git_run(["stash", "push", "-m", stash_msg], repo, timeout=30)
                if st_proc.returncode != 0:
                    return {
                        "ok": False,
                        "updated": False,
                        "backup_path": backup_meta.get("db_backup", ""),
                        "error": f"Не удалось сохранить локальные правки в git stash: {(st_proc.stderr or st_proc.stdout).strip()}",
                    }
                stashed_ref = stash_msg
            upstream = str(chk.get("upstream") or f"origin/{branch}")
            diff_files = [
                f.strip()
                for f in _git_run(["diff", "--name-only", f"HEAD..{upstream}"], repo).stdout.splitlines()
                if f.strip()
            ]
            untracked_collisions = sorted(set(_untracked_code_files(repo)) & set(diff_files))
            if untracked_collisions:
                untracked_bak_dir = cfg.backups_dir / f"untracked_pre_update_{stamp}"
                untracked_bak_dir.mkdir(parents=True, exist_ok=True)
                for rel in untracked_collisions:
                    src_f = (repo / rel).resolve()
                    if src_f.is_file() and src_f.is_relative_to(repo.resolve()):
                        dst_b = untracked_bak_dir / rel
                        dst_b.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(src_f), str(dst_b))
                        moved_untracked.append(rel)

        pull_proc = _git_run(["pull", "--ff-only", "origin", branch], repo, timeout=90)
        if pull_proc.returncode != 0:
            if prev_commit:
                _git_run(["reset", "--hard", prev_commit], repo)
            if stashed_ref:
                _git_run(["stash", "pop"], repo)
            _restore_untracked_collisions(repo, untracked_bak_dir, moved_untracked)
            _restore_db_and_config_backup(cfg, backup_meta)
            return {
                "ok": False,
                "updated": False,
                "rolled_back": True,
                "backup_path": backup_meta.get("db_backup", ""),
                "error": f"git pull --ff-only завершился ошибкой: {(pull_proc.stderr or pull_proc.stdout).strip()}",
            }

        # Ensure config.toml stays preserved and merged with updated config.default.toml
        cfg_bak = Path(str(backup_meta.get("config_backup") or ""))
        if cfg_bak.is_file() and not cfg.config_path.is_file():
            shutil.copy2(cfg_bak, cfg.config_path)
        reloaded_cfg = HarnessConfig.load(cfg.config_path)

        deps_after = _extract_pyproject_deps(repo / "pyproject.toml")
        deps_changed = bool(deps_after and deps_after != deps_before)
        post_ok, post_out = _run_post_update_subprocess(reloaded_cfg, install_deps=deps_changed)
        if not post_ok:
            if prev_commit:
                _git_run(["reset", "--hard", prev_commit], repo)
            if stashed_ref:
                _git_run(["stash", "pop"], repo)
            _restore_untracked_collisions(repo, untracked_bak_dir, moved_untracked)
            _restore_db_and_config_backup(cfg, backup_meta)
            return {
                "ok": False,
                "updated": False,
                "rolled_back": True,
                "backup_path": backup_meta.get("db_backup", ""),
                "error": f"Post-update миграция/проверка не прошла (выполнен откат): {post_out}",
            }

        new_commit = _git_run(["rev-parse", "--short", "HEAD"], repo).stdout.strip()
        mark_restart_required(
            reloaded_cfg,
            from_version=old_ver,
            to_version=new_commit,
            mode="git",
            suggest_reanalyze=bool(chk.get("suggest_reanalyze")),
        )
        stashed_any = bool(stashed_ref or moved_untracked)
        stash_note = f" Локальные правки кода сохранены ({stashed_ref or untracked_bak_dir})." if stashed_any else ""
        return {
            "ok": True,
            "updated": True,
            "mode": "git",
            "new_commit": new_commit,
            "backup_path": backup_meta.get("db_backup", ""),
            "stashed_local_changes": stashed_any,
            "stash_ref": stashed_ref,
            "restart_required": True,
            "suggest_reanalyze": bool(chk.get("suggest_reanalyze")),
            "message": f"Обновлено до {new_commit}. Бэкап сохранён.{stash_note} Перезапустите DocVault для применения нового кода.",
        }

    # Mode B: release_zip
    if not chk.get("update_available"):
        return {
            "ok": True,
            "updated": False,
            "mode": "release_zip",
            "backup_path": "",
            "schema_version": chk.get("schema_version"),
            "message": f"{i18n_t('updater_up_to_date', loc)} ({chk.get('current_version', '')})",
        }

    zip_url = str(chk.get("zip_url") or "")
    sha_hex = str(expected_sha256 or chk.get("expected_sha256") or "").strip().lower()
    if not zip_url or not sha_hex:
        return {
            "ok": False,
            "updated": False,
            "backup_path": "",
            "error": "Для релиза не указан URL архива или SHA-256 контрольная сумма.",
        }

    seal_active_vault_session(cfg, force=False)
    backup_meta = create_pre_update_backup(cfg, tag="pre_update")

    prev_ver = _read_app_version(repo)
    with tempfile.TemporaryDirectory(prefix="dv_update_") as tmp_s:
        tmp_dir = Path(tmp_s)
        snap_dir = tmp_dir / "code_snapshot"
        _snapshot_code_files(repo, snap_dir)
        zip_file = tmp_dir / "release.zip"
        deps_before = _extract_pyproject_deps(repo / "pyproject.toml")

        try:
            _validate_github_download_url(zip_url)
            with httpx.Client(
                timeout=60.0,
                follow_redirects=True,
                event_hooks={"response": [_enforce_github_redirect]},
            ) as client:
                with client.stream("GET", zip_url, headers={"User-Agent": "DocVault-Updater/1.0"}) as r:
                    if getattr(r, "url", None):
                        _validate_github_download_url(str(r.url))
                    if r.status_code != 200:
                        raise RuntimeError(f"Download HTTP {r.status_code}")
                    cl_header = r.headers.get("content-length") if getattr(r, "headers", None) else None
                    if cl_header and cl_header.isdigit() and int(cl_header) > _MAX_RELEASE_ZIP_BYTES:
                        raise ValueError(f"Release ZIP exceeds max allowed size ({_MAX_RELEASE_ZIP_BYTES} bytes)")
                    downloaded = 0
                    with zip_file.open("wb") as out_fh:
                        for chunk in r.iter_bytes(65536):
                            downloaded += len(chunk)
                            if downloaded > _MAX_RELEASE_ZIP_BYTES:
                                raise ValueError(f"Release ZIP exceeds max allowed size ({_MAX_RELEASE_ZIP_BYTES} bytes)")
                            out_fh.write(chunk)
            _safe_extract_release_zip(zip_file, repo, sha_hex)
            cfg_bak = Path(str(backup_meta.get("config_backup") or ""))
            if cfg_bak.is_file() and not cfg.config_path.is_file():
                shutil.copy2(cfg_bak, cfg.config_path)
            reloaded_cfg = HarnessConfig.load(cfg.config_path)
            deps_after = _extract_pyproject_deps(repo / "pyproject.toml")
            deps_changed = bool(deps_after and deps_after != deps_before)
            post_ok, post_out = _run_post_update_subprocess(reloaded_cfg, install_deps=deps_changed)
            if not post_ok:
                raise RuntimeError(f"Post-update failed: {post_out}")
        except Exception as exc:
            _restore_code_snapshot(repo, snap_dir)
            _restore_db_and_config_backup(cfg, backup_meta)
            return {
                "ok": False,
                "updated": False,
                "rolled_back": True,
                "backup_path": backup_meta.get("db_backup", ""),
                "error": f"Ошибка обновления Release ZIP (выполнен откат): {exc}",
            }

    new_version = str(chk.get("remote_version") or _read_app_version(repo))
    suggest_re = bool(chk.get("suggest_reanalyze", True))
    mark_restart_required(
        reloaded_cfg,
        from_version=prev_ver,
        to_version=new_version,
        mode="release_zip",
        suggest_reanalyze=suggest_re,
    )
    return {
        "ok": True,
        "updated": True,
        "mode": "release_zip",
        "new_version": new_version,
        "backup_path": backup_meta.get("db_backup", ""),
        "restart_required": True,
        "suggest_reanalyze": suggest_re,
        "message": f"Релиз {chk.get('remote_version', '')} установлен. Перезапустите DocVault.",
    }


__all__ = [
    "create_pre_update_backup",
    "check_github_updates",
    "apply_safe_github_update",
    "mark_restart_required",
    "get_pending_restart",
    "clear_pending_restart",
    "get_cached_update_status",
    "maybe_background_update_check",
    "_read_app_version",
]
