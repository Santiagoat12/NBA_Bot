"""Explicit, budgeted calls to The Odds API. Never substitute foreign venues for Colombia."""
from datetime import datetime, timezone
import hashlib
import json
import math
import uuid
import threading
_REQUEST_LOCK=threading.RLock()
from zoneinfo import ZoneInfo

import requests
import config
from models.quote_board import contract_key, parse_time
from utils.player_aliases import canonical_player
from utils.teams import make_match_key, normalize_name, team_to_abbr

PROP_MARKETS = {"player_points":"player_points","player_rebounds":"player_rebounds",
                "player_assists":"player_assists","player_threes":"player_threes",
                "player_points_rebounds_assists":"player_pra"}
GAME_MARKETS = {"h2h":"moneyline","spreads":"spread","totals":"total"}


def normalize_events(events):
    from models.hybrid_engine import remove_vig_two_way
    now=datetime.now(timezone.utc)
    quotes=[]
    for ev in events:
        home,away=team_to_abbr(ev.get("home_team","")),team_to_abbr(ev.get("away_team",""))
        start=parse_time(ev.get("commence_time"))
        if not home or not away or not start or start<=now:
            continue
        match=make_match_key(home,away,ev["commence_time"])
        for book in ev.get("bookmakers",[]):
            for market in book.get("markets",[]):
                code=market.get("key")
                mapped=PROP_MARKETS.get(code) or GAME_MARKETS.get(code)
                if not mapped:
                    continue
                stamp=parse_time(market.get("last_update") or book.get("last_update"))
                if not stamp:
                    continue
                items=[]
                for outcome in market.get("outcomes",[]):
                    try:
                        price=float(outcome["price"])
                        line=outcome.get("point")
                        line=float(line) if line is not None else None
                        if not math.isfinite(price) or price<=1 or (line is not None and not math.isfinite(line)):
                            continue
                        if code in PROP_MARKETS:
                            player=outcome.get("description") or ""
                            selection=normalize_name(canonical_player(player))
                            side=str(outcome.get("name","")).lower()
                            if not player or side not in ("over","under") or line is None:
                                continue
                        else:
                            player=None;side=""
                            selection=(team_to_abbr(outcome.get("name","")) if code!="totals"
                                       else str(outcome.get("name","")).capitalize())
                            if not selection:
                                continue
                        items.append(dict(match_key=match,match_name=f"{away} @ {home}",event_id=ev["id"],
                            market=mapped,selection=selection,player=player,side=side,line=line,odds=price,
                            provider_bookmaker=book["key"],bookmaker=book.get("title",book["key"]),
                            source_scope="Internacional",start_time=start.isoformat(),captured_at=stamp.isoformat()))
                    except (KeyError,TypeError,ValueError):
                        continue
                for item in items:
                    opponents=[]
                    for other in items:
                        if other is item:
                            continue
                        if code in PROP_MARKETS:
                            pair=(other["selection"]==item["selection"] and other["line"]==item["line"] and other["side"]!=item["side"])
                        elif code=="spreads":
                            pair=(other["selection"]!=item["selection"] and item["line"] is not None and other["line"] is not None and abs(other["line"]+item["line"])<1e-6)
                        elif code=="totals":
                            pair=other["selection"]!=item["selection"] and other["line"]==item["line"]
                        else:
                            pair=other["selection"]!=item["selection"] and len(items)==2
                        if pair:opponents.append(other)
                    item["fair_prob"]=remove_vig_two_way(item["odds"],opponents[0]["odds"])[0] if len(opponents)==1 else None
                    item["contract_key"]=contract_key(match,mapped,item["selection"],item["line"],item["side"])
                    quotes.append(item)
    return quotes


