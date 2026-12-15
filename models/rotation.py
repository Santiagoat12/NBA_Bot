"""Conservative availability scenarios; excludes future games from role estimates."""
from datetime import datetime, timezone
import math
from utils.teams import normalize_name
from utils.player_aliases import canonical_player

# Una baja de banca por debajo de este umbral no bloquea al resto del equipo.
TRIVIAL_ABSENCE_MINUTES = 18.0
# Estrellas no confirmadas (GTD/QUESTIONABLE/DAY-TO-DAY) solo alertan desde aqui.
QUESTIONABLE_STAR_MINUTES = 22.0
# Núcleo del equipo y deteccion de titulares sentados.
CORE_MIN_SEASON_MINUTES = 24.0
STAR_MIN_SEASON_MINUTES = 26.0
BENCHED_STAR_MAX_SHARE = 0.45
# Afinidad posicional en la redistribucion de minutos y uso.
POSITION_AFFINITY = 1.35
POSITION_AFFINITY_MIN_MISSING = 12.0
POSITION_RATE_BONUS = 1.15
POSITION_RATE_MIN_MISSING = 16.0
RATE_BUMP_CAP = 0.16

def key(name):return normalize_name(canonical_player(name or ""))
def position_group(value):
    value=str(value or "").upper()
    return "G" if "G" in value else "C" if "C" in value else "F"

def _team_latest_game_date(team_stats, before):
    dates=set()
    for stat in team_stats.values():
        for date in stat.get("game_dates") or []:
            text=str(date)[:10]
            if text<before:dates.add(text)
    return max(dates) if dates else None

def _minutes_for_date(stat, date):
    dates=[str(d)[:10] for d in stat.get("game_dates") or []]
    minutes=stat.get("minutes_logs") or []
    if len(dates)!=len(minutes):return None
    for row_date,row_minutes in zip(dates,minutes):
        if row_date==date:
            try:
                value=float(row_minutes)
                return value if math.isfinite(value) else None
            except (TypeError,ValueError):return None
    return None

def _detect_recent_benched_stars(team_stats, own, before, out_keys):
    """Titulares (>=26 min) que descansaron o jugaron <45% en el ultimo partido del equipo.

    Solo usa fechas estrictamente anteriores a ``before``: no hay fuga temporal.
    Acepta ``minutes_logs`` con ``None``/DNP sin romper la evaluacion.
    """
    latest=_team_latest_game_date(team_stats,before)
    if not latest:return []
    benched=[]
    for ident,stat in team_stats.items():
        if ident==own or ident in out_keys:continue
        try:min_season=float(stat.get("min_season") or 0.0)
        except (TypeError,ValueError):continue
        if not math.isfinite(min_season) or min_season<STAR_MIN_SEASON_MINUTES or not stat.get("game_dates"):continue
        if len(stat.get("game_dates") or [])!=len(stat.get("minutes_logs") or []):continue
        played=_minutes_for_date(stat,latest)
        player=stat.get("player") or ident
        if played is None or played<=0:
            benched.append(dict(player=player,minutes=0.0,min_season=round(min_season,1),
                game_date=latest,reason="no jugó el último partido del equipo"))
        elif played<BENCHED_STAR_MAX_SHARE*min_season:
            benched.append(dict(player=player,minutes=round(played,1),min_season=round(min_season,1),
                game_date=latest,reason=f"jugó {played:.1f} min (<45% de {min_season:.1f})"))
    return benched

def scoped_injuries(injuries, match_key):
    game=(injuries.get("by_event") or {}).get(match_key)
    if not game:return injuries
    # A submitted official report is complete for that team and game. Available
    # overrides an old generic OUT record, but never a newer injury update.
    teams={t:list(rows) for t,rows in (injuries.get("by_team") or {}).items()}
    for team,status in game.get("teams",{}).items():
        if status=="submitted":
            rows=[dict(r) for r in game.get("by_team",{}).get(team,[])]
            known={key(r["player"]):r for r in rows}
            for fallback in teams.get(team,[]):
                try:newer=datetime.fromisoformat(fallback["updated_at"])>datetime.fromisoformat(game["report_at"])
                except (ValueError,TypeError,KeyError):newer=False
                if newer:known[key(fallback["player"])]=fallback
            teams[team]=list(known.values())
    players={key(r.get("player")):r for rows in teams.values() for r in rows}
    return {**injuries,"by_team":teams,"by_player":players,"event_availability":game}

