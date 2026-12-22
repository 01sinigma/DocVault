"""Strict metadata filter AST validator/compiler and search timing tracer."""

from __future__ import annotations

import re
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Iterator

_MAX_FILTER_DEPTH = 6
_MAX_FILTER_CLAUSES = 32
_MAX_IN_ITEMS = 100
_SAFE_ALIAS_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,31}$")
_TAG_TYPE_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
_ALLOWED_LEAF_OPS = frozenset({"eq", "neq", "prefix", "contains", "gt", "gte", "lt", "lte", "in", "exists"})
_ALLOWED_DOC_FIELDS = frozenset(
    {
        "doc_type",
        "topic",
        "doc_date",
        "analysis_status",
        "sender",
        "recipient",
        "extraction_profile",
        "prompt_injection_risk",
        "searchable_pdf_applied",
        "page_count",
    }
)
_DOC_FIELD_MAP: dict[str, str] = {col: col for col in _ALLOWED_DOC_FIELDS}
_NUMERIC_CMP_OPS: dict[str, str] = {"gt": ">", "gte": ">=", "lt": "<", "lte": "<="}


@dataclass
class SearchTrace:
    """Per-request retrieval latency, candidate counts, and routing telemetry."""

    stages: dict[str, float] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)
    routing: dict[str, Any] = field(default_factory=dict)

    @contextmanager
    def stage(self, name: str) -> Iterator[None]:
        t0 = time.perf_counter()
        try:
            yield
        finally:
            self.stages[name] = round((time.perf_counter() - t0) * 1000.0, 2)

    def set_count(self, name: str, val: int) -> None:
        self.counts[name] = int(val)

    def to_dict(self) -> dict[str, Any]:
        return {
            "stages": dict(self.stages),
            "counts": dict(self.counts),
            "routing": dict(self.routing),
        }


def _escape_like(val: str) -> str:
    return val.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _is_scalar(val: Any) -> bool:
    return isinstance(val, (str, int, float, bool))


def _validate_field(raw_field: Any) -> str:
    if not isinstance(raw_field, str):
        raise ValueError("Filter field must be a string")
    fld = raw_field.strip()
    if fld in _ALLOWED_DOC_FIELDS:
        return fld
    if fld.startswith("tag:"):
        tag_type = fld[4:]
        if _TAG_TYPE_RE.match(tag_type):
            return fld
    raise ValueError(f"Unsupported filter field: {raw_field!r}")


def _validate_node(node: Any, depth: int, counter: list[int]) -> dict[str, Any]:
    if depth > _MAX_FILTER_DEPTH:
        raise ValueError(f"Filter nesting exceeds max depth {_MAX_FILTER_DEPTH}")
    if not isinstance(node, dict):
        raise ValueError("Filter node must be a dict")
    counter[0] += 1
    if counter[0] > _MAX_FILTER_CLAUSES:
        raise ValueError(f"Filter exceeds max clauses ({_MAX_FILTER_CLAUSES})")

    op = node.get("operator")
    if not isinstance(op, str):
        raise ValueError("Filter node requires string 'operator'")
    op_l = op.strip().lower()

    if op_l in {"and", "or"}:
        operands = node.get("operands")
        if not isinstance(operands, list) or not operands:
            raise ValueError(f"Logical operator '{op_l}' requires non-empty 'operands' list")
        return {
            "operator": op_l,
            "operands": [_validate_node(child, depth + 1, counter) for child in operands],
        }

    if op_l == "not":
        operand = node.get("operand")
        if not isinstance(operand, dict):
            raise ValueError("Logical operator 'not' requires dict 'operand'")
        return {"operator": "not", "operand": _validate_node(operand, depth + 1, counter)}

    if op_l not in _ALLOWED_LEAF_OPS:
        raise ValueError(f"Unsupported filter operator: {op!r}")

    fld = _validate_field(node.get("field"))

    if op_l == "exists":
        val = node.get("value", True)
        if not isinstance(val, bool):
            raise ValueError("Operator 'exists' requires optional boolean 'value'")
        return {"field": fld, "operator": "exists", "value": val}

    if "value" not in node:
        raise ValueError(f"Operator '{op_l}' requires 'value'")
    val = node["value"]

    if op_l == "in":
        if not isinstance(val, (list, tuple)) or not val:
            raise ValueError("Operator 'in' requires non-empty list 'value'")
        if len(val) > _MAX_IN_ITEMS:
            raise ValueError(f"Operator 'in' exceeds max {_MAX_IN_ITEMS} items")
        clean_items: list[Any] = []
        for item in val:
            if not _is_scalar(item):
                raise ValueError("Operator 'in' items must be scalar values")
            clean_items.append(int(item) if isinstance(item, bool) and fld == "searchable_pdf_applied" else item)
        return {"field": fld, "operator": "in", "value": clean_items}

    if op_l in {"prefix", "contains"}:
        if not isinstance(val, str):
            raise ValueError(f"Operator '{op_l}' requires string 'value'")
        return {"field": fld, "operator": op_l, "value": val}

    if op_l in _NUMERIC_CMP_OPS:
        if isinstance(val, bool) or not isinstance(val, (str, int, float)):
            raise ValueError(f"Operator '{op_l}' requires string or numeric 'value'")
        return {"field": fld, "operator": op_l, "value": val}

    # eq / neq
    if not _is_scalar(val):
        raise ValueError(f"Operator '{op_l}' requires scalar 'value'")
    return {"field": fld, "operator": op_l, "value": val}


