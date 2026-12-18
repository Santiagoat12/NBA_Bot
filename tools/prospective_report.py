"""Read-only prospective readiness and M0/M1/M2 comparison report.

The report opens a SQLite copy in read-only mode (``mode=ro`` plus
``PRAGMA query_only=ON``) and never writes to the database.  It reports the
prospective experiment state, confirmed-result coverage, R8 compliance,
lineage gaps, reject-reason funnel, sample sufficiency and a paired comparison
between three models on the same observations:

* M0: no-vig market probability at issue (only with two-way evidence).
* M1: expanding historical average of prior R8-confirmed results for the same
  market/side, confirmed strictly before the prediction's ``issued_at``.
* M2: frozen model probability recorded at issue (``p_model``); never rebuilt.

All metrics on the primary comparison use the same paired observations.
Bootstrap confidence intervals resample whole matches (``match_key``) because
multiple props from one match are correlated.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import re
import sqlite3
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import quote

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import config

REPORT_VERSION = "1.1"
REQUIRED_LINEAGE_ROLES = (
    "colombia_raw_provider",
    "colombia_market_input",
    "player_stats",
    "team_metrics",
    "player_std",
    "injuries",
    "b2b",
    "analysis_context",
)
LINEAGE_CLASSIFICATIONS = {
    "complete_verifiable": "Linaje completo verificable",
    "partial": "Linaje parcial",
    "insufficient_evidence": "Sin evidencia suficiente para reconstrucción",
}
DEFAULT_N_BINS = 10
DEFAULT_BOOTSTRAP_SAMPLES = 1000
DEFAULT_SEED = 430
POLICY_MIN_RESULTS = int(getattr(config, "PAPER_TARGET_CALIBRATION_TOTAL", 250))
# Matches the policy gate in models/validation.py (>= 14 match days, >= 98% coverage).
POLICY_MIN_MATCH_DAYS = 14
POLICY_MIN_COVERAGE_PCT = 98.0
MATURED_HOURS = 6

KNOWN_MARKETS = (
    "player_points",
    "player_rebounds",
    "player_assists",
    "player_threes",
    "player_pra",
    "player_pr",
    "player_pa",
    "player_ra",
)
SIDE_ORDER = ("over", "under")
TIER_ORDER = ("A", "B", "C")

MATCH_KEY_RE = re.compile(r"^[A-Za-z0-9]+_vs_[A-Za-z0-9]+_\d{4}-\d{2}-\d{2}$")
FINAL_RESULTS = ("WON", "LOST", "VOID", "EXCLUDED")
RESULTS_SOURCES = ("NBA", "ESPN")
OBSERVATIONAL_REASONS = frozenset({
    "observational", "needs_review", "one_sided", "not_bettable",
    "paper_signal", "review_blocked", "review",
})
REASON_CATEGORIES = {
    "schedule_conflict": "schedule_conflict",
    "no_stats_match": "missing_data",
    "no_player_stat": "missing_data",
    "insufficient_game_logs": "missing_data",
    "no_two_way_market": "no_valid_line_or_odds",
    "one_sided": "no_valid_line_or_odds",
    "projection_zero": "missing_data",
    "team_mismatch": "missing_data",
    "player_out": "player_availability",
    "no_tier": "model_threshold",
    "edge_non_positive": "model_threshold",
    "below_threshold": "model_threshold",
    "needs_review": "model_review",
    "live": "timing",
    "kelly_below_min": "risk_limit",
    "exposure_limit": "risk_limit",
    "risk_limit": "risk_limit",
}


# ---------------------------------------------------------------------------
# Basic helpers
# ---------------------------------------------------------------------------

def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_ts(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _finite_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _prob(value: Any) -> Optional[float]:
    number = _finite_float(value)
    if number is None or not 0.0 < number < 1.0:
        return None
    return number


def _json_loads(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, name: str) -> set[str]:
    if not _table_exists(conn, name):
        return set()
    return {row[1] for row in conn.execute(f"PRAGMA table_info({name})").fetchall()}


def _trigger_names(conn: sqlite3.Connection) -> set[str]:
    return {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger'"
        ).fetchall()
    }


def _match_day(match_key: Any, start_time: Any = None) -> Optional[str]:
    key = str(match_key or "")
    if "_" in key:
        suffix = key.rsplit("_", 1)[-1]
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", suffix):
            return suffix
    ts = _parse_ts(start_time)
    return ts.date().isoformat() if ts else None


def _remove_vig_two_way(odds_a: float, odds_b: float) -> Tuple[float, float]:
    """Power devig matching models/hybrid_engine.py::remove_vig_two_way."""
    pa, pb = 1.0 / odds_a, 1.0 / odds_b
    total = pa + pb
    if total <= 0 or pa <= 0 or pb <= 0:
        return 0.5, 0.5
    if abs(total - 1.0) <= 1e-9 or pa >= 1.0 or pb >= 1.0:
        return pa / total, pb / total
    lo, hi = (1.0, 50.0) if total > 1.0 else (0.05, 1.0)
    for _ in range(100):
        mid = (lo + hi) / 2.0
        value = pa ** mid + pb ** mid - 1.0
        if total > 1.0:
            if value > 0:
                lo = mid
            else:
                hi = mid
        else:
            if value > 0:
                hi = mid
            else:
                lo = mid
    k = (lo + hi) / 2.0
    qa, qb = pa ** k, pb ** k
    qtot = qa + qb
    return (qa / qtot, qb / qtot) if qtot > 0 else (pa / total, pb / total)


def _percentile(sorted_values: Sequence[float], pct: float) -> float:
    if not sorted_values:
        raise ValueError("empty sample")
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    rank = (len(sorted_values) - 1) * pct / 100.0
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return float(sorted_values[lo])
    frac = rank - lo
    return float(sorted_values[lo] * (1 - frac) + sorted_values[hi] * frac)


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------

def _brier(probs: Sequence[float], ys: Sequence[float]) -> Optional[float]:
    if not probs:
        return None
    return sum((p - y) ** 2 for p, y in zip(probs, ys)) / len(probs)


def _log_loss(probs: Sequence[float], ys: Sequence[float]) -> Optional[float]:
    if not probs:
        return None
    eps = 1e-6
    total = 0.0
    for p, y in zip(probs, ys):
        q = min(1.0 - eps, max(eps, p))
        total += -(y * math.log(q) + (1 - y) * math.log(1 - q))
    return total / len(probs)


def _calibration_bins(
    probs: Sequence[float], ys: Sequence[float], n_bins: int
) -> List[Dict[str, Any]]:
    n_bins = max(1, int(n_bins))
    edges = [i / n_bins for i in range(n_bins + 1)]
    bins: List[Dict[str, Any]] = []
    total = len(probs)
    for i in range(n_bins):
        lo, hi = edges[i], edges[i + 1]
        bucket = [
            (p, y) for p, y in zip(probs, ys)
            if (lo <= p <= hi if i == n_bins - 1 else lo <= p < hi)
        ]
        n = len(bucket)
        pred = sum(p for p, _ in bucket) / n if n else 0.0
        obs = sum(y for _, y in bucket) / n if n else 0.0
        bins.append({
            "bin": f"{lo:.2f}-{hi:.2f}",
            "lo": round(lo, 6),
            "hi": round(hi, 6),
            "n": n,
            "weight": round(n / total, 6) if total else 0.0,
            "predicted_mean": pred,
            "observed_rate": obs,
            "gap": abs(pred - obs) if n else 0.0,
        })
    return bins


def _ece(probs: Sequence[float], ys: Sequence[float], n_bins: int) -> Optional[float]:
    if not probs:
        return None
    bins = _calibration_bins(probs, ys, n_bins)
    total = sum(b["n"] for b in bins)
    if not total:
        return None
    return sum((b["n"] / total) * b["gap"] for b in bins)


def _sharpness(probs: Sequence[float]) -> Optional[Dict[str, Any]]:
    if not probs:
        return None
    mean_p = sum(probs) / len(probs)
    std_p = statistics.pstdev(probs) if len(probs) > 1 else 0.0
    return {
        "mean_probability": mean_p,
        "mean_abs_deviation_from_0_5": sum(abs(p - 0.5) for p in probs) / len(probs),
        "std_probability": std_p,
        "min_probability": min(probs),
        "max_probability": max(probs),
        "probability_deciles": _calibration_bins(probs, [0.0] * len(probs), 10),
    }


def _extract_interval(row: Mapping[str, Any], payload: Mapping[str, Any]):
    for low_key, high_key in (
        ("p05", "p95"),
        ("projection_p05", "projection_p95"),
        ("stat_p05", "stat_p95"),
        ("interval_p05", "interval_p95"),
    ):
        for source in (payload, row):
            low = _finite_float(source.get(low_key))
            high = _finite_float(source.get(high_key))
            if low is not None and high is not None and low <= high:
                return low, high, "explicit"
    center = None
    for key in ("projection", "base_projection"):
        center = _finite_float(payload.get(key))
        if center is not None:
            break
    std = _finite_float(payload.get("std"))
    if center is not None and std is not None and std >= 0:
        return max(0.0, center - 1.6448536269514722 * std), center + 1.6448536269514722 * std, "approximation"
    return None


def _interval_coverage(rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    explicit = {"n": 0, "covered": 0, "missing_interval_or_actual": 0}
    approximation = {"n": 0, "covered": 0, "missing_interval_or_actual": 0}
    for row in rows:
        actual = _finite_float(row.get("actual_value"))
        interval = _extract_interval(row, row.get("payload") or {})
        if actual is None or interval is None:
            target = explicit if interval is None else None
            if interval is None:
                explicit["missing_interval_or_actual"] += 1
                approximation["missing_interval_or_actual"] += 1
            continue
        low, high, method = interval
        bucket = explicit if method == "explicit" else approximation
        bucket["n"] += 1
        if low <= actual <= high:
            bucket["covered"] += 1
    out = {}
    for name, bucket in (("explicit", explicit), ("approximation", approximation)):
        n = bucket["n"]
        out[name] = {
            "n": n,
            "covered": bucket["covered"],
            "coverage": (bucket["covered"] / n) if n else None,
            "coverage_pct": round(bucket["covered"] / n * 100.0, 2) if n else None,
            "missing_interval_or_actual": bucket["missing_interval_or_actual"],
        }
    total_n = out["explicit"]["n"] + out["approximation"]["n"]
    total_cov = out["explicit"]["covered"] + out["approximation"]["covered"]
    out["combined"] = {
        "n": total_n,
        "covered": total_cov,
        "coverage": (total_cov / total_n) if total_n else None,
        "coverage_pct": round(total_cov / total_n * 100.0, 2) if total_n else None,
    }
    out["target"] = 0.90
    out["definition"] = (
        "P05-P95 interval coverage on paired rows with actual_value. 'explicit' uses "
        "stored p05/p95 (or aliases); 'approximation' uses projection +/- 1.645*std."
    )
    return out


def _model_metrics(
    rows: Sequence[Mapping[str, Any]],
    model_key: str,
    *,
    n_bins: int,
    y_values: Sequence[float],
) -> Dict[str, Any]:
    probs = [float(row[model_key]) for row in rows]
    ys = list(y_values)
    brier = _brier(probs, ys)
    logloss = _log_loss(probs, ys)
    return {
        "n": len(rows),
        "brier_score": brier,
        "log_loss": logloss,
        "ece": _ece(probs, ys, n_bins),
        "ece_bins": n_bins,
        "calibration_bins": _calibration_bins(probs, ys, n_bins),
        "sharpness": _sharpness(probs),
        "mean_probability": (sum(probs) / len(probs)) if probs else None,
        "observed_win_rate": (sum(ys) / len(ys)) if ys else None,
    }


def _paired_bootstrap(
    rows: Sequence[Mapping[str, Any]],
    model_a: str,
    model_b: str,
    ys: Sequence[float],
    *,
    cluster_unit: str,
    n_samples: int,
    seed: int,
) -> Dict[str, Any]:
    brier_a = [(row[model_a] - y) ** 2 for row, y in zip(rows, ys)]
    brier_b = [(row[model_b] - y) ** 2 for row, y in zip(rows, ys)]
    eps = 1e-6
    ll_a = []
    ll_b = []
    for row, y in zip(rows, ys):
        for model, bucket in ((model_a, ll_a), (model_b, ll_b)):
            q = min(1 - eps, max(eps, float(row[model])))
            bucket.append(-(y * math.log(q) + (1 - y) * math.log(1 - q)))

    def summarize(diffs: Sequence[float]) -> Tuple[float, Optional[List[float]], Optional[str]]:
        observed = sum(diffs) / len(diffs) if diffs else 0.0
        clusters: Dict[str, List[int]] = defaultdict(list)
        for idx, row in enumerate(rows):
            clusters[str(row.get(cluster_unit) or "")].append(idx)
        keys = [k for k in clusters if k]
        if len(rows) < 2 or len(keys) < 2:
            reason = "fewer_than_2_clusters" if len(rows) >= 2 else "no_paired_observations"
            return observed, None, reason
        rng = random.Random(seed)
        samples = []
        for _ in range(max(50, int(n_samples))):
            picked = [rng.choice(keys) for _ in keys]
            idx = [i for key in picked for i in clusters[key]]
            samples.append(sum(diffs[i] for i in idx) / len(idx))
        samples.sort()
        return observed, [_percentile(samples, 2.5), _percentile(samples, 97.5)], None

    b_diffs = [a - b for a, b in zip(brier_a, brier_b)]
    l_diffs = [a - b for a, b in zip(ll_a, ll_b)]
    b_mean, b_ci, reason = summarize(b_diffs)
    l_mean, l_ci, _ = summarize(l_diffs)
    clusters = defaultdict(list)
    for row in rows:
        clusters[str(row.get(cluster_unit) or "")].append(row)
    return {
        "model_a": model_a,
        "model_b": model_b,
        "n": len(rows),
        "clusters": len([k for k in clusters if k]),
        "cluster_unit": cluster_unit,
        "resamples": max(50, int(n_samples)),
        "seed": int(seed),
        "difference_definition": "mean(loss_model_a - loss_model_b); negative favors model_a",
        "brier_difference": {
            "mean": b_mean,
            "ci95": b_ci,
            "insufficient_reason": reason,
        },
        "log_loss_difference": {
            "mean": l_mean,
            "ci95": l_ci,
            "insufficient_reason": reason,
        },
    }


# ---------------------------------------------------------------------------
# Read-only data access
# ---------------------------------------------------------------------------

def _load_snapshots(conn: sqlite3.Connection) -> Tuple[Dict[int, Dict[str, Any]], List[Dict[str, Any]]]:
    if not _table_exists(conn, "snapshots"):
        return {}, []
    rows = [dict(r) for r in conn.execute(
        "SELECT id, kind, created_at FROM snapshots ORDER BY id"
    ).fetchall()]
    by_id = {int(r["id"]): r for r in rows if r.get("id") is not None}
    kinds = defaultdict(lambda: {"count": 0, "first_created_at": None, "last_created_at": None})
    for r in rows:
        item = kinds[str(r.get("kind"))]
        item["count"] += 1
        ts = str(r.get("created_at") or "")
        if not item["first_created_at"] or ts < item["first_created_at"]:
            item["first_created_at"] = ts
        if not item["last_created_at"] or ts > item["last_created_at"]:
            item["last_created_at"] = ts
    summary = [{"kind": k, **v} for k, v in sorted(kinds.items())]
    return by_id, summary


def _load_trial(conn: sqlite3.Connection) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    row = None
    if _table_exists(conn, "trial_run"):
        found = conn.execute("SELECT * FROM trial_run WHERE id=1").fetchone()
        row = dict(found) if found is not None else None
    history = []
    if _table_exists(conn, "trial_history"):
        history = [dict(r) for r in conn.execute(
            "SELECT * FROM trial_history ORDER BY archived_at, id"
        ).fetchall()]
    return row, history


def _load_result_games(conn: sqlite3.Connection) -> Dict[str, Dict[str, Any]]:
    if not _table_exists(conn, "result_games"):
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for row in conn.execute("SELECT * FROM result_games").fetchall():
        item = dict(row)
        raw = item.get("payload_json")
        payload = _json_loads(raw)
        digest_ok = None
        if item.get("digest") and isinstance(raw, str):
            digest_ok = hashlib.sha256(raw.encode()).hexdigest() == str(item.get("digest"))
        item["payload"] = payload
        item["digest_matches_payload"] = digest_ok
        out[str(item.get("match_key") or "")] = item
    return out


def _r8_assessment(prediction: Mapping[str, Any], result_games: Mapping[str, Mapping[str, Any]]) -> Dict[str, Any]:
    result = prediction.get("result")
    if result not in FINAL_RESULTS:
        return {"status": "pending", "confirmed": False, "reasons": ["no_final_result_recorded"]}
    match_key = str(prediction.get("match_key") or "")
    evidence = result_games.get(match_key)
    reasons: List[str] = []
    if evidence is None:
        reasons.append("no_result_games_evidence")
    else:
        if int(evidence.get("confirmed") or 0) != 1:
            reasons.append("evidence_not_confirmed")
        if str(evidence.get("state") or "") != "confirmed":
            reasons.append("evidence_state_not_confirmed")
        payload = evidence.get("payload") or {}
        if not isinstance(payload, dict) or not payload:
            reasons.append("evidence_payload_missing")
        else:
            if payload.get("final") is not True:
                reasons.append("evidence_not_final")
            if str(payload.get("match_key") or "") != match_key:
                reasons.append("evidence_match_key_mismatch")
            if payload.get("source") not in RESULTS_SOURCES:
                reasons.append("evidence_source_invalid")
            if not MATCH_KEY_RE.match(match_key):
                reasons.append("match_key_invalid")
        if evidence.get("digest_matches_payload") is False:
            reasons.append("evidence_digest_mismatch")
    source = prediction.get("result_source")
    if source not in RESULTS_SOURCES:
        reasons.append("result_source_missing_or_invalid")
    elif evidence and isinstance(evidence.get("payload"), dict):
        if source != evidence["payload"].get("source"):
            reasons.append("result_source_mismatch")
    return {
        "status": "confirmed" if not reasons else "unconfirmed",
        "confirmed": not reasons,
        "reasons": sorted(set(reasons)),
    }


def _load_predictions(
    conn: sqlite3.Connection,
    snapshots: Mapping[int, Mapping[str, Any]],
    result_games: Mapping[str, Mapping[str, Any]],
) -> List[Dict[str, Any]]:
    if not _table_exists(conn, "predictions"):
        return []
    pcols = _table_columns(conn, "predictions")
    rcols = _table_columns(conn, "prediction_results")
    has_results = _table_exists(conn, "prediction_results") and "prediction_id" in rcols
    select = [
        "p.id", "p.issued_at", "p.start_time", "p.model_version",
        "p.model_fingerprint", "p.outcome_key", "p.match_key", "p.player_key",
        "p.market", "p.side", "p.line", "p.bookmaker", "p.odds", "p.p_model",
        "p.p_market", "p.p_push", "p.eligible", "p.payload_json",
    ]
    if "data_snapshot_id" in pcols:
        select.append("p.data_snapshot_id")
    else:
        select.append("NULL AS data_snapshot_id")
    if "experiment_id" in pcols:
        select.append("p.experiment_id")
    else:
        select.append("NULL AS experiment_id")
    if has_results:
        select.extend([
            "r.actual_value AS actual_value", "r.result AS result",
            "r.settled_at AS settled_at",
            ("r.source AS result_source" if "source" in rcols else "NULL AS result_source"),
        ])
        sql = (
            "SELECT " + ", ".join(select) + " FROM predictions p "
            "LEFT JOIN prediction_results r ON r.prediction_id = p.id "
            "ORDER BY p.issued_at, p.id"
        )
    else:
        select.extend([
            "NULL AS actual_value", "NULL AS result", "NULL AS settled_at",
            "NULL AS result_source",
        ])
        sql = "SELECT " + ", ".join(select) + " FROM predictions p ORDER BY p.issued_at, p.id"
    from storage.invalidation import invalidated_ids
    invalid_prediction_ids = invalidated_ids(conn, "prediction")
    rows = []
    for r in conn.execute(sql).fetchall():
        item = dict(r)
        if str(item.get("id")) in invalid_prediction_ids:
            continue
        payload = _json_loads(item.get("payload_json"))
        item["payload"] = payload
        item["payload_parse_error"] = bool(item.get("payload_json")) and not payload
        item["issued_dt"] = _parse_ts(item.get("issued_at"))
        item["start_dt"] = _parse_ts(item.get("start_time"))
        result = item.get("result")
        item["result"] = str(result).upper() if result is not None else None
        item["settled_dt"] = _parse_ts(item.get("settled_at"))
        snap_id = item.get("data_snapshot_id")
        snap = snapshots.get(int(snap_id)) if snap_id is not None and str(snap_id).isdigit() else None
        item["snapshot_present"] = snap is not None
        item["snapshot_kind"] = snap.get("kind") if snap else None
        item["snapshot_created_at"] = snap.get("created_at") if snap else None
        snap_created = _parse_ts(snap.get("created_at")) if snap else None
        item["snapshot_after_issue"] = bool(
            snap_created and item["issued_dt"] and snap_created > item["issued_dt"]
        )
        item["r8"] = _r8_assessment(item, result_games)
        rows.append(item)
    return rows


def _load_lineage(conn: sqlite3.Connection) -> Dict[str, List[Dict[str, Any]]]:
    if not _table_exists(conn, "prediction_lineage"):
        return {}
    by_prediction: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    snapshot_cache: Dict[int, Dict[str, Any]] = {}
    for r in conn.execute(
        "SELECT * FROM prediction_lineage ORDER BY prediction_id, role, snapshot_id, id"
    ).fetchall():
        item = dict(r)
        item["metadata"] = _json_loads(item.get("metadata_json"))
        snapshot_id = item.get("snapshot_id")
        try:
            ident = int(snapshot_id)
        except (TypeError, ValueError):
            ident = None
        snap = None
        if ident is not None:
            if ident not in snapshot_cache:
                found = conn.execute(
                    "SELECT id, kind, created_at, payload_json FROM snapshots WHERE id=?",
                    (ident,),
                ).fetchone()
                if found is None:
                    snapshot_cache[ident] = {"exists": False}
                else:
                    raw_payload = found["payload_json"]
                    snapshot_cache[ident] = {
                        "exists": True,
                        "kind": found["kind"],
                        "created_at": found["created_at"],
                        "payload_sha256": hashlib.sha256(str(raw_payload).encode("utf-8")).hexdigest(),
                    }
            snap = snapshot_cache[ident]
        item["snapshot_exists"] = bool(snap and snap.get("exists"))
        item["snapshot_kind_actual"] = snap.get("kind") if item["snapshot_exists"] else None
        item["snapshot_captured_at_actual"] = snap.get("created_at") if item["snapshot_exists"] else None
        item["snapshot_payload_sha256_actual"] = (
            snap.get("payload_sha256") if item["snapshot_exists"] else None
        )
        item["payload_hash_matches"] = (
            bool(item["snapshot_exists"])
            and bool(item.get("payload_sha256"))
            and item.get("payload_sha256") == item.get("snapshot_payload_sha256_actual")
        )
        captured = _parse_ts(item.get("snapshot_captured_at_actual") or item.get("captured_at"))
        issued = _parse_ts(item.get("issued_at"))
        item["captured_dt"] = captured
        item["issued_dt"] = issued
        item["captured_after_issue"] = bool(
            captured is not None and issued is not None and captured > issued
        )
        item["kind_matches"] = (
            item["snapshot_exists"]
            and str(item.get("snapshot_kind") or "") == str(item.get("snapshot_kind_actual") or "")
        )
        by_prediction[str(item.get("prediction_id"))].append(item)
    return dict(by_prediction)


def _load_observations(
    conn: sqlite3.Connection,
    result_games: Mapping[str, Mapping[str, Any]],
) -> List[Dict[str, Any]]:
    if not _table_exists(conn, "prediction_observations"):
        return []
    has_results = _table_exists(conn, "prediction_observation_results")
    if has_results:
        sql = (
            "SELECT o.*, r.actual_value AS actual_value, r.result AS result, "
            "r.settled_at AS settled_at, r.source AS result_source, "
            "r.r8_confirmed AS r8_confirmed, r.event_key AS event_key "
            "FROM prediction_observations o "
            "LEFT JOIN prediction_observation_results r ON r.observation_id = o.id "
            "ORDER BY o.issued_at, o.id"
        )
    else:
        sql = (
            "SELECT o.*, NULL AS actual_value, NULL AS result, NULL AS settled_at, "
            "NULL AS result_source, NULL AS r8_confirmed, NULL AS event_key "
            "FROM prediction_observations o ORDER BY o.issued_at, o.id"
        )
    from storage.invalidation import invalidated_ids
    invalid_observation_ids = invalidated_ids(conn, "observation")
    rows = []
    for r in conn.execute(sql).fetchall():
        item = dict(r)
        if str(item.get("id")) in invalid_observation_ids:
            continue
        item["payload"] = _json_loads(item.get("payload_json"))
        item["issued_dt"] = _parse_ts(item.get("issued_at"))
        item["settled_dt"] = _parse_ts(item.get("settled_at"))
        if item.get("result") is not None:
            item["result"] = str(item.get("result")).upper()
        reason = str(
            item.get("reject_reason")
            or item["payload"].get("reject_reason")
            or item["payload"].get("reason")
            or "observational"
        ).strip() or "observational"
        item["reject_reason"] = reason
        item["classification"] = "observational" if _is_observational_reason(reason) else "rejected"
        item["r8"] = _r8_assessment(item, result_games)
        if item.get("r8_confirmed") is not None and not int(item.get("r8_confirmed") or 0):
            item["r8"]["confirmed"] = False
            item["r8"]["status"] = "unconfirmed"
            item["r8"]["reasons"] = sorted(
                set(item["r8"].get("reasons") or []) | {"observation_result_not_r8_confirmed"}
            )
        rows.append(item)
    return rows


def _is_observational_reason(reason: Any) -> bool:
    normalized = str(reason or "").strip().lower()
    if normalized in OBSERVATIONAL_REASONS:
        return True
    return any(tok in normalized for tok in ("review", "observ", "one_sided", "paper", "not_bettable"))


def _reason_category(reason: str) -> str:
    key = str(reason or "").strip().lower()
    if key in REASON_CATEGORIES:
        return REASON_CATEGORIES[key]
    if "schedule" in key:
        return "schedule_conflict"
    if "source" in key or "error" in key or "unavailable" in key:
        return "source_error"
    if "odds" in key or "market" in key or "line" in key:
        return "no_valid_line_or_odds"
    if "stat" in key or "missing" in key or "log" in key:
        return "missing_data"
    if "exposure" in key or "kelly" in key or "risk" in key:
        return "risk_limit"
    if _is_observational_reason(key):
        return "model_review"
    return "other"


# ---------------------------------------------------------------------------
# Report sections
# ---------------------------------------------------------------------------

STATE_LABELS = {
    "not_started": "Aún no iniciado",
    "open": "Abierto",
    "closed": "Cerrado",
    "changed": "Cambiado",
    "blocked": "Bloqueado",
}


def _trial_view(
    row: Optional[Mapping[str, Any]],
    history: Sequence[Mapping[str, Any]],
    snapshots: Mapping[int, Mapping[str, Any]],
    *,
    now: datetime,
    current_fingerprint: Optional[str],
) -> Dict[str, Any]:
    base = {
        "state": "not_started",
        "state_label": STATE_LABELS["not_started"],
        "db_status": None,
        "experiment_id": None,
        "started_at": None,
        "ends_at": None,
        "closed_at": None,
        "close_reason": None,
        "policy": None,
        "fingerprint": None,
        "model_fingerprint": None,
        "seed_snapshot": None,
        "prediction_count_recorded": 0,
        "compatible_with_current_code": None,
        "paused": True,
        "blocked_reasons": [],
        "state_reasons": [],
        "preflight_report_sha256": None,
        "preflight_generated_at": None,
        "preflight_snapshot_id": None,
        "activation_reason": None,
        "activated_at": None,
        "missing_fields": [
            "experiment_id", "started_at", "ends_at", "fingerprint", "policy",
            "data_snapshot_id",
        ],
        "history": [dict(h) for h in history],
    }
    if not row:
        return base
    start = _parse_ts(row.get("started_at"))
    end = _parse_ts(row.get("ends_at"))
    status = str(row.get("status") or "open")
    fingerprint = row.get("fingerprint") or row.get("model_fingerprint")
    compatible = (
        (str(fingerprint) == str(current_fingerprint))
        if current_fingerprint is not None and fingerprint else None
    )
    seed_id = row.get("data_snapshot_id")
    seed = None
    if seed_id is not None:
        row_snap = snapshots.get(int(seed_id)) if str(seed_id).isdigit() else None
        seed = {
            "id": int(seed_id) if str(seed_id).isdigit() else seed_id,
            "present": row_snap is not None,
            "kind": row_snap.get("kind") if row_snap else None,
            "created_at": row_snap.get("created_at") if row_snap else None,
        }
    missing = [
        field for field, key in (
            ("experiment_id", "experiment_id"),
            ("started_at", "started_at"),
            ("ends_at", "ends_at"),
            ("fingerprint", "fingerprint"),
            ("policy", "policy"),
            ("data_snapshot_id", "data_snapshot_id"),
        )
        if row.get(key) in (None, "")
    ]
    from storage.trial import classify_trial_state, is_legacy_unidentified, trial_identity_status
    seed_present = None if seed is None else bool(seed["present"])
    seed_kind = seed.get("kind") if seed is not None else None
    state, state_reasons = classify_trial_state(
        row, now=now, current_fingerprint=current_fingerprint,
        seed_present=seed_present, seed_kind=seed_kind,
    )
    identity_status = trial_identity_status(row)
    legacy_unidentified = is_legacy_unidentified(row)
    legacy_closed = bool(
        state == "closed" and str(row.get("close_kind") or "") == "legacy_unidentified"
    )
    return {
        **base,
        "state": state,
        "state_label": "Cerrado (legacy sin identidad)" if legacy_closed else STATE_LABELS[state],
        "identity_status": identity_status,
        "legacy_unidentified": bool(legacy_unidentified or legacy_closed),
        "legacy_closed": legacy_closed,
        "close_kind": row.get("close_kind"),
        "legacy_archive_snapshot_id": row.get("legacy_archive_snapshot_id"),
        "db_status": status,
        "experiment_id": row.get("experiment_id"),
        "started_at": row.get("started_at"),
        "ends_at": row.get("ends_at"),
        "closed_at": row.get("closed_at"),
        "close_reason": row.get("close_reason"),
        "policy": row.get("policy"),
        "fingerprint": fingerprint,
        "model_fingerprint": row.get("model_fingerprint") or fingerprint,
        "seed_snapshot": seed,
        "prediction_count_recorded": int(row.get("prediction_count") or 0),
        "compatible_with_current_code": compatible,
        "paused": state != "open",
        "blocked_reasons": list(state_reasons) if state == "blocked" else [],
        "state_reasons": list(state_reasons),
        "preflight_report_sha256": row.get("preflight_report_sha256"),
        "preflight_generated_at": row.get("preflight_generated_at"),
        "preflight_snapshot_id": row.get("preflight_snapshot_id"),
        "activation_reason": row.get("activation_reason"),
        "activated_at": row.get("activated_at"),
        "window_elapsed": bool(end is not None and now >= end),
        "window_open": bool(state == "open" and end is not None and now <= end),
        "missing_fields": missing,
    }


def _classify_window(
    predictions: Sequence[Mapping[str, Any]], trial_view: Mapping[str, Any]
) -> Dict[str, Any]:
    status = trial_view["state"]
    legacy_unidentified = bool(trial_view.get("legacy_closed") or (
        trial_view.get("legacy_unidentified") and not trial_view.get("experiment_id")
    ))
    has_experiment = status not in ("not_started", "blocked") and not legacy_unidentified
    start = _parse_ts(trial_view.get("started_at"))
    end = _parse_ts(trial_view.get("ends_at"))
    closed = _parse_ts(trial_view.get("closed_at"))
    effective_end = end
    if closed is not None and (effective_end is None or closed < effective_end):
        effective_end = closed
    exp_fp = trial_view.get("fingerprint")
    exp_id = trial_view.get("experiment_id")
    counts: Counter = Counter()
    in_window_ids: List[str] = []
    for row in predictions:
        if not has_experiment:
            if legacy_unidentified:
                counts["legacy_unidentified_excluded"] += 1
            counts["no_experiment"] += 1
            continue
        issued = row.get("issued_dt")
        if issued is None:
            counts["invalid_issued_at"] += 1
            continue
        row_fp = str(row.get("model_fingerprint") or "").strip()
        if exp_fp:
            if not row_fp:
                counts["missing_fingerprint"] += 1
                continue
            if row_fp != str(exp_fp):
                counts["fingerprint_mismatch"] += 1
                continue
        if start is not None and issued < start:
            counts["before_window"] += 1
            continue
        if end is not None and issued > end:
            counts["after_window"] += 1
            continue
        if closed is not None and issued > closed:
            counts["after_closed_at"] += 1
            continue
        if effective_end is not None and issued > effective_end:
            counts["after_window"] += 1
            continue
        if exp_id:
            row_exp_id = row.get("experiment_id")
            if row_exp_id in (None, ""):
                counts["unlinked_experiment"] += 1
                continue
            if str(row_exp_id) != str(exp_id):
                counts["experiment_id_mismatch"] += 1
                continue
        in_window_ids.append(str(row.get("id")))
        counts["inside_window"] += 1
    return {
        "experiment_id": exp_id,
        "experiment_fingerprint": exp_fp,
        "window_start": trial_view.get("started_at"),
        "window_end": trial_view.get("ends_at"),
        "closed_at": trial_view.get("closed_at"),
        "inside_window": counts.get("inside_window", 0),
        "excluded_outside_window": counts.get("before_window", 0) + counts.get("after_window", 0) + counts.get("after_closed_at", 0),
        "excluded_before_window": counts.get("before_window", 0),
        "excluded_after_window": counts.get("after_window", 0),
        "excluded_after_closed_at": counts.get("after_closed_at", 0),
        "excluded_fingerprint_mismatch": counts.get("fingerprint_mismatch", 0),
        "excluded_missing_fingerprint": counts.get("missing_fingerprint", 0),
        "excluded_experiment_id_mismatch": counts.get("experiment_id_mismatch", 0),
        "excluded_unlinked_experiment": counts.get("unlinked_experiment", 0),
        "excluded_invalid_issued_at": counts.get("invalid_issued_at", 0),
        "excluded_no_experiment": counts.get("no_experiment", 0),
        "excluded_legacy_unidentified": counts.get("legacy_unidentified_excluded", 0),
        "legacy_unidentified": legacy_unidentified,
        "in_window_ids": in_window_ids,
    }


def _population_counts(
    rows: Sequence[Mapping[str, Any]],
) -> Dict[str, Any]:
    counts: Counter = Counter()
    confirmed = Counter()
    days_confirmed: set[str] = set()
    for row in rows:
        result = row.get("result")
        r8 = row.get("r8") or {}
        counts["predictions"] += 1
        if result not in FINAL_RESULTS:
            counts["pending"] += 1
            counts["non_evaluable"] += 1 if result not in (None, "") else 0
            continue
        if r8.get("confirmed"):
            counts["r8_confirmed_total"] += 1
            confirmed[result] += 1
            if result in ("WON", "LOST"):
                counts["resolved"] += 1
                day = _match_day(row.get("match_key"), row.get("start_time"))
                if day:
                    days_confirmed.add(day)
            elif result == "VOID":
                counts["void"] += 1
            elif result == "EXCLUDED":
                counts["excluded"] += 1
        else:
            counts["unconfirmed_result"] += 1
            counts["non_evaluable"] += 1
            if result == "VOID":
                counts["void"] += 1
            elif result == "EXCLUDED":
                counts["excluded"] += 1
    return {
        "predictions": counts.get("predictions", 0),
        "pending": counts.get("pending", 0),
        "resolved": counts.get("resolved", 0),
        "resolved_won": confirmed.get("WON", 0),
        "resolved_lost": confirmed.get("LOST", 0),
        "void": counts.get("void", 0),
        "excluded": counts.get("excluded", 0),
        "unconfirmed_result": counts.get("unconfirmed_result", 0),
        "non_evaluable": counts.get("non_evaluable", 0),
        "confirmed_results": counts.get("resolved", 0),
        "confirmed_any_result": counts.get("r8_confirmed_total", 0),
        "confirmed_match_days": len(days_confirmed),
        "confirmed_match_day_keys": sorted(days_confirmed),
    }


def _coverage(rows: Sequence[Mapping[str, Any]], *, now: datetime) -> Dict[str, Any]:
    matured = []
    for row in rows:
        start = row.get("start_dt")
        has_result = row.get("result") in FINAL_RESULTS
        if has_result or (start is not None and start <= now - timedelta(hours=MATURED_HOURS)):
            matured.append(row)
    policy_resolved = [r for r in matured if r.get("result") in FINAL_RESULTS]
    r8_resolved = [r for r in matured if (r.get("r8") or {}).get("confirmed")]
    policy_cov = (len(policy_resolved) / len(matured) * 100.0) if matured else 0.0
    r8_cov = (len(r8_resolved) / len(matured) * 100.0) if matured else 0.0
    return {
        "definition": (
            "Matured = start_time <= now-6h or any result row present. "
            "policy_resolved = result in WON/LOST/VOID/EXCLUDED (matches validation.py); "
            "r8_confirmed = matured rows with R8-confirmed final evidence."
        ),
        "matured": len(matured),
        "resolved_policy": len(policy_resolved),
        "coverage_pct_policy": round(policy_cov, 2) if matured else 0.0,
        "resolved_r8_confirmed": len(r8_resolved),
        "coverage_pct_r8_confirmed": round(r8_cov, 2) if matured else 0.0,
        "pending_or_unconfirmed": len(matured) - len(r8_resolved),
    }


def _lineage_audit(
    rows: Sequence[Mapping[str, Any]],
    lineage_by_prediction: Optional[Mapping[str, Sequence[Mapping[str, Any]]]] = None,
) -> Dict[str, Any]:
    lineage_by_prediction = lineage_by_prediction or {}
    missing: Dict[str, List[str]] = {
        "snapshot": [],
        "fingerprint": [],
        "original_line": [],
        "issued_at": [],
        "match_identity": [],
        "confirmed_result": [],
    }
    flags = Counter()
    classification_counts: Counter = Counter()
    by_prediction: List[Dict[str, Any]] = []
    for row in rows:
        ident = str(row.get("id"))
        if not row.get("snapshot_present"):
            missing["snapshot"].append(ident)
        if row.get("snapshot_after_issue"):
            flags["snapshot_created_after_issue"] += 1
        if not str(row.get("model_fingerprint") or "").strip():
            missing["fingerprint"].append(ident)
        payload_fp = (row.get("payload") or {}).get("model_fingerprint")
        if payload_fp and row.get("model_fingerprint") and str(payload_fp) != str(row.get("model_fingerprint")):
            flags["payload_fingerprint_mismatch"] += 1
        line = _finite_float(row.get("line"))
        if line is None:
            missing["original_line"].append(ident)
        payload_line = _finite_float((row.get("payload") or {}).get("line"))
        if payload_line is not None and line is not None and abs(payload_line - line) > 1e-9:
            flags["line_payload_mismatch"] += 1
        if row.get("issued_dt") is None:
            missing["issued_at"].append(ident)
        if not MATCH_KEY_RE.match(str(row.get("match_key") or "")) or row.get("start_dt") is None:
            missing["match_identity"].append(ident)
        if not (row.get("r8") or {}).get("confirmed") or row.get("result") not in ("WON", "LOST"):
            missing["confirmed_result"].append(ident)
        payload_p = _prob((row.get("payload") or {}).get("model_probability"))
        row_p = _prob(row.get("p_model"))
        if payload_p is not None and row_p is not None and abs(payload_p - row_p) > 1e-6:
            flags["model_probability_payload_mismatch"] += 1
        if row.get("payload_parse_error"):
            flags["payload_json_parse_error"] += 1

        refs = list(lineage_by_prediction.get(ident, ()))
        valid_roles: List[str] = []
        ref_issues: List[str] = []
        row_issued = row.get("issued_dt")
        row_fp = str(row.get("model_fingerprint") or "").strip()
        for ref in refs:
            issues = []
            role = str(ref.get("role") or "")
            if not ref.get("snapshot_exists"):
                issues.append("snapshot_missing")
                flags["lineage_snapshot_missing"] += 1
            if ref.get("captured_after_issue"):
                issues.append("snapshot_after_issue")
                flags["lineage_snapshot_after_issue"] += 1
            elif ref.get("captured_dt") is not None and row_issued is not None and ref["captured_dt"] > row_issued:
                issues.append("reference_captured_after_prediction_issue")
                flags["lineage_reference_after_issue"] += 1
            if ref.get("snapshot_exists") and not ref.get("payload_hash_matches"):
                issues.append("payload_hash_mismatch_or_missing")
                flags["lineage_payload_hash_mismatch"] += 1
            if ref.get("snapshot_exists") and not ref.get("kind_matches"):
                issues.append("snapshot_kind_mismatch")
                flags["lineage_snapshot_kind_mismatch"] += 1
            ref_issued = ref.get("issued_dt")
            if ref_issued is not None and row_issued is not None and ref_issued != row_issued:
                issues.append("reference_issued_at_mismatch")
                flags["lineage_issued_at_mismatch"] += 1
            if row_fp and str(ref.get("model_fingerprint") or "") != row_fp:
                issues.append("reference_fingerprint_mismatch")
                flags["lineage_fingerprint_mismatch"] += 1
            if issues:
                ref_issues.extend(f"{role}:{issue}" for issue in issues)
            else:
                valid_roles.append(role)
        missing_roles = [role for role in REQUIRED_LINEAGE_ROLES if role not in valid_roles]
        if not refs:
            classification = (
                "partial" if row.get("snapshot_present") else "insufficient_evidence"
            )
            if not row.get("snapshot_present"):
                ref_issues.append("no_durable_lineage_references")
        elif not valid_roles and not row.get("snapshot_present"):
            classification = "insufficient_evidence"
        elif not missing_roles and not ref_issues:
            classification = "complete_verifiable"
        else:
            classification = "partial"
        classification_counts[classification] += 1
        if missing_roles and refs:
            flags["lineage_missing_required_roles"] += 1
        by_prediction.append({
            "prediction_id": ident,
            "classification": classification,
            "label": LINEAGE_CLASSIFICATIONS[classification],
            "reference_count": len(refs),
            "roles_present": sorted(set(valid_roles)),
            "roles_missing": missing_roles,
            "issues": sorted(set(ref_issues)),
        })
    return {
        "scope": "experiment_window_predictions",
        "required_roles": list(REQUIRED_LINEAGE_ROLES),
        "missing_counts": {k: len(v) for k, v in missing.items()},
        "missing_ids": {k: v[:100] for k, v in missing.items()},
        "missing_ids_truncated": {k: len(v) > 100 for k, v in missing.items()},
        "integrity_flags": dict(flags),
        "reconstructibility_counts": {
            name: int(classification_counts.get(name, 0))
            for name in ("complete_verifiable", "partial", "insufficient_evidence")
        },
        "reconstructibility_labels": dict(LINEAGE_CLASSIFICATIONS),
        "by_prediction": by_prediction[:100],
        "by_prediction_truncated": len(by_prediction) > 100,
    }


def _sufficiency_groups(
    rows: Sequence[Mapping[str, Any]],
    *,
    min_results: int,
    min_days: int,
) -> Dict[str, Any]:
    def summarize(items: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
        n = len(items)
        resolved = [r for r in items if r.get("r8", {}).get("confirmed") and r.get("result") in ("WON", "LOST")]
        pending = sum(1 for r in items if r.get("result") not in FINAL_RESULTS)
        unconfirmed = sum(1 for r in items if r.get("result") in FINAL_RESULTS and not r.get("r8", {}).get("confirmed"))
        days = sorted({
            day for r in resolved if (day := _match_day(r.get("match_key"), r.get("start_time")))
        })
        sufficient = len(resolved) >= min_results and len(days) >= min_days
        return {
            "n_predictions": n,
            "n_confirmed_resolved": len(resolved),
            "n_pending": pending,
            "n_unconfirmed_result": unconfirmed,
            "n_match_days": len(days),
            "sample_status": "sufficient" if sufficient else "insufficient",
            "sufficient": sufficient,
            "reason": None if sufficient else (
                f"confirmed_resolved={len(resolved)} < {min_results} or days={len(days)} < {min_days}"
            ),
        }

    by_market = {}
    markets = list(KNOWN_MARKETS)
    for row in rows:
        market = str(row.get("market") or "")
        if market and market not in markets:
            markets.append(market)
    for market in markets:
        by_market[market] = summarize([r for r in rows if str(r.get("market") or "") == market])
    by_side = {side: summarize([r for r in rows if str(r.get("side") or "") == side]) for side in SIDE_ORDER}
    tiers = list(TIER_ORDER)
    for row in rows:
        tier = str((row.get("payload") or {}).get("tier") or "unknown").upper()
        if tier not in tiers:
            tiers.append(tier)
    by_tier = {
        tier: summarize([
            r for r in rows
            if str((r.get("payload") or {}).get("tier") or "unknown").upper() == tier
        ])
        for tier in tiers
    }
    return {
        "thresholds": {
            "min_results": min_results,
            "min_match_days": min_days,
            "source": "same prospective policy thresholds; no subgroup cherry-picking",
        },
        "by_market": by_market,
        "by_side": by_side,
        "by_tier": by_tier,
    }


def _funnel(
    accepted_rows: Sequence[Mapping[str, Any]],
    observations: Sequence[Mapping[str, Any]],
) -> Dict[str, Any]:
    reason_counts = Counter(str(o.get("reject_reason") or "observational") for o in observations)
    category_counts = Counter()
    classification_counts = Counter()
    for o in observations:
        reason = str(o.get("reject_reason") or "observational")
        category_counts[_reason_category(reason)] += 1
        classification_counts["observational" if _is_observational_reason(reason) else "rejected"] += 1
    obs_total = len(observations)
    candidates_total = len(accepted_rows) + obs_total
    by_reason = []
    for reason, count in sorted(reason_counts.items(), key=lambda kv: (-kv[1], kv[0])):
        by_reason.append({
            "reason": reason,
            "category": _reason_category(reason),
            "classification": "observational" if _is_observational_reason(reason) else "rejected",
            "count": count,
            "share_of_observations_pct": round(count / obs_total * 100.0, 2) if obs_total else 0.0,
            "share_of_all_opportunities_pct": round(count / candidates_total * 100.0, 2) if candidates_total else 0.0,
        })
    unique_events = {}
    for obs in observations:
        key = obs.get("event_key") or json.dumps([
            str(obs.get("match_key") or ""),
            str(obs.get("player_key") or ""),
            str(obs.get("market") or ""),
            str(obs.get("side") or "").lower(),
            obs.get("line"),
        ], sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        unique_events.setdefault(key, obs)
    confirmed_obs_results = [
        obs for obs in observations
        if obs.get("result") in FINAL_RESULTS and (obs.get("r8") or {}).get("confirmed")
    ]
    unique_confirmed_obs_results = [
        obs for obs in unique_events.values()
        if obs.get("result") in FINAL_RESULTS and (obs.get("r8") or {}).get("confirmed")
    ]
    coverage = round(len(unique_confirmed_obs_results) / len(unique_events) * 100.0, 2) if unique_events else 0.0
    has_any_results = bool(confirmed_obs_results)
    return {
        "observed_opportunities": {
            "accepted_predictions": len(accepted_rows),
            "rejected_or_observational_observations": obs_total,
            "candidates_total": candidates_total,
            "rejected_total": classification_counts.get("rejected", 0),
            "observational_total": classification_counts.get("observational", 0),
            "unique_observation_events": len(unique_events),
            "duplicate_observation_events_excluded": max(0, obs_total - len(unique_events)),
        },
        "observation_result_coverage": {
            "observations_total": obs_total,
            "unique_observation_events": len(unique_events),
            "confirmed_results": len(unique_confirmed_obs_results),
            "coverage_pct": coverage,
            "pending_or_unconfirmed": max(0, len(unique_events) - len(unique_confirmed_obs_results)),
        },
        "by_reason": by_reason,
        "by_category": dict(sorted(category_counts.items())),
        "rejected_observations_have_recorded_results": has_any_results,
        "selection_bias": {
            "quantifiable": False,
            "status": "not_quantifiable_zero_observation_results" if not has_any_results else "requires_sufficient_segment_results",
            "note": (
                "No confirmed observation results: coverage is zero and selection bias "
                "from restricting metrics to accepted picks is not quantifiable."
                if not has_any_results else
                "Observation results exist; segment metrics are only computed when the "
                "preregistered minimum sample is met, otherwise selection bias remains unquantified."
            ),
        },
        "note": (
            "Rejected and observational results are stored append-only in "
            "prediction_observation_results without converting observations into accepted "
            "picks; duplicate event keys are counted once in diagnostics."
            if has_any_results else
            "No confirmed rejected/observational results: coverage is zero and selection "
            "bias is not quantifiable; no calibration is fabricated."
        ),
    }


def _m0_probability(row: Mapping[str, Any]) -> Tuple[Optional[float], Optional[str], Optional[str]]:
    payload = row.get("payload") or {}
    issued = row.get("issued_dt")
    # If explicit odds timestamps are stored, they must be valid and not after issue.
    for key in ("odds_captured_at", "market_captured_at", "odds_timestamp"):
        if isinstance(payload, dict) and payload.get(key) not in (None, ""):
            ts = _parse_ts(payload.get(key))
            if ts is None:
                return None, None, "market_timestamp_invalid"
            if issued is not None and ts > issued:
                return None, None, "market_timestamp_after_issue"
    side = str(row.get("side") or "").lower()
    if side not in ("over", "under"):
        return None, None, "market_side_invalid"
    over = _finite_float(payload.get("over_odds"))
    under = _finite_float(payload.get("under_odds"))
    if over is not None or under is not None:
        if over is None or under is None:
            return None, None, "market_both_sides_missing"
        if over <= 1.0 or under <= 1.0:
            return None, None, "market_odds_invalid"
        po, pu = _remove_vig_two_way(over, under)
        return (po if side == "over" else pu), "recomputed_power_from_both_sides", None
    style = str(payload.get("market_style") or "").strip().lower()
    method = str(payload.get("devig_method") or "").strip().lower()
    if style == "one_sided" or method == "unpaired_implied_anchor":
        return None, None, "market_one_sided_no_fair_price"
    stored = _prob(row.get("p_market"))
    if stored is None:
        stored = _prob(payload.get("market_probability"))
    if stored is None:
        return None, None, "missing_market_no_vig_probability"
    if style == "two_way" and method == "power" and _finite_float(payload.get("market_vig_pct")) is not None:
        return stored, "stored_no_vig_two_way_recorded_at_issue", None
    return None, None, "market_no_vig_evidence_missing"


def _m1_history_index(
    predictions: Sequence[Mapping[str, Any]],
) -> Dict[Tuple[str, str], List[Tuple[datetime, float, str]]]:
    history: Dict[Tuple[str, str], List[Tuple[datetime, float, str]]] = defaultdict(list)
    for row in predictions:
        if row.get("result") not in ("WON", "LOST"):
            continue
        if not (row.get("r8") or {}).get("confirmed"):
            continue
        settled = row.get("settled_dt")
        if settled is None:
            continue
        key = (str(row.get("market") or ""), str(row.get("side") or "").lower())
        history[key].append((
            settled, 1.0 if row["result"] == "WON" else 0.0,
            str(row.get("match_key") or ""),
        ))
    for key in history:
        history[key].sort(key=lambda item: item[0])
    return history


def _m1_probability(
    row: Mapping[str, Any],
    history: Mapping[Tuple[str, str], Sequence[Tuple[datetime, float, str]]],
) -> Tuple[Optional[float], Optional[int], Optional[str]]:
    issued = row.get("issued_dt")
    if issued is None:
        return None, None, "issued_at_invalid"
    key = (str(row.get("market") or ""), str(row.get("side") or "").lower())
    match_key = str(row.get("match_key") or "")
    prior = [
        y for settled, y, prior_match in history.get(key, ())
        if settled < issued and prior_match != match_key
    ]
    if not prior:
        return None, 0, "no_prior_confirmed_history"
    wins = sum(1 for y in prior if y >= 0.5)
    n = len(prior)
    return (wins + 1.0) / (n + 2.0), n, None


def _comparison(
    in_window_predictions: Sequence[Mapping[str, Any]],
    all_predictions: Sequence[Mapping[str, Any]],
    *,
    n_bins: int,
    bootstrap_samples: int,
    seed: int,
    min_results: int,
    min_days: int,
) -> Dict[str, Any]:
    history = _m1_history_index(all_predictions)
    # Keep first forecast per outcome_key (same freeze semantics as validation).
    seen_outcome: set[str] = set()
    unique_rows: List[Mapping[str, Any]] = []
    duplicate_keys: List[str] = []
    for row in sorted(in_window_predictions, key=lambda r: (str(r.get("issued_at") or ""), str(r.get("id") or ""))):
        key = str(row.get("outcome_key") or row.get("id") or "")
        if key in seen_outcome:
            duplicate_keys.append(key)
            continue
        seen_outcome.add(key)
        unique_rows.append(row)

    base_rows: List[Dict[str, Any]] = []
    exclusion_counts: Counter = Counter()
    for row in unique_rows:
        issued, start = row.get("issued_dt"), row.get("start_dt")
        if issued is None or start is None:
            exclusion_counts["invalid_timestamps"] += 1
            continue
        if issued >= start:
            exclusion_counts["issued_not_before_start"] += 1
            continue
        result = row.get("result")
        if result not in FINAL_RESULTS:
            exclusion_counts["pending_or_missing_result"] += 1
            continue
        if result in ("VOID", "EXCLUDED"):
            exclusion_counts["void_or_excluded"] += 1
            continue
        if not (row.get("r8") or {}).get("confirmed"):
            exclusion_counts["unconfirmed_result_r8"] += 1
            continue
        base_rows.append(dict(row))

    model_reasons: Dict[str, Counter] = {"M0": Counter(), "M1": Counter(), "M2": Counter()}
    prepared: List[Dict[str, Any]] = []
    for row in base_rows:
        m0, m0_source, m0_reason = _m0_probability(row)
        m1, m1_n, m1_reason = _m1_probability(row, history)
        m2 = _prob(row.get("p_model"))
        if m2 is None:
            m2_reason = "missing_or_invalid_recorded_model_probability"
        else:
            m2_reason = None
        for name, value, reason in (("M0", m0, m0_reason), ("M1", m1, m1_reason), ("M2", m2, m2_reason)):
            if value is None:
                model_reasons[name][reason or "unavailable"] += 1
        prepared.append({
            **row,
            "y": 1.0 if row["result"] == "WON" else 0.0,
            "m0": m0, "m0_source": m0_source, "m0_reason": m0_reason,
            "m1": m1, "m1_history_n": m1_n, "m1_reason": m1_reason,
            "m2": m2, "m2_reason": m2_reason,
            "cluster_match_key": str(row.get("match_key") or ""),
        })

    paired = [r for r in prepared if r["m0"] is not None and r["m1"] is not None and r["m2"] is not None]
    ys = [r["y"] for r in paired]
    climatology_p = (sum(ys) / len(ys)) if ys else None
    climatology_brier = None
    if paired and climatology_p is not None:
        climatology_brier = sum((climatology_p - y) ** 2 for y in ys) / len(ys)

    metrics: Dict[str, Any] = {}
    for model, key in (("M0", "m0"), ("M1", "m1"), ("M2", "m2")):
        block = _model_metrics(paired, key, n_bins=n_bins, y_values=ys)
        b = block["brier_score"]
        m0_brier = None
        if paired:
            m0_brier = _brier([r["m0"] for r in paired], ys)
        block["brier_skill_vs_m0"] = (
            0.0 if model == "M0" and b is not None else
            ((m0_brier - b) / m0_brier) if b is not None and m0_brier and m0_brier > 0 else None
        )
        block["brier_skill_vs_climatology"] = (
            ((climatology_brier - b) / climatology_brier)
            if b is not None and climatology_brier and climatology_brier > 0 else None
        )
        block["reference"] = {
            "brier_skill_vs_m0": "M0 paired no-vig market on the same observations",
            "brier_skill_vs_climatology": "in-sample base rate of paired outcomes (descriptive only)",
        }
        metrics[model] = block

    paired_bootstrap = {}
    if paired:
        for a, b in (("m2", "m0"), ("m2", "m1"), ("m1", "m0")):
            paired_bootstrap[f"{a.upper()}_vs_{b.upper()}"] = _paired_bootstrap(
                paired, a, b, ys, cluster_unit="cluster_match_key",
                n_samples=bootstrap_samples, seed=seed,
            )
    else:
        for a, b in (("m2", "m0"), ("m2", "m1"), ("m1", "m0")):
            paired_bootstrap[f"{a.upper()}_vs_{b.upper()}"] = {
                "model_a": a, "model_b": b, "n": 0, "clusters": 0,
                "cluster_unit": "cluster_match_key",
                "resamples": max(50, int(bootstrap_samples)), "seed": int(seed),
                "difference_definition": "mean(loss_model_a - loss_model_b); negative favors model_a",
                "brier_difference": {"mean": None, "ci95": None, "insufficient_reason": "no_paired_observations"},
                "log_loss_difference": {"mean": None, "ci95": None, "insufficient_reason": "no_paired_observations"},
            }

    base_n = len(base_rows)
    coverage_by_model = {}
    for name, key in (("M0", "m0"), ("M1", "m1"), ("M2", "m2")):
        available = sum(1 for r in prepared if r[key] is not None)
        coverage_by_model[name] = {
            "base_eligible": base_n,
            "available": available,
            "coverage_pct": round(available / base_n * 100.0, 2) if base_n else 0.0,
            "exclusion_reasons": dict(model_reasons[name]),
        }

    group_rows = paired
    def group_metrics(items: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
        g_ys = [r["y"] for r in items]
        out = {}
        for name, key in (("M0", "m0"), ("M1", "m1"), ("M2", "m2")):
            out[name] = {
                "n": len(items),
                "brier_score": _brier([r[key] for r in items], g_ys),
                "log_loss": _log_loss([r[key] for r in items], g_ys),
                "ece": _ece([r[key] for r in items], g_ys, n_bins),
            }
        days = {
            _match_day(r.get("match_key"), r.get("start_time")) for r in items
        } - {None}
        sufficient = len(items) >= min_results and len(days) >= min_days
        return {
            "n_paired": len(items),
            "n_match_days": len(days),
            "sample_status": "sufficient" if sufficient else "insufficient",
            "sufficient": sufficient,
            "metrics": out,
        }

    by_market: Dict[str, Any] = {}
    markets = list(KNOWN_MARKETS)
    for r in paired:
        market = str(r.get("market") or "")
        if market and market not in markets:
            markets.append(market)
    for market in markets:
        by_market[market] = group_metrics([r for r in paired if str(r.get("market") or "") == market])
    by_side = {side: group_metrics([r for r in paired if str(r.get("side") or "") == side]) for side in SIDE_ORDER}
    tiers = list(TIER_ORDER)
    for r in paired:
        tier = str((r.get("payload") or {}).get("tier") or "unknown").upper()
        if tier not in tiers:
            tiers.append(tier)
    by_tier = {
        tier: group_metrics([
            r for r in paired
            if str((r.get("payload") or {}).get("tier") or "unknown").upper() == tier
        ])
        for tier in tiers
    }

    m2_paired = metrics["M2"]
    unpaired_m2_rows = [r for r in prepared if r["m2"] is not None]
    unpaired_brier = _brier([r["m2"] for r in unpaired_m2_rows], [r["y"] for r in unpaired_m2_rows])
    unpaired_ll = _log_loss([r["m2"] for r in unpaired_m2_rows], [r["y"] for r in unpaired_m2_rows])
    sensitivity = {
        "paired_vs_m2_available": {
            "paired_n": len(paired),
            "m2_available_n": len(unpaired_m2_rows),
            "m2_brier_paired": m2_paired.get("brier_score"),
            "m2_brier_all_m2_available": unpaired_brier,
            "m2_log_loss_paired": m2_paired.get("log_loss"),
            "m2_log_loss_all_m2_available": unpaired_ll,
            "note": (
                "Difference reflects missingness in M0/M1 requirements; if different, "
                "paired complete-case metrics are subject to selection by covariate availability."
            ),
        },
        "rejected_picks": {
            "computed": False,
            "reason": "prediction_observations has no confirmed actual/result columns",
        },
    }

    return {
        "population_definitions": {
            "all_opportunities_observed": "accepted predictions + rejected/observational observations",
            "accepted_predictions": "predictions rows inside experiment window/fingerprint (first forecast per outcome_key)",
            "resolved_predictions": "accepted predictions with R8-confirmed final WON/LOST result",
            "paired_comparison": "resolved predictions with M0, M1 and M2 all available",
        },
        "funnel_counts": {
            "in_window_predictions": len(in_window_predictions),
            "unique_first_forecasts": len(unique_rows),
            "duplicate_outcome_keys_excluded": len(duplicate_keys),
            "base_timing_valid": len(unique_rows) - exclusion_counts.get("invalid_timestamps", 0) - exclusion_counts.get("issued_not_before_start", 0),
            "base_outcome_eligible_r8": base_n,
            "exclusions": dict(exclusion_counts),
        },
        "model_coverage": coverage_by_model,
        "coverage_rules": {
            "M0": (
                "Requires explicit both-side odds (recomputed with Power devig) or stored "
                "two_way Power no-vig probability with positive vig evidence and valid "
                "issue timestamp; one-sided/missing evidence excluded."
            ),
            "M1": (
                "Expanding Beta(1,1)-smoothed average of prior R8-confirmed outcomes with "
                "the same market and side whose settled_at is strictly before issued_at; "
                "no prior confirmed history -> unavailable."
            ),
            "M2": "Stored p_model recorded at issue; never recomputed from current data.",
        },
        "paired_n": len(paired),
        "paired_rows_sample": [
            {
                "id": r.get("id"),
                "match_key": r.get("match_key"),
                "market": r.get("market"),
                "side": r.get("side"),
                "y": r["y"],
                "m0": r["m0"],
                "m1": r["m1"],
                "m2": r["m2"],
            }
            for r in paired[:20]
        ],
        "metrics_paired": metrics,
        "paired_loss_differences": paired_bootstrap,
        "cluster_unit": {
            "unit": "match_key",
            "justification": (
                "Multiple player props from the same match share the game environment, "
                "pace, injuries and team outcomes; resampling whole matches preserves "
                "within-match dependence and is more conservative than per-row i.i.d. bootstrap."
            ),
            "days": len({
                _match_day(r.get("match_key"), r.get("start_time")) for r in paired
            } - {None}),
        },
        "interval_coverage_m2": _interval_coverage(paired),
        "by_market": by_market,
        "by_side": by_side,
        "by_tier": by_tier,
        "sensitivity": sensitivity,
        "notes": (
            "Diagnostic comparison only; no promotion, no profitability claim and no "
            "superiority claim without sufficient prospective evidence."
        ),
    }


def _funnel_diagnostics(
    accepted_rows: Sequence[Mapping[str, Any]],
    observations: Sequence[Mapping[str, Any]],
    *,
    n_bins: int,
    min_results: int,
    min_days: int,
    bootstrap_samples: int,
    seed: int,
) -> Dict[str, Any]:
    """Diagnostic calibration by funnel segment without altering picks.

    Accepted rows use stored ``p_model``. Rejected/observational rows use stored
    ``calibrated_probability`` and are deduplicated by stable event_key. Metrics
    are withheld unless the preregistered minimum sample (results and match
    days) is met; empty results never fabricate calibration.
    """
    seen_outcomes = set()
    accepted_candidate_rows = []
    accepted_valid = []
    accepted_missing_probability = 0
    for row in sorted(
        accepted_rows,
        key=lambda r: (str(r.get("issued_at") or ""), str(r.get("id") or "")),
    ):
        key = str(row.get("outcome_key") or row.get("id") or "")
        if key in seen_outcomes:
            continue
        seen_outcomes.add(key)
        accepted_candidate_rows.append(row)
        issued, start = row.get("issued_dt"), row.get("start_dt")
        if issued is None or start is None or issued >= start:
            continue
        if row.get("result") not in ("WON", "LOST") or not (row.get("r8") or {}).get("confirmed"):
            continue
        p = _prob(row.get("p_model"))
        if p is None:
            accepted_missing_probability += 1
            continue
        accepted_valid.append({
            "p": p,
            "y": 1.0 if row.get("result") == "WON" else 0.0,
            "match_key": str(row.get("match_key") or ""),
            "start_time": row.get("start_time"),
            "issued_at": row.get("issued_at"),
        })

    unique_observations: Dict[str, Mapping[str, Any]] = {}
    for obs in sorted(
        observations,
        key=lambda o: (str(o.get("issued_at") or ""), str(o.get("id") or "")),
    ):
        key = obs.get("event_key") or json.dumps([
            str(obs.get("match_key") or ""),
            str(obs.get("player_key") or ""),
            str(obs.get("market") or ""),
            str(obs.get("side") or "").lower(),
            obs.get("line"),
        ], sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        unique_observations.setdefault(key, obs)

    segments_obs = {"rejected": [], "observational": []}
    segment_totals = {"rejected": 0, "observational": 0}
    missing_probability = {"rejected": 0, "observational": 0}
    for obs in unique_observations.values():
        classification = obs.get("classification") or (
            "observational" if _is_observational_reason(obs.get("reject_reason")) else "rejected"
        )
        classification = "observational" if classification == "observational" else "rejected"
        segment_totals[classification] += 1
        if obs.get("result") not in ("WON", "LOST") or not (obs.get("r8") or {}).get("confirmed"):
            continue
        p = _prob(obs.get("calibrated_probability"))
        if p is None:
            payload = obs.get("payload") or {}
            p = _prob(payload.get("calibrated_probability"))
        if p is None:
            missing_probability[classification] += 1
            continue
        segments_obs[classification].append({
            "p": p,
            "y": 1.0 if obs.get("result") == "WON" else 0.0,
            "match_key": str(obs.get("match_key") or ""),
            "start_time": obs.get("start_time") or obs.get("issued_at"),
            "issued_at": obs.get("issued_at"),
        })

    def cluster_brier_ci(items: Sequence[Mapping[str, Any]]) -> Optional[List[float]]:
        clusters: Dict[str, List[int]] = defaultdict(list)
        for idx, item in enumerate(items):
            clusters[str(item.get("match_key") or "")].append(idx)
        keys = [key for key in sorted(clusters) if key]
        if len(items) < 2 or len(keys) < 2:
            return None
        rng = random.Random(seed)
        samples = []
        for _ in range(max(50, int(bootstrap_samples))):
            picked = [rng.choice(keys) for _ in keys]
            idx = [i for key in picked for i in clusters[key]]
            samples.append(
                sum((items[i]["p"] - items[i]["y"]) ** 2 for i in idx) / len(idx)
            )
        samples.sort()
        return [_percentile(samples, 2.5), _percentile(samples, 97.5)]

    def summarize_segment(
        items: Sequence[Mapping[str, Any]],
        *,
        opportunities: int,
        probability_source: str,
        missing_probability_count: int,
        extra: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        days = sorted({
            day for item in items
            if (day := _match_day(item.get("match_key"), item.get("start_time")))
        })
        n_confirmed = len(items)
        sufficient = n_confirmed >= min_results and len(days) >= min_days
        metrics = None
        if n_confirmed == 0:
            sample_status = "no_results"
            metric_status = "not_computable_no_results"
        elif not sufficient:
            sample_status = "insufficient"
            metric_status = "not_computable_insufficient_sample"
        else:
            sample_status = "sufficient"
            metric_status = "computed"
            ys = [item["y"] for item in items]
            block = _model_metrics(items, "p", n_bins=n_bins, y_values=ys)
            base_rate = sum(ys) / len(ys) if ys else None
            base_brier = (
                sum((base_rate - y) ** 2 for y in ys) / len(ys)
                if ys and base_rate is not None else None
            )
            block["brier_skill_vs_base_rate"] = (
                ((base_brier - block["brier_score"]) / base_brier)
                if base_brier and block["brier_score"] is not None else None
            )
            block["brier_ci95_cluster_match_key"] = cluster_brier_ci(items)
            metrics = block
        return {
            "opportunities": int(opportunities),
            "n_confirmed_outcomes": n_confirmed,
            "n_match_days": len(days),
            "coverage_pct": round(n_confirmed / opportunities * 100.0, 2) if opportunities else 0.0,
            "missing_probability_or_unconfirmed": int(missing_probability_count),
            "sample_status": sample_status,
            "sufficient": bool(sufficient),
            "metric_status": metric_status,
            "metrics": metrics,
            "probability_source": probability_source,
            "cluster_unit": "match_key",
            **(dict(extra) if extra else {}),
        }

    accepted_segment = summarize_segment(
        accepted_valid,
        opportunities=len(accepted_candidate_rows),
        probability_source="p_model_recorded_at_issue",
        missing_probability_count=accepted_missing_probability,
    )
    rejected_segment = summarize_segment(
        segments_obs["rejected"],
        opportunities=segment_totals["rejected"],
        probability_source="calibrated_probability_recorded_at_observation",
        missing_probability_count=missing_probability["rejected"],
    )
    observational_segment = summarize_segment(
        segments_obs["observational"],
        opportunities=segment_totals["observational"],
        probability_source="calibrated_probability_recorded_at_observation",
        missing_probability_count=missing_probability["observational"],
    )
    all_items = accepted_valid + segments_obs["rejected"] + segments_obs["observational"]
    all_segment = summarize_segment(
        all_items,
        opportunities=len(accepted_candidate_rows) + len(unique_observations),
        probability_source="segment_probability_source_mixed",
        missing_probability_count=(
            accepted_missing_probability
            + missing_probability["rejected"]
            + missing_probability["observational"]
        ),
    )
    segments = {
        "accepted": accepted_segment,
        "rejected": rejected_segment,
        "observational": observational_segment,
        "all_opportunities": all_segment,
    }
    required_for_bias = ["accepted", "rejected"]
    if segment_totals["observational"] > 0:
        required_for_bias.append("observational")
    total_confirmed = sum(segments[name]["n_confirmed_outcomes"] for name in ("accepted", "rejected", "observational"))
    quantifiable = total_confirmed > 0 and all(
        segments[name]["sufficient"] for name in required_for_bias
    )
    if total_confirmed == 0:
        bias_reason = "zero_confirmed_results_no_selection_bias_estimate"
    elif quantifiable:
        bias_reason = None
    else:
        bias_reason = "insufficient_segment_sample_for_selection_bias"
    selection_bias = {
        "quantifiable": bool(quantifiable),
        "reason": bias_reason,
        "note": (
            "Selection bias is not quantifiable without confirmed rejected/observational "
            "outcomes and sufficient segment samples; no calibration is fabricated."
            if not quantifiable else
            "Descriptive segment comparison only; accepted picks are not altered and "
            "rejected observations are not converted into picks."
        ),
    }
    if quantifiable:
        a_brier = accepted_segment["metrics"]["brier_score"]
        r_brier = rejected_segment["metrics"]["brier_score"]
        selection_bias["brier_accepted_minus_rejected"] = (
            a_brier - r_brier if a_brier is not None and r_brier is not None else None
        )
    return {
        "definition": (
            "Diagnostic calibration by funnel segment. Accepted uses stored p_model; "
            "rejected and observational use stored calibrated_probability. Unique "
            "event keys avoid duplicate events; cluster unit is match_key. Metrics are "
            "computed only when the segment has >= min_results confirmed WON/LOST and "
            ">= min_match_days match days."
        ),
        "thresholds": {
            "min_results": min_results,
            "min_match_days": min_days,
            "bootstrap_samples": bootstrap_samples,
            "seed": seed,
        },
        "segments": segments,
        "selection_bias": selection_bias,
    }


def _model_fingerprint_or_none() -> Optional[str]:
    try:
        from utils.model_identity import model_fingerprint
        return model_fingerprint()
    except Exception:
        return None


class _ReadOnlyQualityProxy:
    """Minimal read-only adapter so calibration_audit quality checks can run."""

    def __init__(self, path: Path):
        self.db_path = str(path)
        self._uri = f"file:{quote(path.as_posix(), safe='/:')}?mode=ro"

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._uri, uri=True)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        return conn

    def get_latest_snapshot(self, kind: str) -> Optional[Dict[str, Any]]:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT id, created_at, kind, payload_json FROM snapshots "
                "WHERE kind=? ORDER BY id DESC LIMIT 1", (kind,)
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        return {
            "id": row["id"], "created_at": row["created_at"], "kind": row["kind"],
            "data": _json_loads(row["payload_json"]),
        }

    def trial_status(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM trial_run WHERE id=1").fetchone()
        finally:
            conn.close()
        if row is None:
            return {"state": "not_started", "status": None, "experiment_id": None}
        status = str(row["status"] or "open")
        return {
            "state": "closed" if status == "closed" else "active",
            "status": status,
            "experiment_id": row["experiment_id"],
            "started_at": row["started_at"],
            "ends_at": row["ends_at"],
            "closed_at": row["closed_at"],
            "close_reason": row["close_reason"],
            "data_snapshot_id": row["data_snapshot_id"],
            "policy": row["policy"],
            "fingerprint": row["fingerprint"],
            "model_fingerprint": row["model_fingerprint"] or row["fingerprint"],
            "prediction_count": int(row["prediction_count"] or 0),
        }


def _read_only_quality_summary(path: Path, now: datetime) -> Dict[str, Any]:
    try:
        from models.calibration_audit import build_data_quality_report
        report = build_data_quality_report(_ReadOnlyQualityProxy(path), now=now)
    except Exception as exc:
        return {
            "available": False,
            "error": f"{type(exc).__name__}: {exc}",
            "note": "Quality snapshot could not be computed read-only on this legacy copy.",
        }
    sources = {}
    for name, item in (report.get("sources") or {}).items():
        if not isinstance(item, dict):
            continue
        sources[name] = {
            "status": item.get("status"),
            "availability_status": item.get("availability_status"),
            "fresh": item.get("fresh"),
            "ok": item.get("ok"),
            "missing_rate": item.get("missing_rate"),
            "error_rate": item.get("error_rate"),
            "r7_missing_is_never_healthy": item.get("r7_missing_is_never_healthy"),
            "missing_means_healthy": item.get("missing_means_healthy"),
            "badge_codes": sorted({
                str(b.get("code")) for b in (item.get("badges") or []) if isinstance(b, dict)
            }),
        }
    availability = sources.get("availability") or {}
    return {
        "available": True,
        "overall_status": report.get("overall_status"),
        "ok": report.get("ok"),
        "r7_policy": report.get("r7_policy"),
        "r7_availability_unknown_never_healthy": (
            availability.get("r7_missing_is_never_healthy") is True
            and availability.get("missing_means_healthy") is False
        ),
        "sources": sources,
        "badge_codes": sorted({
            str(b.get("code")) for b in (report.get("badges") or []) if isinstance(b, dict)
        }),
    }


def build_prospective_readiness_report(
    db_path: str | Path,
    *,
    now: Optional[datetime] = None,
    n_bins: int = DEFAULT_N_BINS,
    bootstrap_samples: int = DEFAULT_BOOTSTRAP_SAMPLES,
    seed: int = DEFAULT_SEED,
) -> Dict[str, Any]:
    """Open ``db_path`` in read-only mode and build the full report."""
    now = now or _utc_now()
    path = Path(db_path).resolve()
    if not path.exists():
        raise FileNotFoundError(f"SQLite no encontrado: {path}")
    uri = f"file:{quote(path.as_posix(), safe='/:')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only=ON")
        triggers = _trigger_names(conn)
        snapshots, snapshot_summary = _load_snapshots(conn)
        trial_row, history = _load_trial(conn)
        result_games = _load_result_games(conn)
        predictions = _load_predictions(conn, snapshots, result_games)
        observations = _load_observations(conn, result_games)
        lineage_by_prediction = _load_lineage(conn)
        evidence_history_rows = (
            int(conn.execute("SELECT COUNT(*) FROM result_evidence").fetchone()[0])
            if _table_exists(conn, "result_evidence") else 0
        )
        current_fp = _model_fingerprint_or_none()
        trial_view = _trial_view(
            trial_row, history, snapshots, now=now, current_fingerprint=current_fp
        )
        window = _classify_window(predictions, trial_view)
        in_window_ids = set(window["in_window_ids"])
        in_window_rows = [r for r in predictions if str(r.get("id")) in in_window_ids]
        exp_fp = trial_view.get("fingerprint")
        exp_id = trial_view.get("experiment_id")
        start = _parse_ts(trial_view.get("started_at"))
        end = _parse_ts(trial_view.get("ends_at"))
        closed = _parse_ts(trial_view.get("closed_at"))
        in_window_obs = []
        if trial_view["state"] != "not_started":
            for obs in observations:
                issued = obs.get("issued_dt")
                if issued is None:
                    continue
                if exp_fp and str(obs.get("model_fingerprint") or "") != str(exp_fp):
                    continue
                obs_exp = obs.get("experiment_id")
                if exp_id and obs_exp not in (None, "") and str(obs_exp) != str(exp_id):
                    continue
                if start is not None and issued < start:
                    continue
                if end is not None and issued > end:
                    continue
                if closed is not None and issued > closed:
                    continue
                in_window_obs.append(obs)
        window_recomputed = len(in_window_rows)
        trial_view["prediction_count_recomputed_window"] = window_recomputed
        trial_view["prediction_count_recorded_matches"] = (
            trial_view.get("prediction_count_recorded") == window_recomputed
        )
        population = _population_counts(in_window_rows)
        coverage = _coverage(in_window_rows, now=now)
        thresholds = {
            "min_confirmed_results": POLICY_MIN_RESULTS,
            "observed_confirmed_results": population["confirmed_results"],
            "min_match_days": POLICY_MIN_MATCH_DAYS,
            "observed_match_days": population["confirmed_match_days"],
            "min_coverage_pct": POLICY_MIN_COVERAGE_PCT,
            "observed_coverage_pct_policy": coverage["coverage_pct_policy"],
            "observed_coverage_pct_r8_confirmed": coverage["coverage_pct_r8_confirmed"],
            "results_met": population["confirmed_results"] >= POLICY_MIN_RESULTS,
            "match_days_met": population["confirmed_match_days"] >= POLICY_MIN_MATCH_DAYS,
            "coverage_met": coverage["coverage_pct_policy"] >= POLICY_MIN_COVERAGE_PCT,
        }
        thresholds["all_met"] = bool(
            thresholds["results_met"] and thresholds["match_days_met"] and thresholds["coverage_met"]
        )
        lineage = _lineage_audit(in_window_rows, lineage_by_prediction)
        sufficiency = _sufficiency_groups(
            in_window_rows, min_results=POLICY_MIN_RESULTS, min_days=POLICY_MIN_MATCH_DAYS
        )
        funnel = _funnel(in_window_rows, in_window_obs)
        comparison = _comparison(
            in_window_rows, predictions, n_bins=n_bins,
            bootstrap_samples=bootstrap_samples, seed=seed,
            min_results=POLICY_MIN_RESULTS, min_days=POLICY_MIN_MATCH_DAYS,
        )
        diagnostics = _funnel_diagnostics(
            in_window_rows, in_window_obs,
            n_bins=n_bins, min_results=POLICY_MIN_RESULTS, min_days=POLICY_MIN_MATCH_DAYS,
            bootstrap_samples=bootstrap_samples, seed=seed,
        )
        rejected_segment = diagnostics["segments"]["rejected"]
        comparison["sensitivity"]["rejected_picks"] = {
            "computed": rejected_segment["metrics"] is not None,
            "coverage_pct": rejected_segment["coverage_pct"],
            "n_confirmed_outcomes": rejected_segment["n_confirmed_outcomes"],
            "sample_status": rejected_segment["sample_status"],
            "metric_status": rejected_segment["metric_status"],
            "probability_source": rejected_segment["probability_source"],
            "selection_bias_quantifiable": diagnostics["selection_bias"]["quantifiable"],
            "reason": (
                None if rejected_segment["metrics"] is not None
                else diagnostics["selection_bias"]["reason"] or rejected_segment["metric_status"]
            ),
        }
        r8_violations = [
            {
                "id": r.get("id"), "match_key": r.get("match_key"),
                "result": r.get("result"), "result_source": r.get("result_source"),
                "reasons": (r.get("r8") or {}).get("reasons", []),
            }
            for r in in_window_rows
            if r.get("result") in FINAL_RESULTS and not (r.get("r8") or {}).get("confirmed")
        ]
        r8_summary = {
            "confirmed_results_won_lost": population["confirmed_results"],
            "confirmed_any_result": population["confirmed_any_result"],
            "unconfirmed_results": population["unconfirmed_result"],
            "evidence_history_rows_database": evidence_history_rows,
            "new_confirmation_policy": (
                "Independent NBA and ESPN final evidences must agree on match identity, "
                "final score and player boxscore; missing provider -> pending with reason; "
                "disagreement -> review; elapsed time alone never confirms."
            ),
            "violations": r8_violations[:100],
            "violations_truncated": len(r8_violations) > 100,
            "note": (
                "A final result is counted only with result_games confirmed=1, state='confirmed', "
                "valid digest, matching source in NBA/ESPN and matching match_key; elapsed time "
                "never creates a final result. Legacy confirmed rows without two-source history "
                "remain visible but are not retroactively rewritten."
            ),
        }
        blocking: List[str] = []
        if trial_view["state"] == "not_started":
            blocking.append("no_experiment_started")
            for field in trial_view["missing_fields"]:
                blocking.append(f"missing_experiment_{field}")
        if trial_view.get("seed_snapshot") and not trial_view["seed_snapshot"].get("present"):
            blocking.append("seed_snapshot_missing")
        if window["inside_window"] == 0:
            blocking.append("no_predictions_in_window")
        if population["confirmed_results"] < POLICY_MIN_RESULTS:
            blocking.append(
                f"confirmed_results_{population['confirmed_results']}_below_{POLICY_MIN_RESULTS}"
            )
        if population["confirmed_match_days"] < POLICY_MIN_MATCH_DAYS:
            blocking.append(
                f"confirmed_match_days_{population['confirmed_match_days']}_below_{POLICY_MIN_MATCH_DAYS}"
            )
        if coverage["coverage_pct_policy"] < POLICY_MIN_COVERAGE_PCT:
            blocking.append(
                f"coverage_{coverage['coverage_pct_policy']}_below_{POLICY_MIN_COVERAGE_PCT}"
            )
        if comparison["paired_n"] == 0:
            blocking.append("no_paired_m0_m1_m2_observations")
        if comparison["model_coverage"]["M0"]["available"] == 0 and comparison["funnel_counts"]["base_outcome_eligible_r8"] > 0:
            blocking.append("m0_market_no_vig_unavailable")
        if comparison["model_coverage"]["M1"]["available"] == 0 and comparison["funnel_counts"]["base_outcome_eligible_r8"] > 0:
            blocking.append("m1_prior_confirmed_history_unavailable")
        if lineage["missing_counts"]["snapshot"]:
            blocking.append("predictions_missing_snapshot")
        if r8_violations:
            blocking.append("resolved_predictions_without_r8_confirmed_evidence")
        verdict = (
            "muestra_prospectiva_suficiente_para_evaluar"
            if thresholds["all_met"] and comparison["paired_n"] > 0 and not blocking
            else "evidencia_insuficiente"
        )
        return {
            "report_version": REPORT_VERSION,
            "generated_at": now.isoformat(),
            "source": {
                "db_path": str(path),
                "read_only": True,
                "sqlite_uri": uri,
                "tables_present": sorted([
                    r[0] for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                ]),
                "immutability_triggers_present": sorted(
                    t for t in (
                        "predictions_no_update", "predictions_no_delete",
                        "prediction_results_no_update", "prediction_results_no_delete",
                        "prediction_observations_no_update", "prediction_observations_no_delete",
                        "colombia_raw_no_update", "colombia_raw_no_delete",
                        "snapshots_seed_no_update", "snapshots_protected_no_delete",
                    ) if t in triggers
                ),
            },
            "current_code_fingerprint": current_fp,
            "verdict": verdict,
            "blocking_conditions": blocking,
            "experiment": trial_view,
            "window_counts": {
                "predictions_in_database": len(predictions),
                **{k: v for k, v in window.items() if k != "in_window_ids"},
            },
            "population": population,
            "coverage": coverage,
            "thresholds": thresholds,
            "lineage_audit": lineage,
            "r8_audit": r8_summary,
            "r7_quality_summary": _read_only_quality_summary(path, now),
            "subgroup_sufficiency": sufficiency,
            "funnel": funnel,
            "funnel_diagnostics": diagnostics,
            "comparison": comparison,
            "snapshots": {
                "summary_by_kind": snapshot_summary,
                "total": sum(v["count"] for v in snapshot_summary),
            },
            "observations_database_total": len(observations),
            "observations_in_window": len(in_window_obs),
            "methodology": {
                "policy_min_results": POLICY_MIN_RESULTS,
                "policy_min_match_days": POLICY_MIN_MATCH_DAYS,
                "policy_min_coverage_pct": POLICY_MIN_COVERAGE_PCT,
                "ece_bins": n_bins,
                "ece_bin_definition": "equal-width bins 0.00-0.10 ... 0.90-1.00; last inclusive",
                "bootstrap_samples": bootstrap_samples,
                "bootstrap_seed": seed,
                "bootstrap_cluster_unit": "match_key",
                "match_day_definition": "suffix YYYY-MM-DD of match_key (ET date in NBA keys) or start_time UTC date fallback",
                "r7_reference": "availability/injuries absence remains unknown, never healthy; verified in snapshot quality tests, not treated as zero outcome",
                "r8_reference": "only result_games confirmed evidence with matching identity is counted; new confirmations require independent NBA and ESPN agreement; no inference from elapsed time",
                "experiment_membership_reference": "durable predictions.experiment_id link at issue plus issued_at inside [started_at, min(ends_at, closed_at)] and experiment fingerprint; closed experiments remain evaluable",
                "lineage_reference": "durable prediction_lineage references to pre-inference snapshots for raw market, reconciled market input, player_stats, team_metrics, player_std, injuries, b2b and analysis_context; reconstructed only when complete and hash-verified",
                "funnel_diagnostics_reference": "diagnostic segment metrics only when segment has >= 250 confirmed WON/LOST outcomes and >= 14 match days; empty results report zero coverage and unquantifiable selection bias",
                "test_block_isolation": "this report never reads or selects parameters; production guard require_selection_split rejects test selection",
                "no_promotion": True,
            },
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Markdown renderer and CLI
# ---------------------------------------------------------------------------

def render_markdown(report: Mapping[str, Any]) -> str:
    exp = report["experiment"]
    window = report["window_counts"]
    pop = report["population"]
    thresholds = report["thresholds"]
    comp = report["comparison"]
    lines = [
        "# Informe reproducible de preparación prospectiva y comparación M0/M1/M2",
        "",
        f"- Generado (UTC): `{report['generated_at']}`",
        f"- Fuente: `{report['source']['db_path']}` (solo lectura, `{report['source']['sqlite_uri']}`)",
        f"- Versión del informe: `{report['report_version']}`",
        f"- Fingerprint actual del código: `{report.get('current_code_fingerprint')}`",
        f"- **Veredicto: `{report['verdict']}`**",
        "",
        "## 1. Experimento y ventana",
        "",
        f"- Estado: `{exp['state']}` ({exp.get('state_label')}; status DB: `{exp.get('db_status')}`)",
        f"- `experiment_id`: `{exp.get('experiment_id')}`",
        f"- Ventana: `{exp.get('started_at')}` → `{exp.get('ends_at')}`",
        f"- Fingerprint del experimento: `{exp.get('fingerprint')}` (compatible con código actual: `{exp.get('compatible_with_current_code')}`)",
        f"- Snapshot semilla: `{exp.get('seed_snapshot')}`",
        f"- Política: `{exp.get('policy')}`",
        f"- Predicciones en ventana: `{window.get('inside_window')}`; excluidas fuera de ventana: `{window.get('excluded_outside_window')}` "
        f"(antes `{window.get('excluded_before_window')}`, después `{window.get('excluded_after_window')}`, tras cierre `{window.get('excluded_after_closed_at')}`, fingerprint mismatch `{window.get('excluded_fingerprint_mismatch')}`, experiment_id mismatch `{window.get('excluded_experiment_id_mismatch')}`, sin vínculo `{window.get('excluded_unlinked_experiment')}`)",
        f"- Predicciones en la base: `{window.get('predictions_in_database')}`; observaciones en ventana: `{report.get('observations_in_window')}` / base `{report.get('observations_database_total')}`",
        "",
        "## 2. Preparación y umbrales de política",
        "",
        f"- Resueltas (WON/LOST R8): **{pop['resolved']}** (ganadas {pop['resolved_won']}, perdidas {pop['resolved_lost']}); pendientes {pop['pending']}; void {pop['void']}; excluidas {pop['excluded']}; resultado sin confirmación R8 {pop['unconfirmed_result']}",
        f"- Resultados confirmados: **{pop['confirmed_results']}**; jornadas independientes confirmadas: **{pop['confirmed_match_days']}**",
        f"- Cobertura (definición de validation.py): **{report['coverage']['coverage_pct_policy']}%** ({report['coverage']['resolved_policy']}/{report['coverage']['matured']} maduradas); cobertura R8 confirmada: {report['coverage']['coverage_pct_r8_confirmed']}%",
        f"- Umbrales: 250 resultados ({'OK' if thresholds['results_met'] else 'NO'}), 14 jornadas ({'OK' if thresholds['match_days_met'] else 'NO'}), cobertura 98% ({'OK' if thresholds['coverage_met'] else 'NO'}); **todos: {'SÍ' if thresholds['all_met'] else 'NO'}**",
        f"- Condiciones faltantes: {', '.join(report['blocking_conditions']) or 'ninguna'}",
        "",
        "## 3. Comparación emparejada M0/M1/M2",
        "",
        f"- Población emparejada: **n={comp['paired_n']}**; base elegible R8: {comp['funnel_counts']['base_outcome_eligible_r8']}; duplicados de outcome_key excluidos: {comp['funnel_counts']['duplicate_outcome_keys_excluded']}",
        f"- Exclusiones base: `{comp['funnel_counts']['exclusions']}`",
    ]
    if comp["paired_n"] == 0:
        lines.append("- **M0/M1/M2 no pueden calcularse todavía con observaciones emparejadas.**")
    for model in ("M0", "M1", "M2"):
        cov = comp["model_coverage"][model]
        m = comp["metrics_paired"][model]
        lines.append(
            f"- {model}: disponibles {cov['available']}/{cov['base_eligible']} ({cov['coverage_pct']}%), "
            f"exclusiones `{cov['exclusion_reasons']}`; métricas emparejadas: "
            f"Brier={m.get('brier_score')}, LogLoss={m.get('log_loss')}, ECE={m.get('ece')}, n={m.get('n')}"
        )
    if comp["paired_n"]:
        lines.append("")
        lines.append("| Modelo | n | Brier | LogLoss | ECE | BSS vs M0 | Sharpness |")
        lines.append("|---|---:|---:|---:|---:|---:|---:|")
        for model in ("M0", "M1", "M2"):
            m = comp["metrics_paired"][model]
            sh = (m.get("sharpness") or {}).get("mean_abs_deviation_from_0_5")
            lines.append(
                f"| {model} | {m['n']} | {m.get('brier_score')} | {m.get('log_loss')} | {m.get('ece')} | "
                f"{m.get('brier_skill_vs_m0')} | {sh} |"
            )
        lines.append("")
        lines.append("Diferencias emparejadas (media de pérdida A−B; negativo favorece A; bootstrap agrupado por `match_key`):")
        for pair, diff in comp["paired_loss_differences"].items():
            b = diff["brier_difference"]
            l = diff["log_loss_difference"]
            lines.append(
                f"- {pair}: Brier {b['mean']} IC95 {b['ci95']} ({b['insufficient_reason'] or 'ok'}); "
                f"LogLoss {l['mean']} IC95 {l['ci95']} ({l['insufficient_reason'] or 'ok'}); "
                f"clusters={diff['clusters']}"
            )
    lines += [
        "",
        "## 4. Cobertura de intervalos P05–P95 (M2, filas emparejadas)",
        "",
        f"- Explícitos: {comp['interval_coverage_m2']['explicit']}",
        f"- Aproximaciones: {comp['interval_coverage_m2']['approximation']}",
        f"- Combinado: {comp['interval_coverage_m2']['combined']}",
        "",
        "## 5. Sensibilidad y poblaciones",
        "",
        f"- Todas las oportunidades: aceptadas {comp['population_definitions']['all_opportunities_observed']}; rechazos/observacionales en ventana: {report['funnel']['observed_opportunities']}",
        f"- Cobertura de resultados de observaciones: `{report['funnel'].get('observation_result_coverage')}`",
        f"- Funnel por categoría: `{report['funnel']['by_category']}`",
        f"- Sensibilidad M2 emparejado vs M2 disponible: `{comp['sensitivity']['paired_vs_m2_available']}`",
        f"- Picks rechazados: `{comp['sensitivity']['rejected_picks']}`",
        f"- Sesgo de selección: `{report['funnel'].get('selection_bias')}`",
        f"- Diagnóstico por segmento del embudo (solo si muestra suficiente): `{ {k: {kk: vv for kk, vv in v.items() if kk in ('n_confirmed_outcomes','opportunities','coverage_pct','n_match_days','sample_status','metric_status')} for k, v in report['funnel_diagnostics']['segments'].items()} }`",
        "",
        "## 6. Linaje, R8 y subgrupos",
        "",
        f"- Linaje faltante: `{report['lineage_audit']['missing_counts']}`; flags: `{report['lineage_audit']['integrity_flags']}`",
        f"- Reconstrucción: `{report['lineage_audit']['reconstructibility_counts']}` (completo verificable / parcial / sin evidencia suficiente)",
        f"- R8: confirmados WON/LOST {report['r8_audit']['confirmed_results_won_lost']}; resultados sin evidencia confirmada {report['r8_audit']['unconfirmed_results']}; evidencia histórica {report['r8_audit'].get('evidence_history_rows_database')} filas; política: {report['r8_audit'].get('new_confirmation_policy')}",
        f"- R7/calidad read-only: `{report.get('r7_quality_summary')}`",
        "- Suficiencia por mercado: " + ", ".join(
            f"{k}={v['n_confirmed_resolved']}/{v['sample_status']}" for k, v in report["subgroup_sufficiency"]["by_market"].items()
        ),
        "- Suficiencia por lado: " + ", ".join(
            f"{k}={v['n_confirmed_resolved']}/{v['sample_status']}" for k, v in report["subgroup_sufficiency"]["by_side"].items()
        ),
        "",
        "## 7. Metodología",
        "",
        "```json",
        json.dumps(report["methodology"], indent=2, ensure_ascii=False),
        "```",
        "",
        "> Diagnóstico de solo lectura. No promueve pesos, no cambia la política de recomendaciones, no declara rentabilidad ni superioridad predictiva.",
        "",
    ]
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Informe read-only de preparación prospectiva M0/M1/M2")
    parser.add_argument("--db", required=True, help="Ruta a la copia SQLite (se abre en mode=ro)")
    parser.add_argument("--format", choices=("json", "markdown"), default="markdown")
    parser.add_argument("--output", default=None, help="Archivo de salida (opcional; nunca debe ser la DB)")
    parser.add_argument("--now", default=None, help="Timestamp UTC ISO para reproducir el corte")
    parser.add_argument("--n-bins", type=int, default=DEFAULT_N_BINS)
    parser.add_argument("--bootstrap-samples", type=int, default=DEFAULT_BOOTSTRAP_SAMPLES)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    args = parser.parse_args(argv)
    now = _parse_ts(args.now) if args.now else None
    report = build_prospective_readiness_report(
        args.db, now=now, n_bins=args.n_bins,
        bootstrap_samples=args.bootstrap_samples, seed=args.seed,
    )
    text = render_markdown(report) if args.format == "markdown" else json.dumps(report, indent=2, ensure_ascii=False)
    if args.output:
        out = Path(args.output).resolve()
        if out == Path(args.db).resolve():
            raise SystemExit("--output no puede ser la base de datos")
        out.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
