"""Dual-mode safe auto-updater (git fast-forward & SHA-256 verified Release ZIP) with rollback."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

from .config import HarnessConfig, normalize_folder_path
from .i18n import resolve_locale
from .i18n import t as i18n_t
from .crypto_vault import (
    VaultKeyError,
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
)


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


def _read_app_version(root: Path) -> str:
    pp = root / "pyproject.toml"
    if pp.is_file():
        try:
            data = tomllib.loads(pp.read_text(encoding="utf-8"))
            ver = str(data.get("project", {}).get("version", "") or "").strip()
            if ver:
                return ver
        except Exception:
            pass
    ver_json = root / ".docvault_version.json"
    if ver_json.is_file():
        try:
            data = json.loads(ver_json.read_text(encoding="utf-8") or "{}")
            ver = str(data.get("version", "") or "").strip()
            if ver:
                return ver
        except Exception:
            pass
    return "0.1.0"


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
        elif enc_db.is_file():
            backup_file = cfg.backups_dir / f"{prefix}_{stamp}.db.enc"
            shutil.copy2(enc_db, backup_file)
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

    meta = {
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "tag": prefix,
        "version": _read_app_version(cfg.root_dir),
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
    with httpx.Client(timeout=10.0, follow_redirects=True) as client:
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
            cs_resp = client.get(str(checksum_asset["browser_download_url"]), headers=headers)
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
            m = re.search(r"sha256[:\s`]+([0-9a-fA-F]{64})", body_txt)
            if m:
                sha256_hex = m.group(1).lower()

        body_lines = [ln.strip() for ln in str(data.get("body") or "").splitlines() if ln.strip()][:10]
        return {
            "tag_name": tag_name,
            "zip_url": zip_url,
            "zip_name": zip_name,
            "sha256": sha256_hex,
            "changelog": body_lines,
            "html_url": str(data.get("html_url") or ""),
        }


def _relocalize_cached_update(cached: dict[str, Any], loc: str, **overrides: Any) -> dict[str, Any]:
    out = {**cached, **overrides}
    if cached.get("locale") != loc:
        out["locale"] = loc
        if cached.get("update_available"):
            out["message"] = i18n_t("updater_available", loc)
        elif cached.get("ok") and not cached.get("detached_head") and int(cached.get("commits_ahead") or 0) == 0 and cached.get("has_remote", True):
            out["message"] = i18n_t("updater_up_to_date", loc)
    return out


def check_github_updates(cfg: HarnessConfig, *, fetch: bool = True, locale: str | None = None) -> dict[str, Any]:
    """Check updates via Git (fast-forward) or GitHub Releases (portable ZIP + SHA-256)."""
    loc = resolve_locale(preferred=locale, cfg=cfg)
    repo = cfg.root_dir
    schema_ver, vault_locked = _read_schema_version_safe(cfg)
    current_version = _read_app_version(repo)
    cache_file = cfg.logs_dir / "update_check.json"

    cached: dict[str, Any] = {}
    if cache_file.is_file():
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8") or "{}")
        except Exception:
            cached = {}

    has_git = (repo / ".git").exists() and shutil.which("git") is not None
    if has_git:
        inside = _git_run(["rev-parse", "--is-inside-work-tree"], repo)
        has_git = inside.returncode == 0 and inside.stdout.strip().lower() == "true"

    if has_git:
        branch = _git_run(["rev-parse", "--abbrev-ref", "HEAD"], repo).stdout.strip() or "HEAD"
        detached_head = branch == "HEAD"
        commit = _git_run(["rev-parse", "--short", "HEAD"], repo).stdout.strip()
        dirty_lines = [
            ln for ln in _git_run(["status", "--porcelain", "--untracked-files=no"], repo).stdout.splitlines() if ln.strip()
        ]
        dirty_tracked = len(dirty_lines) > 0
        remote_url = _git_run(["remote", "get-url", "origin"], repo).stdout.strip()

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
                "current_commit": commit,
                "remote_commit": "",
                "dirty_tracked": dirty_tracked,
                "update_available": False,
                "can_auto_update": False,
                "commits_behind": 0,
                "commits_ahead": 0,
                "changelog": [],
                "suggest_reanalyze": False,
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
                    fetch_err = (p.stderr or p.stdout or "git fetch failed").strip()
            except Exception as exc:
                fetch_ok = False
                fetch_err = str(exc)
        elif cached.get("checked_at") and cached.get("mode") == "git":
            try:
                prev_dt = datetime.fromisoformat(str(cached["checked_at"]))
                age_sec = (datetime.now(timezone.utc) - prev_dt).total_seconds()
                if age_sec < 86400 and cached.get("current_commit") == commit:
                    return _relocalize_cached_update(cached, loc, schema_version=schema_ver, current_version=current_version)
            except Exception:
                pass

        upstream = _resolve_git_upstream(repo, branch, detached_head)
        commits_behind = 0
        commits_ahead = 0
        remote_commit = ""
        changelog: list[str] = []
        suggest_reanalyze = False
        if upstream:
            remote_commit = _git_run(["rev-parse", "--short", upstream], repo).stdout.strip()
            b_proc = _git_run(["rev-list", "--count", f"HEAD..{upstream}"], repo)
            a_proc = _git_run(["rev-list", "--count", f"{upstream}..HEAD"], repo)
            if b_proc.returncode == 0 and b_proc.stdout.strip().isdigit():
                commits_behind = int(b_proc.stdout.strip())
            if a_proc.returncode == 0 and a_proc.stdout.strip().isdigit():
                commits_ahead = int(a_proc.stdout.strip())
            if commits_behind > 0:
                log_out = _git_run(["log", "--oneline", "-n", "10", f"HEAD..{upstream}"], repo).stdout.splitlines()
                changelog = [ln.strip() for ln in log_out if ln.strip()]
                diff_files = _git_run(["diff", "--name-only", f"HEAD..{upstream}"], repo).stdout.splitlines()
                suggest_reanalyze = any(f.strip() in {"src/parser.py", "src/db.py"} for f in diff_files)

        can_auto = bool(fetch_ok and not detached_head and not dirty_tracked and commits_ahead == 0 and upstream)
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
            "current_commit": commit,
            "remote_commit": remote_commit,
            "dirty_tracked": dirty_tracked,
            "update_available": bool(fetch_ok and commits_behind > 0),
            "can_auto_update": can_auto,
            "commits_behind": commits_behind,
            "commits_ahead": commits_ahead,
            "changelog": changelog,
            "suggest_reanalyze": suggest_reanalyze,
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
            "schema_version": schema_ver,
            "vault_locked": vault_locked,
            "fetch_error": "",
            "error": "",
            "message": i18n_t("updater_disabled", loc),
        }

    if not fetch and cached.get("mode") == "release_zip" and cached.get("current_version") == current_version:
        return _relocalize_cached_update(cached, loc, schema_version=schema_ver)

    if not fetch:
        return {
            "ok": True,
            "mode": "release_zip",
            "has_git": False,
            "has_remote": True,
            "github_repo": slug,
            "current_version": current_version,
            "update_available": False,
            "can_auto_update": False,
            "commits_behind": 0,
            "changelog": [],
            "schema_version": schema_ver,
            "vault_locked": vault_locked,
            "fetch_error": "",
            "error": "",
            "locale": loc,
            "message": i18n_t("updater_up_to_date", loc),
        }

    try:
        rel = _parse_github_release(slug)
    except Exception as exc:
        err = str(exc)
        return {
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
            "schema_version": schema_ver,
            "vault_locked": vault_locked,
            "fetch_error": err,
            "error": err,
            "locale": loc,
            "message": f"Failed to check GitHub Releases ({slug}): {err}",
        }

    remote_tag = rel["tag_name"]
    is_newer = bool(remote_tag and _semver_tuple(remote_tag) > _semver_tuple(current_version))
    has_sha = bool(rel.get("sha256"))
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
        "update_available": is_newer,
        "can_auto_update": is_newer and has_sha,
        "commits_behind": 1 if is_newer else 0,
        "changelog": rel["changelog"],
        "suggest_reanalyze": is_newer,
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
    for rel_dir in ("src", "frontend/dist", ".agents"):
        src_d = root / rel_dir
        if src_d.is_dir():
            shutil.copytree(src_d, snap_dir / rel_dir, dirs_exist_ok=True)
    for fname in _ALLOWED_ZIP_ROOT_FILES:
        f = root / fname
        if f.is_file():
            shutil.copy2(f, snap_dir / fname)


def _restore_code_snapshot(root: Path, snap_dir: Path) -> None:
    for rel_dir in ("src", "frontend/dist", ".agents"):
        snap_d = snap_dir / rel_dir
        dst_d = root / rel_dir
        if snap_d.is_dir():
            if dst_d.exists():
                shutil.rmtree(dst_d, ignore_errors=True)
            shutil.copytree(snap_d, dst_d, dirs_exist_ok=True)
    for fname in _ALLOWED_ZIP_ROOT_FILES:
        sf = snap_dir / fname
        if sf.is_file():
            shutil.copy2(sf, root / fname)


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
        if passphrase:
            raw_bytes = decrypt_bytes(db_bak.read_bytes(), passphrase, kind="sqlite_backup")
            sess = get_active_vault_session(cfg)
            if sess is not None:
                sess.replace_from_raw_bytes(raw_bytes)
            else:
                enc_db = cfg.db_path.with_name(cfg.db_path.name + ".enc")
                enc_db.write_bytes(encrypt_bytes(raw_bytes, passphrase, kind="sqlite_db"))
    elif db_bak.name.endswith(".db"):
        shutil.copy2(db_bak, cfg.db_path)


def _safe_extract_release_zip(zip_path: Path, root_dir: Path, expected_sha256: str) -> int:
    digest = hashlib.sha256()
    with zip_path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    actual_sha = digest.hexdigest().lower()
    if not expected_sha256 or actual_sha != expected_sha256.strip().lower():
        raise ValueError(f"SHA-256 контрольная сумма релиза не совпала (expected={expected_sha256}, actual={actual_sha})")

    root_res = root_dir.resolve()
    extracted = 0
    new_frontend_assets: set[str] = set()

    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = [i for i in zf.infolist() if not i.is_dir()]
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
            target = (root_res / rel).resolve()
            if not target.is_relative_to(root_res):
                raise ValueError(f"Zip-Slip target escaped root_dir: {rel}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src_f, target.open("wb") as dst_f:
                shutil.copyfileobj(src_f, dst_f)
            if rel.startswith("frontend/dist/assets/"):
                new_frontend_assets.add(target.name)
            extracted += 1

    # Remove stale built JS/CSS chunks so old frontend assets don't linger
    assets_dir = root_res / "frontend" / "dist" / "assets"
    if new_frontend_assets and assets_dir.is_dir():
        for old_asset in assets_dir.iterdir():
            if old_asset.is_file() and old_asset.name not in new_frontend_assets:
                old_asset.unlink(missing_ok=True)

    return extracted


def _run_post_update_subprocess(cfg: HarnessConfig) -> tuple[bool, str]:
    py_bin = _venv_python(cfg.root_dir)
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONPATH"] = str(cfg.root_dir)
    proc = subprocess.run(
        [py_bin, "-m", "src.setup_cli", "--post-update", "--config", str(cfg.config_path)],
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


def apply_safe_github_update(
    cfg: HarnessConfig,
    *,
    target_zip_url: str | None = None,
    expected_sha256: str | None = None,
    locale: str | None = None,
) -> dict[str, Any]:
    """Safely update DocVault via git fast-forward or SHA-256-verified Release ZIP with full rollback."""
    loc = resolve_locale(preferred=locale, cfg=cfg)
    repo = cfg.root_dir
    seal_active_vault_session(cfg, force=False)
    backup_meta = create_pre_update_backup(cfg, tag="pre_update")

    if target_zip_url:
        chk: dict[str, Any] = {
            "ok": True,
            "mode": "release_zip",
            "update_available": True,
            "can_auto_update": True,
            "zip_url": target_zip_url,
            "expected_sha256": expected_sha256 or "",
            "remote_version": "custom-zip",
        }
    else:
        chk = check_github_updates(cfg, fetch=True, locale=loc)
        if not chk.get("ok"):
            return {
                "ok": False,
                "updated": False,
                "backup_path": backup_meta.get("db_backup", ""),
                "error": chk.get("fetch_error") or chk.get("message") or "Ошибка проверки обновлений.",
            }

    mode = str(chk.get("mode") or "none")
    if mode == "none":
        return {
            "ok": True,
            "updated": False,
            "backup_path": backup_meta.get("db_backup", ""),
            "schema_version": chk.get("schema_version"),
            "message": f"Создан резервный снимок БД. {chk.get('message', '')}",
        }

    if mode == "git":
        if chk.get("detached_head"):
            return {
                "ok": False,
                "updated": False,
                "backup_path": backup_meta.get("db_backup", ""),
                "error": "Репозиторий в состоянии Detached HEAD. Переключитесь на ветку (например git checkout main).",
            }
        if chk.get("dirty_tracked"):
            return {
                "ok": False,
                "updated": False,
                "backup_path": backup_meta.get("db_backup", ""),
                "error": i18n_t("updater_dirty", loc),
            }
        if int(chk.get("commits_ahead") or 0) > 0:
            return {
                "ok": False,
                "updated": False,
                "backup_path": backup_meta.get("db_backup", ""),
                "error": "В локальной ветке есть неотправленные коммиты (commits_ahead > 0). Автообновление остановлено.",
            }
        if int(chk.get("commits_behind") or 0) == 0:
            from .setup_cli import generate_mcp_configs

            generate_mcp_configs(cfg)
            return {
                "ok": True,
                "updated": False,
                "backup_path": backup_meta.get("db_backup", ""),
                "schema_version": chk.get("schema_version"),
                "message": i18n_t("updater_up_to_date", loc),
            }

        prev_commit = _git_run(["rev-parse", "HEAD"], repo).stdout.strip()
        branch = str(chk.get("branch") or "main")
        pull_proc = _git_run(["pull", "--ff-only", "origin", branch], repo, timeout=90)
        if pull_proc.returncode != 0:
            if prev_commit:
                _git_run(["reset", "--hard", prev_commit], repo)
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

        post_ok, post_out = _run_post_update_subprocess(reloaded_cfg)
        if not post_ok:
            if prev_commit:
                _git_run(["reset", "--hard", prev_commit], repo)
            _restore_db_and_config_backup(cfg, backup_meta)
            return {
                "ok": False,
                "updated": False,
                "rolled_back": True,
                "backup_path": backup_meta.get("db_backup", ""),
                "error": f"Post-update миграция/проверка не прошла (выполнен откат): {post_out}",
            }

        new_commit = _git_run(["rev-parse", "--short", "HEAD"], repo).stdout.strip()
        return {
            "ok": True,
            "updated": True,
            "mode": "git",
            "new_commit": new_commit,
            "backup_path": backup_meta.get("db_backup", ""),
            "restart_required": True,
            "suggest_reanalyze": bool(chk.get("suggest_reanalyze")),
            "message": f"Обновлено до {new_commit}. Бэкап сохранён. Перезапустите DocVault для применения нового кода.",
        }

    # Mode B: release_zip
    if not chk.get("update_available"):
        return {
            "ok": True,
            "updated": False,
            "mode": "release_zip",
            "backup_path": backup_meta.get("db_backup", ""),
            "schema_version": chk.get("schema_version"),
            "message": f"{i18n_t('updater_up_to_date', loc)} ({chk.get('current_version', '')})",
        }

    zip_url = str(chk.get("zip_url") or "")
    sha_hex = str(expected_sha256 or chk.get("expected_sha256") or "").strip().lower()
    if not zip_url or not sha_hex:
        return {
            "ok": False,
            "updated": False,
            "backup_path": backup_meta.get("db_backup", ""),
            "error": "Для релиза не указан URL архива или SHA-256 контрольная сумма.",
        }

    with tempfile.TemporaryDirectory(prefix="dv_update_") as tmp_s:
        tmp_dir = Path(tmp_s)
        snap_dir = tmp_dir / "code_snapshot"
        _snapshot_code_files(repo, snap_dir)
        zip_file = tmp_dir / "release.zip"

        try:
            with httpx.Client(timeout=60.0, follow_redirects=True) as client:
                with client.stream("GET", zip_url, headers={"User-Agent": "DocVault-Updater/1.0"}) as r:
                    if r.status_code != 200:
                        raise RuntimeError(f"Download HTTP {r.status_code}")
                    with zip_file.open("wb") as out_fh:
                        for chunk in r.iter_bytes(65536):
                            out_fh.write(chunk)
            _safe_extract_release_zip(zip_file, repo, sha_hex)
            cfg_bak = Path(str(backup_meta.get("config_backup") or ""))
            if cfg_bak.is_file():
                shutil.copy2(cfg_bak, cfg.config_path)
            reloaded_cfg = HarnessConfig.load(cfg.config_path)
            post_ok, post_out = _run_post_update_subprocess(reloaded_cfg)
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

    return {
        "ok": True,
        "updated": True,
        "mode": "release_zip",
        "new_version": str(chk.get("remote_version") or _read_app_version(repo)),
        "backup_path": backup_meta.get("db_backup", ""),
        "restart_required": True,
        "suggest_reanalyze": True,
        "message": f"Релиз {chk.get('remote_version', '')} установлен. Перезапустите DocVault.",
    }


__all__ = [
    "create_pre_update_backup",
    "check_github_updates",
    "apply_safe_github_update",
]
