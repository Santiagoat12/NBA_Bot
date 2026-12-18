"""API FastAPI v3.2 no bloqueante + dashboard + scheduler de closing lines."""

from __future__ import annotations

import asyncio
import copy
import contextlib
import hashlib
import hmac
import json
import logging
import os
import re
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request, Response
from fastapi import status as http_status
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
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
from collectors.live_service import (
    SUPPORTED_GAME_MARKETS as LIVE_SUPPORTED_GAME_MARKETS,
    SUPPORTED_PLAYER_MARKETS as LIVE_SUPPORTED_PLAYER_MARKETS,
    build_live_bets_payload,
    present_bet_live,
    refresh_live_tracking,
    _result_states as live_result_states,
)
from collectors.settlement_service import run_settlement
from models.trends import build_prop_insights
from models.backtest import run_walk_forward_backtest
from utils.analysis_scope import (
    filter_colombia_to_scope,
    normalize_scope_day,
    resolve_analysis_scope,
    scope_from_dict,
    scope_match_keys_from_schedule,
    start_in_scope,
)
from utils.availability_policy import (
    annotate_market_availability,
    assess_availability_coverage,
)
from utils.model_identity import (
    active_model_registry,
    current_model_fingerprint,
    effective_config_sha256,
    effective_config_values,
    model_fingerprint,
)
from utils.player_identity import annotate_market_identity
from utils.player_aliases import canonical_player
from utils.privacy import public_payload
from utils.teams import normalize_name, team_to_abbr
from utils.prop_pipeline import audit_prop_pipeline, dedupe_prop_offers
from storage.analysis_inputs import prepare_analysis_market_input
from storage.db import BankrollError, Database, ExposureLimitError

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("api.server")

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"


