"""Deterministic reproducible fixture benchmark for Fase 17 scope/performance.

Builds a temporary SQLite DB with 6 synthetic events across 3 Bogota days
(2 today, 2 tomorrow, 2 later), 96 provider prop rows, and runs the real
refresh pipeline with synthetic providers. Fixtures are synthetic and never
touch staging or historical DBs.
"""
from __future__ import annotations

import argparse
import copy
import inspect
import json
import math
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
from storage.db import Database  # noqa: E402

BOGOTA = ZoneInfo("America/Bogota")


def _fixture_times(now: datetime):
    """Two events in the current Bogota day (pregame when possible), two tomorrow, two later."""
    local_now = now.astimezone(BOGOTA)
    today = local_now.date()
    end_today = datetime.combine(today + timedelta(days=1), datetime.min.time(), tzinfo=BOGOTA)
    remaining = (end_today - local_now).total_seconds()
    if remaining > 60 * 60:
        t1 = now + timedelta(minutes=20)
        t2 = now + timedelta(minutes=40)
    else:
        # Very close to local midnight: keep both inside today (may be past, still same scope day).
        t1 = end_today - timedelta(minutes=20)
        t2 = end_today - timedelta(minutes=10)
    tmr = datetime.combine(today + timedelta(days=1), datetime.min.time(), tzinfo=BOGOTA) + timedelta(hours=12)
    later = datetime.combine(today + timedelta(days=2), datetime.min.time(), tzinfo=BOGOTA) + timedelta(hours=12)
    return [t1, t2, tmr, tmr + timedelta(hours=2), later, later + timedelta(hours=2)]


def _fixture_spec(now: datetime):
    starts = _fixture_times(now)
    pairs = [("BOS", "LAL"), ("DEN", "PHX"), ("MIA", "NYK"), ("DAL", "PHI"), ("GSW", "TOR"), ("HOU", "MEM")]
    return [(home, away, start.isoformat()) for (home, away), start in zip(pairs, starts)]


def _build_fixture(db: Database, now: datetime):
    from utils.teams import make_match_key

    specs = _fixture_spec(now)
    players = {}
    stats = {}
    events = {}
    props = []
    for idx, (home, away, start_iso) in enumerate(specs):
        start = datetime.fromisoformat(start_iso)
        et_date = start.astimezone(ZoneInfo("America/New_York")).date().isoformat()
        mkey = make_match_key(home, away, et_date)
        events[mkey] = {
            "match_key": mkey, "match_name": f"{away} @ {home}",
            "home_abbr": home, "away_abbr": away,
            "home_team": home, "away_team": away,
            "start_time": start_iso, "is_live": False, "game_state": "pre",
        }
        for team in (home, away):
            for pidx in range(2):
                name = f"Fixture {home} {away} {team} {pidx}"
                key = name.lower()
                stats[key] = {
                    "player": name, "canonical_player": name, "team": team,
                    "player_id": f"p{idx}{team}{pidx}", "position": "G" if pidx % 2 == 0 else "F",
                    "min_season": 32.0, "gp": 12,
                    "minutes_logs": [32, 33, 31, 34, 32, 33, 31, 35, 32, 34, 33, 32],
                    "game_logs": {
                        "player_points": [20, 21, 22, 23, 24, 25, 20, 21, 22, 23, 24, 25],
                        "player_rebounds": [5, 6, 5, 7, 6, 5, 6, 5, 6, 5, 6, 5],
                        "player_assists": [4, 5, 4, 5, 4, 5, 4, 5, 4, 5, 4, 5],
                        "player_threes": [2, 2, 1, 3, 2, 2, 1, 3, 2, 2, 1, 3],
                        "player_pra": [29, 32, 31, 35, 34, 35, 30, 31, 32, 33, 34, 35],
                    },
                    "season": {"player_points": 22.0, "player_rebounds": 5.5, "player_assists": 4.5,
                               "player_threes": 2.0, "player_pra": 32.0},
                    "volume_logs": {"fg3a": [5, 6, 4, 7, 5, 6, 5, 6, 4, 7, 5, 6]},
                }
                players[key] = name
                for market, line, label in (("player_points", 20.5, "20.5"), ("player_assists", 4.5, "4.5")):
                    for book in ("BetPlay", "Rushbet"):
                        props.append({
                            "match_key": mkey, "match_name": f"{away} @ {home}",
                            "home_abbr": home, "away_abbr": away,
                            "player": name, "canonical_player": name, "team": team,
                            "market": market, "market_code": market, "line": line,
                            "line_label": label, "over_odds": 1.90, "under_odds": 1.95,
                            "bookmaker": book, "captured_at": (now - timedelta(minutes=2)).isoformat(),
                            "start_time": start_iso, "is_live": False,
                            "source_format": "over_under", "period": "full_game_including_overtime",
                            "overtime_included": True,
                            "rules_signature": f"{market}|kambi_full_game_including_overtime",
                        })
    raw = {
        "events": events, "props": props, "markets": [],
        "book_counts": {"BetPlay": len(events) * 8, "Rushbet": len(events) * 8},
        "errors": {}, "scraper_stats": {},
    }
    team_metrics = {t: {"pace": 100.0, "off_rtg": 114.0, "def_rtg": 108.0} for s in specs for t in (s[0], s[1])}
    return raw, stats, team_metrics, events


