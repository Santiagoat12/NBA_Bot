"""Chronological model tournament. No historical odds => no betting ROI claim."""
from collections import defaultdict
from datetime import datetime, timezone
import math

import numpy as np
import config
from models.distributions import (over_under_probability, poisson_over_under,
    negative_binomial_over_under, truncated_normal_over_under, _projected_empirical, _finish)
from models.quant_v4 import _filter_clean_minute_pairs, project_minutes_and_rate
from models.validation import HOLDOUT_SPLIT, SELECTION_SPLITS, require_selection_split
from utils.model_identity import model_fingerprint

MARKETS=("player_points","player_rebounds","player_assists","player_threes",
         "player_pra","player_pr","player_pa","player_ra")
CANDIDATES=("current","poisson","negative_binomial","normal","empirical")
LABELS={"current":"Minutos × tasa / actual","poisson":"Poisson",
        "negative_binomial":"Binomial negativa","normal":"Normal truncada",
        "empirical":"Empírica discreta","ensemble":"Ensamble conservador"}


def candidate_distribution(name,stat,projection,std,line,samples=None,extra=None):
    if name=="current":
        clean={k:v for k,v in (extra or {}).items() if not k.startswith("ensemble_")}
        return over_under_probability(stat,projection,std,line,samples=samples,extra=clean)
    if name=="poisson":
        return poisson_over_under(projection,line)
    if name=="negative_binomial":
        return negative_binomial_over_under(projection,max(projection,std**2),line)
    if name=="normal":
        return truncated_normal_over_under(projection,std,line)
    if name=="empirical" and samples is not None and len(samples)>=3:
        return _projected_empirical(np.asarray(samples,dtype=float),projection,line)
    return None


def ensemble_distribution(stat,projection,std,line,samples,extra):
    weights=(extra or {}).get("ensemble_weights") or {}
    samples=samples if samples is not None else (extra or {}).get("ensemble_samples")
    parts=[]
    for name,w in weights.items():
        if name not in CANDIDATES or not math.isfinite(float(w)) or float(w)<=0:
            continue
        d=candidate_distribution(name,stat,projection,std,line,samples,extra)
        if d:parts.append((float(w),d))
    if not parts:
        return candidate_distribution("current",stat,projection,std,line,samples,extra)
    total=sum(w for w,d in parts)
    over=sum(w*d["p_over_uncond"] for w,d in parts)/total
    under=sum(w*d["p_under_uncond"] for w,d in parts)/total
    push=sum(w*d["p_push"] for w,d in parts)/total
    return _finish(over,under,push,"ensemble_discrete")


def metrics(p,y):
    p=np.clip(np.asarray(p,dtype=float),1e-6,1-1e-6);y=np.asarray(y,dtype=float)
    if not p.size:return dict(n=0,brier=None,log_loss=None,accuracy_pct=None,ece=None)
    ece=0
    for lo in (0,.2,.4,.6,.8):
        mask=(p>=lo)&(p<lo+.2+(1e-8 if lo==.8 else 0))
        if mask.any():ece+=float(mask.mean())*abs(float(p[mask].mean()-y[mask].mean()))
    return dict(n=int(p.size),brier=float(np.mean((p-y)**2)),
        log_loss=float(-np.mean(y*np.log(p)+(1-y)*np.log(1-p))),
        accuracy_pct=float(np.mean((p>=.5)==y))*100,ece=ece)


def select_ensemble_parameters(training_metrics, *, selection_split="train"):
    """Fit candidate selection + weights using an allowed selection split only.

    ``test`` is a one-shot holdout: passing it here raises instead of silently
    optimizing on the final evaluation block (R4). Only ``train``/``val`` are
    accepted; model_lab's chronological training block is a subset of them.
    """
    require_selection_split(selection_split)
    contenders = sorted(
        (n for n in CANDIDATES if n != "current"),
        key=lambda n: training_metrics[n]["log_loss"],
    )[:2]
    values = np.exp(-8 * np.array([training_metrics[n]["log_loss"] for n in contenders]))
    proposed = {"current": .6}
    proposed.update({n: .4 * float(w / values.sum()) for n, w in zip(contenders, values)})
    return {"selected_candidates": contenders, "proposed_weights": proposed}


def select_ensemble_weights(training_metrics, *, selection_split="train"):
    """Compat helper returning only the fitted weights."""
    return select_ensemble_parameters(
        training_metrics, selection_split=selection_split
    )["proposed_weights"]