def _compute_ui_asset_hashes() -> Dict[str, str]:
    """Non-sensitive content hashes of the UI assets served from /static."""
    hashes: Dict[str, str] = {}
    if not STATIC_DIR.exists():
        return hashes
    for path in sorted(STATIC_DIR.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(STATIC_DIR).as_posix()
        if rel.startswith("."):
            continue
        hashes[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def _compute_ui_build_id(asset_hashes: Dict[str, str]) -> str:
    digest = hashlib.sha256()
    for name in sorted(asset_hashes):
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(asset_hashes[name].encode("ascii"))
        digest.update(b"\0")
    return digest.hexdigest()[:16]


UI_ASSET_HASHES = _compute_ui_asset_hashes()
UI_BUILD_ID = _compute_ui_build_id(UI_ASSET_HASHES)
UI_VERSION = f"{config.VERSION}+ui.{UI_BUILD_ID}"
UI_ASSET_VERSION = UI_BUILD_ID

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


def perform_refresh(
    refresh_stats: bool = False,
    *,
    scope_day: str = "today",
) -> Dict[str, Any]:
    """Refresco completo acotado a la jornada Bogota solicitada (Hoy/Mañana)."""
    normalized_scope_day = normalize_scope_day(scope_day)
    if not _refresh_lock.acquire(blocking=False):
        return {"ok": False, "busy": True, "message": "Ya hay un refresco en curso"}
    _refresh_state.update(
        {"running": True, "started_at": _now_iso(), "finished_at": None, "last_error": None}
    )
    _set_progress(2, "scraping", "Consultando BetPlay, Rushbet, Stake y Betano")
    started = datetime.now(timezone.utc)
    scope_info = resolve_analysis_scope(normalized_scope_day, now=started)
    acquisition_info: Dict[str, Any] = {"skipped": False}
    try:
        logger.info(
            "Iniciando refresco v%s (stats=%s, scope=%s %s)...",
            config.VERSION, refresh_stats, normalized_scope_day, scope_info["target_date"],
        )
        from collectors.availability import enrich_schedule
        from collectors.schedule_consensus import fetch_schedule, reconcile_schedule
        try:
            official_schedule = fetch_schedule(db) or {}
        except Exception as exc:
            official_schedule = {"games": [], "error": type(exc).__name__}
        official_games = list(official_schedule.get("games") or [])
        schedule_known = bool(official_games)
        scope_match_keys = (
            scope_match_keys_from_schedule(official_games, scope_info)
            if schedule_known else None
        )
        if schedule_known and not scope_match_keys:
            # Wide calendar cache confirms there are no games in the requested
            # day: do not spend provider/detail/inference work for other days.
            colombia = {
                "events": {}, "markets": [], "props": [], "book_counts": {},
                "errors": {}, "scraper_stats": {},
            }
            acquisition_info = {
                "skipped": True,
                "reason": "no_events_in_scope",
                "scope_target_date": scope_info["target_date"],
                "calendar_games_total": len(official_games),
            }
        else:
            colombia = fetch_all_colombia(
                include_props=True,
                match_keys=scope_match_keys if schedule_known else None,
                scope_start_utc=scope_info["start_utc"],
                scope_end_utc=scope_info["end_utc"],
            )
        # Linaje inmutable: preservar el payload crudo del proveedor antes de
        # enriquecer/reconciliar (la reconciliacion puede mutar el dict in-place).
        # save_colombia_raw y save_snapshot confirman cada uno su propia
        # transaccion (commit independiente) antes de cualquier mutacion.
        provider_raw = copy.deepcopy(colombia)
        save_raw = getattr(db, "save_colombia_raw", None)
        raw_table_id = None
        if callable(save_raw):
            raw_table_id = save_raw(
                provider_raw, captured_at=started.isoformat(), source="fetch_all_colombia"
            )
        raw_snapshot_id = db.save_snapshot("colombia_raw", provider_raw)
        colombia = enrich_schedule(colombia)
        colombia = reconcile_schedule(colombia, official_schedule)
        colombia = filter_colombia_to_scope(colombia, scope_info)
        colombia = _attach_spreads(colombia)
        _set_progress(35, "stats", "Cargando promedios y game logs NBA")

        cached_pstats = db.get_latest_snapshot("player_stats")
        cached_tmetrics = db.get_latest_snapshot("team_metrics")
        cached_std = db.get_latest_snapshot("player_std")
        block_reason = ""
        team_metrics: Dict[str, Dict[str, float]] = {}
        pstats_snapshot_id = cached_pstats.get("id") if cached_pstats else None
        tmetrics_snapshot_id = cached_tmetrics.get("id") if cached_tmetrics else None
        pstd_snapshot_id = cached_std.get("id") if cached_std else None
        pstats_origin = "cache" if cached_pstats else "none"
        tmetrics_origin = "cache" if cached_tmetrics else "none"
        pstd_origin = "cache" if cached_std else "none"
        pstats_needs_snapshot = False

        if refresh_stats or not _snapshot_fresh(cached_pstats) or not _stats_have_game_logs(cached_pstats):
            player_stats = fetch_player_baselines()
            if player_stats:
                # La captura durable se guarda DESPUES del enriquecimiento de
                # posiciones (fetch_player_positions/build_player_std_snapshot
                # mutan las entradas en sitio) para que el snapshot coincida
                # exactamente con el input consumido por la inferencia.
                pstats_needs_snapshot = True
                pstats_origin = "refresh"
            else:
                block_reason = "player_stats vencido y descarga vacia/fallida"
                player_stats = {}
                pstats_snapshot_id = None
        else:
            player_stats = cached_pstats["data"]
        _set_progress(55, "std", "Calculando varianza empirica y shrinkage")

        if refresh_stats or not _snapshot_fresh(cached_tmetrics):
            team_metrics = fetch_team_advanced_metrics()
            if team_metrics:
                tmetrics_snapshot_id = db.save_snapshot("team_metrics", team_metrics)
                tmetrics_origin = "refresh"
            elif not block_reason:
                block_reason = "team_metrics vencido y descarga vacia/fallida"
                team_metrics = {}
                tmetrics_snapshot_id = None
            else:
                tmetrics_snapshot_id = None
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
                # Tanto fetch_player_positions como build_player_std_snapshot
                # escriben entry["position"] en player_stats; si el snapshot
                # previo era cache, debe capturarse una nueva version ya
                # enriquecida para que el replay parta del mismo input.
                pstats_needs_snapshot = True
                if player_std:
                    pstd_snapshot_id = db.save_snapshot("player_std", player_std)
                    pstd_origin = "derived"
                elif not block_reason:
                    block_reason = "player_std vacio"
                    player_std = {}
                    pstd_snapshot_id = None
            else:
                player_std = {}
                pstd_snapshot_id = None
        else:
            player_std = cached_std["data"]

        if player_stats and pstats_needs_snapshot:
            pstats_snapshot_id = db.save_snapshot("player_stats", player_stats)
        _set_progress(70, "context", "Consultando lesiones y Back-to-Back")

        injuries = fetch_nba_injuries(player_stats=player_stats)
        from collectors.availability import enrich_availability
        injuries = enrich_availability(injuries,player_stats,colombia.get("events") or {})
        emission_at = datetime.now(timezone.utc)
        # R7 event-scoped availability: annotate normalized market data and
        # exclude only events/opportunities with a team not submitted/missing
        # from the official report. Raw provider payload is already preserved.
        colombia, availability_coverage = annotate_market_availability(
            colombia, injuries, emission_at
        )
        roster_meta = None
        if pstats_snapshot_id is not None:
            ps_snapshot = db.get_snapshot(pstats_snapshot_id) if callable(getattr(db, "get_snapshot", None)) else None
            if ps_snapshot is None and isinstance(cached_pstats, dict) and cached_pstats.get("id") == pstats_snapshot_id:
                ps_snapshot = cached_pstats
            roster_meta = {
                "snapshot_id": pstats_snapshot_id,
                "captured_at": ps_snapshot.get("created_at") if isinstance(ps_snapshot, dict) else None,
                "source": "player_stats_snapshot",
            }
        colombia, identity_summary = annotate_market_identity(
            colombia, player_stats, roster_meta, now=emission_at, require_capture=True
        )
        for raw_index, prop in enumerate(colombia.get("props") or []):
            if isinstance(prop, dict):
                prop["raw_provider_props_index"] = raw_index
        analysis_colombia, input_rejections, prop_dedupe = prepare_analysis_market_input(colombia)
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

        # Capture the exact inputs consumed by inference BEFORE calling
        # run_full_analysis. These snapshots are the durable evidence linked
        # to each emitted prediction via prediction_lineage.
        colombia_input_snapshot_id = db.save_snapshot("colombia_input", colombia)
        injuries_snapshot_id = db.save_snapshot("injuries", injuries)
        b2b_snapshot_id = db.save_snapshot("b2b", b2b)
        bankroll = db.get_bankroll()
        model_registry = active_model_registry(db)
        bankroll_cop = float(bankroll["current_cop"]) + float(bankroll.get("in_play_cop") or 0.0)
        risk_context = {
            "daily_exposure_cop": bankroll.get("daily_exposure_cop", 0),
            "pending_cop": bankroll.get("in_play_cop", 0),
            "initial_cop": bankroll.get("initial_cop", 0),
            "current_cop": bankroll.get("current_cop", 0),
            "player_exposure": bankroll.get("player_exposure", {}),
            "market_exposure": bankroll.get("market_exposure", {}),
        }
        trial_state = db.trial_status()
        analysis_time = datetime.now(timezone.utc)
        effective_fingerprint = current_model_fingerprint(db)
        analysis_context_snapshot_id = db.save_snapshot("analysis_context", {
            "bankroll": bankroll,
            "bankroll_cop": bankroll_cop,
            "risk_context": risk_context,
            "model_registry": model_registry,
            "trial_state": {
                "state": trial_state.get("state"),
                "status": trial_state.get("status"),
                "experiment_id": trial_state.get("experiment_id"),
                "compatible": trial_state.get("compatible"),
                "close_kind": trial_state.get("close_kind"),
                "legacy_closed": trial_state.get("legacy_closed"),
                "fingerprint": trial_state.get("fingerprint"),
            },
            "analysis_time_utc": analysis_time.isoformat(),
            "analysis_scope": scope_info,
            "emission_at_utc": emission_at.isoformat(),
            "model_version": config.VERSION,
            "policy": config.MODEL_POLICY,
            "model_fingerprint": effective_fingerprint,
            "config_sha256": effective_config_sha256(),
            "config_values": effective_config_values(),
        })
        if block_reason:
            analysis = _blocked_analysis(block_reason, colombia)
            analysis["input_rejections"] = input_rejections
            logger.error("[Refresh] bloqueado: %s", block_reason)
        else:
            analysis = run_full_analysis(
                colombia_data=analysis_colombia,
                player_stats=player_stats,
                team_metrics=team_metrics,
                injuries=injuries,
                b2b_info=b2b,
                bankroll_cop=bankroll_cop,
                player_std=player_std,
                model_registry=model_registry,
                risk_context=risk_context,
                analysis_time=analysis_time,
            )
            analysis["input_rejections"] = input_rejections
        # Explicit preflight + activation is the only path that creates/starts a
        # prospective trial. Refresh only reads the current frozen state.
        analysis = apply_trial_policy(analysis, trial_state)
        analysis["summary"]["model_fingerprint"] = effective_fingerprint
        scope_summary = {
            **scope_info,
            "scope_filter": colombia.get("scope_filter"),
            "acquisition": acquisition_info,
        }
        analysis["summary"]["analysis_scope"] = scope_summary
        analysis["summary"]["acquisition"] = acquisition_info
        prop_audit = audit_prop_pipeline(
            colombia, injuries, emission_at, raw_market_data=provider_raw,
            player_stats=player_stats, roster_meta=roster_meta,
        )
        analysis["summary"]["identity_summary"] = identity_summary
        analysis["summary"]["props_funnel"] = {
            "policy": prop_audit.get("policy"),
            "checked_at_utc": prop_audit.get("checked_at_utc"),
            "counts": prop_audit.get("counts"),
            "exclusions": prop_audit.get("exclusions"),
            "identity": prop_audit.get("identity"),
            "dedupe": {k: v for k, v in (prop_audit.get("dedupe") or {}).items() if k != "groups"},
            "units": prop_audit.get("units"),
            "m0": {k: v for k, v in (prop_audit.get("m0") or {}).items() if k != "sample_contracts"},
            "m0_sample_contracts": (prop_audit.get("m0") or {}).get("sample_contracts") or [],
            "events": prop_audit.get("events"),
        }
        analysis["summary"]["availability_coverage"] = {
            k: availability_coverage.get(k)
            for k in (
                "policy", "status", "reason", "official_report_status",
                "official_report_reason", "official_report_at", "report_age_minutes",
                "fresh", "reported_events", "report_events_total",
                "report_events_eligible", "report_events_excluded",
                "report_excluded_event_keys", "team_cells", "eligible_teams",
                "excluded_teams", "market_events_total", "market_events_eligible",
                "market_events_excluded", "excluded_market_by_reason",
                "opportunities_total", "opportunities_eligible",
                "opportunities_excluded", "opportunity_exclusion_reasons",
                "coverage_note",
            )
        }
        analysis["summary"]["availability_excluded_from_analysis"] = sum(
            1 for p in (colombia.get("props") or [])
            if isinstance(p, dict) and p.get("availability_eligible") is False
        )
        availability_error = (injuries or {}).get("availability_error") if isinstance(injuries, dict) else None
        if availability_error:
            message = f"Reporte oficial NBA no disponible: {availability_error}"
            logger.warning("[Disponibilidad] %s", message)
            warnings = analysis["summary"].setdefault("warnings", [])
            if message not in warnings:
                warnings.append(message)
        if (availability_coverage.get("report_events_excluded") or 0) > 0:
            message = (
                "Disponibilidad oficial: "
                f"{availability_coverage['report_events_excluded']} partido(s) excluidos por equipo sin reporte (R7)"
            )
            warnings = analysis["summary"].setdefault("warnings", [])
            if message not in warnings:
                warnings.append(message)
        lineage_snapshots = [
            {
                "role": "colombia_raw_provider",
                "snapshot_id": raw_snapshot_id,
                "provider": "fetch_all_colombia",
                "transformation": "provider_raw_preserved_before_enrichment_and_reconciliation",
                "metadata": {
                    "raw_table": "colombia_raw",
                    "colombia_raw_id": raw_table_id,
                },
            },
            {
                "role": "colombia_market_input",
                "snapshot_id": colombia_input_snapshot_id,
                "provider": "local_books+availability+schedule_consensus+identity",
                "transformation": "enrich_schedule(reconcile_schedule(attach_spreads(raw)))+availability_policy+player_team_identity_exact_v1",
                "metadata": {
                    "raw_snapshot_id": raw_snapshot_id,
                    "availability_policy": availability_coverage.get("policy"),
                    "availability_report_events_eligible": availability_coverage.get("report_events_eligible"),
                    "availability_report_events_excluded": availability_coverage.get("report_events_excluded"),
                    "identity_policy": identity_summary.get("policy"),
                    "identity_roster_snapshot_id": (roster_meta or {}).get("snapshot_id"),
                    "identity_rows_verified": identity_summary.get("rows_verified"),
                    "identity_rows_contradictory": identity_summary.get("rows_contradictory"),
                    "identity_rows_unknown": identity_summary.get("rows_unknown"),
                    "dedupe_policy": "equivalent_provider_representations_only",
                    "raw_provider_rows": (prop_dedupe.get("duplicates") or {}).get("raw_provider_rows"),
                    "unique_provider_offers": (prop_dedupe.get("duplicates") or {}).get("unique_provider_offers"),
                    "duplicate_equivalent_rows": (prop_dedupe.get("duplicates") or {}).get("duplicate_equivalent_rows"),
                },
            },
            {
                "role": "player_stats",
                "snapshot_id": pstats_snapshot_id,
                "provider": "nba_stats",
                "transformation": "fetch_player_baselines_or_cached_snapshot",
                "metadata": {"origin": pstats_origin},
            },
            {
                "role": "team_metrics",
                "snapshot_id": tmetrics_snapshot_id,
                "provider": "nba_stats",
                "transformation": "fetch_team_advanced_metrics_or_cached_snapshot",
                "metadata": {"origin": tmetrics_origin},
            },
            {
                "role": "player_std",
                "snapshot_id": pstd_snapshot_id,
                "provider": "nba_stats",
                "transformation": "build_player_std_snapshot(player_stats, positions)",
                "metadata": {"origin": pstd_origin},
            },
            {
                "role": "injuries",
                "snapshot_id": injuries_snapshot_id,
                "provider": "injuries_b2b+availability",
                "transformation": "fetch_nba_injuries(enrich_availability(...))",
            },
            {
                "role": "b2b",
                "snapshot_id": b2b_snapshot_id,
                "provider": "injuries_b2b",
                "transformation": "fetch_back_to_back_teams(event_dates)",
            },
            {
                "role": "analysis_context",
                "snapshot_id": analysis_context_snapshot_id,
                "provider": "internal_bankroll_risk_registry",
                "transformation": "bankroll/risk_context/model_registry snapshot prior to inference",
            },
        ]
        analysis["summary"]["book_errors"] = colombia.get("errors", {})
        analysis["summary"]["refresh_seconds"] = round((datetime.now(timezone.utc) - started).total_seconds(), 2)
        _set_progress(94, "saving", "Guardando snapshots")

        # Legacy reconciled raw snapshot remains for compatibility; the lineage
        # table and observation relations point to the pre-inference snapshots
        # captured above. record_predictions persists picks + manifest atomically
        # with predictions, observations and their immutable lineage relations.
        reconciled_raw_snapshot_id = db.save_snapshot("colombia_raw", colombia)
        compact_trial_state = {
            "state": trial_state.get("state"),
            "status": trial_state.get("status"),
            "experiment_id": trial_state.get("experiment_id"),
            "compatible": trial_state.get("compatible"),
            "close_kind": trial_state.get("close_kind"),
            "legacy_closed": trial_state.get("legacy_closed"),
            "fingerprint": trial_state.get("fingerprint"),
        }
        emission = db.record_predictions(
            analysis,
            data_snapshot_id=raw_snapshot_id,
            model_fingerprint=analysis["summary"]["model_fingerprint"],
            lineage_snapshots=lineage_snapshots,
            issued_at=datetime.now(timezone.utc),
            execution_context={
                "reconciled_raw_snapshot_id": reconciled_raw_snapshot_id,
                "analysis_time_utc": analysis_time.isoformat(),
                "analysis_scope": scope_summary,
                "trial_state": compact_trial_state,
            },
            return_emission=True,
        )
        picks_snapshot_id = emission["picks_snapshot_id"]
        manifest_snapshot_id = emission["analysis_run_manifest_snapshot_id"]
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
        return {
            "ok": True,
            "summary": analysis.get("summary", {}),
            "picks_snapshot_id": picks_snapshot_id,
            "analysis_run_manifest_snapshot_id": manifest_snapshot_id,
            "execution_id": emission.get("execution_id"),
            "observations_count": emission.get("observations_count", 0),
            "observations": emission.get("observations_count", 0),
            "analysis_scope": scope_summary,
            "acquisition": acquisition_info,
        }
    except Exception as exc:
        logger.exception("Refresco fallo: %s", exc)
        _refresh_state["last_error"] = str(exc)
        _set_progress(100, "error", f"Error: {exc}")
        return {"ok": False, "error": str(exc)}
    finally:
        _refresh_state["running"] = False
        _refresh_state["finished_at"] = _now_iso()
        _refresh_lock.release()


def _background_refresh(refresh_stats: bool, scope_day: str = "today") -> None:
    try:
        perform_refresh(refresh_stats=refresh_stats, scope_day=scope_day)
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


def _active_analysis_scope_day(default: str = "today") -> str:
    """Keep automatic refresh on the day the user is currently analyzing."""
    scope = _snapshot_analysis_scope()
    if scope is not None:
        target = str(scope.get("target_date") or "")
        for day in ("today", "tomorrow"):
            try:
                if resolve_analysis_scope(day)["target_date"] == target:
                    return day
            except Exception:
                continue
    return normalize_scope_day(default)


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
            auto_scope_day = _active_analysis_scope_day()
            logger.info("[AUTO] refresh inicial al arrancar (refresh_stats=%s, scope=%s)", need_stats, auto_scope_day)
            await asyncio.to_thread(perform_refresh, need_stats, scope_day=auto_scope_day)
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
            auto_scope_day = _active_analysis_scope_day()
            logger.info(
                "[AUTO] refresh programado cada %s min (refresh_stats=%s, scope=%s)",
                config.REFRESH_INTERVAL_MIN, need_stats, auto_scope_day,
            )
            await asyncio.to_thread(perform_refresh, need_stats, scope_day=auto_scope_day)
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
    # Never start a prospective trial as an API startup side effect. A trial is
    # activated only by tools/start_prospective_trial.py after a READY preflight.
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


@app.middleware("http")
async def ui_cache_policy(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path in ("/", "/index.html"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    elif path.startswith("/static/"):
        if request.query_params.get("v") == UI_ASSET_VERSION:
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
    elif path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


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


def _render_dashboard_html() -> str:
    index = STATIC_DIR / "index.html"
    if not index.exists():
        raise HTTPException(status_code=404, detail="Dashboard no instalado")
    html = index.read_text(encoding="utf-8")
    # Rewrite every local asset URL to the content-derived build id so a
    # normal browser reload after a local deployment fetches the new files
    # instead of reusing a previous cached script/CSS under an unchanged ?v=.
    html = re.sub(
        r'((?:src|href)="/static/[^"?]+)(?:\?[^"]*)?(")',
        lambda m: f'{m.group(1)}?v={UI_ASSET_VERSION}{m.group(2)}',
        html,
    )
    if 'name="ui-build"' not in html:
        injection = (
            f'<meta name="ui-build" content="{UI_BUILD_ID}">\n'
            f'<meta name="ui-version" content="{UI_VERSION}">\n'
            f'<meta name="product-version" content="{config.VERSION}">\n'
            f'<script>window.__UI_BUILD__={json.dumps({"ui_build_id": UI_BUILD_ID, "ui_version": UI_VERSION, "product_version": config.VERSION, "asset_version": UI_ASSET_VERSION})};</script>\n'
        )
        html = html.replace("</head>", injection + "</head>", 1)
    return html


@app.get("/")
def dashboard():
    headers = {
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache",
        "Expires": "0",
    }
    return HTMLResponse(content=_render_dashboard_html(), headers=headers)


@app.get("/index.html")
def dashboard_index_alias():
    return dashboard()


@app.get("/api/ui-version")
def api_ui_version():
    return {
        "product_version": config.VERSION,
        "ui_version": UI_VERSION,
        "ui_build_id": UI_BUILD_ID,
        "asset_version": UI_ASSET_VERSION,
        "cache_policy": {
            "index": "no-store, no-cache, must-revalidate, max-age=0",
            "versioned_static": "public, max-age=31536000, immutable",
            "unversioned_static": "no-cache, must-revalidate",
        },
        "asset_sha256": UI_ASSET_HASHES,
    }


_HEADSHOT_SOURCE_BASE = "https://cdn.nba.com/headshots/nba/latest/260x190/"
_HEADSHOT_MAX_BYTES = 512 * 1024


def _player_headshot_cache_dir() -> Path:
    """Local persistent cache next to the active SQLite DB (staging stays isolated)."""
    db_path = str(getattr(db, "db_path", "") or config.DB_PATH)
    return Path(db_path).resolve().parent / "headshots"


def _fetch_player_headshot_bytes(player_id: str) -> Optional[bytes]:
    """Download one official NBA player headshot server-side (validated PNG only)."""
    import urllib.request

    url = f"{_HEADSHOT_SOURCE_BASE}{player_id}.png"
    request = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0 (NBAQuantLocalDashboard)"}
    )
    with urllib.request.urlopen(request, timeout=8) as response:
        if int(getattr(response, "status", 0) or 0) != 200:
            return None
        data = response.read(_HEADSHOT_MAX_BYTES + 1)
    if not data or len(data) > _HEADSHOT_MAX_BYTES or not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return None
    return data


@app.get("/api/player-headshot/{player_id}")
def api_player_headshot(player_id: str):
    """Same-origin cached headshot proxy; avoids repeated browser downloads per render."""
    if not re.fullmatch(r"\d{1,10}", str(player_id or "")):
        raise HTTPException(status_code=404, detail="Identificador de jugador inválido")
    cache_dir = _player_headshot_cache_dir()
    cache_path = cache_dir / f"{player_id}.png"
    data: Optional[bytes] = None
    if cache_path.is_file():
        try:
            data = cache_path.read_bytes()
        except OSError:
            data = None
    if not data:
        try:
            data = _fetch_player_headshot_bytes(player_id)
        except Exception:
            data = None
        if not data:
            raise HTTPException(status_code=404, detail="Foto de jugador no disponible")
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            tmp_path = cache_dir / f".{player_id}.{os.getpid()}.{threading.get_ident()}.tmp"
            tmp_path.write_bytes(data)
            tmp_path.replace(cache_path)
        except OSError:
            logger.warning("No se pudo cachear headshot %s en disco", player_id)
    return Response(
        content=data,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=43200"},
    )


def _dashboard_data_version() -> str:
    """Cheap version marker for UI polling; changes when relevant snapshots change."""
    parts = []
    for kind in (
        "picks", "colombia_raw", "analysis_context", "analysis_run_manifest",
        "injuries", "b2b", "player_stats", "team_metrics", "player_std",
        "nba_schedule", "settlement_run",
    ):
        try:
            snap = db.get_latest_snapshot(kind)
        except Exception:
            snap = None
        if snap:
            parts.append(f"{kind}:{snap.get('id')}:{snap.get('created_at')}")
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:24]


@app.get("/health")
def health(request: Request = None):
    return {
        "status": "ok",
        "version": config.VERSION,
        "ui_version": UI_VERSION,
        "ui_build_id": UI_BUILD_ID,
        "data_version": _dashboard_data_version(),
        "refresh": _view_payload(_refresh_state, request),
    }


@app.get('/api/trial')
def api_trial():
    data = db.trial_status()
    try:
        current_fp = current_model_fingerprint(db)
        conn = db._connect()
        try:
            row = conn.execute(
                "SELECT id, kind, created_at, "
                "json_extract(payload_json,'$.model_fingerprint') AS fingerprint, "
                "json_extract(payload_json,'$.version') AS version, "
                "json_extract(payload_json,'$.model_policy') AS model_policy, "
                "json_extract(payload_json,'$.policy') AS policy, "
                "json_extract(payload_json,'$.reason') AS reason "
                "FROM snapshots WHERE kind IN ('baseline_seed','rebaseline_seed') "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
        baseline_info = {
            "available": False,
            "status": "no_baseline_snapshot",
            "policy": "baseline_identity_summary_v1",
            "current_fingerprint": current_fp,
            "current_version": config.VERSION,
            "current_policy": config.MODEL_POLICY,
        }
        if row is not None:
            baseline_fp = row["fingerprint"]
            baseline_version = row["version"]
            baseline_policy = row["model_policy"] or row["policy"]
            mismatch = []
            if baseline_fp != current_fp:
                mismatch.append("baseline_fingerprint_mismatch")
            if baseline_version != config.VERSION:
                mismatch.append("baseline_version_mismatch")
            if baseline_policy != config.MODEL_POLICY:
                mismatch.append("baseline_policy_mismatch")
            baseline_info = {
                "available": True,
                "status": "passed" if not mismatch else "blocked",
                "policy": "baseline_identity_summary_v1",
                "snapshot_id": row["id"],
                "kind": row["kind"],
                "created_at": row["created_at"],
                "fingerprint": baseline_fp,
                "version": baseline_version,
                "model_policy": baseline_policy,
                "reason": row["reason"],
                "current_fingerprint": current_fp,
                "current_version": config.VERSION,
                "current_policy": config.MODEL_POLICY,
                "compatible": not mismatch,
                "mismatch_reasons": mismatch,
                "backup_sha256_verified": None,
                "note": "Comprobacion de identidad/fingerprint en solo lectura; no verifica el hash del backup ni autoriza activacion.",
            }
        data["baseline"] = baseline_info
        data["current_model_fingerprint"] = current_fp
    except Exception as exc:  # pragma: no cover - defensa para DB legacy sin snapshots
        data["baseline"] = {"available": False, "status": "error", "error": type(exc).__name__}
    return data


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
    scope_day: Optional[str] = None,
    _: None = Depends(verify_token),
):
    explicit_scope = scope_day is not None and str(scope_day).strip() != ""
    try:
        normalized_day = normalize_scope_day(
            scope_day if explicit_scope else _active_analysis_scope_day()
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if _refresh_lock.locked():
        raise HTTPException(status_code=409, detail="Ya hay un refresco en curso")
    scope_info = resolve_analysis_scope(normalized_day)
    if explicit_scope:
        background_tasks.add_task(_background_refresh, refresh_stats, normalized_day)
    else:
        # Backward-compatible call shape for existing callers/tests that omit scope_day.
        background_tasks.add_task(_background_refresh, refresh_stats)
    return {
        "ok": True, "accepted": True, "message": "Refresco en background",
        "scope_day": normalized_day, "scope": scope_info,
    }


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


def _snapshot_analysis_scope() -> Optional[Dict[str, Any]]:
    """Persisted scope of the latest analysis run (None for legacy snapshots)."""
    try:
        ctx = db.get_latest_snapshot("analysis_context")
    except Exception:
        ctx = None
    saved = scope_from_dict(((ctx or {}).get("data") or {}).get("analysis_scope"))
    if saved is not None:
        return saved
    try:
        picks = db.get_latest_snapshot("picks")
    except Exception:
        picks = None
    raw = (((picks or {}).get("data") or {}).get("summary") or {}).get("analysis_scope")
    return scope_from_dict(raw)


def _requested_scope(
    day: Optional[str],
    *,
    now: Optional[datetime] = None,
):
    """Return (scope_info, scope_meta, mismatch) for an explicit Hoy/Mañana request."""
    if day in (None, ""):
        return None, None, False
    try:
        info = resolve_analysis_scope(day, now=now or datetime.now(timezone.utc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    snapshot_scope = _snapshot_analysis_scope()
    mismatch = bool(
        snapshot_scope is not None
        and str(snapshot_scope.get("target_date")) != str(info["target_date"])
    )
    status = "mismatch" if mismatch else ("scoped" if snapshot_scope is not None else "filtered_legacy_snapshot")
    action_label = "Calcular jornada de mañana" if info["day"] == "tomorrow" else "Calcular jornada de hoy"
    meta = {
        "requested": info["day"],
        "day": info["day"],
        "scope_day": info["day"],
        "label": info["label"],
        "scope_label": info["label"],
        "target_date": info["target_date"],
        "start_utc": info["start_utc"],
        "end_utc": info["end_utc"],
        "timezone": info["timezone"],
        "resolved_at_utc": info["resolved_at_utc"],
        "snapshot_scope": snapshot_scope,
        "status": status,
        "matches_requested": not mismatch,
        "action_required": "refresh_scope" if mismatch else None,
        "action_label": action_label if mismatch else None,
        "message": (
            f"El snapshot disponible pertenece a la jornada {snapshot_scope.get('target_date')}; "
            f"calcula o selecciona la jornada solicitada ({info['target_date']})."
            if mismatch
            else (
                "El snapshot no registra alcance de jornada; se filtraron los datos por la jornada solicitada."
                if status == "filtered_legacy_snapshot" else None
            )
        ),
    }
    return info, meta, mismatch


def _filter_rows_for_scope(
    rows: Any, events_map: Dict[str, Any], scope_info: Optional[Dict[str, Any]]
) -> list:
    rows = list(rows or [])
    if scope_info is None:
        return rows
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        start = row.get("start_time")
        if not start:
            ev = events_map.get(str(row.get("match_key") or "")) or {}
            start = ev.get("start_time")
        if start_in_scope(start, scope_info):
            out.append(row)
    return out


def _filter_events_for_scope(
    events: Dict[str, Any], scope_info: Optional[Dict[str, Any]]
) -> Dict[str, Any]:
    if scope_info is None:
        return dict(events or {})
    return {
        key: ev for key, ev in (events or {}).items()
        if isinstance(ev, dict) and start_in_scope(ev.get("start_time") or ev.get("start"), scope_info)
    }


@app.get("/api/nba/events")
def api_events(day: Optional[str] = None):
    snap = _require_snapshot("colombia_raw")
    scope_info, scope_meta, mismatch = _requested_scope(day)
    if mismatch:
        return {
            "updated_at": snap["created_at"], "events": {}, "scope": scope_meta,
            "scope_mismatch": True, "action_required": "refresh_scope",
        }
    events = _filter_events_for_scope(snap["data"].get("events", {}), scope_info)
    return {
        "updated_at": snap["created_at"],
        "events": _sort_events_chrono(events),
        **({"scope": scope_meta} if scope_meta is not None else {}),
    }


@app.get("/api/nba/markets")
def api_markets(bookmaker: Optional[str] = None, market: Optional[str] = None, day: Optional[str] = None):
    snap = _require_snapshot("colombia_raw")
    scope_info, scope_meta, mismatch = _requested_scope(day)
    events_map = snap["data"].get("events", {}) or {}
    items = [] if mismatch else _filter_rows_for_scope(snap["data"].get("markets", []), events_map, scope_info)
    if bookmaker:
        items = [x for x in items if str(x.get("bookmaker", "")).lower() == bookmaker.lower()]
    if market:
        items = [x for x in items if str(x.get("market", "")).lower() == market.lower()]
    return {
        "updated_at": snap["created_at"], "count": len(items), "markets": items,
        **({"scope": scope_meta} if scope_meta is not None else {}),
        **({"scope_mismatch": True, "action_required": "refresh_scope"} if mismatch else {}),
    }


@app.get("/api/nba/props")
def api_props(bookmaker: Optional[str] = None, player: Optional[str] = None, day: Optional[str] = None):
    snap = _require_snapshot("colombia_raw")
    scope_info, scope_meta, mismatch = _requested_scope(day)
    events_map = snap["data"].get("events", {}) or {}
    items = [] if mismatch else _filter_rows_for_scope(snap["data"].get("props", []), events_map, scope_info)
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
    return {
        "updated_at": snap["created_at"], "count": len(items), "props": items,
        **({"scope": scope_meta} if scope_meta is not None else {}),
        **({"scope_mismatch": True, "action_required": "refresh_scope"} if mismatch else {}),
    }


@app.get("/api/nba/insights")
def api_insights(
    request: Request = None,
    min_hit_rate: float = 50.0,
    market: Optional[str] = None,
    side: Optional[str] = None,
    venue: Optional[str] = None,
    match_key: Optional[str] = None,
    day: Optional[str] = None,
):
    """Tendencias empiricas L15 + Wilson LB + capa Quant (para la pestana Analisis)."""
    col_snap = _require_snapshot("colombia_raw")
    scope_info, scope_meta, mismatch = _requested_scope(day)
    if mismatch:
        return {
            "updated_at": col_snap["created_at"], "count": 0, "insights": [], "events": {},
            "scope": scope_meta, "scope_mismatch": True, "action_required": "refresh_scope",
        }
    events_map = col_snap["data"].get("events", {}) or {}
    events_scoped = _filter_events_for_scope(events_map, scope_info)
    props_scoped = _filter_rows_for_scope(col_snap["data"].get("props", []), events_map, scope_info)
    stats_snap = db.get_latest_snapshot("player_stats")
    if not stats_snap:
        return {
            "updated_at": col_snap["created_at"], "count": 0, "insights": [],
            "events": _sort_events_chrono(events_scoped),
            **({"scope": scope_meta} if scope_meta is not None else {}),
        }
    all_picks = _current_pick_list(day=day) if day else _current_pick_list()
    items = build_prop_insights(
        props_scoped,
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
        "events": _sort_events_chrono(events_scoped),
        **({"scope": scope_meta} if scope_meta is not None else {}),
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


def _scope_mismatch_slate(scope_meta: Dict[str, Any], updated_at: Optional[str] = None) -> Dict[str, Any]:
    """Empty, explicit response when the stored snapshot belongs to another Bogota day."""
    return {
        "updated_at": updated_at,
        "timezone": config.TIMEZONE,
        "count": 0,
        "date_range": {
            "start": None, "end": None, "distinct_dates": [],
            "is_single_day": False, "timezone": config.TIMEZONE,
        },
        "props_summary": {},
        "availability_summary": {},
        "games": [],
        "scope": scope_meta,
        "scope_mismatch": True,
        "action_required": "refresh_scope",
    }


@app.get("/api/nba/slate")
def api_slate(request: Request = None, day: Optional[str] = None):
    """Jornada ordenada cronologicamente; acotada a Hoy/Mañana (America/Bogota)."""
    col_snap = _require_snapshot("colombia_raw")
    scope_info, scope_meta, mismatch = _requested_scope(day)
    if mismatch:
        return _scope_mismatch_slate(scope_meta, col_snap["created_at"])
    cdata = snap_data = col_snap["data"]
    events_map = snap_data.get("events", {}) or {}
    if scope_info is not None:
        events_scoped = _filter_events_for_scope(events_map, scope_info)
        cdata = dict(snap_data)
        cdata["events"] = events_scoped
        cdata["props"] = _filter_rows_for_scope(snap_data.get("props", []), events_map, scope_info)
        cdata["markets"] = _filter_rows_for_scope(snap_data.get("markets", []), events_map, scope_info)
        events_map = events_scoped
    events = _sort_events_chrono(events_map)
    props = cdata.get("props", []) or []
    markets = cdata.get("markets", []) or []

    all_picks = _current_pick_list(day=day) if day else _current_pick_list()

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

    now = datetime.now(timezone.utc)
    injuries_snap = db.get_latest_snapshot("injuries")
    injuries_data = (
        injuries_snap.get("data")
        if isinstance(injuries_snap, dict) and isinstance(injuries_snap.get("data"), dict)
        else {}
    )
    raw_market_data = None
    get_raw = getattr(db, "get_latest_colombia_raw", None)
    if callable(get_raw):
        try:
            raw_row = get_raw()
            if isinstance(raw_row, dict) and isinstance(raw_row.get("data"), dict):
                raw_market_data = raw_row.get("data")
        except Exception:
            raw_market_data = None
    availability_coverage = assess_availability_coverage(cdata, injuries_data, now)
    stats_snap = db.get_latest_snapshot("player_stats")
    player_stats_data = (
        stats_snap.get("data") if isinstance(stats_snap, dict)
        and isinstance(stats_snap.get("data"), dict) else None
    )
    roster_meta = (
        {"snapshot_id": stats_snap.get("id"), "captured_at": stats_snap.get("created_at"),
         "source": "player_stats_snapshot"}
        if isinstance(stats_snap, dict) else None
    )
    prop_pipeline = audit_prop_pipeline(
        cdata, injuries_data, now, raw_market_data=raw_market_data,
        player_stats=player_stats_data, roster_meta=roster_meta,
    )
    prop_counts = prop_pipeline.get("counts") or {}
    prop_m0 = prop_pipeline.get("m0") or {}
    live_props_by_match: Dict[str, int] = {}
    pregame_props_by_match: Dict[str, int] = {}
    for p in props:
        if not isinstance(p, dict) or not p.get("match_key"):
            continue
        mk = p.get("match_key")
        ev = events.get(mk) or {}
        is_live = bool(p.get("is_live") or ev.get("is_live") or str(ev.get("game_state") or "").lower() in ("in", "live"))
        if is_live:
            live_props_by_match[mk] = live_props_by_match.get(mk, 0) + 1
        else:
            pregame_props_by_match[mk] = pregame_props_by_match.get(mk, 0) + 1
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
        availability = (availability_coverage.get("event_assessments") or {}).get(mk) or {}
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
                "props_live_count": live_props_by_match.get(mk, 0),
                "props_pregame_count": pregame_props_by_match.get(mk, 0),
                "availability_status": availability.get("status") or "unknown",
                "availability_eligible": bool(availability.get("eligible")),
                "availability_reason": availability.get("reason") or "availability_unknown",
                "availability_teams": availability.get("teams") or {},
                "tier_a_count": sum(1 for x in mpicks if x.get("tier") == "A"),
                "tier_b_count": sum(1 for x in mpicks if x.get("tier") == "B"),
                "tier_c_count": sum(1 for x in mpicks if x.get("tier") == "C"),
                "bettable_count": sum(1 for x in mpicks if x.get("signal_status") == "BETTABLE"),
                "paper_signal_count": sum(1 for x in mpicks if x.get("signal_status") == "PAPER_SIGNAL"),
                "picks": mpicks[:10],
                "top_insights": mins[:6],
            }
        )

    dates_co = sorted({g["date_co"] for g in games if g.get("date_co")})
    date_range = {
        "start": dates_co[0] if dates_co else None,
        "end": dates_co[-1] if dates_co else None,
        "distinct_dates": dates_co,
        "is_single_day": len(dates_co) == 1,
        "timezone": config.TIMEZONE,
    }
    props_summary = {
        "policy": prop_pipeline.get("policy"),
        "checked_at_utc": prop_pipeline.get("checked_at_utc"),
        "received_props": int(prop_counts.get("props_received_raw") or 0),
        "normalized_props": int(prop_counts.get("props_normalized") or 0),
        "live_excluded": int(prop_counts.get("live_excluded") or 0),
        "pregame_candidates": int(prop_counts.get("pregame_candidates") or 0),
        "availability_eligible_pregame": int(prop_counts.get("availability_eligible_pregame") or 0),
        "pregame_eligible": int(prop_counts.get("availability_eligible_pregame") or 0),
        "unique_provider_offers": int(prop_counts.get("unique_provider_offers") or 0),
        "duplicate_equivalent_rows": int(prop_counts.get("duplicate_equivalent_rows") or 0),
        "valid_two_sided": int(prop_counts.get("valid_two_sided") or 0),
        "m0_calculable": int(prop_counts.get("m0_calculable") or 0),
        "canonical_opportunities_total": int(prop_counts.get("canonical_opportunities_total") or 0),
        "canonical_opportunities_eligible": int(prop_counts.get("canonical_opportunities_eligible") or 0),
        "canonical_opportunities_with_valid_pair": int(prop_counts.get("canonical_opportunities_with_valid_pair") or 0),
        "exclusions": prop_pipeline.get("exclusions") or {},
        "identity": prop_pipeline.get("identity") or {},
        "dedupe": {k: v for k, v in (prop_pipeline.get("dedupe") or {}).items() if k != "groups"},
        "coverage_units": prop_pipeline.get("coverage") or {},
        "m0_method": prop_m0.get("method"),
        "m0_avg_overround_vig_pct": prop_m0.get("avg_overround_vig_pct"),
        "m0_coverage_pct_of_pregame": prop_m0.get("coverage_pct_of_pregame"),
        "m0_coverage_pct_of_unique_offers": prop_m0.get("coverage_pct_of_unique_offers"),
        "legacy_raw_row_coverage_pct": prop_m0.get("coverage_pct_of_raw_rows_legacy"),
        "legacy_raw_row_coverage_label": prop_m0.get("coverage_pct_of_pregame_label"),
        "events": prop_pipeline.get("events") or {},
        "raw_payload_provided": bool((prop_pipeline.get("raw_payload") or {}).get("raw_provided")),
        "raw_props_count": (prop_pipeline.get("raw_payload") or {}).get("raw_props"),
    }
    availability_summary = {
        k: availability_coverage.get(k)
        for k in (
            "policy", "status", "reason", "official_report_status",
            "official_report_reason", "official_report_at", "report_age_minutes",
            "fresh", "reported_events", "report_events_total",
            "report_events_eligible", "report_events_excluded",
            "report_excluded_event_keys", "team_cells", "eligible_teams",
            "excluded_teams", "market_events_total", "market_events_eligible",
            "market_events_excluded", "excluded_market_by_reason",
            "opportunities_total", "opportunities_eligible",
            "opportunities_excluded", "opportunity_exclusion_reasons",
            "events_total", "events_in_official_report", "events_eligible",
            "events_with_not_submitted", "events_with_no_record",
            "events_with_error_or_stale", "events_missing_from_report",
            "team_event_records_total", "team_event_records_by_status",
            "team_event_records_submitted", "team_event_records_not_submitted",
            "team_event_records_no_record", "team_event_records_unknown",
            "team_event_records_error", "team_event_records_stale",
            "teams_unique_total", "teams_unique_all_records_submitted",
            "teams_unique_with_any_not_submitted", "teams_unique_with_any_no_record",
            "teams_unique_with_any_error", "teams_unique_with_any_unknown",
            "teams_by_worst_status", "current_opportunity_scope_available",
            "current_opportunity_events_total", "current_opportunity_events_eligible",
            "current_opportunity_events_excluded",
            "current_opportunity_team_event_records_total",
            "current_opportunity_team_event_records_submitted",
            "current_opportunity_team_event_records_not_submitted",
            "current_opportunity_team_event_records_no_record",
            "current_opportunity_team_event_records_error",
            "date_range", "units", "coverage_note",
        )
    }
    payload = {
        "updated_at": col_snap["created_at"],
        "timezone": config.TIMEZONE,
        "count": len(games),
        "date_range": date_range,
        "props_summary": props_summary,
        "availability_summary": availability_summary,
        "games": _view_payload(games, request),
    }
    if scope_meta is not None:
        payload["scope"] = scope_meta
    return payload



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


def _current_picks_payload(day: Optional[str] = None):

    snap = _require_snapshot("picks")
    payload = {"updated_at": snap["created_at"], **copy.deepcopy(snap["data"])}
    # Keep heavy audit populations in the immutable snapshot (replay/observability)
    # instead of re-serializing them on every dashboard poll.
    audit_omitted = {}
    for audit_key in ("candidate_audit", "input_rejections", "slate_coverage"):
        if audit_key in payload:
            value = payload.pop(audit_key)
            audit_omitted[audit_key] = len(value) if isinstance(value, (list, dict)) else 0
    if audit_omitted:
        payload["audit_omitted_counts"] = audit_omitted
    summary = payload.get("summary") or {}
    payload.setdefault("unmatched_players", summary.get("unmatched_players", []))
    now = datetime.now(timezone.utc)
    scope_info, scope_meta, scope_mismatch = _requested_scope(day, now=now)
    age = _snapshot_age_hours(snap)
    age_min = age * 60 if age is not None else None
    tiers = ("tier_a", "tier_b", "tier_c")
    for key in tiers:
        payload.setdefault(key, [])
    payload.setdefault("parlays", [])
    payload.setdefault("paper_parlays", [])
    has_picks = any(payload.get(t) for t in tiers) or bool(payload.get("parlays"))
    stale_reason = ""

    if scope_mismatch:
        # Never mix another day's picks into the requested day: require an
        # explicit scoped refresh instead of silently showing stale cards.
        for key in tiers:
            payload[key] = []
        payload["parlays"] = []
        payload["paper_parlays"] = []
        payload["unmatched_players"] = []
        for key in ("funnel", "props_funnel", "availability_coverage", "scraper",
                    "book_errors", "identity_summary", "availability_excluded_from_analysis"):
            summary.pop(key, None)
        summary["events_count"] = 0
        summary["book_counts"] = {}
    elif age_min is None or age_min > config.PICKS_MAX_AGE_MIN:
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
        def _in_scope(item: Dict[str, Any]) -> bool:
            return scope_info is None or start_in_scope(item.get("start_time"), scope_info)

        filtered: Dict[str, list] = {}
        for key in tiers:
            filtered[key] = [
                p for p in (payload.get(key) or [])
                if _pick_is_current(p, now) and _in_scope(p)
            ]
        payload.update(filtered)
        payload["parlays"] = [
            par for par in (payload.get("parlays") or [])
            if par.get("legs")
            and all(_pick_is_current(leg, now) and _in_scope(leg) for leg in par["legs"])
        ]
        payload["paper_parlays"] = [
            par for par in (payload.get("paper_parlays") or [])
            if par.get("legs")
            and all(_pick_is_current(leg, now) and _in_scope(leg) for leg in par["legs"])
        ]
        if has_picks and not any(payload.get(t) for t in tiers) and not payload["parlays"]:
            stale_reason = "todos los picks son de partidos iniciados o sin start_time valido"

    if stale_reason:
        payload["stale"] = True
        payload["stale_reason"] = stale_reason
    else:
        payload["stale"] = False
        payload["stale_reason"] = ""
    if scope_meta is not None:
        payload["scope"] = scope_meta
        payload["scope_mismatch"] = scope_mismatch
        if scope_mismatch:
            payload["action_required"] = "refresh_scope"
    if summary:
        summary["tier_a_count"] = len(payload.get("tier_a") or [])
        summary["tier_b_count"] = len(payload.get("tier_b") or [])
        summary["tier_c_count"] = len(payload.get("tier_c") or [])
        summary["parlays_count"] = len(payload.get("parlays") or [])
        summary["stale"] = payload["stale"]
        summary["stale_reason"] = stale_reason
    # Runtime config/rules for the dashboard so it never guesses whether
    # parlays are enabled or conflates state.parlays with state.paperParlays.
    payload["parlays_enabled"] = bool(config.ENABLE_PARLAYS)
    payload["parlay_rules"] = {
        "enabled": bool(config.ENABLE_PARLAYS),
        "max_odds": float(config.MAX_PARLAY_ODDS),
        "correlation_penalty": float(config.PARLAY_CORRELATION_PENALTY),
        "correlation_assumption": "fixed_unvalidated_heuristic",
    }
    payload["model_assumptions"] = {
        # Fixed model fatigue factors from models/hybrid_engine.py (B2B away/home);
        # they are assumptions, not detected B2B alerts.
        "b2b_away_factor": 0.945,
        "b2b_home_factor": 0.965,
        "bootstrap_samples": int(config.BOOTSTRAP_SAMPLES),
    }
    trial = db.trial_status()
    # Pause policy also applies when no trial exists (not_started/blocked):
    # diagnostic analysis is visible, never active monetary recommendations.
    apply_trial_policy(payload, trial)
    return payload


_PUBLIC_PRIVATE_KEYS = frozenset({
    "sample_json", "db_path", "db_path_readonly", "backup_path", "manifest_path",
    "source_db", "raw_file", "summary_file", "raw_payload_file", "log_path",
    "pidfile", "output", "api_token", "token", "secret", "password",
    "authorization", "odds_api_key",
})
_PUBLIC_ABS_PATH_RE = re.compile(
    r"(?:/home/|/mnt/|/Users/|/tmp/|/var/|/opt/|[A-Za-z]:\\Users\\)[^\s\"']*"
)


def _sanitize_public_payload(value):
    """Remove private local paths/sensitive keys from unauthenticated payloads."""
    if isinstance(value, dict):
        return {
            key: _sanitize_public_payload(item)
            for key, item in value.items()
            if str(key) not in _PUBLIC_PRIVATE_KEYS
        }
    if isinstance(value, list):
        return [_sanitize_public_payload(item) for item in value]
    if isinstance(value, str):
        if _PUBLIC_ABS_PATH_RE.search(value):
            return _PUBLIC_ABS_PATH_RE.sub("<private-path>", value)
        return value
    return copy.deepcopy(value)


def _view_payload(payload, request=None):
    try:
        if request is not None:
            verify_token(request)
            return payload
    except HTTPException:
        pass
    return _sanitize_public_payload(public_payload(payload))


@app.get("/api/nba/picks")
def api_picks(request: Request = None, day: Optional[str] = None):
    return _view_payload(_current_picks_payload(day=day), request)


def _current_pick_list(day: Optional[str] = None):
    try:
        payload = _current_picks_payload(day=day)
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


_BET_MARKET_CODES_BY_LABEL = {
    "puntos": "player_points", "rebotes": "player_rebounds",
    "asistencias": "player_assists", "triples": "player_threes",
    "pra": "player_pra", "p+r": "player_pr", "p+a": "player_pa", "r+a": "player_ra",
    "ganador": "moneyline", "moneyline": "moneyline", "hándicap": "spread", "handicap": "spread",
    "total": "total",
}


def _find_saved_pick(prediction_id: Optional[str]) -> Optional[Dict[str, Any]]:
    if not prediction_id:
        return None
    try:
        snap = db.get_latest_snapshot("picks")
    except Exception:
        return None
    data = (snap or {}).get("data") or {}
    for bucket in ("tier_a", "tier_b", "tier_c"):
        for pick in data.get(bucket) or []:
            if isinstance(pick, dict) and pick.get("prediction_id") == prediction_id:
                return pick
    return None


def _latest_bet_market_snapshot():
    for kind in ("colombia_input", "colombia_raw"):
        try:
            snap = db.get_latest_snapshot(kind)
        except Exception:
            snap = None
        if snap and isinstance(snap.get("data"), dict):
            return kind, snap["data"], snap.get("created_at")
    return None, {}, None


def _find_matching_bet_prop(
    data: Dict[str, Any], *, match_key: Optional[str], market_code: str,
    side: Optional[str], line: Optional[float], player: Optional[str], bookmaker: Optional[str],
) -> Optional[Dict[str, Any]]:
    mkey = str(match_key or "")
    pkey = normalize_name(canonical_player(player or ""))
    best = None
    best_rank = None
    for row in data.get("props") or []:
        if not isinstance(row, dict):
            continue
        if mkey and str(row.get("match_key") or "") != mkey:
            continue
        rmarket = str(row.get("market") or row.get("market_code") or "")
        if market_code and rmarket != market_code:
            continue
        if pkey and normalize_name(canonical_player(row.get("canonical_player") or row.get("player") or "")) != pkey:
            continue
        rline = row.get("line")
        if line is not None and rline is not None:
            try:
                if abs(float(rline) - float(line)) > 1e-9:
                    continue
            except (TypeError, ValueError):
                continue
        rank = (
            0 if bookmaker and str(row.get("bookmaker") or "").lower() == str(bookmaker).lower() else 1,
            -int(row.get("raw_provider_props_index") or 0),
        )
        if best_rank is None or rank < best_rank:
            best, best_rank = row, rank
    return best


def _extract_bet_provider_fields(row: Optional[Dict[str, Any]], event: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not row:
        return {}
    keys = (
        "provider_event_id", "provider_event_name", "provider_betoffer_id",
        "provider_market_id", "provider_market_label", "provider_player_id",
        "provider_outcome_ids", "provider_team_participant_id", "source_format",
        "period", "overtime_included", "threshold", "rules_signature", "resolution_key",
        "line_label", "captured_at", "raw_provider_props_index",
        "canonical_offer_id", "source_row_indexes",
    )
    out = {key: row.get(key) for key in keys if row.get(key) is not None}
    if event:
        for key in ("provider_event_id", "provider_event_name", "schedule_verification", "external_context"):
            if event.get(key) is not None and key not in out:
                out[key] = event.get(key)
    if row.get("source_rows"):
        out["source_rows"] = row.get("source_rows")
    return out


def _build_bet_registration_enrichment(
    body: BetCreate, pick: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """Freeze registered terms and verify identity/rules for local tracking/closing."""
    pick = pick or _find_saved_pick(body.prediction_id)
    match_key = str(body.match_key or (pick or {}).get("match_key") or "").strip()
    market_code = str(body.market_code or (pick or {}).get("market_code") or "").strip().lower()
    if not market_code:
        market_code = _BET_MARKET_CODES_BY_LABEL.get(str(body.market or "").strip().lower(), "")
    if not market_code and str(body.market or "").startswith("player_"):
        market_code = str(body.market)
    player = str(body.player or (pick or {}).get("player") or "").strip()
    side = str(body.side or (pick or {}).get("side") or "").strip().lower() or None
    line = body.line if body.line is not None else (pick or {}).get("line")
    bookmaker = str(body.bookmaker or "").strip()
    parts = match_key.split("_")
    teams = {parts[0], parts[2]} if len(parts) >= 4 and parts[1].lower() == "vs" else set()
    snap_kind, market_data, snap_created = _latest_bet_market_snapshot()
    events_map = market_data.get("events") or {}
    event = events_map.get(match_key) if isinstance(events_map, dict) else None
    row = _find_matching_bet_prop(
        market_data, match_key=match_key, market_code=market_code,
        side=side, line=line, player=player, bookmaker=bookmaker,
    )
    provider_fields = _extract_bet_provider_fields(row, event if isinstance(event, dict) else None)
    identity_status = "unverified"
    identity_reason: Optional[str] = None
    identity_source: Optional[str] = None
    player_id = None
    player_team = None
    if row:
        row_status = str(row.get("identity_status") or "").lower()
        if row_status == "contradictory" or row.get("identity_eligible") is False:
            identity_status = "contradictory"
            identity_reason = row.get("identity_reason") or "market_identity_contradictory"
            identity_source = f"{snap_kind}_snapshot"
        elif row_status == "verified" or row.get("identity_eligible") is True or row.get("identity_player_id"):
            identity_status = "verified"
            identity_player = row.get("identity_player_id") or row.get("player_id")
            identity_source = f"{snap_kind}_snapshot"
            player_id = str(identity_player) if identity_player is not None else None
            player_team = row.get("identity_player_team") or row.get("team")
            identity_reason = row.get("identity_reason")
    if identity_status != "verified" and player and market_code.startswith("player_"):
        try:
            stats_snap = db.get_latest_snapshot("player_stats")
            stats_data = (stats_snap or {}).get("data") or {}
            entry = None
            if stats_data:
                _key, entry = resolve_player_entry(stats_data, player)
            if entry:
                team = team_to_abbr(entry.get("team") or "") or str(entry.get("team") or "").upper()
                if not teams or team in teams:
                    if identity_status != "contradictory":
                        identity_status = "verified"
                        identity_source = "player_stats_snapshot"
                        identity_reason = None
                    player_id = player_id or (str(entry.get("player_id")) if entry.get("player_id") is not None else None)
                    player_team = player_team or team
                else:
                    identity_status = "contradictory"
                    identity_reason = "player_team_mismatch"
                    identity_source = "player_stats_snapshot"
        except Exception:
            pass
    if pick and identity_status != "verified":
        same_match = (not match_key or str(pick.get("match_key") or "") == match_key)
        same_player = (not player or normalize_name(canonical_player(pick.get("player") or "")) == normalize_name(canonical_player(player)))
        if same_match and same_player and pick.get("prediction_id") and not identity_reason:
            identity_status = "verified"
            identity_source = "frozen_prediction_link"
            player_id = player_id or (str(pick.get("player_id")) if pick.get("player_id") is not None else None)
            player_team = player_team or pick.get("team")
    if market_code == "total":
        if len(teams) == 2 and side in ("over", "under"):
            identity_status = "verified"
            identity_source = identity_source or "match_key_teams"
            identity_reason = None
    elif market_code in LIVE_SUPPORTED_GAME_MARKETS:
        selection_team = team_to_abbr(body.selection or "") or str(body.selection or "").upper()
        if selection_team in teams:
            identity_status = "verified"
            identity_source = identity_source or "match_key_teams"
            identity_reason = None
    event_start = (
        (row or {}).get("start_time")
        or ((event or {}).get("start_time") if isinstance(event, dict) else None)
        or (pick or {}).get("start_time")
    )
    identity_payload = {
        "policy": "bet_registration_identity_v1",
        "match_key": match_key,
        "teams": sorted(teams),
        "player": player or None,
        "player_key": normalize_name(canonical_player(player)) if player else None,
        "player_id": player_id,
        "player_team": player_team,
        "status": identity_status,
        "reason": identity_reason,
        "source": identity_source,
        "snapshot_kind": snap_kind,
        "snapshot_created_at": snap_created,
        "event_start_time": event_start,
        "bookmaker": bookmaker,
        "provider_fields": provider_fields,
        "prediction_id": body.prediction_id,
        "rule": "identidad jugador/equipo/partido verificada contra snapshot; nunca fuzzy",
    }
    period = (row or {}).get("period") if row else None
    rules_signature = (row or {}).get("rules_signature") if row else None
    resolution_key = (row or {}).get("resolution_key") if row else None
    rules_payload = {
        "policy": "bet_rules_frozen_v1",
        "market_code": market_code,
        "market": body.market,
        "side": side,
        "line": line,
        "period": period or "full_game_including_overtime",
        "overtime_included": True if (row or {}).get("overtime_included") is not False else False,
        "rules_signature": rules_signature or "declared_full_game_including_overtime",
        "resolution_key": resolution_key,
        "source_format": (row or {}).get("source_format") if row else "manual_declared",
        "provider_market_label": (row or {}).get("provider_market_label") if row else None,
        "bookmaker": bookmaker,
        "event_start_time": event_start,
        "declared_by_registration": row is None,
    }
    reasons: List[str] = []
    if not match_key or len(parts) < 4 or parts[1].lower() != "vs" or not teams:
        reasons.append("missing_or_invalid_match_key")
    supported_market = market_code in LIVE_SUPPORTED_PLAYER_MARKETS or market_code in LIVE_SUPPORTED_GAME_MARKETS
    if not supported_market:
        reasons.append("unsupported_market_for_local_tracking")
    if market_code in LIVE_SUPPORTED_PLAYER_MARKETS:
        if not player:
            reasons.append("missing_player")
        if side not in ("over", "under") or line is None:
            reasons.append("invalid_side_or_line")
        if identity_status != "verified":
            reasons.append(identity_reason or "identity_unverified")
    elif market_code in LIVE_SUPPORTED_GAME_MARKETS:
        if market_code in ("spread", "total") and line is None:
            reasons.append("missing_line")
        if market_code == "total" and side not in ("over", "under"):
            reasons.append("invalid_side")
        if identity_status != "verified":
            reasons.append(identity_reason or "identity_unverified")
    if period and str(period) != "full_game_including_overtime":
        reasons.append("unsupported_period_for_local_closing")
    if rules_signature and "full_game_including_overtime" not in str(rules_signature):
        reasons.append("unsupported_rules_for_local_closing")
    compat = "compatible" if not reasons else ("incompatible" if identity_status == "contradictory" else "review")
    return {
        "bet_identity": identity_payload,
        "bet_rules": rules_payload,
        "compatibility_status": compat,
        "compatibility_reason": reasons[0] if reasons else None,
        "compatibility_reasons": reasons,
        "resolved": {
            "match_key": match_key,
            "market_code": market_code,
            "player": player,
            "side": side,
            "line": line,
            "bookmaker": bookmaker,
            "event_start_time": event_start,
        },
    }


def _bets_with_tracking_metadata(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    match_keys = sorted({
        str(row.get("match_key"))
        for row in rows
        if row.get("match_key") and str(row.get("status") or "").upper() in ("WON", "LOST", "VOID")
    })
    result_states: Dict[str, Dict[str, Any]] = {}
    if match_keys:
        try:
            result_states = live_result_states(db, match_keys)
        except Exception:
            result_states = {}
    out = []
    for row in rows:
        item = dict(row)
        for key in ("bet_identity_json", "bet_rules_json", "execution_context"):
            if isinstance(item.get(key), str):
                try:
                    item[key.replace("_json", "")] = json.loads(item.pop(key))
                except (TypeError, ValueError):
                    pass
        state = result_states.get(str(item.get("match_key") or "")) or {}
        item["evidence_review"] = bool(state.get("state") == "review")
        item["evidence_review_reason"] = state.get("reason") if state.get("state") == "review" else None
        out.append(item)
    return out


@app.get("/api/bets")
def api_list_bets(status: Optional[str] = None, limit: int = 20, _: None = Depends(verify_token)):
    return {"bets": _bets_with_tracking_metadata(db.list_bets(status=status, limit=min(max(limit, 1), 200)))}


@app.get("/api/bets/live")
def api_bets_live(force: bool = False, _: None = Depends(verify_token)):
    return build_live_bets_payload(db, force=bool(force))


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
        enrichment = _build_bet_registration_enrichment(body, pick=pick)
        resolved = enrichment.get("resolved") or {}
        bet_id = db.add_bet(
            match_name=body.match_name,
            bookmaker=body.bookmaker,
            market=body.market,
            selection=body.selection,
            odds=body.odds,
            stake_cop=body.stake_cop,
            tier=body.tier,
            match_key=resolved.get("match_key") or body.match_key,
            market_code=resolved.get("market_code") or body.market_code,
            player=resolved.get("player") or body.player,
            side=resolved.get("side") if resolved.get("side") is not None else body.side,
            line=resolved.get("line") if resolved.get("line") is not None else body.line,
            operation_id=body.operation_id,
            prediction_id=body.prediction_id,
            enforce_limits=not body.risk_override,
            tracking_scope=config.LIVE_TRACKING_SCOPE,
            compatibility_status=enrichment["compatibility_status"],
            compatibility_reason=enrichment["compatibility_reason"],
            bet_identity=enrichment["bet_identity"],
            bet_rules=enrichment["bet_rules"],
            execution_context={
                "manual_override":body.risk_override,"user_notes":body.user_notes,
                "auto_settle":body.auto_settle,
                "recorded_at":_now_iso(),
                "model_odds":pick.get("odds") if pick else None,
                "model_stake_cop":(pick.get("payout") or {}).get("stake_cop") if pick else None,
                "compatibility_reasons":enrichment.get("compatibility_reasons") or [],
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
    bet = db.get_bet(bet_id) or {}
    return {
        "ok": True, "bet_id": bet_id, "bankroll": db.get_bankroll(),
        "tracking_scope": bet.get("tracking_scope"),
        "compatibility_status": bet.get("compatibility_status"),
        "compatibility_reason": bet.get("compatibility_reason"),
        "auto_settle": bool(bet.get("auto_settle")),
        "notice": "Registro local guardado con cuota y línea congeladas. El seguimiento live es provisional y no envía apuestas.",
    }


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


def _diagnostics_error_response(exc: Exception) -> JSONResponse:
    logger.exception("Diagnostico no disponible: %s", exc)
    return JSONResponse(
        status_code=503,
        content={
            "ok": False,
            "error": "diagnostics_unavailable",
            "detail": str(exc) or type(exc).__name__,
        },
    )


@app.get("/api/analytics/calibration-audit")
def api_calibration_audit(_: None = Depends(verify_token)):
    """Diagnostico offline de Brier/LogLoss/ECE, intervalos y rechazos."""
    try:
        return db.get_calibration_audit()
    except Exception as exc:
        return _diagnostics_error_response(exc)


@app.get("/api/analytics/data-quality")
def api_data_quality_audit():
    """Estado por fuente para auditoria y futuros badges de UX."""
    try:
        return db.get_data_quality_report()
    except Exception as exc:
        return _diagnostics_error_response(exc)


@app.get("/api/analytics/diagnostics")
def api_diagnostics(_: None = Depends(verify_token)):
    try:
        return db.get_diagnostic_report()
    except Exception as exc:
        return _diagnostics_error_response(exc)


@app.get("/api/analytics/prospective-readiness")
def api_prospective_readiness(_: None = Depends(verify_token)):
    """Informe read-only de preparación prospectiva y comparación M0/M1/M2."""
    try:
        from tools.prospective_report import build_prospective_readiness_report
        return build_prospective_readiness_report(getattr(db, "db_path", config.DB_PATH))
    except Exception as exc:
        return _diagnostics_error_response(exc)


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
