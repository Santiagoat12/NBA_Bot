"""Prospective diagnostics on frozen forecasts; synthetic backtests cannot unlock readiness."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import math

import numpy as np
import config


def evaluate_predictions(rows, now=None):
    now = now or datetime.now(timezone.utc)
    seen = set()
    valid = []
    matured = []
    for row in sorted(rows,key=lambda r:(r['issued_at'],r.get('id',''))):
        if row.get('market_style','two_way') != 'two_way':
            continue
        if row["outcome_key"] in seen:
            continue
        # Freeze the first forecast of an outcome, including its settlement status.
        seen.add(row["outcome_key"])
        start = datetime.fromisoformat(row['start_time'].replace('Z','+00:00'))
        issued = datetime.fromisoformat(row['issued_at'].replace('Z','+00:00'))
        if start.tzinfo is None or issued.tzinfo is None or issued >= start:
            continue
        if row.get('result') in ('WON','LOST','VOID','EXCLUDED') or start <= now-timedelta(hours=6):
            matured.append(row)
        if row.get("result") not in ("WON", "LOST"):
            continue
        if row["issued_at"] >= row["start_time"]:
            continue
        valid.append(row)
    result = dict(n=len(valid), min_required=config.PAPER_TARGET_CALIBRATION_TOTAL,
                  match_days=0, brier_model=None, brier_market=None, log_loss_model=None,
                  log_loss_market=None, ece_model=None, ece_market=None,
                  brier_gain_ci95=None, flat_unit_roi_pct=None, passed=False,
                  reason="Faltan resultados prospectivos del modelo actual")
    resolved = [r for r in matured if r.get('result') in ('WON','LOST','VOID','EXCLUDED')]
    coverage = len(resolved)/len(matured) if matured else 0
    result.update(issued_unique=len(seen),matured=len(matured),resolved=len(resolved),
                  unresolved=len(matured)-len(resolved),coverage_pct=coverage*100,
                  voids=sum(r.get('result')=='VOID' for r in matured),
                  excluded=sum(r.get('result')=='EXCLUDED' for r in matured))
    if not valid:
        return result
    y = np.array([1.0 if r["result"] == "WON" else 0.0 for r in valid])
    p = np.clip([r["p_model"] for r in valid], 1e-6, 1 - 1e-6)
    m = np.clip([r["p_market"] for r in valid], 1e-6, 1 - 1e-6)
    loss_p, loss_m = (p-y)**2, (m-y)**2
    def logloss(q):
        return float(-np.mean(y*np.log(q)+(1-y)*np.log(1-q)))
    def ece(q):
        value = 0.0
        for lo in np.linspace(0, 0.8, 5):
            mask = (q >= lo) & (q < lo + 0.2 + (1e-8 if lo > 0.79 else 0))
            if mask.any():
                value += float(mask.mean()) * abs(float(q[mask].mean()-y[mask].mean()))
        return value
    groups = defaultdict(list)
    for i, row in enumerate(valid):
        # NBA event keys end with the ET match date; cluster correlated outcomes.
        groups[row["match_key"].rsplit("_", 1)[-1]].append(i)
    day_indices = [np.array(v) for v in groups.values()]
    ci = None
    if len(groups) >= 2:
        rng = np.random.default_rng(411)
        gains = []
        for _ in range(1000):
            idx = np.concatenate([day_indices[j] for j in rng.integers(0, len(day_indices), len(day_indices))])
            gains.append(float(np.mean((loss_m-loss_p)[idx])))
        ci = [float(x) for x in np.percentile(gains, [2.5, 97.5])]
    profits = [0 if r['result']=='VOID' else r["odds"]-1 if r["result"] == "WON" else -1
               for r in resolved if r['result']!='EXCLUDED']
    result.update(match_days=len(groups), brier_model=float(loss_p.mean()),
                  brier_market=float(loss_m.mean()), log_loss_model=logloss(p),
                  log_loss_market=logloss(m), ece_model=ece(p), ece_market=ece(m),
                  brier_gain_ci95=ci, flat_unit_roi_pct=float(np.mean(profits))*100)
    enough = len(valid) >= config.PAPER_TARGET_CALIBRATION_TOTAL and len(groups) >= 14 and coverage >= .98
    result["passed"] = bool(enough and ci and ci[0] > 0
                            and result["log_loss_model"] < result["log_loss_market"]
                            and result["ece_model"] <= result["ece_market"]
                            and result["flat_unit_roi_pct"] > 0)
    result["reason"] = ("Evidencia inicial favorable; revision manual requerida" if result["passed"]
                        else "Faltan 250 resultados / 14 jornadas, o no mejora al mercado con incertidumbre controlada")
    return result
