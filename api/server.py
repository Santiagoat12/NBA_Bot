"""API FastAPI v3.2 no bloqueante + dashboard + scheduler de closing lines."""

from __future__ import annotations

import asyncio
import copy
import contextlib
import hmac
import logging
import os
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request
from fastapi import status as http_status
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ConfigDict

import config
from collectors.colombia_scraper import capture_closing_lines, fetch_all_colombia
from collectors.injuries_b2b import fetch_back_to_back_teams, fetch_nba_injuries
from collectors.nba_stats import (
    build_player_std_snapshot,
    fetch_player_baselines,
    fetch_player_positions,
    fetch_team_advanced_metrics,
    resolve_player_entry,
)
from collectors.odds_api_contrast import fetch_odds_api_contrast
from models.hybrid_engine import run_full_analysis
from models.trial_policy import apply_trial_policy
from collectors.settlement_service import run_settlement
from models.trends import build_prop_insights
from models.backtest import run_walk_forward_backtest
from utils.model_identity import model_fingerprint, current_model_fingerprint, active_model_registry
from utils.privacy import public_payload
from storage.db import BankrollError, Database, ExposureLimitError

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("api.server")

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

db = Database(config.DB_PATH)
_refresh_lock = threading.Lock()
_refresh_state: Dict[str, Any] = {
    "running": False,
    "started_at": None,
    "finished_at": None,
    "last_error": None,
    "last_summary": None,
    "progress": 0,
    "stage": "idle",
    "message": "Sin refresco en curso",
}


def _set_progress(progress: int, stage: str, message: str) -> None:
    _refresh_state.update(
        {
            "progress": max(0, min(100, int(progress))),
            "stage": stage,
            "message": message,
        }
    )


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _snapshot_age_hours(snapshot: Optional[Dict[str, Any]]) -> Optional[float]:
    if not snapshot or not snapshot.get("created_at"):
        return None
    try:
        created = datetime.fromisoformat(str(snapshot["created_at"]).replace("Z", "+00:00"))
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - created).total_seconds() / 3600.0)
    except ValueError:
        return None


def _snapshot_fresh(snapshot: Optional[Dict[str, Any]]) -> bool:
    age = _snapshot_age_hours(snapshot)
    return age is not None and age <= config.STATS_TTL_HOURS


def verify_token(request: Request) -> None:
    """Toda escritura y /api/nba/contrast exigen API_TOKEN."""
    header = request.headers.get("X-API-Token", "")
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        header = auth[7:].strip() or header
    if not config.API_TOKEN or not header or not hmac.compare_digest(header, config.API_TOKEN):
        raise HTTPException(
            status_code=http_status.HTTP_401_UNAUTHORIZED,
            detail="API_TOKEN requerido",
        )


def _props_to_odds_rows(colombia: Dict[str, Any]) -> list[Dict[str, Any]]:
    rows: list[Dict[str, Any]] = []
    for prop in colombia.get("props", []) or []:
        for side, field in (("over", "over_odds"), ("under", "under_odds")):
            odds = prop.get(field)
            if odds:
                rows.append(
                    {
                        "captured_at": prop.get("captured_at") or _now_iso(),
                        "match_key": prop["match_key"],
                        "bookmaker": prop["bookmaker"],
                        "market": prop["market"],
                        "selection": prop.get("player", ""),
                        "line": prop.get("line"),
                        "odds": float(odds),
                        "player": prop.get("player"),
                        "side": side,
                    }
                )
    return rows


def _attach_spreads(colombia: Dict[str, Any]) -> Dict[str, Any]:
    """Propaga el spread del partido a los props para blowout risk."""
    from collectors.schedule_consensus import main_market_lines
    main=main_market_lines(colombia.get("markets",[]))
    for prop in colombia.get("props",[]):
        selected=main.get((prop.get("match_key"),"spread"))
        prop["spread"]=selected["line"] if selected else 0.0
        prop["main_spread_source"]=selected
    return colombia


def _blocked_analysis(reason: str, colombia: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "summary": {
            "version": config.VERSION,
            "blocked_reason": reason,
            "book_counts": colombia.get("book_counts", {}),
            "events_count": len(colombia.get("events") or {}),
            "tier_a_count": 0,
            "tier_b_count": 0,
            "tier_c_count": 0,
            "parlays_count": 0,
            "needs_review_count": 0,
            "funnel": {"stages": [], "reasons": [], "top_reason": None, "unmatched_players": []},
            "unmatched_players": [],
            "scraper": colombia.get("scraper_stats", {}),
            "scraper_stage": {},
        },
        "funnel": {"stages": [], "reasons": [], "top_reason": None, "unmatched_players": []},
        "unmatched_players": [],
        "tier_a": [],
        "tier_b": [],
        "tier_c": [],
        "parlays": [],
    }


