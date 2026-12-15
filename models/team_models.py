"""Team Elo, schedule-adjusted ridge and robust margin distributions, in paper mode."""
from collections import defaultdict
from datetime import datetime, timezone
import math

import numpy as np
from scipy import stats
from models.model_lab import metrics
from models.quote_board import local_quotes,parse_time
from utils.model_identity import model_fingerprint

NAMES={"elo":"Elo","ridge_normal":"Ridge + Normal","ridge_student":"Ridge + Student-t","ewma":"EWMA + Normal"}


def _feature(home,away,teams,total=False):
    x=np.zeros(len(teams)+1);x[0]=1
    for team,sign in ((home,1),(away,1 if total else -1)):
        if team in teams:x[teams.index(team)+1]+=sign
    return x


def fit_team_state(games):
    teams=sorted({g[k] for g in games for k in ("home","away")})
    if not games:return {}
    X=np.array([_feature(g["home"],g["away"],teams) for g in games])
    T=np.array([_feature(g["home"],g["away"],teams,True) for g in games])
    y=np.array([g["margin"] for g in games]);z=np.array([g["total"] for g in games])
    penalty=np.diag([2.]+[20.]*len(teams))
    prior_m=np.zeros(len(teams)+1);prior_m[0]=4
    prior_t=np.zeros(len(teams)+1);prior_t[0]=460
    inv=np.linalg.inv(X.T@X+penalty)
    m=inv@(X.T@y+prior_m)
    total=np.linalg.solve(T.T@T+penalty,T.T@z+prior_t)
    df=float(np.trace(inv@(X.T@X)))
    sigma=float(np.sqrt(np.sum((y-X@m)**2)/max(20,len(games)-df)))
    sigma=max(9.,min(22.,sigma))
    sigma_total=max(12.,min(30.,float(np.std(z-T@total,ddof=1)) if len(games)>1 else 20.))
    elo=defaultdict(lambda:1500.);net=defaultdict(float);points=defaultdict(lambda:230.);counts=defaultdict(int)
    for g in games:
        h,a=g["home"],g["away"]
        p=1/(1+10**(-(elo[h]-elo[a]+65)/400))
        change=20*((g["margin"]>0)-p);elo[h]+=change;elo[a]-=change
        net[h]=.85*net[h]+.15*(g["margin"]-2);net[a]=.85*net[a]-.15*(g["margin"]-2)
        for t in (h,a):points[t]=.9*points[t]+.1*g["total"];counts[t]+=1
    return dict(teams=teams,margin_coef=m.tolist(),total_coef=total.tolist(),inverse=inv.tolist(),
                sigma=sigma,sigma_total=sigma_total,elo=dict(elo),net=dict(net),counts=dict(counts))


def forecast_match(state,home,away):
    teams=state["teams"]
    x=_feature(home,away,teams);t=_feature(home,away,teams,True)
    margin=float(x@np.array(state["margin_coef"]));total=float(t@np.array(state["total_coef"]))
    sigma=state["sigma"]*math.sqrt(1+float(x@np.array(state["inverse"])@x))
    elo=state.get("elo") or {}
    p_elo=1/(1+10**(-(elo.get(home,1500)-elo.get(away,1500)+65)/400))
    ewma=.75*(state.get("net",{}).get(home,0)-state.get("net",{}).get(away,0))+2
    probabilities=dict(elo=p_elo,ridge_normal=float(stats.norm.cdf(margin/sigma)),
        ridge_student=float(stats.t.cdf(margin/(sigma*math.sqrt(6/8)),df=8)),
        ewma=float(stats.norm.cdf(ewma/state["sigma"])))
    return dict(margin=margin,total=total,sigma=sigma,sigma_total=state["sigma_total"],
                win_probabilities=probabilities,ewma_margin=ewma)


