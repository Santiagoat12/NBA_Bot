"""Backtest Walk-Forward y calibracion sin cuotas historicas (v4.0.0).

Evalua la calidad probabilistica real del motor v4.0 sobre los game logs
descargados de ``nba_api`` con cero fuga temporal:
para cada partido ``t`` (``t >= min_history``), construye la proyeccion usando
ESTRICTAMENTE los partidos ``0..t-1`` y mide:
- **Brier Score** (modelo vs baseline 0.50),
- **Log-Loss** (entropia cruzada),
- **MAE** de la proyeccion (error medio absoluto en unidades de la stat),
- **Curva de calibracion** en 5 bins de probabilidad predicha vs acierto real.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Sequence, Tuple

import numpy as np

from models.distributions import over_under_probability
from models.quant_v4 import project_minutes_and_rate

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


def run_walk_forward_backtest(
    player_stats: Dict[str, Dict[str, Any]],
    *,
    markets: Sequence[str] = BACKTEST_MARKETS,
    min_history: int = 6,
    max_players: int = 120,
) -> Dict[str, Any]:
    """Ejecuta validacion walk-forward sobre los game logs cacheados."""
    if not player_stats:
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
        }

    # Priorizar jugadores con mas minutos y mayor muestra de game logs
    eligible = [
        entry
        for entry in player_stats.values()
        if isinstance(entry, dict) and len(entry.get("minutes_logs") or []) > min_history
    ]
    eligible.sort(
        key=lambda e: (len(e.get("minutes_logs") or []), float(e.get("min_season") or 0.0)),
        reverse=True,
    )
    eligible = eligible[:max_players]

    all_preds: List[float] = []
    all_ys: List[float] = []
    market_buckets: Dict[str, Dict[str, List[float]]] = {
        m: {"preds": [], "ys": [], "abs_err": []} for m in markets
    }

    for entry in eligible:
        mins_full = entry.get("minutes_logs") or []
        logs_map = entry.get("game_logs") or {}
        vol_full = entry.get("volume_logs") or {}
        fg3a_full = vol_full.get("fg3a") or []

        for stat_key in markets:
            vals_full = logs_map.get(stat_key) or []
            n_games = min(len(vals_full), len(mins_full))
            if n_games <= min_history:
                continue

            for t in range(min_history, n_games):
                past_vals = [float(x) for x in vals_full[:t]]
                past_mins = [float(x) for x in mins_full[:t]]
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
                    past_3pa = [float(x) for x in fg3a_full[:t]]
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
                market_buckets[stat_key]["preds"].append(p_over)
                market_buckets[stat_key]["ys"].append(y)
                market_buckets[stat_key]["abs_err"].append(abs(actual - proj))

    preds_arr = np.asarray(all_preds, dtype=float)
    ys_arr = np.asarray(all_ys, dtype=float)
    brier = _brier(preds_arr, ys_arr)
    logloss = _logloss(preds_arr, ys_arr)
    # Baseline climatologico (probabilidad base empirica)
    base_p = float(np.mean(ys_arr)) if ys_arr.size else 0.5
    base_brier = _brier(np.full_like(ys_arr, base_p), ys_arr) if ys_arr.size else 0.25
    base_ll = _logloss(np.full_like(ys_arr, base_p), ys_arr) if ys_arr.size else math.log(2.0)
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

    return {
        "n_predictions": int(preds_arr.size),
        "players_evaluated": len(eligible),
        "brier_score": round(brier, 4),
        "baseline_brier": round(base_brier, 4),
        "brier_skill_pct": round(brier_skill, 2),
        "log_loss": round(logloss, 4),
        "baseline_log_loss": round(base_ll, 4),
        "by_market": by_market,
        "calibration_bins": cal_bins,
    }