def perform_refresh(refresh_stats: bool = False) -> Dict[str, Any]:
    """Refresco completo. El lock impide ejecuciones concurrentes."""
    if not _refresh_lock.acquire(blocking=False):
        return {"ok": False, "busy": True, "message": "Ya hay un refresco en curso"}
    _refresh_state.update(
        {"running": True, "started_at": _now_iso(), "finished_at": None, "last_error": None}
    )
    _set_progress(2, "scraping", "Consultando BetPlay, Rushbet, Stake y Betano")
    started = datetime.now(timezone.utc)
    try:
        logger.info("Iniciando refresco v%s (stats=%s)...", config.VERSION, refresh_stats)
        colombia = fetch_all_colombia(include_props=True)
        from collectors.availability import enrich_schedule
        colombia = enrich_schedule(colombia)
        from collectors.schedule_consensus import fetch_schedule,reconcile_schedule
        colombia = reconcile_schedule(colombia,fetch_schedule(db))
        colombia = _attach_spreads(colombia)
        _set_progress(35, "stats", "Cargando promedios y game logs NBA")

        cached_pstats = db.get_latest_snapshot("player_stats")
        cached_tmetrics = db.get_latest_snapshot("team_metrics")
        cached_std = db.get_latest_snapshot("player_std")
        block_reason = ""
        team_metrics: Dict[str, Dict[str, float]] = {}

        if refresh_stats or not _snapshot_fresh(cached_pstats) or not _stats_have_game_logs(cached_pstats):
            player_stats = fetch_player_baselines()
            if player_stats:
                db.save_snapshot("player_stats", player_stats)
            else:
                block_reason = "player_stats vencido y descarga vacia/fallida"
                player_stats = {}
        else:
            player_stats = cached_pstats["data"]
        _set_progress(55, "std", "Calculando varianza empirica y shrinkage")

        if refresh_stats or not _snapshot_fresh(cached_tmetrics):
            team_metrics = fetch_team_advanced_metrics()
            if team_metrics:
                db.save_snapshot("team_metrics", team_metrics)
            elif not block_reason:
                block_reason = "team_metrics vencido y descarga vacia/fallida"
                team_metrics = {}
        else:
            team_metrics = cached_tmetrics["data"]

        if refresh_stats or not _snapshot_fresh(cached_std):
            if player_stats:
                cached_positions = db.get_player_positions()
                positions = fetch_player_positions(player_stats, cached_positions=cached_positions)
                db.upsert_player_positions(positions)
                missing_positions = [k for k in player_stats if k not in positions]
                logger.info(
                    "[NBAStats] posiciones tras refresh: %s/%s, faltan %s",
                    len(player_stats) - len(missing_positions),
                    len(player_stats),
                    len(missing_positions),
                )
                player_std = build_player_std_snapshot(player_stats, positions)
                if player_std:
                    db.save_snapshot("player_std", player_std)
                elif not block_reason:
                    block_reason = "player_std vacio"
                    player_std = {}
            else:
                player_std = {}
        else:
            player_std = cached_std["data"]
        _set_progress(70, "context", "Consultando lesiones y Back-to-Back")

        injuries = fetch_nba_injuries(player_stats=player_stats)
        from collectors.availability import enrich_availability
        injuries = enrich_availability(injuries,player_stats,colombia.get("events") or {})
        event_dates = sorted({str(k).rsplit("_", 1)[-1] for k in (colombia.get("events") or {})})
        b2b = fetch_back_to_back_teams(event_dates or None)
        if injuries.get("error") and not block_reason:
            block_reason = f"lesiones: {injuries['error']}"
        if b2b.get("error") and not block_reason:
            block_reason = f"b2b: {b2b['error']}"
        _set_progress(82, "analysis", "Calculando edge, tiers y embudo")

        db.record_odds_batch(colombia.get("markets", []))
        db.record_odds_batch(_props_to_odds_rows(colombia))
        purged = db.purge_old_odds(config.ODDS_HISTORY_DAYS)
        if purged:
            logger.info("[DB] odds_history retenidas: %s filas eliminadas (>%s dias)", purged, config.ODDS_HISTORY_DAYS)

        bankroll = db.get_bankroll()
        if block_reason:
            analysis = _blocked_analysis(block_reason, colombia)
            logger.error("[Refresh] bloqueado: %s", block_reason)
        else:
            analysis = run_full_analysis(
                colombia_data=colombia,
                player_stats=player_stats,
                team_metrics=team_metrics,
                injuries=injuries,
                b2b_info=b2b,
                bankroll_cop=float(bankroll["current_cop"]) + float(bankroll.get("in_play_cop") or 0.0),
                player_std=player_std,
                model_registry=active_model_registry(db),
                risk_context={
                    "daily_exposure_cop": bankroll.get("daily_exposure_cop", 0),
                    "pending_cop": bankroll.get("in_play_cop", 0),
                    "initial_cop": bankroll.get("initial_cop", 0),
                    "current_cop": bankroll.get("current_cop", 0),
                    "player_exposure": bankroll.get("player_exposure", {}),
                    "market_exposure": bankroll.get("market_exposure", {}),
                },
            )
        analysis = apply_trial_policy(analysis, db.start_trial_once())
        analysis["summary"]["model_fingerprint"] = current_model_fingerprint(db)
        availability_error = (injuries or {}).get("availability_error") if isinstance(injuries, dict) else None
        if availability_error:
            message = f"Reporte oficial NBA no disponible: {availability_error}"
            logger.warning("[Disponibilidad] %s", message)
            warnings = analysis["summary"].setdefault("warnings", [])
            if message not in warnings:
                warnings.append(message)
        db.record_predictions(analysis)
        analysis["summary"]["book_errors"] = colombia.get("errors", {})
        analysis["summary"]["refresh_seconds"] = round((datetime.now(timezone.utc) - started).total_seconds(), 2)
        _set_progress(94, "saving", "Guardando snapshots")

        db.save_snapshot("colombia_raw", colombia)
        db.save_snapshot("injuries", injuries)
        db.save_snapshot("b2b", b2b)
        db.save_snapshot("picks", analysis)
        _refresh_state["last_summary"] = analysis.get("summary")
        logger.info(
            "Refresco completado: events=%s tiers A/B/C=%s/%s/%s top_reason=%s",
            analysis.get("summary", {}).get("events_count"),
            analysis.get("summary", {}).get("tier_a_count"),
            analysis.get("summary", {}).get("tier_b_count"),
            analysis.get("summary", {}).get("tier_c_count"),
            (analysis.get("summary", {}).get("funnel", {}) or {}).get("top_reason"),
        )
        _set_progress(100, "done", "Refresco completado")
        return {"ok": True, "summary": analysis.get("summary", {})}
    except Exception as exc:
        logger.exception("Refresco fallo: %s", exc)
        _refresh_state["last_error"] = str(exc)
        _set_progress(100, "error", f"Error: {exc}")
        return {"ok": False, "error": str(exc)}
    finally:
        _refresh_state["running"] = False
        _refresh_state["finished_at"] = _now_iso()
        _refresh_lock.release()


