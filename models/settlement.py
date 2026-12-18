"""Deterministic grading of full-game contracts, including overtime."""
import math
from utils.teams import normalize_name, team_to_abbr
from utils.player_aliases import canonical_player


def grade_contract(row, game):
    if not game.get("final") or row.get("match_key") != game.get("match_key"):
        return dict(status="review", reason="Sin resultado final coincidente")
    market = row.get("market_code") or row.get("market")
    # Registered terms are frozen at bet creation; prefer them for grading while
    # keeping compatibility with legacy/test rows that only have ``line``.
    line = row.get("registered_line") if row.get("registered_line") is not None else row.get("line")
    side = row.get("side")
    if market and market.startswith("player_"):
        player = normalize_name(canonical_player(row.get("player_key") or row.get("player") or ""))
        entry = game["players"].get(player)
        if not entry:
            return dict(status="review", reason="Jugador no identificado en el boxscore")
        if not entry["played"]:
            return dict(status="not_played", reason="No participó: verificar anulación en la casa")
        actual = entry["stats"].get(market)
        if actual is None or side not in ("over", "under"):
            return dict(status="review", reason="Mercado o lado no compatible")
        sign = 1 if side == "over" else -1
        margin = None if line is None else sign*(actual-float(line))
    elif market in ("moneyline", "spread"):
        selection = team_to_abbr(row.get("selection") or "")
        if selection not in (game["home"], game["away"]):
            return dict(status="review", reason="Selección de equipo ambigua")
        actual = (game["home_score"]-game["away_score"])*(1 if selection == game["home"] else -1)
        margin = actual if market == "moneyline" else None if line is None else actual+float(line)
    elif market == "total" and side in ("over", "under"):
        actual = game["home_score"]+game["away_score"]
        margin = None if line is None else (actual-float(line))*(1 if side == "over" else -1)
    else:
        return dict(status="review", reason="Solo simples de partido completo; revisar reglas")
    if margin is None or not math.isfinite(margin):
        return dict(status="review", reason="Línea inválida")
    return dict(status="graded", result="VOID" if abs(margin) < 1e-9 else "WON" if margin > 0 else "LOST", actual=actual)
