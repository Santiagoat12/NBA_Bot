"""Nucleo estadistico v4.0: DARKO EWMA, Minutos x Tasa, Tracking y Alpha Score.

Principios de modelado (basados en literatura NBA publicada como DARKO / EPM):
1. Descomposicion ``Proyeccion = Minutos Esperados x Tasa por Minuto``:
   - Los minutos responden rapido a cambios de rol/lesiones (vida media 7 juegos).
   - Las tasas por minuto son mas estables (vida media 16 juegos + shrinkage
     empirico Bayes hacia la tasa de temporada).
2. Metricas subyacentes de volumen / oportunidad:
   - Triples: ``3PA esperado x 3P%`` regresionado via Beta(36, 64).
   - Asistencias: integra ``potential_ast`` de ``nba_api`` tracking cuando existe.
   - Rebotes: integra ``reb_chances`` y ``reb_chance_pct`` cuando existen.
3. Perfil defensivo rival por estadistica (``opp_pts``, ``opp_reb``, ``opp_ast``,
   ``opp_fg3m``, ``opp_fg3a``) en lugar de depender solo de ``DEF_RATING`` global.
4. ``alpha_score`` (0-100) y tamano en **unidades (u)** 100% independientes del
   bankroll en COP.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

import config
from collectors.nba_stats import (
    LEAGUE_AVG_OPP_AST,
    LEAGUE_AVG_OPP_FG3A,
    LEAGUE_AVG_OPP_FG3M,
    LEAGUE_AVG_OPP_PTS,
    LEAGUE_AVG_OPP_REB,
)


def ewma_weighted_mean(values: Sequence[float], half_life: float) -> Tuple[float, float]:
    """Promedio movil exponencial (DARKO). Mas reciente = peso 1.0.

    Devuelve ``(mean, effective_n)``.
    """
    clean = [float(x) for x in values if x is not None and math.isfinite(float(x))]
    if not clean:
        return 0.0, 0.0
    hl = max(1.0, float(half_life))
    n = len(clean)
    # Indice n-1 es el partido mas reciente (age = 0 -> peso 1.0)
    ages = np.arange(n - 1, -1, -1, dtype=float)
    weights = np.power(0.5, ages / hl)
    w_sum = float(weights.sum())
    if w_sum <= 1e-12:
        return float(np.mean(clean)), float(n)
    arr = np.asarray(clean, dtype=float)
    mean = float(np.dot(arr, weights) / w_sum)
    n_eff = (w_sum * w_sum) / max(1e-12, float(np.sum(weights * weights)))
    return mean, n_eff


def _filter_clean_minute_pairs(
    values: Sequence[float],
    minutes: Sequence[float],
) -> Tuple[List[float], List[float]]:
    """Excluye partidos truncados por lesion (<35% de la mediana de minutos)."""
    pairs = [
        (float(v), float(m))
        for v, m in zip(values, minutes)
        if v is not None and m is not None and math.isfinite(float(v)) and math.isfinite(float(m)) and float(m) > 0
    ]
    if len(pairs) >= 6:
        med_m = float(np.median([m for _, m in pairs]))
        if med_m > 0:
            filtered = [(v, m) for v, m in pairs if m >= 0.35 * med_m]
            if len(filtered) >= 5:
                pairs = filtered
    return [v for v, _ in pairs], [m for _, m in pairs]


def project_minutes_and_rate(
    pstat: Dict[str, Any],
    stat_key: str,
    fallback_proj: float,
) -> Dict[str, Any]:
    """Descompone proyeccion base en ``Minutos Esperados x Tasa por Minuto``.

    Si no hay suficientes ``minutes_logs`` emparejados con ``game_logs``, cae
    limpiamente a ``fallback_proj`` para no romper fixtures minimos.
    """
    logs = (pstat.get("game_logs") or {}).get(stat_key) or []
    mins = pstat.get("minutes_logs") or []
    min_season = float(pstat.get("min_season") or 0.0)
    season_stat = float((pstat.get("season") or {}).get(stat_key) or 0.0)

    if len(logs) < 5 or len(mins) != len(logs):
        return {
            "base_projection": max(0.0, float(fallback_proj)),
            "expected_minutes": round(min_season, 2),
            "rate_per_min": round(fallback_proj / max(1.0, min_season), 4) if min_season > 0 else 0.0,
            "rate_per_36": round((fallback_proj / max(1.0, min_season)) * 36.0, 2) if min_season > 0 else 0.0,
            "method": "recent_fallback",
            "opportunity_signal": None,
            "dist_extra": {"use_bayesian_gp": True, "stabilize_combined": True, "n_obs": float(len(logs) or 10)},
        }

    vals_clean, mins_clean = _filter_clean_minute_pairs(logs, mins)
    if len(vals_clean) < 4:
        return {
            "base_projection": max(0.0, float(fallback_proj)),
            "expected_minutes": round(min_season, 2),
            "rate_per_min": 0.0,
            "rate_per_36": 0.0,
            "method": "recent_fallback",
            "opportunity_signal": None,
            "dist_extra": {"use_bayesian_gp": True, "stabilize_combined": True, "n_obs": float(len(logs) or 10)},
        }

    # 1) Modelo de Minutos (vida media corta: 7 juegos, con ancla suave a temporada)
    ewma_min, n_eff_min = ewma_weighted_mean(mins_clean, config.EWMA_HALFLIFE_MINUTES)
    if min_season > 0:
        w_m = n_eff_min / (n_eff_min + 3.0)
        expected_minutes = w_m * ewma_min + (1.0 - w_m) * min_season
    else:
        expected_minutes = ewma_min
    expected_minutes = max(4.0, min(44.0, expected_minutes))

    # 2) Modelo de Tasa por Minuto (vida media media: 16 juegos + shrinkage empirico Bayes)
    rates = [v / max(1.0, m) for v, m in zip(vals_clean, mins_clean)]
    ewma_rate, n_eff_rate = ewma_weighted_mean(rates, config.EWMA_HALFLIFE_RATE)
    tot_recent_min = float(sum(mins_clean))
    if min_season > 0 and season_stat >= 0:
        season_rate = season_stat / max(1.0, min_season)
        # Shrinkage por minutos jugados recientes vs RATE_SHRINK_MINUTES (180 min)
        w_r = tot_recent_min / (tot_recent_min + config.RATE_SHRINK_MINUTES)
        expected_rate = w_r * ewma_rate + (1.0 - w_r) * season_rate
    else:
        expected_rate = ewma_rate

    opportunity_signal: Optional[Dict[str, Any]] = None
    dist_extra: Dict[str, Any] = {
        "use_bayesian_gp": True,
        "stabilize_combined": True,
        "n_obs": float(max(len(vals_clean), int(pstat.get("gp") or len(vals_clean)))),
    }

    # 3) Metricas de volumen / oportunidad especificas por mercado
    tracking = pstat.get("tracking") or {}
    shooting = pstat.get("shooting") or {}
    vol_logs = pstat.get("volume_logs") or {}

    if stat_key == "player_threes":
        fg3a_logs = vol_logs.get("fg3a") or []
        att_total = float(shooting.get("fg3a_total") or 0.0)
        made_total = float(shooting.get("fg3m_total") or 0.0)
        if len(fg3a_logs) == len(mins) and att_total >= 5.0:
            fg3a_clean, mins_3 = _filter_clean_minute_pairs(fg3a_logs, mins)
            if len(fg3a_clean) >= 4:
                rates_3pa = [a / max(1.0, m) for a, m in zip(fg3a_clean, mins_3)]
                ewma_3pa_rate, _ = ewma_weighted_mean(rates_3pa, config.EWMA_HALFLIFE_RATE)
                season_3pa_rate = float(shooting.get("fg3a_per_min") or ewma_3pa_rate)
                w_3 = tot_recent_min / (tot_recent_min + config.RATE_SHRINK_MINUTES)
                exp_3pa_rate = w_3 * ewma_3pa_rate + (1.0 - w_3) * season_3pa_rate
                expected_3pa = max(0.1, expected_minutes * exp_3pa_rate)

                # Beta-Binomial shrinkage en 3P% hacia 36% con fuerza 100 intentos
                alpha_0 = config.THREE_PT_PRIOR_PCT * config.THREE_PT_PRIOR_STRENGTH
                beta_0 = (1.0 - config.THREE_PT_PRIOR_PCT) * config.THREE_PT_PRIOR_STRENGTH
                shrunk_3p_pct = (alpha_0 + made_total) / (alpha_0 + beta_0 + att_total)
                proj_vol = expected_3pa * shrunk_3p_pct
                # Mezcla conservadora 70% modelo volumen (3PA*3P% shrunk) + 30% tasa directa
                base_proj = 0.70 * proj_vol + 0.30 * (expected_minutes * expected_rate)
                var_3pa = float(np.var(fg3a_clean, ddof=1)) if len(fg3a_clean) >= 3 else expected_3pa
                opportunity_signal = {
                    "type": "3PA_beta_binomial",
                    "expected_3pa": round(expected_3pa, 2),
                    "shrunk_3p_pct": round(shrunk_3p_pct * 100.0, 1),
                    "raw_3p_pct": round((made_total / max(1.0, att_total)) * 100.0, 1),
                    "season_3pa": round(att_total, 0),
                }
                dist_extra.update(
                    {
                        "expected_3pa": expected_3pa,
                        "made_3p": made_total,
                        "att_3p": att_total,
                        "var_3pa": max(expected_3pa, var_3pa),
                    }
                )
                return {
                    "base_projection": max(0.0, base_proj),
                    "expected_minutes": round(expected_minutes, 2),
                    "rate_per_min": round(base_proj / max(1.0, expected_minutes), 4),
                    "rate_per_36": round((base_proj / max(1.0, expected_minutes)) * 36.0, 2),
                    "method": "minutes_x_3pa_beta",
                    "opportunity_signal": opportunity_signal,
                    "dist_extra": dist_extra,
                }

    base_proj = expected_minutes * expected_rate

    if stat_key == "player_assists" and float(tracking.get("potential_ast") or 0.0) > 0:
        pot_ast = float(tracking["potential_ast"])
        # Calibracion v4.1: shrinkage de la tasa real de conversion del jugador
        # hacia el prior NBA (0.57), evitando sesgo bajista en playmakers.
        prior_conv = getattr(config, "ASSIST_CONVERSION_PRIOR", 0.57)
        if season_stat > 0 and pot_ast > 0.5:
            raw_conv = max(0.42, min(0.75, season_stat / pot_ast))
            conv_rate = 0.55 * raw_conv + 0.45 * prior_conv
        else:
            conv_rate = prior_conv
        opp_ast_proj = pot_ast * conv_rate * (expected_minutes / max(1.0, min_season or expected_minutes))
        base_proj = 0.75 * base_proj + 0.25 * opp_ast_proj
        opportunity_signal = {
            "type": "potential_assists",
            "potential_ast": round(pot_ast, 1),
            "conv_pct": round(conv_rate * 100.0, 1),
            "implied_ast": round(opp_ast_proj, 2),
        }
    elif stat_key == "player_rebounds" and float(tracking.get("reb_chances") or 0.0) > 0:
        reb_ch = float(tracking["reb_chances"])
        reb_pct = float(tracking.get("reb_chance_pct") or 0.55)
        if reb_pct > 1.0:
            reb_pct /= 100.0
        reb_pct = max(0.35, min(0.80, reb_pct))
        # Shrinkage ligero de conversion hacia 0.56
        reb_pct_shrunk = 0.70 * reb_pct + 0.30 * 0.56
        opp_reb_proj = reb_ch * reb_pct_shrunk * (expected_minutes / max(1.0, min_season or expected_minutes))
        base_proj = 0.72 * base_proj + 0.28 * opp_reb_proj
        opportunity_signal = {
            "type": "rebound_chances",
            "reb_chances": round(reb_ch, 1),
            "reb_chance_pct": round(reb_pct_shrunk * 100.0, 1),
            "implied_reb": round(opp_reb_proj, 2),
        }

    return {
        "base_projection": max(0.0, base_proj),
        "expected_minutes": round(expected_minutes, 2),
        "rate_per_min": round(base_proj / max(1.0, expected_minutes), 4),
        "rate_per_36": round((base_proj / max(1.0, expected_minutes)) * 36.0, 2),
        "method": "minutes_x_rate",
        "opportunity_signal": opportunity_signal,
        "dist_extra": dist_extra,
    }


def compute_opponent_stat_factor(
    stat_key: str,
    opp_metrics: Optional[Dict[str, float]],
) -> Tuple[float, str]:
    """Factor defensivo especifico por estadistica (DvP/Perfil de tiros rival).

    Usa concesiones reales del rival (``opp_pts``, ``opp_reb``, ``opp_ast``,
    ``opp_fg3m``, ``opp_fg3a``) cuando existen en ``team_metrics``.
    """
    if not opp_metrics:
        return 1.0, ""

    def _ratio(key: str, league_avg: float) -> Optional[float]:
        val = opp_metrics.get(key)
        if val is None or float(val) <= 0:
            return None
        return float(val) / league_avg

    raw_ratio: Optional[float] = None
    label = ""
    if stat_key == "player_points":
        raw_ratio = _ratio("opp_pts", LEAGUE_AVG_OPP_PTS)
        if raw_ratio:
            label = f"concede {opp_metrics['opp_pts']:.1f} pts/j"
    elif stat_key == "player_rebounds":
        raw_ratio = _ratio("opp_reb", LEAGUE_AVG_OPP_REB)
        if raw_ratio:
            label = f"concede {opp_metrics['opp_reb']:.1f} reb/j"
    elif stat_key == "player_assists":
        raw_ratio = _ratio("opp_ast", LEAGUE_AVG_OPP_AST)
        if raw_ratio:
            label = f"concede {opp_metrics['opp_ast']:.1f} ast/j"
    elif stat_key == "player_threes":
        r_m = _ratio("opp_fg3m", LEAGUE_AVG_OPP_FG3M)
        r_a = _ratio("opp_fg3a", LEAGUE_AVG_OPP_FG3A)
        if r_m and r_a:
            raw_ratio = 0.45 * r_m + 0.55 * r_a
            label = f"concede {opp_metrics['opp_fg3a']:.1f} 3PA ({opp_metrics['opp_fg3m']:.1f} 3PM)"
        elif r_m:
            raw_ratio = r_m
            label = f"concede {opp_metrics['opp_fg3m']:.1f} 3PM"
    elif stat_key in ("player_pra", "player_pr", "player_pa", "player_ra"):
        parts: List[float] = []
        if "p" in stat_key.split("_")[1]:
            r = _ratio("opp_pts", LEAGUE_AVG_OPP_PTS)
            if r:
                parts.append(r)
        if "r" in stat_key.split("_")[1]:
            r = _ratio("opp_reb", LEAGUE_AVG_OPP_REB)
            if r:
                parts.append(r)
        if "a" in stat_key.split("_")[1]:
            r = _ratio("opp_ast", LEAGUE_AVG_OPP_AST)
            if r:
                parts.append(r)
        if parts:
            raw_ratio = float(np.mean(parts))
            label = f"perfil rival {(raw_ratio - 1.0) * 100:+.1f}%"

    if raw_ratio is None:
        return 1.0, ""
    # Amortiguacion conservadora (45% de la desviacion) y tope +/-8%
    factor = 1.0 + 0.45 * (raw_ratio - 1.0)
    factor = max(0.92, min(1.08, factor))
    return round(factor, 4), label


def compute_alpha_score(
    *,
    ev_shrunk: float,
    ev_raw: float,
    se_edge: float,
    wilson_lb_pct: float,
    double_confluence: bool,
    adverse_selection_risk: bool,
    return_from_injury: bool,
    minutes_cv: float,
) -> float:
    """Score cuantitativo 0-100 completamente independiente del bankroll."""
    z = (ev_raw / max(0.01, se_edge)) if ev_raw > 0 else 0.0
    score = 0.0
    # 1) Fuerza de señal z = EV / SE (hasta 40 pts)
    score += min(40.0, max(0.0, z * 22.0))
    # 2) EV contraido (hasta 30 pts)
    score += min(30.0, max(0.0, ev_shrunk * 320.0))
    # 3) Consistencia empirica Wilson LB (hasta 20 pts)
    score += min(20.0, max(0.0, (wilson_lb_pct - 35.0) * 0.45))
    # 4) Bonus confluencia cross-book (hasta 10 pts)
    if double_confluence:
        score += 10.0
    # Penalizaciones por riesgo estructural de falso positivo
    if adverse_selection_risk:
        score -= 14.0
    if return_from_injury:
        score -= 16.0
    if minutes_cv > config.MINUTES_VOLATILITY_CV:
        score -= min(10.0, (minutes_cv - config.MINUTES_VOLATILITY_CV) * 40.0)
    return round(max(0.0, min(100.0, score)), 1)


def extract_context_splits(
    pstat: Dict[str, Any],
    stat_key: str,
    is_home: bool,
    opp_team: str,
) -> Dict[str, Any]:
    """Extrae splits Casa/Visita, H2H contra el rival y volumen reciente (0 llamadas extra)."""
    splits = pstat.get("splits") or {}
    home_sp = splits.get("home") or {}
    away_sp = splits.get("away") or {}
    vs_team = (pstat.get("vs_team") or {}).get(opp_team or "") or {}
    vol = pstat.get("volume_logs") or {}

    def _avg_recent(key: str, n: int = 10) -> Optional[float]:
        arr = vol.get(key) or []
        clean = [float(x) for x in arr[-n:] if x is not None and math.isfinite(float(x))]
        return round(float(np.mean(clean)), 1) if clean else None

    return {
        "home_gp": int(home_sp.get("gp") or 0),
        "home_avg": home_sp.get(stat_key) if home_sp.get("gp") else None,
        "home_min": home_sp.get("min") if home_sp.get("gp") else None,
        "away_gp": int(away_sp.get("gp") or 0),
        "away_avg": away_sp.get(stat_key) if away_sp.get("gp") else None,
        "away_min": away_sp.get("min") if away_sp.get("gp") else None,
        "venue_avg": (home_sp.get(stat_key) if is_home else away_sp.get(stat_key))
        if (home_sp.get("gp") if is_home else away_sp.get("gp"))
        else None,
        "h2h_opp": opp_team or "",
        "h2h_gp": int(vs_team.get("gp") or 0),
        "h2h_avg": vs_team.get(stat_key) if vs_team.get("gp") else None,
        "h2h_min": vs_team.get("min") if vs_team.get("gp") else None,
        "fga_l10": _avg_recent("fga", 10),
        "fg3a_l10": _avg_recent("fg3a", 10),
        "fta_l10": _avg_recent("fta", 10),
    }
