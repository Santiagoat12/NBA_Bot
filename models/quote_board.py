"""Comparable pregame contracts, venue coverage and price shopping."""
from collections import defaultdict
from datetime import datetime, timezone
import hashlib
import json
import math
import statistics

import config
from utils.player_aliases import canonical_player
from utils.teams import normalize_name

LOCAL_BOOKS = ("BetPlay", "Rushbet", "Betano", "Stake")
FAMILIES = {"BetPlay":"Kambi", "Rushbet":"Kambi", "Betano":"Betano", "Stake":"Stake"}


def parse_time(value):
    try:
        dt=datetime.fromisoformat(str(value).replace("Z","+00:00"))
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except (ValueError,TypeError):
        return None


def contract_key(match, market, selection, line, side=""):
    return json.dumps([match,market,selection,None if line is None else round(float(line),3),side],
                      ensure_ascii=False,separators=(",",":"))


def local_quotes(data, now=None):
    now=now or datetime.now(timezone.utc)
    quotes=[]
    for raw in (data.get("markets") or []):
        quotes.append({**raw,"selection_key":raw.get("selection"),"side":"","player":None})
    for raw in (data.get("props") or []):
        player=raw.get("canonical_player") or canonical_player(raw.get("player") or "")
        for side,field in (("over","over_odds"),("under","under_odds")):
            if raw.get(field):
                quotes.append({**raw,"odds":raw[field],"selection_key":normalize_name(player),
                               "selection":raw.get("player"),"side":side})
    out={}
    for q in quotes:
        try:
            odds=float(q.get("odds") or 0)
            line=None if q.get("line") is None else float(q["line"])
            if not math.isfinite(odds) or not 1 < odds < 1000 or (line is not None and not math.isfinite(line)):
                continue
            if q.get("is_live") or not q.get("match_key") or not q.get("selection_key"):
                continue
            event=(data.get("events") or {}).get(q["match_key"],{})
            start=parse_time(q.get("start_time") or event.get("start_time"))
            captured=parse_time(q.get("captured_at") or data.get("captured_at"))
            if not start or start<=now or not captured:
                continue
            age=max(0,(now-captured).total_seconds()/60)
            if age>config.QUOTE_MAX_AGE_MIN:
                continue
            key=contract_key(q["match_key"],q["market"],q["selection_key"],line,q.get("side",""))
            q.update(odds=odds,line=line,contract_key=key,start_time=start.isoformat(),
                     captured_at=captured.isoformat(),age_min=round(age,1),
                     pricing_family=FAMILIES.get(q.get("bookmaker"),q.get("bookmaker")),
                     source_scope="Colombia")
            identity=(key,q["bookmaker"])
            if identity not in out or q["captured_at"]>=out[identity]["captured_at"]:
                out[identity]=q
        except (KeyError,TypeError,ValueError):
            continue
    return list(out.values())


def coverage_report(data, now=None):
    valid=local_quotes(data,now)
    entries=[]
    for book in LOCAL_BOOKS:
        markets=[x for x in data.get("markets",[]) if x.get("bookmaker")==book]
        props=[x for x in data.get("props",[]) if x.get("bookmaker")==book]
        checked=[x for x in valid if x.get("bookmaker")==book]
        error=(data.get("errors") or {}).get(book)
        entries.append(dict(bookmaker=book,pricing_family=FAMILIES[book],
            status="unavailable" if error and not checked else "available" if checked else "stale_or_empty",
            game_markets=len(markets),player_props=len(props),valid_pregame_quotes=len(checked),
            events=len({x["match_key"] for x in checked}),captured_at=data.get("captured_at"),
            error=error,note=("Props disponibles" if props else "Sin player props en la fuente actual")))
    return dict(updated_at=data.get("captured_at"),books=entries,
                independent_pricing_families=len({q["pricing_family"] for q in valid}),
                note="BetPlay y Rushbet comparten proveedor Kambi; no son dos fuentes independientes.")


def build_quote_board(data, reference=None, now=None):
    buckets=defaultdict(list)
    for quote in local_quotes(data,now):
        buckets[quote["contract_key"]].append(quote)
    refs=defaultdict(list)
    now=now or datetime.now(timezone.utc)
    for q in (reference or {}).get("quotes",[]):
        stamp=parse_time(q.get("captured_at"))
        start=parse_time(q.get("start_time"))
        if stamp and start and start>now and (now-stamp).total_seconds()<=config.QUOTE_MAX_AGE_MIN*60:
            refs[q["contract_key"]].append(q)
    rows=[]
    for key,qs in buckets.items():
        first=qs[0]
        ordered=sorted(qs,key=lambda q:-q["odds"])
        best=ordered[0]
        relevant=refs.get(key,[])
        paired=[x for x in relevant if x.get("fair_prob") is not None]
        sharp=[x for x in paired if x.get("provider_bookmaker")=="pinnacle"]
        pool=sharp or paired
        fair=statistics.median(x["fair_prob"] for x in pool) if pool else None
        row=dict(id=hashlib.sha256(key.encode()).hexdigest()[:20],contract_key=key,
            match_key=first["match_key"],match_name=first.get("match_name",""),
            start_time=first["start_time"],market=first["market"],player=first.get("player"),
            selection=first.get("selection"),side=first.get("side",""),line=first.get("line"),
            best_book=best["bookmaker"],best_odds=best["odds"],
            price_gain_pct=round((best["odds"]/ordered[-1]["odds"]-1)*100,2),
            books={b:next((dict(odds=q["odds"],age_min=q["age_min"],captured_at=q["captured_at"])
                        for q in qs if q["bookmaker"]==b),None) for b in LOCAL_BOOKS},
            reference_books=len(relevant),reference_scope="Internacional",
            reference_prob_pct=round(fair*100,2) if fair else None,
            reference_fair_odds=round(1/fair,3) if fair else None,
            reference_source="Pinnacle" if sharp else "Consenso internacional" if paired else None,
            reference_edge_pct=round((fair*best["odds"]-1)*100,2) if fair and
                (first.get("line") is None or not float(first["line"]).is_integer()) else None,
            reference_price_gap_pct=round((fair*best["odds"]-1)*100,2) if fair else None)
        rows.append(row)
    return sorted(rows,key=lambda r:(r["start_time"],r["match_name"],str(r.get("player") or r["selection"]),r["market"],r["line"] or 0,r["side"]))