class OddsReferenceClient:
    def __init__(self, db):
        self.db=db
        self.account=hashlib.sha256(config.ODDS_API_KEY.encode()).hexdigest()[:12]

    def _reserve(self,cost):
        day=datetime.now(ZoneInfo(config.TIMEZONE)).date().isoformat()
        token=uuid.uuid4().hex
        with self.db._transaction() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS odds_api_usage
                (id TEXT PRIMARY KEY, day TEXT NOT NULL, credits INTEGER NOT NULL, created_at TEXT NOT NULL)""")
            used=c.execute("SELECT COALESCE(SUM(credits),0) FROM odds_api_usage WHERE day=?",(day,)).fetchone()[0]
            if used+cost>config.ODDS_API_DAILY_CREDITS:
                raise ValueError("Presupuesto diario de Odds API agotado")
            account=c.execute("SELECT payload_json FROM snapshots WHERE kind='odds_api_account' ORDER BY id DESC LIMIT 1").fetchone()
            prior=json.loads(account[0]) if account else {}
            remaining=prior.get("remaining")
            if prior.get("account")==self.account and remaining is not None and remaining-cost<config.ODDS_API_MIN_REMAINING:
                raise ValueError("Reserva minima de creditos de Odds API alcanzada")
            c.execute("INSERT INTO odds_api_usage VALUES(?,?,?,?)",
                (token,day,cost,datetime.now(timezone.utc).isoformat()))
        return token

    def _request(self,path,markets):
        with _REQUEST_LOCK:
            return self._request_locked(path,markets)

    def _request_locked(self,path,markets):
        if not config.ODDS_API_KEY:
            return dict(ok=False,error="ODDS_API_KEY no configurada")
        books=[x.strip() for x in config.ODDS_API_BOOKMAKERS.split(",") if x.strip()]
        if not books or len(books)>10:
            return dict(ok=False,error="Configura entre 1 y 10 casas internacionales")
        cache_key="odds_http:"+hashlib.sha256(json.dumps([self.account,path,markets,books]).encode()).hexdigest()[:24]
        prior=self.db.get_latest_snapshot(cache_key)
        if prior:
            age=(datetime.now(timezone.utc)-parse_time(prior["created_at"])).total_seconds()/60
            if age<config.ODDS_API_CACHE_MIN:
                return {**prior["data"],"cached":True}
        try:
            reservation=self._reserve(len(markets))
        except ValueError as exc:
            return dict(ok=False,error=str(exc))
        try:
            r=requests.get("https://api.the-odds-api.com/v4/sports/basketball_nba/"+path,
                params=dict(apiKey=config.ODDS_API_KEY,bookmakers=",".join(books),
                            markets=",".join(markets),oddsFormat="decimal"),timeout=20)
            def number(header):
                try:return int(getattr(r,"headers",{}).get(header))
                except (TypeError,ValueError):return None
            cost=number("x-requests-last")
            if cost is not None:
                with self.db._transaction() as c:
                    c.execute("UPDATE odds_api_usage SET credits=? WHERE id=?",(max(0,cost),reservation))
            meta=dict(remaining=number("x-requests-remaining"),used=number("x-requests-used"),
                      last_cost=cost,account=self.account)
            self.db.save_snapshot("odds_api_account",meta)
            if not r.ok:
                # Do not return r.url, exception text or response bodies containing credentials.
                return dict(ok=False,error="Odds API HTTP "+str(r.status_code),status=r.status_code,quota=meta)
            payload=r.json()
            if not isinstance(payload,(list,dict)):
                raise ValueError("schema")
            result=dict(ok=True,payload=payload,quota=meta,cached=False)
            self.db.save_snapshot(cache_key,result)
            return result
        except (requests.RequestException,ValueError,TypeError):
            return dict(ok=False,error="No se pudo verificar Odds API; no se reintento el cargo")

    def refresh(self,event_id=None):
        with _REQUEST_LOCK:
            return self._refresh_locked(event_id)

    def _refresh_locked(self,event_id=None):
        if event_id and (not isinstance(event_id,str) or not event_id.isalnum() or len(event_id)>64):
            return dict(ok=False,error="ID de evento invalido")
        path=("events/"+event_id+"/odds") if event_id else "odds"
        markets=list(PROP_MARKETS) if event_id else list(GAME_MARKETS)
        result=self._request(path,markets)
        if not result["ok"]:
            return result
        events=[result["payload"]] if event_id else result["payload"]
        if not isinstance(events,list):
            return dict(ok=False,error="Respuesta de eventos invalida")
        quotes=normalize_events(events)
        prev=self.db.get_latest_snapshot("odds_reference")
        old=(prev or {}).get("data") or {}
        if event_id:
            keep=[q for q in old.get("quotes",[]) if not (q.get("event_id")==event_id and q["market"] in PROP_MARKETS.values())]
            metadata=old.get("events",[])
        else:
            keep=[q for q in old.get("quotes",[]) if q["market"] in PROP_MARKETS.values()]
            metadata=[{k:e.get(k) for k in ("id","home_team","away_team","commence_time")} for e in events]
        payload=dict(quotes=keep+quotes,events=metadata,updated_at=datetime.now(timezone.utc).isoformat(),
                     quota={k:v for k,v in result["quota"].items() if k!="account"},
                     cached=result["cached"],source_scope="Internacional")
        self.db.save_snapshot("odds_reference",payload)
        return dict(ok=True,count=len(quotes),cached=result["cached"],quota=payload["quota"],
                    source_scope="Internacional")

    def usage(self):
        day=datetime.now(ZoneInfo(config.TIMEZONE)).date().isoformat()
        c=self.db._connect()
        try:
            exists=c.execute("SELECT 1 FROM sqlite_master WHERE name='odds_api_usage'").fetchone()
            used=c.execute("SELECT COALESCE(SUM(credits),0) FROM odds_api_usage WHERE day=?",(day,)).fetchone()[0] if exists else 0
        finally:c.close()
        account=(self.db.get_latest_snapshot("odds_api_account") or {}).get("data") or {}
        return dict(configured=bool(config.ODDS_API_KEY),daily_used=used,daily_limit=config.ODDS_API_DAILY_CREDITS,
                    remaining=account.get("remaining") if account.get("account")==self.account else None,
                    min_reserve=config.ODDS_API_MIN_REMAINING,automatic_paid_calls=False)