def dated_logs(stat, market, before):
    dates=stat.get("game_dates") or [];minutes=stat.get("minutes_logs") or []
    values=(stat.get("game_logs") or {}).get(market) or []
    if len(dates)!=len(minutes) or len(dates)!=len(values):return []
    result=[]
    for date,minute,value in zip(dates,minutes,values):
        try:
            if str(date)[:10]<before and math.isfinite(float(minute)) and float(minute)>0 and math.isfinite(float(value)):
                result.append((str(date)[:10],float(minute),float(value)))
        except (TypeError,ValueError):continue
    return sorted(result)

def _played_dates(stat, market, before):
    """Fechas < before en las que el jugador jugo (>=5 min).

    Si faltan logs del mercado concreto se usa ``minutes_logs`` para no tratar
    una estrella con datos parciales como si no tuviera historial.
    """
    rows=dated_logs(stat,market,before)
    if rows:return {date for date,minute,_ in rows if minute>=5}
    dates=stat.get("game_dates") or [];minutes=stat.get("minutes_logs") or []
    if not dates:return set()
    if len(dates)!=len(minutes):
        # Sin minutes_logs alineados, un game_date registrado implica partido jugado.
        return {str(date)[:10] for date in dates if str(date)[:10]<before}
    played=set()
    for date,minute in zip(dates,minutes):
        try:
            if str(date)[:10]<before and math.isfinite(float(minute)) and float(minute)>=5:
                played.add(str(date)[:10])
        except (TypeError,ValueError):continue
    return played

def recent_form(stat, market, line, before):
    rows=dated_logs(stat,market,before)
    if not rows:return {"n":0}
    vals=[v for _,_,v in rows];last=vals[-5:];streak=0
    for v in reversed(vals):
        if v>line:streak+=1
        else:break
    return dict(n=len(vals),l5=round(sum(last)/len(last),2),l10=round(sum(vals[-10:])/len(vals[-10:]),2),
        last=vals[-1],over_hits_l5=sum(v>line for v in last),over_streak=streak,
        last_game_date=rows[-1][0],note="Forma reciente; una racha no garantiza el siguiente resultado")

