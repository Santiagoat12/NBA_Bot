"""Explain pregame coverage without manufacturing picks for every game."""
from collections import Counter
from models.quote_board import parse_time
from datetime import datetime,timezone

def build_slate_coverage(data,funnel,picks,injuries,now=None):
    out=[];now=now or datetime.now(timezone.utc)
    by_match=funnel.get("by_match") or {}
    for key,event in sorted((data.get("events") or {}).items(),key=lambda kv:str(kv[1].get("start_time") or "9999")):
        rows=[p for p in data.get("props",[]) if p.get("match_key")==key]
        chosen=[p for p in picks if p.get("match_key")==key and p.get("kind")=="prop"]
        accepted=[p for p in chosen if not p.get("needs_review")]
        contexts=[p.get("rotation_context") or {} for p in chosen]
        advisory=next((c.get("advisory_note") for c in contexts if c.get("advisory_note")),"")
        benched=next((c.get("benched_stars") for c in contexts if c.get("benched_stars")),[])
        stages=by_match.get(key,{}).get("stages",{});reasons=by_match.get(key,{}).get("reasons",{})
        start=parse_time(event.get("start_time"));live=bool(event.get("is_live")) or bool(start and start<=now)
        state="started" if live else "no_props" if not rows else "qualified" if accepted else "review" if chosen else "no_edge"
        game=(injuries.get("by_event") or {}).get(key,{})
        out.append(dict(match_key=key,match_name=event.get("match_name") or key,start_time=event.get("start_time"),
            home_abbr=event.get("home_abbr"),away_abbr=event.get("away_abbr"),
            external_context=event.get("external_context",{}),schedule_verification=event.get("schedule_verification",{}),
            state=state,props_captured=len(rows),unique_lines=stages.get("captured",0),
            projected_lines=stages.get("projection",0),qualified_picks=len(accepted),review_picks=len(chosen)-len(accepted),
            reasons=reasons,books=sorted({p.get("bookmaker") for p in rows if p.get("bookmaker")}),
            availability=game.get("teams",{}),official_report_at=game.get("report_at"),
            advisory_note=advisory,benched_stars=benched,
            absences=[{"player":r.get("player"),"team":r.get("team"),"status":r.get("status")} for rs in game.get("by_team",{}).values() for r in rs if r.get("status")!="AVAILABLE"]))
    return out
