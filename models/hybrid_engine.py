"""Motor hibrido v3.4.0: rigor estadistico, teoria de juegos y guardas NBA.

Mejoras centrales de v3.4.0:
- Fix de desaparicion silenciosa de Tier A/B/C validos: con bankroll pequeno
  (30.000 COP) y MIN_STAKE_COP=500, un pick Tier A estadisticamente valido
  (``ev >= K_EDGE * SE``) cuyo Kelly da <500 COP ya NO se borra ni fuerza $500;
  se clasifica como ``PAPER_SIGNAL`` (``stake_cop=0``, ``kelly_raw_cop`` exacto,
  ``min_bankroll_cop``) mientras los realmente apostables son ``BETTABLE`` y
  los ruidosos ``REVIEW_BLOCKED``.
- Guarda NBA #1 — Regreso de lesion / restriccion de minutos: detecta huecos
  >= 7 dias en ``game_dates``, caidas bruscas de minutos (``min_l5/min_season``)
  y estados ``QUESTIONABLE/GTD/DAY-TO-DAY``; reduce ``w_stat`` y bloquea Overs
  de jugadores regresando de lesion como ``needs_review``.
- Guarda NBA #2 — Volatilidad de rotacion/minutos: calcula CV de ``minutes_logs``
  y escala la incertidumbre del bootstrap si ``CV > 0.25``.
- Teoria de Juegos #1 — Seleccion Adversa (Glosten-Milgrom): si la brecha
  ``|p_stat - p_mkt| > 0.18``, atenua dinamicamente ``w_stat`` para evitar
  caer en trampas de informacion privada del mercado.
- Teoria de Juegos #2 — Confluencia Cross-Book: mide ``book_edge_pct`` frente
  al consenso Power no-vig y etiqueta ``DOUBLE_CONFLUENCE`` cuando modelo y
  discrepancia entre casas coinciden.
- Fatiga NBA realista: diferencia B2B visitante (0.945) vs B2B local (0.965),
  3-en-4 (0.975) y 4-en-6 detectado por fechas (0.980), mas asimetria de
  blowout entre titulares (>=24 min) y suplentes (<24 min en Under).
- Combinadas (Parlays) reales + papel: excluye piernas ``needs_review``,
  ``return_from_injury`` o ``adverse_selection_risk``.
"""

from __future__ import annotations

import math
import time
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
from scipy import optimize

import config
from collectors.nba_stats import (
    LEAGUE_AVG_DEFRTG,
    LEAGUE_AVG_PACE,
    get_stat_std,
    resolve_player_entry,
)
from models.distributions import (
    COMBINED_STATS,
    over_under_probability,
)
from models.funnel import Funnel
from models.rotation import scoped_injuries, build_rotation_context, recent_form
from models.slate_audit import build_slate_coverage
from models.trends import compute_hit_stats
from models.quant_v4 import (
    compute_alpha_score,
    compute_opponent_stat_factor,
    extract_context_splits,
    project_minutes_and_rate,
)
from utils.player_aliases import canonical_player, lookup_alias
from utils.teams import normalize_name

PROP_LABELS_ES = {
    "player_points": "Puntos",
    "player_rebounds": "Rebotes",
    "player_assists": "Asistencias",
    "player_threes": "Triples",
    "player_pra": "Puntos+Rebotes+Asistencias",
    "player_pr": "Puntos+Rebotes",
    "player_pa": "Puntos+Asistencias",
    "player_ra": "Rebotes+Asistencias",
}

INJURY_STATUS_WEIGHTS = {
    "OUT": 1.00,
    "DOUBTFUL": 0.65,
    "QUESTIONABLE": 0.35,
    "GTD": 0.20,
    "GAME TIME DECISION": 0.20,
    "DAY-TO-DAY": 0.35,
}

POSITION_SENSITIVITY: Dict[str, Dict[str, float]] = {
    "player_points": {"PG": 0.95, "SG": 1.00, "SF": 1.00, "PF": 1.05, "C": 1.10},
    "player_rebounds": {"PG": 0.80, "SG": 0.85, "SF": 1.00, "PF": 1.15, "C": 1.30},
    "player_assists": {"PG": 1.25, "SG": 1.05, "SF": 0.95, "PF": 0.80, "C": 0.70},
    "player_threes": {"PG": 1.10, "SG": 1.15, "SF": 1.05, "PF": 0.90, "C": 0.70},
    "player_pra": {"PG": 1.05, "SG": 1.00, "SF": 1.00, "PF": 1.05, "C": 1.05},
    "player_pr": {"PG": 0.95, "SG": 0.95, "SF": 1.00, "PF": 1.08, "C": 1.15},
    "player_pa": {"PG": 1.10, "SG": 1.05, "SF": 0.98, "PF": 0.90, "C": 0.85},
    "player_ra": {"PG": 0.88, "SG": 0.90, "SF": 1.00, "PF": 1.12, "C": 1.22},
}

_TIER_ORDER = {"A": 0, "B": 1, "C": 2}
_STATUS_ORDER = {"BETTABLE": 0, "PAPER_SIGNAL": 1, "REVIEW_BLOCKED": 2}
PAYLOAD_CONTRACT_VERSION = "payload_contract_v2"
ONE_SIDED_ANCHOR_KIND = "observational_implied_no_margin"
TWO_WAY_ANCHOR_KIND = "power_no_vig_two_way"


def implied_prob(odds: float) -> float:
    return 1.0 / odds if odds > 1.0 else 0.0


def remove_vig_two_way(odds_a: float, odds_b: float) -> Tuple[float, float]:
    """Devigging por metodo Power (``p_a^k + p_b^k = 1``)."""
    pa = implied_prob(odds_a)
    pb = implied_prob(odds_b)
    tot = pa + pb
    if tot <= 0 or pa <= 0 or pb <= 0:
        return 0.5, 0.5
    if abs(tot - 1.0) <= 1e-9 or pa >= 1.0 or pb >= 1.0:
        return pa / tot, pb / tot
    try:
        if tot > 1.0:
            k = float(optimize.brentq(lambda x: (pa ** x) + (pb ** x) - 1.0, 1.0, 50.0, xtol=1e-9))
        else:
            k = float(optimize.brentq(lambda x: (pa ** x) + (pb ** x) - 1.0, 0.05, 1.0, xtol=1e-9))
        qa = pa ** k
        qb = pb ** k
        qtot = qa + qb
        if qtot > 0:
            return qa / qtot, qb / qtot
    except ValueError:
        pass
    return pa / tot, pb / tot


def _clip_prob(p: float) -> float:
    return max(1e-6, min(1.0 - 1e-6, float(p)))


def logit(p: float) -> float:
    p = _clip_prob(p)
    return math.log(p / (1.0 - p))


def sigmoid(x: float) -> float:
    if x >= 0:
        z = math.exp(-x)
        return 1.0 / (1.0 + z)
    z = math.exp(x)
    return z / (1.0 + z)


def blend_log_odds(p_stat: float, p_market: float, w_stat: float) -> float:
    w = max(0.0, min(1.0, float(w_stat)))
    return sigmoid(w * logit(p_stat) + (1.0 - w) * logit(p_market))


def kelly_uncertainty_haircut(ev: float, se_edge: float) -> float:
    """Factor de reduccion de Kelly por incertidumbre en ``p`` (Baker-McHale)."""
    if ev <= 0:
        return 0.0
    if se_edge <= 0:
        return 1.0
    ratio = se_edge / ev
    return max(0.0, min(1.0, 1.0 - (ratio * ratio)))


def kelly_raw_cop(
    prob: float,
    odds: float,
    bankroll_cop: float,
    fraction: float = 0.10,
    max_stake_pct: Optional[float] = None,
    uncertainty_factor: float = 1.0,
) -> Tuple[float, float]:
    """Devuelve ``(raw_cop, pct_capped)`` sin truncar por ``MIN_STAKE_COP``."""
    b = float(odds) - 1.0
    if b <= 0 or bankroll_cop <= 0 or uncertainty_factor <= 0:
        return 0.0, 0.0
    p = _clip_prob(prob)
    q = 1.0 - p
    full_k = (b * p - q) / b
    if full_k <= 0:
        return 0.0, 0.0
    eff_fraction = max(0.0, float(fraction)) * max(0.0, min(1.0, float(uncertainty_factor)))
    cap = config.MAX_STAKE_PCT if max_stake_pct is None else max_stake_pct
    pct = min(full_k * eff_fraction, cap)
    return float(bankroll_cop) * pct, pct


def kelly_stake_cop(
    prob: float,
    odds: float,
    bankroll_cop: float,
    fraction: float = 0.10,
    max_stake_pct: Optional[float] = None,
    uncertainty_factor: float = 1.0,
) -> int:
    """Kelly fraccional. Devuelve 0 si el stake queda bajo ``MIN_STAKE_COP``."""
    raw, _ = kelly_raw_cop(
        prob,
        odds,
        bankroll_cop,
        fraction=fraction,
        max_stake_pct=max_stake_pct,
        uncertainty_factor=uncertainty_factor,
    )
    if raw < config.MIN_STAKE_COP:
        return 0
    rounded = int(math.floor(raw / 100.0) * 100)
    if rounded < config.MIN_STAKE_COP:
        return 0
    return rounded


def classify_tier(prob: float, odds: float, ev: float) -> Optional[str]:
    if (
        prob >= config.TIER_A_MIN_PROB
        and config.TIER_A_MIN_ODDS <= odds <= config.TIER_A_MAX_ODDS
        and ev >= config.TIER_A_MIN_EV
    ):
        return "A"
    if (
        prob >= config.TIER_B_MIN_PROB
        and config.TIER_B_MIN_ODDS <= odds <= config.TIER_B_MAX_ODDS
        and ev >= config.TIER_B_MIN_EV
    ):
        return "B"
    if (
        prob >= config.TIER_C_MIN_PROB
        and config.TIER_C_MIN_ODDS <= odds <= config.TIER_C_MAX_ODDS
        and ev >= config.TIER_C_MIN_EV
    ):
        return "C"
    return None


def _payout_summary(odds: float, stake_cop: int) -> Dict[str, Any]:
    total_return = int(round(stake_cop * odds))
    net_profit = total_return - stake_cop
    return {
        "stake_cop": stake_cop,
        "return_cop": total_return,
        "profit_cop": net_profit,
        "per_1000_return": int(round(1000 * odds)),
        "per_1000_profit": int(round(1000 * (odds - 1.0))),
    }


def _canonical_key(name: str) -> str:
    canon = lookup_alias(name) or canonical_player(name)
    return normalize_name(canon)