def train_team_models(games):
    dates=sorted({g["date"] for g in games})
    records=[];past=[]
    for date in dates:
        today=[g for g in games if g["date"]==date]
        if len(past)>=60:
            state=fit_team_state(past)
            for g in today:
                f=forecast_match(state,g["home"],g["away"])
                records.append(dict(date=date,y=float(g["margin"]>0),actual_margin=g["margin"],
                    actual_total=g["total"],**f))
        past.extend(today)
    results={}
    cutoff=dates[max(0,int(len(dates)*.65)-1)] if dates else None
    train=[r for r in records if r["date"]<=cutoff]
    test=[r for r in records if r["date"]>cutoff]
    weights={"elo":1.}
    proposed={"elo":1.}
    if train and test:
        train_scores={n:metrics([r["win_probabilities"][n] for r in train],[r["y"] for r in train]) for n in NAMES}
        contenders=sorted((n for n in NAMES if n!="elo"),key=lambda n:train_scores[n]["log_loss"])[:2]
        ww=np.exp(-8*np.array([train_scores[n]["log_loss"] for n in contenders]))
        proposed={"elo":.6,**{n:.4*float(w/ww.sum()) for n,w in zip(contenders,ww)}}
        yy=[r["y"] for r in test]
        results={n:metrics([r["win_probabilities"][n] for r in test],yy) for n in NAMES}
        blend=[sum(w*r["win_probabilities"][n] for n,w in proposed.items()) for r in test]
        results["ensemble"]=metrics(blend,yy)
        # Diagnostic selection stays in paper; no pretense of historical-priced ROI.
        if len(test)>=80 and results["ensemble"]["brier"]<results["elo"]["brier"] and results["ensemble"]["log_loss"]<results["elo"]["log_loss"]:
            weights=proposed
    return dict(fingerprint=model_fingerprint(),trained_at=datetime.now(timezone.utc).isoformat(),
        state=fit_team_state(games),history_games=len(games),train_n=len(train),test_n=len(test),
        train_through=cutoff,metrics=results,labels={**NAMES,"ensemble":"Ensamble en papel"},
        active_win_weights=weights,proposed_win_weights=proposed,paper_only=True,
        margin_mae=float(np.mean([abs(r["margin"]-r["actual_margin"]) for r in test])) if test else None,
        total_mae=float(np.mean([abs(r["total"]-r["actual_total"]) for r in test])) if test else None,
        warning="Evaluación temporal con resultados oficiales; sin cuotas históricas. Ganador, spread y total en papel.")


def game_projections(colombia,model):
    if not model or model.get("fingerprint")!=model_fingerprint() or not model.get("state"):
        return []
    state=model["state"];by_match=defaultdict(list)
    for q in local_quotes(colombia):by_match[q["match_key"]].append(q)
    games=[]
    for key,event in (colombia.get("events") or {}).items():
        start=parse_time(event.get("start_time"))
        h,a=event.get("home_abbr"),event.get("away_abbr")
        if not start or start<=datetime.now(timezone.utc) or h not in state["teams"] or a not in state["teams"]:
            continue
        f=forecast_match(state,h,a)
        weights=model["active_win_weights"]
        ph=sum(w*f["win_probabilities"][n] for n,w in weights.items())
        prices={}
        for q in by_match[key]:
            market=q["market"]
            if market not in ("moneyline","spread","total"):continue
            line=q.get("line")
            if market=="moneyline":
                p=ph if q["selection"]==h else 1-ph
            elif market=="spread" and line is not None:
                mu=f["margin"] if q["selection"]==h else -f["margin"]
                p=float(stats.t.sf((-line-mu)/(f["sigma"]*math.sqrt(6/8)),df=8))
            elif market=="total" and line is not None:
                p=float(stats.norm.sf((line-f["total"])/f["sigma_total"]))
                if q["selection"]=="Under":p=1-p
            else:continue
            ident=(market,q["selection"],line)
            if ident in prices and prices[ident]["odds"]>=q["odds"]:continue
            push_unknown=line is not None and float(line).is_integer()
            prices[ident]=dict(market=market,selection=q["selection"],line=line,
                bookmaker=q["bookmaker"],odds=q["odds"],prob_pct=round(p*100,1),
                ev_pct=None if push_unknown else round((p*q["odds"]-1)*100,2),
                bettable=False,signal_status="PAPER_SIGNAL",stake_cop=0)
        choices=sorted((v for v in prices.values() if 1.35<=v["odds"]<=3.8),
                       key=lambda v:-(v["ev_pct"] if v["ev_pct"] is not None else -100))
        games.append(dict(match_key=key,match_name=event.get("match_name",f"{a} @ {h}"),
            start_time=start.isoformat(),home=h,away=a,home_win_prob_pct=round(ph*100,1),
            away_win_prob_pct=round((1-ph)*100,1),expected_home_margin=round(f["margin"],1),
            expected_total=round(f["total"],1),margin_interval80=[round(f["margin"]-1.282*f["sigma"],1),round(f["margin"]+1.282*f["sigma"],1)],
            candidate_win_probs={n:round(p*100,1) for n,p in f["win_probabilities"].items()},
            observations_home=state["counts"].get(h,0),observations_away=state["counts"].get(a,0),
            markets=choices[:8],paper_only=True))
    return sorted(games,key=lambda g:g["start_time"])