def build_rotation_context(pstat, market, stats, injuries, match_key, base_minutes):
    before=str(match_key).rsplit("_",1)[-1];team=pstat.get("team");own=key(pstat.get("player"))
    team_stats={key(s.get("player") or k):s for k,s in stats.items() if s.get("team")==team}
    records={key(r.get("player")):r for r in injuries.get("by_team",{}).get(team,[]) if key(r.get("player"))!=own}
    recent=dated_logs(pstat,market,before)[-5:];recent_dates=[d for d,_,_ in recent]
    core_ranked=[k for k,_ in sorted(
        ((ident,float(stat.get("min_season") or 0.0)) for ident,stat in team_stats.items()
         if float(stat.get("min_season") or 0.0)>=CORE_MIN_SEASON_MINUTES),
        key=lambda kv:(-kv[1],kv[0]))[:3]]
    core_keys=set(core_ranked)
    soft_statuses={"QUESTIONABLE","GTD","DAY-TO-DAY","GAME TIME DECISION"}
    absences=[];missing=0.;removed=0.;uncertain=False;questionable_stars=[]
    for ident,record in records.items():
        status=str(record.get("status","")).upper()
        if status not in {"OUT","DOUBTFUL","QUESTIONABLE","GTD","DAY-TO-DAY","GAME TIME DECISION"}:continue
        teammate=team_stats.get(ident,{})
        minute=float(teammate.get("min_season") or record.get("minutes") or 0)
        if minute<=0:continue
        played=_played_dates(teammate,market,before)
        first=min(played) if played else None
        eligible=[d for d in recent_dates if first and d>=first]
        presence=sum(d in played for d in eligible)/len(eligible) if eligible else None
        # A long absence already embedded in the recent baseline gets no new bump.
        if presence is None:
            stamp=str(record.get("updated_at") or "")[:10]
            presence=1. if stamp and stamp>=before else .5
            # Fondo de banca sin historial no debe bloquear a todo el equipo.
            if minute>=TRIVIAL_ABSENCE_MINUTES:uncertain=True
        confirmed=status=="OUT"
        missing+=minute*presence if confirmed else 0
        production=float((teammate.get("season") or {}).get(market) or 0)
        removed+=production*presence if confirmed else 0
        if not confirmed and status in soft_statuses and minute>=QUESTIONABLE_STAR_MINUTES:
            uncertain=True
            questionable_stars.append(dict(player=record.get("player"),status=status,minutes=round(minute,1)))
        pos_group=position_group(teammate.get("position") or record.get("position") or "")
        absences.append(dict(player=record.get("player"),status=status,baseline_presence=round(presence,3),
            minutes=round(minute,1),new_missing_minutes=round(minute*presence,1) if confirmed else 0,
            already_in_baseline=presence==0,source=record.get("source") or "ESPN",
            position=pos_group,is_star=bool(minute>=STAR_MIN_SEASON_MINUTES or ident in core_keys)))
    out={ident for ident,r in records.items() if str(r.get("status","")).upper() in {"OUT","DOUBTFUL"}}
    benched_stars=_detect_recent_benched_stars(team_stats,own,before,out)
    star_absences=[a for a in absences if a["status"]=="OUT" and a["new_missing_minutes"]>=10.0 and a["is_star"]]
    missing_by_group={"G":0.0,"F":0.0,"C":0.0}
    for a in absences:
        if a["status"]=="OUT":missing_by_group[a["position"]]+=a["new_missing_minutes"]
    own_group=position_group(pstat.get("position") or (team_stats.get(own) or {}).get("position") or "")
    active={k:s for k,s in team_stats.items() if k not in out}
    def baseline(s):return max(0.,float(s.get("min_l5") or s.get("min_season") or 0))
    headroom={k:max(0,min(40,baseline(s)+8)-baseline(s)) for k,s in active.items()}
    weights={k:room*(.7+.3*min(1,baseline(active[k])/30)) for k,room in headroom.items()}
    # Afinidad posicional: el grupo que pierde minutos absorbe mas reparto.
    for ident in weights:
        if missing_by_group.get(position_group(active[ident].get("position") or ""),0.0)>=POSITION_AFFINITY_MIN_MISSING:
            weights[ident]*=POSITION_AFFINITY
    budget=min(missing,max(0,240-sum(baseline(s) for s in active.values())))
    total_weight=sum(weights.values())
    added=min(headroom.get(own,0),budget*weights.get(own,0)/max(total_weight,1))
    projected_minutes=min(44,max(0,base_minutes)+added)
    active_production=sum(float((s.get("l5") or s.get("season") or {}).get(market) or 0) for s in active.values())
    rate_bump=.35*removed/max(1,active_production+removed)
    if missing_by_group.get(own_group,0.0)>=POSITION_RATE_MIN_MISSING:
        rate_bump*=POSITION_RATE_BONUS
    rate_bump=min(RATE_BUMP_CAP,rate_bump)
    # Past games in the same absence configuration provide a separate, shrunk scenario.
    impactful=[a for a in absences if a["status"]=="OUT" and a["new_missing_minutes"]>=8]
    def absence_splits(configured):
        absent=[];present=[]
        for day,minute,value in dated_logs(pstat,market,before):
            known=True;any_present=False
            for a in configured:
                played=_played_dates(team_stats.get(key(a["player"]),{}),market,before)
                if not played or day<min(played):known=False;break
                if day in played:any_present=True
            if known and configured:(present if any_present else absent).append((minute,value))
        return absent,present
    absent,present=absence_splits(impactful)
    empirical_n=len(absent)
    empirical_fallback=False
    primary_out=None
    if impactful and len(absent)<3:
        # Con varias bajas simultaneas la interseccion de todos los OUT suele ser
        # minuscula. Antes de descartar el ajuste empirico se usa como respaldo la
        # muestra historica sin el companero OUT que libera mas minutos.
        primary=max(impactful,key=lambda a:a["new_missing_minutes"])
        alt_absent,alt_present=absence_splits([primary])
        absent,present=alt_absent,alt_present
        empirical_n=len(absent)
        empirical_fallback=True
        primary_out=primary["player"]
    if len(absent)>=3 and len(present)>=3:
        old_rate=sum(v for m,v in present)/max(1,sum(m for m,v in present))
        new_rate=sum(v for m,v in absent)/max(1,sum(m for m,v in absent))
        shrink=len(absent)/(len(absent)+8)
        empirical=max(-.12,min(.20,(new_rate/max(.01,old_rate)-1)*shrink))
        rate_bump=.5*rate_bump+.5*empirical
    rate_bump=max(-.12,min(RATE_BUMP_CAP,rate_bump))
    game=injuries.get("event_availability") or {}
    reported=game.get("teams",{}).get(team)=="submitted"
    production_feed=bool(injuries.get("fetched_at"))
    availability_unverified=production_feed and not reported
    major=missing>=24 or sum(a["new_missing_minutes"]>=12 for a in absences)>=2
    hard_uncertain=bool((uncertain and (missing>=12.0 or bool(questionable_stars))) or availability_unverified)
    review=bool(hard_uncertain or (major and empirical_n<5))
    if any(((a["new_missing_minutes"]>=24.0 and added>=3.0) or a["new_missing_minutes"]>=36.0) for a in star_absences):
        role_elevation="high"
    elif missing>=14.0 and added>=1.5:
        role_elevation="moderate"
    else:
        role_elevation="none"
    advisory_beneficiary=bool(major and not availability_unverified and not questionable_stars
        and (added>=1.5 or rate_bump>=0.02))
    key_absences=star_absences or [a for a in absences if a["status"]=="OUT" and a["new_missing_minutes"]>=10.0]
    advisory_note=""
    if key_absences:
        names=", ".join(a["player"] for a in key_absences[:3])
        detail=f"({names} OUT · {missing:.0f} min liberados, +{added:.1f} min est.) — confirmar quinteto titular"
        if role_elevation=="high":
            advisory_note=f"Protagonismo elevado por bajas clave {detail}"
        elif role_elevation=="moderate":
            advisory_note=f"Protagonismo moderado por bajas clave {detail}"
        else:
            advisory_note=f"Bajas clave {detail}"
    if benched_stars:
        names=", ".join(b["player"] for b in benched_stars[:3])
        bench_note=f"Estrellas en banca en el último juego ({names}) — revisar rotación y minutos antes de apostar"
        advisory_note=(advisory_note+" · "+bench_note) if advisory_note else bench_note
    factor=projected_minutes/max(1,base_minutes)*(1+rate_bump) if base_minutes>0 else 1.
    return dict(absences=absences,missing_minutes=round(missing,1),added_minutes=round(added,2),
        expected_minutes=round(projected_minutes,2),rate_multiplier=round(1+rate_bump,4),
        multiplier=round(min(1.35,max(.85,factor)),4),major_change=major,needs_review=review,
        hard_uncertain=hard_uncertain,questionable_stars=questionable_stars,
        questionable_star_names=[q["player"] for q in questionable_stars],
        core_keys=core_ranked,star_absences=star_absences,benched_stars=benched_stars,
        benched_star_names=[b["player"] for b in benched_stars],
        role_elevation=role_elevation,advisory_beneficiary=advisory_beneficiary,advisory_note=advisory_note,
        availability_verified=reported,availability_source="NBA oficial" if reported else "ESPN / sin confirmación de partido",
        report_at=game.get("report_at") or injuries.get("fetched_at"),historical_absent_games=empirical_n,
        empirical_fallback=empirical_fallback,primary_out=primary_out,
        reason="Rotación alterada; revisar minutos y uso antes de interpretar el edge" if review else "Contexto de bajas incorporado",
        lineup_status="Titularidad no confirmada; OUT y suplente son estados distintos")