def _resolve_exact_player_entry(
    player_stats: Dict[str, Dict[str, Any]],
    raw_name: str,
) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Exact canonical-key identity lookup (never fuzzy as sole evidence)."""
    if not isinstance(player_stats, dict) or not raw_name:
        return None, None
    key = normalize_name(canonical_player(str(raw_name).strip()))
    if not key:
        return None, None
    if key in player_stats and isinstance(player_stats[key], dict):
        return key, player_stats[key]
    for stats_key, entry in player_stats.items():
        if not isinstance(entry, dict):
            continue
        display = entry.get("player") or stats_key
        if normalize_name(canonical_player(str(display))) == key:
            return str(stats_key), entry
    return None, None


def _mark_multi_player_options(picks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    counts = Counter(
        p.get("canonical_player") or _canonical_key(p.get("player", ""))
        for p in picks
        if p.get("kind") == "prop" and p.get("player")
    )
    for p in picks:
        if p.get("kind") == "prop" and p.get("player"):
            key = p.get("canonical_player") or _canonical_key(p["player"])
            p["player_options_count"] = counts[key]
        else:
            p["player_options_count"] = 1
    return picks


def _get_stat_value(bucket: Any, stat_key: str) -> Optional[float]:
    if not isinstance(bucket, dict):
        return None
    raw = bucket.get(stat_key)
    if raw is None:
        return None
    try:
        val = float(raw)
        return val if math.isfinite(val) else None
    except (TypeError, ValueError):
        return None


def _parse_game_date(raw: Any) -> Optional[datetime]:
    if not raw:
        return None
    text = str(raw).strip()[:10]
    for fmt in ("%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _detect_return_from_injury(
    pstat: Dict[str, Any],
    injury_status: str,
    event_date_str: str = "",
) -> Dict[str, Any]:
    """Detecta falsos positivos por regreso de lesion o restriccion de minutos."""
    dates_raw = pstat.get("game_dates") or []
    parsed = [d for d in (_parse_game_date(x) for x in dates_raw) if d is not None]
    parsed.sort()

    ref_date = _parse_game_date(event_date_str) or datetime.now(timezone.utc)
    days_since_last = 0
    max_recent_gap = 0
    games_in_last_5d = 0

    if parsed:
        # Solo contar days_since_last si la fecha de referencia no es artificialmente lejana
        # (por ejemplo en tests con fechas de 2099 o 2026 sin game_dates recientes).
        diff_last = (ref_date - parsed[-1]).days
        if 0 <= diff_last <= 120:
            days_since_last = diff_last
        # Huecos entre los ultimos 4 partidos jugados (detecta retorno reciente)
        tail = parsed[-4:]
        for i in range(1, len(tail)):
            gap = (tail[i] - tail[i - 1]).days
            if gap > max_recent_gap:
                max_recent_gap = gap
        # 4-en-6: 3+ partidos jugados en los ultimos 5 dias previos al evento
        for d in parsed[-6:]:
            delta = (ref_date - d).days
            if 1 <= delta <= 5:
                games_in_last_5d += 1

    min_s = float(pstat.get("min_season") or 0.0)
    min_l5 = float(pstat.get("min_l5") if pstat.get("min_l5") is not None else min_s)
    gp_l5 = int(pstat.get("gp_l5") or 0)
    min_drop_ratio = (min_l5 / min_s) if (min_s > 0 and min_l5 > 0) else 1.0

    soft_status = injury_status in ("QUESTIONABLE", "GTD", "GAME TIME DECISION", "DAY-TO-DAY")
    gap_flag = (days_since_last >= config.RETURN_INJURY_GAP_DAYS) or (max_recent_gap >= config.RETURN_INJURY_GAP_DAYS + 1)
    hard_gap_flag = (days_since_last >= config.RETURN_INJURY_HARD_GAP_DAYS) or (max_recent_gap >= config.RETURN_INJURY_HARD_GAP_DAYS + 2)
    min_drop_flag = gp_l5 >= 2 and min_s >= 15.0 and min_drop_ratio < 0.78

    flagged = bool(soft_status or gap_flag or min_drop_flag)
    hard_over_block = bool(soft_status or hard_gap_flag or (gp_l5 >= 2 and min_s >= 15.0 and min_drop_ratio < 0.75))

    reasons: List[str] = []
    if soft_status:
        reasons.append(f"estado {injury_status}")
    if days_since_last >= config.RETURN_INJURY_GAP_DAYS:
        reasons.append(f"{days_since_last}d sin jugar")
    elif max_recent_gap >= config.RETURN_INJURY_GAP_DAYS + 1:
        reasons.append(f"regreso reciente (hueco {max_recent_gap}d)")
    if min_drop_flag:
        reasons.append(f"minutos bajaron {(1.0 - min_drop_ratio) * 100:.0f}%")

    return {
        "flagged": flagged,
        "hard_over_block": hard_over_block,
        "days_since_last": days_since_last,
        "max_recent_gap": max_recent_gap,
        "min_drop_ratio": round(min_drop_ratio, 3),
        "is_4in6": games_in_last_5d >= 3,
        "reasons": reasons,
    }


def _minutes_volatility_cv(pstat: Dict[str, Any]) -> Tuple[float, bool]:
    mins = [float(m) for m in (pstat.get("minutes_logs") or []) if m is not None and math.isfinite(float(m)) and float(m) > 0]
    if len(mins) < 4:
        return 0.0, False
    mean_m = float(np.mean(mins))
    if mean_m <= 1.0:
        return 0.0, False
    cv = float(np.std(mins, ddof=1)) / mean_m
    return round(cv, 3), cv > config.MINUTES_VOLATILITY_CV


def _adverse_selection_weight(
    w_stat: float,
    p_stat: float,
    p_mkt: float,
    *,
    side: str = "",
    over_hits_l5: int = 0,
    streak: int = 0,
    proj: float = 0.0,
    line: float = 0.0,
) -> Tuple[float, float, bool]:
    """Atenuacion Bayesiana ante seleccion adversa (Glosten-Milgrom).

    Si el modelo publico discrepa fuertemente del mercado (``gap > 0.18``),
    es probable que el mercado incorpore informacion privada (rotacion, lesion
    oculta, limite de minutos); reducimos ``w_stat`` progresivamente.

    Un ``Over`` con racha verificada (``over_hits_l5 >= 4`` o ``streak >= 5``) y
    proyeccion claramente por encima de la linea usa un umbral mas tolerante
    (``0.24``); de lo contrario una racha real de una estrella seria aplastada
    solo porque la casa ofrece una cuota corta.
    """
    gap = abs(float(p_stat) - float(p_mkt))
    threshold = config.ADVERSE_SELECTION_GAP
    verified_streak = int(over_hits_l5 or 0) >= 4 or int(streak or 0) >= 5
    if (
        str(side or "").strip().lower() == "over"
        and verified_streak
        and float(line or 0.0) > 0.0
        and float(proj or 0.0) > float(line) * 1.04
    ):
        threshold = config.ADVERSE_SELECTION_STREAK_GAP
    if gap <= threshold:
        return w_stat, gap, False
    excess = gap - threshold
    w_eff = w_stat / (1.0 + config.ADVERSE_SELECTION_DAMPING * excess)
    w_eff = max(config.MIN_STAT_WEIGHT, min(w_stat, w_eff))
    return w_eff, gap, gap >= config.ADVERSE_SELECTION_WARN_GAP


def _recent_projection(entry: Dict[str, Any], stat_key: str) -> Tuple[float, Dict[str, Any]]:
    """Combina temporada + tramo L6-L10 + L5, respetando ceros y sin doble conteo."""
    season_raw = _get_stat_value(entry.get("season"), stat_key)
    season = season_raw if season_raw is not None else 0.0
    l10_raw = _get_stat_value(entry.get("l10"), stat_key)
    l10 = l10_raw if l10_raw is not None else season
    l5_raw = _get_stat_value(entry.get("l5"), stat_key)
    l5 = l5_raw if l5_raw is not None else l10

    gp10 = int(entry.get("gp_l10") or 0)
    gp5 = int(entry.get("gp_l5") or 0)
    min_s = float(entry.get("min_season") or 0.0)
    min_l10 = float(entry.get("min_l10") if entry.get("min_l10") is not None else min_s)
    min_l5 = float(entry.get("min_l5") if entry.get("min_l5") is not None else min_l10)

    if gp10 > 5 and gp5 > 0 and gp10 > gp5:
        mid = max(0.0, (l10 * gp10 - l5 * gp5) / max(1, gp10 - gp5))
    elif gp10 > 0:
        mid = l10
    else:
        mid = season

    min_role_factor = 1.0
    if min_s > 0 and min_l5 > 0 and gp5 >= 3:
        min_role_factor = max(0.88, min(1.12, 0.55 + 0.45 * (min_l5 / min_s)))
    season_adj = season * min_role_factor

    gp_total = int(entry.get("gp") or 0)
    if gp_total > 15:
        extra = min(1.0, (gp_total - 15) / 20.0)
        cap_l5 = 0.35 - 0.08 * extra
        cap_mid = 0.40 - 0.12 * extra
        floor_season = 0.25 + 0.20 * extra
    else:
        cap_l5 = 0.35
        cap_mid = 0.40
        floor_season = 0.25

    w_l5 = 0.0
    w_mid = 0.0
    if gp5 > 0 and l5_raw is not None:
        w_l5 = cap_l5 * min(1.0, gp5 / 5.0)
    if gp10 > 5 and l10_raw is not None:
        w_mid = cap_mid * min(1.0, (gp10 - gp5) / 5.0)
    elif gp10 > 0 and gp5 == 0 and l10_raw is not None:
        w_mid = cap_mid * min(1.0, gp10 / 10.0)

    w_season = max(floor_season, 1.0 - w_l5 - w_mid)
    total = w_season + w_mid + w_l5
    w_season, w_mid, w_l5 = w_season / total, w_mid / total, w_l5 / total

    proj = w_season * season_adj + w_mid * mid + w_l5 * l5
    season_min_ratio = min(1.25, max(0.6, min_s / max(1.0, min_l10))) if min_l10 else 1.0
    details = {
        "w_season": round(w_season, 3),
        "w_mid": round(w_mid, 3),
        "w_l5": round(w_l5, 3),
        "mid_avg": round(mid, 2),
        "min_role_factor": round(min_role_factor, 3),
        "season_min_ratio": round(season_min_ratio, 3),
    }
    return max(0.0, proj), details


def _injury_lookup(injuries: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    lookup: Dict[str, Dict[str, Any]] = {}
    for key, rec in (injuries.get("by_player") or {}).items():
        lookup[normalize_name(key)] = rec
        lookup[_canonical_key(rec.get("player") or key)] = rec
    return lookup


def _status_weight(status: str) -> float:
    return INJURY_STATUS_WEIGHTS.get((status or "").strip().upper(), 0.0)


def compute_injury_bump(
    player_pos: str,
    injured_players: Sequence[Dict[str, Any]],
    player_minutes: float,
) -> Dict[str, Any]:
    """Minutos/uso liberados por bajas recientes (DOUBTFUL/QUESTIONABLE/GTD/DTD)."""
    pos = (player_pos or "SF").upper()
    guard = {"PG", "SG"}
    big = {"PF", "C"}
    freed = 0.0
    contributors: List[Dict[str, Any]] = []

    for inj in injured_players or []:
        if str(inj.get("status") or "").upper() == "OUT":
            continue
        weight = _status_weight(str(inj.get("status") or ""))
        if weight <= 0:
            continue
        inj_pos = (inj.get("position") or "").upper()
        if inj_pos == pos:
            share = 1.0
        elif (inj_pos in guard and pos in guard) or (inj_pos in big and pos in big):
            share = 0.30
        else:
            share = 0.10
        minutes = max(0.0, float(inj.get("minutes") or inj.get("min_season") or 0.0))
        contribution = minutes * weight * share
        freed += contribution
        if contribution > 0:
            contributors.append(
                {
                    "player": inj.get("player"),
                    "status": inj.get("status"),
                    "position": inj_pos,
                    "minutes": round(minutes, 1),
                    "share": share,
                    "weighted_minutes": round(contribution, 2),
                }
            )

    base_minutes = max(8.0, float(player_minutes or 0.0))
    bump = 1.0 + min(config.MAX_INJURY_BUMP, 0.45 * freed / base_minutes)
    return {
        "bump": round(bump, 4),
        "freed_minutes": round(freed, 2),
        "contributors": contributors,
    }


def compute_matchup_adjustment(
    stat_key: str,
    player_pos: str,
    pace_opp: float,
    def_opp: float,
    is_home: bool,
    spread: float = 0.0,
    player_minutes: float = 30.0,
) -> Dict[str, Any]:
    """Ajuste por pace/defensa/posicion/localia/blowout (solo titulares >=24m)."""
    pos = (player_pos or "SF").upper()
    sens = POSITION_SENSITIVITY.get(stat_key, {}).get(pos, 1.0)
    pace = float(pace_opp or LEAGUE_AVG_PACE)
    defense = float(def_opp or LEAGUE_AVG_DEFRTG)

    pace_factor = 1.0 + 0.45 * ((pace / LEAGUE_AVG_PACE) - 1.0) * sens
    def_factor = 1.0 + 0.38 * ((defense / LEAGUE_AVG_DEFRTG) - 1.0) * sens
    home_factor = 1.0 + (0.008 if is_home else -0.008) * (1.0 if stat_key != "player_rebounds" else 0.5)

    blowout_factor = 1.0
    if abs(float(spread or 0.0)) > 8.0 and float(player_minutes or 0.0) >= 24.0:
        excess = abs(float(spread)) - 8.0
        blowout_factor = 1.0 - min(0.07, 0.007 * excess)
        if stat_key in ("player_assists", "player_threes"):
            blowout_factor -= 0.005
        blowout_factor = max(0.90, blowout_factor)

    multiplier = pace_factor * def_factor * home_factor * blowout_factor
    multiplier = max(0.82, min(1.20, multiplier))
    return {
        "multiplier": round(multiplier, 4),
        "pace_factor": round(pace_factor, 4),
        "def_factor": round(def_factor, 4),
        "home_factor": round(home_factor, 4),
        "blowout_factor": round(blowout_factor, 4),
        "is_home": bool(is_home),
        "spread": round(float(spread or 0.0), 2),
        "sensitivity": sens,
    }


def _stat_weight(
    stat_key: str,
    n_books: int,
    is_low_sample: bool,
    gp: int = 0,
    minutes_cv: float = 0.0,
    return_from_injury: bool = False,
) -> float:
    base = config.MARKET_STAT_WEIGHTS.get(stat_key, config.WEIGHT_STATS)
    w = base - config.LIQUIDITY_STAT_PENALTY * max(0, min(5, int(n_books or 1)) - 1)
    if is_low_sample or return_from_injury:
        w = min(w, config.LOW_SAMPLE_MAX_STAT_WEIGHT)
    elif (
        int(gp or 0) >= config.STABLE_ROLE_MIN_GP
        and float(minutes_cv or 0.0) < config.STABLE_ROLE_MAX_MINUTES_CV
        and not return_from_injury
    ):
        # Rol estable y muestra amplia: la estadistica explica mas que el mercado.
        w = min(config.MAX_STAT_WEIGHT, w + config.STABLE_ROLE_STAT_WEIGHT_BONUS)
    return max(config.MIN_STAT_WEIGHT, min(0.25, config.MAX_STAT_WEIGHT, w))


def _kish_effective_n(
    gp: int,
    gp_l10: int,
    gp_l5: int,
    blend_info: Dict[str, Any],
    fallback_n: float = 10.0,
) -> float:
    """Tamano de muestra efectivo de Kish para la media ponderada (Temp/L6-10/L5)."""
    gp_tot = max(int(gp or 0), int(gp_l10 or 0), int(gp_l5 or 0))
    if gp_tot <= 0:
        return max(3.0, float(fallback_n))
    w_s = float(blend_info.get("w_season", 0.35))
    w_m = float(blend_info.get("w_mid", 0.35))
    w_5 = float(blend_info.get("w_l5", 0.30))
    g5 = min(gp_tot, max(0, int(gp_l5 or 0)))
    g_mid = max(0, min(gp_tot, int(gp_l10 or 0)) - g5)
    g_old = max(0, gp_tot - g5 - g_mid)
    sum_sq = 0.0
    if g5 > 0:
        sum_sq += g5 * ((w_s / gp_tot + w_5 / g5) ** 2)
    if g_mid > 0:
        sum_sq += g_mid * ((w_s / gp_tot + w_m / g_mid) ** 2)
    if g_old > 0:
        sum_sq += g_old * ((w_s / gp_tot) ** 2)
    if sum_sq <= 1e-12:
        return max(3.0, float(fallback_n))
    return max(3.0, min(35.0, 1.0 / sum_sq))


def bootstrap_edge(
    stat_key: str,
    projection: float,
    std: float,
    line: float,
    p_market: float,
    w_stat: float,
    odds: float,
    n_eff: float,
    *,
    side: str = "over",
    samples: Optional[Sequence[float]] = None,
    n_boot: int = config.BOOTSTRAP_SAMPLES,
    seed: int = config.BOOTSTRAP_SEED,
    df_std: Optional[float] = None,
    volatility_scale: float = 1.0,
    dist_extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Bootstrap para estimar SE(edge) en Over/Under sin doble conteo de varianza."""
    side_norm = (side or "over").strip().lower()
    if side_norm not in ("over", "under"):
        side_norm = "under" if "menos" in side_norm else "over"
    prob_key = "p_over" if side_norm == "over" else "p_under"

    rng = np.random.default_rng(seed)
    draws = max(30, int(n_boot))
    sample_arr: Optional[np.ndarray] = None
    if stat_key in COMBINED_STATS and samples is not None and len(samples) > 0:
        clean = [float(x) for x in samples if x is not None and math.isfinite(float(x))]
        if len(clean) >= 3:
            sample_arr = np.asarray(clean, dtype=float)

    edges: List[float] = []
    probs: List[float] = []
    if sample_arr is not None:
        delta = float(projection) - float(sample_arr.mean())
        for _ in range(draws):
            idx = rng.integers(0, sample_arr.size, size=sample_arr.size)
            boot_raw = sample_arr[idx]
            proj_b = max(0.0, float(boot_raw.mean()) + delta)
            dist = over_under_probability(stat_key, proj_b, std, line, samples=boot_raw, extra=dist_extra)
            p_final = blend_log_odds(dist[prob_key], p_market, w_stat)
            p_push_b = float(dist.get("p_push") or 0.0)
            ev_b = (1.0 - p_push_b) * (p_final * odds - 1.0)
            probs.append(p_final)
            edges.append(ev_b)
    else:
        eff_df = float(df_std) if df_std is not None else max(4.0, float(n_eff) + config.STD_SHRINK_K)
        base_std = max(0.1, float(std or 1.0))
        se_mean = max(0.05, base_std / math.sqrt(max(2.0, float(n_eff or 2.0))))
        for _ in range(draws):
            chi2 = float(rng.chisquare(max(2.0, eff_df)))
            std_b = base_std * math.sqrt(max(2.0, eff_df) / max(1e-6, chi2))
            std_b = max(base_std * 0.65, min(base_std * 1.50, std_b))
            proj_b = max(0.0, float(rng.normal(projection, se_mean)))
            boot_extra = None
            if dist_extra:
                boot_extra = dict(dist_extra)
                if stat_key == "player_threes" and float(boot_extra.get("expected_3pa") or 0.0) > 0 and projection > 0:
                    # Escalar 3PA proporcionalmente al draw de proyeccion bootstrap
                    boot_extra["expected_3pa"] = max(0.1, float(boot_extra["expected_3pa"]) * (proj_b / max(1e-6, projection)))
            dist = over_under_probability(stat_key, proj_b, std_b, line, extra=boot_extra)
            p_final = blend_log_odds(dist[prob_key], p_market, w_stat)
            p_push_b = float(dist.get("p_push") or 0.0)
            ev_b = (1.0 - p_push_b) * (p_final * odds - 1.0)
            probs.append(p_final)
            edges.append(ev_b)

    arr = np.asarray(edges, dtype=float)
    probs_arr = np.asarray(probs, dtype=float)
    se = (float(np.std(arr, ddof=1)) if arr.size > 1 else 0.0) * max(1.0, float(volatility_scale or 1.0))
    return {
        "side": side_norm,
        "edge_mean": float(np.mean(arr)) if arr.size else 0.0,
        "edge_se": se,
        "edge_p05": float(np.percentile(arr, 5)) if arr.size else 0.0,
        "edge_p95": float(np.percentile(arr, 95)) if arr.size else 0.0,
        "prob_mean": float(np.mean(probs_arr)) if probs_arr.size else 0.0,
        "samples": int(arr.size),
    }


