"""Diagnosticos de calibracion prospectiva y calidad de fuentes.

Este modulo es solo de lectura/diagnostico: no modifica pesos, probabilidades
ni predicciones emitidas. Calcula metricas sobre ``predictions`` +
``prediction_observations`` (aceptadas, rechazadas, observacionales, resueltas
y pendientes) y chequeos de calidad por fuente (``colombia_raw``, ``injuries``,
``availability``, ``schedule`` y ``snapshots``) para auditoria offline y para
futuros badges de UX.

Cada diagnostico/badge expone como minimo:
``source``, ``code``, ``level``, ``message``, ``observed_at`` y ``details``.
Los niveles posibles son ``info``, ``warning``, ``error`` y ``critical``.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import config

try:  # numpy esta en requirements; fallback minimo para fixtures aislados.
    import numpy as np
except Exception:  # pragma: no cover
    np = None


Z_90 = 1.6448536269514722
DEFAULT_ECE_BINS = 10
DEFAULT_AVAILABILITY_MAX_AGE_MIN = 180.0
DEFAULT_SCHEDULE_TOLERANCE_MIN = 20.0
BADGE_LEVELS = ("info", "warning", "error", "critical")
BADGE_REQUIRED_FIELDS = ("source", "code", "level", "message", "observed_at", "details")
SCOPE_VALUES = ("global", "event", "player", "prediction")
AVAILABILITY_STATES = (
    "available",
    "missing",
    "failed",
    "not_consulted",
    "stale",
    "conflict",
    "partial",
)
_STATUS_TO_AVAILABILITY = {
    "ok": "available",
    "degraded": "partial",
    "partial": "partial",
    "stale": "stale",
    "missing": "missing",
    "conflict": "conflict",
    "error": "failed",
}
_IMMUTABLE_SNAPSHOT_KINDS = frozenset(
    {"baseline_seed", "rebaseline_seed", "experiment_seed", "preflight_report",
     "preflight_report_original", "legacy_trial_archive", "analysis_run_manifest"}
)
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
OBSERVATION_ROLE_BY_SNAPSHOT_KIND = {
    "colombia_raw": "colombia_raw_provider",
    "colombia_input": "colombia_market_input",
    "player_stats": "player_stats",
    "team_metrics": "team_metrics",
    "player_std": "player_std",
    "injuries": "injuries",
    "b2b": "b2b",
    "analysis_context": "analysis_context",
}
LINEAGE_DIAGNOSTICS_POLICY = "lineage_population_diagnostics_v1"
QUALITY_AGGREGATE_POLICY = "quality_aggregate_v2_real_failures_exclude_valid_historical_limitations"
_OBSERVATIONAL_REASONS = frozenset(
    {
        "observational",
        "needs_review",
        "one_sided",
        "not_bettable",
        "paper_signal",
        "review_blocked",
        "review",
    }
)
R7_POLICY = (
    "R7: fallo de fuente, dato faltante o envio no realizado nunca implica "
    "jugador sano; se reporta como desconocido/missing."
)


# ---------------------------------------------------------------------------
# Utilidades comunes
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
        except ValueError:
            return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _finite_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _payload(row: Any) -> Dict[str, Any]:
    if not isinstance(row, Mapping):
        return {}
    payload = row.get("payload")
    if isinstance(payload, dict):
        return payload
    raw = row.get("payload_json")
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _badge(
    source: str,
    code: str,
    level: str,
    message: str,
    *,
    observed_at: datetime,
    details: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    level = str(level).strip().lower()
    if level not in BADGE_LEVELS:
        raise ValueError(f"nivel de badge invalido: {level!r}")
    stamp = observed_at.isoformat() if isinstance(observed_at, datetime) else str(observed_at)
    return {
        "source": source,
        "code": code,
        "level": level,
        "message": message,
        "observed_at": stamp,
        "details": dict(details or {}),
    }


def _canonical_hash(payload: Any) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _pair_metric(probabilities: Sequence[float], outcomes: Sequence[float]) -> Optional[Tuple[float, float]]:
    pairs = [
        (float(p), float(y))
        for p, y in zip(probabilities, outcomes)
        if p is not None and y is not None and math.isfinite(float(p)) and math.isfinite(float(y))
    ]
    if not pairs:
        return None
    ps = [min(1.0, max(0.0, p)) for p, _ in pairs]
    ys = [1.0 if y >= 0.5 else 0.0 for _, y in pairs]
    brier = _mean([(p - y) ** 2 for p, y in zip(ps, ys)])
    eps = 1e-6
    losses = []
    for p, y in zip(ps, ys):
        q = min(1.0 - eps, max(eps, p))
        losses.append(-(y * math.log(q) + (1.0 - y) * math.log(1.0 - q)))
    return brier, _mean(losses)


def brier_score(probabilities: Sequence[float], outcomes: Sequence[float]) -> Optional[float]:
    values = _pair_metric(probabilities, outcomes)
    return values[0] if values else None


def log_loss(probabilities: Sequence[float], outcomes: Sequence[float]) -> Optional[float]:
    values = _pair_metric(probabilities, outcomes)
    return values[1] if values else None


def calibration_bins(
    probabilities: Sequence[float],
    outcomes: Sequence[float],
    n_bins: int = DEFAULT_ECE_BINS,
) -> List[Dict[str, Any]]:
    """Reliability bins de igual ancho (ultimo bin inclusivo en 1.0)."""
    n_bins = max(1, int(n_bins))
    pairs = [
        (float(p), 1.0 if float(y) >= 0.5 else 0.0)
        for p, y in zip(probabilities, outcomes)
        if p is not None and y is not None and math.isfinite(float(p)) and math.isfinite(float(y))
    ]
    edges = [idx / n_bins for idx in range(n_bins + 1)]
    total = len(pairs)
    bins: List[Dict[str, Any]] = []
    for idx in range(n_bins):
        lo, hi = edges[idx], edges[idx + 1]
        if idx == n_bins - 1:
            bucket = [(p, y) for p, y in pairs if lo <= p <= hi]
        else:
            bucket = [(p, y) for p, y in pairs if lo <= p < hi]
        count = len(bucket)
        if count:
            pred_mean = _mean([p for p, _ in bucket])
            obs_rate = _mean([y for _, y in bucket])
        else:
            pred_mean = 0.0
            obs_rate = 0.0
        bins.append(
            {
                "bin": f"{lo:.1f}-{hi:.1f}",
                "lo": round(lo, 6),
                "hi": round(hi, 6),
                "n": count,
                "weight": round(count / total, 6) if total else 0.0,
                "predicted_mean": pred_mean,
                "observed_rate": obs_rate,
                "gap": abs(pred_mean - obs_rate) if count else 0.0,
            }
        )
    return bins


def expected_calibration_error(
    probabilities: Sequence[float],
    outcomes: Sequence[float],
    n_bins: int = DEFAULT_ECE_BINS,
) -> Optional[float]:
    bins = calibration_bins(probabilities, outcomes, n_bins=n_bins)
    total = sum(item["n"] for item in bins)
    if not total:
        return None
    return sum((item["n"] / total) * item["gap"] for item in bins)


# ---------------------------------------------------------------------------
# Auditoria de calibracion prospectiva
# ---------------------------------------------------------------------------
def _extract_interval(row: Mapping[str, Any], payload: Mapping[str, Any]) -> Optional[Tuple[float, float, str]]:
    for low_key, high_key in (
        ("p05", "p95"),
        ("projection_p05", "projection_p95"),
        ("stat_p05", "stat_p95"),
        ("interval_p05", "interval_p95"),
    ):
        for source in (payload, row):
            if low_key in source and high_key in source:
                low = _finite_float(source.get(low_key))
                high = _finite_float(source.get(high_key))
                if low is not None and high is not None and low <= high:
                    return low, high, "explicit_p05_p95"
    center = None
    for key in ("projection", "base_projection"):
        center = _finite_float(payload.get(key))
        if center is None:
            center = _finite_float(row.get(key))
        if center is not None:
            break
    std = _finite_float(payload.get("std"))
    if std is None:
        std = _finite_float(row.get("std"))
    if center is not None and std is not None and std >= 0:
        return max(0.0, center - Z_90 * std), center + Z_90 * std, "projection_pm_1p645_std"
    return None


def _interval_coverage(entries: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    interval_n = 0
    interval_covered = 0
    interval_missing = 0
    interval_methods: Counter = Counter()
    for item in entries:
        if item.get("actual_value") is None:
            interval_missing += 1
            continue
        interval = _extract_interval(item["row"], item["payload"])
        if interval is None:
            interval_missing += 1
            continue
        low, high, method = interval
        interval_n += 1
        interval_methods[method] += 1
        if low <= float(item["actual_value"]) <= high:
            interval_covered += 1
    return {
        "n": interval_n,
        "covered": interval_covered,
        "coverage": (interval_covered / interval_n) if interval_n else None,
        "coverage_pct": round((interval_covered / interval_n) * 100.0, 2) if interval_n else None,
        "target": 0.90,
        "missing_interval_or_actual": interval_missing,
        "methods": dict(interval_methods),
        "definition": (
            "Fraccion de resultados reales dentro del intervalo P05-P95 "
            "(explicito si existe; si no, proyeccion +/- 1.645*std)."
        ),
    }


def _metric_block(entries: Sequence[Mapping[str, Any]], n_bins: int) -> Dict[str, Any]:
    p_values = [item["p_model"] for item in entries]
    y_values = [item["y"] for item in entries]
    return {
        "n": len(entries),
        "brier_score": brier_score(p_values, y_values),
        "log_loss": log_loss(p_values, y_values),
        "ece": expected_calibration_error(p_values, y_values, n_bins=n_bins),
        "calibration_bins": calibration_bins(p_values, y_values, n_bins=n_bins),
        "interval_coverage_p05_p95": _interval_coverage(entries),
    }


def _sample_metadata(n: int, minimum: int, *, no_predictions: bool = False) -> Dict[str, Any]:
    if no_predictions:
        return {
            "has_results": False,
            "sample_status": "no_predictions",
            "metric_status": "not_computable_no_predictions",
        }
    if n <= 0:
        return {
            "has_results": False,
            "sample_status": "no_resolved_results",
            "metric_status": "not_computable_no_results",
        }
    if n < minimum:
        return {
            "has_results": True,
            "sample_status": "insufficient_sample",
            "metric_status": "diagnostic_only_insufficient_sample",
        }
    return {
        "has_results": True,
        "sample_status": "available",
        "metric_status": "available",
    }


def _evaluated_period(entries: Sequence[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    stamps = []
    for item in entries:
        row = item.get("row") if isinstance(item, Mapping) else None
        if not isinstance(row, Mapping):
            continue
        parsed = _parse_ts(row.get("issued_at"))
        if parsed is not None:
            stamps.append(parsed)
    if not stamps:
        return None
    return {
        "start": min(stamps).isoformat(),
        "end": max(stamps).isoformat(),
        "timezone": "UTC",
    }


def _is_observational_reason(reason: str) -> bool:
    normalized = str(reason or "").strip().lower()
    if normalized in _OBSERVATIONAL_REASONS:
        return True
    return any(token in normalized for token in ("review", "observ", "one_sided", "paper", "not_bettable"))


def _obs_metric_entry(obs: Mapping[str, Any], payload: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    result = obs.get("result")
    if isinstance(result, str):
        result = result.upper()
    if result not in ("WON", "LOST"):
        return None
    p = _finite_float(obs.get("p_model"))
    if p is None:
        p = _finite_float(obs.get("calibrated_probability"))
    if p is None:
        p = _finite_float(payload.get("calibrated_probability"))
    if p is None:
        p = _finite_float(payload.get("model_probability"))
    if p is None:
        p = _finite_float(obs.get("raw_probability"))
    if p is None:
        return None
    return {
        "row": obs,
        "payload": payload,
        "p_model": min(1.0, max(0.0, p)),
        "y": 1.0 if result == "WON" else 0.0,
        "actual_value": _finite_float(obs.get("actual_value")),
    }


def compute_calibration_audit(
    predictions: Iterable[Mapping[str, Any]],
    observations: Optional[Iterable[Mapping[str, Any]]] = None,
    *,
    now: Optional[datetime] = None,
    experiment: Optional[Mapping[str, Any]] = None,
    n_bins: int = DEFAULT_ECE_BINS,
) -> Dict[str, Any]:
    """Calcula Brier/LogLoss/ECE, cobertura P05-P95 y rechazos por motivo."""
    now = now or _utc_now()
    rows = [dict(row) for row in (predictions or [])]
    observations = [dict(row) for row in (observations or [])]

    exp_start = exp_end = None
    if experiment is not None:
        exp_start = _parse_ts(experiment.get("started_at"))
        exp_end = _parse_ts(experiment.get("ends_at"))

    rows.sort(key=lambda row: (str(row.get("issued_at") or ""), str(row.get("id") or "")))
    counts = Counter()
    valid: List[Dict[str, Any]] = []
    resolved_market: List[Tuple[float, float]] = []
    excluded_duplicate_keys: set = set()

    for row in rows:
        counts["input_predictions"] += 1
        payload = _payload(row)
        style = str(row.get("market_style") or payload.get("market_style") or "two_way")
        if style != "two_way":
            counts["skipped_non_two_way"] += 1
            continue
        if experiment is not None:
            issued = _parse_ts(row.get("issued_at"))
            if issued is None or (exp_start is not None and issued < exp_start) or (exp_end is not None and issued > exp_end):
                counts["excluded_outside_experiment"] += 1
                continue
        outcome_key = row.get("outcome_key")
        if outcome_key is not None and outcome_key in excluded_duplicate_keys:
            counts["duplicates"] += 1
            continue
        start_dt = _parse_ts(row.get("start_time"))
        issued_dt = _parse_ts(row.get("issued_at"))
        if start_dt is not None and issued_dt is not None and issued_dt >= start_dt:
            counts["invalid_issued_after_start"] += 1
            continue
        if outcome_key is not None:
            excluded_duplicate_keys.add(outcome_key)
        result = row.get("result")
        if isinstance(result, str):
            result = result.upper()
        if result in ("VOID", "EXCLUDED"):
            counts["void_or_excluded"] += 1
            continue
        if result not in ("WON", "LOST"):
            counts["unresolved"] += 1
            continue
        p_model = _finite_float(row.get("p_model"))
        if p_model is None:
            p_model = _finite_float(payload.get("model_probability"))
        if p_model is None:
            counts["missing_probability"] += 1
            continue
        p_market = _finite_float(row.get("p_market"))
        if p_market is None:
            p_market = _finite_float(payload.get("market_probability"))
        y = 1.0 if result == "WON" else 0.0
        actual_value = _finite_float(row.get("actual_value"))
        valid.append(
            {
                "row": row,
                "payload": payload,
                "p_model": min(1.0, max(0.0, p_model)),
                "p_market": None if p_market is None else min(1.0, max(0.0, p_market)),
                "y": y,
                "actual_value": actual_value,
            }
        )
        if p_market is not None:
            resolved_market.append((min(1.0, max(0.0, p_market)), y))

    overall_block = _metric_block(valid, n_bins)
    brier_model = overall_block["brier_score"]
    logloss_model = overall_block["log_loss"]
    ece_model = overall_block["ece"]
    bins = overall_block["calibration_bins"]
    interval_coverage = overall_block["interval_coverage_p05_p95"]

    if resolved_market:
        market_p = [p for p, _ in resolved_market]
        market_y = [y for _, y in resolved_market]
        brier_market = brier_score(market_p, market_y)
        logloss_market = log_loss(market_p, market_y)
        ece_market = expected_calibration_error(market_p, market_y, n_bins=n_bins)
    else:
        brier_market = logloss_market = ece_market = None

    # Tasa de rechazo y separacion rejected/observational por reject_reason.
    reason_counts: Counter = Counter()
    rejected_reasons: Counter = Counter()
    observational_reasons: Counter = Counter()
    rejected_resolved: List[Dict[str, Any]] = []
    observational_resolved: List[Dict[str, Any]] = []
    for obs in observations:
        payload = _payload(obs)
        reason = str(
            obs.get("reject_reason")
            or payload.get("reject_reason")
            or payload.get("reason")
            or "observational"
        ).strip() or "observational"
        reason_counts[reason] += 1
        observational = _is_observational_reason(reason)
        if observational:
            observational_reasons[reason] += 1
        else:
            rejected_reasons[reason] += 1
        entry = _obs_metric_entry(obs, payload)
        if entry is not None:
            if observational:
                observational_resolved.append(entry)
            else:
                rejected_resolved.append(entry)

    observations_total = sum(reason_counts.values())
    predictions_total = len(rows)
    candidates_total = observations_total + predictions_total
    by_reason = {}
    for reason, count in sorted(reason_counts.items(), key=lambda pair: (-pair[1], pair[0])):
        by_reason[reason] = {
            "count": int(count),
            "rate": round(count / observations_total, 6) if observations_total else 0.0,
            "rate_pct": round((count / observations_total) * 100.0, 2) if observations_total else 0.0,
            "candidate_rate_pct": round((count / candidates_total) * 100.0, 2) if candidates_total else 0.0,
            "classification": "observational" if _is_observational_reason(reason) else "rejected",
        }
    rejections = {
        "observations_total": observations_total,
        "predictions_total": predictions_total,
        "rejection_rate": round(observations_total / candidates_total, 6) if candidates_total else 0.0,
        "rejection_rate_pct": round((observations_total / candidates_total) * 100.0, 2) if candidates_total else 0.0,
        "by_reason": by_reason,
        "top_reason": next(iter(by_reason), None),
        "rejected_total": sum(rejected_reasons.values()),
        "observational_total": sum(observational_reasons.values()),
    }

    rejected_block = _metric_block(rejected_resolved, n_bins)
    observational_block = _metric_block(observational_resolved, n_bins)
    pending_count = int(counts.get("unresolved", 0))
    minimum_sample = int(getattr(config, "PAPER_TARGET_CALIBRATION_TOTAL", 250))
    accepted_meta = _sample_metadata(
        len(valid), minimum_sample, no_predictions=predictions_total == 0
    )
    if predictions_total and len(valid) == 0:
        accepted_meta = {
            "has_results": False,
            "sample_status": "no_resolved_results",
            "metric_status": "not_computable_no_results",
        }
    rejected_meta = _sample_metadata(len(rejected_resolved), minimum_sample)
    if int(rejections["rejected_total"]) and len(rejected_resolved) == 0:
        rejected_meta = {
            "has_results": False,
            "sample_status": "no_results_evaluable",
            "metric_status": "not_computable_no_results",
        }
    observational_meta = _sample_metadata(len(observational_resolved), minimum_sample)
    if int(rejections["observational_total"]) and len(observational_resolved) == 0:
        observational_meta = {
            "has_results": False,
            "sample_status": "no_results_evaluable",
            "metric_status": "not_computable_no_results",
        }
    accepted_period = _evaluated_period(valid)
    rejected_period = _evaluated_period(rejected_resolved)
    observational_period = _evaluated_period(observational_resolved)
    segments = {
        "accepted": {
            "n": predictions_total,
            "n_resolved": len(valid),
            "n_pending": pending_count,
            "n_void_or_excluded": int(counts.get("void_or_excluded", 0)),
            "brier_score": brier_model,
            "log_loss": logloss_model,
            "ece": ece_model,
            "calibration_bins": bins,
            "interval_coverage_p05_p95": interval_coverage,
            "evaluated_period": accepted_period,
            "probability_source": "model_probability_recorded_at_issue",
            **accepted_meta,
        },
        "rejected": {
            "n": int(rejections["rejected_total"]),
            "n_resolved": rejected_block["n"],
            "brier_score": rejected_block["brier_score"],
            "log_loss": rejected_block["log_loss"],
            "ece": rejected_block["ece"],
            "calibration_bins": rejected_block["calibration_bins"],
            "interval_coverage_p05_p95": rejected_block["interval_coverage_p05_p95"],
            "evaluated_period": rejected_period,
            "probability_source": "calibrated_probability_recorded_diagnostic",
            **rejected_meta,
            "by_reason": {
                reason: {
                    "count": int(count),
                    "rate_pct": round(count / max(1, int(rejections["rejected_total"])) * 100.0, 2),
                }
                for reason, count in sorted(rejected_reasons.items())
            },
        },
        "observational": {
            "n": int(rejections["observational_total"]),
            "n_resolved": observational_block["n"],
            "brier_score": observational_block["brier_score"],
            "log_loss": observational_block["log_loss"],
            "ece": observational_block["ece"],
            "calibration_bins": observational_block["calibration_bins"],
            "interval_coverage_p05_p95": observational_block["interval_coverage_p05_p95"],
            "evaluated_period": observational_period,
            "probability_source": "calibrated_probability_recorded_diagnostic",
            **observational_meta,
            "by_reason": {
                reason: {
                    "count": int(count),
                    "rate_pct": round(count / max(1, int(rejections["observational_total"])) * 100.0, 2),
                }
                for reason, count in sorted(observational_reasons.items())
            },
        },
        "resolved": {
            "n": len(valid),
            "brier_score": brier_model,
            "log_loss": logloss_model,
            "ece": ece_model,
            "calibration_bins": bins,
            "interval_coverage_p05_p95": interval_coverage,
            "evaluated_period": accepted_period,
            "probability_source": "model_probability_recorded_at_issue",
            **accepted_meta,
        },
        "pending": {
            "n": pending_count,
            "has_results": False,
            "sample_status": "pending_results",
            "metric_status": "not_computable_pending_results",
            "brier_score": None,
            "log_loss": None,
            "ece": None,
            "calibration_bins": [],
            "interval_coverage_p05_p95": None,
            "evaluated_period": None,
            "probability_source": None,
        },
    }

    return {
        "generated_at": now.isoformat(),
        "observed_at": now.isoformat(),
        "scope": "global",
        "n_predictions": len(rows),
        "n_resolved": len(valid),
        "n_pending": pending_count,
        "pending_excluded_from_metrics": True,
        "min_calibration_sample": minimum_sample,
        "sample_status": accepted_meta["sample_status"],
        "metric_status": accepted_meta["metric_status"],
        "has_results": accepted_meta["has_results"],
        "evaluated_period": accepted_period,
        "probability_source": "model_probability_recorded_at_issue",
        "probability_source_note": (
            "p_model es la probabilidad final registrada al emitir la decision original; "
            "calibrated_probability solo se usa en observaciones y se etiqueta como diagnostico."
        ),
        "brier_score": brier_model,
        "log_loss": logloss_model,
        "ece": ece_model,
        "brier_model": brier_model,
        "log_loss_model": logloss_model,
        "ece_model": ece_model,
        "brier_market": brier_market,
        "log_loss_market": logloss_market,
        "ece_market": ece_market,
        "calibration_bins": bins,
        "ece_bins": max(1, int(n_bins)),
        "interval_coverage_p05_p95": interval_coverage,
        "rejections": rejections,
        "segments": segments,
        "observation_count": observations_total,
        "counts": dict(counts),
        "notes": (
            "Metricas diagnosticas sobre predicciones congeladas; no implican "
            "superioridad frente al mercado ni rentabilidad. Las predicciones "
            "pendientes quedan excluidas de Brier, LogLoss, ECE y cobertura."
        ),
    }


def _db_context(db: Any, now: datetime) -> Dict[str, Any]:
    experiment = {}
    try:
        raw_experiment = db.trial_status(now)
        if isinstance(raw_experiment, Mapping):
            experiment = dict(raw_experiment)
    except Exception:
        experiment = {}
    fingerprint = None
    try:
        from utils.model_identity import current_model_fingerprint
        fingerprint = current_model_fingerprint(db)
    except Exception:
        fingerprint = None
    experiment_fingerprint = experiment.get("fingerprint") or experiment.get("model_fingerprint")
    return {
        "experiment": experiment,
        "model": {
            "version": config.VERSION,
            "current_fingerprint": fingerprint,
            "experiment_fingerprint": experiment_fingerprint,
            "compatible": experiment.get("compatible") if experiment else None,
        },
        "experiment_id": experiment.get("experiment_id"),
        "model_version": config.VERSION,
        "model_fingerprint": fingerprint,
    }


def _apply_context(report: Dict[str, Any], context: Mapping[str, Any]) -> Dict[str, Any]:
    report["scope"] = report.get("scope") or "global"
    report["experiment_id"] = context.get("experiment_id")
    report["model_version"] = context.get("model_version")
    report["model_fingerprint"] = context.get("model_fingerprint")
    return report


def _enrich_quality_context(
    report: Dict[str, Any], context: Mapping[str, Any]
) -> Dict[str, Any]:
    _apply_context(report, context)
    for source_report in (report.get("sources") or {}).values():
        if not isinstance(source_report, dict):
            continue
        source_report["experiment_id"] = context.get("experiment_id")
        source_report["model_version"] = context.get("model_version")
        source_report["model_fingerprint"] = context.get("model_fingerprint")
        for badge in source_report.get("badges", []):
            badge["experiment_id"] = context.get("experiment_id")
            badge["model_version"] = context.get("model_version")
            badge["model_fingerprint"] = context.get("model_fingerprint")
            badge.setdefault("scope", "global")
    for badge in report.get("badges", []):
        badge["experiment_id"] = context.get("experiment_id")
        badge["model_version"] = context.get("model_version")
        badge["model_fingerprint"] = context.get("model_fingerprint")
        badge.setdefault("scope", "global")
    return report


def build_calibration_audit(
    db: Any,
    *,
    now: Optional[datetime] = None,
    experiment: Optional[Mapping[str, Any]] = None,
    n_bins: int = DEFAULT_ECE_BINS,
) -> Dict[str, Any]:
    """Lee ``predictions`` + ``prediction_observations`` de SQLite y audita."""
    now = now or _utc_now()
    from storage.invalidation import invalidated_ids
    conn = db._connect()
    try:
        invalid_predictions = invalidated_ids(conn, "prediction")
        invalid_observations = invalidated_ids(conn, "observation")
        predictions = [
            dict(row)
            for row in conn.execute(
                """SELECT p.*, r.actual_value AS actual_value, r.result AS result,
                          r.source AS result_source
                   FROM predictions p
                   LEFT JOIN prediction_results r ON r.prediction_id = p.id
                   ORDER BY p.issued_at, p.id"""
            ).fetchall()
            if str(row["id"]) not in invalid_predictions
        ]
        tables = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "prediction_observation_results" in tables:
            observations = [
                dict(row)
                for row in conn.execute(
                    """SELECT o.*, r.actual_value AS actual_value, r.result AS result,
                              r.settled_at AS result_settled_at, r.source AS result_source,
                              r.r8_confirmed AS r8_confirmed, r.event_key AS event_key
                       FROM prediction_observations o
                       LEFT JOIN prediction_observation_results r
                         ON r.observation_id = o.id
                       ORDER BY o.issued_at, o.id"""
                ).fetchall()
                if str(row["id"]) not in invalid_observations
            ]
        else:
            observations = [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM prediction_observations ORDER BY issued_at, id"
                ).fetchall()
                if str(row["id"]) not in invalid_observations
            ]
    finally:
        conn.close()
    report = compute_calibration_audit(
        predictions,
        observations,
        now=now,
        experiment=experiment,
        n_bins=n_bins,
    )
    context = _db_context(db, now)
    _apply_context(report, context)
    for segment in report.get("segments", {}).values():
        segment["scope"] = "global"
        segment["experiment_id"] = context.get("experiment_id")
        segment["model_version"] = context.get("model_version")
        segment["model_fingerprint"] = context.get("model_fingerprint")
    return report


def _probability(value: Any, *, percent: bool = False) -> Optional[float]:
    number = _finite_float(value)
    if number is None:
        return None
    if percent or number > 1.0:
        number /= 100.0
    if number < 0.0 or number > 1.0:
        return None
    return number


def _snapshot_fields(row: Mapping[str, Any], now: datetime) -> Dict[str, Any]:
    snapshot_id = row.get("data_snapshot_id")
    created = _parse_ts(row.get("snapshot_created_at"))
    age_seconds = _age_from(created, now)
    return {
        "snapshot_id": int(snapshot_id) if snapshot_id is not None else None,
        "snapshot_present": bool(row.get("snapshot_present")),
        "snapshot_kind": row.get("snapshot_kind"),
        "captured_at": created.isoformat() if created else None,
        "age_seconds": round(age_seconds, 2) if age_seconds is not None else None,
    }


def build_prediction_audit_rows(
    db: Any,
    *,
    now: Optional[datetime] = None,
    limit: int = 100,
) -> Dict[str, List[Dict[str, Any]]]:
    """Filas seguras para auditoria UX de predicciones y observaciones."""
    now = now or _utc_now()
    limit = max(1, min(int(limit), 500))
    from storage.invalidation import invalidated_ids
    from storage.lineage_provenance import build_classification_context, classify_prediction_row, classify_observation_row
    conn = db._connect()
    try:
        classification_ctx = build_classification_context(conn)
        invalid_predictions = invalidated_ids(conn, "prediction")
        invalid_observations = invalidated_ids(conn, "observation")
        observation_lineage_map: Dict[str, Dict[str, Any]] = {}
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='observation_lineage'"
        ).fetchone() is not None:
            for rel in conn.execute(
                "SELECT observation_id, policy, manifest_snapshot_id, picks_snapshot_id "
                "FROM observation_lineage"
            ).fetchall():
                rec = dict(rel)
                observation_lineage_map[str(rec.get("observation_id"))] = rec
        prediction_rows = [
            dict(row)
            for row in conn.execute(
                """SELECT p.*, r.actual_value AS actual_value, r.result AS result,
                          r.settled_at AS result_settled_at, r.source AS result_source,
                          s.kind AS snapshot_kind, s.created_at AS snapshot_created_at,
                          CASE WHEN s.id IS NULL THEN 0 ELSE 1 END AS snapshot_present
                   FROM predictions p
                   LEFT JOIN prediction_results r ON r.prediction_id = p.id
                   LEFT JOIN snapshots s ON s.id = p.data_snapshot_id
                   ORDER BY p.issued_at DESC, p.id DESC LIMIT ?""",
                (limit,),
            ).fetchall()
            if str(row["id"]) not in invalid_predictions
        ]
        tables = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "prediction_observation_results" in tables:
            observation_rows = [
                dict(row)
                for row in conn.execute(
                    """SELECT o.*, s.kind AS snapshot_kind,
                              s.created_at AS snapshot_created_at,
                              CASE WHEN s.id IS NULL THEN 0 ELSE 1 END AS snapshot_present,
                              r.actual_value AS actual_value, r.result AS result,
                              r.settled_at AS result_settled_at, r.source AS result_source,
                              r.r8_confirmed AS r8_confirmed, r.event_key AS event_key
                       FROM prediction_observations o
                       LEFT JOIN snapshots s ON s.id = o.data_snapshot_id
                       LEFT JOIN prediction_observation_results r
                         ON r.observation_id = o.id
                       ORDER BY o.issued_at DESC, o.id DESC LIMIT ?""",
                    (limit,),
                ).fetchall()
                if str(row["id"]) not in invalid_observations
            ]
        else:
            observation_rows = [
                dict(row)
                for row in conn.execute(
                    """SELECT o.*, s.kind AS snapshot_kind,
                              s.created_at AS snapshot_created_at,
                              CASE WHEN s.id IS NULL THEN 0 ELSE 1 END AS snapshot_present
                       FROM prediction_observations o
                       LEFT JOIN snapshots s ON s.id = o.data_snapshot_id
                       ORDER BY o.issued_at DESC, o.id DESC LIMIT ?""",
                    (limit,),
                ).fetchall()
                if str(row["id"]) not in invalid_observations
            ]
    finally:
        conn.close()

    predictions: List[Dict[str, Any]] = []
    for row in prediction_rows:
        payload = _payload(row)
        result = row.get("result")
        if isinstance(result, str):
            result = result.upper()
        resolution_status = result if result in ("WON", "LOST", "VOID", "EXCLUDED") else "pending"
        raw_probability = _probability(payload.get("stats_probability"))
        if raw_probability is None:
            raw_probability = _probability(payload.get("stats_prob_pct"), percent=True)
        if raw_probability is None:
            raw_probability = _probability(payload.get("raw_probability"))
        calibrated_probability = _probability(payload.get("calibrated_probability"))
        market_probability = _probability(row.get("p_market"))
        if market_probability is None:
            market_probability = _probability(payload.get("market_probability"))
        if market_probability is None:
            market_probability = _probability(payload.get("market_prob_pct"), percent=True)
        provenance = classify_prediction_row(row, classification_ctx)
        snapshot_raw = row.get("data_snapshot_id")
        snapshot_ref_status = (
            "missing" if snapshot_raw in (None, "")
            else ("present" if row.get("snapshot_present") else "broken")
        )
        prediction = {
            "scope": "prediction",
            "id": row.get("id"),
            "issued_at": row.get("issued_at"),
            "start_time": row.get("start_time"),
            "model_version": row.get("model_version"),
            "model_fingerprint": row.get("model_fingerprint"),
            "experiment_id": row.get("experiment_id") or payload.get("experiment_id"),
            "population": provenance.get("population"),
            "provenance_status": provenance.get("provenance_status"),
            "provenance_reasons": provenance.get("reasons") or [],
            "snapshot_reference_status": snapshot_ref_status,
            "match_key": row.get("match_key"),
            "player": payload.get("player") or row.get("player_key"),
            "player_key": row.get("player_key"),
            "market": row.get("market"),
            "market_label": payload.get("market") or row.get("market"),
            "side": row.get("side"),
            "line": row.get("line"),
            "bookmaker": row.get("bookmaker"),
            "odds": row.get("odds"),
            "eligible": bool(row.get("eligible")),
            "raw_probability": raw_probability,
            "decision_probability": _probability(row.get("p_model")),
            "calibrated_probability": calibrated_probability,
            "market_probability": market_probability,
            "push_probability": _probability(row.get("p_push")),
            "resolution_status": resolution_status,
            "result": result,
            "actual_value": row.get("actual_value"),
            "result_settled_at": row.get("result_settled_at"),
            "result_source": row.get("result_source"),
            "rejection_reason": payload.get("reject_reason"),
            "data_snapshot_id": row.get("data_snapshot_id"),
            "probability_labels": {
                "raw_probability": "modelo crudo (stats) registrado al emitir",
                "decision_probability": "probabilidad final registrada usada en la decision original",
                "calibrated_probability": "solo diagnostico si existe; no usada en la decision original",
                "market_probability": "probabilidad implicita de mercado registrada",
            },
        }
        prediction.update(_snapshot_fields(row, now))
        predictions.append(prediction)

    observations: List[Dict[str, Any]] = []
    for row in observation_rows:
        payload = _payload(row)
        reason = str(
            row.get("reject_reason")
            or payload.get("reject_reason")
            or payload.get("reason")
            or "observational"
        ).strip() or "observational"
        calibrated = _probability(row.get("calibrated_probability"))
        if calibrated is None:
            calibrated = _probability(payload.get("calibrated_probability"))
        market_probability = _probability(payload.get("market_probability"))
        if market_probability is None:
            market_probability = _probability(payload.get("market_prob_pct"), percent=True)
        result_value = row.get("result")
        if isinstance(result_value, str):
            result_value = result_value.upper()
        resolution_status = (
            result_value if result_value in ("WON", "LOST", "VOID", "EXCLUDED")
            else "pending" if row.get("r8_confirmed") is not None else "not_evaluated"
        )
        provenance = classify_observation_row(row, classification_ctx)
        snapshot_raw = row.get("data_snapshot_id")
        snapshot_ref_status = (
            "missing" if snapshot_raw in (None, "")
            else ("present" if row.get("snapshot_present") else "broken")
        )
        obs_rel = observation_lineage_map.get(str(row.get("id")))
        is_post_contract_obs = str(row.get("id")) in (classification_ctx.get("post_contract_observations") or set())
        lineage_status = (
            "linked" if obs_rel is not None
            else ("incomplete_post_contract" if is_post_contract_obs else "reconstruction_limited")
        )
        observation = {
            "scope": "player",
            "id": row.get("id"),
            "issued_at": row.get("issued_at"),
            "population": provenance.get("population"),
            "provenance_status": provenance.get("provenance_status"),
            "provenance_reasons": provenance.get("reasons") or [],
            "snapshot_reference_status": snapshot_ref_status,
            "observation_lineage_status": lineage_status,
            "observation_lineage_policy": (obs_rel or {}).get("policy"),
            "observation_manifest_snapshot_id": (obs_rel or {}).get("manifest_snapshot_id"),
            "match_key": row.get("match_key"),
            "player": row.get("player"),
            "player_key": row.get("player_key"),
            "market": row.get("market"),
            "side": row.get("side"),
            "line": row.get("line"),
            "market_line": row.get("market_line"),
            "bookmaker": row.get("bookmaker"),
            "odds": row.get("odds"),
            "tier": row.get("tier"),
            "raw_probability": _probability(row.get("raw_probability")),
            "calibrated_probability": calibrated,
            "market_probability": market_probability,
            "rejection_reason": reason,
            "rejection_classification": (
                "observational" if _is_observational_reason(reason) else "rejected"
            ),
            "resolution_status": resolution_status,
            "result": result_value,
            "actual_value": row.get("actual_value"),
            "result_settled_at": row.get("result_settled_at"),
            "result_source": row.get("result_source"),
            "r8_confirmed": bool(row.get("r8_confirmed")) if row.get("r8_confirmed") is not None else None,
            "model_fingerprint": row.get("model_fingerprint"),
            "experiment_id": row.get("experiment_id") or payload.get("experiment_id"),
            "data_snapshot_id": row.get("data_snapshot_id"),
            "projection": _finite_float(payload.get("projection")),
            "std": _finite_float(payload.get("std")),
            "p05": _finite_float(payload.get("p05")),
            "p95": _finite_float(payload.get("p95")),
            "edge_p05_pct": _finite_float(payload.get("edge_p05_pct")),
            "edge_p95_pct": _finite_float(payload.get("edge_p95_pct")),
            "probability_labels": {
                "raw_probability": "modelo crudo registrado para observacion",
                "calibrated_probability": "solo diagnostico; no decision productiva",
                "market_probability": "probabilidad implicita de mercado si fue registrada",
            },
        }
        observation.update(_snapshot_fields(row, now))
        observations.append(observation)
    return {"predictions": predictions, "observations": observations}


def build_observability_report(
    db: Any,
    *,
    now: Optional[datetime] = None,
    limit: int = 100,
    n_bins: int = DEFAULT_ECE_BINS,
) -> Dict[str, Any]:
    now = now or _utc_now()
    context = _db_context(db, now)
    calibration = build_calibration_audit(db, now=now, n_bins=n_bins)
    data_quality = build_data_quality_report(db, now=now)
    rows = build_prediction_audit_rows(db, now=now, limit=limit)
    return {
        "generated_at": now.isoformat(),
        "observed_at": now.isoformat(),
        "scope": "global",
        "experiment": context["experiment"],
        "model": context["model"],
        "experiment_id": context.get("experiment_id"),
        "model_version": context.get("model_version"),
        "model_fingerprint": context.get("model_fingerprint"),
        "calibration": calibration,
        "data_quality": data_quality,
        "predictions": rows["predictions"],
        "observations": rows["observations"],
    }


# ---------------------------------------------------------------------------
# Calidad de datos por fuente (R7 + frescura + reconciliacion + snapshots)
# ---------------------------------------------------------------------------
def _snapshot_data(snapshot: Any) -> Optional[Dict[str, Any]]:
    if snapshot is None:
        return None
    if isinstance(snapshot, Mapping):
        if "data" in snapshot and isinstance(snapshot.get("data"), Mapping):
            return dict(snapshot["data"])
        return dict(snapshot)
    return None


def _snapshot_created_at(snapshot: Any) -> Optional[datetime]:
    if isinstance(snapshot, Mapping):
        return _parse_ts(snapshot.get("created_at"))
    return None


def _snapshot_id(snapshot: Any) -> Optional[int]:
    if isinstance(snapshot, Mapping) and snapshot.get("id") is not None:
        try:
            return int(snapshot["id"])
        except (TypeError, ValueError):
            return None
    return None


def _age_from(ts: Optional[datetime], now: datetime) -> Optional[float]:
    if ts is None:
        return None
    return max(0.0, (now - ts).total_seconds())


def _enrich_badges(
    badges: Sequence[Dict[str, Any]],
    *,
    snapshot_id: Optional[int] = None,
    captured_at: Optional[str] = None,
    age_seconds: Optional[float] = None,
    availability_status: Optional[str] = None,
    scope: str = "global",
) -> None:
    if scope not in SCOPE_VALUES:
        scope = "global"
    for badge in badges:
        badge.setdefault("snapshot_id", snapshot_id)
        badge.setdefault("captured_at", captured_at)
        badge.setdefault("age_seconds", round(age_seconds, 2) if age_seconds is not None else None)
        badge.setdefault("age_hours", round(age_seconds / 3600.0, 4) if age_seconds is not None else None)
        badge.setdefault("availability_status", availability_status)
        badge.setdefault("experiment_id", None)
        badge.setdefault("model_version", None)
        badge.setdefault("model_fingerprint", None)
        badge.setdefault("scope", scope)


def _quality_result(
    *,
    source: str,
    status: str,
    observed_at: datetime,
    fresh: Optional[bool],
    age_hours: Optional[float],
    max_age_hours: Optional[float],
    missing_rate: float,
    error_rate: float,
    details: Dict[str, Any],
    badges: List[Dict[str, Any]],
    r7: bool = False,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    extra = dict(extra or {})
    snapshot_id = extra.get("snapshot_id", details.get("snapshot_id"))
    captured_at = (
        extra.get("captured_at")
        or details.get("captured_at")
        or details.get("snapshot_created_at")
        or details.get("latest_snapshot_at")
        or details.get("fetched_at")
        or details.get("official_report_at")
    )
    age_seconds = age_hours * 3600.0 if age_hours is not None else None
    availability_status = extra.get(
        "availability_status", _STATUS_TO_AVAILABILITY.get(status, status)
    )
    _enrich_badges(
        badges,
        snapshot_id=snapshot_id,
        captured_at=captured_at,
        age_seconds=age_seconds,
        availability_status=availability_status,
        scope=extra.get("scope", "global"),
    )
    result = {
        "source": source,
        "status": status,
        "availability_status": availability_status,
        "ok": status == "ok",
        "observed_at": observed_at.isoformat(),
        "snapshot_id": snapshot_id,
        "captured_at": captured_at,
        "age_seconds": round(age_seconds, 2) if age_seconds is not None else None,
        "age_hours": round(age_hours, 4) if age_hours is not None else None,
        "fresh": bool(fresh) if fresh is not None else False,
        "max_age_hours": round(max_age_hours, 4) if max_age_hours is not None else None,
        "missing_rate": round(max(0.0, min(1.0, float(missing_rate))), 6),
        "error_rate": round(max(0.0, min(1.0, float(error_rate))), 6),
        "scope": extra.get("scope", "global"),
        "experiment_id": extra.get("experiment_id"),
        "model_version": extra.get("model_version"),
        "model_fingerprint": extra.get("model_fingerprint"),
        "details": details,
        "badges": badges,
        "diagnostics": badges,
    }
    if extra:
        result.update(extra)
    if r7:
        result["r7_missing_is_never_healthy"] = True
        result["missing_means_healthy"] = False
        result["r7_policy"] = R7_POLICY
    return result


def _duplicate_event_count(events: Mapping[str, Any]) -> int:
    seen = {}
    duplicates = 0
    for key, event in (events or {}).items():
        if not isinstance(event, Mapping):
            continue
        signature = None
        game_id = event.get("nba_game_id") or event.get("schedule_event_id")
        if game_id:
            signature = ("id", str(game_id))
        else:
            parts = (
                event.get("home_abbr"),
                event.get("away_abbr"),
                event.get("start_time"),
            )
            if all(parts):
                signature = ("teams_time",) + tuple(str(part) for part in parts)
        if signature is None:
            continue
        if signature in seen and seen[signature] != key:
            duplicates += 1
        else:
            seen[signature] = key
    return duplicates


def assess_colombia_raw_quality(
    snapshot: Any,
    *,
    raw_record: Optional[Mapping[str, Any]] = None,
    now: Optional[datetime] = None,
    max_age_minutes: Optional[float] = None,
) -> Dict[str, Any]:
    """Frescura, completitud, errores, duplicados e integridad de ``colombia_raw``."""
    source = "colombia_raw"
    now = now or _utc_now()
    max_age_minutes = float(max_age_minutes if max_age_minutes is not None else getattr(config, "QUOTE_MAX_AGE_MIN", 30))
    max_age_hours = max_age_minutes / 60.0
    data = _snapshot_data(snapshot)
    if data is None:
        return _quality_result(
            source=source, status="missing", observed_at=now, fresh=False, age_hours=None,
            max_age_hours=max_age_hours, missing_rate=1.0, error_rate=0.0,
            details={"snapshot": "missing"},
            badges=[_badge(
                source, "source_missing", "critical", "Sin snapshot colombia_raw",
                observed_at=now, details={"snapshot": "missing"},
            )],
            extra={"availability_status": "not_consulted"},
        )
    captured = _snapshot_created_at(snapshot) or _parse_ts(data.get("captured_at"))
    age_seconds = _age_from(captured, now)
    age_minutes = age_seconds / 60.0 if age_seconds is not None else None
    fresh = age_minutes is not None and age_minutes <= max_age_minutes

    errors_raw = data.get("errors") or {}
    if isinstance(errors_raw, Mapping):
        error_keys = [str(key) for key, value in errors_raw.items() if value]
        error_count = len(error_keys)
    elif isinstance(errors_raw, (list, tuple)):
        error_keys = [str(item) for item in errors_raw]
        error_count = len(error_keys)
    else:
        error_keys = []
        error_count = 0
    book_counts = data.get("book_counts") if isinstance(data.get("book_counts"), Mapping) else {}
    books = set(str(key) for key in book_counts.keys()) | set(error_keys)
    total_books = len(books)
    error_rate = min(1.0, error_count / total_books) if total_books else (1.0 if error_count else 0.0)

    events = data.get("events") if isinstance(data.get("events"), Mapping) else {}
    props = data.get("props") if isinstance(data.get("props"), list) else []
    markets = data.get("markets") if isinstance(data.get("markets"), list) else []
    events_total = len(events)
    payload_empty = not events and not props and not markets and not book_counts
    missing_events = sum(
        1 for event in events.values()
        if not isinstance(event, Mapping) or not event.get("start_time")
    )
    required_fields = ("events", "props", "markets")
    missing_fields = [field for field in required_fields if field not in data]
    duplicate_events = _duplicate_event_count(events)
    checks_total = events_total + len(required_fields)
    checks_missing = missing_events + len(missing_fields)
    missing_rate = 1.0 if payload_empty else (checks_missing / checks_total if checks_total else 0.0)

    raw_record_present = raw_record is not None
    raw_record_id = raw_record.get("id") if isinstance(raw_record, Mapping) else None
    raw_integrity_ok: Optional[bool] = None
    raw_stored_sha = raw_record.get("payload_sha256") if isinstance(raw_record, Mapping) else None
    raw_computed_sha = None
    if isinstance(raw_record, Mapping) and raw_record.get("payload_json") is not None:
        raw_payload_json = str(raw_record.get("payload_json"))
        raw_computed_sha = hashlib.sha256(raw_payload_json.encode("utf-8")).hexdigest()
        raw_integrity_ok = raw_computed_sha == str(raw_stored_sha)
    elif raw_record_present:
        raw_integrity_ok = False

    if payload_empty:
        status = "error"
    elif age_minutes is None:
        status = "missing"
    elif error_count > 0 and error_rate >= 1.0:
        status = "error"
    elif not fresh:
        status = "stale"
    elif (
        error_rate > 0 or missing_rate > 0 or duplicate_events > 0
        or missing_fields or not raw_record_present
        or raw_integrity_ok is False
    ):
        status = "degraded"
    else:
        status = "ok"

    badges: List[Dict[str, Any]] = []
    common_details = {
        "error_count": error_count,
        "error_keys": error_keys,
        "missing_events": missing_events,
        "missing_fields": missing_fields,
        "duplicate_events": duplicate_events,
        "events_count": events_total,
        "raw_record_present": raw_record_present,
    }
    if status == "missing":
        badges.append(_badge(
            source, "source_missing", "critical",
            "Falta timestamp/fuente de cuotas locales", observed_at=now, details=common_details,
        ))
    elif payload_empty:
        badges.append(_badge(
            source, "source_empty", "critical",
            "Payload colombia_raw vacio", observed_at=now, details=common_details,
        ))
    elif status == "error":
        badges.append(_badge(
            source, "source_error", "error",
            "Todas las casas reportaron error", observed_at=now, details=common_details,
        ))
    elif status == "stale":
        badges.append(_badge(
            source, "source_stale", "warning",
            "Snapshot de cuotas locales desactualizado", observed_at=now,
            details={"age_minutes": round(age_minutes, 2), "max_age_minutes": max_age_minutes},
        ))
    if error_count and status != "error":
        badges.append(_badge(
            source, "source_partial_error", "warning",
            f"{error_count} casa(s) con error", observed_at=now,
            details={"error_keys": error_keys, "error_count": error_count},
        ))
    if missing_events or missing_fields:
        badges.append(_badge(
            source, "source_incomplete", "warning",
            "Payload colombia_raw incompleto o eventos sin hora", observed_at=now,
            details={"missing_events": missing_events, "missing_fields": missing_fields},
        ))
    if duplicate_events:
        badges.append(_badge(
            source, "source_duplicate_events", "warning",
            f"{duplicate_events} evento(s) duplicado(s)", observed_at=now,
            details={"duplicate_events": duplicate_events},
        ))
    if not raw_record_present:
        badges.append(_badge(
            source, "raw_record_missing", "warning",
            "No hay registro persistido en tabla colombia_raw", observed_at=now,
            details={"raw_record_present": False},
        ))
    elif raw_integrity_ok is False:
        badges.append(_badge(
            source, "raw_payload_integrity_error", "critical",
            "El SHA-256 del payload crudo no coincide", observed_at=now,
            details={"expected_sha256": raw_stored_sha, "computed_sha256": raw_computed_sha},
        ))

    details = {
        "snapshot_id": _snapshot_id(snapshot),
        "snapshot_created_at": _snapshot_created_at(snapshot).isoformat() if _snapshot_created_at(snapshot) else None,
        "captured_at": captured.isoformat() if captured else None,
        "age_minutes": round(age_minutes, 2) if age_minutes is not None else None,
        "max_age_minutes": max_age_minutes,
        "events_count": events_total,
        "props_count": len(props),
        "markets_count": len(markets),
        "books_reported": len(book_counts),
        "error_count": error_count,
        "error_keys": error_keys,
        "missing_events": missing_events,
        "missing_fields": missing_fields,
        "duplicate_events": duplicate_events,
        "payload_empty": payload_empty,
        "payload_complete": not missing_fields,
        "raw_record_present": raw_record_present,
        "raw_record_id": raw_record_id,
        "raw_record_captured_at": raw_record.get("captured_at") if isinstance(raw_record, Mapping) else None,
        "raw_record_source": raw_record.get("source") if isinstance(raw_record, Mapping) else None,
        "raw_payload_sha256_stored": raw_stored_sha,
        "raw_payload_sha256_computed": raw_computed_sha,
        "raw_payload_integrity_ok": raw_integrity_ok,
    }
    return _quality_result(
        source=source, status=status, observed_at=now, fresh=fresh,
        age_hours=age_seconds / 3600.0 if age_seconds is not None else None,
        max_age_hours=max_age_hours, missing_rate=missing_rate,
        error_rate=error_rate, details=details, badges=badges,
        extra={
            "payload_empty": payload_empty,
            "payload_complete": not missing_fields,
            "duplicate_events": duplicate_events,
            "raw_payload_integrity_ok": raw_integrity_ok,
        },
    )


def _assess_injuries_quality_legacy_v0(
    snapshot: Any,
    *,
    now: Optional[datetime] = None,
    max_age_hours: Optional[float] = None,
) -> Dict[str, Any]:
    """Chequeo de lesiones ESPN: frescura, missing/error, conflictos e incompletitud."""
    source = "injuries"
    now = now or _utc_now()
    max_age_hours = float(max_age_hours if max_age_hours is not None else getattr(config, "STATS_TTL_HOURS", 6.0))
    data = _snapshot_data(snapshot)
    if data is None:
        return _quality_result(
            source=source, status="missing", observed_at=now, fresh=False, age_hours=None,
            max_age_hours=max_age_hours, missing_rate=1.0, error_rate=0.0,
            details={"snapshot": "missing"},
            badges=[_badge(
                source, "injuries_missing", "critical", "Sin snapshot de lesiones",
                observed_at=now, details={"snapshot": "missing"},
            )],
            r7=True, extra={"availability_status": "not_consulted"},
        )

    error_text = str(data.get("error") or "").strip()
    error_rate = 1.0 if error_text else 0.0
    fetched_at = _parse_ts(data.get("fetched_at")) or _snapshot_created_at(snapshot)
    age_seconds = _age_from(fetched_at, now)
    age_hours = age_seconds / 3600.0 if age_seconds is not None else None
    fresh = age_hours is not None and age_hours <= max_age_hours

    by_player = data.get("by_player") if isinstance(data.get("by_player"), Mapping) else {}
    by_team = data.get("by_team") if isinstance(data.get("by_team"), Mapping) else {}
    seen_ids = set()
    records: List[Mapping[str, Any]] = []
    for value in by_player.values():
        if isinstance(value, Mapping) and id(value) not in seen_ids:
            seen_ids.add(id(value))
            records.append(value)
    if not records:
        for rows in by_team.values():
            if not isinstance(rows, (list, tuple)):
                continue
            for value in rows:
                if isinstance(value, Mapping) and id(value) not in seen_ids:
                    seen_ids.add(id(value))
                    records.append(value)
    missing_status = sum(1 for record in records if not str(record.get("status") or "").strip())
    without_timestamp = sum(1 for record in records if _parse_ts(record.get("updated_at")) is None)
    incomplete = sum(
        1 for record in records
        if not str(record.get("status") or "").strip() or _parse_ts(record.get("updated_at")) is None
    )
    if error_text or fetched_at is None:
        missing_rate = 1.0
    elif records:
        missing_rate = incomplete / len(records)
    else:
        missing_rate = 0.0

    # Conflictos de estado entre ESPN (by_player) y reporte oficial (by_event).
    official_statuses: Dict[str, str] = {}
    by_event = data.get("by_event") if isinstance(data.get("by_event"), Mapping) else {}
    for game in by_event.values():
        if not isinstance(game, Mapping):
            continue
        game_teams = game.get("by_team") if isinstance(game.get("by_team"), Mapping) else {}
        for team_rows in game_teams.values():
            if not isinstance(team_rows, (list, tuple)):
                continue
            for record in team_rows:
                if not isinstance(record, Mapping):
                    continue
                name = str(record.get("canonical_player") or record.get("player") or "").strip().lower()
                status = str(record.get("status") or "").strip().upper()
                if name and status:
                    official_statuses[name] = status
    conflicts: List[Dict[str, Any]] = []
    for record in records:
        name = str(record.get("canonical_player") or record.get("player") or "").strip().lower()
        if not name or name not in official_statuses:
            continue
        espn_status = str(record.get("status") or "").strip().upper()
        official_status = official_statuses[name]
        if espn_status and official_status and espn_status != official_status:
            conflicts.append(
                {"player": name, "espn_status": espn_status, "official_status": official_status}
            )
    official_report_at = _parse_ts(data.get("official_report_at"))
    availability_error = str(data.get("availability_error") or "").strip()
    official_available = bool(official_report_at and not availability_error)

    if error_text:
        status = "error"
    elif fetched_at is None:
        status = "missing"
    elif not fresh:
        status = "stale"
    elif missing_rate > 0 or conflicts or (availability_error and official_report_at):
        status = "degraded"
    else:
        status = "ok"

    badges: List[Dict[str, Any]] = []
    if status == "error":
        badges.append(_badge(
            source, "injuries_error", "error",
            f"Error de fuente de lesiones: {error_text[:120]}", observed_at=now,
            details={"error": error_text, "missing_rate": missing_rate},
        ))
    elif status == "missing":
        badges.append(_badge(
            source, "injuries_missing", "critical",
            "Lesiones sin timestamp verificable", observed_at=now,
            details={"fetched_at": None},
        ))
    elif status == "stale":
        badges.append(_badge(
            source, "injuries_stale", "warning",
            "Reporte de lesiones desactualizado", observed_at=now,
            details={"age_hours": round(age_hours, 2) if age_hours is not None else None, "max_age_hours": max_age_hours},
        ))
    if incomplete:
        badges.append(_badge(
            source, "injuries_incomplete", "warning",
            f"{incomplete} registro(s) incompleto(s)", observed_at=now,
            details={
                "incomplete_records": incomplete,
                "missing_status_records": missing_status,
                "records_without_timestamp": without_timestamp,
            },
        ))
    if without_timestamp:
        badges.append(_badge(
            source, "injuries_missing_timestamp", "warning",
            f"{without_timestamp} registro(s) sin timestamp", observed_at=now,
            details={"records_without_timestamp": without_timestamp},
        ))
    if conflicts:
        badges.append(_badge(
            source, "injuries_source_conflict", "warning",
            f"{len(conflicts)} conflicto(s) ESPN vs reporte oficial", observed_at=now,
            details={"conflicts": conflicts[:20], "conflict_count": len(conflicts)},
        ))
    if not official_available:
        badges.append(_badge(
            source, "injuries_official_unavailable", "warning",
            "Reporte oficial de disponibilidad no disponible", observed_at=now,
            details={"official_report_at": None, "availability_error": availability_error or None},
        ))

    details = {
        "snapshot_id": _snapshot_id(snapshot),
        "fetched_at": fetched_at.isoformat() if fetched_at else None,
        "records_count": len(records),
        "incomplete_records": incomplete,
        "missing_status_records": missing_status,
        "records_without_timestamp": without_timestamp,
        "stale_skipped": int(data.get("stale_skipped") or 0),
        "by_team_count": len(by_team),
        "source_conflicts": len(conflicts),
        "source_conflict_players": conflicts[:20],
        "official_report_at": official_report_at.isoformat() if official_report_at else None,
        "official_report_available": official_available,
        "availability_error": availability_error or None,
        "error": error_text or None,
    }
    return _quality_result(
        source=source, status=status, observed_at=now, fresh=fresh, age_hours=age_hours,
        max_age_hours=max_age_hours, missing_rate=missing_rate,
        error_rate=error_rate, details=details, badges=badges, r7=True,
        extra={
            "records_without_timestamp": without_timestamp,
            "incomplete_records": incomplete,
            "source_conflicts": len(conflicts),
            "official_report_available": official_available,
        },
    )


def _normalize_injury_status(value: Any) -> str:
    text = str(value or "").strip().upper()
    if not text:
        return ""
    compact = re.sub(r"[\s_-]+", " ", text).strip()
    if compact in ("DAY TO DAY", "DTD"):
        return "DAY_TO_DAY"
    if compact in ("GAME TIME DECISION", "GAME TIME DECISION"):
        return "QUESTIONABLE"
    return compact.replace(" ", "_")


def _injury_status_family(status: Any) -> str:
    norm = _normalize_injury_status(status)
    if not norm:
        return "UNKNOWN"
    if norm == "OUT":
        return "OUT"
    if norm in ("DAY_TO_DAY", "QUESTIONABLE", "DOUBTFUL", "PROBABLE"):
        return "GAME_TIME_UNCERTAIN"
    if norm == "AVAILABLE":
        return "AVAILABLE"
    return "OTHER"


def _detail_status_hints(text: Any) -> set:
    raw = str(text or "")
    low = raw.lower()
    hints = set()
    if re.search(r"\bday[\s-]*to[\s-]*day\b", low):
        hints.add("DAY_TO_DAY")
    for word, normalized in (
        ("out", "OUT"), ("questionable", "QUESTIONABLE"), ("doubtful", "DOUBTFUL"),
        ("probable", "PROBABLE"), ("available", "AVAILABLE"),
    ):
        if re.search(rf"\b{word}\b", low):
            hints.add(normalized)
    return hints


def assess_injuries_quality(
    snapshot: Any,
    *,
    now: Optional[datetime] = None,
    max_age_hours: Optional[float] = None,
    events: Optional[Mapping[str, Any]] = None,
    props: Optional[Sequence[Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """Chequeo de lesiones ESPN y conflictos preservando contexto y fuentes."""
    source = "injuries"
    now = now or _utc_now()
    max_age_hours = float(max_age_hours if max_age_hours is not None else getattr(config, "STATS_TTL_HOURS", 6.0))
    data = _snapshot_data(snapshot)
    if data is None:
        return _quality_result(
            source=source, status="missing", observed_at=now, fresh=False, age_hours=None,
            max_age_hours=max_age_hours, missing_rate=1.0, error_rate=0.0,
            details={"snapshot": "missing"},
            badges=[_badge(
                source, "injuries_missing", "critical", "Sin snapshot de lesiones",
                observed_at=now, details={"snapshot": "missing"},
            )],
            r7=True, extra={"availability_status": "not_consulted"},
        )

    error_text = str(data.get("error") or "").strip()
    error_rate = 1.0 if error_text else 0.0
    fetched_at = _parse_ts(data.get("fetched_at")) or _snapshot_created_at(snapshot)
    age_seconds = _age_from(fetched_at, now)
    age_hours = age_seconds / 3600.0 if age_seconds is not None else None
    fresh = age_hours is not None and age_hours <= max_age_hours

    by_player = data.get("by_player") if isinstance(data.get("by_player"), Mapping) else {}
    by_team = data.get("by_team") if isinstance(data.get("by_team"), Mapping) else {}
    seen_ids = set()
    records: List[Mapping[str, Any]] = []
    for value in by_player.values():
        if isinstance(value, Mapping) and id(value) not in seen_ids:
            seen_ids.add(id(value))
            records.append(value)
    if not records:
        for rows in by_team.values():
            if not isinstance(rows, (list, tuple)):
                continue
            for value in rows:
                if isinstance(value, Mapping) and id(value) not in seen_ids:
                    seen_ids.add(id(value))
                    records.append(value)
    missing_status = sum(1 for record in records if not str(record.get("status") or "").strip())
    without_timestamp = sum(1 for record in records if _parse_ts(record.get("updated_at")) is None)
    incomplete = sum(
        1 for record in records
        if not str(record.get("status") or "").strip() or _parse_ts(record.get("updated_at")) is None
    )
    if error_text or fetched_at is None:
        missing_rate = 1.0
    elif records:
        missing_rate = incomplete / len(records)
    else:
        missing_rate = 0.0

    official_report_at = _parse_ts(data.get("official_report_at"))
    availability_error = str(data.get("availability_error") or "").strip()
    official_available = bool(official_report_at and not availability_error)
    official_age_minutes = (
        round(max(0.0, (now - official_report_at).total_seconds() / 60.0), 2)
        if official_report_at is not None else None
    )
    report_fresh = bool(official_report_at is not None and official_age_minutes is not None and official_age_minutes <= DEFAULT_AVAILABILITY_MAX_AGE_MIN)
    by_event = data.get("by_event") if isinstance(data.get("by_event"), Mapping) else {}
    events_map = events if isinstance(events, Mapping) else {}
    props_list = list(props or [])
    props_count_by_event: Counter = Counter()
    for prop in props_list:
        if isinstance(prop, Mapping) and prop.get("match_key"):
            props_count_by_event[str(prop.get("match_key"))] += 1
    opportunity_scope_available = events is not None and props is not None

    official_records: List[Dict[str, Any]] = []
    for match_key, game in sorted(by_event.items()):
        if not isinstance(game, Mapping):
            continue
        game_teams = game.get("by_team") if isinstance(game.get("by_team"), Mapping) else {}
        for team, rows in game_teams.items():
            if not isinstance(rows, (list, tuple)):
                continue
            for record in rows:
                if not isinstance(record, Mapping):
                    continue
                name = str(record.get("canonical_player") or record.get("player") or "").strip()
                status_raw = str(record.get("status") or "").strip()
                official_records.append({
                    "player_key": name.lower(),
                    "player": record.get("player") or record.get("canonical_player") or name,
                    "canonical_player": record.get("canonical_player") or record.get("player") or name,
                    "team": str(team or record.get("team") or "").strip().upper() or None,
                    "match_key": str(match_key),
                    "status_raw": status_raw,
                    "status_normalized": _normalize_injury_status(status_raw),
                    "updated_at_raw": record.get("updated_at"),
                    "updated_at": _parse_ts(record.get("updated_at")),
                    "detail": record.get("detail"),
                    "source": record.get("source") or "NBA oficial",
                    "player_id": record.get("official_player_id") or record.get("player_id") or record.get("id"),
                })
    official_by_name: Dict[str, List[Dict[str, Any]]] = {}
    for rec in official_records:
        if rec["player_key"]:
            official_by_name.setdefault(rec["player_key"], []).append(rec)

    espn_records: List[Dict[str, Any]] = []
    for key, rec in by_player.items():
        if not isinstance(rec, Mapping):
            continue
        name = str(rec.get("canonical_player") or rec.get("player") or key or "").strip()
        status_raw = str(rec.get("status") or "").strip()
        espn_records.append({
            "player_key": name.lower(),
            "player": rec.get("player") or rec.get("canonical_player") or name,
            "canonical_player": rec.get("canonical_player") or rec.get("player") or name,
            "team": str(rec.get("team") or "").strip().upper() or None,
            "status_raw": status_raw,
            "status_normalized": _normalize_injury_status(status_raw),
            "status_detail": rec.get("status_detail"),
            "updated_at_raw": rec.get("updated_at"),
            "updated_at": _parse_ts(rec.get("updated_at")),
            "detail": rec.get("detail"),
            "source": "ESPN",
            "player_id": rec.get("espn_player_id") or rec.get("athlete_id") or rec.get("player_id") or rec.get("id"),
        })

    conflicts: List[Dict[str, Any]] = []
    # Bound the classification timestamp tolerance to distinguish a source
    # detail that names the other source's current status from an item that
    # merely belongs to an older snapshot.
    detail_match_max_delta_minutes = 360.0
    for espn in espn_records:
        candidates = official_by_name.get(espn["player_key"]) or []
        if not candidates:
            continue
        for official in candidates:
            espn_norm = espn["status_normalized"]
            official_norm = official["status_normalized"]
            if not espn_norm or not official_norm:
                continue
            if espn["status_raw"].upper() == official["status_raw"].upper():
                continue
            match_key = official.get("match_key")
            event = events_map.get(match_key) if isinstance(events_map.get(match_key), Mapping) else {}
            props_count = int(props_count_by_event.get(str(match_key), 0))
            avail = event.get("availability") if isinstance(event.get("availability"), Mapping) else {}
            avail_eligible = event.get("availability_eligible")
            if avail_eligible is None and "eligible" in avail:
                avail_eligible = avail.get("eligible")
            affects_current = bool(
                opportunity_scope_available and props_count > 0 and avail_eligible is not False
            )
            espn_team = espn.get("team")
            official_team = official.get("team")
            identity_problem = bool(
                (espn_team and official_team and espn_team != official_team)
                or len(candidates) > 1 and len({c.get("match_key") for c in candidates}) > 1
            )
            espn_family = _injury_status_family(espn["status_raw"])
            official_family = _injury_status_family(official["status_raw"])
            detail_hints = _detail_status_hints(espn.get("detail"))
            espn_updated = espn.get("updated_at")
            official_updated = official.get("updated_at") or official_report_at
            delta_minutes = None
            if espn_updated is not None and official_updated is not None:
                delta_minutes = round((official_updated - espn_updated).total_seconds() / 60.0, 2)
            source_problem = bool(
                not official_available or not report_fresh
                or availability_error
                or fetched_at is None or not fresh
            )
            detail_matches_other = bool(
                not identity_problem
                and espn_norm != official_norm
                and official_norm in detail_hints
                and espn_norm not in detail_hints
                and delta_minutes is not None
                and 0 <= abs(delta_minutes) <= detail_match_max_delta_minutes
            )
            family_equivalent = bool(
                not identity_problem
                and (espn_norm == official_norm or (espn_family == official_family and espn_family not in ("UNKNOWN", "OTHER")))
            )
            older_source = bool(
                not identity_problem and not family_equivalent and not detail_matches_other
                and delta_minutes is not None and delta_minutes > 0
            )
            if source_problem:
                category = "source_missing_or_stale"
                rule = "official_report_or_espn_snapshot_stale_or_missing"
            elif identity_problem:
                category = "identity_or_normalization"
                rule = "team_mismatch" if espn_team and official_team and espn_team != official_team else "ambiguous_official_player_match"
            elif family_equivalent:
                category = "identity_or_normalization"
                rule = "status_family_equivalence"
            elif detail_matches_other:
                category = "identity_or_normalization"
                rule = "source_detail_matches_other_source_status"
            elif older_source:
                category = "different_moments"
                rule = "source_observation_older_than_official_report"
            else:
                category = "current_disagreement"
                rule = "current_disagreement_affects_current_opportunity" if affects_current else "current_disagreement_other_event"
            rule_descriptions = {
                "official_report_or_espn_snapshot_stale_or_missing": "El reporte oficial o el snapshot ESPN no está fresco/disponible; no se usa para resolver el estado.",
                "team_mismatch": "Mismo nombre canónico pero equipo distinto: asociación dudosa, no se normaliza como equivalente.",
                "ambiguous_official_player_match": "El jugador coincide con varias filas oficiales en eventos distintos: asociación ambigua.",
                "status_family_equivalence": "Etiquetas del mismo bloque de incertidumbre de disponibilidad (DAY_TO_DAY/QUESTIONABLE/DOUBTFUL/PROBABLE); no se afirma equivalencia clínica ni se elige el estado más favorable.",
                "source_detail_matches_other_source_status": "El detalle textual de ESPN nombra el estado normalizado del reporte oficial; se conserva como diferencia de etiquetado entre fuentes, sin elegir el estado más favorable.",
                "source_observation_older_than_official_report": "La observación ESPN es anterior al reporte oficial; se clasifica como momentos distintos y se preserva la incertidumbre.",
                "current_disagreement_affects_current_opportunity": "Desacuerdo vigente entre fuentes en un evento con oportunidad actual; se conserva sin elegir el estado más favorable.",
                "current_disagreement_other_event": "Desacuerdo vigente entre fuentes en un evento sin oportunidad actual; se conserva sin resolver automáticamente.",
            }
            association_status = (
                "ambiguous" if identity_problem
                else ("matched_exact_canonical_name_and_team" if espn_team and official_team else "matched_canonical_name_team_unverified")
            )
            conflicts.append({
                "player_key": espn["player_key"],
                "player": espn["player"],
                "canonical_player": espn["canonical_player"],
                "espn_player_id": espn.get("player_id"),
                "official_player_id": official.get("player_id"),
                "espn_team": espn_team,
                "official_team": official_team,
                "event": match_key,
                "event_start_time": event.get("start_time"),
                "event_in_current_events": bool(match_key in events_map) if events is not None else False,
                "official_status_original": official["status_raw"],
                "official_status_normalized": official_norm,
                "espn_status_original": espn["status_raw"],
                "espn_status_normalized": espn_norm,
                "espn_status_detail": espn.get("status_detail"),
                "espn_detail": espn.get("detail"),
                "official_detail": official.get("detail"),
                "official_source": official.get("source"),
                "espn_updated_at": espn.get("updated_at_raw"),
                "official_updated_at": official.get("updated_at_raw"),
                "official_report_at": official_report_at.isoformat() if official_report_at else None,
                "snapshot_captured_at": fetched_at.isoformat() if fetched_at else None,
                "time_delta_minutes_espn_to_official": delta_minutes,
                "status_family_espn": espn_family,
                "status_family_official": official_family,
                "detail_status_hints": sorted(detail_hints),
                "category": category,
                "rule": rule,
                "rule_description": rule_descriptions.get(rule, "Regla de preservación de conflicto."),
                "association_status": association_status,
                "clinical_equivalence_claimed": False,
                "rule_policy": "injury_conflict_preservation_v1",
                "unresolved": True,
                "resolution_policy": "preserve_conflict_do_not_choose_more_favorable_status",
                "match_has_current_props": props_count > 0,
                "props_count_for_event": props_count,
                "availability_eligible_for_event": avail_eligible,
                "affects_current_opportunity": affects_current,
                "opportunity_scope_available": opportunity_scope_available,
                "identity_problem": identity_problem,
                "normalization_problem": bool(family_equivalent or detail_matches_other),
                "different_moments_problem": older_source,
                "source_problem": source_problem,
            })

    conflict_categories = ("current_disagreement", "different_moments", "identity_or_normalization", "source_missing_or_stale")
    conflicts_by_category = {cat: sum(1 for c in conflicts if c["category"] == cat) for cat in conflict_categories}
    conflict_breakdown = {
        "total": len(conflicts),
        "by_category": conflicts_by_category,
        "current_disagreements": conflicts_by_category["current_disagreement"],
        "current_disagreements_affecting_current_opportunities": sum(
            1 for c in conflicts if c["category"] == "current_disagreement" and c["affects_current_opportunity"]
        ),
        "current_disagreements_other_events": sum(
            1 for c in conflicts if c["category"] == "current_disagreement" and not c["affects_current_opportunity"]
        ),
        "different_moments": conflicts_by_category["different_moments"],
        "identity_or_normalization": conflicts_by_category["identity_or_normalization"],
        "source_missing_or_stale": conflicts_by_category["source_missing_or_stale"],
        "affects_current_opportunity": sum(1 for c in conflicts if c["affects_current_opportunity"]),
        "events_with_conflicts": dict(sorted(Counter(str(c.get("event") or "sin_evento") for c in conflicts).items())),
        "association_status_counts": dict(sorted(Counter(str(c.get("association_status") or "unknown") for c in conflicts).items())),
        "identity_or_normalization_rule": (
            "Solo se agrupan como normalización etiquetas del mismo bloque GAME_TIME_UNCERTAIN "
            "(DAY_TO_DAY/QUESTIONABLE/DOUBTFUL/PROBABLE) o detalles textuales que citan el estado "
            "de la otra fuente; no se declara equivalencia clínica. Equipos distintos o nombres "
            "ambiguos se conservan como asociación dudosa."
        ),
        "policy": "injury_conflict_preservation_v1",
        "resolution_policy": "No se elige el estado mas favorable; se conserva la incertidumbre y el alcance por evento.",
    }

    if error_text:
        status = "error"
    elif fetched_at is None:
        status = "missing"
    elif not fresh:
        status = "stale"
    elif missing_rate > 0 or conflicts or (availability_error and official_report_at):
        status = "degraded"
    else:
        status = "ok"

    badges: List[Dict[str, Any]] = []
    if status == "error":
        badges.append(_badge(
            source, "injuries_error", "error",
            f"Error de fuente de lesiones: {error_text[:120]}", observed_at=now,
            details={"error": error_text, "missing_rate": missing_rate},
        ))
    elif status == "missing":
        badges.append(_badge(
            source, "injuries_missing", "critical",
            "Lesiones sin timestamp verificable", observed_at=now,
            details={"fetched_at": None},
        ))
    elif status == "stale":
        badges.append(_badge(
            source, "injuries_stale", "warning",
            "Reporte de lesiones desactualizado", observed_at=now,
            details={"age_hours": round(age_hours, 2) if age_hours is not None else None, "max_age_hours": max_age_hours},
        ))
    if incomplete:
        badges.append(_badge(
            source, "injuries_incomplete", "warning",
            f"{incomplete} registro(s) incompleto(s)", observed_at=now,
            details={
                "incomplete_records": incomplete,
                "missing_status_records": missing_status,
                "records_without_timestamp": without_timestamp,
            },
        ))
    if without_timestamp:
        badges.append(_badge(
            source, "injuries_missing_timestamp", "warning",
            f"{without_timestamp} registro(s) sin timestamp", observed_at=now,
            details={"records_without_timestamp": without_timestamp},
        ))
    if conflicts:
        cats = conflict_breakdown["by_category"]
        badges.append(_badge(
            source, "injuries_source_conflict", "warning",
            (
                f"{len(conflicts)} discrepancia(s) ESPN vs reporte oficial: "
                f"{cats['identity_or_normalization']} normalización/identidad, "
                f"{cats['different_moments']} momentos distintos, "
                f"{cats['current_disagreement']} desacuerdos vigentes "
                f"({conflict_breakdown['current_disagreements_affecting_current_opportunities']} afectan oportunidades actuales; "
                f"{conflict_breakdown.get('affects_current_opportunity', 0)} del total en eventos con props actuales), "
                f"{cats['source_missing_or_stale']} fuente ausente/obsoleta. "
                "No se elige el estado más favorable."
            ),
            observed_at=now,
            details={
                "conflicts": conflicts,
                "conflict_count": len(conflicts),
                "conflict_breakdown": conflict_breakdown,
                "preserve_uncertainty": True,
            },
        ))
    if not official_available:
        badges.append(_badge(
            source, "injuries_official_unavailable", "warning",
            "Reporte oficial de disponibilidad no disponible", observed_at=now,
            details={"official_report_at": None, "availability_error": availability_error or None},
        ))

    details = {
        "snapshot_id": _snapshot_id(snapshot),
        "fetched_at": fetched_at.isoformat() if fetched_at else None,
        "records_count": len(records),
        "incomplete_records": incomplete,
        "missing_status_records": missing_status,
        "records_without_timestamp": without_timestamp,
        "stale_skipped": int(data.get("stale_skipped") or 0),
        "by_team_count": len(by_team),
        "source_conflicts": len(conflicts),
        "source_conflict_players": conflicts,
        "conflicts": conflicts,
        "conflict_breakdown": conflict_breakdown,
        "conflict_analysis_policy": "injury_conflict_preservation_v1",
        "conflict_scope_note": (
            "Todos los conflictos se conservan con jugador, IDs disponibles, equipo, evento, "
            "estado original y normalizado de cada fuente, timestamps y regla aplicada. "
            "El alcance por evento y la relevancia para oportunidades actuales quedan en el detalle."
        ),
        "official_report_at": official_report_at.isoformat() if official_report_at else None,
        "official_report_available": official_available,
        "official_report_fresh": report_fresh,
        "official_report_age_minutes": official_age_minutes,
        "availability_error": availability_error or None,
        "error": error_text or None,
    }
    return _quality_result(
        source=source, status=status, observed_at=now, fresh=fresh, age_hours=age_hours,
        max_age_hours=max_age_hours, missing_rate=missing_rate,
        error_rate=error_rate, details=details, badges=badges, r7=True,
        extra={
            "records_without_timestamp": without_timestamp,
            "incomplete_records": incomplete,
            "source_conflicts": len(conflicts),
            "conflict_breakdown": conflict_breakdown,
            "conflicts": conflicts,
            "official_report_available": official_available,
            "official_report_fresh": report_fresh,
        },
    )


def _availability_date_label(date_range: Any) -> str:
    if not isinstance(date_range, Mapping):
        return ""
    start = str(date_range.get("start") or "")
    end = str(date_range.get("end") or "")
    months = {
        1: "enero", 2: "febrero", 3: "marzo", 4: "abril", 5: "mayo", 6: "junio",
        7: "julio", 8: "agosto", 9: "septiembre", 10: "octubre", 11: "noviembre", 12: "diciembre",
    }
    def parts(value: str):
        try:
            d = datetime.fromisoformat(value).date()
            return d.day, months.get(d.month, str(d.month))
        except Exception:
            return None
    p1, p2 = parts(start), parts(end)
    if not p1:
        return ""
    if not p2 or p1 == p2:
        return f"{p1[0]} de {p1[1]}"
    if p1[1] == p2[1]:
        return f"{p1[0]} al {p2[0]} de {p1[1]}"
    return f"{p1[0]} de {p1[1]} al {p2[0]} de {p2[1]}"


def assess_availability_quality(
    injuries_snapshot: Any,
    *,
    events: Optional[Mapping[str, Any]] = None,
    props: Optional[Sequence[Mapping[str, Any]]] = None,
    now: Optional[datetime] = None,
    max_age_minutes: Optional[float] = None,
) -> Dict[str, Any]:
    """Chequeo del reporte oficial NBA por partido/equipo bajo R7."""
    source = "availability"
    now = now or _utc_now()
    max_age_minutes = float(
        max_age_minutes if max_age_minutes is not None else DEFAULT_AVAILABILITY_MAX_AGE_MIN
    )
    max_age_hours = max_age_minutes / 60.0
    data = _snapshot_data(injuries_snapshot)
    if data is None:
        return _quality_result(
            source=source, status="missing", observed_at=now, fresh=False, age_hours=None,
            max_age_hours=max_age_hours, missing_rate=1.0, error_rate=0.0,
            details={"snapshot": "missing"},
            badges=[_badge(
                source, "availability_missing", "critical", "Sin datos de availability",
                observed_at=now, details={"snapshot": "missing"},
            )],
            r7=True,
            extra={"not_submitted_rate": 0.0, "availability_status": "not_consulted"},
        )

    error_text = str(data.get("availability_error") or "").strip()
    error_rate = 1.0 if error_text else 0.0
    report_at = _parse_ts(data.get("official_report_at"))
    age_seconds = _age_from(report_at, now)
    age_minutes = age_seconds / 60.0 if age_seconds is not None else None
    fresh = age_minutes is not None and age_minutes <= max_age_minutes
    by_event = data.get("by_event") if isinstance(data.get("by_event"), Mapping) else {}

    total_cells = 0
    submitted_cells = 0
    missing_cells = 0
    not_submitted_cells = 0

    if events is not None:
        events_source = events if isinstance(events, Mapping) else {}
        for key, event in events_source.items():
            teams: List[Optional[str]] = []
            if isinstance(event, Mapping):
                for team_key in ("home_abbr", "away_abbr"):
                    team = event.get(team_key)
                    if team:
                        teams.append(str(team).upper())
            if not teams:
                teams = [None]
            game = by_event.get(key)
            if not isinstance(game, Mapping):
                total_cells += len(teams)
                missing_cells += len(teams)
                continue
            teams_status = game.get("teams") if isinstance(game.get("teams"), Mapping) else {}
            if teams == [None]:
                if teams_status:
                    for status in teams_status.values():
                        total_cells += 1
                        if str(status).lower() == "submitted":
                            submitted_cells += 1
                        else:
                            missing_cells += 1
                            if "not" in str(status).lower():
                                not_submitted_cells += 1
                else:
                    total_cells += 1
                    missing_cells += 1
                continue
            for team in teams:
                status = str(teams_status.get(team) or "").strip().lower()
                total_cells += 1
                if status == "submitted":
                    submitted_cells += 1
                else:
                    missing_cells += 1
                    if status in ("not_submitted", "not submitted", "not yet submitted"):
                        not_submitted_cells += 1
        events_expected = len(events_source)
    else:
        events_expected = len(by_event)
        for game in by_event.values():
            if not isinstance(game, Mapping):
                total_cells += 1
                missing_cells += 1
                continue
            teams_status = game.get("teams") if isinstance(game.get("teams"), Mapping) else {}
            if not teams_status:
                total_cells += 1
                missing_cells += 1
                continue
            for status in teams_status.values():
                total_cells += 1
                if str(status).lower() == "submitted":
                    submitted_cells += 1
                else:
                    missing_cells += 1
                    if "not" in str(status).lower():
                        not_submitted_cells += 1

    if error_text or report_at is None:
        missing_rate = 1.0
    elif total_cells:
        missing_rate = missing_cells / total_cells
    else:
        missing_rate = 0.0 if by_event else (1.0 if events is not None and len(events) else 0.0)
    not_submitted_rate = (not_submitted_cells / total_cells) if total_cells else 0.0

    coverage_units: Dict[str, Any] = {}
    try:
        from utils.availability_policy import assess_availability_coverage
        coverage_units = assess_availability_coverage(
            {
                "events": events if isinstance(events, Mapping) else {},
                "props": list(props or []),
            },
            data,
            now,
        )
    except Exception:
        coverage_units = {}

    player_status_counts: Counter = Counter()
    players_total = 0
    players_without_status = 0
    for game in by_event.values():
        if not isinstance(game, Mapping):
            continue
        game_teams = game.get("by_team") if isinstance(game.get("by_team"), Mapping) else {}
        for team_rows in game_teams.values():
            if not isinstance(team_rows, (list, tuple)):
                continue
            for record in team_rows:
                if not isinstance(record, Mapping):
                    continue
                players_total += 1
                status_text = str(record.get("status") or "").strip().upper()
                if not status_text:
                    players_without_status += 1
                else:
                    player_status_counts[status_text] += 1

    if error_text:
        status = "error"
    elif report_at is None:
        status = "missing"
    elif not fresh:
        status = "stale"
    elif missing_rate > 0:
        status = "degraded"
    else:
        status = "ok"

    badges: List[Dict[str, Any]] = []
    if status == "error":
        badges.append(_badge(
            source, "availability_error", "error",
            f"Reporte oficial no disponible: {error_text[:120]}", observed_at=now,
            details={"error": error_text, "missing_rate": 1.0, "r7": R7_POLICY},
        ))
    elif status == "missing":
        badges.append(_badge(
            source, "availability_missing", "critical",
            "Sin reporte oficial fechado", observed_at=now,
            details={"official_report_at": None, "r7": R7_POLICY},
        ))
    elif status == "stale":
        badges.append(_badge(
            source, "availability_stale", "warning",
            "Reporte oficial de disponibilidad desactualizado (>180 min)", observed_at=now,
            details={"age_minutes": round(age_minutes, 2) if age_minutes is not None else None, "max_age_minutes": max_age_minutes},
        ))
    if missing_cells and status not in ("error", "missing"):
        units = coverage_units
        not_sub_units = int(units.get("team_event_records_not_submitted", not_submitted_cells))
        no_record_units = int(units.get(
            "team_event_records_no_record",
            max(0, missing_cells - not_submitted_cells),
        ))
        error_units = int(units.get("team_event_records_error", 0))
        stale_units = int(units.get("team_event_records_stale", 0))
        events_total_label = int(units.get("events_total", events_expected))
        date_label = _availability_date_label(units.get("date_range"))
        date_suffix = f" del {date_label}" if date_label else ""
        def _record_label(count: int) -> str:
            return f"{count} {'registro' if count == 1 else 'registros'} equipo-partido"
        pieces = []
        if not_sub_units:
            pieces.append(f"{_record_label(not_sub_units)} sin envío confirmado")
        if no_record_units:
            pieces.append(f"{_record_label(no_record_units)} sin registro en el reporte oficial")
        if error_units:
            pieces.append(f"{_record_label(error_units)} con error de fuente")
        if stale_units:
            pieces.append(f"{_record_label(stale_units)} con reporte obsoleto")
        if not pieces:
            pieces.append(f"{_record_label(missing_cells)} sin información verificable")
        message = (
            f"{' y '.join(pieces)} en {events_total_label} partidos{date_suffix} "
            "(R7: ausencia desconocida, nunca jugador sano)"
        )
        badge_details = {
            "missing_cells": missing_cells,
            "not_submitted_cells": not_submitted_cells,
            "team_cells_total": total_cells,
            "team_event_records_total": int(units.get("team_event_records_total", total_cells)),
            "team_event_records_submitted": int(units.get("team_event_records_submitted", submitted_cells)),
            "team_event_records_not_submitted": not_sub_units,
            "team_event_records_no_record": no_record_units,
            "team_event_records_error": error_units,
            "team_event_records_unknown": int(units.get("team_event_records_unknown", 0)),
            "team_event_records_stale": stale_units,
            "teams_unique_total": units.get("teams_unique_total"),
            "teams_unique_all_records_submitted": units.get("teams_unique_all_records_submitted"),
            "teams_unique_with_any_not_submitted": units.get("teams_unique_with_any_not_submitted"),
            "teams_unique_with_any_no_record": units.get("teams_unique_with_any_no_record"),
            "events_total": events_total_label,
            "events_eligible": units.get("events_eligible"),
            "events_in_official_report": units.get("events_in_official_report"),
            "events_missing_from_report": units.get("events_missing_from_report"),
            "current_opportunity_events_total": units.get("current_opportunity_events_total"),
            "current_opportunity_events_eligible": units.get("current_opportunity_events_eligible"),
            "current_opportunity_team_event_records_total": units.get("current_opportunity_team_event_records_total"),
            "current_opportunity_team_event_records_submitted": units.get("current_opportunity_team_event_records_submitted"),
            "current_opportunity_team_event_records_not_submitted": units.get("current_opportunity_team_event_records_not_submitted"),
            "current_opportunity_team_event_records_no_record": units.get("current_opportunity_team_event_records_no_record"),
            "date_range": units.get("date_range"),
            "date_range_label": date_label,
            "missing_rate": missing_rate,
            "not_submitted_rate": not_submitted_rate,
            "r7": R7_POLICY,
        }
        badges.append(_badge(
            source,
            "availability_incomplete",
            "warning",
            message,
            observed_at=now,
            details=badge_details,
        ))
    if players_without_status:
        badges.append(_badge(
            source, "availability_player_status_missing", "warning",
            f"{players_without_status} jugador(es) sin estado", observed_at=now,
            details={"players_without_status": players_without_status, "players_total": players_total},
        ))

    details = {
        "snapshot_id": _snapshot_id(injuries_snapshot),
        "official_report_at": report_at.isoformat() if report_at else None,
        "official_report_available": bool(report_at and not error_text),
        "age_minutes": round(age_minutes, 2) if age_minutes is not None else None,
        "max_age_minutes": max_age_minutes,
        "events_expected": events_expected,
        "events_with_availability": len(by_event),
        "team_cells_total": total_cells,
        "submitted_cells": submitted_cells,
        "missing_cells": missing_cells,
        "not_submitted_cells": not_submitted_cells,
        "not_submitted_rate": round(not_submitted_rate, 6),
        "players_total": players_total,
        "players_without_status": players_without_status,
        "players_by_status": dict(sorted(player_status_counts.items())),
        "error": error_text or None,
        "r7_policy": R7_POLICY,
        "availability_units": coverage_units,
        "events_total": coverage_units.get("events_total", events_expected),
        "events_in_official_report": coverage_units.get("events_in_official_report"),
        "events_missing_from_report": coverage_units.get("events_missing_from_report"),
        "events_eligible": coverage_units.get("events_eligible"),
        "events_with_not_submitted": coverage_units.get("events_with_not_submitted"),
        "events_with_no_record": coverage_units.get("events_with_no_record"),
        "team_event_records_total": coverage_units.get("team_event_records_total", total_cells),
        "team_event_records_submitted": coverage_units.get("team_event_records_submitted", submitted_cells),
        "team_event_records_not_submitted": coverage_units.get("team_event_records_not_submitted", not_submitted_cells),
        "team_event_records_no_record": coverage_units.get("team_event_records_no_record"),
        "team_event_records_error": coverage_units.get("team_event_records_error"),
        "team_event_records_unknown": coverage_units.get("team_event_records_unknown"),
        "team_event_records_stale": coverage_units.get("team_event_records_stale"),
        "teams_unique_total": coverage_units.get("teams_unique_total"),
        "teams_unique_all_records_submitted": coverage_units.get("teams_unique_all_records_submitted"),
        "teams_unique_with_any_not_submitted": coverage_units.get("teams_unique_with_any_not_submitted"),
        "teams_unique_with_any_no_record": coverage_units.get("teams_unique_with_any_no_record"),
        "teams_by_worst_status": coverage_units.get("teams_by_worst_status"),
        "current_opportunity_scope_available": coverage_units.get("current_opportunity_scope_available"),
        "current_opportunity_events_total": coverage_units.get("current_opportunity_events_total"),
        "current_opportunity_events_eligible": coverage_units.get("current_opportunity_events_eligible"),
        "current_opportunity_events_excluded": coverage_units.get("current_opportunity_events_excluded"),
        "current_opportunity_team_event_records_total": coverage_units.get("current_opportunity_team_event_records_total"),
        "current_opportunity_team_event_records_submitted": coverage_units.get("current_opportunity_team_event_records_submitted"),
        "current_opportunity_team_event_records_not_submitted": coverage_units.get("current_opportunity_team_event_records_not_submitted"),
        "current_opportunity_team_event_records_no_record": coverage_units.get("current_opportunity_team_event_records_no_record"),
        "date_range": coverage_units.get("date_range"),
        "units": coverage_units.get("units"),
    }
    extra_fields = {
        "not_submitted_rate": round(not_submitted_rate, 6),
        "submitted_rate": round(submitted_cells / total_cells, 6) if total_cells else 0.0,
        "players_total": players_total,
        "players_by_status": dict(sorted(player_status_counts.items())),
        "availability_units": coverage_units,
        "team_event_records_total": coverage_units.get("team_event_records_total", total_cells),
        "team_event_records_submitted": coverage_units.get("team_event_records_submitted", submitted_cells),
        "team_event_records_not_submitted": coverage_units.get("team_event_records_not_submitted", not_submitted_cells),
        "team_event_records_no_record": coverage_units.get("team_event_records_no_record"),
        "team_event_records_error": coverage_units.get("team_event_records_error"),
        "team_event_records_stale": coverage_units.get("team_event_records_stale"),
        "teams_unique_total": coverage_units.get("teams_unique_total"),
        "current_opportunity_events_total": coverage_units.get("current_opportunity_events_total"),
        "current_opportunity_events_eligible": coverage_units.get("current_opportunity_events_eligible"),
        "current_opportunity_team_event_records_total": coverage_units.get("current_opportunity_team_event_records_total"),
        "current_opportunity_team_event_records_submitted": coverage_units.get("current_opportunity_team_event_records_submitted"),
        "date_range": coverage_units.get("date_range"),
    }
    return _quality_result(
        source=source, status=status, observed_at=now, fresh=fresh,
        age_hours=age_seconds / 3600.0 if age_seconds is not None else None,
        max_age_hours=max_age_hours, missing_rate=missing_rate,
        error_rate=error_rate, details=details, badges=badges, r7=True,
        extra=extra_fields,
    )


def assess_schedule_quality(
    colombia_snapshot: Any,
    *,
    now: Optional[datetime] = None,
    max_age_hours: Optional[float] = None,
) -> Dict[str, Any]:
    """Discrepancias de horario detectadas por la reconciliacion NBA/ESPN."""
    source = "schedule"
    now = now or _utc_now()
    max_age_hours = float(max_age_hours if max_age_hours is not None else getattr(config, "STATS_TTL_HOURS", 6.0))
    data = _snapshot_data(colombia_snapshot)
    if data is None:
        return _quality_result(
            source=source, status="missing", observed_at=now, fresh=False, age_hours=None,
            max_age_hours=max_age_hours, missing_rate=1.0, error_rate=0.0,
            details={"snapshot": "missing"},
            badges=[_badge(
                source, "schedule_missing", "critical", "Sin snapshot para verificar horarios",
                observed_at=now, details={"snapshot": "missing"},
            )],
            extra={"availability_status": "not_consulted"},
        )
    created = _snapshot_created_at(colombia_snapshot)
    age_seconds = _age_from(created, now)
    age_hours = age_seconds / 3600.0 if age_seconds is not None else None
    fresh = age_hours is not None and age_hours <= max_age_hours
    events = data.get("events") if isinstance(data.get("events"), Mapping) else {}
    events_total = len(events)
    confirmed = 0
    conflicts = 0
    stale = 0
    unconfirmed = 0
    missing_verification = 0
    events_without_time = 0
    error_count = 0
    max_difference = 0.0
    tolerance_minutes = DEFAULT_SCHEDULE_TOLERANCE_MIN
    discrepancies: List[Dict[str, Any]] = []
    providers_selected: Counter = Counter()
    selection_reasons: Counter = Counter()
    schedule_errors = data.get("schedule_errors") if isinstance(data.get("schedule_errors"), list) else []
    initial_schedule_errors = len(schedule_errors)

    for key, event in events.items():
        if not isinstance(event, Mapping):
            event = {}
        start_value = event.get("start_time")
        start_dt = _parse_ts(start_value)
        if start_dt is None:
            events_without_time += 1
        verification = event.get("schedule_verification")
        verification = verification if isinstance(verification, Mapping) else {}
        raw_status = str(verification.get("status") or "").strip().lower()
        conflict = bool(event.get("schedule_conflict")) or raw_status == "conflict"
        tolerance = _finite_float(verification.get("tolerance_minutes"))
        if tolerance is not None:
            tolerance_minutes = tolerance
        difference = _finite_float(verification.get("difference_minutes"))
        if difference is not None:
            max_difference = max(max_difference, abs(difference))
        if conflict:
            conflicts += 1
            status = "conflict"
            provider_selected = "provider_event"
            selection_reason = "conflict_exceeds_tolerance_preserve_provider_time"
        elif raw_status == "stale":
            stale += 1
            status = "stale"
            provider_selected = "provider_event"
            selection_reason = "stale_cache_preserve_provider_time"
        elif raw_status == "unconfirmed":
            unconfirmed += 1
            status = "unconfirmed"
            provider_selected = "provider_event"
            selection_reason = "unconfirmed_preserve_provider_time"
            if verification.get("error"):
                error_count += 1
        elif raw_status == "confirmed":
            confirmed += 1
            provider_selected = str(verification.get("source") or "NBA ScheduleLeagueV2")
            selection_reason = "within_tolerance_use_nba_time"
            providers_selected[provider_selected] += 1
            selection_reasons[selection_reason] += 1
            continue
        else:
            missing_verification += 1
            status = "missing"
            provider_selected = "provider_event"
            selection_reason = "missing_verification"
        providers_selected[provider_selected] += 1
        selection_reasons[selection_reason] += 1
        discrepancies.append(
            {
                "match_key": str(key),
                "status": status,
                "difference_minutes": difference,
                "tolerance_minutes": verification.get("tolerance_minutes"),
                "provider_start_time": verification.get("provider_start_time")
                or event.get("start_time"),
                "nba_start_time": verification.get("nba_start_time"),
                "provider_selected": provider_selected,
                "selection_reason": selection_reason,
                "error": verification.get("error"),
            }
        )

    duplicate_events = _duplicate_event_count(events)
    error_count += initial_schedule_errors
    if events_total:
        discrepancy_rate = conflicts / events_total
        missing_rate = min(1.0, (missing_verification + events_without_time) / events_total)
        error_rate = min(1.0, error_count / events_total)
    else:
        discrepancy_rate = 0.0
        missing_rate = 1.0
        error_rate = 0.0

    if events_total == 0:
        status = "missing"
    elif conflicts > 0:
        status = "conflict"
    elif age_hours is None:
        status = "missing"
    elif not fresh or stale > 0:
        status = "stale"
    elif (
        unconfirmed > 0 or missing_verification > 0 or events_without_time > 0
        or duplicate_events > 0 or error_count > 0
    ):
        status = "degraded"
    else:
        status = "ok"

    badges: List[Dict[str, Any]] = []
    if status == "missing":
        badges.append(_badge(
            source, "schedule_missing", "critical",
            "Sin eventos o timestamp de reconciliacion", observed_at=now,
            details={"events_total": events_total, "snapshot_created_at": created.isoformat() if created else None},
        ))
    elif status == "conflict":
        badges.append(_badge(
            source, "schedule_conflict", "error",
            f"{conflicts} partido(s) con discrepancia de horario > tolerancia",
            observed_at=now,
            details={
                "conflicts": conflicts,
                "tolerance_minutes": tolerance_minutes,
                "max_difference_minutes": round(max_difference, 2) if max_difference else 0.0,
                "discrepancies": discrepancies,
            },
        ))
    elif status == "stale":
        badges.append(_badge(
            source, "schedule_stale", "warning",
            "Reconciliacion de horarios desactualizada o en cache stale",
            observed_at=now,
            details={"stale": stale, "age_hours": round(age_hours, 2) if age_hours is not None else None},
        ))
    elif status == "degraded":
        badges.append(_badge(
            source, "schedule_unconfirmed", "warning",
            "Hay partidos sin confirmacion de horario",
            observed_at=now,
            details={
                "unconfirmed": unconfirmed,
                "missing_verification": missing_verification,
                "events_without_time": events_without_time,
                "duplicate_events": duplicate_events,
                "errors": error_count,
            },
        ))
    if stale and status == "conflict":
        badges.append(_badge(
            source, "schedule_stale", "warning",
            f"{stale} partido(s) con cache stale", observed_at=now,
            details={"stale": stale},
        ))
    if unconfirmed and status not in ("degraded", "conflict"):
        badges.append(_badge(
            source, "schedule_unconfirmed", "warning",
            f"{unconfirmed} partido(s) sin confirmar", observed_at=now,
            details={"unconfirmed": unconfirmed},
        ))
    if events_without_time:
        badges.append(_badge(
            source, "schedule_events_without_time", "warning",
            f"{events_without_time} evento(s) sin hora de inicio", observed_at=now,
            details={"events_without_time": events_without_time},
        ))
    if duplicate_events:
        badges.append(_badge(
            source, "schedule_duplicate_events", "warning",
            f"{duplicate_events} evento(s) duplicado(s)", observed_at=now,
            details={"duplicate_events": duplicate_events},
        ))
    if error_count:
        badges.append(_badge(
            source, "schedule_provider_error", "error",
            f"{error_count} error(es) de proveedor de horarios", observed_at=now,
            details={"errors": error_count, "schedule_errors": schedule_errors[:20]},
        ))

    details = {
        "snapshot_id": _snapshot_id(colombia_snapshot),
        "snapshot_created_at": created.isoformat() if created else None,
        "events_total": events_total,
        "confirmed": confirmed,
        "conflicts": conflicts,
        "stale": stale,
        "unconfirmed": unconfirmed,
        "missing_verification": missing_verification,
        "events_without_time": events_without_time,
        "duplicate_events": duplicate_events,
        "errors": error_count,
        "schedule_errors": schedule_errors[:20],
        "discrepancy_rate": round(discrepancy_rate, 6),
        "missing_rate": round(missing_rate, 6),
        "max_difference_minutes": round(max_difference, 2) if max_difference else 0.0,
        "tolerance_minutes": tolerance_minutes,
        "providers_selected": dict(sorted(providers_selected.items())),
        "selection_reasons": dict(sorted(selection_reasons.items())),
        "discrepancies": discrepancies,
    }
    return _quality_result(
        source=source, status=status, observed_at=now, fresh=fresh,
        age_hours=age_hours, max_age_hours=max_age_hours,
        missing_rate=missing_rate, error_rate=error_rate,
        details=details, badges=badges,
        extra={
            "events_without_time": events_without_time,
            "duplicate_events": duplicate_events,
            "providers_selected": dict(sorted(providers_selected.items())),
        },
    )


def _assess_snapshots_quality_legacy_v0(
    db: Any,
    *,
    now: Optional[datetime] = None,
    retention_days: Optional[float] = None,
) -> Dict[str, Any]:
    """Integridad, referencias, proteccion y retencion de ``snapshots``."""
    source = "snapshots"
    now = now or _utc_now()
    retention_days = float(
        retention_days if retention_days is not None else getattr(config, "SNAPSHOT_RETENTION_DAYS", 30)
    )
    cutoff = now - timedelta(days=retention_days)
    conn = db._connect()
    try:
        table_names = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        snapshots = [dict(row) for row in conn.execute(
            "SELECT id, created_at, kind, payload_json FROM snapshots ORDER BY id"
        ).fetchall()]
        predictions = [dict(row) for row in conn.execute(
            "SELECT id, data_snapshot_id FROM predictions"
        ).fetchall()] if "predictions" in table_names else []
        observations = [dict(row) for row in conn.execute(
            "SELECT id, data_snapshot_id FROM prediction_observations"
        ).fetchall()] if "prediction_observations" in table_names else []
        trial_rows = [dict(row) for row in conn.execute(
            "SELECT experiment_id, data_snapshot_id FROM trial_run"
        ).fetchall()] if "trial_run" in table_names else []
        history_rows = [dict(row) for row in conn.execute(
            "SELECT experiment_id, data_snapshot_id, rebaseline_snapshot_id FROM trial_history"
        ).fetchall()] if "trial_history" in table_names else []
        trigger_names = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger'"
            ).fetchall()
        }
    finally:
        conn.close()

    snapshot_ids = {int(row["id"]) for row in snapshots}
    snapshot_kind = {int(row["id"]): str(row["kind"]) for row in snapshots}
    kind_counts = Counter(str(row["kind"]) for row in snapshots)
    parsed_created = {
        int(row["id"]): _parse_ts(row["created_at"]) for row in snapshots
    }
    latest_created = max((ts for ts in parsed_created.values() if ts is not None), default=None)
    oldest_created = min((ts for ts in parsed_created.values() if ts is not None), default=None)
    latest_age_hours = _age_from(latest_created, now)
    latest_age_hours = latest_age_hours / 3600.0 if latest_age_hours is not None else None
    fresh = bool(snapshots) and latest_created is not None and latest_created >= cutoff

    referenced_ids = set()
    reference_issues: List[Dict[str, Any]] = []

    def add_reference(kind: str, ident: Any, ref: Any) -> None:
        if ref is None:
            return
        try:
            ref_int = int(ref)
        except (TypeError, ValueError):
            reference_issues.append({"kind": kind, "id": ident, "reference": ref, "issue": "invalid"})
            return
        referenced_ids.add(ref_int)
        if ref_int not in snapshot_ids:
            reference_issues.append({"kind": kind, "id": ident, "reference": ref_int, "issue": "missing"})

    for row in predictions:
        add_reference("prediction", row.get("id"), row.get("data_snapshot_id"))
    for row in observations:
        add_reference("observation", row.get("id"), row.get("data_snapshot_id"))
    for row in trial_rows:
        add_reference("trial_run", row.get("experiment_id"), row.get("data_snapshot_id"))
    for row in history_rows:
        add_reference("trial_history", row.get("experiment_id"), row.get("data_snapshot_id"))
        add_reference("trial_history_rebaseline", row.get("experiment_id"), row.get("rebaseline_snapshot_id"))

    predictions_without_snapshot = sum(1 for row in predictions if row.get("data_snapshot_id") is None)
    observations_without_snapshot = sum(1 for row in observations if row.get("data_snapshot_id") is None)
    experiments_without_snapshot = sum(1 for row in trial_rows if row.get("data_snapshot_id") is None)
    experiments_without_snapshot += sum(
        1 for row in history_rows
        if row.get("data_snapshot_id") is None or row.get("rebaseline_snapshot_id") is None
    )

    seed_binding_errors: List[Dict[str, Any]] = []
    for row in trial_rows:
        ref = row.get("data_snapshot_id")
        if ref is not None and int(ref) in snapshot_ids and snapshot_kind.get(int(ref)) != "experiment_seed":
            seed_binding_errors.append(
                {"kind": "trial_run", "id": row.get("experiment_id"), "reference": int(ref),
                 "expected_kind": "experiment_seed", "actual_kind": snapshot_kind.get(int(ref))}
            )
    for row in history_rows:
        for key, expected in (("data_snapshot_id", "experiment_seed"), ("rebaseline_snapshot_id", "rebaseline_seed")):
            ref = row.get(key)
            if ref is not None and int(ref) in snapshot_ids and snapshot_kind.get(int(ref)) != expected:
                seed_binding_errors.append(
                    {"kind": "trial_history", "id": row.get("experiment_id"), "reference": int(ref),
                     "expected_kind": expected, "actual_kind": snapshot_kind.get(int(ref))}
                )

    immutable_ids = {
        snapshot_id for snapshot_id, kind in snapshot_kind.items()
        if kind in _IMMUTABLE_SNAPSHOT_KINDS
    }
    protected_ids = referenced_ids | immutable_ids
    old_ids = {
        snapshot_id for snapshot_id, ts in parsed_created.items()
        if ts is not None and ts < cutoff
    }
    old_protected_ids = sorted(old_ids & protected_ids)
    old_unprotected_ids = sorted(old_ids - protected_ids)
    protected_referenced_count = len(referenced_ids & snapshot_ids)
    seed_counts = {
        kind: kind_counts.get(kind, 0)
        for kind in sorted(_IMMUTABLE_SNAPSHOT_KINDS)
    }
    delete_guard_present = "snapshots_protected_no_delete" in trigger_names
    update_guard_present = "snapshots_seed_no_update" in trigger_names

    broken_references = [issue for issue in reference_issues if issue["issue"] == "missing"]
    integrity_errors = list(reference_issues) + seed_binding_errors
    missing_reference_count = (
        len(broken_references) + predictions_without_snapshot
        + observations_without_snapshot + experiments_without_snapshot
    )
    reference_denominator = max(
        1,
        len(predictions) + len(observations) + len(trial_rows) + len(history_rows) * 2,
    )
    missing_rate = 1.0 if not snapshots else min(1.0, missing_reference_count / reference_denominator)
    error_rate = (
        min(1.0, len(integrity_errors) / max(1, len(snapshots)))
        if snapshots else 0.0
    )

    if not snapshots:
        status = "missing"
    elif (
        broken_references or predictions_without_snapshot or observations_without_snapshot
        or experiments_without_snapshot or seed_binding_errors
        or not delete_guard_present or not update_guard_present
    ):
        status = "error"
    elif old_unprotected_ids:
        status = "stale"
    else:
        status = "ok"

    badges: List[Dict[str, Any]] = []
    if not snapshots:
        badges.append(_badge(
            source, "snapshots_missing", "critical", "No hay snapshots persistidos",
            observed_at=now, details={"snapshot_count": 0},
        ))
    if broken_references:
        badges.append(_badge(
            source, "snapshots_broken_reference", "critical",
            f"{len(broken_references)} referencia(s) rota(s) a snapshots",
            observed_at=now, details={"broken_references": broken_references[:20], "count": len(broken_references)},
        ))
    if predictions_without_snapshot:
        badges.append(_badge(
            source, "predictions_without_snapshot", "critical",
            f"{predictions_without_snapshot} prediccion(es) sin snapshot",
            observed_at=now, details={"predictions_without_snapshot": predictions_without_snapshot},
        ))
    if observations_without_snapshot:
        badges.append(_badge(
            source, "observations_without_snapshot", "error",
            f"{observations_without_snapshot} observacion(es) sin snapshot",
            observed_at=now, details={"observations_without_snapshot": observations_without_snapshot},
        ))
    if experiments_without_snapshot:
        badges.append(_badge(
            source, "experiments_without_snapshot", "error",
            f"{experiments_without_snapshot} experimento(s) sin snapshot",
            observed_at=now, details={"experiments_without_snapshot": experiments_without_snapshot},
        ))
    if seed_binding_errors:
        badges.append(_badge(
            source, "snapshots_seed_binding_error", "critical",
            "Snapshot semilla no corresponde al tipo esperado",
            observed_at=now, details={"errors": seed_binding_errors[:20]},
        ))
    if not delete_guard_present or not update_guard_present:
        badges.append(_badge(
            source, "snapshots_prune_guard_missing", "critical",
            "Faltan triggers de proteccion de snapshots",
            observed_at=now,
            details={
                "delete_guard_present": delete_guard_present,
                "update_guard_present": update_guard_present,
            },
        ))
    if old_unprotected_ids:
        badges.append(_badge(
            source, "snapshots_too_old", "warning",
            f"{len(old_unprotected_ids)} snapshot(s) antiguo(s) sin proteccion",
            observed_at=now,
            details={"old_unprotected_ids": old_unprotected_ids[:20], "retention_days": retention_days},
        ))
    if old_protected_ids:
        badges.append(_badge(
            source, "snapshots_protected_retained", "info",
            f"{len(old_protected_ids)} snapshot(s) antiguo(s) protegido(s) por referencia/semilla",
            observed_at=now,
            details={"old_protected_ids": old_protected_ids[:20], "count": len(old_protected_ids)},
        ))

    details = {
        "snapshot_count": len(snapshots),
        "kind_counts": dict(sorted(kind_counts.items())),
        "seed_snapshot_counts": seed_counts,
        "protected_referenced_count": protected_referenced_count,
        "protected_seed_count": len(immutable_ids),
        "would_prune_ids": old_unprotected_ids,
        "protected_in_prune_plan": sorted(set(old_unprotected_ids) & protected_ids),
        "old_protected_ids": old_protected_ids,
        "old_unprotected_ids": old_unprotected_ids,
        "delete_guard_present": delete_guard_present,
        "update_guard_present": update_guard_present,
        "broken_references": broken_references[:20],
        "predictions_without_snapshot": predictions_without_snapshot,
        "observations_without_snapshot": observations_without_snapshot,
        "experiments_without_snapshot": experiments_without_snapshot,
        "seed_binding_errors": seed_binding_errors[:20],
        "latest_snapshot_at": latest_created.isoformat() if latest_created else None,
        "oldest_snapshot_at": oldest_created.isoformat() if oldest_created else None,
        "latest_age_hours": round(latest_age_hours, 2) if latest_age_hours is not None else None,
        "retention_days": retention_days,
        "integrity_errors": len(integrity_errors),
    }
    return _quality_result(
        source=source, status=status, observed_at=now, fresh=fresh,
        age_hours=latest_age_hours, max_age_hours=retention_days * 24.0,
        missing_rate=missing_rate, error_rate=error_rate,
        details=details, badges=badges,
        extra={
            "snapshot_count": len(snapshots),
            "protected_referenced_count": protected_referenced_count,
            "protected_seed_count": len(immutable_ids),
            "delete_guard_present": delete_guard_present,
            "update_guard_present": update_guard_present,
            "predictions_without_snapshot": predictions_without_snapshot,
            "observations_without_snapshot": observations_without_snapshot,
            "experiments_without_snapshot": experiments_without_snapshot,
            "broken_reference_count": len(broken_references),
        },
    )


def _new_lineage_stats() -> Dict[str, Any]:
    return {
        "total": 0,
        "provenance_status_counts": {"verified": 0, "contradictory": 0, "insufficient": 0},
        "snapshot_reference_missing": 0,
        "snapshot_reference_broken": 0,
        "data_snapshot_reference_broken": 0,
        "lineage_snapshot_reference_broken": 0,
        "existing_reference_inputs_insufficient": 0,
        "inputs_insufficient_for_reconstruction": 0,
        "lineage_roles_missing": 0,
        "missing_role_counts": {role: 0 for role in REQUIRED_LINEAGE_ROLES},
        "snapshot_after_issue": 0,
        "fingerprint_mismatch": 0,
        "payload_digest_mismatch": 0,
        "snapshot_kind_mismatch": 0,
        "fingerprint_or_digest_incompatible": 0,
        "complete_verifiable_lineage": 0,
        "replay_verifiable": 0,
        "replay_not_verifiable": 0,
        "replay_not_executed": 0,
        "replay_not_verifiable_reasons": {},
        "unclassified_reasons": {},
        "lineage_class_counts": {
            "complete_verifiable": 0,
            "existing_references_insufficient": 0,
            "nonexistent_snapshot_reference": 0,
            "no_snapshot_reference": 0,
        },
        "evaluation_excluded_from_prospective": 0,
        "pre_contract_total": 0,
        "post_contract_total": 0,
        "pre_contract_backfill_complete": 0,
        "pre_contract_reconstruction_limited": 0,
        "post_contract_complete": 0,
        "post_contract_incomplete": 0,
        "observation_lineage_missing": 0,
        "observation_lineage_metadata_mismatch": 0,
        "observation_lineage_broken_reference": 0,
        "observation_lineage_manifest_inputs_incomplete": 0,
        "lineage_policy_notes": [],
    }


def _bump(mapping: Dict[str, int], key: str, amount: int = 1) -> None:
    mapping[key] = int(mapping.get(key, 0)) + int(amount)


def _ref_int(value: Any) -> Tuple[Optional[int], bool]:
    """Return (int_ref, invalid). None/empty is handled by callers as missing."""
    if isinstance(value, bool):
        return None, True
    try:
        return int(value), False
    except (TypeError, ValueError):
        return None, True


def assess_snapshots_quality(
    db: Any,
    *,
    now: Optional[datetime] = None,
    retention_days: Optional[float] = None,
) -> Dict[str, Any]:
    """Lineage, provenance, legacy-vs-modern experiments and snapshot integrity.

    Historical limitations of verified ``legacy_imported`` rows and a validly
    archived legacy trial are reported in dedicated sections and excluded from
    the active failure status/banner. Real broken references, corrupt archives,
    modern experiment defects and incomplete diagnostic/prospective lineage
    remain active errors/critical alerts.
    """
    from storage.lineage_provenance import (
        POPULATIONS,
        PROVENANCE_POLICY,
        build_classification_context,
        classify_observation_row,
        classify_prediction_row,
        provenance_evidence_for_api,
    )
    from storage.trial import (
        trial_identity_status,
        verify_legacy_trial_archive,
    )
    from storage.observation_lineage import (
        OBSERVATION_BACKFILL_POLICY,
        OBSERVATION_LINEAGE_POLICY,
        observation_sha256,
    )

    source = "snapshots"
    now = now or _utc_now()
    retention_days = float(
        retention_days if retention_days is not None
        else getattr(config, "SNAPSHOT_RETENTION_DAYS", 30)
    )
    cutoff = now - timedelta(days=retention_days)
    try:
        from utils.model_identity import model_fingerprint as _effective_fingerprint
        current_fp = _effective_fingerprint()
    except Exception:
        current_fp = None

    conn = db._connect()
    try:
        table_names = {
            str(row[0]) for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        trigger_names = {
            str(row[0]) for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger'"
            ).fetchall()
        }

        def table_columns(name: str) -> set:
            if name not in table_names:
                return set()
            return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({name})").fetchall()}

        pcols = table_columns("predictions")
        ocols = table_columns("prediction_observations")
        snapshot_rows = [dict(r) for r in conn.execute(
            "SELECT id, created_at, kind, payload_json FROM snapshots ORDER BY id"
        ).fetchall()] if "snapshots" in table_names else []
        prediction_rows: List[Dict[str, Any]] = []
        if "predictions" in table_names:
            select = ["id", "issued_at", "model_fingerprint"]
            select.append("data_snapshot_id" if "data_snapshot_id" in pcols else "NULL AS data_snapshot_id")
            select.append("experiment_id" if "experiment_id" in pcols else "NULL AS experiment_id")
            prediction_rows = [
                dict(r) for r in conn.execute(
                    f"SELECT {', '.join(select)} FROM predictions ORDER BY id"
                ).fetchall()
            ]
        observation_rows: List[Dict[str, Any]] = []
        if "prediction_observations" in table_names:
            select = ["id", "issued_at", "model_fingerprint", "payload_json"]
            for col in (
                "match_key", "player", "player_key", "market", "side", "line",
                "market_line", "odds", "bookmaker", "tier", "raw_probability",
                "calibrated_probability", "reject_reason",
            ):
                select.append(col if col in ocols else f"NULL AS {col}")
            select.append("data_snapshot_id" if "data_snapshot_id" in ocols else "NULL AS data_snapshot_id")
            select.append("experiment_id" if "experiment_id" in ocols else "NULL AS experiment_id")
            observation_rows = [
                dict(r) for r in conn.execute(
                    f"SELECT {', '.join(select)} FROM prediction_observations ORDER BY id"
                ).fetchall()
            ]
        lineage_rows_all: List[Dict[str, Any]] = []
        if "prediction_lineage" in table_names:
            lineage_rows_all = [
                dict(r) for r in conn.execute(
                    "SELECT id, prediction_id, snapshot_id, role, snapshot_kind, "
                    "model_fingerprint, payload_sha256, captured_at, issued_at "
                    "FROM prediction_lineage ORDER BY prediction_id, role, snapshot_id, id"
                ).fetchall()
            ]
        trial_rows = [dict(r) for r in conn.execute("SELECT * FROM trial_run").fetchall()] if "trial_run" in table_names else []
        history_rows = [dict(r) for r in conn.execute("SELECT * FROM trial_history").fetchall()] if "trial_history" in table_names else []
        observation_lineage_rows = {}
        observation_lineage_refs: set = set()
        if "observation_lineage" in table_names:
            for r in conn.execute("SELECT * FROM observation_lineage ORDER BY observation_id").fetchall():
                rec = dict(r)
                observation_lineage_rows[str(rec.get("observation_id"))] = rec
        if "analysis_run_snapshot_refs" in table_names:
            for r in conn.execute(
                "SELECT execution_id, manifest_snapshot_id, snapshot_id FROM analysis_run_snapshot_refs"
            ).fetchall():
                rec = dict(r)
                observation_lineage_refs.add((
                    str(rec.get("execution_id")), int(rec.get("manifest_snapshot_id")),
                    int(rec.get("snapshot_id")),
                ))
        ctx = build_classification_context(conn)
        legacy_trial = None
        legacy_archive_issues: List[str] = []
        modern_experiments: List[Dict[str, Any]] = []
        for row in trial_rows:
            identity = trial_identity_status(row)
            close_kind = str(row.get("close_kind") or "").strip()
            if close_kind == "legacy_unidentified" or (identity == "legacy_unidentified" and not str(row.get("experiment_id") or "").strip()):
                info = verify_legacy_trial_archive(conn, row)
                if legacy_trial is None:
                    legacy_trial = info
                if info and not info.get("valid"):
                    legacy_archive_issues.extend(info.get("issues") or [])
            else:
                modern_experiments.append({**row, "_source_table": "trial_run"})
        for row in history_rows:
            modern_experiments.append({**row, "_source_table": "trial_history"})
    finally:
        conn.close()

    snapshots_meta: Dict[int, Dict[str, Any]] = {}
    digest_map: Dict[int, str] = {}
    for row in snapshot_rows:
        try:
            sid = int(row["id"])
        except (TypeError, ValueError):
            continue
        created_dt = _parse_ts(row.get("created_at"))
        snapshots_meta[sid] = {
            "id": sid,
            "kind": str(row.get("kind") or ""),
            "created_at": row.get("created_at"),
            "created_dt": created_dt,
        }
        if row.get("payload_json") is not None:
            digest_map[sid] = hashlib.sha256(str(row.get("payload_json")).encode("utf-8")).hexdigest()

    lineage_by_prediction: Dict[str, List[Dict[str, Any]]] = {}
    for row in lineage_rows_all:
        lineage_by_prediction.setdefault(str(row.get("prediction_id")), []).append(row)

    # Evaluate every analysis_run_manifest snapshot structurally.
    manifest_evals: Dict[str, Dict[str, Any]] = {}
    for mid, man in (ctx.get("manifests") or {}).items():
        payload = man.get("payload") if isinstance(man.get("payload"), dict) else {}
        reasons: List[str] = []
        input_items = payload.get("input_snapshots") if isinstance(payload.get("input_snapshots"), list) else []
        roles_present: Dict[str, int] = {}
        analysis_time = _parse_ts(payload.get("analysis_time_utc"))
        if analysis_time is None:
            reasons.append("manifest_analysis_time_missing")
        if not isinstance(payload.get("trial_state"), dict) or not payload.get("trial_state"):
            reasons.append("manifest_trial_state_missing")
        if not str(payload.get("model_fingerprint") or "").strip():
            reasons.append("manifest_fingerprint_missing")
        prediction_ids = {str(x) for x in (payload.get("prediction_ids") or [])}
        raw_obs_ids_for_empty_check = payload.get("observation_ids")
        if not prediction_ids and not (
            isinstance(raw_obs_ids_for_empty_check, list) and raw_obs_ids_for_empty_check
        ):
            reasons.append("manifest_prediction_ids_missing")
        if not input_items:
            reasons.append("manifest_input_snapshots_missing")
        for item in input_items:
            if not isinstance(item, dict):
                reasons.append("manifest_input_invalid")
                continue
            role = str(item.get("role") or "").strip()
            sid, sid_invalid = _ref_int(item.get("snapshot_id"))
            if not role:
                reasons.append("manifest_input_role_missing")
            if sid is None or sid_invalid or sid not in snapshots_meta:
                reasons.append("manifest_input_snapshot_missing")
                continue
            if roles_present.get(role) not in (None, sid):
                reasons.append("manifest_input_role_duplicate_conflict")
            roles_present[role] = sid
            meta = snapshots_meta.get(sid) or {}
            declared_kind = str(item.get("snapshot_kind") or "").strip()
            if declared_kind and declared_kind != str(meta.get("kind") or ""):
                reasons.append("manifest_input_snapshot_kind_mismatch")
            created_dt = meta.get("created_dt")
            if role == "analysis_context":
                # analysis_context se persiste inmediatamente después de fijar
                # analysis_time (unos ms) y antes de picks; es contexto de la
                # ejecución, no un input de mercado. Solo es inválido si
                # apareciera después del snapshot picks.
                picks_sid_check, picks_invalid_check = _ref_int(payload.get("picks_snapshot_id"))
                picks_meta = (
                    snapshots_meta.get(picks_sid_check)
                    if picks_sid_check is not None and not picks_invalid_check else None
                )
                if (
                    created_dt is not None and picks_meta
                    and picks_meta.get("created_dt") is not None
                    and created_dt > picks_meta["created_dt"]
                ):
                    reasons.append("manifest_analysis_context_after_picks")
            elif analysis_time is not None and created_dt is not None and created_dt > analysis_time:
                reasons.append("manifest_input_snapshot_after_analysis_time")
            declared = str(item.get("payload_sha256") or "")
            actual = digest_map.get(sid)
            if not declared or not actual or declared != actual:
                reasons.append("manifest_input_payload_sha256_mismatch")
        missing_roles = [r for r in REQUIRED_LINEAGE_ROLES if r not in roles_present]
        if missing_roles:
            reasons.append("manifest_input_roles_missing")
        picks_sid, picks_invalid = _ref_int(payload.get("picks_snapshot_id"))
        if picks_sid is None or picks_invalid or picks_sid not in snapshots_meta:
            reasons.append("manifest_picks_snapshot_missing")
        observation_policy = str(payload.get("observation_lineage_policy") or "").strip()
        raw_obs_ids = payload.get("observation_ids")
        obs_ids_list = sorted(str(x) for x in raw_obs_ids) if isinstance(raw_obs_ids, list) else []
        if observation_policy and not obs_ids_list:
            reasons.append("manifest_observation_ids_missing")
        if isinstance(raw_obs_ids, list):
            declared_obs_hash = str(payload.get("observation_ids_sha256") or "")
            if declared_obs_hash:
                actual_obs_hash = hashlib.sha256(
                    json.dumps(obs_ids_list, ensure_ascii=False, default=str).encode("utf-8")
                ).hexdigest()
                if declared_obs_hash != actual_obs_hash:
                    reasons.append("manifest_observation_ids_sha256_mismatch")
            declared_obs_count = payload.get("observation_count")
            if declared_obs_count is not None and int(declared_obs_count or 0) != len(obs_ids_list):
                reasons.append("manifest_observation_count_mismatch")
        reasons = list(dict.fromkeys(reasons))
        manifest_evals[str(mid)] = {
            "snapshot_id": man.get("snapshot_id"),
            "complete": not reasons,
            "reasons": reasons,
            "input_roles": sorted(roles_present),
            "missing_roles": missing_roles,
            "prediction_ids": prediction_ids,
            "observation_ids": obs_ids_list,
            "observation_ids_set": set(obs_ids_list),
            "observation_policy": observation_policy or None,
            "model_fingerprint": str(payload.get("model_fingerprint") or "").strip() or None,
            "analysis_time_utc": payload.get("analysis_time_utc"),
        }

    pred_stats = {pop: _new_lineage_stats() for pop in POPULATIONS}
    obs_stats = {pop: _new_lineage_stats() for pop in POPULATIONS}
    broken_references: List[Dict[str, Any]] = []
    seed_binding_errors: List[Dict[str, Any]] = []
    referenced_ids: set = set()
    provenance_status_totals: Dict[str, Dict[str, int]] = {"predictions": {}, "observations": {}}

    def add_broken(kind: str, ident: Any, ref: Any, ref_type: str, population: str) -> None:
        if len(broken_references) < 200:
            broken_references.append({
                "kind": kind, "id": ident, "reference": ref, "issue": "missing",
                "reference_type": ref_type, "population": population,
            })

    # ------------------------------------------------------------------
    # Predictions
    # ------------------------------------------------------------------
    for row in prediction_rows:
        rid = str(row.get("id"))
        poprec = classify_prediction_row(row, ctx)
        pop = poprec["population"]
        stats = pred_stats[pop]
        stats["total"] += 1
        _bump(stats["provenance_status_counts"], str(poprec.get("provenance_status") or "insufficient"))
        _bump(provenance_status_totals["predictions"], str(poprec.get("provenance_status") or "insufficient"))
        if pop == "unclassified":
            for reason in poprec.get("reasons") or ["unclassified"]:
                _bump(stats["unclassified_reasons"], reason)
        row_fp = str(row.get("model_fingerprint") or "").strip()
        issued_dt = _parse_ts(row.get("issued_at"))
        data_raw = row.get("data_snapshot_id")
        data_missing = data_raw is None or str(data_raw).strip() == ""
        data_int = None
        data_invalid = False
        if not data_missing:
            data_int, data_invalid = _ref_int(data_raw)
        data_exists = (not data_missing) and (not data_invalid) and data_int in snapshots_meta
        data_broken = (not data_missing) and not data_exists
        snapshot_after = False
        if not data_missing and not data_invalid:
            referenced_ids.add(int(data_int))
        if data_exists and issued_dt is not None:
            meta = snapshots_meta.get(data_int) or {}
            if meta.get("created_dt") is not None and meta["created_dt"] > issued_dt:
                snapshot_after = True
        if data_missing:
            stats["snapshot_reference_missing"] += 1
        if data_broken:
            stats["snapshot_reference_broken"] += 1
            stats["data_snapshot_reference_broken"] += 1
            add_broken("prediction", rid, data_raw, "data_snapshot_id", pop)

        refs = lineage_by_prediction.get(rid, [])
        present_roles = set()
        lineage_broken_count = 0
        lineage_digest_bad = 0
        lineage_fp_bad = 0
        lineage_kind_bad = 0
        any_lineage_exists = False
        for ref in refs:
            role = str(ref.get("role") or "")
            if role:
                present_roles.add(role)
            sid, sid_invalid = _ref_int(ref.get("snapshot_id"))
            if sid is None or sid_invalid or sid not in snapshots_meta:
                lineage_broken_count += 1
                add_broken("prediction", rid, ref.get("snapshot_id"), "lineage_prediction_lineage", pop)
                continue
            any_lineage_exists = True
            referenced_ids.add(int(sid))
            meta = snapshots_meta.get(sid) or {}
            if str(ref.get("snapshot_kind") or "") != str(meta.get("kind") or ""):
                lineage_kind_bad += 1
            declared_digest = str(ref.get("payload_sha256") or "")
            actual_digest = digest_map.get(sid)
            if not declared_digest or not actual_digest or declared_digest != actual_digest:
                lineage_digest_bad += 1
            ref_fp = str(ref.get("model_fingerprint") or "").strip()
            if not row_fp or not ref_fp or ref_fp != row_fp:
                lineage_fp_bad += 1
            if issued_dt is not None:
                if meta.get("created_dt") is not None and meta["created_dt"] > issued_dt:
                    snapshot_after = True
                captured = _parse_ts(ref.get("captured_at"))
                if captured is not None and captured > issued_dt:
                    snapshot_after = True
        if snapshot_after:
            stats["snapshot_after_issue"] += 1

        missing_roles = [role for role in REQUIRED_LINEAGE_ROLES if role not in present_roles]
        if missing_roles:
            stats["lineage_roles_missing"] += 1
            for role in missing_roles:
                stats["missing_role_counts"][role] += 1
        has_fp_mismatch = bool(refs) and lineage_fp_bad > 0
        has_digest_mismatch = bool(refs) and lineage_digest_bad > 0
        has_kind_mismatch = bool(refs) and lineage_kind_bad > 0
        if has_fp_mismatch:
            stats["fingerprint_mismatch"] += 1
        if has_digest_mismatch:
            stats["payload_digest_mismatch"] += 1
        if has_kind_mismatch:
            stats["snapshot_kind_mismatch"] += 1
        if has_fp_mismatch or has_digest_mismatch:
            stats["fingerprint_or_digest_incompatible"] += 1
        broken_ref_flag = bool(data_broken or lineage_broken_count)
        if lineage_broken_count:
            stats["snapshot_reference_broken"] += 1
            stats["lineage_snapshot_reference_broken"] += 1
        existing_refs = bool(data_exists or any_lineage_exists)
        complete_verifiable = bool(
            data_exists
            and refs
            and not missing_roles
            and lineage_broken_count == 0
            and lineage_digest_bad == 0
            and lineage_fp_bad == 0
            and lineage_kind_bad == 0
            and not snapshot_after
        )
        manifest_ids = list(ctx.get("manifest_ids_by_prediction", {}).get(rid) or [])
        valid_manifests = [
            manifest_evals[str(mid)] for mid in manifest_ids
            if str(mid) in manifest_evals and manifest_evals[str(mid)]["complete"]
        ]
        manifest_valid = bool(valid_manifests)
        inputs_sufficient = bool(complete_verifiable and manifest_valid)
        replay_verifiable = False
        replay_reasons: List[str] = []
        if not complete_verifiable:
            replay_reasons.append("lineage_incomplete_or_unverified")
        elif not manifest_ids:
            replay_reasons.append("analysis_run_manifest_missing")
        elif not valid_manifests:
            for mid in manifest_ids:
                me = manifest_evals.get(str(mid))
                replay_reasons.extend((me or {}).get("reasons") or ["manifest_invalid"])
        else:
            row_fp_ok = any(m.get("model_fingerprint") == row_fp for m in valid_manifests)
            current_ok = any(m.get("model_fingerprint") == current_fp for m in valid_manifests)
            if not row_fp_ok:
                replay_reasons.append("manifest_row_fingerprint_mismatch")
            if not current_ok:
                replay_reasons.append("current_fingerprint_mismatch")
            replay_verifiable = bool(row_fp_ok and current_ok)
        if replay_verifiable:
            stats["replay_verifiable"] += 1
        else:
            stats["replay_not_verifiable"] += 1
            for reason in dict.fromkeys(replay_reasons or ["replay_not_verifiable"]):
                _bump(stats["replay_not_verifiable_reasons"], reason)
        if complete_verifiable:
            stats["complete_verifiable_lineage"] += 1
        stats["replay_not_executed"] += 1
        if existing_refs and not broken_ref_flag and not inputs_sufficient:
            stats["existing_reference_inputs_insufficient"] += 1
        if existing_refs and not inputs_sufficient:
            stats["inputs_insufficient_for_reconstruction"] += 1
        if broken_ref_flag:
            lineage_class = "nonexistent_snapshot_reference"
        elif complete_verifiable:
            lineage_class = "complete_verifiable"
        elif existing_refs:
            lineage_class = "existing_references_insufficient"
        elif data_missing and not refs:
            lineage_class = "no_snapshot_reference"
        else:
            lineage_class = "existing_references_insufficient"
        _bump(stats["lineage_class_counts"], lineage_class)
        if pop == "prospective" and not complete_verifiable:
            stats["evaluation_excluded_from_prospective"] += 1

    # ------------------------------------------------------------------
    # Observations (no prediction_lineage table by schema; only snapshot ref)
    # ------------------------------------------------------------------
    post_contract_observation_ids = ctx.get("post_contract_observations") or set()
    for row in observation_rows:
        rid = str(row.get("id"))
        poprec = classify_observation_row(row, ctx)
        pop = poprec["population"]
        stats = obs_stats[pop]
        stats["total"] += 1
        is_post_contract = rid in post_contract_observation_ids
        if is_post_contract:
            stats["post_contract_total"] += 1
        else:
            stats["pre_contract_total"] += 1
        _bump(stats["provenance_status_counts"], str(poprec.get("provenance_status") or "insufficient"))
        _bump(provenance_status_totals["observations"], str(poprec.get("provenance_status") or "insufficient"))
        if pop == "unclassified":
            for reason in poprec.get("reasons") or ["unclassified"]:
                _bump(stats["unclassified_reasons"], reason)
        row_fp = str(row.get("model_fingerprint") or "").strip()
        issued_dt = _parse_ts(row.get("issued_at"))
        data_raw = row.get("data_snapshot_id")
        data_missing = data_raw is None or str(data_raw).strip() == ""
        data_int = None
        data_invalid = False
        if not data_missing:
            data_int, data_invalid = _ref_int(data_raw)
        data_exists = (not data_missing) and (not data_invalid) and data_int in snapshots_meta
        data_broken = (not data_missing) and not data_exists
        if not data_missing and not data_invalid:
            referenced_ids.add(int(data_int))
        if data_missing:
            stats["snapshot_reference_missing"] += 1
        if data_broken:
            stats["snapshot_reference_broken"] += 1
            stats["data_snapshot_reference_broken"] += 1
            add_broken("observation", rid, data_raw, "data_snapshot_id", pop)
        snapshot_after = False
        if data_exists and issued_dt is not None:
            meta = snapshots_meta.get(data_int) or {}
            if meta.get("created_dt") is not None and meta["created_dt"] > issued_dt:
                snapshot_after = True
                stats["snapshot_after_issue"] += 1
        payload_fp = None
        try:
            obs_payload = json.loads(row.get("payload_json") or "{}")
            if isinstance(obs_payload, dict) and obs_payload.get("model_fingerprint"):
                payload_fp = str(obs_payload.get("model_fingerprint"))
        except (TypeError, ValueError):
            obs_payload = {}
        obs_payload = obs_payload if isinstance(obs_payload, dict) else {}
        fp_mismatch = bool(
            (not row_fp)
            or (payload_fp is not None and payload_fp != row_fp)
        )
        relation = observation_lineage_rows.get(rid)
        complete_verifiable = False
        relation_broken = False
        relation_mismatch = False
        relation_manifest_inputs_missing = False
        replay_verifiable = False
        replay_reasons: List[str] = []
        if relation is None:
            stats["observation_lineage_missing"] += 1
            if is_post_contract:
                stats["post_contract_incomplete"] += 1
            else:
                stats["pre_contract_reconstruction_limited"] += 1
            replay_reasons.append("observation_lineage_not_captured")
        else:
            rel_digest_ok = str(relation.get("observation_sha256") or "") == observation_sha256(row, obs_payload)
            if not rel_digest_ok:
                stats["observation_lineage_metadata_mismatch"] += 1
                relation_mismatch = True
            manifest_sid_raw = relation.get("manifest_snapshot_id")
            picks_sid_raw = relation.get("picks_snapshot_id")
            manifest_sid, manifest_invalid = _ref_int(manifest_sid_raw)
            picks_sid, picks_invalid = _ref_int(picks_sid_raw)
            manifest_meta = snapshots_meta.get(manifest_sid) if manifest_sid is not None and not manifest_invalid else None
            picks_meta = snapshots_meta.get(picks_sid) if picks_sid is not None and not picks_invalid else None
            manifest_present = bool(manifest_meta and manifest_meta.get("kind") == "analysis_run_manifest")
            picks_required = picks_sid_raw not in (None, "")
            picks_present = bool(picks_meta and picks_meta.get("kind") == "picks")
            if not manifest_present:
                relation_broken = True
                stats["observation_lineage_broken_reference"] += 1
                stats["snapshot_reference_broken"] += 1
                stats["lineage_snapshot_reference_broken"] += 1
                add_broken("observation", rid, manifest_sid_raw, "observation_lineage_manifest", pop)
            if picks_required and not picks_present:
                relation_broken = True
                stats["observation_lineage_broken_reference"] += 1
                stats["snapshot_reference_broken"] += 1
                stats["lineage_snapshot_reference_broken"] += 1
                add_broken("observation", rid, picks_sid_raw, "observation_lineage_picks", pop)
            exec_id = str(relation.get("execution_id") or "")
            refs_ok = True
            if manifest_present and (exec_id, int(manifest_sid), int(manifest_sid)) not in observation_lineage_refs:
                refs_ok = False
            if picks_present and (exec_id, int(manifest_sid), int(picks_sid)) not in observation_lineage_refs:
                refs_ok = False
            if data_exists and (exec_id, int(manifest_sid), int(data_int)) not in observation_lineage_refs:
                refs_ok = False
            rel_data_raw = relation.get("data_snapshot_id")
            if rel_data_raw not in (None, ""):
                rel_data_int, rel_data_invalid = _ref_int(rel_data_raw)
                if rel_data_invalid or (data_exists and rel_data_int != data_int):
                    stats["observation_lineage_metadata_mismatch"] += 1
                    relation_mismatch = True
            if not refs_ok:
                relation_broken = True
                stats["observation_lineage_broken_reference"] += 1
                stats["snapshot_reference_broken"] += 1
                stats["lineage_snapshot_reference_broken"] += 1
                add_broken("observation", rid, f"{manifest_sid}:{picks_sid}", "observation_lineage_snapshot_refs", pop)
            manifest_eval = manifest_evals.get(str(manifest_sid)) if manifest_sid is not None else None
            manifest_complete = bool(manifest_eval and manifest_eval.get("complete"))
            if manifest_present and not manifest_complete:
                relation_manifest_inputs_missing = True
                stats["observation_lineage_manifest_inputs_incomplete"] += 1
            if manifest_present and manifest_eval and not fp_mismatch:
                if manifest_eval.get("model_fingerprint") != row_fp:
                    fp_mismatch = True
                    stats["fingerprint_mismatch"] += 1
                    stats["fingerprint_or_digest_incompatible"] += 1
            policy = str(relation.get("policy") or "")
            obs_in_manifest = True
            if manifest_complete:
                if manifest_eval.get("observation_ids"):
                    obs_in_manifest = rid in (manifest_eval.get("observation_ids_set") or set())
                elif policy != OBSERVATION_BACKFILL_POLICY:
                    obs_in_manifest = False
                if not obs_in_manifest:
                    stats["observation_lineage_metadata_mismatch"] += 1
                    relation_mismatch = True
            inputs_sufficient = bool(
                rel_digest_ok and manifest_present and manifest_complete
                and (not picks_required or picks_present)
                and refs_ok and not data_broken and not snapshot_after and not fp_mismatch
                and obs_in_manifest and data_exists
            )
            complete_verifiable = bool(
                inputs_sufficient and not relation_broken and not relation_mismatch
            )
            if complete_verifiable:
                if is_post_contract:
                    stats["post_contract_complete"] += 1
                else:
                    stats["pre_contract_backfill_complete"] += 1
                if manifest_eval:
                    row_fp_ok = manifest_eval.get("model_fingerprint") == row_fp
                    current_ok = manifest_eval.get("model_fingerprint") == current_fp
                    if row_fp_ok and current_ok:
                        replay_verifiable = True
                    else:
                        if not row_fp_ok:
                            replay_reasons.append("manifest_row_fingerprint_mismatch")
                        if not current_ok:
                            replay_reasons.append("current_fingerprint_mismatch")
                else:
                    replay_reasons.append("analysis_run_manifest_missing")
            else:
                if relation_broken or relation_mismatch:
                    if is_post_contract:
                        stats["post_contract_incomplete"] += 1
                elif is_post_contract:
                    stats["post_contract_incomplete"] += 1
                else:
                    stats["pre_contract_reconstruction_limited"] += 1
                if manifest_present and not manifest_complete:
                    replay_reasons.append("analysis_run_manifest_incomplete_or_missing")
                else:
                    replay_reasons.append("observation_lineage_incomplete_or_unverified")
        if fp_mismatch and relation is None:
            stats["fingerprint_mismatch"] += 1
            stats["fingerprint_or_digest_incompatible"] += 1
        if complete_verifiable:
            stats["complete_verifiable_lineage"] += 1
        else:
            if data_exists and not data_broken and not snapshot_after:
                stats["existing_reference_inputs_insufficient"] += 1
            if data_exists and not data_broken:
                stats["inputs_insufficient_for_reconstruction"] += 1
            manifest_missing_roles = []
            if relation is not None and manifest_sid is not None:
                manifest_missing_roles = (manifest_evals.get(str(manifest_sid)) or {}).get("missing_roles") or []
            missing_roles = manifest_missing_roles or list(REQUIRED_LINEAGE_ROLES)
            stats["lineage_roles_missing"] += 1
            for role in missing_roles:
                stats["missing_role_counts"][role] += 1
        stats["replay_not_executed"] += 1
        if replay_verifiable:
            stats["replay_verifiable"] += 1
        else:
            stats["replay_not_verifiable"] += 1
            for reason in dict.fromkeys(replay_reasons or ["observation_lineage_not_captured"]):
                _bump(stats["replay_not_verifiable_reasons"], reason)
        broken_ref_flag = bool(data_broken or relation_broken)
        if broken_ref_flag:
            lineage_class = "nonexistent_snapshot_reference"
        elif complete_verifiable:
            lineage_class = "complete_verifiable"
        elif data_exists:
            lineage_class = "existing_references_insufficient"
        elif data_missing:
            lineage_class = "no_snapshot_reference"
        else:
            lineage_class = "existing_references_insufficient"
        _bump(stats["lineage_class_counts"], lineage_class)
        if pop == "prospective" and not complete_verifiable:
            stats["evaluation_excluded_from_prospective"] += 1

    # ------------------------------------------------------------------
    # Modern experiment denominator plus legacy trial archive verification
    # ------------------------------------------------------------------
    seed_binding_errors = []
    modern_missing_seed = 0
    modern_fp_mismatch = 0
    modern_total = 0
    for row in modern_experiments:
        src = row.get("_source_table") or "trial_run"
        exp_id = row.get("experiment_id")
        data_ref = row.get("data_snapshot_id")
        rebase_ref = row.get("rebaseline_snapshot_id") if src == "trial_history" else None
        if src == "trial_run":
            modern_total += 1
            if data_ref in (None, ""):
                modern_missing_seed += 1
            else:
                sid, invalid = _ref_int(data_ref)
                if sid is None or invalid or sid not in snapshots_meta:
                    add_broken("trial_run", exp_id, data_ref, "data_snapshot_id", "modern_experiment")
                else:
                    referenced_ids.add(int(sid))
                    if snapshots_meta[int(sid)].get("kind") != "experiment_seed":
                        seed_binding_errors.append({
                            "kind": "trial_run", "id": exp_id, "reference": int(sid),
                            "expected_kind": "experiment_seed",
                            "actual_kind": snapshots_meta[int(sid)].get("kind"),
                        })
        else:
            modern_total += 1
            if data_ref in (None, "") or rebase_ref in (None, ""):
                modern_missing_seed += 1
            for key, ref, expected in (
                ("data_snapshot_id", data_ref, "experiment_seed"),
                ("rebaseline_snapshot_id", rebase_ref, "rebaseline_seed"),
            ):
                if ref in (None, ""):
                    continue
                sid, invalid = _ref_int(ref)
                if sid is None or invalid or sid not in snapshots_meta:
                    add_broken("trial_history", exp_id, ref, key, "modern_experiment")
                else:
                    referenced_ids.add(int(sid))
                    if snapshots_meta[int(sid)].get("kind") != expected:
                        seed_binding_errors.append({
                            "kind": "trial_history", "id": exp_id, "reference": int(sid),
                            "expected_kind": expected,
                            "actual_kind": snapshots_meta[int(sid)].get("kind"),
                        })
        fp = str(row.get("model_fingerprint") or row.get("fingerprint") or "").strip()
        if current_fp is not None and fp != str(current_fp):
            modern_fp_mismatch += 1

    # Current historical-copy limitation summary
    legacy_pred = pred_stats["legacy_imported"]
    legacy_obs = obs_stats["legacy_imported"]
    historical_import = {
        "label": "Historial importado",
        "population": "legacy_imported",
        "present": bool(legacy_pred["total"] or legacy_obs["total"]),
        "policy": PROVENANCE_POLICY,
        "evidence": provenance_evidence_for_api(ctx),
        "predictions": legacy_pred,
        "observations": legacy_obs,
        "excluded_from_new_experiment": True,
        "limitation": {
            "present": bool(legacy_pred["total"] or legacy_obs["total"]),
            "severity": "historical_limitation",
            "is_new_data_loss": False,
            "message": (
                "Historial importado con evidencia de linaje incompleta: se conserva como "
                "limitación histórica verificable, queda fuera de cualquier experimento "
                "prospectivo nuevo y no se le asignan snapshots retroactivos."
            ),
            "counts": {
                "predictions_total": legacy_pred["total"],
                "predictions_without_snapshot_reference": legacy_pred["snapshot_reference_missing"],
                "predictions_with_lineage_complete_verifiable": legacy_pred["complete_verifiable_lineage"],
                "observations_total": legacy_obs["total"],
            },
        },
    }

    # ------------------------------------------------------------------
    # Snapshot retention/protection and real-failure accounting
    # ------------------------------------------------------------------
    snapshot_ids = set(snapshots_meta)
    kind_counts = Counter(meta.get("kind") for meta in snapshots_meta.values())
    parsed_created = {sid: meta.get("created_dt") for sid, meta in snapshots_meta.items()}
    latest_created = max((ts for ts in parsed_created.values() if ts is not None), default=None)
    oldest_created = min((ts for ts in parsed_created.values() if ts is not None), default=None)
    latest_age_hours = _age_from(latest_created, now)
    latest_age_hours = latest_age_hours / 3600.0 if latest_age_hours is not None else None
    fresh = bool(snapshots_meta) and latest_created is not None and latest_created >= cutoff
    immutable_ids = {
        sid for sid, meta in snapshots_meta.items()
        if meta.get("kind") in _IMMUTABLE_SNAPSHOT_KINDS
    }
    protected_ids = referenced_ids | immutable_ids
    old_ids = {
        sid for sid, ts in parsed_created.items()
        if ts is not None and ts < cutoff
    }
    old_protected_ids = sorted(old_ids & protected_ids)
    old_unprotected_ids = sorted(old_ids - protected_ids)
    protected_referenced_count = len(referenced_ids & snapshot_ids)
    seed_counts = {
        kind: kind_counts.get(kind, 0)
        for kind in sorted(_IMMUTABLE_SNAPSHOT_KINDS)
    }
    delete_guard_present = "snapshots_protected_no_delete" in trigger_names
    update_guard_present = "snapshots_seed_no_update" in trigger_names

    def combined_stats(population: str, key: str) -> int:
        return int(pred_stats[population].get(key, 0)) + int(obs_stats[population].get(key, 0))

    legacy_missing_predictions = pred_stats["legacy_imported"]["snapshot_reference_missing"]
    legacy_missing_observations = obs_stats["legacy_imported"]["snapshot_reference_missing"]
    nonlegacy_missing_predictions = sum(
        pred_stats[p]["snapshot_reference_missing"] for p in POPULATIONS if p != "legacy_imported"
    )
    nonlegacy_missing_observations = sum(
        obs_stats[p]["snapshot_reference_missing"] for p in POPULATIONS if p != "legacy_imported"
    )
    diagnostic_incomplete_predictions = sum(
        pred_stats["diagnostic"]["total"] - pred_stats["diagnostic"]["complete_verifiable_lineage"]
        for _ in [0]
    )
    prospective_incomplete = sum(
        pred_stats["prospective"]["evaluation_excluded_from_prospective"]
        + obs_stats["prospective"]["evaluation_excluded_from_prospective"]
        for _ in [0]
    )
    unclassified_predictions = pred_stats["unclassified"]["total"]
    unclassified_observations = obs_stats["unclassified"]["total"]
    pre_contract_obs_total = sum(obs_stats[p]["pre_contract_total"] for p in POPULATIONS)
    post_contract_obs_total = sum(obs_stats[p]["post_contract_total"] for p in POPULATIONS)
    pre_contract_backfill_complete = sum(obs_stats[p]["pre_contract_backfill_complete"] for p in POPULATIONS)
    pre_contract_reconstruction_limited = sum(
        obs_stats[p]["pre_contract_reconstruction_limited"] for p in POPULATIONS
    )
    post_contract_obs_complete = sum(obs_stats[p]["post_contract_complete"] for p in POPULATIONS)
    post_contract_obs_incomplete = sum(obs_stats[p]["post_contract_incomplete"] for p in POPULATIONS)
    obs_lineage_metadata_mismatch = sum(
        obs_stats[p]["observation_lineage_metadata_mismatch"] for p in POPULATIONS
    )
    obs_lineage_manifest_inputs_incomplete = sum(
        obs_stats[p]["observation_lineage_manifest_inputs_incomplete"] for p in POPULATIONS
    )
    nonlegacy_pre_contract_limited = sum(
        obs_stats[p]["pre_contract_reconstruction_limited"] for p in POPULATIONS if p != "legacy_imported"
    )
    diagnostic_limited_obs = nonlegacy_pre_contract_limited

    real_error_flags = {
        "broken_snapshot_references": len(broken_references),
        "modern_experiments_missing_seed": modern_missing_seed,
        "modern_experiments_fingerprint_mismatch": modern_fp_mismatch,
        "seed_binding_errors": len(seed_binding_errors),
        "legacy_archive_errors": len(legacy_archive_issues),
        "nonlegacy_predictions_without_snapshot": nonlegacy_missing_predictions,
        "nonlegacy_observations_without_snapshot": nonlegacy_missing_observations,
        "diagnostic_incomplete_predictions": diagnostic_incomplete_predictions,
        "post_contract_observation_lineage_incomplete": post_contract_obs_incomplete,
        "observation_lineage_metadata_contradictions": obs_lineage_metadata_mismatch,
        "prospective_incomplete_rows": prospective_incomplete,
        "unclassified_predictions": unclassified_predictions,
        "unclassified_observations": unclassified_observations,
        "prune_guard_missing": int(not delete_guard_present or not update_guard_present),
    }
    real_error_count = sum(int(v) for v in real_error_flags.values())

    if real_error_count > 0:
        status = "error"
    elif not snapshots_meta:
        status = "missing"
    elif old_unprotected_ids:
        status = "stale"
    else:
        status = "ok"

    badges: List[Dict[str, Any]] = []
    if not snapshots_meta:
        badges.append(_badge(
            source, "snapshots_missing", "critical", "No hay snapshots persistidos",
            observed_at=now, details={"snapshot_count": 0},
        ))
    if broken_references:
        badges.append(_badge(
            source, "snapshots_broken_reference", "critical",
            f"{len(broken_references)} referencia(s) rota(s) a snapshots",
            observed_at=now,
            details={
                "broken_references": broken_references[:20],
                "count": len(broken_references),
                "by_population": {
                    pop: sum(1 for x in broken_references if x.get("population") == pop)
                    for pop in POPULATIONS
                },
            },
        ))
    if nonlegacy_missing_predictions:
        badges.append(_badge(
            source, "predictions_without_snapshot", "error",
            f"{nonlegacy_missing_predictions} prediccion(es) nuevas/no históricas sin snapshot",
            observed_at=now,
            details={
                "predictions_without_snapshot": nonlegacy_missing_predictions,
                "by_population": {
                    p: pred_stats[p]["snapshot_reference_missing"]
                    for p in POPULATIONS if p != "legacy_imported" and pred_stats[p]["snapshot_reference_missing"]
                },
                "legacy_historical_predictions_without_snapshot": legacy_missing_predictions,
            },
        ))
    if nonlegacy_missing_observations:
        badges.append(_badge(
            source, "observations_without_snapshot", "error",
            f"{nonlegacy_missing_observations} observacion(es) nuevas/no históricas sin snapshot",
            observed_at=now,
            details={
                "observations_without_snapshot": nonlegacy_missing_observations,
                "by_population": {
                    p: obs_stats[p]["snapshot_reference_missing"]
                    for p in POPULATIONS if p != "legacy_imported" and obs_stats[p]["snapshot_reference_missing"]
                },
            },
        ))
    if diagnostic_incomplete_predictions:
        badges.append(_badge(
            source, "diagnostic_lineage_incomplete", "error",
            f"{diagnostic_incomplete_predictions} prediccion(es) diagnóstica(s) con linaje incompleto",
            observed_at=now,
            details={
                "count": diagnostic_incomplete_predictions,
                "population": "diagnostic",
                "stats": pred_stats["diagnostic"],
            },
        ))
    if prospective_incomplete:
        badges.append(_badge(
            source, "prospective_lineage_incomplete", "critical",
            f"{prospective_incomplete} fila(s) prospectiva(s) con linaje incompleto; excluidas de evaluación",
            observed_at=now,
            details={
                "count": prospective_incomplete,
                "excluded_from_evaluation": prospective_incomplete,
                "predictions": pred_stats["prospective"],
                "observations": obs_stats["prospective"],
            },
        ))
    if unclassified_predictions or unclassified_observations:
        badges.append(_badge(
            source, "unclassified_provenance", "critical",
            f"{unclassified_predictions + unclassified_observations} fila(s) con procedencia no clasificada o contradictoria",
            observed_at=now,
            details={
                "predictions": unclassified_predictions,
                "observations": unclassified_observations,
                "prediction_reasons": pred_stats["unclassified"]["unclassified_reasons"],
                "observation_reasons": obs_stats["unclassified"]["unclassified_reasons"],
            },
        ))
    if legacy_trial is not None and not legacy_trial.get("valid"):
        badges.append(_badge(
            source, "legacy_trial_archive_invalid", "critical",
            "Trial histórico con archivo inválido o incompleto",
            observed_at=now,
            details={"issues": legacy_archive_issues, "legacy_trial": legacy_trial},
        ))
    if modern_missing_seed:
        badges.append(_badge(
            source, "experiments_without_snapshot", "critical",
            f"{modern_missing_seed} experimento(s) moderno(s) sin snapshot semilla",
            observed_at=now,
            details={
                "experiments_without_snapshot": modern_missing_seed,
                "modern_experiments_total": modern_total,
                "scope": "modern_experiments_only",
            },
        ))
    if modern_fp_mismatch:
        badges.append(_badge(
            source, "modern_experiment_fingerprint_mismatch", "critical",
            f"{modern_fp_mismatch} experimento(s) moderno(s) con fingerprint incompatible",
            observed_at=now,
            details={"count": modern_fp_mismatch, "modern_experiments_total": modern_total},
        ))
    if seed_binding_errors:
        badges.append(_badge(
            source, "snapshots_seed_binding_error", "critical",
            "Snapshot semilla no corresponde al tipo esperado",
            observed_at=now, details={"errors": seed_binding_errors[:20]},
        ))
    if not delete_guard_present or not update_guard_present:
        badges.append(_badge(
            source, "snapshots_prune_guard_missing", "critical",
            "Faltan triggers de proteccion de snapshots",
            observed_at=now,
            details={
                "delete_guard_present": delete_guard_present,
                "update_guard_present": update_guard_present,
            },
        ))
    if old_unprotected_ids:
        badges.append(_badge(
            source, "snapshots_too_old", "warning",
            f"{len(old_unprotected_ids)} snapshot(s) antiguo(s) sin proteccion",
            observed_at=now,
            details={"old_unprotected_ids": old_unprotected_ids[:20], "retention_days": retention_days},
        ))
    if old_protected_ids:
        badges.append(_badge(
            source, "snapshots_protected_retained", "info",
            f"{len(old_protected_ids)} snapshot(s) antiguo(s) protegido(s) por referencia/semilla",
            observed_at=now,
            details={"old_protected_ids": old_protected_ids[:20], "count": len(old_protected_ids)},
        ))
    if obs_lineage_metadata_mismatch:
        badges.append(_badge(
            source, "observation_lineage_metadata_mismatch", "critical",
            f"{obs_lineage_metadata_mismatch} relación(es) de linaje de observación contradicen la fila o el manifiesto",
            observed_at=now,
            details={
                "count": obs_lineage_metadata_mismatch,
                "policy": OBSERVATION_LINEAGE_POLICY,
                "by_population": {
                    p: obs_stats[p]["observation_lineage_metadata_mismatch"]
                    for p in POPULATIONS if obs_stats[p]["observation_lineage_metadata_mismatch"]
                },
            },
        ))
    if post_contract_obs_incomplete:
        badges.append(_badge(
            source, "diagnostic_observation_lineage_incomplete", "critical",
            f"{post_contract_obs_incomplete} observacion(es) emitidas después del contrato {OBSERVATION_LINEAGE_POLICY} tienen linaje de ejecución incompleto; se reportan como fallo nuevo y no se declaran reconstruibles",
            observed_at=now,
            details={
                "count": post_contract_obs_incomplete,
                "policy": OBSERVATION_LINEAGE_POLICY,
                "post_contract_total": post_contract_obs_total,
                "post_contract_complete": post_contract_obs_complete,
                "post_contract_incomplete": post_contract_obs_incomplete,
                "by_population": {
                    p: obs_stats[p]["post_contract_incomplete"]
                    for p in POPULATIONS if obs_stats[p]["post_contract_incomplete"]
                },
            },
        ))
    if diagnostic_limited_obs and pred_stats["diagnostic"]["total"] >= 0:
        # Limitación de contrato anterior: snapshot crudo existente pero sin
        # vínculo durable completo manifiesto->observación. No es un fallo
        # nuevo y no se declara reconstruible.
        badges.append(_badge(
            source, "diagnostic_observations_reconstruction_limited", "warning",
            (
                f"{diagnostic_limited_obs} observacion(es) anteriores al contrato "
                f"{OBSERVATION_LINEAGE_POLICY} conservan snapshot crudo pero sin manifiesto/inputs "
                "completos; permanecen como reconstrucción limitada (no se declaran reconstruibles). "
                f"Emitidas después del contrato: {post_contract_obs_total} "
                f"({post_contract_obs_complete} completas, {post_contract_obs_incomplete} incompletas)."
            ),
            observed_at=now,
            details={
                "count": diagnostic_limited_obs,
                "population": "diagnostic",
                "policy": OBSERVATION_LINEAGE_POLICY,
                "backfill_policy": OBSERVATION_BACKFILL_POLICY,
                "pre_contract_total": pre_contract_obs_total,
                "pre_contract_backfill_complete": pre_contract_backfill_complete,
                "pre_contract_reconstruction_limited": pre_contract_reconstruction_limited,
                "post_contract_total": post_contract_obs_total,
                "post_contract_complete": post_contract_obs_complete,
                "post_contract_incomplete": post_contract_obs_incomplete,
                "observation_lineage_manifest_inputs_incomplete": obs_lineage_manifest_inputs_incomplete,
                "stats": obs_stats["diagnostic"],
                "note": (
                    "El snapshot crudo por sí solo no se considera reconstrucción completa. "
                    "Las observaciones nuevas usan observation_lineage_v1 (manifiesto común + "
                    "relación inmutable por observación); las anteriores solo se enlazan si "
                    "el manifiesto y el snapshot picks reconstruyen exactamente el conjunto."
                ),
            },
        ))

    lineage = {
        "policy": LINEAGE_DIAGNOSTICS_POLICY,
        "provenance_policy": PROVENANCE_POLICY,
        "scope": "all_predictions_and_observations_by_population",
        "required_roles": list(REQUIRED_LINEAGE_ROLES),
        "reconstruction_rule": (
            "Una predicción es reconstruible solo con referencia primaria existente, "
            "los 8 roles de prediction_lineage existentes, kind/hashes/fingerprint "
            "compatibles, snapshots capturados antes de la emisión y manifiesto de "
            "ejecución completo; data_snapshot_id por sí solo no basta."
        ),
        "observation_rule": (
            "Una observación es reconstruible solo si observation_lineage la enlaza a un "
            "manifiesto de ejecución completo, snapshot picks existente, snapshot crudo "
            "existente, referencias de snapshot protegidas, digest de fila coincidente y "
            "fingerprint compatible. Las observaciones anteriores al contrato sin esa "
            "evidencia exacta permanecen como reconstrucción limitada; las emitidas después "
            "sin linaje completo son un fallo nuevo crítico."
        ),
        "observation_lineage": {
            "policy": OBSERVATION_LINEAGE_POLICY,
            "backfill_policy": OBSERVATION_BACKFILL_POLICY,
            "relationship": (
                "observation_lineage.observation_id -> analysis_run_manifest (inputs/config/reloj/fingerprint) "
                "+ picks snapshot (candidate_audit/input_rejections/tier_* con oferta y filas originales) "
                "+ analysis_run_snapshot_refs (protección de snapshots) + resultados confirmados posteriores."
            ),
            "totals": {
                "pre_contract_total": pre_contract_obs_total,
                "pre_contract_backfill_complete": pre_contract_backfill_complete,
                "pre_contract_reconstruction_limited": pre_contract_reconstruction_limited,
                "post_contract_total": post_contract_obs_total,
                "post_contract_complete": post_contract_obs_complete,
                "post_contract_incomplete": post_contract_obs_incomplete,
                "observation_lineage_manifest_inputs_incomplete": obs_lineage_manifest_inputs_incomplete,
                "observation_lineage_metadata_mismatch": obs_lineage_metadata_mismatch,
            },
            "by_population": {
                p: {
                    key: obs_stats[p][key] for key in (
                        "total", "pre_contract_total", "pre_contract_backfill_complete",
                        "pre_contract_reconstruction_limited", "post_contract_total",
                        "post_contract_complete", "post_contract_incomplete",
                        "complete_verifiable_lineage",
                    )
                } for p in POPULATIONS
            },
        },
        "provenance_evidence": provenance_evidence_for_api(ctx),
        "predictions": {
            "total": len(prediction_rows),
            "by_population": {pop: pred_stats[pop]["total"] for pop in POPULATIONS},
            "populations": pred_stats,
            "provenance_status_counts": provenance_status_totals["predictions"],
        },
        "observations": {
            "total": len(observation_rows),
            "by_population": {pop: obs_stats[pop]["total"] for pop in POPULATIONS},
            "populations": obs_stats,
            "provenance_status_counts": provenance_status_totals["observations"],
        },
        "replay": {
            "verifiable": sum(pred_stats[p]["replay_verifiable"] for p in POPULATIONS)
                          + sum(obs_stats[p]["replay_verifiable"] for p in POPULATIONS),
            "not_verifiable": sum(pred_stats[p]["replay_not_verifiable"] for p in POPULATIONS)
                              + sum(obs_stats[p]["replay_not_verifiable"] for p in POPULATIONS),
            "not_executed": len(prediction_rows) + len(observation_rows),
            "executed": 0,
            "definition": (
                "verifiable = manifiesto completo, inputs y hashes verificados, "
                "prediction_id listado y fingerprint compatible con fila y código actual. "
                "not_verifiable = falta manifiesto/inputs o hay incompatibilidad. "
                "not_executed = este reporte read-only no ejecuta replay; no implica fallo."
            ),
        },
        "historical_import": historical_import,
        "legacy_trial": legacy_trial,
        "modern_experiments": {
            "total": modern_total,
            "missing_seed": modern_missing_seed,
            "fingerprint_incompatible": modern_fp_mismatch,
            "seed_binding_errors": len(seed_binding_errors),
            "denominator": "modern experiments only (legacy archived row excluded)",
        },
        "real_failures": real_error_flags,
        "historical_limitations": {
            "predictions_without_snapshot_reference": legacy_missing_predictions,
            "observations_without_snapshot_reference": legacy_missing_observations,
            "predictions_total": legacy_pred["total"],
            "observations_total": legacy_obs["total"],
            "does_not_affect_overall_status": True,
        },
    }

    missing_reference_count = (
        len(broken_references) + nonlegacy_missing_predictions
        + nonlegacy_missing_observations + modern_missing_seed
    )
    reference_denominator = max(
        1, len(prediction_rows) + len(observation_rows) + len(modern_experiments),
    )
    missing_rate = 1.0 if not snapshots_meta else min(1.0, missing_reference_count / reference_denominator)
    error_rate = (
        min(1.0, real_error_count / max(1, len(snapshots_meta) + len(prediction_rows) + len(observation_rows)))
        if snapshots_meta else 0.0
    )

    details = {
        "snapshot_count": len(snapshots_meta),
        "kind_counts": dict(sorted(kind_counts.items())),
        "seed_snapshot_counts": seed_counts,
        "protected_referenced_count": protected_referenced_count,
        "protected_seed_count": len(immutable_ids),
        "would_prune_ids": old_unprotected_ids,
        "protected_in_prune_plan": sorted(set(old_unprotected_ids) & protected_ids),
        "old_protected_ids": old_protected_ids,
        "old_unprotected_ids": old_unprotected_ids,
        "delete_guard_present": delete_guard_present,
        "update_guard_present": update_guard_present,
        "broken_references": broken_references[:20],
        "predictions_without_snapshot": nonlegacy_missing_predictions,
        "observations_without_snapshot": nonlegacy_missing_observations,
        "experiments_without_snapshot": modern_missing_seed,
        "legacy_predictions_without_snapshot": legacy_missing_predictions,
        "legacy_observations_without_snapshot": legacy_missing_observations,
        "seed_binding_errors": seed_binding_errors[:20],
        "latest_snapshot_at": latest_created.isoformat() if latest_created else None,
        "oldest_snapshot_at": oldest_created.isoformat() if oldest_created else None,
        "latest_age_hours": round(latest_age_hours, 2) if latest_age_hours is not None else None,
        "retention_days": retention_days,
        "integrity_errors": real_error_count,
        "historical_import": historical_import,
        "lineage": lineage,
        "legacy_trial": legacy_trial,
        "modern_experiments": lineage["modern_experiments"],
        "real_failures": real_error_flags,
        "quality_scope": "global_real_failures_excluding_valid_historical_limitations",
    }
    result = _quality_result(
        source=source, status=status, observed_at=now, fresh=fresh,
        age_hours=latest_age_hours, max_age_hours=retention_days * 24.0,
        missing_rate=missing_rate, error_rate=error_rate,
        details=details, badges=badges,
        extra={
            "snapshot_count": len(snapshots_meta),
            "protected_referenced_count": protected_referenced_count,
            "protected_seed_count": len(immutable_ids),
            "delete_guard_present": delete_guard_present,
            "update_guard_present": update_guard_present,
            "predictions_without_snapshot": nonlegacy_missing_predictions,
            "observations_without_snapshot": nonlegacy_missing_observations,
            "experiments_without_snapshot": modern_missing_seed,
            "legacy_predictions_without_snapshot": legacy_missing_predictions,
            "legacy_observations_without_snapshot": legacy_missing_observations,
            "broken_reference_count": len(broken_references),
            "historical_import": historical_import,
            "lineage": lineage,
            "legacy_trial": legacy_trial,
            "modern_experiments": lineage["modern_experiments"],
            "real_failures": real_error_flags,
            "evaluation_scope": "global_real_failures_excluding_valid_historical_limitations",
        },
    )
    return result


_STATUS_SEVERITY = {
    "ok": 0,
    "degraded": 1,
    "stale": 2,
    "missing": 3,
    "conflict": 3,
    "error": 4,
}


def build_data_quality_report(
    db: Any,
    *,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Construye el reporte por fuente desde los snapshots persistidos."""
    now = now or _utc_now()
    colombia = db.get_latest_snapshot("colombia_raw")
    injuries = db.get_latest_snapshot("injuries")
    events = {}
    props: List[Any] = []
    if isinstance(colombia, Mapping):
        raw_data = colombia.get("data")
        if isinstance(raw_data, Mapping) and isinstance(raw_data.get("events"), Mapping):
            events = raw_data["events"]
        if isinstance(raw_data, Mapping) and isinstance(raw_data.get("props"), list):
            props = raw_data["props"]
    raw_record = None
    conn = db._connect()
    try:
        row = conn.execute(
            """SELECT id, captured_at, source, payload_sha256, payload_json
               FROM colombia_raw ORDER BY id DESC LIMIT 1"""
        ).fetchone()
        if row is not None:
            raw_record = dict(row)
    finally:
        conn.close()
    sources = {
        "colombia_raw": assess_colombia_raw_quality(colombia, raw_record=raw_record, now=now),
        "injuries": assess_injuries_quality(injuries, now=now, events=events, props=props),
        "availability": assess_availability_quality(injuries, events=events, props=props, now=now),
        "schedule": assess_schedule_quality(colombia, now=now),
        "snapshots": assess_snapshots_quality(db, now=now),
    }
    worst = max(sources.values(), key=lambda item: _STATUS_SEVERITY.get(item["status"], 0))
    overall_status = worst["status"]
    badges = [badge for item in sources.values() for badge in item.get("badges", [])]
    context = _db_context(db, now)
    snapshots_report = sources["snapshots"]
    historical_import = snapshots_report.get("historical_import") or (snapshots_report.get("details") or {}).get("historical_import") or {}
    lineage = snapshots_report.get("lineage") or (snapshots_report.get("details") or {}).get("lineage") or {}
    legacy_trial = snapshots_report.get("legacy_trial") or (snapshots_report.get("details") or {}).get("legacy_trial")
    overall_reasons = [name for name, item in sources.items() if item.get("status") != "ok"]
    report = {
        "generated_at": now.isoformat(),
        "observed_at": now.isoformat(),
        "scope": "global",
        "aggregate_scope": "global_real_failures_excluding_valid_historical_limitations",
        "quality_aggregate_policy": {
            "policy": QUALITY_AGGREGATE_POLICY,
            "severity_order": ["ok", "degraded", "stale", "missing", "conflict", "error"],
            "calculation": (
                "overall_status = worst source status in {colombia_raw, injuries, availability, schedule, snapshots}; "
                "snapshots.status=error only for real failures (broken references, non-legacy missing refs/roles, "
                "incomplete prospective lineage, modern experiment seed/fingerprint defects, invalid legacy archive, "
                "unclassified provenance or missing triggers). Verified legacy_imported historical limitations and a "
                "validly archived legacy trial are reported separately and do not raise the active error by themselves."
            ),
            "historical_import_excluded_from_active_banner": True,
            "scope": "global",
        },
        "experiment": context["experiment"],
        "model": context["model"],
        "experiment_id": context.get("experiment_id"),
        "model_version": context.get("model_version"),
        "model_fingerprint": context.get("model_fingerprint"),
        "overall_status": overall_status,
        "ok": overall_status == "ok",
        "overall_status_reasons": overall_reasons,
        "r7_policy": R7_POLICY,
        "historical_import": historical_import,
        "lineage": lineage,
        "legacy_trial": legacy_trial,
        "sources": sources,
        "badges": badges,
        "diagnostics": badges,
    }
    return _enrich_quality_context(report, context)


def build_diagnostic_report(
    db: Any,
    *,
    now: Optional[datetime] = None,
    experiment: Optional[Mapping[str, Any]] = None,
    n_bins: int = DEFAULT_ECE_BINS,
    limit: int = 100,
) -> Dict[str, Any]:
    now = now or _utc_now()
    report = build_observability_report(db, now=now, n_bins=n_bins, limit=limit)
    if experiment is not None:
        report["calibration"] = build_calibration_audit(
            db, now=now, experiment=experiment, n_bins=n_bins
        )
    return report
