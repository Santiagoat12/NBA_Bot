"""Game-scoped official availability. Missing submission never means healthy."""
from bisect import bisect_right
from collections import defaultdict
from datetime import datetime, timezone
from io import BytesIO
import re
from urllib.parse import urlparse
from zoneinfo import ZoneInfo
from pypdf import PdfReader
from utils.rate_limiter import http_get
from utils.teams import team_to_abbr, normalize_name, make_match_key
from utils.player_aliases import canonical_player

INDEX_URL="https://www.nba.com/players/injury-report"
PDF_HOST="ak-static.cms.nba.com"
STATUSES={"OUT","DOUBTFUL","QUESTIONABLE","PROBABLE","AVAILABLE"}

def _header_key(value):
    return re.sub(r"\s+","",str(value or "")).lower()

def _is_header_token(token,label):
    """Match partial/prefix headers ignoring internal spaces (e.g. "Player Name" -> "Player")."""
    candidate=_header_key(token);target=_header_key(label)
    if not candidate or not target:return False
    if candidate==target or candidate.startswith(target):return True
    # Tolerate abbreviations such as "Curr." for "Current".
    return len(candidate)>=4 and target.startswith(candidate)

def parse_official_pdf(content, source_url=""):
    reader=PdfReader(BytesIO(content))
    games={}; date=""; matchup=""; team=""; last=None; report_at=None; previous_anchors=None
    for page in reader.pages:
        words=[]
        def visit(text,cm,tm,font,size):
            if text.strip():words.append((float(tm[4]),float(tm[5]),text.strip()))
        plain=page.extract_text(visitor_text=visit)
        if report_at is None:
            head=" ".join(plain.split())
            m=re.search(r"Injury\s+Report:\s*(\d{2}/\d{2}/\d{2})\s+(\d{1,2}:\d{2})\s+(AM|PM)",head)
            if m:report_at=datetime.strptime(" ".join(m.groups()),"%m/%d/%y %I:%M %p").replace(tzinfo=ZoneInfo("America/New_York")).astimezone(timezone.utc).isoformat()
        # Column anchors come from this page's actual table header.
        anchors=[]
        for label in ("Game","Matchup","Team","Player","Current","Reason"):
            found=[(x,y) for x,y,t in words if _is_header_token(t,label)]
            if label=="Game":anchors.extend(x for x,y in found[:2])
            elif found:anchors.append(found[0][0])
        if len(anchors)==7:previous_anchors=anchors
        elif previous_anchors:anchors=previous_anchors
        else:raise ValueError("Formato del reporte NBA no reconocido")
        boundaries=[x-3 for x in anchors]
        rows={}
        for x,y,text in words:
            col=bisect_right(boundaries,x)-1
            if col<0:continue
            key=round(y,1)
            rows.setdefault(key,[[] for _ in range(7)])[min(col,6)].append((x,text))
        for y,cells in rows.items():
            cells=[" ".join(t for x,t in sorted(cell)) for cell in cells]
            if cells[0]=="Game Date" or "Injury Report:" in " ".join(cells) or cells[0].startswith("Page"):continue
            if re.fullmatch(r"\d{2}/\d{2}/\d{4}",cells[0]):date=datetime.strptime(cells[0],"%m/%d/%Y").date().isoformat()
            if re.fullmatch(r"[A-Z]{2,3}@[A-Z]{2,3}",cells[2]):matchup=cells[2];team=""
            if cells[3]:
                abbr=team_to_abbr(cells[3])
                if abbr:team=abbr
            if not date or not matchup or not team:continue
            away,home=matchup.split("@");key=make_match_key(away,home,date)
            game=games.setdefault(key,{"teams":{},"by_team":{},"source":"NBA oficial","source_url":source_url,"report_at":report_at})
            if cells[3]:game["teams"][team]="submitted"
            if "NOT YET SUBMITTED" in " ".join(cells):game["teams"][team]="not_submitted";continue
            status=cells[5].strip().upper()
            if status in STATUSES and "," in cells[4]:
                family,given=cells[4].split(",",1)
                name=canonical_player((given.strip()+" "+family.strip()).strip())
                last=dict(player=name,canonical_player=name,team=team,status=status,detail=cells[6],source="NBA oficial",source_url=source_url,updated_at=report_at)
                game["by_team"].setdefault(team,[]).append(last)
            elif last and cells[6] and not any(cells[:6]):last["detail"]+=" "+cells[6]
    if not games or not report_at:raise ValueError("Reporte NBA sin fecha o partidos válidos")
    return dict(by_event=games,report_at=report_at,source_url=source_url)