def _risk_remaining(
    risk_context: Optional[Dict[str, Any]],
    player_key: str,
    market_key: str,
) -> Optional[float]:
    if not risk_context:
        return None
    current = float(risk_context.get("current_cop") or 0.0)
    pending = float(risk_context.get("pending_cop") or 0.0)
    equity = max(1.0, current + pending)
    daily_used = float(risk_context.get("daily_exposure_cop") or 0.0)
    player_map = risk_context.get("player_exposure") or {}
    market_map = risk_context.get("market_exposure") or {}
    daily_limit = equity * config.MAX_DAILY_EXPOSURE_PCT
    player_limit = equity * config.MAX_PLAYER_EXPOSURE_PCT
    market_limit = equity * config.MAX_MARKET_EXPOSURE_PCT
    remaining = min(
        max(0.0, daily_limit - daily_used),
        max(0.0, player_limit - float(player_map.get(player_key, 0.0) or 0.0)) if player_key else float("inf"),
        max(0.0, market_limit - float(market_map.get(market_key, 0.0) or 0.0)),
    )
    return max(0.0, remaining)


def _consume_risk(
    risk_context: Optional[Dict[str, Any]],
    player_key: str,
    market_key: str,
    stake: float,
) -> None:
    if not risk_context or stake <= 0:
        return
    risk_context["daily_exposure_cop"] = float(risk_context.get("daily_exposure_cop") or 0.0) + stake
    player_map = risk_context.get("player_exposure")
    if isinstance(player_map, dict) and player_key:
        player_map[player_key] = float(player_map.get(player_key, 0.0) or 0.0) + stake
    market_map = risk_context.get("market_exposure")
    if isinstance(market_map, dict):
        market_map[market_key] = float(market_map.get(market_key, 0.0) or 0.0) + stake


def _cap_stake_by_risk(stake: int, remaining: Optional[float]) -> int:
    if remaining is None:
        return stake
    if remaining < config.MIN_STAKE_COP:
        return 0
    cap = int(math.floor(remaining / 100.0) * 100)
    if cap < config.MIN_STAKE_COP:
        return 0
    return min(stake, cap)