def parse_metadata_filter(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    """Validate and normalize a recursive metadata filter AST."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("metadata_filter must be a dict or None")
    return _validate_node(raw, 1, [0])


def _compile_doc_leaf(fld: str, op: str, val: Any, alias: str) -> tuple[str, list[Any]]:
    col = f"{alias}.{_DOC_FIELD_MAP[fld]}"
    if fld == "searchable_pdf_applied" and isinstance(val, bool):
        val = 1 if val else 0

    if op == "exists":
        if fld in {"page_count", "searchable_pdf_applied"}:
            return (f"COALESCE({col}, 0) != 0" if val else f"COALESCE({col}, 0) = 0", [])
        return (f"COALESCE({col}, '') != ''" if val else f"COALESCE({col}, '') = ''", [])

    if op == "eq":
        return (f"{col} = ?", [val])
    if op == "neq":
        return (f"COALESCE({col}, '') != ?", [val])
    if op == "prefix":
        s_val = str(val)
        if fld == "topic":
            base = s_val.rstrip("/")
            if not base:
                return ("1=1", [])
            return (f"({col} = ? OR {col} LIKE ? ESCAPE '\\')", [base, f"{_escape_like(base)}/%"])
        return (f"{col} LIKE ? ESCAPE '\\'", [f"{_escape_like(s_val)}%"])
    if op == "contains":
        return (f"u_lower(COALESCE({col}, '')) LIKE ? ESCAPE '\\'", [f"%{_escape_like(str(val).casefold())}%"])
    if op in _NUMERIC_CMP_OPS:
        sql_op = _NUMERIC_CMP_OPS[op]
        return (f"{col} {sql_op} ?", [val])
    if op == "in":
        items = [1 if (fld == "searchable_pdf_applied" and isinstance(x, bool)) else x for x in val]
        ph = ",".join("?" for _ in items)
        return (f"{col} IN ({ph})", items)
    raise ValueError(f"Unsupported operator: {op!r}")


def _compile_tag_leaf(tag_type: str, op: str, val: Any, alias: str) -> tuple[str, list[Any]]:
    base_where = f"dt.doc_id = {alias}.doc_id AND dt.tag_type = ? AND COALESCE(dt.status, 'auto') != 'rejected'"
    if op == "exists":
        prefix = "EXISTS" if val else "NOT EXISTS"
        return (f"{prefix} (SELECT 1 FROM document_tags dt WHERE {base_where})", [tag_type])

    if op == "eq":
        return (
            f"EXISTS (SELECT 1 FROM document_tags dt WHERE {base_where} AND (dt.normalized_value = ? OR dt.value = ?))",
            [tag_type, str(val), str(val)],
        )
    if op == "neq":
        return (
            f"NOT EXISTS (SELECT 1 FROM document_tags dt WHERE {base_where} AND (dt.normalized_value = ? OR dt.value = ?))",
            [tag_type, str(val), str(val)],
        )
    if op == "prefix":
        pat = f"{_escape_like(str(val))}%"
        return (
            f"EXISTS (SELECT 1 FROM document_tags dt WHERE {base_where} AND "
            f"(dt.normalized_value LIKE ? ESCAPE '\\' OR dt.value LIKE ? ESCAPE '\\'))",
            [tag_type, pat, pat],
        )
    if op == "contains":
        pat = f"%{_escape_like(str(val).casefold())}%"
        return (
            f"EXISTS (SELECT 1 FROM document_tags dt WHERE {base_where} AND "
            f"(u_lower(dt.normalized_value) LIKE ? ESCAPE '\\' OR u_lower(dt.value) LIKE ? ESCAPE '\\'))",
            [tag_type, pat, pat],
        )
    if op in _NUMERIC_CMP_OPS:
        sql_op = _NUMERIC_CMP_OPS[op]
        use_numeric = isinstance(val, (int, float))
        cmp_val: Any = val
        if not use_numeric and tag_type == "money":
            try:
                cmp_val = float(str(val).replace(",", "."))
                use_numeric = True
            except ValueError:
                use_numeric = False
        if use_numeric:
            return (
                f"EXISTS (SELECT 1 FROM document_tags dt WHERE {base_where} "
                f"AND dt.normalized_value != '' "
                f"AND dt.normalized_value GLOB '[0-9.-]*' "
                f"AND dt.normalized_value NOT GLOB '*[^0-9.-]*' "
                f"AND CAST(dt.normalized_value AS REAL) {sql_op} ?)",
                [tag_type, float(cmp_val)],
            )
        return (
            f"EXISTS (SELECT 1 FROM document_tags dt WHERE {base_where} "
            f"AND dt.normalized_value != '' AND dt.normalized_value {sql_op} ?)",
            [tag_type, str(cmp_val)],
        )
    if op == "in":
        str_vals = [str(x) for x in val]
        ph = ",".join("?" for _ in str_vals)
        return (
            f"EXISTS (SELECT 1 FROM document_tags dt WHERE {base_where} "
            f"AND (dt.normalized_value IN ({ph}) OR dt.value IN ({ph})))",
            [tag_type, *str_vals, *str_vals],
        )
    raise ValueError(f"Unsupported operator: {op!r}")


def _compile_node(node: dict[str, Any], alias: str) -> tuple[str, list[Any]]:
    op = node["operator"]
    if op in {"and", "or"}:
        parts: list[str] = []
        params: list[Any] = []
        joiner = f" {op.upper()} "
        for child in node["operands"]:
            sql, p = _compile_node(child, alias)
            parts.append(f"({sql})")
            params.extend(p)
        return (joiner.join(parts), params)
    if op == "not":
        sql, p = _compile_node(node["operand"], alias)
        return (f"NOT ({sql})", p)
    fld = node["field"]
    val = node.get("value")
    if fld.startswith("tag:"):
        return _compile_tag_leaf(fld[4:], op, val, alias)
    return _compile_doc_leaf(fld, op, val, alias)


def compile_filter_sql(ast: dict[str, Any] | None, doc_alias: str = "d") -> tuple[str, list[Any]]:
    """Compile a validated metadata filter AST into parameterized SQL and bound params."""
    if not _SAFE_ALIAS_RE.match(doc_alias):
        raise ValueError(f"Invalid SQL table alias: {doc_alias!r}")
    validated = parse_metadata_filter(ast)
    if validated is None:
        return ("", [])
    return _compile_node(validated, doc_alias)