def _background_refresh(refresh_stats: bool) -> None:
    try:
        perform_refresh(refresh_stats=refresh_stats)
    except Exception:
        logger.exception("Background refresh fallo")


def _parse_start(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        ts = float(value)
        if ts > 10_000_000_000:
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip().replace("Z", "+00:00")
    if text.isdigit() and len(text) >= 10:
        return _parse_start(float(text))
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _due_match_keys(snapshot: Optional[Dict[str, Any]], now: Optional[datetime] = None) -> set[str]:
    if not snapshot:
        return set()
    now = now or datetime.now(timezone.utc)
    due: set[str] = set()
    for mkey, ev in (snapshot.get("data", {}).get("events") or {}).items():
        start = _parse_start(ev.get("start_time"))
        if not start:
            continue
        seconds = (start - now).total_seconds()
        if 0 <= seconds <= config.CLOSING_LOOKAHEAD_MIN * 60:
            due.add(mkey)
    return due


def _capture_due_closing_once(
    captured: set[tuple[str, str]],
    now: Optional[datetime] = None,
) -> int:
    """Ejecuta una iteracion del scheduler de cierres (H-07)."""
    snap = db.get_latest_snapshot("colombia_raw")
    now = now or datetime.now(timezone.utc)
    due = _due_match_keys(snap, now=now)
    # Revisit the window: captured rows are progress, never a whole-game completion flag.
    if not due:
        return 0
    events = ((snap or {}).get("data") or {}).get("events") or {}
    logger.info("[CLV] Capturando cierre para %s partidos", len(due))
    data = fetch_all_colombia(True, due)
    rows: list[Dict[str, Any]] = []
    keys_with_rows: set[str] = set()
    discarded = 0
    for mkey in due:
        start = _parse_start((events.get(mkey) or {}).get("start_time"))
        m_rows = capture_closing_lines(mkey, colombia_data=data)
        if not m_rows:
            continue
        # Scraping may span tip-off: keep the rows captured before the start time
        # instead of discarding the whole match_key. In-play prices are never a close.
        kept: list[Dict[str, Any]] = []
        for row in m_rows:
            captured_at = _parse_start(row.get("captured_at"))
            if start is None or captured_at is None or captured_at >= start:
                discarded += 1
                continue
            kept.append(row)
        if kept:
            rows.extend(kept)
            keys_with_rows.add(mkey)
    saved = db.save_closing_lines(rows) if rows else 0
    if saved > 0:
        for mkey in keys_with_rows:
            captured.add((str(mkey).rsplit("_", 1)[-1], mkey))
    logger.info(
        "[CLV] Closing lines guardadas: %s (partidos con datos: %s/%s, filas in-play descartadas: %s)",
        saved,
        len(keys_with_rows),
        len(due),
        discarded,
    )
    return saved


async def _closing_scheduler() -> None:
    """Actualiza cada contrato por casa durante toda la ventana previa al inicio."""
    captured: set[tuple[str, str]] = await asyncio.to_thread(db.get_captured_closing_keys)
    while True:
        try:
            await asyncio.to_thread(_capture_due_closing_once, captured)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[CLV] scheduler error")
        await asyncio.sleep(config.CLOSING_POLL_SECONDS)


def _stats_have_game_logs(snapshot: Optional[Dict[str, Any]]) -> bool:
    data = (snapshot or {}).get("data")
    if not isinstance(data, dict) or not data:
        return False
    return any(bool((entry or {}).get("game_logs")) for entry in data.values() if isinstance(entry, dict))


def _next_refresh_delay_seconds(now=None):
    base=max(60,config.REFRESH_INTERVAL_MIN*60)
    now=now or datetime.now(timezone.utc)
    snap=db.get_latest_snapshot("colombia_raw")
    for event in ((snap or {}).get("data",{}).get("events") or {}).values():
        start=_parse_start(event.get("start_time"))
        if start and 0<(start-now).total_seconds()<=90*60:return min(base,300)
    return base


async def _auto_refresh_scheduler() -> None:
    if not config.AUTO_REFRESH:
        return
    # Arranque automatico: si falta snapshot, caduco o faltan game_logs, actualiza solo al iniciar.
    try:
        await asyncio.sleep(2)
        picks_snap = db.get_latest_snapshot("picks")
        stats_snap = db.get_latest_snapshot("player_stats")
        picks_age = _snapshot_age_hours(picks_snap)
        picks_stale = (picks_age is None or (picks_age * 60.0) > config.PICKS_MAX_AGE_MIN
                       or not _model_compatible(picks_snap))
        need_stats = (not _snapshot_fresh(stats_snap)) or (not _stats_have_game_logs(stats_snap))
        if (picks_stale or need_stats) and not _refresh_lock.locked():
            logger.info("[AUTO] refresh inicial al arrancar (refresh_stats=%s)", need_stats)
            await asyncio.to_thread(perform_refresh, need_stats)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("[AUTO] refresh inicial fallo")

    while True:
        try:
            await asyncio.sleep(_next_refresh_delay_seconds())
            if _refresh_lock.locked():
                continue
            stats_snap = db.get_latest_snapshot("player_stats")
            need_stats = not _stats_have_game_logs(stats_snap)
            logger.info("[AUTO] refresh programado cada %s min (refresh_stats=%s)", config.REFRESH_INTERVAL_MIN, need_stats)
            await asyncio.to_thread(perform_refresh, need_stats)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[AUTO] refresh fallo")


async def _settlement_scheduler():
    while True:
        try:
            await asyncio.to_thread(run_settlement, db)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception('No se pudo completar la consulta de resultados')
        await asyncio.sleep(config.SETTLEMENT_POLL_SECONDS)


@asynccontextmanager
async def lifespan(app: FastAPI):
    tasks = []
    db.start_trial_once()
    if config.ENABLE_AUTO_SETTLEMENT:
        tasks.append(asyncio.create_task(_settlement_scheduler()))
    if config.ENABLE_CLOSING_SCHEDULER:
        tasks.append(asyncio.create_task(_closing_scheduler()))
    if config.AUTO_REFRESH:
        tasks.append(asyncio.create_task(_auto_refresh_scheduler()))
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task


app = FastAPI(
    title="NBA Quant Colombia API v4.2.4",
    description="API propia + dashboard en tiempo real + CLV + control de exposicion",
    version=config.VERSION,
    lifespan=lifespan,
)
os.makedirs(STATIC_DIR, exist_ok=True)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=config.ALLOWED_HOSTS)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class BetCreate(BaseModel):
    auto_settle: bool = False
    model_config = ConfigDict(allow_inf_nan=False)
    operation_id: Optional[str] = Field(default=None, min_length=8, max_length=128)
    prediction_id: Optional[str] = None
    risk_override: bool = False
    user_notes: str = Field(default="",max_length=1000)
    match_name: str
    bookmaker: str
    market: str
    selection: str
    odds: float = Field(gt=1.0)
    stake_cop: float = Field(gt=0)
    tier: str = "B"
    match_key: Optional[str] = None
    market_code: Optional[str] = None
    player: Optional[str] = None
    side: Optional[str] = None
    line: Optional[float] = None