def evaluate_player_props(
    props: List[Dict[str, Any]],
    player_stats: Dict[str, Dict[str, Any]],
    team_metrics: Dict[str, Dict[str, float]],
    injuries: Dict[str, Any],
    b2b_info: Any,
    bankroll_cop: float,
    player_std: Optional[Dict[str, Dict[str, Any]]] = None,
    diagnostics: Optional[Any] = None,
    risk_context: Optional[Dict[str, Any]] = None,
    model_registry: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    funnel: Funnel = diagnostics if isinstance(diagnostics, Funnel) else Funnel()
    inj_by_player = _injury_lookup(injuries or {})
    inj_by_team = (injuries or {}).get("by_team", {})
    if isinstance(b2b_info, dict):
        b2b_set = set(b2b_info.get("b2b_teams", []))
        b2b_types = b2b_info.get("team_b2b_type", {})
        b2b_by_date = b2b_info.get("team_b2b_by_date", {})
    else:
        b2b_set = set(b2b_info or [])
        b2b_types = {}
        b2b_by_date = {}

    rotation_cache = {}
    scope_cache = {}
    groups: Dict[Tuple[str, str, str, float], Dict[str, Any]] = {}
    for p in props:
        raw_key = (
            p.get("match_key", ""),
            normalize_name(p.get("player", "")),
            p.get("market", ""),
            float(p.get("line") or 0.0),
        )
        funnel.capture(raw_key, p.get("bookmaker", "?"))
        if p.get("schedule_conflict"):
            funnel.reject(raw_key,"schedule_conflict")
            continue
        if p.get("is_live"):
            funnel.live_skipped += 1
            funnel.reject(raw_key, "live")
            continue
        if p.get("duplicate_conflict"):
            funnel.reject(raw_key, "duplicate_conflict:" + str(p.get("duplicate_conflict")))
            continue
        identity_status = str(p.get("identity_status") or "").strip().lower()
        if p.get("identity_eligible") is False or (
            identity_status and identity_status != "verified"
        ):
            identity_reason = str(p.get("identity_reason") or identity_status or "identity_unverified")
            funnel.reject(raw_key, f"identity_{identity_status or 'unknown'}:{identity_reason}")
            continue
        matched_key, _entry = _resolve_exact_player_entry(player_stats, p.get("player", ""))
        if not matched_key:
            funnel.reject(raw_key, "no_stats_match")
            funnel.add_unmatched(p.get("player", ""), p.get("bookmaker", "?"))
            continue
        funnel.mark("matched", raw_key)
        group_key = (p.get("match_key", ""), matched_key, p.get("market", ""), float(p.get("line") or 0.0))
        group = groups.setdefault(group_key, {"entries": [], "keys": set()})
        group["entries"].append(p)
        group["keys"].add(raw_key)

    evaluated_items: List[Dict[str, Any]] = []
    group_status: Dict[Tuple[str, str, str, float], Dict[str, Any]] = {}

    for group_key, group in groups.items():
        mkey, pnorm, stat_key, line = group_key
        keys = group["keys"]
        entries = group["entries"]
        sample_e = entries[0]
        pstat = player_stats.get(pnorm)
        season_val = _get_stat_value(pstat.get("season") if pstat else None, stat_key)
        if not pstat or season_val is None or season_val <= 0:
            for key in keys:
                funnel.reject(key, "no_player_stat")
            continue

        if mkey not in scope_cache:scope_cache[mkey]=scoped_injuries(injuries or {},mkey)
        game_injuries=scope_cache[mkey]
        event_lookup=_injury_lookup(game_injuries)
        inj_info = event_lookup.get(pnorm) or event_lookup.get(_canonical_key(sample_e.get("player", "")))
        status = (inj_info or {}).get("status", "").upper()
        if status in ("OUT", "DOUBTFUL"):
            for key in keys:
                funnel.reject(key, "player_out")
            continue

        logs = pstat.get("game_logs", {}).get(stat_key) or []
        if len(logs) < config.MIN_GAME_LOGS:
            for key in keys:
                funnel.reject(key, "insufficient_game_logs")
            continue
        for key in keys:
            funnel.mark("game_logs", key)

        novig_overs, novig_unders, vigs = [], [], []
        over_implied: List[float] = []
        under_implied: List[float] = []
        best_over = {"odds": 0.0, "book": ""}
        best_under = {"odds": 0.0, "book": ""}
        for e in entries:
            ov = e.get("over_odds")
            un = e.get("under_odds")
            if ov and ov > best_over["odds"]:
                best_over = {"odds": float(ov), "book": e.get("bookmaker", "")}
            if un and un > best_under["odds"]:
                best_under = {"odds": float(un), "book": e.get("bookmaker", "")}
            if ov:
                over_implied.append(implied_prob(float(ov)))
            if un:
                under_implied.append(implied_prob(float(un)))
            if ov and un:
                ov_f, un_f = float(ov), float(un)
                po, pu = remove_vig_two_way(ov_f, un_f)
                novig_overs.append(po)
                novig_unders.append(pu)
                vigs.append(max(0.0, implied_prob(ov_f) + implied_prob(un_f) - 1.0))

        one_sided = False
        raw_implied_over = float(np.mean(over_implied)) if over_implied else None
        raw_implied_under = float(np.mean(under_implied)) if under_implied else None
        # config.ONE_SIDED_MARGIN is currently inert: it only initialized the
        # avg_vig fallback when there were no paired books, and that branch is
        # overwritten to 0.0 below. Kept untouched for config compatibility.
        avg_vig = float(np.mean(vigs)) if vigs else config.ONE_SIDED_MARGIN
        if not novig_overs:
            if not config.ALLOW_ONE_SIDED_PROPS or not (over_implied or under_implied):
                for key in keys:
                    funnel.reject(key, "no_two_way_market")
                continue
            one_sided = True
            if over_implied:
                raw_implied = float(np.mean(over_implied))
                # Sin precio contrario no se conoce el margen real: se conserva
                # la implícita cruda acotada como ancla OBSERVACIONAL (sin margen
                # inventado y sin aplicar ONE_SIDED_MARGIN * 0.5). Su probabilidad
                # y EV son diagnósticos condicionados a esa ancla, no una
                # probabilidad justa. No cambiar este cálculo en Fase 19.
                p_mkt_over = max(
                    0.03,
                    min(0.95, raw_implied),
                )
            else:
                p_mkt_over = 0.0
            p_mkt_under = max(0.03,min(0.97,float(np.mean(under_implied)))) if under_implied else 0.0
            avg_vig = 0.0  # Unknown without the opposing price; never invent a fair market probability.
        else:
            p_mkt_over = float(np.mean(novig_overs))
            p_mkt_under = float(np.mean(novig_unders))
        n_books = len({e.get("bookmaker") for e in entries if e.get("bookmaker")})

        recent_proj, blend_info = _recent_projection(pstat, stat_key)
        decomp = project_minutes_and_rate(pstat, stat_key, recent_proj)
        proj = float(decomp["base_projection"])
        if proj <= 0:
            for key in keys:
                funnel.reject(key, "projection_zero")
            continue
        base_proj = proj
        for key in keys:
            funnel.mark("projection", key)

        gp_l10 = int(pstat.get("gp_l10") or 0)
        gp_l5 = int(pstat.get("gp_l5") or 0)
        is_low_sample = (0 < gp_l5 <= 2) or (0 < gp_l10 <= 4) or (gp_l10 == 0 and pstat.get("gp", 0) < 8)
        warnings: List[str] = []
        if is_low_sample:
            warnings.append(f"Regreso/muestra baja ({gp_l5}/5, {gp_l10}/10 juegos recientes)")

        date_key = str(mkey).rsplit("_", 1)[-1]
        rfi = _detect_return_from_injury(pstat, status, event_date_str=date_key)
        if rfi["flagged"]:
            warnings.append("Posible regreso de lesión / restricción de minutos (" + ", ".join(rfi["reasons"]) + ")")

        min_cv, min_volatile = _minutes_volatility_cv(pstat)
        vol_scale = 1.0
        if min_volatile:
            vol_scale = min(1.25, 1.0 + 0.50 * (min_cv - config.MINUTES_VOLATILITY_CV))
            warnings.append(f"Minutos volátiles (CV {min_cv * 100:.0f}%)")

        min_s = float(pstat.get("min_season") or 0.0)
        min_l10 = float(pstat.get("min_l10") if pstat.get("min_l10") is not None else min_s)
        min_l5 = float(pstat.get("min_l5") if pstat.get("min_l5") is not None else min_l10)
        min_tag = ""
        if min_s > 0 and gp_l5 >= 3 and min_l5 < min_s * 0.85:
            min_tag = " 📉(bajando)"
        elif min_s > 0 and gp_l5 >= 3 and min_l5 > min_s * 1.12:
            min_tag = " 📈(en alza)"
        min_summary = f"Min: Temp {min_s:.1f} | L10 {min_l10:.1f} ({gp_l10}j) | L5 {min_l5:.1f} ({gp_l5}j){min_tag}"

        player_team = pstat.get("team", "")
        identity_team = str(sample_e.get("identity_player_team") or "").strip().upper()
        if identity_team and player_team and identity_team != str(player_team).strip().upper():
            for key in keys:
                funnel.reject(key, "identity_contradictory:player_team_changed")
            continue
        opp_team = ""
        is_home = False
        if player_team and player_team == sample_e.get("home_abbr"):
            opp_team = sample_e.get("away_abbr", "")
            is_home = True
        elif player_team and player_team == sample_e.get("away_abbr"):
            opp_team = sample_e.get("home_abbr", "")
        if player_team not in (sample_e.get("home_abbr"), sample_e.get("away_abbr")):
            for key in keys:
                funnel.reject(key, "team_mismatch")
            continue
        spread = float(sample_e.get("spread") or sample_e.get("home_spread") or 0.0)
        eff_minutes = min_l5 or min_s or 30.0

        player_pos = pstat.get("position") or (player_std or {}).get(pnorm, {}).get("position") or "SF"
        rotation_key=(mkey,pnorm,stat_key)
        if rotation_key not in rotation_cache:
            rotation_cache[rotation_key]=build_rotation_context(pstat,stat_key,player_stats,game_injuries,mkey,float(decomp["expected_minutes"]))
        rotation=rotation_cache[rotation_key]
        injury_bump={"bump":rotation["multiplier"],"freed_minutes":rotation["missing_minutes"],"contributors":rotation["absences"]}
        proj *= rotation["multiplier"]
        decomp=dict(decomp,expected_minutes=rotation["expected_minutes"],
            rate_per_min=round(float(decomp["rate_per_min"])*rotation["rate_multiplier"],4),
            rate_per_36=round(float(decomp["rate_per_36"])*rotation["rate_multiplier"],2))
        relevant=[a for a in rotation["absences"] if a["new_missing_minutes"]>0]
        injuries_summary=("Bajas "+str(player_team)+": "+", ".join(a["player"]+" ("+a["status"]+")" for a in relevant[:4])) if relevant else "Sin bajas nuevas respecto a la muestra reciente"
        if rotation["needs_review"]:warnings.append(rotation["reason"])
        if rotation.get("advisory_note"):warnings.append(rotation["advisory_note"])
        form=recent_form(pstat,stat_key,line,date_key)

        if status in ("QUESTIONABLE", "GTD", "GAME TIME DECISION", "DAY-TO-DAY"):
            injuries_summary = f"⚠️ Jugador {status} · {injuries_summary}"

        matchup = {"multiplier": 1.0}
        rival_def_txt = ""
        opp_stat_factor = 1.0
        opp_stat_label = ""
        if opp_team and opp_team in team_metrics:
            opp_pace = team_metrics[opp_team].get("pace", LEAGUE_AVG_PACE)
            opp_def = team_metrics[opp_team].get("def_rtg", LEAGUE_AVG_DEFRTG)
            matchup = compute_matchup_adjustment(
                stat_key, player_pos, opp_pace, opp_def, is_home, spread, player_minutes=eff_minutes
            )
            opp_stat_factor, opp_stat_label = compute_opponent_stat_factor(stat_key, team_metrics[opp_team])
            # Combinar matchup general con perfil defensivo especifico de la stat
            combined_matchup = matchup["multiplier"] * (0.5 + 0.5 * opp_stat_factor)
            proj *= combined_matchup
            matchup["opp_stat_factor"] = opp_stat_factor
            matchup["multiplier_with_profile"] = round(combined_matchup, 4)
            if opp_def >= LEAGUE_AVG_DEFRTG + 2.5:
                rival_def_txt = f"Rival {opp_team} defensa floja ({opp_def:.1f})"
            elif opp_def <= LEAGUE_AVG_DEFRTG - 2.5:
                rival_def_txt = f"Rival {opp_team} defensa dura ({opp_def:.1f})"
            else:
                rival_def_txt = f"Rival {opp_team} defensa media ({opp_def:.1f})"
            if opp_stat_label:
                rival_def_txt += f" · {opp_stat_label}"

        self_b2b_type = b2b_types.get(player_team, "b2b" if player_team in b2b_set else "none")
        opp_b2b_type = b2b_types.get(opp_team, "b2b" if opp_team in b2b_set else "none")
        date_types = b2b_by_date.get(date_key)
        if date_types:
            self_b2b_type = date_types.get(player_team, self_b2b_type)
            opp_b2b_type = date_types.get(opp_team, opp_b2b_type)
        b2b_factor = 1.0
        if self_b2b_type == "b2b":
            # B2B visitante penaliza mas que B2B en casa (fatiga de viaje NBA).
            b2b_factor = 0.965 if is_home else 0.945
            proj *= b2b_factor
            b2b_summary = f"⚠️ {player_team} en B2B ({'local' if is_home else 'visita'})"
        elif self_b2b_type == "3in4":
            b2b_factor = 0.975
            proj *= b2b_factor
            b2b_summary = f"⚠️ {player_team} en 3 de 4"
        elif rfi["is_4in6"]:
            b2b_factor = 0.980
            proj *= b2b_factor
            b2b_summary = f"⚠️ {player_team} en 4 de 6"
        elif opp_b2b_type == "b2b":
            b2b_factor = 1.025
            proj *= b2b_factor
            b2b_summary = f"✅ Descansado (Rival {opp_team} en B2B)"
        else:
            b2b_summary = "✅ Descansado (sin B2B)"

        total_adjustment = proj / max(base_proj, 1e-6)
        cap_low = 1.0 - config.MAX_TOTAL_ADJUSTMENT
        # Solo un rol realmente elevado por bajas de estrellas puede superar el
        # tope estadistico habitual.
        cap_high = 1.0 + (config.MAX_STAR_ABSENCE_ADJUSTMENT
                          if rotation.get("role_elevation") == "high"
                          else config.MAX_TOTAL_ADJUSTMENT)
        capped = False
        raw_adjustment = total_adjustment
        if total_adjustment < cap_low or total_adjustment > cap_high:
            proj = base_proj * max(cap_low, min(cap_high, total_adjustment))
            capped = True
            warnings.append(
                f"Ajuste total limitado a {cap_high - 1.0:.0%} "
                f"(bruto {(total_adjustment - 1.0) * 100:+.1f}%)"
            )
            total_adjustment = proj / max(base_proj, 1e-6)

        # Consistency: expected_minutes * rate_per_min must reproduce the final
        # projection after matchup, B2B and the total-adjustment cap.
        exp_minutes = float(decomp.get("expected_minutes") or 0.0)
        if exp_minutes > 0.0:
            decomp = dict(
                decomp,
                rate_per_min=round(proj / exp_minutes, 4),
                rate_per_36=round(proj / exp_minutes * 36.0, 2),
            )

        if proj <= 0:
            for key in keys:
                funnel.reject(key, "projection_zero")
            continue

        std, std_source, std_n = get_stat_std(player_stats, pnorm, stat_key, player_std)
        if rotation["major_change"]:std *= 1.20
        samples = pstat.get("game_logs", {}).get(stat_key)
        dist_extra = dict(decomp.get("dist_extra") or {})
        if stat_key == "player_threes" and float(dist_extra.get("expected_3pa") or 0.0) > 0:
            dist_extra["expected_3pa"] = max(0.1, float(dist_extra["expected_3pa"]) * total_adjustment)
        market_registry=((model_registry or {}).get("markets") or {}).get(stat_key) or {}
        active_weights=market_registry.get("active_weights") or {"current":1.0}
        if market_registry.get("ensemble_promoted"):
            dist_extra["ensemble_weights"]=active_weights
            dist_extra["ensemble_samples"]=samples
        dist = over_under_probability(stat_key, proj, std, line, samples=samples, extra=dist_extra)
        p_stat_over, p_stat_under = dist["p_over"], dist["p_under"]
        p_push = float(dist.get("p_push") or 0.0)

        w_stat_base = _stat_weight(
            stat_key,
            max(1, n_books),
            is_low_sample,
            gp=int(pstat.get("gp") or 0),
            minutes_cv=min_cv,
            return_from_injury=rfi["flagged"],
        )
        market_es = PROP_LABELS_ES.get(stat_key, stat_key)
        n_eff = _kish_effective_n(
            int(pstat.get("gp") or 0),
            gp_l10,
            gp_l5,
            blend_info,
            fallback_n=float(std_n or gp_l10 or 5),
        )
        df_std = float(max(3, int(std_n or len(logs) or 5)) + config.STD_SHRINK_K)
        line_label = str(sample_e.get("line_label") or f"{line:g}")
        if one_sided:
            warnings.append("Mercado unilateral, solo observación: falta cuota opuesta; la implícita no es una probabilidad sin margen")

        candidates: List[Dict[str, Any]] = []
        for side_code, side_label, p_stat, p_mkt, best in [
            ("over", "Más de", p_stat_over, p_mkt_over, best_over),
            ("under", "Menos de", p_stat_under, p_mkt_under, best_under),
        ]:
            odds = float(best.get("odds") or 0.0)
            if odds <= 1.05 or p_mkt <= 0.0:
                continue

            # Teoria de juegos: atenuacion por seleccion adversa si el modelo
            # discrepa en exceso del mercado Power no-vig.
            w_eff, mkt_gap, adv_risk = _adverse_selection_weight(
                w_stat_base,
                p_stat,
                p_mkt,
                side=side_code,
                over_hits_l5=int(form.get("over_hits_l5") or 0),
                streak=int(form.get("over_streak") or 0),
                proj=proj,
                line=line,
            )
            p_final = blend_log_odds(p_stat, p_mkt, w_eff)
            ev = (1.0 - p_push) * ((p_final * odds) - 1.0)
            tier = classify_tier(p_final, odds, ev)
            anchor_kind = ONE_SIDED_ANCHOR_KIND if one_sided else TWO_WAY_ANCHOR_KIND
            raw_market_implied = raw_implied_over if side_code == "over" else raw_implied_under
            payload_contract_fields = {
                "payload_contract_version": PAYLOAD_CONTRACT_VERSION,
                "anchor_kind": anchor_kind,
                "raw_market_implied_probability": raw_market_implied,
                "raw_market_implied_prob_pct": (
                    round(float(raw_market_implied) * 100.0, 2) if raw_market_implied is not None else None
                ),
                "p_stat_over_full_precision": float(p_stat_over),
                "p_stat_under_full_precision": float(p_stat_under),
                "p_market_over_full_precision": float(p_mkt_over),
                "p_market_under_full_precision": float(p_mkt_under),
                "w_base_full_precision": float(w_stat_base),
                "w_eff_full_precision": float(w_eff),
                "push_probability_full_precision": float(p_push),
                "projection_full_precision": float(proj),
                "std_full_precision": float(std),
                "n_books": int(n_books),
            }
            audit=funnel.candidate(dict(match_key=mkey,player=sample_e["player"],market=stat_key,
                line=line,line_label=line_label,side=side_code,odds=round(odds,3),bookmaker=best["book"],
                projection=round(proj,2),prob_pct=round(p_final*100,1),
                raw_probability=round(float(p_stat),6),calibrated_probability=round(float(p_final),6),
                stats_prob_pct=round(float(p_stat)*100,1),market_prob_pct=round(float(p_mkt)*100,1),
                ev_pct=round(ev*100,2),**payload_contract_fields,
                recent_form=form,rotation_review=rotation["needs_review"],
                rotation_advisory=rotation.get("advisory_note") or "",
                rotation_reason=rotation["reason"],reason="below_threshold" if not tier else "evaluating",
                identity_status=identity_status or "verified_by_exact_roster",
                identity_reason=sample_e.get("identity_reason"),
                identity_evidence=sample_e.get("identity_evidence") or {},
                identity_player_team=sample_e.get("identity_player_team") or player_team,
                identity_player_id=sample_e.get("identity_player_id") or pstat.get("player_id"),
                canonical_offer_id=sample_e.get("canonical_offer_id"),
                source_row_indexes=list(sample_e.get("source_row_indexes") or []),
                source_rows=list(sample_e.get("source_rows") or []),
                rules_signature=sample_e.get("rules_signature"),
                duplicate_group_size=sample_e.get("duplicate_group_size")))
            if not tier:
                continue

            # Politica asimetrica: un Overs de beneficiario con bajas confirmadas
            # lleva advertencia, no bloqueo ciego; el Under del mismo contexto si
            # se bloquea porque el rol del jugador va a crecer.
            over_advisory_ok=bool(side_code=="over" and proj>line
                and rotation.get("advisory_beneficiary") and not rotation.get("hard_uncertain"))
            under_role_block=bool(side_code=="under" and rotation.get("major_change")
                and rotation.get("advisory_beneficiary"))
            rotation_blocks_side=bool((rotation["needs_review"] and not over_advisory_ok) or under_role_block)
            forced_review = rotation_blocks_side or status in ("QUESTIONABLE", "GTD", "GAME TIME DECISION", "DAY-TO-DAY")
            side_warnings: List[str] = []
            boot = bootstrap_edge(
                stat_key,
                proj,
                std,
                line,
                p_mkt,
                w_eff,
                odds,
                n_eff,
                side=side_code,
                samples=samples,
                df_std=df_std,
                volatility_scale=vol_scale,
                dist_extra=dist_extra,
            )
            hit_stats = compute_hit_stats(samples or [], line, side=side_code)
            se_edge = boot["edge_se"]
            if one_sided:
                audit["unpaired_market"] = True
                # No paired quote means no fair market anchor, regardless of streak.
                tier = "C"
                forced_review = True
            if rfi["hard_over_block"] and side_code == "over":
                forced_review = True
                side_warnings.append("Over bloqueado en revisión: regreso de lesión / duda física")
            if adv_risk:
                side_warnings.append(
                    f"Discrepancia extrema modelo vs mercado ({mkt_gap * 100:.0f} pp): confirmar rotación/lesión"
                )
            if abs(spread) > 8.0 and eff_minutes < 24.0 and side_code == "under":
                side_warnings.append("Riesgo garbage time en blowout para Under de suplente")

            if tier == "A" and (is_low_sample or rfi["flagged"]):
                tier = "B"

            ev_shrunk = max(0.0, ev - config.EV_SHRINKAGE_Z * se_edge)
            needs_review = forced_review or bool(ev < config.K_EDGE * se_edge) or boot["edge_p05"] <= 0
            audit.update(reason=(
                "rotation_uncertain" if rotation_blocks_side
                else "one_sided" if one_sided and needs_review
                else "edge_within_noise" if needs_review
                else "qualified"
            ),tier=tier,edge_se_pct=round(se_edge*100,2))
            if needs_review and tier == "A":
                tier = "B"
            u_factor = kelly_uncertainty_haircut(ev, se_edge)

            # Confluencia cross-book (line shopping + modelo)
            book_edge_pct = round(((odds * p_mkt) - 1.0) * 100.0, 2) if n_books >= 2 else 0.0
            confluence = "DOUBLE_CONFLUENCE" if (n_books >= 2 and book_edge_pct > 0.0) else "MODEL_ONLY"
            alpha_score = compute_alpha_score(
                ev_shrunk=ev_shrunk,
                ev_raw=ev,
                se_edge=se_edge,
                wilson_lb_pct=hit_stats["wilson_lb_pct"],
                double_confluence=(confluence == "DOUBLE_CONFLUENCE"),
                adverse_selection_risk=adv_risk,
                return_from_injury=rfi["flagged"],
                minutes_cv=min_cv,
            )

            candidates.append(
                {
                    "group_key": group_key,
                    "keys": keys,
                    "mkey": mkey,
                    "pnorm": pnorm,
                    "stat_key": stat_key,
                    "line": line,
                    "line_label": line_label,
                    "sample_e": sample_e,
                    "pstat": pstat,
                    "side_code": side_code,
                    "side": side_label,
                    "p_stat": p_stat,
                    "p_mkt": p_mkt,
                    "p_push": p_push,
                    "best": best,
                    "odds": odds,
                    "p_final": p_final,
                    "ev": ev,
                    "ev_shrunk": ev_shrunk,
                    "boot": boot,
                    "hit_stats": hit_stats,
                    "se_edge": se_edge,
                    "u_factor": u_factor,
                    "needs_review": needs_review,
                    "tier": tier,
                    "one_sided": one_sided,
                    "avg_vig": avg_vig,
                    "w_stat": w_eff,
                    "w_stat_base": w_stat_base,
                    "payload_contract_fields": payload_contract_fields,
                    "market_gap_pp": round(mkt_gap * 100.0, 1),
                    "adverse_selection_risk": adv_risk,
                    "return_from_injury": rfi["flagged"],
                    "minutes_cv": min_cv,
                    "book_edge_pct": book_edge_pct,
                    "signal_confluence": confluence,
                    "alpha_score": alpha_score,
                    "decomp": decomp,
                    "model_weights": active_weights,
                    "ensemble_promoted": market_registry.get("ensemble_promoted",False),
                    "opp_stat_factor": opp_stat_factor,
                    "opp_stat_label": opp_stat_label,
                    "market_es": market_es,
                    "base_proj": base_proj,
                    "proj": proj,
                    "gp_l10": gp_l10,
                    "gp_l5": gp_l5,
                    "min_summary": min_summary,
                    "b2b_summary": b2b_summary,
                    "self_b2b_type": self_b2b_type,
                    "opp_b2b_type": opp_b2b_type,
                    "b2b_factor": b2b_factor,
                    "injuries_summary": injuries_summary,
                    "rival_def_txt": rival_def_txt,
                    "warnings": warnings + side_warnings,
                    "is_home": is_home,
                    "player_team": player_team,
                    "player_id": pstat.get("player_id"),
                    "identity_status": identity_status or "verified_by_exact_roster",
                    "identity_reason": sample_e.get("identity_reason"),
                    "identity_evidence": sample_e.get("identity_evidence") or {},
                    "canonical_offer_id": sample_e.get("canonical_offer_id"),
                    "source_row_indexes": list(sample_e.get("source_row_indexes") or []),
                    "source_rows": list(sample_e.get("source_rows") or []),
                    "rules_signature": sample_e.get("rules_signature"),
                    "duplicate_group_size": sample_e.get("duplicate_group_size"),
                    "opp_team": opp_team,
                    "player_pos": player_pos,
                    "spread": spread,
                    "std": std,
                    "std_source": std_source,
                    "std_n": std_n,
                    "dist": dist,
                    "blend_info": blend_info,
                    "rotation_context": rotation,
                    "recent_form": form,
                    "injury_bump": injury_bump,
                    "matchup": matchup,
                    "total_adjustment": total_adjustment,
                    "raw_adjustment": raw_adjustment,
                    "capped": capped,
                }
            )

        if not candidates:
            for key in keys:
                funnel.reject(key, "no_tier")
            continue
        if max(c["ev"] for c in candidates) <= 0:
            for key in keys:
                funnel.reject(key, "edge_non_positive")
            continue
        for key in keys:
            funnel.mark("edge_positive", key)
        if any(c["ev"] > config.K_EDGE * c["se_edge"] for c in candidates):
            for key in keys:
                funnel.mark("edge_significant", key)
        for key in keys:
            funnel.mark("tier", key)

        group_status[group_key] = {"keys": keys, "bettable_accepted": 0, "risk_reason": ""}
        evaluated_items.extend(candidates)

    # Prioridad cuantitativa: significativos primero, luego Tier A->B->C, luego confluencia y EV*.
    evaluated_items.sort(
        key=lambda c: (
            1 if c["needs_review"] else 0,
            _TIER_ORDER.get(c["tier"], 9),
            -c["alpha_score"],
            -c["ev_shrunk"],
            -c["ev"],
            -c["p_final"],
        )
    )

    picks: List[Dict[str, Any]] = []
    for cand in evaluated_items:
        gstate = group_status[cand["group_key"]]
        tier = cand["tier"]
        needs_review = cand["needs_review"]
        ev = cand["ev"]
        se_edge = cand["se_edge"]
        u_factor = cand["u_factor"]
        fraction = config.KELLY_FRACTIONS.get(tier, 0.03)
        raw_cop, kelly_pct = kelly_raw_cop(
            cand["p_final"],
            cand["odds"],
            bankroll_cop,
            fraction=fraction,
            uncertainty_factor=u_factor,
        )
        min_bankroll_needed = int(math.ceil(config.MIN_STAKE_COP / kelly_pct)) if kelly_pct > 1e-6 else 0

        if cand.get("one_sided") or (needs_review and config.BLOCK_NEEDS_REVIEW_STAKE):
            # A one-sided signal is NEVER executable in the engine, regardless
            # of BLOCK_NEEDS_REVIEW_STAKE: its market anchor is observational
            # (raw implied without a known margin). Manual user registration in
            # api/server.py (risk_override / no linked prediction) is untouched.
            stake = 0
            bettable = False
            signal_status = "REVIEW_BLOCKED"
            gstate["risk_reason"] = gstate["risk_reason"] or (
                "one_sided_market" if cand.get("one_sided") else "needs_review"
            )
        else:
            stake = kelly_stake_cop(
                cand["p_final"],
                cand["odds"],
                bankroll_cop,
                fraction=fraction,
                uncertainty_factor=u_factor,
            )
            if stake <= 0:
                # v3.4.0: NO borramos una senal estadisticamente valida de Tier A/B/C
                # solo porque el bankroll de 30.000 COP de un Kelly de e.g. $320 < $500.
                # Se conserva como PAPER_SIGNAL con stake=$0 (sin forzar 500 COP).
                bettable = False
                signal_status = "PAPER_SIGNAL"
                gstate["risk_reason"] = gstate["risk_reason"] or "kelly_below_min"
            else:
                remaining = _risk_remaining(risk_context, cand["pnorm"], cand["stat_key"])
                stake = _cap_stake_by_risk(stake, remaining)
                if stake <= 0:
                    bettable = False
                    signal_status = "PAPER_SIGNAL"
                    gstate["risk_reason"] = gstate["risk_reason"] or (
                        "exposure_limit" if remaining is not None else "kelly_below_min"
                    )
                else:
                    bettable = True
                    signal_status = "BETTABLE"
                    gstate["bettable_accepted"] += 1

        pick_warnings = list(cand["warnings"])
        if needs_review:
            if ev < config.K_EDGE * se_edge:
                pick_warnings.append(
                    f"Edge dentro del ruido (EV {ev*100:.1f}% < {config.K_EDGE:.1f}×SE {se_edge*100:.1f}%)"
                )
            if not bettable:
                pick_warnings.append("Stake bloqueado ($0 COP): solo revisión")
            funnel.needs_review += 1
        elif signal_status == "PAPER_SIGNAL" and gstate["risk_reason"] == "exposure_limit":
            pick_warnings.append("Cupo de exposición diaria/jugador agotado en capa de ejecución")
        if ev > 0.12:
            pick_warnings.append("EV alto: confirmar titularidad/rotación antes de apostar")

        sample_e = cand["sample_e"]
        pstat = cand["pstat"]
        stat_key = cand["stat_key"]
        odds = cand["odds"]
        boot = cand["boot"]

        l10_val = _get_stat_value(pstat.get("l10"), stat_key)
        l5_val = _get_stat_value(pstat.get("l5"), stat_key)
        season_val = _get_stat_value(pstat.get("season"), stat_key)
        disp_line_label = (
            f"{cand['line']:g}"
            if (cand["side_code"] == "under" and str(cand["line_label"]).endswith("+"))
            else cand["line_label"]
        )
        ctx_splits = extract_context_splits(pstat, stat_key, cand["is_home"], cand["opp_team"])

        picks.append(
            {
                "kind": "prop",
                "tier": tier,
                "bettable": bettable,
                "alpha_valid": not needs_review,
                "alpha_score": cand["alpha_score"],
                "signal_status": signal_status,
                "kelly_pct": round(kelly_pct * 100.0, 2) if not needs_review else 0.0,
                "units": round((kelly_pct / max(1e-6, config.MAX_STAKE_PCT)), 2) if not needs_review else 0.0,
                "kelly_raw_cop": int(round(raw_cop)) if not needs_review else 0,
                "min_bankroll_for_min_stake_cop": min_bankroll_needed if not needs_review else 0,
                "expected_minutes": cand["decomp"]["expected_minutes"],
                "rate_per_min": cand["decomp"]["rate_per_min"],
                "rate_per_36": cand["decomp"]["rate_per_36"],
                "projection_method": cand["decomp"]["method"],
                "model_weights": cand["model_weights"],
                "ensemble_promoted": cand["ensemble_promoted"],
                "opportunity_signal": cand["decomp"]["opportunity_signal"],
                "opp_stat_factor": cand["opp_stat_factor"],
                "opp_stat_label": cand["opp_stat_label"],
                "side": cand["side_code"],
                "match_key": cand["mkey"],
                "match_name": sample_e.get("match_name", ""),
                "start_time": sample_e.get("start_time", ""),
                "bookmaker": cand["best"]["book"],
                "market": cand["market_es"],
                "market_code": stat_key,
                "selection": f"{sample_e['player']} — {cand['side']} {disp_line_label} {cand['market_es']}",
                "player": sample_e["player"],
                "canonical_player": canonical_player(sample_e["player"]),
                "player_id": pstat.get("player_id"),
                "team": cand["player_team"],
                "identity_status": cand["identity_status"],
                "identity_reason": cand["identity_reason"],
                "identity_evidence": cand["identity_evidence"],
                "source_refs": {
                    "canonical_offer_id": cand["canonical_offer_id"],
                    "source_row_indexes": cand["source_row_indexes"],
                    "source_rows": cand["source_rows"],
                    "rules_signature": cand["rules_signature"],
                    "duplicate_group_size": cand["duplicate_group_size"],
                },
                "position": cand["player_pos"],
                "line": cand["line"],
                "line_label": disp_line_label,
                "context_splits": ctx_splits,
                "market_style": "one_sided" if cand["one_sided"] else "two_way",
                "devig_method": "unpaired_implied_anchor" if cand["one_sided"] else "power",
                "market_vig_pct": round(cand["avg_vig"] * 100, 2),
                "one_sided_margin": 0.0,
                **cand["payload_contract_fields"],
                "anchor_note": (
                    "observational_implied_no_margin: la implícita cruda acotada es un ancla sin margen conocido; "
                    "probabilidad y EV son diagnósticos condicionados a esa ancla, no probabilidades justas"
                    if cand["one_sided"] else "power_no_vig_two_way: M0 Power sin margen de dos lados"
                ),
                "odds": round(odds, 3),
                "implied_prob_pct": round(implied_prob(odds) * 100, 1),
                "market_prob_pct": round(cand["p_mkt"] * 100, 1),
                "stats_prob_pct": round(cand["p_stat"] * 100, 1),
                "est_prob_pct": round(cand["p_final"] * 100, 1),
                "model_probability": cand["p_final"],
                "market_probability": cand["p_mkt"],
                "push_probability": cand["p_push"],
                "ev_pct": round(ev * 100, 2),
                "ev_shrunk_pct": round(cand["ev_shrunk"] * 100, 2),
                "edge_pct": round(ev * 100, 2),
                "edge_se_pct": round(se_edge * 100, 2),
                "edge_p05_pct": round(boot["edge_p05"] * 100, 2),
                "edge_p95_pct": round(boot["edge_p95"] * 100, 2),
                "kelly_uncertainty_factor": round(u_factor, 3),
                "needs_review": needs_review,
                "return_from_injury": cand["return_from_injury"],
                "adverse_selection_risk": cand["adverse_selection_risk"],
                "market_gap_pp": cand["market_gap_pp"],
                "minutes_cv": cand["minutes_cv"],
                "book_edge_pct": cand["book_edge_pct"],
                "signal_confluence": cand["signal_confluence"],
                "base_projection": round(cand["base_proj"], 2),
                "projection": round(cand["proj"], 2),
                "avg_season": round(season_val if season_val is not None else 0.0, 2),
                "avg_l10": round(l10_val if l10_val is not None else 0.0, 2),
                "avg_l5": round(l5_val if l5_val is not None else 0.0, 2),
                "hit_rate_l15_pct": cand["hit_stats"]["hit_rate_pct"],
                "hit_rate_l5_pct": cand["hit_stats"]["hit_rate_l5_pct"],
                "hits_l15": cand["hit_stats"]["hits"],
                "games_l15": cand["hit_stats"]["non_push_games"],
                "wilson_lb_pct": cand["hit_stats"]["wilson_lb_pct"],
                "streak": cand["hit_stats"]["streak"],
                "recent_hits": cand["hit_stats"]["recent_hits"],
                "gp_l10": cand["gp_l10"],
                "gp_l5": cand["gp_l5"],
                "min_summary": cand["min_summary"],
                "b2b_summary": cand["b2b_summary"],
                "b2b_type": cand["self_b2b_type"],
                "b2b_adj_pct": round((cand["b2b_factor"] - 1.0) * 100, 2),
                "external_context": sample_e.get("external_context",{}),
                "schedule_verification": sample_e.get("schedule_verification",{}),
                "rotation_context": cand["rotation_context"],
                "recent_form": cand["recent_form"],
                "injuries_summary": cand["injuries_summary"],
                "rival_def": cand["rival_def_txt"],
                "warnings": pick_warnings,
                "is_b2b": cand["self_b2b_type"] == "b2b",
                "opp_b2b": cand["opp_b2b_type"] == "b2b",
                "is_home": cand["is_home"],
                "opponent": cand["opp_team"],
                "spread": cand["spread"],
                "std": round(cand["std"], 2),
                "std_source": cand["std_source"],
                "std_n": cand["std_n"],
                "distribution": cand["dist"].get("family"),
                "push_prob_pct": round(cand["p_push"] * 100, 2),
                "stat_weight": round(cand["w_stat"], 3),
                "blend": cand["blend_info"],
                "injury_bump_pct": round((cand["injury_bump"]["bump"] - 1.0) * 100, 2),
                "matchup_adj_pct": round((cand["matchup"].get("multiplier", 1.0) - 1.0) * 100, 2),
                "total_adjustment_pct": round((cand["total_adjustment"] - 1.0) * 100, 2),
                "raw_adjustment_pct": round((cand["raw_adjustment"] - 1.0) * 100, 2),
                "adjustment_capped": cand["capped"],
                "payout": _payout_summary(odds, stake),
            }
        )
        if stake > 0:
            _consume_risk(risk_context, cand["pnorm"], stat_key, stake)

    for gstate in group_status.values():
        if gstate["bettable_accepted"]:
            for key in gstate["keys"]:
                funnel.mark("risk", key)
                funnel.mark("final", key)
        else:
            for key in gstate["keys"]:
                funnel.reject(key, gstate["risk_reason"] or "kelly_below_min")

    return picks


def evaluate_game_markets(
    markets: List[Dict[str, Any]],
    team_metrics: Dict[str, Dict[str, float]],
    b2b_info: Any,
    injuries: Dict[str, Any],
    bankroll_cop: float,
) -> List[Dict[str, Any]]:
    if not config.ENABLE_GAME_PICKS:
        return []
    if isinstance(b2b_info, dict):
        b2b_set = set(b2b_info.get("b2b_teams", []))
        b2b_types = b2b_info.get("team_b2b_type", {})
        b2b_by_date = b2b_info.get("team_b2b_by_date", {})
    else:
        b2b_set = set(b2b_info or [])
        b2b_types = {}
        b2b_by_date = {}
    inj_by_team = (injuries or {}).get("by_team", {})

    grouped: Dict[Tuple[str, str, str, Optional[float]], List[Dict[str, Any]]] = {}
    for m in markets:
        if m.get("is_live"):
            continue
        key = (m["match_key"], m["market"], m["selection"], m.get("line"))
        grouped.setdefault(key, []).append(m)

    picks: List[Dict[str, Any]] = []
    for (mkey, mkt, sel, line), entries in grouped.items():
        provider_probs = [float(e["provider_prob"]) for e in entries if e.get("provider_prob")]
        if len(entries) < 2 and not provider_probs:
            continue

        best_entry = max(entries, key=lambda x: float(x["odds"]))
        best_odds = float(best_entry["odds"])
        all_odds = [float(e["odds"]) for e in entries]
        p_mkt = float(np.mean(provider_probs)) if provider_probs else min(0.92, implied_prob(float(np.median(all_odds))) * 0.96)
        p_adj = p_mkt
        home_abbr = best_entry.get("home_abbr", "")
        away_abbr = best_entry.get("away_abbr", "")
        b2b_summary = "✅ Sin B2B"
        injuries_summary = "Sin bajas clave reportadas"

        if mkt in ("moneyline", "spread") and sel in (home_abbr, away_abbr):
            opp = away_abbr if sel == home_abbr else home_abbr
            date_types = b2b_by_date.get(str(mkey).rsplit("_", 1)[-1], b2b_types)
            sel_type = date_types.get(sel, "b2b" if sel in b2b_set else "none")
            opp_type = date_types.get(opp, "b2b" if opp in b2b_set else "none")
            if sel_type == "b2b":
                p_adj -= 0.030
                b2b_summary = f"⚠️ {sel} en B2B"
            elif sel_type == "3in4":
                p_adj -= 0.015
                b2b_summary = f"⚠️ {sel} en 3 de 4"
            elif opp_type == "b2b":
                p_adj += 0.025
                b2b_summary = f"✅ {sel} descansado (Rival {opp} en B2B)"
            sel_outs = [x["player"] for x in inj_by_team.get(sel, []) if str(x.get("status", "")).upper() == "OUT"]
            if sel_outs:
                injuries_summary = f"Bajas {sel}: {', '.join(sel_outs[:3])}"
        elif mkt == "total":
            b2b_both = (home_abbr in b2b_set) + (away_abbr in b2b_set)
            if b2b_both >= 1:
                if sel == "Under":
                    p_adj += 0.015 * b2b_both
                else:
                    p_adj -= 0.015 * b2b_both
                b2b_summary = f"⚠️ {b2b_both} equipo(s) en B2B"

        p_final = max(0.05, min(0.92, p_adj))
        ev = (p_final * best_odds) - 1.0
        tier = classify_tier(p_final, best_odds, ev)
        if not tier:
            continue
        stake = kelly_stake_cop(p_final, best_odds, bankroll_cop, fraction=config.KELLY_FRACTIONS.get(tier, 0.03))
        if stake <= 0:
            continue

        mkt_names = {
            "moneyline": "Ganador (ML)",
            "spread": "Hándicap",
            "total": "Total Puntos",
            "team_total": "Total Equipo",
        }
        mkt_label = mkt_names.get(mkt, mkt)
        if mkt == "spread" and line is not None:
            sel_text = f"{sel} {float(line):+.1f} ({mkt_label})"
        elif line is not None:
            sel_text = f"{sel} {line} ({mkt_label})"
        else:
            sel_text = f"{sel} ({mkt_label})"

        picks.append(
            {
                "kind": "game",
                "tier": tier,
                "bettable": False,
                "signal_status": "PAPER_SIGNAL",
                "match_key": mkey,
                "match_name": best_entry["match_name"],
                "start_time": best_entry.get("start_time", ""),
                "bookmaker": best_entry["bookmaker"],
                "market": mkt_label,
                "market_code": mkt,
                "selection": sel_text,
                "line": line,
                "odds": round(best_odds, 3),
                "implied_prob_pct": round(implied_prob(best_odds) * 100, 1),
                "market_prob_pct": round(p_mkt * 100, 1),
                "stats_prob_pct": round(p_final * 100, 1),
                "est_prob_pct": round(p_final * 100, 1),
                "ev_pct": round(ev * 100, 2),
                "ev_shrunk_pct": round(ev * 100, 2),
                "needs_review": False,
                "books_compared": len({e["bookmaker"] for e in entries}),
                "b2b_summary": b2b_summary,
                "injuries_summary": injuries_summary,
                "warnings": [],
                "is_b2b": (home_abbr in b2b_set) or (away_abbr in b2b_set),
                "payout": _payout_summary(best_odds, 0),
            }
        )

    return picks


def _pick_player_key(pick: Dict[str, Any]) -> str:
    if pick.get("canonical_player"):
        return normalize_name(pick["canonical_player"])
    return _canonical_key(pick.get("player", ""))


def build_safe_parlays(
    tier_a_picks: List[Dict[str, Any]],
    bankroll_cop: float,
    risk_context: Optional[Dict[str, Any]] = None,
    *,
    allow_paper_signals: bool = False,
) -> List[Dict[str, Any]]:
    """Combinadas solo Tier A limpias (sin needs_review, lesion ni seleccion adversa).

    Cuando ``allow_paper_signals=True`` incluye tambien combinadas estadisticamente
    validas cuyo Kelly queda bajo ``MIN_STAKE_COP`` (marcadas ``PAPER_SIGNAL`` con
    ``stake_cop=0`` y ``kelly_raw_cop``).
    """
    if not config.ENABLE_PARLAYS:
        return []
    parlays: List[Dict[str, Any]] = []
    by_book: Dict[str, List[Dict[str, Any]]] = {}
    for p in tier_a_picks:
        if p.get("needs_review") or p.get("return_from_injury") or p.get("adverse_selection_risk"):
            continue
        if not allow_paper_signals and p.get("bettable") is False:
            continue
        by_book.setdefault(p["bookmaker"], []).append(p)

    for book, plist in by_book.items():
        plist = sorted(plist, key=lambda x: (-x["est_prob_pct"], -x["ev_pct"]))[:12]
        for i in range(len(plist)):
            for j in range(i + 1, len(plist)):
                a, b = plist[i], plist[j]
                if a["match_key"] == b["match_key"]:
                    continue
                if _pick_player_key(a) == _pick_player_key(b) and a.get("kind") == "prop" and b.get("kind") == "prop":
                    continue
                if any(float(p.get("push_probability") or float(p.get("push_prob_pct") or 0) / 100) > 0 for p in (a, b)):
                    continue
                comb_odds = round(float(a["odds"]) * float(b["odds"]), 2)
                if comb_odds > config.MAX_PARLAY_ODDS:
                    continue
                raw_prob = (a["est_prob_pct"] / 100.0) * (b["est_prob_pct"] / 100.0)
                comb_prob = raw_prob * config.PARLAY_CORRELATION_PENALTY
                comb_ev = (comb_prob * comb_odds) - 1.0
                if comb_ev <= 0:
                    continue
                raw_cop, _ = kelly_raw_cop(comb_prob, comb_odds, bankroll_cop, fraction=0.03)
                stake = kelly_stake_cop(comb_prob, comb_odds, bankroll_cop, fraction=0.03)
                if stake <= 0 and not allow_paper_signals:
                    continue
                parlays.append(
                    {
                        "bookmaker": book,
                        "signal_status": "BETTABLE" if stake > 0 else "PAPER_SIGNAL",
                        "bettable": stake > 0,
                        "kelly_raw_cop": int(round(raw_cop)),
                        "units": round((raw_cop / max(1.0, bankroll_cop)) / max(1e-6, config.MAX_STAKE_PCT), 2),
                        "odds": comb_odds,
                        "est_prob_pct": round(comb_prob * 100, 1),
                        "raw_independent_prob_pct": round(raw_prob * 100, 1),
                        "correlation_penalty": config.PARLAY_CORRELATION_PENALTY,
                        "ev_pct": round(comb_ev * 100, 2),
                        "legs": [
                            {k: a.get(k) for k in ("match_name", "match_key", "start_time", "market", "market_code", "player", "canonical_player", "selection", "odds", "push_probability")},
                            {k: b.get(k) for k in ("match_name", "match_key", "start_time", "market", "market_code", "player", "canonical_player", "selection", "odds", "push_probability")},
                        ],
                        "payout": _payout_summary(comb_odds, stake),
                    }
                )

    parlays.sort(key=lambda x: (0 if x.get("bettable") else 1, -x["est_prob_pct"], -x["ev_pct"]))
    selected = []
    for parlay in parlays:
        for leg in parlay["legs"]:
            leg["match"] = leg.get("match_name")
        stake = int(parlay["payout"]["stake_cop"])
        if allow_paper_signals:
            # Paper alternatives never reserve execution funds.
            stake = 0
        elif risk_context is not None and stake > 0:
            players = Counter(_pick_player_key(leg) for leg in parlay["legs"] if leg.get("player"))
            markets = Counter(leg.get("market_code") or leg.get("market") for leg in parlay["legs"])
            equity = max(1.0, float(risk_context.get("current_cop") or 0) + float(risk_context.get("pending_cop") or 0))
            remaining = [_risk_remaining(risk_context, "", "parlay")]
            remaining += [max(0, equity * config.MAX_PLAYER_EXPOSURE_PCT - float((risk_context.get("player_exposure") or {}).get(k, 0))) / n for k, n in players.items()]
            remaining += [max(0, equity * config.MAX_MARKET_EXPOSURE_PCT - float((risk_context.get("market_exposure") or {}).get(k, 0))) / n for k, n in markets.items()]
            stake = _cap_stake_by_risk(stake, min(remaining))
            if stake > 0:
                _consume_risk(risk_context, "", "parlay", stake)
                for field, counts in (("player_exposure", players), ("market_exposure", markets)):
                    bucket = risk_context.setdefault(field, {})
                    for k, n in counts.items():
                        bucket[k] = float(bucket.get(k, 0)) + stake * n
        if stake <= 0 and not allow_paper_signals:
            continue
        parlay["payout"] = _payout_summary(parlay["odds"], stake)
        parlay["bettable"] = stake > 0
        parlay["signal_status"] = "BETTABLE" if stake > 0 else "PAPER_SIGNAL"
        selected.append(parlay)
        if len(selected) == 5:
            break
    return selected


def run_full_analysis(
    colombia_data: Dict[str, Any],
    player_stats: Dict[str, Dict[str, Any]],
    team_metrics: Dict[str, Dict[str, float]],
    injuries: Dict[str, Any],
    b2b_info: Dict[str, Any],
    bankroll_cop: float,
    player_std: Optional[Dict[str, Dict[str, Any]]] = None,
    risk_context: Optional[Dict[str, Any]] = None,
    model_registry: Optional[Dict[str, Any]] = None,
    analysis_time: Optional[datetime] = None,
) -> Dict[str, Any]:
    funnel = Funnel()
    started = time.perf_counter()
    prop_picks = evaluate_player_props(
        colombia_data.get("props", []),
        player_stats,
        team_metrics,
        injuries,
        b2b_info,
        bankroll_cop,
        player_std=player_std,
        diagnostics=funnel,
        risk_context=risk_context,
        model_registry=model_registry,
    )
    game_picks = evaluate_game_markets(
        colombia_data.get("markets", []),
        team_metrics,
        b2b_info,
        injuries,
        bankroll_cop,
    )

    all_picks = prop_picks + game_picks

    def _sort_tier(items: List[Dict[str, Any]], by_prob: bool = False) -> List[Dict[str, Any]]:
        return sorted(
            items,
            key=lambda x: (
                0 if x.get("alpha_valid", not x.get("needs_review")) else 1,
                -float(x.get("alpha_score", 0.0)),
                -(x["est_prob_pct"] if by_prob else x.get("ev_shrunk_pct", x["ev_pct"])),
                -float(x.get("expected_minutes") or 0.0),
                -float(x.get("wilson_lb_pct") or 0.0),
                str(x.get("start_time") or "9999"),
            ),
        )

    tier_a = _mark_multi_player_options(_sort_tier([p for p in all_picks if p["tier"] == "A"], by_prob=True))
    tier_b = _mark_multi_player_options(_sort_tier([p for p in all_picks if p["tier"] == "B"]))
    tier_c = _mark_multi_player_options(_sort_tier([p for p in all_picks if p["tier"] == "C"]))

    parlays = build_safe_parlays(tier_a, bankroll_cop, risk_context=risk_context, allow_paper_signals=False)
    paper_parlays = build_safe_parlays(tier_a, bankroll_cop, risk_context=risk_context, allow_paper_signals=True)

    funnel_data = funnel.as_dict()
    scraper_data = colombia_data.get("scraper_stats", {}) or {}
    scraper_total: Dict[str, Any] = {
        "label": "Props descartados en scraper",
        "prop_betoffers": 0,
        "props": 0,
        "one_sided": 0,
        "live_props": 0,
        "discarded": 0,
        "reasons": {},
    }
    for book_stats in scraper_data.values():
        if not isinstance(book_stats, dict):
            continue
        for key in ("prop_betoffers", "props", "one_sided", "live_props"):
            scraper_total[key] += int(book_stats.get(key, 0) or 0)
        for reason, count in (book_stats.get("reasons") or {}).items():
            scraper_total["reasons"][reason] = int(scraper_total["reasons"].get(reason, 0)) + int(count)
            scraper_total["discarded"] += int(count)
    scraper_total["reasons"] = dict(sorted(scraper_total["reasons"].items(), key=lambda kv: -kv[1]))
    funnel_data["scraper"] = scraper_data
    funnel_data["scraper_stage"] = scraper_total

    bettable_picks = [p for p in all_picks if p.get("signal_status") == "BETTABLE"]
    paper_picks = [p for p in all_picks if p.get("signal_status") == "PAPER_SIGNAL"]
    dist_counts = dict(Counter(p.get("distribution") for p in prop_picks if p.get("distribution")))
    avg_ev_raw = round(float(np.mean([p["ev_pct"] for p in prop_picks])), 2) if prop_picks else 0.0
    avg_ev_shrunk = round(float(np.mean([p.get("ev_shrunk_pct", p["ev_pct"]) for p in prop_picks])), 2) if prop_picks else 0.0
    avg_se = round(float(np.mean([p.get("edge_se_pct", 0.0) for p in prop_picks])), 2) if prop_picks else 0.0

    model_diagnostics = {
        "engine_version": f"{config.VERSION} (Minutes×Rate + PRA Híbrido + AST Calibrado + Splits/H2H + Alpha Unidades)",
        "devig_method": "power",
        "std_shrinkage": f"variance-space (k={config.STD_SHRINK_K})",
        "ev_shrinkage_z": config.EV_SHRINKAGE_Z,
        "k_edge": config.K_EDGE,
        "bootstrap_samples": config.BOOTSTRAP_SAMPLES,
        "block_needs_review_stake": config.BLOCK_NEEDS_REVIEW_STAKE,
        "bettable_count": len(bettable_picks),
        "paper_signal_count": len(paper_picks),
        "review_blocked_count": sum(1 for p in all_picks if p.get("needs_review")),
        "adverse_selection_flagged": sum(1 for p in prop_picks if p.get("adverse_selection_risk")),
        "return_injury_flagged": sum(1 for p in prop_picks if p.get("return_from_injury")),
        "double_confluence_count": sum(1 for p in prop_picks if p.get("signal_confluence") == "DOUBLE_CONFLUENCE"),
        "avg_ev_raw_pct": avg_ev_raw,
        "avg_ev_shrunk_pct": avg_ev_shrunk,
        "avg_edge_se_pct": avg_se,
        "distributions_used": dist_counts,
    }

    return {
        "summary": {
            "version": config.VERSION,
            "events_count": len(colombia_data.get("events", {})),
            "book_counts": colombia_data.get("book_counts", {}),
            "b2b_teams": b2b_info.get("b2b_teams", []) if isinstance(b2b_info, dict) else list(b2b_info or []),
            "tier_a_count": len(tier_a),
            "tier_b_count": len(tier_b),
            "tier_c_count": len(tier_c),
            "bettable_count": len(bettable_picks),
            "paper_signal_count": len(paper_picks),
            "parlays_count": len(parlays),
            "paper_parlays_count": len(paper_parlays),
            "bankroll_cop": bankroll_cop,
            "needs_review_count": sum(1 for p in all_picks if p.get("needs_review")),
            "risk_context": risk_context or {},
            "min_stake_cop": config.MIN_STAKE_COP,
            "k_edge": config.K_EDGE,
            "bootstrap_samples": config.BOOTSTRAP_SAMPLES,
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
            "model_diagnostics": model_diagnostics,
            "funnel": funnel_data,
            "unmatched_players": funnel_data["unmatched_players"],
            "scraper": scraper_data,
            "scraper_stage": scraper_total,
        },
        "funnel": funnel_data,
        "unmatched_players": funnel_data["unmatched_players"],
        "slate_coverage": build_slate_coverage(
            colombia_data, funnel_data, all_picks, injuries, now=analysis_time
        ),
        "candidate_audit": funnel.candidates,
        "tier_a": tier_a,
        "tier_b": tier_b,
        "tier_c": tier_c,
        "parlays": parlays,
        "paper_parlays": paper_parlays,
    }