def train_registry(player_stats,max_players=150):
    entries=[e for e in player_stats.values() if isinstance(e,dict) and len(e.get("minutes_logs") or [])>=7
             and len(e.get("game_dates") or [])==len(e.get("minutes_logs") or [])]
    # Rank by minutes already known before each player's first evaluated forecast.
    entries.sort(key=lambda e:(-float(np.mean(e["minutes_logs"][:6])),str(e.get("player") or "")))
    records=defaultdict(list)
    for entry in entries[:max_players]:
        dates=entry["game_dates"];mins=entry["minutes_logs"]
        if [str(d)[:10] for d in dates] != sorted(str(d)[:10] for d in dates):
            continue
        for stat in MARKETS:
            vals=(entry.get("game_logs") or {}).get(stat) or []
            if len(vals)!=len(mins):continue
            for t in range(6,len(vals)):
                date=str(dates[t])[:10]
                if not date[:4].isdigit():continue
                raw_past=[float(x) for x in vals[:t]];raw_pm=[float(x) for x in mins[:t]]
                # Exclude games truncated by injury so they do not skew averages or
                # minutes/rate calibration.
                keep_idx,pm=_filter_clean_minute_pairs(list(range(len(raw_pm))),raw_pm)
                keep=[int(i) for i in keep_idx]
                if len(keep)<5:continue
                past=[raw_past[i] for i in keep]
                avg=float(np.mean(past))
                if avg<=.2:continue
                line=math.floor(.5*avg+.5*float(np.median(past)))+.5
                snapshot=dict(gp=len(past),min_season=float(np.mean(pm)),season={stat:avg},
                              game_logs={stat:past},minutes_logs=pm)
                if stat=="player_threes":
                    attempts=(entry.get("volume_logs") or {}).get("fg3a") or []
                    if len(attempts)>=t:
                        aa=[float(attempts[i]) for i in keep]
                        snapshot["volume_logs"]={"fg3a":aa}
                        snapshot["shooting"]=dict(fg3a_total=sum(aa),fg3m_total=sum(past),
                                                 fg3a_per_min=sum(aa)/max(1,sum(pm)))
                dec=project_minutes_and_rate(snapshot,stat,avg)
                std=max(.5,float(np.std(past,ddof=1)))
                probs={name:candidate_distribution(name,stat,dec["base_projection"],std,line,
                        past,dec.get("dist_extra"))["p_over"] for name in CANDIDATES}
                records[stat].append(dict(date=date,y=float(vals[t]>line),probs=probs))
    report={}
    for stat,rows in records.items():
        dates=sorted({r["date"] for r in rows})
        if len(dates)<4:continue
        cutoff=dates[max(1,int(len(dates)*.6))-1]
        train=[r for r in rows if r["date"]<=cutoff]
        test=[r for r in rows if r["date"]>cutoff]
        if not train or not test:continue
        ytrain=[r["y"] for r in train];ytest=[r["y"] for r in test]
        training={name:metrics([r["probs"][name] for r in train],ytrain) for name in CANDIDATES}
        # Selection and weights use training days only, with 60% shrinkage to the incumbent.
        selection=select_ensemble_parameters(training, selection_split="train")
        proposed=selection["proposed_weights"]
        ensemble=[sum(w*r["probs"][n] for n,w in proposed.items()) for r in test]
        results={name:metrics([r["probs"][name] for r in test],ytest) for name in CANDIDATES}
        results["ensemble"]=metrics(ensemble,ytest)
        yp=np.array(ytest);base=np.array([r["probs"]["current"] for r in test])
        gains=(base-yp)**2-(np.asarray(ensemble)-yp)**2
        clusters=defaultdict(list)
        for i,row in enumerate(test):clusters[row["date"]].append(i)
        groups=[np.array(v) for v in clusters.values()]
        rng=np.random.default_rng(420)
        boot=[]
        for _ in range(600):
            idx=np.concatenate([groups[j] for j in rng.integers(0,len(groups),len(groups))])
            boot.append(float(gains[idx].mean()))
        # Family-wise 5% threshold across the 8 markets, evaluated once.
        alpha=.05/len(MARKETS)
        ci=[float(x) for x in np.percentile(boot,[alpha/2*100,(1-alpha/2)*100])]
        enough=len(train)>=250 and len(test)>=150 and len(groups)>=7
        accepted=bool(enough and ci[0]>0 and results["ensemble"]["log_loss"]<results["current"]["log_loss"]
                      and results["ensemble"]["ece"]<=results["current"]["ece"])
        report[stat]=dict(train_n=len(train),test_n=len(test),train_through=cutoff,
            test_from=min(r["date"] for r in test),test_through=max(r["date"] for r in test),
            test_days=len(groups),candidate_metrics=results,training_metrics=training,
            selection_split="train",evaluation_split="test",
            selected_candidates=selection["selected_candidates"],
            proposed_weights=proposed,active_weights=proposed if accepted else {"current":1.0},
            brier_gain_ci=ci,ensemble_promoted=accepted,
            status="Ensamble supera al actual en evaluación temporal" if accepted else
                   "Se mantiene el actual; ensamble en observación",
            line_source="Líneas sintéticas .5, sin cuotas históricas; no mide rentabilidad")
    return dict(version=config.VERSION,fingerprint=model_fingerprint(),
        trained_at=datetime.now(timezone.utc).isoformat(),players=len(entries[:max_players]),
        markets=report,labels=LABELS,selection_protocol="Pesos en 60% de jornadas; evaluación en el 40% posterior",
        selection_splits=list(SELECTION_SPLITS),holdout_split=HOLDOUT_SPLIT,
        test_used_for_hyperparameter_selection=False,
        warning="La comparación retrospectiva no reemplaza la validación prospectiva ni demuestra ROI.")
