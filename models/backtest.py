"""Backtest Walk-Forward y calibracion sin cuotas historicas (v4.0.0).

Evalua la calidad probabilistica real del motor v4.0 sobre los game logs
descargados de ``nba_api`` con cero fuga temporal:
para cada partido ``t`` (``t >= min_history``), construye la proyeccion usando
ESTRICTAMENTE los partidos ``0..t-1`` y mide:
- **Brier Score** (modelo vs baseline 0.50),
- **Log-Loss** (entropia cruzada),
- **MAE** de la proyeccion (error medio absoluto en unidades de la stat),
- **Curva de calibracion** en 5 bins de probabilidad predicha vs acierto real.

La elegibilidad de la cohorte (``max_players``) tambien es point-in-time: en
cada fecha solo se usan las filas con fecha estrictamente anterior para contar
partidos y calcular el promedio acumulado de minutos. Las fechas se separan de
forma cronologica en train/val/test; el conjunto final (test) es solo de
evaluacion y nunca se usa para seleccionar hiperparametros.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
import math
from typing import Any, Dict, List, Sequence, Tuple

import numpy as np

from models.distributions import over_under_probability
from models.quant_v4 import project_minutes_and_rate
from models.validation import HOLDOUT_SPLIT, SELECTION_SPLITS, require_selection_split

BACKTEST_MARKETS = (
    "player_points",
    "player_rebounds",
    "player_assists",
    "player_threes",
    "player_pra",
)

CALIBRATION_BINS: List[Tuple[str, float, float]] = [
    ("0–30%", 0.0, 0.30),
    ("30–45%", 0.30, 0.45),
    ("45–55%", 0.45, 0.55),
    ("55–70%", 0.55, 0.70),
    ("70–100%", 0.70, 1.01),
]


def _brier(preds: np.ndarray, ys: np.ndarray) -> float:
    return float(np.mean((preds - ys) ** 2)) if preds.size else 0.0


def _logloss(preds: np.ndarray, ys: np.ndarray) -> float:
    if not preds.size:
        return 0.0
    p = np.clip(preds, 1e-6, 1.0 - 1e-6)
    return float(-np.mean(ys * np.log(p) + (1.0 - ys) * np.log(1.0 - p)))


def _parse_game_date(value: Any) -> datetime | None:
    """Normaliza fechas/ISO timestamps a datetime UTC; invalido -> None."""
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        dt = datetime(value.year, value.month, value.day)
    else:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _date_key(value: datetime) -> str:
    if value.hour == 0 and value.minute == 0 and value.second == 0 and value.microsecond == 0:
        return value.date().isoformat()
    return value.isoformat()


def _strict_history(values: Sequence[Any], t: int) -> List[Any]:
    """Historia estrictamente anterior a ``t`` (nunca incluye la fila ``t``)."""
    if t < 0:
        raise ValueError("indice temporal negativo")
    return list(values[:t])


def _normalize_game_dates(entry: Dict[str, Any], n_rows: int) -> List[datetime]:
    """Valida ``game_dates`` estrictamente crecientes antes de trocear.

    Si el dataset historico no trae fechas (fixtures antiguos) se sintetizan
    fechas deterministas por indice para que la frontera train/val/test siga
    existiendo sin depender de filas futuras.
    """
    raw = entry.get("game_dates")
    if raw is not None and not isinstance(raw, (list, tuple)):
        raise ValueError("game_dates debe ser una lista de fechas ISO")
    if raw:
        parsed: List[datetime] = []
        for value in raw:
            dt = _parse_game_date(value)
            if dt is None:
                raise ValueError(f"game_dates invalida: {value!r}")
            parsed.append(dt)
        for idx in range(1, len(parsed)):
            if parsed[idx] <= parsed[idx - 1]:
                raise ValueError(
                    "game_dates debe ser estrictamente creciente por jugador "
                    f"(fila {idx}: {parsed[idx].isoformat()} <= {parsed[idx - 1].isoformat()})"
                )
        if len(parsed) < n_rows:
            raise ValueError("game_dates debe tener al menos tantas fechas como minutes_logs")
        return parsed[:n_rows]
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return [base + timedelta(days=idx) for idx in range(n_rows)]


def _metric_summary(preds: Sequence[float], ys: Sequence[float]) -> Dict[str, Any]:
    preds_arr = np.asarray(preds, dtype=float)
    ys_arr = np.asarray(ys, dtype=float)
    if not preds_arr.size:
        return {"n_predictions": 0, "brier_score": 0.0, "log_loss": 0.0}
    return {
        "n_predictions": int(preds_arr.size),
        "brier_score": round(_brier(preds_arr, ys_arr), 4),
        "log_loss": round(_logloss(preds_arr, ys_arr), 4),
    }


def _chronological_split(dates: Sequence[datetime]) -> Dict[datetime, str]:
    """Separa por fechas unicas ordenadas: train / val / test (60/20/20)."""
    ordered = sorted(set(dates))
    n = len(ordered)
    if n == 0:
        return {}
    if n == 1:
        return {ordered[0]: "train"}
    if n == 2:
        return {ordered[0]: "train", ordered[1]: "test"}
    n_train = max(1, min(n - 2, int(n * 0.6)))
    n_val = max(1, min(n - n_train - 1, int(n * 0.2)))
    mapping: Dict[datetime, str] = {}
    for idx, value in enumerate(ordered):
        if idx < n_train:
            label = "train"
        elif idx < n_train + n_val:
            label = "val"
        else:
            label = "test"
        mapping[value] = label
    return mapping


def _empty_result() -> Dict[str, Any]:
    return {
        "n_predictions": 0,
        "players_evaluated": 0,
        "brier_score": 0.0,
        "baseline_brier": 0.25,
        "brier_skill_pct": 0.0,
        "log_loss": 0.0,
        "baseline_log_loss": round(math.log(2.0), 4),
        "by_market": {},
        "calibration_bins": [],
        "by_date": {},
        "cohort_by_date": {},
        "date_split": {
            "method": "chronological_date_split",
            "ratios": {"train": 0.6, "val": 0.2, "test": 0.2},
            "test_used_for_hyperparameter_selection": False,
            "train": {"start_date": None, "end_date": None, "n_dates": 0, "n_predictions": 0},
            "val": {"start_date": None, "end_date": None, "n_dates": 0, "n_predictions": 0},
            "test": {"start_date": None, "end_date": None, "n_dates": 0, "n_predictions": 0},
        },
        "by_split": {"train": {}, "val": {}, "test": {}},
        "baseline_policy": {
            "name": "expanding_point_in_time_climatology",
            "description": (
                "For each evaluated game date, the reference probability is the "
                "expanding mean of outcomes from strictly earlier evaluation dates; "
                "0.5 is used when no earlier outcome exists. Neither the current "
                "date nor future/test outcomes enter the reference."
            ),
            "fallback_probability": 0.5,
            "uses_only_strictly_prior_dates": True,
            "test_used_for_reference_or_selection": False,
        },
    }


def run_walk_forward_backtest(
    player_stats: Dict[str, Dict[str, Any]],
    *,
    markets: Sequence[str] = BACKTEST_MARKETS,
    min_history: int = 6,
    max_players: int = 120,
) -> Dict[str, Any]:
    """Ejecuta validacion walk-forward point-in-time sobre game logs cacheados."""
    if not player_stats:
        return _empty_result()

    records: List[Dict[str, Any]] = []
    for key, entry in player_stats.items():
        if not isinstance(entry, dict):
            continue
        mins_raw = entry.get("minutes_logs") or []
        try:
            mins = [float(x) for x in mins_raw]
        except (TypeError, ValueError):
            continue
        dates = _normalize_game_dates(entry, len(mins))
        logs_map = entry.get("game_logs") or {}
        values_by_market: Dict[str, List[float]] = {}
        for market in markets:
            raw_vals = logs_map.get(market) or []
            try:
                values_by_market[market] = [float(x) for x in raw_vals]
            except (TypeError, ValueError):
                values_by_market[market] = []
        vol_full = entry.get("volume_logs") or {}
        try:
            fg3a = [float(x) for x in (vol_full.get("fg3a") or [])]
        except (TypeError, ValueError):
            fg3a = []
        records.append(
            {
                "key": str(key),
                "mins": mins,
                "dates": dates,
                "values": values_by_market,
                "fg3a": fg3a,
            }
        )

    if not records:
        return _empty_result()

    # Cohorte point-in-time: para predecir la fecha t solo se usan filas < t.
    # rolling len(minutes_logs) = partidos disponibles antes de t y
    # min_season acumulado = promedio de minutos de esos partidos.
    candidates_by_date: Dict[datetime, List[Tuple[int, float, str]]] = defaultdict(list)
    for rec in records:
        mins = rec["mins"]
        dates = rec["dates"]
        for t in range(min_history, len(mins)):
            # Exclusion estricta de la fecha t: solo filas < t.
            past_mins = _strict_history(mins, t)
            if len(past_mins) < min_history:
                continue
            cumulative_min_season = float(np.mean(past_mins)) if past_mins else 0.0
            candidates_by_date[dates[t]].append(
                (len(past_mins), cumulative_min_season, rec["key"])
            )

    max_cohort = max(0, int(max_players))
    selected_by_date: Dict[datetime, set[str]] = {}
    cohort_by_date: Dict[str, List[str]] = {}
    for game_date in sorted(candidates_by_date):
        items = candidates_by_date[game_date]
        items.sort(key=lambda item: (-item[0], -item[1], item[2]))
        chosen = items[:max_cohort]
        selected_by_date[game_date] = {item[2] for item in chosen}
        cohort_by_date[_date_key(game_date)] = sorted(item[2] for item in chosen)

    all_preds: List[float] = []
    all_ys: List[float] = []
    pred_dates: List[datetime] = []
    evaluated_players: set[str] = set()
    market_buckets: Dict[str, Dict[str, List[float]]] = {
        m: {"preds": [], "ys": [], "abs_err": []} for m in markets
    }

    for rec in sorted(records, key=lambda item: item["key"]):
        mins_full = rec["mins"]
        logs_map = rec["values"]
        fg3a_full = rec["fg3a"]
        dates = rec["dates"]

        for stat_key in markets:
            vals_full = logs_map.get(stat_key) or []
            n_games = min(len(vals_full), len(mins_full))
            if n_games <= min_history:
                continue

            for t in range(min_history, n_games):
                game_date = dates[t]
                if rec["key"] not in selected_by_date.get(game_date, set()):
                    continue
                past_vals = _strict_history(vals_full, t)
                past_mins = _strict_history(mins_full, t)
                actual = float(vals_full[t])
                past_mean = float(np.mean(past_vals))
                if past_mean <= 0.2:
                    continue

                # Linea sintetica centrada en la mediana/media historica (.5 para evitar push)
                ref_center = 0.5 * past_mean + 0.5 * float(np.median(past_vals))
                line = math.floor(ref_center) + 0.5

                # Construir snapshot estrictamente pasado (cero fuga futura)
                past_entry: Dict[str, Any] = {
                    "gp": t,
                    "min_season": float(np.mean(past_mins)),
                    "season": {stat_key: past_mean},
                    "game_logs": {stat_key: past_vals},
                    "minutes_logs": past_mins,
                }
                if stat_key == "player_threes" and len(fg3a_full) >= t:
                    past_3pa = [float(x) for x in _strict_history(fg3a_full, t)]
                    tot_3pa = sum(past_3pa)
                    tot_3pm = sum(past_vals)
                    tot_min = sum(past_mins)
                    past_entry["volume_logs"] = {"fg3a": past_3pa}
                    past_entry["shooting"] = {
                        "fg3a_total": tot_3pa,
                        "fg3m_total": tot_3pm,
                        "fg3a_per_min": tot_3pa / max(1.0, tot_min),
                    }

                dec = project_minutes_and_rate(past_entry, stat_key, past_mean)
                proj = dec["base_projection"]
                std = max(0.5, float(np.std(past_vals, ddof=1)))
                dist = over_under_probability(
                    stat_key,
                    proj,
                    std,
                    line,
                    samples=past_vals,
                    extra=dec.get("dist_extra"),
                )
                p_over = float(dist["p_over"])
                y = 1.0 if actual > line else 0.0

                all_preds.append(p_over)
                all_ys.append(y)
                pred_dates.append(game_date)
                evaluated_players.add(rec["key"])
                market_buckets[stat_key]["preds"].append(p_over)
                market_buckets[stat_key]["ys"].append(y)
                market_buckets[stat_key]["abs_err"].append(abs(actual - proj))

    preds_arr = np.asarray(all_preds, dtype=float)
    ys_arr = np.asarray(all_ys, dtype=float)
    brier = _brier(preds_arr, ys_arr)
    logloss = _logloss(preds_arr, ys_arr)
    # Reference climatology is strictly point-in-time and expanding: for each
    # evaluated date t it uses only outcomes from dates < t. It never uses the
    # current date, future dates or the holdout test block, and falls back to
    # 0.5 only when no earlier outcome is available (first date).
    ys_by_date: Dict[datetime, List[float]] = defaultdict(list)
    for y_value, game_date in zip(all_ys, pred_dates):
        ys_by_date[game_date].append(float(y_value))
    baseline_by_date: Dict[datetime, float] = {}
    running_wins = 0.0
    running_count = 0
    for game_date in sorted(ys_by_date):
        baseline_by_date[game_date] = (
            running_wins / running_count if running_count else 0.5
        )
        running_wins += float(sum(ys_by_date[game_date]))
        running_count += len(ys_by_date[game_date])
    baseline_preds = np.asarray(
        [baseline_by_date[d] for d in pred_dates], dtype=float
    )
    base_brier = (
        _brier(baseline_preds, ys_arr) if ys_arr.size else 0.25
    )
    base_ll = (
        _logloss(baseline_preds, ys_arr) if ys_arr.size else math.log(2.0)
    )
    brier_skill = ((base_brier - brier) / max(1e-9, base_brier)) * 100.0 if ys_arr.size else 0.0

    by_market: Dict[str, Any] = {}
    for m, bucket in market_buckets.items():
        mp = np.asarray(bucket["preds"], dtype=float)
        my = np.asarray(bucket["ys"], dtype=float)
        if not mp.size:
            continue
        by_market[m] = {
            "n": int(mp.size),
            "brier": round(_brier(mp, my), 4),
            "log_loss": round(_logloss(mp, my), 4),
            "mae": round(float(np.mean(bucket["abs_err"])), 2),
            "pred_mean_pct": round(float(np.mean(mp)) * 100.0, 1),
            "actual_hit_pct": round(float(np.mean(my)) * 100.0, 1),
        }

    cal_bins: List[Dict[str, Any]] = []
    for label, lo, hi in CALIBRATION_BINS:
        mask = (preds_arr >= lo) & (preds_arr < hi) if preds_arr.size else np.asarray([], dtype=bool)
        cnt = int(np.sum(mask)) if preds_arr.size else 0
        if cnt > 0:
            pred_avg = float(np.mean(preds_arr[mask])) * 100.0
            act_avg = float(np.mean(ys_arr[mask])) * 100.0
            cal_bins.append(
                {
                    "bin": label,
                    "n": cnt,
                    "pred_pct": round(pred_avg, 1),
                    "actual_pct": round(act_avg, 1),
                    "gap_pp": round(act_avg - pred_avg, 1),
                }
            )
        else:
            cal_bins.append({"bin": label, "n": 0, "pred_pct": 0.0, "actual_pct": 0.0, "gap_pp": 0.0})

    # Metricas desglosadas por fecha: permiten auditar invarianza temporal sin
    # exponer cada pronostico individual en la respuesta de la API.
    date_buckets: Dict[datetime, Dict[str, List[float]]] = defaultdict(
        lambda: {"preds": [], "ys": []}
    )
    for p_over, y, game_date in zip(all_preds, all_ys, pred_dates):
        date_buckets[game_date]["preds"].append(p_over)
        date_buckets[game_date]["ys"].append(y)
    by_date: Dict[str, Any] = {}
    for game_date in sorted(date_buckets):
        summary = _metric_summary(
            date_buckets[game_date]["preds"], date_buckets[game_date]["ys"]
        )
        summary["baseline_probability"] = baseline_by_date[game_date]
        date_ys = np.asarray(date_buckets[game_date]["ys"], dtype=float)
        summary["baseline_brier"] = round(
            _brier(np.full_like(date_ys, baseline_by_date[game_date]), date_ys), 4
        )
        summary["baseline_log_loss"] = round(
            _logloss(np.full_like(date_ys, baseline_by_date[game_date]), date_ys), 4
        )
        by_date[_date_key(game_date)] = summary

    # Separacion cronologica explicita train/val/test. No hay seleccion de
    # hiperparametros dentro de esta funcion; el bloque test es holdout puro.
    ordered_dates = sorted(set(pred_dates))
    split_map = _chronological_split(ordered_dates)
    split_info: Dict[str, Dict[str, Any]] = {}
    for split_name in ("train", "val", "test"):
        split_dates = [d for d in ordered_dates if split_map.get(d) == split_name]
        split_dates_set = set(split_dates)
        s_preds = [p for p, d in zip(all_preds, pred_dates) if d in split_dates_set]
        s_ys = [y for y, d in zip(all_ys, pred_dates) if d in split_dates_set]
        s_base = [
            baseline_by_date[d] for d in pred_dates if d in split_dates_set
        ]
        metrics = _metric_summary(s_preds, s_ys)
        if s_ys:
            s_base_arr = np.asarray(s_base, dtype=float)
            s_ys_arr = np.asarray(s_ys, dtype=float)
            s_base_brier = _brier(s_base_arr, s_ys_arr)
            s_base_ll = _logloss(s_base_arr, s_ys_arr)
            s_brier = _brier(np.asarray(s_preds, dtype=float), s_ys_arr)
        else:
            s_base_brier = s_base_ll = None
            s_brier = None
        split_info[split_name] = {
            "start_date": _date_key(split_dates[0]) if split_dates else None,
            "end_date": _date_key(split_dates[-1]) if split_dates else None,
            "n_dates": len(split_dates),
            **metrics,
            "baseline_brier": round(s_base_brier, 4) if s_base_brier is not None else None,
            "baseline_log_loss": round(s_base_ll, 4) if s_base_ll is not None else None,
            "brier_skill_pct": (
                round(((s_base_brier - s_brier) / max(1e-9, s_base_brier)) * 100.0, 2)
                if s_base_brier is not None and s_brier is not None else None
            ),
        }
    date_split = {
        "method": "chronological_date_split",
        "ratios": {"train": 0.6, "val": 0.2, "test": 0.2},
        "selection_splits": list(SELECTION_SPLITS),
        "holdout_split": HOLDOUT_SPLIT,
        "test_used_for_hyperparameter_selection": False,
        **split_info,
    }

    return {
        "n_predictions": int(preds_arr.size),
        "players_evaluated": len(evaluated_players),
        "brier_score": round(brier, 4),
        "baseline_brier": round(base_brier, 4),
        "brier_skill_pct": round(brier_skill, 2),
        "log_loss": round(logloss, 4),
        "baseline_log_loss": round(base_ll, 4),
        "by_market": by_market,
        "calibration_bins": cal_bins,
        "by_date": by_date,
        "cohort_by_date": cohort_by_date,
        "date_split": date_split,
        "by_split": split_info,
        "baseline_policy": {
            "name": "expanding_point_in_time_climatology",
            "description": (
                "For each evaluated game date, the reference probability is the "
                "expanding mean of outcomes from strictly earlier evaluation dates; "
                "0.5 is used when no earlier outcome exists. Neither the current "
                "date nor future/test outcomes enter the reference."
            ),
            "fallback_probability": 0.5,
            "uses_only_strictly_prior_dates": True,
            "test_used_for_reference_or_selection": False,
        },
    }
