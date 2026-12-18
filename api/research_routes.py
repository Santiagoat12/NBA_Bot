"""Coverage, explicit Odds verification and background model research endpoints."""
from datetime import datetime,timezone
from pathlib import Path
import threading
import time

from fastapi import BackgroundTasks, Depends, HTTPException, Query, Request
from pydantic import BaseModel,Field

import config
from collectors.odds_reference import OddsReferenceClient
from collectors.team_history import fetch_team_history
from models.quote_board import build_quote_board,coverage_report
from models.model_lab import train_registry
from models.team_models import train_team_models,game_projections
from tools.market_selection import (
    POLICY_VERSION as MARKET_SELECTION_POLICY_VERSION,
    artifact_summary_for_api,
    create_consistent_copy,
    evaluate_market_selection,
    load_latest_artifact,
    selection_policy as market_selection_policy,
    served_model_catalog,
)
from utils.model_identity import model_fingerprint


class ReferenceRefresh(BaseModel):
    event_id: str | None = Field(default=None,max_length=64)


class ModelTraining(BaseModel):
    max_players: int = Field(default=150,ge=30,le=250)


def register_research_routes(app,get_db,verify_token,refresh_lock,refresh):
    job_lock=threading.Lock()
    state=dict(running=False,stage="idle",message="Sin entrenamiento en curso",error=None,finished_at=None)
    selection_lock=threading.Lock()
    selection_state=dict(
        running=False, stage="idle",
        message="Sin evaluación automática reciente; pulsa Ejecutar evaluación para comparar mercados sobre datos congelados.",
        error=None, finished_at=None, run_id=None,
    )
    board_cache=dict(key=None,rows=None)
    board_lock=threading.Lock()

    def _selection_dir(db_obj):
        db_path = getattr(db_obj, "db_path", None) or config.DB_PATH
        return (Path(str(db_path)).resolve().parent / "market_evaluations")

    def _run_market_selection_job(db_path):
        # selection_lock is acquired by start_market_selection before queuing and
        # released here in finally; do not re-acquire it in this worker.
        try:
            out_dir = Path(str(db_path)).resolve().parent / "market_evaluations"
            selection_state.update(
                stage="creating_consistent_copy",
                message="Creando copia consistente con la API de backup de SQLite…",
                error=None, run_id=None,
            )
            copy_path, copy_meta, _meta_path = create_consistent_copy(db_path, out_dir)
            selection_state.update(
                stage="evaluating",
                message="Comparando mercados sobre la copia consistente y resultados R8 verificados (alcance exploratorio; holdout no evaluado)…",
                error=None, run_id=None,
            )
            artifact = evaluate_market_selection(
                copy_path,
                output_dir=out_dir,
                persist=True,
                copy_metadata=copy_meta,
            )
            selection_state.update(
                stage="done",
                message="Evaluación exploratoria terminada; revisa la decisión por mercado y sus detalles.",
                run_id=artifact.get("run_id"),
                error=None,
            )
        except Exception as exc:
            # Never surface paths or credentials; only the exception type.
            selection_state.update(
                stage="error",
                message="No se pudo completar la evaluación; se mantiene el estado anterior del modelo.",
                error=type(exc).__name__,
            )
        finally:
            selection_state.update(running=False, finished_at=datetime.now(timezone.utc).isoformat())
            selection_lock.release()

    def snapshot(kind):
        return get_db().get_latest_snapshot(kind)

    def reference():
        return (snapshot("odds_reference") or {}).get("data") or {}

    def board():
        local=snapshot("colombia_raw")
        if not local:raise HTTPException(404,"Sin snapshot de cuotas locales")
        ref=snapshot("odds_reference")
        key=(local["created_at"],(ref or {}).get("created_at"),int(time.time()//15))
        with board_lock:
            if key!=board_cache["key"]:
                board_cache.update(key=key,rows=build_quote_board(local["data"],(ref or {}).get("data")))
            return local,board_cache["rows"]

    @app.get("/api/nba/books")
    def books(request:Request):
        local=snapshot("colombia_raw")
        data=coverage_report((local or {}).get("data") or {})
        maximum=max((b["events"] for b in data["books"]),default=0)
        for b in data["books"]:
            if b["status"]=="available" and b["events"]<maximum:
                b["status"]="partial"
            b["note"] += " · " + str(b["events"]) + "/" + str(maximum) + " partidos con cuotas comparables"
        data["odds_api"]=dict(configured=bool(config.ODDS_API_KEY),automatic_paid_calls=False)
        try:
            verify_token(request)
            data["odds_api"]=OddsReferenceClient(get_db()).usage()
        except HTTPException:pass
        return data

    @app.get("/api/nba/quote-board")
    def quotes(q:str="",market:str="",match_key:str="",side:str="",
               limit:int=Query(default=80,ge=1,le=200),offset:int=Query(default=0,ge=0)):
        local,rows=board()
        items=rows
        if market:items=[r for r in items if r["market"]==market or (market=="props" and r["player"]) or (market=="games" and not r["player"])]
        if match_key:items=[r for r in items if r["match_key"]==match_key]
        if side:items=[r for r in items if r["side"]==side]
        if q:
            term=q.casefold()
            items=[r for r in items if term in str(r.get("player") or "").casefold() or term in r["match_name"].casefold() or term in str(r["selection"]).casefold()]
        return dict(updated_at=local["created_at"],total=len(items),offset=offset,limit=limit,
            rows=items[offset:offset+limit],reference_events=reference().get("events",[]),
            reference_updated_at=reference().get("updated_at"),markets=sorted({r["market"] for r in rows}))

    @app.get("/api/nba/contrast")
    def contrast(_:None=Depends(verify_token)):
        # GET serves cached data only and never consumes credits.
        _,rows=board()
        ref=reference()
        results=[dict(match_name=r["match_name"],market=r["market"],selection=str(r.get("player") or r["selection"])+" "+str(r["line"] or ""),
            co_book=r["best_book"],co_odds=r["best_odds"],ref_source=r["reference_source"],
            ref_odds=r["reference_fair_odds"],diff_pct=r["reference_price_gap_pct"],
            ev_vs_sharp_pct=r["reference_edge_pct"],side=r["side"]) for r in rows if r.get("reference_fair_odds")]
        results.sort(key=lambda r:-(r["diff_pct"] or 0))
        return dict(ok=bool(ref),cached=True,credits_remaining=OddsReferenceClient(get_db()).usage()["remaining"],
            comparisons=results[:100],count=len(results),
            note="Contratos idénticos; referencias internacionales sin margen. GET no consume créditos.")

    @app.post("/api/nba/contrast/refresh")
    def refresh_reference(body:ReferenceRefresh,_:None=Depends(verify_token)):
        result=OddsReferenceClient(get_db()).refresh(body.event_id)
        if not result["ok"]:
            raise HTTPException(409,detail=result.get("error","No se pudo verificar la referencia"))
        return result

    @app.get("/api/analytics/model-lab")
    def lab():
        reg=(snapshot("model_registry") or {}).get("data")
        teams=(snapshot("team_models") or {}).get("data")
        return dict(
            job=state.copy(),props=reg,
            teams={k:v for k,v in (teams or {}).items() if k!="state"},
            current=bool(reg and reg.get("fingerprint")==model_fingerprint()),
            deprecated_approximation=True,
            approximation_note=(
                "Torneo retrospectivo antiguo sobre snapshots simplificados y líneas sintéticas .5; "
                "no evalúa la probabilidad final emitida ni mezcla de mercado. La evaluación vigente "
                "está en /api/analytics/market-selection."
            ),
        )

    @app.get("/api/analytics/market-selection")
    def market_selection_latest():
        db_obj = get_db()
        out_dir = _selection_dir(db_obj)
        artifact = load_latest_artifact(out_dir)
        summary = artifact_summary_for_api(artifact)
        current_fp = model_fingerprint()
        matches = bool(
            artifact and str((artifact.get("identity") or {}).get("served_model_fingerprint") or "") == current_fp
        )
        return {
            "job": selection_state.copy(),
            "policy_version": MARKET_SELECTION_POLICY_VERSION,
            "policy": market_selection_policy(),
            "served_models": served_model_catalog(),
            "summary": summary,
            "artifact_available": artifact is not None,
            "artifact_run_id": artifact.get("run_id") if artifact else None,
            "artifact_matches_current_model": matches if artifact is not None else None,
            "current_model_fingerprint": current_fp,
        }

    @app.post("/api/analytics/market-selection/run", status_code=202)
    def start_market_selection(background_tasks: BackgroundTasks, _: None = Depends(verify_token)):
        if refresh_lock.locked():
            raise HTTPException(409, "Hay un refresco de cuotas en curso; espera a que termine para evaluar de forma consistente.")
        if not selection_lock.acquire(blocking=False):
            raise HTTPException(409, "Ya hay una evaluación de selección por mercado en curso.")
        try:
            db_obj = get_db()
            db_path = str(getattr(db_obj, "db_path", None) or config.DB_PATH)
            selection_state.update(
                running=True, stage="queued", message="Evaluación de selección en cola…",
                error=None, run_id=None, finished_at=None,
            )
            background_tasks.add_task(_run_market_selection_job, db_path)
            return {"accepted": True, "job": selection_state.copy()}
        except Exception:
            selection_lock.release()
            selection_state.update(running=False, stage="error", message="No se pudo encolar la evaluación.")
            raise

    def train(max_players):
        try:
            with refresh_lock:
                db=get_db()
                state.update(stage="props",message="Comparando familias por mercado y jornadas separadas",error=None)
                stats=db.get_latest_snapshot("player_stats")
                if not stats:raise ValueError("Primero descarga estadísticas NBA")
                props=train_registry(stats["data"],max_players)
                state.update(stage="teams",message="Evaluando Elo, ridge y distribuciones de margen")
                history=db.get_latest_snapshot("team_history")
                if not history or (datetime.now(timezone.utc)-datetime.fromisoformat(history["created_at"])).total_seconds()>6*3600:
                    games=fetch_team_history()
                    if games:db.save_snapshot("team_history",games)
                else:games=history["data"]
                teams=train_team_models(games) if games else {}
                db.save_snapshot("model_registry",props)
                if teams:db.save_snapshot("team_models",teams)
            state.update(stage="refresh",message="Actualizando señales con la configuración evaluada")
            # Another refresh may already hold the lock: never mark "done" without
            # a successful analysis pass. Wait for the lock and retry with a bound.
            result=refresh(False)
            attempts=0
            deadline=time.monotonic()+30.0
            while isinstance(result,dict) and result.get("busy") and attempts<40 and time.monotonic()<deadline:
                attempts+=1
                time.sleep(0.25 if refresh_lock.locked() else 0.05)
                result=refresh(False)
            if isinstance(result,dict) and result.get("busy"):
                state.update(stage="refresh_busy",message="Refresco en curso; el modelo se guardó y se reintentará en el próximo ciclo")
            else:
                state.update(stage="done",message="Comparación terminada; consulta evidencia y muestras por mercado")
        except Exception as exc:
            # Avoid propagating URLs or credentials from transport exceptions.
            state.update(stage="error",error=type(exc).__name__,message="No se pudo completar la comparación; se mantiene el modelo anterior")
        finally:
            state.update(running=False,finished_at=datetime.now(timezone.utc).isoformat())
            job_lock.release()

    @app.post("/api/analytics/model-lab/train",status_code=202)
    def start_train(body:ModelTraining,background_tasks:BackgroundTasks,_:None=Depends(verify_token)):
        if get_db().trial_status().get('started_at'):
            raise HTTPException(409,"Modelo congelado para la prueba. No se reajusta con los resultados observados.")
        if refresh_lock.locked() or not job_lock.acquire(blocking=False):
            raise HTTPException(409,"Hay una actualización o comparación en curso")
        state.update(running=True,stage="queued",message="Comparación en cola",error=None)
        background_tasks.add_task(train,body.max_players)
        return dict(accepted=True,job=state.copy())

    @app.get("/api/nba/game-projections")
    def projections():
        local=snapshot("colombia_raw");model=snapshot("team_models")
        data=game_projections((local or {}).get("data") or {},(model or {}).get("data"))
        from api.server import _event_is_upcoming
        raw_events=((local or {}).get("data") or {}).get("events",{})
        data=[g for g in data if _event_is_upcoming(raw_events.get(g["match_key"]))]
        return dict(games=data,paper_only=True,updated_at=(local or {}).get("created_at"),
                    trained_at=(model or {}).get("created_at"),
                    warning="Proyecciones de estudio; no se ejecutan apuestas de partido.")

    @app.get("/api/nba/slate-audit")
    def slate_audit(player: str="", match_key: str="", limit: int=100, offset: int=0):
        from utils.model_identity import current_model_fingerprint
        saved=snapshot("picks") or {};data=saved.get("data") or {}
        compatible=data.get("summary",{}).get("model_fingerprint")==current_model_fingerprint(get_db())
        from api.server import _event_is_upcoming as _upcoming
        game_map={g["match_key"]:g for g in data.get("slate_coverage",[]) if g.get("match_key")}
        candidates=[r for r in data.get("candidate_audit",[]) if _upcoming(game_map.get(r.get("match_key")))] if compatible else []
        if player:
            from utils.teams import normalize_name
            from utils.player_aliases import canonical_player
            query=normalize_name(canonical_player(player))
            if query=="sga":query="shai gilgeous alexander"
            candidates=[r for r in candidates if query in normalize_name(r.get("player",""))]
        if match_key:candidates=[r for r in candidates if r.get("match_key")==match_key]
        candidates=sorted(candidates,key=lambda r:(r.get("match_key",""),r.get("player",""),r.get("market",""),r.get("line") or 0,r.get("side","")))
        size=max(1,min(limit,200));start=max(0,offset)
        return dict(updated_at=saved.get("created_at"),compatible=compatible,
            games=[g for g in data.get("slate_coverage",[]) if _upcoming(g)] if compatible else [],total=len(candidates),candidates=candidates[start:start+size],
            note="Todos los partidos se revisan. Un candidato observado no equivale a un pick con valor.")

    @app.get("/api/nba/opportunities")
    def opportunities():
        from api.server import _event_is_upcoming
        from utils.model_identity import current_model_fingerprint
        from models.opportunities import opportunity_board
        saved=snapshot("picks") or {};analysis=saved.get("data") or {}
        compatible=analysis.get("summary",{}).get("model_fingerprint")==current_model_fingerprint(get_db())
        coverage=[g for g in analysis.get("slate_coverage",[]) if _event_is_upcoming(g)] if compatible else []
        local=(snapshot("colombia_raw") or {}).get("data") or {}
        teams=game_projections(local,(snapshot("team_models") or {}).get("data"))
        games=opportunity_board(coverage,analysis.get("candidate_audit",[]) if compatible else [],teams)
        from models.quote_board import contract_key
        from utils.teams import normalize_name
        from utils.player_aliases import canonical_player
        try:
            _,quotes=board()
            confirmations={r["contract_key"]:r for r in quotes if r.get("reference_prob_pct") is not None}
        except HTTPException:confirmations={}
        for game in games:
            game["international_contracts"]=sum(r["match_key"]==game["match_key"] for r in confirmations.values())
            for candidate in game["observations"]:
                ident=contract_key(candidate["match_key"],candidate["market"],normalize_name(canonical_player(candidate["player"])),candidate["line"],candidate["side"])
                match=confirmations.get(ident)
                candidate["international_reference"]={k:match[k] for k in ("reference_prob_pct","reference_source","reference_books","reference_scope")} if match else None

        return dict(updated_at=saved.get("created_at"),games=games,compatible=compatible,
            candidates=sum(g["candidate_count"] for g in games),source_health={
                "NBA_schedule":((snapshot("nba_schedule") or {}).get("data") or {}).get("fetched_at"),
                "NBA_injury_report":((snapshot("injuries") or {}).get("data") or {}).get("official_report_at"),
                "local_books":local.get("captured_at"),"Odds_API":reference().get("updated_at")})
