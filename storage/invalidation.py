"""Auditable invalidation helpers for append-only predictions/observations.

Invalidation never updates or deletes original rows. Marks live in
``prediction_invalidations`` and report/consumer queries exclude marked target
ids while keeping the complete audit trail available.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Mapping, Optional, Set


def _rows(conn: Any, sql: str, params: tuple = ()) -> List[Any]:
    return list(conn.execute(sql, params).fetchall())


def invalidated_ids(conn: Any, target_type: str) -> Set[str]:
    """Return invalidated target ids for ``prediction`` or ``observation``."""
    try:
        rows = _rows(
            conn,
            "SELECT target_id FROM prediction_invalidations WHERE target_type=?",
            (str(target_type),),
        )
    except Exception:
        return set()
    ids: Set[str] = set()
    for row in rows:
        try:
            ids.add(str(row[0]))
        except Exception:
            continue
    return ids


def invalidation_records(conn: Any, target_type: Optional[str] = None,
                         target_ids: Optional[Set[str]] = None) -> List[Dict[str, Any]]:
    """Return invalidation audit records without failing on legacy schemas."""
    try:
        if target_type:
            rows = _rows(
                conn,
                "SELECT * FROM prediction_invalidations WHERE target_type=? ORDER BY id",
                (str(target_type),),
            )
        else:
            rows = _rows(conn, "SELECT * FROM prediction_invalidations ORDER BY id")
    except Exception:
        return []
    out: List[Dict[str, Any]] = []
    for row in rows:
        keys = getattr(row, "keys", None)
        item = {k: row[k] for k in keys()} if callable(keys) else {
            "target_type": row[0], "target_id": row[1],
        }
        if target_ids is not None and str(item.get("target_id")) not in target_ids:
            continue
        try:
            item["evidence"] = json.loads(item.get("evidence_json") or "{}")
        except (TypeError, ValueError):
            item["evidence"] = {}
        out.append(item)
    return out
