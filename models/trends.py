"""Motor de tendencias empiricas (Hit-Rate L15/L10/L5, Wilson LB y secuencias).

Complementa (no reemplaza) al motor cuantitativo ``models/hybrid_engine.py``:
calcula secuencias reales partido a partido para la vista de Analisis/Insights
y como capa de consistencia empirica sobre los picks del modelo.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

from collectors.nba_stats import resolve_player_entry
from utils.player_aliases import canonical_player
from utils.teams import normalize_name

MARKET_SHORT = {
    "player_points": "PTS",
    "player_rebounds": "REB",
    "player_assists": "AST",
    "player_threes": "3PT",
    "player_pra": "PRA",
    "player_pr": "PTS+REB",
    "player_pa": "PTS+AST",
    "player_ra": "REB+AST",
}


def wilson_lower_bound(hits: int, n: int, z: float = 1.64485) -> float:
    """Limite inferior de intervalo de Wilson (90% por defecto, z=1.645).

    Penaliza muestras pequenas (ej. 5/5 -> 65%, mientras 13/15 -> 68%) para
    evitar sobrevalorar rachas cortas frente a muestras completas de L15.
    """
    if n <= 0:
        return 0.0
    phat = max(0.0, min(1.0, hits / float(n)))
    z2 = z * z
    denom = 1.0 + z2 / n
    center = phat + z2 / (2.0 * n)
    margin = z * math.sqrt((phat * (1.0 - phat) + z2 / (4.0 * n)) / n)
    return max(0.0, (center - margin) / denom)


def compute_hit_stats(
    logs: Sequence[float],
    line: float,
    side: str = "over",
) -> Dict[str, Any]:
    """Calcula hit rate L15/L10/L5, racha actual, Wilson LB y secuencia visual.

    En ``recent_hits``: ``1`` = hit, ``0`` = miss, ``-1`` = push (linea entera).
    Orden cronologico (del mas antiguo al mas reciente).
    """
    clean = [float(x) for x in (logs or []) if x is not None and math.isfinite(float(x))]
    side_norm = (side or "over").strip().lower()
    is_over = side_norm != "under"
    seq: List[int] = []
    for val in clean:
        if math.isclose(val, line, abs_tol=1e-6):
            seq.append(-1)
        elif (val > line) if is_over else (val < line):
            seq.append(1)
        else:
            seq.append(0)

    def _window(arr: Sequence[int]) -> tuple[int, int, float]:
        non_push = [x for x in arr if x != -1]
        n_eff = len(non_push)
        hits = sum(1 for x in non_push if x == 1)
        rate = (hits / n_eff) if n_eff > 0 else 0.0
        return hits, n_eff, rate

    hits_all, n_all, rate_all = _window(seq)
    hits_10, n_10, rate_10 = _window(seq[-10:])
    hits_5, n_5, rate_5 = _window(seq[-5:])

    streak = 0
    for item in reversed(seq):
        if item == 1:
            streak += 1
        elif item == -1:
            continue
        else:
            break

    avg_window = (sum(clean) / len(clean)) if clean else 0.0
    w_lb = wilson_lower_bound(hits_all, n_all)

    return {
        "games": len(clean),
        "non_push_games": n_all,
        "hits": hits_all,
        "hit_rate_pct": round(rate_all * 100.0, 1),
        "hits_l10": hits_10,
        "games_l10": n_10,
        "hit_rate_l10_pct": round(rate_10 * 100.0, 1),
        "hits_l5": hits_5,
        "games_l5": n_5,
        "hit_rate_l5_pct": round(rate_5 * 100.0, 1),
        "wilson_lb_pct": round(w_lb * 100.0, 1),
        "streak": streak,
        "avg_window": round(avg_window, 2),
        "recent_hits": seq[-15:],
    }


def build_prop_insights(
    props: Sequence[Dict[str, Any]],
    player_stats: Dict[str, Dict[str, Any]],
    picks: Optional[Sequence[Dict[str, Any]]] = None,
    *,
    min_games: int = 5,
    min_hit_rate_pct: float = 50.0,
) -> List[Dict[str, Any]]:
    """Construye tarjetas de Insights/Tendencias combinando L15 + capa Quant.

    No relaja ningun umbral del modelo: expone tanto la tendencia empirica
    (hit rate L15, secuencia verde/roja, Wilson LB, racha, sede) como el
    veredicto real del motor cuantitativo (EV*, Tier, Stake) si existe pick.
    """
    if not props or not player_stats:
        return []

    pick_index: Dict[tuple, Dict[str, Any]] = {}
    for p in picks or []:
        if not isinstance(p, dict) or p.get("kind") != "prop":
            continue
        side = (p.get("side") or "").lower()
        if not side:
            sel = str(p.get("selection") or "")
            side = "over" if ("Más de" in sel or "Mas de" in sel) else ("under" if "Menos de" in sel else "")
        if not side:
            continue
        pkey = (
            p.get("match_key", ""),
            normalize_name(p.get("canonical_player") or p.get("player") or ""),
            p.get("market_code", ""),
            round(float(p.get("line") or 0.0), 2),
            side,
        )
        pick_index[pkey] = p

    grouped: Dict[tuple, Dict[str, Any]] = {}
    for raw in props:
        if not raw or raw.get("is_live"):
            continue
        if raw.get("start_time"):
            try:
                start = datetime.fromisoformat(str(raw["start_time"]).replace("Z", "+00:00"))
                if start.tzinfo is None:
                    start = start.replace(tzinfo=timezone.utc)
                if start <= datetime.now(timezone.utc):
                    continue
            except (TypeError, ValueError):
                continue
        matched_key, pstat = resolve_player_entry(player_stats, raw.get("player", ""))
        if not matched_key or not pstat:
            continue
        line = float(raw.get("line") or 0.0)
        stat_key = raw.get("market", "")
        gkey = (raw.get("match_key", ""), matched_key, stat_key, round(line, 2))
        rec = grouped.setdefault(
            gkey,
            {
                "match_key": raw.get("match_key", ""),
                "match_name": raw.get("match_name", ""),
                "home_abbr": raw.get("home_abbr", ""),
                "away_abbr": raw.get("away_abbr", ""),
                "start_time": raw.get("start_time", ""),
                "player": raw.get("player", ""),
                "canonical_player": canonical_player(raw.get("player", "")),
                "matched_key": matched_key,
                "pstat": pstat,
                "market": stat_key,
                "line": line,
                "line_label": str(raw.get("line_label") or f"{line:g}"),
                "best_over": None,
                "best_under": None,
                "books": set(),
            },
        )
        book = raw.get("bookmaker") or "?"
        rec["books"].add(book)
        ov = raw.get("over_odds")
        un = raw.get("under_odds")
        if ov and (rec["best_over"] is None or float(ov) > rec["best_over"]["odds"]):
            rec["best_over"] = {"odds": float(ov), "book": book}
        if un and (rec["best_under"] is None or float(un) > rec["best_under"]["odds"]):
            rec["best_under"] = {"odds": float(un), "book": book}

    insights: List[Dict[str, Any]] = []
    for rec in grouped.values():
        pstat = rec["pstat"]
        stat_key = rec["market"]
        logs = (pstat.get("game_logs") or {}).get(stat_key) or []
        if len(logs) < min_games:
            continue
        team = pstat.get("team", "")
        if team not in (rec["home_abbr"], rec["away_abbr"]):
            continue
        is_home = team == rec["home_abbr"]
        opp = rec["away_abbr"] if is_home else rec["home_abbr"]
        short_mkt = MARKET_SHORT.get(stat_key, stat_key)

        for side, best in (("over", rec["best_over"]), ("under", rec["best_under"])):
            if not best or best["odds"] <= 1.05:
                continue
            hs = compute_hit_stats(logs, rec["line"], side=side)
            if hs["hit_rate_pct"] < min_hit_rate_pct:
                continue
            implied_pct = round((1.0 / best["odds"]) * 100.0, 1)
            verb = "superó" if side == "over" else "quedó bajo"
            disp_line = f"{rec['line']:g}" if (side == "under" and rec["line_label"].endswith("+")) else rec["line_label"]
            headline = (
                f"{rec['player']} {verb} los {disp_line} {short_mkt} "
                f"en {hs['hits']} de sus últimos {hs['non_push_games']} juegos "
                f"({hs['avg_window']:.1f} {short_mkt}/juego)."
            )
            p_match = pick_index.get(
                (
                    rec["match_key"],
                    normalize_name(rec["canonical_player"]),
                    stat_key,
                    round(rec["line"], 2),
                    side,
                )
            )
            insights.append(
                {
                    "match_key": rec["match_key"],
                    "match_name": rec["match_name"],
                    "start_time": rec["start_time"],
                    "home_abbr": rec["home_abbr"],
                    "away_abbr": rec["away_abbr"],
                    "team": team,
                    "opponent": opp,
                    "is_home": is_home,
                    "venue": "home" if is_home else "away",
                    "player": rec["player"],
                    "canonical_player": rec["canonical_player"],
                    "player_id": pstat.get("player_id"),
                    "position": pstat.get("position") or "SF",
                    "home_avg": ((pstat.get("splits") or {}).get("home") or {}).get(stat_key),
                    "away_avg": ((pstat.get("splits") or {}).get("away") or {}).get(stat_key),
                    "h2h_gp": int(((pstat.get("vs_team") or {}).get(opp) or {}).get("gp") or 0),
                    "h2h_avg": ((pstat.get("vs_team") or {}).get(opp) or {}).get(stat_key),
                    "market": stat_key,
                    "market_short": short_mkt,
                    "side": side,
                    "line": rec["line"],
                    "line_label": disp_line,
                    "odds": round(best["odds"], 2),
                    "bookmaker": best["book"],
                    "books_count": len(rec["books"]),
                    "implied_prob_pct": implied_pct,
                    "hit_vs_implied_pct": round(hs["hit_rate_pct"] - implied_pct, 1),
                    "headline": headline,
                    **hs,
                    # Capa cuantitativa real (si el motor aprobo Tier)
                    "has_pick": p_match is not None,
                    "tier": p_match.get("tier") if p_match else None,
                    "bettable": bool(p_match.get("bettable")) if p_match else False,
                    "ev_pct": p_match.get("ev_pct") if p_match else None,
                    "ev_shrunk_pct": p_match.get("ev_shrunk_pct") if p_match else None,
                    "est_prob_pct": p_match.get("est_prob_pct") if p_match else None,
                    "projection": p_match.get("projection") if p_match else None,
                    "stake_cop": (p_match.get("payout") or {}).get("stake_cop", 0) if p_match else 0,
                    "needs_review": bool(p_match.get("needs_review")) if p_match else False,
                }
            )

    insights.sort(
        key=lambda x: (
            -float(x["wilson_lb_pct"]),
            -float(x["hit_rate_pct"]),
            -int(x["streak"]),
            -float(x["hit_vs_implied_pct"]),
        )
    )
    return insights
