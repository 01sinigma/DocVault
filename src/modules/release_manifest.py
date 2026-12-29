"""Module: release_manifest — pipeline version manifest parsing & smart comparison for GitHub Releases."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib  # type: ignore[no-redef]

_MANIFEST_COMMENT_RE = re.compile(r"<!--\s*docvault-pipeline:\s*(\{.*?\})\s*-->", re.DOTALL | re.IGNORECASE)
_VER_CONST_RE = re.compile(
    r"^(SCHEMA_VERSION|PARSE_PIPELINE_VERSION|CHUNK_PIPELINE_VERSION|TAG_RULES_VERSION)\s*=\s*(\d+)",
    re.MULTILINE,
)


def build_version_manifest(root: Path) -> dict[str, Any]:
    """Generate a portable version + pipeline manifest for releases and updater comparisons."""
    version = "0.1.0"
    pp = root / "pyproject.toml"
    if pp.is_file():
        try:
            data = tomllib.loads(pp.read_text(encoding="utf-8"))
            version = str(data.get("project", {}).get("version", "") or version).strip()
        except Exception:
            pass
    vals: dict[str, int] = {}
    for rel in ("src/parser.py", "src/db.py"):
        fp = root / rel
        if fp.is_file():
            try:
                for m in _VER_CONST_RE.finditer(fp.read_text(encoding="utf-8", errors="replace")):
                    vals[m.group(1)] = int(m.group(2))
            except OSError:
                pass
    return {
        "version": version,
        "schema_version": vals.get("SCHEMA_VERSION", 0),
        "parse_version": vals.get("PARSE_PIPELINE_VERSION", 0),
        "chunk_version": vals.get("CHUNK_PIPELINE_VERSION", 0),
        "tag_version": vals.get("TAG_RULES_VERSION", 0),
    }


def parse_pipeline_manifest_from_release(
    release_body: str,
    version_json_data: dict[str, Any] | None = None,
) -> dict[str, int]:
    """Extract normalized pipeline versions from a release JSON asset or HTML comment marker."""
    raw: dict[str, Any] = {}
    if isinstance(version_json_data, dict):
        raw = version_json_data
    elif release_body:
        m = _MANIFEST_COMMENT_RE.search(release_body)
        if m:
            try:
                parsed = json.loads(m.group(1))
                if isinstance(parsed, dict):
                    raw = parsed
            except Exception:
                raw = {}
    if not raw:
        return {}
    key_map = {
        "schema_version": ("schema_version", "schema"),
        "parse_version": ("parse_version", "parse"),
        "chunk_version": ("chunk_version", "chunk"),
        "tag_version": ("tag_version", "tag"),
    }
    out: dict[str, int] = {}
    for canon, aliases in key_map.items():
        for a in aliases:
            if a in raw and str(raw[a]).isdigit():
                out[canon] = int(raw[a])
                break
    return out


def compare_pipeline_manifests(
    local: dict[str, int],
    remote: dict[str, int],
    *,
    is_newer: bool,
) -> tuple[list[str], str, bool]:
    """Compare local vs remote pipeline versions.

    Returns (pipeline_changes, update_kind, suggest_reanalyze).
    """
    if not is_newer:
        return [], "up_to_date", False
    if not remote:
        return [], "unknown_release", True
    changes: list[str] = []
    reanalyze = False
    for k in ("schema_version", "parse_version", "chunk_version", "tag_version"):
        lv = int(local.get(k, 0) or 0)
        rv = int(remote.get(k, 0) or 0)
        if rv > lv:
            changes.append(f"{k}: {lv} -> {rv}")
            if k != "schema_version":
                reanalyze = True
    if changes:
        return changes, "pipeline_upgrade", reanalyze
    return [], "software_only", False