def _timed_wrapper(records, name, fn):
    def wrapper(*args, **kwargs):
        t0 = time.perf_counter()
        try:
            return fn(*args, **kwargs)
        finally:
            records[name] = records.get(name, 0.0) + (time.perf_counter() - t0)
    return wrapper


def run_benchmark(scope_day: str = "today") -> dict:
    from api import server
    from collectors import schedule_consensus

    tmp = tempfile.TemporaryDirectory(prefix="nba-fase17-bench-")
    db_path = Path(tmp.name) / "bench.sqlite"
    db = Database(str(db_path))
    now_real = datetime.now(timezone.utc)
    raw, stats, team_metrics, events = _build_fixture(db, now_real)
    # Seed player stats / std / team metrics as fresh snapshots.
    db.save_snapshot("player_stats", stats)
    db.save_snapshot("team_metrics", team_metrics)
    from collectors.nba_stats import build_player_std_snapshot
    db.save_snapshot("player_std", build_player_std_snapshot(copy.deepcopy(stats), {k: e["position"] for k, e in stats.items()}))

    timings = {}
    calls = {"provider_calls": 0, "provider_kwargs": None}
    original = {}

    def fake_fetch_all_colombia(*args, **kwargs):
        calls["provider_calls"] += 1
        calls["provider_kwargs"] = {k: (sorted(v) if isinstance(v, set) else v) for k, v in kwargs.items() if k != "scope_window"}
        t0 = time.perf_counter()
        out = copy.deepcopy(raw)
        timings["provider"] = timings.get("provider", 0.0) + (time.perf_counter() - t0)
        return out

    def patch(name, obj, value):
        original[name] = getattr(obj, name)
        setattr(obj, name, value)

    patch("fetch_all_colombia", server, fake_fetch_all_colombia)
    patch("fetch_nba_injuries", server, lambda **kwargs: {
        "by_player": {}, "by_team": {}, "official_report_at": now_real.isoformat(),
        "by_event": {
            mk: {"teams": {ev["home_abbr"]: "submitted", ev["away_abbr"]: "submitted"},
                 "by_team": {ev["home_abbr"]: [], ev["away_abbr"]: []}}
            for mk, ev in events.items()
        },
    })
    patch("fetch_back_to_back_teams", server, lambda *a, **k: {"team_b2b_type": {}, "team_b2b_by_date": {}})
    # Avoid network calendar; reconcile with events already from provider.
    patch("fetch_schedule", schedule_consensus, lambda db, now=None: {"games": []})
    patch("reconcile_schedule", schedule_consensus, lambda data, official: data)
    import collectors.availability as avail_mod
    patch("enrich_schedule", avail_mod, lambda data, now=None: data)

    def fake_enrich_availability(injuries, player_stats, events_in):
        by_event = {}
        for mk, ev in (events_in or {}).items():
            h = ev.get("home_abbr", "")
            a = ev.get("away_abbr", "")
            by_event[mk] = {
                "teams": {h: "submitted", a: "submitted"},
                "by_team": {h: [], a: []},
            }
        return {**(injuries or {}), "by_event": by_event}

    patch("enrich_availability", avail_mod, fake_enrich_availability)
    # Timed phase wrappers.
    for name in ("prepare_analysis_market_input", "audit_prop_pipeline", "annotate_market_availability", "annotate_market_identity"):
        if hasattr(server, name):
            fn = getattr(server, name)
            phase = "normalization" if name != "run_full_analysis" else "inference"
            patch(name, server, _timed_wrapper(timings, phase, fn))
    patch("run_full_analysis", server, _timed_wrapper(timings, "inference", server.run_full_analysis))
    patch("apply_trial_policy", server, _timed_wrapper(timings, "inference", server.apply_trial_policy))
    # Timed DB persistence methods.
    for name in ("save_snapshot", "save_colombia_raw", "record_odds_batch", "record_predictions", "sync_db"):
        if hasattr(db, name):
            fn = getattr(db, name)
            setattr(db, name, _timed_wrapper(timings, "persistence", fn))
    patch("db", server, db)
    sig = inspect.signature(server.perform_refresh)
    t0 = time.perf_counter()
    try:
        if "scope_day" in sig.parameters:
            result = server.perform_refresh(False, scope_day=scope_day)
        else:
            result = server.perform_refresh(False)
    finally:
        total = time.perf_counter() - t0
        for name, orig_fn in original.items():
            # restore module/instance attributes (db is special instance)
            if name == "db":
                server.db = orig_fn
            elif hasattr(server, name):
                setattr(server, name, orig_fn)
    picks_snap = None
    if result.get("pick_snapshot_id"):
        picks_snap = db.get_snapshot(result.get("pick_snapshot_id"))
    if picks_snap is None and result.get("picks_snapshot_id"):
        picks_snap = db.get_snapshot(result["picks_snapshot_id"])
    picks_data = (picks_snap or {}).get("data") or {}
    summary = result.get("summary") or {}
    counts = ((summary.get("props_funnel") or {}).get("counts") or {})
    stages = {s.get("key"): s.get("count") for s in (((summary.get("funnel") or {}).get("stages")) or [])}
    inputs = {}
    if result.get("analysis_run_manifest_snapshot_id"):
        manifest = db.get_snapshot(result["analysis_run_manifest_snapshot_id"]) or {}
        mdata = manifest.get("data") or {}
        inputs["analysis_scope"] = mdata.get("analysis_scope")
        inputs["input_roles"] = {i.get("role"): i.get("snapshot_id") for i in (mdata.get("input_snapshots") or [])}
        for role, item in (mdata.get("input_snapshots") or []).items() if isinstance(mdata.get("input_snapshots"), dict) else []:
            inputs[role] = item
        roles = {i.get("role"): i.get("snapshot_id") for i in (mdata.get("input_snapshots") or [])}
        if roles.get("colombia_market_input"):
            ci = db.get_snapshot(roles["colombia_market_input"]) or {}
            cdata = ci.get("data") or {}
            inputs["market_input_events"] = len(cdata.get("events") or {})
            inputs["market_input_props"] = len(cdata.get("props") or [])
            inputs["market_input_markets"] = len(cdata.get("markets") or [])
    out = {
        "fixture": {"events_total": len(events), "provider_prop_rows": len(raw["props"]), "scope_day": scope_day, "runtime_now_utc": now_real.isoformat()},
        "provider_calls": calls["provider_calls"],
        "provider_kwargs": calls["provider_kwargs"],
        "total_wall_ms": round(total * 1000.0, 2),
        "timings_ms": {k: round(v * 1000.0, 2) for k, v in sorted(timings.items())},
        "ok": bool(result.get("ok")),
        "events_count": summary.get("events_count"),
        "book_counts": summary.get("book_counts"),
        "funnel_stage_counts": stages,
        "props_funnel_counts": counts,
        "candidate_audit_rows": len(picks_data.get("candidate_audit") or []),
        "input_rejections_rows": len(picks_data.get("input_rejections") or []),
        "picks_total": sum(len(picks_data.get(k) or []) for k in ("tier_a", "tier_b", "tier_c")),
        "snapshots_total": len(db._connect().execute("SELECT id FROM snapshots").fetchall()),
        "manifest_present": bool(result.get("analysis_run_manifest_snapshot_id")),
        "picks_snapshot_id": result.get("picks_snapshot_id"),
        "inputs": inputs,
    }
    return out, tmp, original


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--scope-day", default="today")
    parser.add_argument("--output", default=None)
    args = parser.parse_args()
    # Each scope runs in a fresh process-safe temp DB; restore is in-process.
    result, tmp, _ = run_benchmark(args.scope_day)
    if args.output:
        Path(args.output).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    tmp.cleanup()


if __name__ == "__main__":
    main()
