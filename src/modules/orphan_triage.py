"""Module: orphan_triage — diagnose unlinked documents and propose candidate graph connections."""

from __future__ import annotations

import re
from typing import Any

import numpy as np

from ..db import deserialize_f32
from .smart_titles import generate_display_title

_WORD_RE = re.compile(r"[A-Za-zА-Яа-яЁё0-9]{4,}")
_STOP_WORDS = frozenset(
    {
        "this", "that", "with", "from", "have", "were", "page", "file", "document", "total", "date",
        "для", "это", "что", "как", "или", "при", "без", "над", "под", "файл", "документ", "страница",
    }
)


def _extract_tokens(text: str) -> set[str]:
    return {w.casefold() for w in _WORD_RE.findall(text or "") if w.casefold() not in _STOP_WORDS}


def analyze_orphan_documents(
    db: Any,
    cfg: Any,
    *,
    limit: int = 100,
    include_standalone: bool = False,
    max_candidates: int = 3,
) -> dict[str, Any]:
    """Find unlinked active documents, diagnose why they are isolated, and rank link candidates."""
    _ = cfg
    with db._connect() as conn:
        docs = [
            dict(r)
            for r in conn.execute(
                """
                SELECT doc_id, filename, original_filename, COALESCE(display_title, '') AS display_title,
                       COALESCE(is_standalone, 0) AS is_standalone, topic, summary, subject,
                       doc_type, doc_date, page_count, analysis_status, centroid_blob, updated_at
                FROM documents
                WHERE COALESCE(deleted_at, '') = ''
                ORDER BY updated_at DESC
                """
            ).fetchall()
        ]
        linked_ids: set[str] = set()
        for r in conn.execute(
            """
            SELECT source_doc_id, target_doc_id
            FROM relations
            WHERE COALESCE(status, 'auto') IN ('verified', 'auto')
            """
        ).fetchall():
            linked_ids.add(str(r["source_doc_id"]))
            linked_ids.add(str(r["target_doc_id"]))

        chars_by_doc: dict[str, int] = {}
        for r in conn.execute(
            "SELECT doc_id, SUM(LENGTH(COALESCE(text, ''))) AS c FROM pages GROUP BY doc_id"
        ).fetchall():
            chars_by_doc[str(r["doc_id"])] = int(r["c"] or 0)

    # Precompute vectors, inverted token index, topic buckets, and display titles once
    doc_by_idx = docs
    doc_vecs_raw: dict[int, np.ndarray] = {}
    doc_tokens: list[set[str]] = []
    doc_titles: list[str] = []
    token_to_docs: dict[str, list[int]] = {}
    topic_to_docs: dict[str, list[int]] = {}
    dim_counts: dict[int, int] = {}

    for idx, d in enumerate(doc_by_idx):
        blob = d.get("centroid_blob")
        if blob:
            try:
                v = deserialize_f32(blob)
                norm = float(np.linalg.norm(v))
                if norm > 1e-6:
                    nv = (v / norm).astype(np.float32)
                    doc_vecs_raw[idx] = nv
                    dim_counts[nv.size] = dim_counts.get(nv.size, 0) + 1
            except Exception:
                pass
        toks = _extract_tokens(f"{d.get('filename', '')} {d.get('summary', '')} {d.get('subject', '')}")
        doc_tokens.append(toks)
        for tok in toks:
            token_to_docs.setdefault(tok, []).append(idx)
        tp = str(d.get("topic") or "")
        if tp and tp != "Без_темы":
            topic_to_docs.setdefault(tp, []).append(idx)
        title = str(d.get("display_title") or "").strip()
        if not title:
            title = generate_display_title(
                filename=str(d.get("filename") or ""),
                original_filename=str(d.get("original_filename") or ""),
                doc_type=str(d.get("doc_type") or ""),
                topic=tp,
                summary=str(d.get("summary") or ""),
                subject=str(d.get("subject") or ""),
            )
        doc_titles.append(title)

    # Single vectorized cosine similarity matrix over common centroid dimension
    vec_row_by_doc: dict[int, int] = {}
    vec_doc_indices: list[int] = []
    sim_matrix: np.ndarray | None = None
    if dim_counts:
        common_dim = max(dim_counts.items(), key=lambda kv: kv[1])[0]
        rows_list: list[np.ndarray] = []
        for idx, nv in doc_vecs_raw.items():
            if nv.size == common_dim:
                vec_row_by_doc[idx] = len(vec_doc_indices)
                vec_doc_indices.append(idx)
                rows_list.append(nv)
        if len(rows_list) >= 2:
            mat = np.vstack(rows_list)
            sim_matrix = mat @ mat.T

    standalone_count = 0
    breakdown: dict[str, int] = {
        "empty_or_low_text": 0,
        "has_link_candidates": 0,
        "unreviewed_raw": 0,
        "standalone_candidate": 0,
    }
    all_orphan_items: list[dict[str, Any]] = []
    eff_max_cands = max(1, int(max_candidates))

    for idx, d in enumerate(doc_by_idx):
        did = str(d["doc_id"])
        if did in linked_ids:
            continue
        is_sa = bool(int(d.get("is_standalone") or 0))
        if is_sa:
            standalone_count += 1
            if not include_standalone:
                continue

        chars = chars_by_doc.get(did, 0) + len(str(d.get("summary") or ""))
        pages = int(d.get("page_count") or 0)
        astatus = str(d.get("analysis_status") or "raw")
        toks_a = doc_tokens[idx]
        topic_a = str(d.get("topic") or "")

        cand_scores: dict[int, tuple[float, str]] = {}

        # 1. Vectorized semantic matches (cos >= 0.45)
        if sim_matrix is not None and idx in vec_row_by_doc:
            row_i = vec_row_by_doc[idx]
            row_sims = sim_matrix[row_i]
            above = np.where(row_sims >= 0.45)[0]
            for col_j in above:
                other_idx = vec_doc_indices[int(col_j)]
                if other_idx == idx:
                    continue
                sc = round(float(row_sims[int(col_j)]), 3)
                cand_scores[other_idx] = (sc, "semantic")

        # 2. Inverted-index lexical matches (>= 2 shared tokens)
        if toks_a:
            shared_counts: dict[int, int] = {}
            for tok in toks_a:
                postings = token_to_docs.get(tok)
                if not postings or len(postings) > 500:
                    continue
                for other_idx in postings:
                    if other_idx != idx:
                        shared_counts[other_idx] = shared_counts.get(other_idx, 0) + 1
            for other_idx, cnt in shared_counts.items():
                if cnt < 2:
                    continue
                toks_b = doc_tokens[other_idx]
                jac = cnt / max(1, min(len(toks_a), len(toks_b)))
                lex_score = round(min(0.92, 0.42 + 0.5 * jac), 3)
                prev = cand_scores.get(other_idx)
                if prev is None or lex_score > prev[0]:
                    shared = sorted(toks_a & toks_b)[:3]
                    cand_scores[other_idx] = (lex_score, f"keywords: {', '.join(shared)}")

        # 3. Same-folder fallback (capped to avoid quadratic blowup in huge folders)
        if topic_a and topic_a != "Без_темы":
            for other_idx in topic_to_docs.get(topic_a, [])[:64]:
                if other_idx == idx:
                    continue
                prev = cand_scores.get(other_idx)
                if prev is None or prev[0] < 0.45:
                    cand_scores[other_idx] = (0.46, "same_folder")

        cand_list = [
            {
                "doc_id": str(doc_by_idx[o_idx]["doc_id"]),
                "filename": str(doc_by_idx[o_idx].get("filename") or ""),
                "display_title": doc_titles[o_idx],
                "topic": str(doc_by_idx[o_idx].get("topic") or ""),
                "score": sc,
                "reason": rsn,
            }
            for o_idx, (sc, rsn) in cand_scores.items()
            if sc >= 0.45
        ]
        cand_list.sort(key=lambda x: (-float(x["score"]), x["filename"]))
        top_cands = cand_list[:eff_max_cands]

        if chars < 40 or pages == 0:
            diagnosis = "empty_or_low_text"
        elif top_cands and float(top_cands[0]["score"]) >= 0.50:
            diagnosis = "has_link_candidates"
        elif astatus != "verified_agent":
            diagnosis = "unreviewed_raw"
        else:
            diagnosis = "standalone_candidate"

        breakdown[diagnosis] = breakdown.get(diagnosis, 0) + 1
        all_orphan_items.append(
            {
                "doc_id": did,
                "filename": str(d.get("filename") or ""),
                "display_title": doc_titles[idx],
                "topic": topic_a,
                "doc_date": str(d.get("doc_date") or ""),
                "page_count": pages,
                "chars_count": chars,
                "analysis_status": astatus,
                "is_standalone": is_sa,
                "diagnosis": diagnosis,
                "candidates": top_cands,
            }
        )

    eff_limit = max(1, int(limit))
    return {
        "ok": True,
        "total_orphans": len(all_orphan_items),
        "standalone_count": standalone_count,
        "breakdown": breakdown,
        "items": all_orphan_items[:eff_limit],
    }