def fetch_official_availability():
    index=http_get(INDEX_URL,timeout=12,retries=1).text
    if isinstance(index,bytes):index=index.decode("utf-8",errors="replace")
    links=re.findall(r'https://ak-static\.cms\.nba\.com/referee/injury/Injury-Report_[^"\s<>]+?\.pdf',str(index))
    choices=[]
    for url in set(links):
        m=re.search(r'Injury-Report_(\d{4}-\d{2}-\d{2})_(\d{2})_(\d{2})(AM|PM)\.pdf$',url)
        if m:
            stamp=datetime.strptime(" ".join(m.groups()),"%Y-%m-%d %I %M %p").replace(tzinfo=ZoneInfo("America/New_York"))
            if stamp.astimezone(timezone.utc)<=datetime.now(timezone.utc):choices.append((stamp,url))
    if not choices:raise ValueError("No se encontró un enlace oficial vigente")
    url=max(choices)[1]
    if urlparse(url).hostname!=PDF_HOST:raise ValueError("Dominio del reporte no válido")
    response=http_get(url,timeout=15,retries=1)
    return parse_official_pdf(response.content, url)

def enrich_availability(injuries, player_stats, events):
    result=dict(injuries);result["by_event"]={}
    try:
        official=fetch_official_availability()
        age=(datetime.now(timezone.utc)-datetime.fromisoformat(official["report_at"])).total_seconds()/60
        if age>180:raise ValueError("Reporte oficial con más de 180 minutos")
        result["official_report_at"]=official["report_at"];result["official_source_url"]=official["source_url"]
    except Exception as exc:
        result["availability_error"]=str(exc);return result
    for key,event in events.items():
        game=official["by_event"].get(key)
        if not game:continue
        game=dict(game);game["by_team"]={t:[dict(r) for r in rows] for t,rows in game["by_team"].items()}
        for rows in game["by_team"].values():
            for record in rows:
                stat=player_stats.get(normalize_name(record["canonical_player"]),{})
                record["minutes"]=float(stat.get("min_season") or 0)
                record["position"]=stat.get("position") or ""
        result["by_event"][key]=game
    return result


def enrich_schedule(data,now=None):
    from datetime import timedelta
    from utils.rate_limiter import http_get_json
    now=now or datetime.now(timezone.utc)
    today=now.astimezone(ZoneInfo("America/New_York")).date()
    for day in (today,today+timedelta(days=1)):
        try:
            payload=http_get_json("https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates="+day.strftime("%Y%m%d"),timeout=12,retries=1).data
            for event in payload.get("events",[]):
                comp=(event.get("competitions") or [{}])[0]
                teams={c.get("homeAway"):c.get("team",{}) for c in comp.get("competitors",[])}
                home=team_to_abbr(teams.get("home",{}).get("displayName",""));away=team_to_abbr(teams.get("away",{}).get("displayName",""))
                start=datetime.fromisoformat(event["date"].replace("Z","+00:00"))
                if not home or not away:continue
                key=make_match_key(away,home,start.astimezone(ZoneInfo("America/New_York")).date().isoformat())
                state=(event.get("status") or {}).get("type",{}).get("state","pre")
                record=data.setdefault("events",{}).setdefault(key,{})
                record.update(match_name=event.get("name") or f"{away} @ {home}",home_abbr=home,away_abbr=away,
                    home_team=teams["home"].get("displayName"),away_team=teams["away"].get("displayName"),
                    start_time=start.isoformat(),schedule_source="ESPN",schedule_event_id=event.get("id"),
                    game_state=state,is_live=state=="in")
        except Exception as exc:data.setdefault("schedule_errors",[]).append(str(exc))
    return data