class PredictionSettle(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    actual_value: float = Field(ge=0)


class BetSettle(BaseModel):
    result: str


class BankrollUpdate(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    current_cop: float = Field(ge=0)


@app.get("/")
def dashboard():
    index = STATIC_DIR / "index.html"
    if not index.exists():
        raise HTTPException(status_code=404, detail="Dashboard no instalado")
    return FileResponse(str(index))


@app.get("/health")
def health(request: Request = None):
    return {"status": "ok", "version": config.VERSION, "refresh": _view_payload(_refresh_state, request)}


@app.get('/api/trial')
def api_trial():
    return db.trial_status()


@app.get('/api/trial/report')
def api_trial_report(_: None = Depends(verify_token)):
    trial=db.trial_status()
    conn=db._connect()
    try:
        rows=[dict(r) for r in conn.execute("SELECT status,stake_cop,profit_cop,settled_at FROM bets WHERE created_at>=? ORDER BY id",(trial.get('started_at') or _now_iso(),))]
    finally:conn.close()
    settled=[r for r in rows if r['status'] in ('WON','LOST','VOID')]
    stake=sum(r['stake_cop'] for r in settled)
    profit=sum(r['profit_cop'] or 0 for r in settled)
    return dict(trial=trial,calibration=db.get_prediction_validation(),
                bets=dict(total=len(rows),pending=len(rows)-len(settled),settled=len(settled),
                          won=sum(r['status']=='WON' for r in settled),profit_cop=profit,
                          roi_pct=profit/stake*100 if stake else None))


@app.get('/api/settlement')
def api_settlement(_: None = Depends(verify_token)):
    data=db.settlement_status()
    run=db.get_latest_snapshot('settlement_run')
    data['last_run']=(run or {}).get('data')
    return data


@app.post('/api/settlement/check',status_code=202)
def api_check_results(background_tasks: BackgroundTasks, _: None = Depends(verify_token)):
    background_tasks.add_task(run_settlement,db)
    return dict(accepted=True)


class AutomationUpdate(BaseModel):
    enabled: bool


@app.post('/api/bets/{bet_id}/automation')
def api_bet_automation(bet_id: int, body: AutomationUpdate, _: None = Depends(verify_token)):
    try:db.set_bet_automation(bet_id,body.enabled)
    except ValueError as exc:raise HTTPException(400,str(exc))
    return dict(ok=True)


@app.post("/api/nba/refresh", status_code=http_status.HTTP_202_ACCEPTED)
def api_refresh(
    background_tasks: BackgroundTasks,
    refresh_stats: bool = False,
    _: None = Depends(verify_token),
):
    if _refresh_lock.locked():
        raise HTTPException(status_code=409, detail="Ya hay un refresco en curso")
    background_tasks.add_task(_background_refresh, refresh_stats)
    return {"ok": True, "accepted": True, "message": "Refresco en background"}


@app.get("/api/nba/refresh/status")
def api_refresh_status(request: Request = None):
    return _view_payload(_refresh_state, request)


def _require_snapshot(kind: str) -> Dict[str, Any]:
    snap = db.get_latest_snapshot(kind)
    if not snap:
        raise HTTPException(
            status_code=404,
            detail=f"No hay snapshot '{kind}'. Ejecuta POST /api/nba/refresh.",
        )
    return snap


@app.get("/api/nba/events")
def api_events():
    snap = _require_snapshot("colombia_raw")
    return {"updated_at": snap["created_at"], "events": _sort_events_chrono(snap["data"].get("events", {}))}


@app.get("/api/nba/markets")
def api_markets(bookmaker: Optional[str] = None, market: Optional[str] = None):
    snap = _require_snapshot("colombia_raw")
    items = snap["data"].get("markets", [])
    if bookmaker:
        items = [x for x in items if str(x.get("bookmaker", "")).lower() == bookmaker.lower()]
    if market:
        items = [x for x in items if str(x.get("market", "")).lower() == market.lower()]
    return {"updated_at": snap["created_at"], "count": len(items), "markets": items}


@app.get("/api/nba/props")
def api_props(bookmaker: Optional[str] = None, player: Optional[str] = None):
    snap = _require_snapshot("colombia_raw")
    items = snap["data"].get("props", [])
    if bookmaker:
        items = [x for x in items if str(x.get("bookmaker", "")).lower() == bookmaker.lower()]
    if player:
        items = [x for x in items if player.lower() in str(x.get("player", "")).lower()]
    stats_snap = db.get_latest_snapshot("player_stats")
    pstats = (stats_snap["data"] if stats_snap else {}) or {}
    if pstats:
        id_cache: Dict[str, Any] = {}
        enriched = []
        for x in items:
            if x.get("player_id"):
                enriched.append(x)
                continue
            pname = str(x.get("canonical_player") or x.get("player") or "")
            if pname not in id_cache:
                _k, entry = resolve_player_entry(pstats, pname)
                id_cache[pname] = entry.get("player_id") if entry else None
            pid = id_cache[pname]
            enriched.append({**x, "player_id": pid} if pid else x)
        items = enriched
    return {"updated_at": snap["created_at"], "count": len(items), "props": items}


@app.get("/api/nba/insights")
def api_insights(
    request: Request = None,
    min_hit_rate: float = 50.0,
    market: Optional[str] = None,
    side: Optional[str] = None,
    venue: Optional[str] = None,
    match_key: Optional[str] = None,
):
    """Tendencias empiricas L15 + Wilson LB + capa Quant (para la pestana Analisis)."""
    col_snap = _require_snapshot("colombia_raw")
    stats_snap = db.get_latest_snapshot("player_stats")
    if not stats_snap:
        return {"updated_at": col_snap["created_at"], "count": 0, "insights": [], "events": col_snap["data"].get("events", {})}
    all_picks = _current_pick_list()
    items = build_prop_insights(
        col_snap["data"].get("props", []),
        stats_snap["data"],
        picks=all_picks,
        min_games=config.MIN_GAME_LOGS,
        min_hit_rate_pct=max(0.0, min(100.0, float(min_hit_rate))),
    )
    if market:
        items = [x for x in items if x.get("market") == market]
    if side and side.lower() in ("over", "under"):
        items = [x for x in items if x.get("side") == side.lower()]
    if venue and venue.lower() in ("home", "away"):
        items = [x for x in items if x.get("venue") == venue.lower()]
    if match_key:
        items = [x for x in items if x.get("match_key") == match_key]
    return {
        "updated_at": col_snap["created_at"],
        "count": len(items),
        "insights": _view_payload(items, request),
        "events": _sort_events_chrono(col_snap["data"].get("events", {})),
    }

def _local_tz() -> ZoneInfo:
    try:
        return ZoneInfo(config.TIMEZONE)
    except Exception:
        return ZoneInfo("UTC")


def _sort_events_chrono(events: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    def _key(kv):
        mk, ev = kv
        dt = _parse_start((ev or {}).get("start_time"))
        return (0 if dt else 1, dt.timestamp() if dt else float("inf"), str(mk))

    return dict(sorted((events or {}).items(), key=_key))


@app.get("/api/nba/slate")
def api_slate(request: Request = None):
    """Jornada completa ordenada cronologicamente por fecha y horario Colombia."""
    col_snap = _require_snapshot("colombia_raw")
    cdata = col_snap["data"]
    events = _sort_events_chrono(cdata.get("events", {}))
    props = cdata.get("props", []) or []
    markets = cdata.get("markets", []) or []

    all_picks = _current_pick_list()

    b2b_snap = db.get_latest_snapshot("b2b")
    b2b_data = (b2b_snap["data"] if b2b_snap else {}) or {}
    b2b_by_date = b2b_data.get("team_b2b_by_date") or {}
    b2b_fallback = b2b_data.get("team_b2b_type") or {}

    stats_snap = db.get_latest_snapshot("player_stats")
    insights = (
        build_prop_insights(props, stats_snap["data"], picks=all_picks, min_games=config.MIN_GAME_LOGS, min_hit_rate_pct=65.0)
        if stats_snap
        else []
    )

    # Indexar spreads, totales, casas, props, picks e insights por match_key.
    # La pareja simetrica principal (misma casa) manda; el bucle deja un respaldo
    # por partido cuando no existe esa pareja exacta.
    from collectors.schedule_consensus import main_market_lines
    main=main_market_lines(markets)
    spreads: Dict[str, float] = {
        mk: info["line"] for (mk, market), info in main.items() if market == "spread"
    }
    totals: Dict[str, float] = {
        mk: info["line"] for (mk, market), info in main.items() if market == "total"
    }
    books_by_match: Dict[str, set[str]] = {}
    props_count: Dict[str, int] = {}
    for m in markets:
        mk = m.get("match_key")
        if not mk:
            continue
        if m.get("bookmaker"):
            books_by_match.setdefault(mk, set()).add(str(m["bookmaker"]))
        if m.get("market") == "spread" and m.get("line") is not None and m.get("selection") == m.get("home_abbr"):
            spreads.setdefault(mk, float(m["line"]))
        if m.get("market") == "total" and m.get("line") is not None:
            totals.setdefault(mk, float(m["line"]))
    for p in props:
        mk = p.get("match_key")
        if not mk:
            continue
        props_count[mk] = props_count.get(mk, 0) + 1
        if p.get("bookmaker"):
            books_by_match.setdefault(mk, set()).add(str(p["bookmaker"]))

    picks_by_match: Dict[str, list] = {}
    for pk in all_picks:
        picks_by_match.setdefault(pk.get("match_key", ""), []).append(pk)
    ins_by_match: Dict[str, list] = {}
    for it in insights:
        ins_by_match.setdefault(it.get("match_key", ""), []).append(it)

    tz = _local_tz()
    today_co = datetime.now(tz).date()
    games = []
    for mk, ev in events.items():
        if not _event_is_upcoming(ev):continue
        dt_utc = _parse_start(ev.get("start_time"))
        dt_co = dt_utc.astimezone(tz) if dt_utc else None
        date_co = dt_co.date().isoformat() if dt_co else str(mk).rsplit("_", 1)[-1]
        if dt_co:
            diff_days = (dt_co.date() - today_co).days
            day_tag = "Hoy" if diff_days == 0 else ("Mañana" if diff_days == 1 else ("Ayer" if diff_days == -1 else date_co))
            time_co = dt_co.strftime("%I:%M %p").lstrip("0")
        else:
            day_tag = date_co
            time_co = "Sin hora"

        date_et = str(mk).rsplit("_", 1)[-1]
        b2b_map = b2b_by_date.get(date_et) or b2b_fallback
        home_abbr = ev.get("home_abbr", "")
        away_abbr = ev.get("away_abbr", "")
        mpicks = picks_by_match.get(mk, [])
        mins = ins_by_match.get(mk, [])
        games.append(
            {
                "match_key": mk,
                "match_name": ev.get("match_name") or f"{away_abbr} @ {home_abbr}",
                "home_abbr": home_abbr,
                "away_abbr": away_abbr,
                "home_team": ev.get("home_team") or home_abbr,
                "away_team": ev.get("away_team") or away_abbr,
                "start_time": ev.get("start_time") or "",
                "start_ts": dt_utc.timestamp() if dt_utc else None,
                "date_co": date_co,
                "day_label": day_tag,
                "time_co": time_co,
                "is_live": bool(ev.get("is_live")),
                "game_state": ev.get("game_state", "pre"),
                "home_spread": spreads.get(mk),
                "total_line": totals.get(mk),
                "home_b2b": b2b_map.get(home_abbr, "none"),
                "away_b2b": b2b_map.get(away_abbr, "none"),
                "books": sorted(books_by_match.get(mk, set())),
                "props_count": props_count.get(mk, 0),
                "tier_a_count": sum(1 for x in mpicks if x.get("tier") == "A"),
                "tier_b_count": sum(1 for x in mpicks if x.get("tier") == "B"),
                "tier_c_count": sum(1 for x in mpicks if x.get("tier") == "C"),
                "bettable_count": sum(1 for x in mpicks if x.get("signal_status") == "BETTABLE"),
                "paper_signal_count": sum(1 for x in mpicks if x.get("signal_status") == "PAPER_SIGNAL"),
                "picks": mpicks[:10],
                "top_insights": mins[:6],
            }
        )

    return {
        "updated_at": col_snap["created_at"],
        "timezone": config.TIMEZONE,
        "count": len(games),
        "games": _view_payload(games, request),
    }



@app.get("/api/nba/odds-history")
def api_odds_history(
    match_key: Optional[str] = None,
    market: Optional[str] = None,
    line: Optional[float] = None,
    player: Optional[str] = None,
    limit: int = 120,
):
    rows = db.get_odds_history(
        match_key=match_key,
        market=market,
        line=line,
        player=player,
        limit=limit,
    )
    return {"count": len(rows), "history": rows}


@app.get("/api/nba/player/{player_name}")
def api_player_detail(player_name: str):
    stats_snap = db.get_latest_snapshot("player_stats")
    if not stats_snap:
        raise HTTPException(status_code=404, detail="Sin snapshot de jugadores")
    player_stats = stats_snap["data"]
    key, entry = resolve_player_entry(player_stats, player_name)
    if not key or not entry:
        raise HTTPException(status_code=404, detail="Jugador no encontrado en nba_api")
    std_snap = db.get_latest_snapshot("player_std")
    std_entry = (std_snap["data"] if std_snap else {}).get(key, {})
    return {
        "player": entry.get("player"),
        "canonical_player": entry.get("canonical_player"),
        "player_id": entry.get("player_id"),
        "team": entry.get("team"),
        "position": entry.get("position"),
        "gp": entry.get("gp"),
        "gp_l10": entry.get("gp_l10"),
        "gp_l5": entry.get("gp_l5"),
        "min_season": entry.get("min_season"),
        "season": entry.get("season", {}),
        "l10": entry.get("l10", {}),
        "l5": entry.get("l5", {}),
        "game_logs": entry.get("game_logs", {}),
        "minutes_logs": entry.get("minutes_logs", []),
        "game_dates": entry.get("game_dates", []),
        "game_opponents": entry.get("game_opponents", []),
        "game_is_home": entry.get("game_is_home", []),
        "splits": entry.get("splits", {}),
        "vs_team": entry.get("vs_team", {}),
        "volume_logs": entry.get("volume_logs", {}),
        "shooting": entry.get("shooting", {}),
        "tracking": entry.get("tracking", {}),
        "std": std_entry.get("stats", {}),
    }


@app.get("/api/nba/injuries")
def api_injuries(team: Optional[str] = None):
    snap = _require_snapshot("injuries")
    by_team = snap["data"].get("by_team", {})
    if team:
        return {"updated_at": snap["created_at"], "team": team.upper(), "injuries": by_team.get(team.upper(), [])}
    return {"updated_at": snap["created_at"], "by_team": by_team}


@app.get("/api/nba/b2b")
def api_b2b():
    snap = _require_snapshot("b2b")
    return {"updated_at": snap["created_at"], **snap["data"]}


def _event_is_upcoming(event, now=None):
    event=event or {};now=now or datetime.now(timezone.utc)
    start=_parse_start(event.get("start_time"))
    state=str(event.get("game_state") or event.get("status") or "").lower()
    return bool(start and start>now and not event.get("is_live") and state not in
        {"in","post","live","finished","final","completed","cancelled","canceled"})


def _pick_is_current(pick: Dict[str, Any], now: datetime) -> bool:
    return _event_is_upcoming(pick,now)


def _model_compatible(snapshot):
    summary = ((snapshot or {}).get("data") or {}).get("summary") or {}
    return (summary.get("version") == config.VERSION
            and summary.get("model_fingerprint") == current_model_fingerprint(db))


def _current_picks_payload():

    snap = _require_snapshot("picks")
    payload = {"updated_at": snap["created_at"], **copy.deepcopy(snap["data"])}
    summary = payload.get("summary") or {}
    payload.setdefault("unmatched_players", summary.get("unmatched_players", []))
    now = datetime.now(timezone.utc)
    age = _snapshot_age_hours(snap)
    age_min = age * 60 if age is not None else None
    tiers = ("tier_a", "tier_b", "tier_c")
    for key in tiers:
        payload.setdefault(key, [])
    payload.setdefault("parlays", [])
    has_picks = any(payload.get(t) for t in tiers) or bool(payload.get("parlays"))
    stale_reason = ""

    if age_min is None or age_min > config.PICKS_MAX_AGE_MIN:
        stale_reason = f"snapshot con mas de {config.PICKS_MAX_AGE_MIN} min"
        for key in tiers:
            payload[key] = []
        payload["parlays"] = []
        payload["paper_parlays"] = []
    elif not _model_compatible(snap):
        stale_reason = "modelo o parametros cambiados; requiere recalculo"
        for key in tiers:
            payload[key] = []
        payload["parlays"] = []
        payload["paper_parlays"] = []
    else:
        filtered: Dict[str, list] = {}
        for key in tiers:
            filtered[key] = [
                p for p in (payload.get(key) or [])
                if _pick_is_current(p, now)
            ]
        payload.update(filtered)
        payload["parlays"] = [
            par for par in (payload.get("parlays") or [])
            if par.get("legs") and all(_pick_is_current(leg, now) for leg in par["legs"])
        ]
        payload["paper_parlays"] = [
            par for par in (payload.get("paper_parlays") or [])
            if par.get("legs") and all(_pick_is_current(leg, now) for leg in par["legs"])
        ]
        if has_picks and not any(payload.get(t) for t in tiers) and not payload["parlays"]:
            stale_reason = "todos los picks son de partidos iniciados o sin start_time valido"

    if stale_reason:
        payload["stale"] = True
        payload["stale_reason"] = stale_reason
    else:
        payload["stale"] = False
        payload["stale_reason"] = ""
    if summary:
        summary["tier_a_count"] = len(payload.get("tier_a") or [])
        summary["tier_b_count"] = len(payload.get("tier_b") or [])
        summary["tier_c_count"] = len(payload.get("tier_c") or [])
        summary["parlays_count"] = len(payload.get("parlays") or [])
        summary["stale"] = payload["stale"]
        summary["stale_reason"] = stale_reason
    trial=db.trial_status()
    if trial.get('started_at'):
        apply_trial_policy(payload,trial)
    return payload


def _view_payload(payload, request=None):
    try:
        if request is not None:
            verify_token(request)
            return payload
    except HTTPException:
        pass
    return public_payload(payload)


@app.get("/api/nba/picks")
def api_picks(request: Request = None):
    return _view_payload(_current_picks_payload(), request)


def _current_pick_list():
    try:
        payload = _current_picks_payload()
    except HTTPException as exc:
        if exc.status_code == 404:
            return []
        raise
    return sum((payload.get(k) or [] for k in ("tier_a", "tier_b", "tier_c")), [])


@app.get("/api/bankroll")
def api_bankroll(_: None = Depends(verify_token)):
    return db.get_bankroll()


@app.post("/api/bankroll")
def api_set_bankroll(body: BankrollUpdate, _: None = Depends(verify_token)):
    db.set_bankroll(body.current_cop)
    return db.get_bankroll()


@app.get("/api/bets")
def api_list_bets(status: Optional[str] = None, limit: int = 20, _: None = Depends(verify_token)):
    return {"bets": db.list_bets(status=status, limit=min(max(limit, 1), 200))}


@app.post("/api/bets")
def api_create_bet(body: BetCreate, _: None = Depends(verify_token)):
    try:
        # Idempotent retries may arrive after expiry; storage still checks the full request hash.
        pick = None
        if body.prediction_id and not body.risk_override and not db.operation_exists(body.operation_id):
            pick = next((p for p in _current_pick_list() if p.get("prediction_id") == body.prediction_id), None)
            if not pick or pick.get("needs_review") or not pick.get("bettable"):
                raise ValueError("Prediccion vencida, bloqueada o sin cupo de ejecucion")
            if abs(body.odds - float(pick["odds"])) / float(pick["odds"]) > config.BET_ODDS_MAX_DEVIATION:
                raise ValueError("La cuota difiere demasiado del pronostico")
            if float(pick["model_probability"]) * body.odds <= 1:
                raise ValueError("La cuota actual elimina el edge del pronostico; confirma el registro manual")
            if body.stake_cop > float((pick.get("payout") or {}).get("stake_cop") or 0) + 1e-6:
                raise ValueError("Monto superior a la sugerencia; confirma el registro manual")
        bet_id = db.add_bet(
            match_name=body.match_name,
            bookmaker=body.bookmaker,
            market=body.market,
            selection=body.selection,
            odds=body.odds,
            stake_cop=body.stake_cop,
            tier=body.tier,
            match_key=body.match_key,
            market_code=body.market_code,
            player=body.player,
            side=body.side,
            line=body.line,
            operation_id=body.operation_id,
            prediction_id=body.prediction_id,
            enforce_limits=not body.risk_override,
            execution_context={
                "manual_override":body.risk_override,"user_notes":body.user_notes,
                "auto_settle":body.auto_settle,
                "recorded_at":_now_iso(),
                "model_odds":pick.get("odds") if pick else None,
                "model_stake_cop":(pick.get("payout") or {}).get("stake_cop") if pick else None,
                "limits_at_registration":{"max_stake_pct":config.MAX_STAKE_PCT,
                    "max_daily_pct":config.MAX_DAILY_EXPOSURE_PCT,
                    "max_player_pct":config.MAX_PLAYER_EXPOSURE_PCT,
                    "max_market_pct":config.MAX_MARKET_EXPOSURE_PCT},
            },
        )
    except ExposureLimitError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except BankrollError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "bet_id": bet_id, "bankroll": db.get_bankroll()}


@app.post("/api/bets/{bet_id}/settle")
def api_settle_bet(bet_id: int, body: BetSettle, _: None = Depends(verify_token)):
    try:
        res = db.settle_bet(bet_id, body.result)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not res:
        raise HTTPException(status_code=404, detail="Apuesta no encontrada o ya liquidada")
    return {"ok": True, "bet": res, "bankroll": db.get_bankroll()}


@app.post("/api/predictions/{prediction_id}/settle")
def api_settle_prediction(prediction_id: str, body: PredictionSettle, _: None = Depends(verify_token)):
    try:
        return {"ok": True, "result": db.settle_prediction(prediction_id, body.actual_value)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/clv")
def api_clv(_: None = Depends(verify_token)):
    return db.get_clv_summary()


@app.get("/api/clv/{bet_id}")
def api_clv_bet(bet_id: int, _: None = Depends(verify_token)):
    try:
        return db.compute_clv(bet_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.get("/api/exposure")
def api_exposure(_: None = Depends(verify_token)):
    return {
        "bankroll": db.get_bankroll(),
        "pending": db.pending_exposure(),
        "limits": {
            "MAX_STAKE_PCT": config.MAX_STAKE_PCT,
            "MAX_DAILY_EXPOSURE_PCT": config.MAX_DAILY_EXPOSURE_PCT,
            "MAX_PLAYER_EXPOSURE_PCT": config.MAX_PLAYER_EXPOSURE_PCT,
            "MAX_MARKET_EXPOSURE_PCT": config.MAX_MARKET_EXPOSURE_PCT,
        },
    }


@app.get("/api/analytics/validation")
def api_validation(_: None = Depends(verify_token)):
    return db.get_validation_summary()


@app.get("/api/analytics/backtest")
def api_backtest(max_players: int = 100, _: None = Depends(verify_token)):
    """Walk-forward backtest sin fuga temporal sobre los game logs de nba_api."""
    stats_snap = db.get_latest_snapshot("player_stats")
    if not stats_snap:
        raise HTTPException(status_code=404, detail="Sin snapshot player_stats para backtest.")
    result = run_walk_forward_backtest(
        stats_snap["data"],
        max_players=max(10, min(int(max_players), 250)),
    )
    return {"updated_at": stats_snap["created_at"], **result}


from api.research_routes import register_research_routes
register_research_routes(app, lambda: db, verify_token, _refresh_lock, perform_refresh)
