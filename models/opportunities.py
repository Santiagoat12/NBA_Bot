"""A varied observation board per game; no weaker threshold is promoted to a bet."""
from collections import defaultdict

def varied_candidates(candidates,limit=6):
    remaining=sorted(candidates,key=lambda r:(r.get("reason")!="qualified",r.get("rotation_review",False),-float(r.get("ev_pct") or 0)))
    out=[];players=set();markets=defaultdict(int)
    while remaining and len(out)<limit:
        ranked=sorted(remaining,key=lambda r:(r.get("player") in players,markets[r.get("market")],r.get("reason")!="qualified",-float(r.get("ev_pct") or 0)))
        row=ranked[0];remaining.remove(row)
        # Opposing sides and alternative lines for the same player/market are
        # searchable in the full audit, not presented as independent opportunities.
        if any(r.get("player")==row.get("player") and r.get("market")==row.get("market") for r in out):continue
        out.append({**row,"observation_only":row.get("reason")!="qualified"})
        players.add(row.get("player"));markets[row.get("market")]+=1
    return out

def opportunity_board(coverage,candidates,projections=None):
    grouped=defaultdict(list)
    for candidate in candidates:grouped[candidate.get("match_key")].append(candidate)
    team_map={g["match_key"]:g for g in projections or []}
    return [{**game,"candidate_count":len(grouped[game["match_key"]]),
        "players_evaluated":len({r["player"] for r in grouped[game["match_key"]]}),
        "markets_evaluated":sorted({r["market"] for r in grouped[game["match_key"]]}),
        "observations":varied_candidates(grouped[game["match_key"]]),
        "team_projection":team_map.get(game["match_key"]),
        "note":"Observación no equivale a valor validado; la falta de props no se sustituye con cuotas inventadas"} for game in coverage]
