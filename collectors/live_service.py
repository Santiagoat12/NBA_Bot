"""Local live tracking of newly registered compatible bets (provisional only).

- One ESPN scoreboard+summary query per match/event, shared by all bets on it.
- Only active matched bets in the explicit new tracking scope are polled.
- Pre-game bets outside LIVE_PREGAME_WINDOW_MINUTES and final games waiting for
  R8 are not polled every cycle; provider cache and exponential backoff reduce
  calls further.
- Provisional snapshots never settle bets and never become final R8 evidence.
"""
from __future__ import annotations

import json
import threading
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import config
from collectors.live_scores import (
    LIVE_PROVIDER,
    LIVE_PROVIDER_LABEL,
    fetch_espn_scoreboard,
    fetch_espn_summary,
    find_espn_event,
    normalize_live_summary,
)
from utils.player_aliases import canonical_player
from utils.teams import normalize_name, team_to_abbr

_LIVE_LOCK = threading.Lock()

SUPPORTED_PLAYER_MARKETS = {
    "player_points", "player_rebounds", "player_assists", "player_threes",
    "player_pra", "player_pr", "player_pa", "player_ra",
}
SUPPORTED_GAME_MARKETS = {"moneyline", "spread", "total"}
MARKET_LABELS = {
    "player_points": "Puntos",
    "player_rebounds": "Rebotes",
    "player_assists": "Asistencias",
    "player_threes": "Triples",
    "player_pra": "Puntos+Rebotes+Asistencias",
    "player_pr": "Puntos+Rebotes",
    "player_pa": "Puntos+Asistencias",
    "player_ra": "Rebotes+Asistencias",
    "moneyline": "Ganador",
    "spread": "Hándicap",
    "total": "Total",
}


def _utc(value: Any = None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return datetime.now(timezone.utc)
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _parse_dt(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _json_obj(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        value = json.loads(str(raw))
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _num(value: Any) -> Optional[float]:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if num == num and abs(num) != float("inf") else None


def _bet_start_time(bet: Dict[str, Any], snapshot: Optional[Dict[str, Any]]) -> Optional[datetime]:
    identity = _json_obj(bet.get("bet_identity_json"))
    rules = _json_obj(bet.get("bet_rules_json"))
    for raw in (
        identity.get("event_start_time"),
        rules.get("event_start_time"),
        ((snapshot or {}).get("payload") or {}).get("start_time") if snapshot else None,
    ):
        parsed = _parse_dt(raw)
        if parsed is not None:
            return parsed
    return None


def _result_states(db, match_keys: List[str]) -> Dict[str, Dict[str, Any]]:
    if not match_keys:
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    try:
        conn = db._connect()
        try:
            marks = ",".join("?" for _ in match_keys)
            for row in conn.execute(
                f"SELECT match_key, state, confirmed, reason, checked_at FROM result_games WHERE match_key IN ({marks})",
                match_keys,
            ).fetchall():
                out[str(row["match_key"])] = dict(row)
        finally:
            conn.close()
    except Exception:
        return {}
    return out


def _age_seconds(iso_value: Any, now_dt: datetime) -> Optional[int]:
    parsed = _parse_dt(iso_value)
    if parsed is None:
        return None
    return max(0, int((now_dt - parsed).total_seconds()))


def _fetch_should_skip(
    mk: str,
    latest: Optional[Dict[str, Any]],
    state: Optional[Dict[str, Any]],
    start_dt: Optional[datetime],
    now_dt: datetime,
    *,
    force: bool,
) -> Optional[str]:
    if force:
        return None
    next_attempt = _parse_dt((state or {}).get("next_attempt_at"))
    if next_attempt is not None and now_dt < next_attempt:
        return "backoff"
    if latest is not None:
        latest_captured = _parse_dt(latest.get("captured_at"))
        age = (now_dt - latest_captured).total_seconds() if latest_captured else None
        if latest.get("phase") == "final_pending_r8":
            # Do not hammer ESPN once provisional final exists; R8 settlement owns confirmation.
            if age is not None and age < config.LIVE_FINAL_REFRESH_SECONDS:
                return "final_pending_r8"
        if age is not None and age < config.LIVE_CACHE_SECONDS:
            return "cache_fresh"
    # No need to query provider long before tip-off.
    if start_dt is not None and now_dt < start_dt - timedelta(minutes=config.LIVE_PREGAME_WINDOW_MINUTES):
        return "pregame_window"
    return None


def refresh_live_tracking(
    db,
    *,
    match_keys: Optional[List[str]] = None,
    now: Optional[datetime] = None,
    force: bool = False,
) -> Dict[str, Any]:
    now_dt = _utc(now)
    if not config.LIVE_TRACKING_ENABLED:
        return {"enabled": False, "checked": 0, "fetched": 0, "skipped": 0, "errors": 0, "busy": False}
    active = db.active_tracked_bets(match_keys)
    keys = sorted({str(b.get("match_key") or "") for b in active if b.get("match_key")})
    if not keys:
        return {"enabled": True, "checked": 0, "fetched": 0, "skipped": 0, "errors": 0, "busy": False, "matches": []}
    if not _LIVE_LOCK.acquire(blocking=False):
        return {"enabled": True, "checked": 0, "fetched": 0, "skipped": len(keys), "errors": 0, "busy": True, "matches": []}
    report = {"enabled": True, "checked": 0, "fetched": 0, "skipped": 0, "errors": 0, "busy": False, "matches": []}
    try:
        by_key: Dict[str, List[Dict[str, Any]]] = {}
        for bet in active:
            by_key.setdefault(str(bet.get("match_key")), []).append(bet)
        for mk in keys:
            bets = by_key.get(mk) or []
            latest = db.latest_live_snapshot(mk)
            state = db.get_live_fetch_state(mk)
            start_dt = None
            for bet in bets:
                start_dt = _bet_start_time(bet, latest)
                if start_dt is not None:
                    break
            skip_reason = _fetch_should_skip(mk, latest, state, start_dt, now_dt, force=force)
            if skip_reason:
                report["skipped"] += 1
                report["matches"].append({"match_key": mk, "skipped": skip_reason})
                continue
            report["checked"] += 1
            try:
                date_et = str(mk).rsplit("_", 1)[-1]
                date.fromisoformat(date_et)
                scoreboard = fetch_espn_scoreboard(date_et, db, now=now_dt, force=force)
                found = find_espn_event(scoreboard.get("payload"), mk)
                if not found or not found.get("event_id"):
                    raise LookupError("match_not_found_in_scoreboard")
                event_id = str(found["event_id"])
                summary = fetch_espn_summary(event_id, db, now=now_dt, force=force)
                normalized = normalize_live_summary(
                    mk, event_id, summary.get("payload"),
                    scoreboard_event=found.get("event"),
                    captured_at=scoreboard.get("captured_at") or now_dt,
                    observed_at=now_dt,
                )
                snap = db.save_live_provisional_snapshot(
                    mk,
                    provider=LIVE_PROVIDER,
                    event_id=event_id,
                    phase=normalized["phase"],
                    state=normalized["state"],
                    payload=normalized["payload"],
                    captured_at=scoreboard.get("captured_at") or now_dt,
                    observed_at=now_dt,
                    identity=normalized["identity"],
                    final_pending=normalized["final_pending"],
                )
                db.update_live_fetch_state(
                    mk, provider=LIVE_PROVIDER, success=True, now=now_dt,
                    backoff_base_seconds=config.LIVE_POLL_SECONDS,
                    backoff_max_seconds=config.LIVE_BACKOFF_MAX_SECONDS,
                )
                report["fetched"] += 1
                report["matches"].append({"match_key": mk, "fetched": True, "phase": snap.get("phase")})
            except Exception as exc:
                report["errors"] += 1
                if isinstance(exc, LookupError) and str(exc) == "match_not_found_in_scoreboard":
                    safe_error = "Partido no encontrado en el scoreboard ESPN provisional"
                elif isinstance(exc, ValueError) and str(exc).startswith(("Jugador ambiguo", "Evento ESPN", "Fecha o equipos", "Estado live")):
                    safe_error = str(exc)
                else:
                    safe_error = "Proveedor ESPN live no disponible o respuesta incompleta (" + type(exc).__name__ + ")"
                db.update_live_fetch_state(
                    mk, provider=LIVE_PROVIDER, success=False, error=safe_error, now=now_dt,
                    backoff_base_seconds=config.LIVE_BACKOFF_BASE_SECONDS,
                    backoff_max_seconds=config.LIVE_BACKOFF_MAX_SECONDS,
                )
                report["matches"].append({"match_key": mk, "error": safe_error})
    finally:
        _LIVE_LOCK.release()
    return report


def _empty_live_presentation(bet: Dict[str, Any], now_dt: datetime, start_dt: Optional[datetime]) -> Dict[str, Any]:
    return {
        "provider": None,
        "captured_at": None,
        "age_seconds": None,
        "stale": False,
        "error": None,
        "backoff_until": None,
        "consecutive_failures": 0,
        "conflict": False,
        "conflict_reason": None,
        "issues": [],
        "data_issue": None,
        "phase": "scheduled" if start_dt and start_dt > now_dt else "unknown",
        "state": None,
        "period": None,
        "clock": None,
        "status_detail": None,
        "score": None,
        "score_display": None,
        "current_value": None,
        "line": None,
        "difference_to_line": None,
        "gap_to_line": None,
        "position": None,
        "provisional_label": None,
        "stat_label": None,
        "last_update": None,
        "provisional": True,
        "r8_confirmed": False,
        "polling_note": None,
    }


def present_bet_live(
    bet: Dict[str, Any],
    snapshot: Optional[Dict[str, Any]],
    fetch_state: Optional[Dict[str, Any]],
    result_row: Optional[Dict[str, Any]],
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    now_dt = _utc(now)
    start_dt = _bet_start_time(bet, snapshot)
    payload = (snapshot or {}).get("payload") or {}
    captured_at = (snapshot or {}).get("captured_at")
    age = _age_seconds(captured_at, now_dt)
    market_code = str(bet.get("market_code") or bet.get("market") or "")
    side = str(bet.get("side") or "").lower() or None
    line = _num(bet.get("registered_line") if bet.get("registered_line") is not None else bet.get("line"))
    odds = _num(bet.get("registered_odds") if bet.get("registered_odds") is not None else bet.get("odds"))
    stake = _num(bet.get("registered_stake_cop") if bet.get("registered_stake_cop") is not None else bet.get("stake_cop"))
    player = str(bet.get("player") or "").strip()
    raw_status = str(bet.get("status") or "").upper()
    identity = _json_obj(bet.get("bet_identity_json"))
    rules = _json_obj(bet.get("bet_rules_json"))
    live = _empty_live_presentation(bet, now_dt, start_dt)
    live["line"] = line
    live["stat_label"] = MARKET_LABELS.get(market_code, market_code or None)
    issues: List[Dict[str, str]] = []
    error_text = (fetch_state or {}).get("last_error")
    if error_text:
        live["error"] = error_text
        live["backoff_until"] = (fetch_state or {}).get("next_attempt_at")
        live["consecutive_failures"] = int((fetch_state or {}).get("consecutive_failures") or 0)
    if payload:
        live["provider"] = payload.get("provider") or (snapshot or {}).get("provider") or LIVE_PROVIDER
        live["captured_at"] = payload.get("captured_at") or captured_at
        live["phase"] = payload.get("phase") or (snapshot or {}).get("phase") or "scheduled"
        live["state"] = payload.get("state")
        live["period"] = payload.get("period")
        live["clock"] = payload.get("clock")
        live["status_detail"] = payload.get("status_detail")
        live["score"] = {
            "home": payload.get("home"), "away": payload.get("away"),
            "home_score": payload.get("home_score"), "away_score": payload.get("away_score"),
        }
        if payload.get("home_score") is not None and payload.get("away_score") is not None:
            live["score_display"] = f"{payload.get('away') or 'Visita'} {payload.get('away_score')} - {payload.get('home_score')} {payload.get('home') or 'Local'}"
        live["conflict"] = bool(payload.get("conflict"))
        live["conflict_reason"] = payload.get("conflict_reason")
        stale_limit = config.LIVE_FINAL_REFRESH_SECONDS if live["phase"] == "final_pending_r8" else config.LIVE_STALE_SECONDS
        live["stale"] = bool(age is not None and age > stale_limit)
        live["last_update"] = {
            "provider": live["provider"], "captured_at": live["captured_at"],
            "age_seconds": age, "stale": live["stale"],
        }
    if (result_row or {}).get("state") == "review":
        live["conflict"] = True
        live["conflict_reason"] = live.get("conflict_reason") or (result_row or {}).get("reason")
    if live["conflict"]:
        issues.append({
            "type": "conflict",
            "message": "Conflicto o evidencia en revisión: " + str(live["conflict_reason"] or "fuentes no coinciden") + ". No se confirma el resultado ni se elige el estado más favorable.",
        })
    if live["error"]:
        issues.append({
            "type": "error",
            "message": "Error al actualizar el proveedor live: " + str(live["error"]) + ". " + ("Se muestra la última actualización disponible; puede estar obsoleta." if payload else "Aún no hay datos live para este partido."),
        })
    if payload and live["stale"]:
        issues.append({
            "type": "stale",
            "message": "Dato live desactualizado: última actualización hace " + str(age) + " s (umbral " + str(config.LIVE_STALE_SECONDS) + " s).",
        })

    # Player stat / provisional line position (never a live probability or projection).
    player_key = normalize_name(canonical_player(player)) if player else ""
    is_player_market = market_code in SUPPORTED_PLAYER_MARKETS
    is_game_market = market_code in SUPPORTED_GAME_MARKETS
    current_value: Optional[float] = None
    if payload and is_player_market and live["phase"] != "scheduled" and live["state"] in ("in", "post"):
        players = payload.get("players") or {}
        entry = players.get(player_key) if isinstance(players, dict) else None
        if not entry:
            issues.append({
                "type": "unknown_player",
                "message": "Jugador no encontrado en el boxscore provisional; no se asume 0 ni se declara ganada/perdida.",
            })
        elif not entry.get("played"):
            issues.append({
                "type": "dnp",
                "message": "DNP/no participó según el boxscore provisional: no se asume VOID; revisar las reglas de la casa.",
            })
        else:
            stats = entry.get("stats") or {}
            if market_code in stats and stats.get(market_code) is not None:
                current_value = float(stats[market_code])
            else:
                issues.append({
                    "type": "missing_stat",
                    "message": "Sin estadística actual para " + str(MARKET_LABELS.get(market_code, market_code)) + " en el boxscore provisional; dato desconocido, no cero.",
                })
    elif payload and is_game_market and live["state"] in ("in", "post"):
        home_score = _num(payload.get("home_score"))
        away_score = _num(payload.get("away_score"))
        if home_score is not None and away_score is not None:
            if market_code == "total":
                current_value = float(home_score + away_score)
            elif market_code in ("spread", "moneyline"):
                selection = team_to_abbr(str(bet.get("selection") or "")) or str(bet.get("selection") or "").upper()
                selection = selection if selection in (payload.get("home"), payload.get("away")) else ""
                if selection:
                    raw_margin = (home_score - away_score) if selection == payload.get("home") else (away_score - home_score)
                    current_value = float(raw_margin)
                    if market_code == "spread" and line is not None:
                        adjusted = round(raw_margin + float(line), 3)
                        live["adjusted_margin"] = adjusted
                        live["difference_to_line"] = adjusted
                        live["gap_to_line"] = abs(adjusted)
                        if adjusted > 0:
                            live["position"] = "above"
                            live["provisional_label"] = f"cubre por {adjusted:.1f} por ahora"
                        elif adjusted < 0:
                            live["position"] = "below"
                            live["provisional_label"] = f"no cubre por {abs(adjusted):.1f} por ahora"
                        else:
                            live["position"] = "equal"
                            live["provisional_label"] = "línea exacta por ahora"
                    elif market_code == "moneyline":
                        live["difference_to_line"] = raw_margin
                        live["gap_to_line"] = abs(raw_margin)
                        if raw_margin > 0:
                            live["position"] = "above"
                            live["provisional_label"] = f"gana por {raw_margin:.0f} por ahora"
                        elif raw_margin < 0:
                            live["position"] = "below"
                            live["provisional_label"] = f"pierde por {abs(raw_margin):.0f} por ahora"
                        else:
                            live["position"] = "equal"
                            live["provisional_label"] = "empate por ahora"
    elif not is_player_market and not is_game_market:
        issues.append({
            "type": "unsupported_market",
            "message": "Mercado no soportado para seguimiento live provisional; permanece en revisión.",
        })
    live["current_value"] = current_value
    if current_value is not None and line is not None and side in ("over", "under"):
        diff = round(current_value - line, 3)
        live["difference_to_line"] = diff
        live["gap_to_line"] = abs(diff)
        if diff > 0:
            live["position"] = "above"
        elif diff < 0:
            live["position"] = "below"
        else:
            live["position"] = "equal"
        if side == "under":
            if diff < 0:
                live["provisional_label"] = "por debajo de la línea por ahora"
            elif diff > 0:
                live["provisional_label"] = "por encima de la línea por ahora"
            else:
                live["provisional_label"] = "igual a la línea por ahora"
        else:
            if diff > 0:
                live["provisional_label"] = "por encima de la línea por ahora"
            elif diff < 0:
                live["provisional_label"] = "por debajo de la línea por ahora"
            else:
                live["provisional_label"] = "igual a la línea por ahora"
    live["issues"] = issues
    live["data_issue"] = issues[0] if issues else None
    live["provisional"] = True
    live["r8_confirmed"] = False
    if not payload and fetch_state is None and start_dt and start_dt > now_dt:
        live["polling_note"] = "El seguimiento live se consulta al acercarse el inicio del partido."

    # Status resolution (ledger-confirmed results only for WON/LOST/VOID).
    ledger_status_key = {"WON": "won", "LOST": "lost", "VOID": "void"}.get(raw_status)
    evidence_review = bool((result_row or {}).get("state") == "review")
    if ledger_status_key:
        if evidence_review:
            status_key, status_label = "review", "En revisión"
            status_detail = "Registro local " + {"WON": "Ganada", "LOST": "Perdida", "VOID": "Nula"}[raw_status] + "; evidencia posterior en revisión. No se reabona automáticamente; requiere flujo auditable."
        else:
            status_key, status_label = ledger_status_key, {"WON": "Ganada", "LOST": "Perdida", "VOID": "Nula"}[raw_status]
            source = str(bet.get("settlement_source") or "")
            status_detail = str(bet.get("settlement_note") or ("Resultado local confirmado" + (" · fuente " + source if source else "")))
    else:
        # Pending bet
        if live["conflict"]:
            status_key, status_label = "review", "En revisión"
            status_detail = "Evidencia o fuentes en conflicto; no se confirma resultado. " + str(live.get("conflict_reason") or "")
        elif any(i.get("type") in ("unknown_player", "dnp", "missing_stat", "unsupported_market") for i in issues):
            status_key, status_label = "review", "En revisión"
            issue = next(i for i in issues if i.get("type") in ("unknown_player", "dnp", "missing_stat", "unsupported_market"))
            status_detail = issue["message"]
        elif result_row and result_row.get("confirmed") and result_row.get("state") == "confirmed":
            status_key, status_label = "final_pending", "Final pendiente de confirmar"
            status_detail = "Final R8 confirmado por NBA+ESPN; el cierre local de este registro aún no se ha ejecutado."
        elif not payload:
            if start_dt is not None and start_dt > now_dt:
                status_key, status_label = "scheduled", "Programado"
                status_detail = "Partido programado; estadística live disponible cuando inicie."
            else:
                status_key, status_label = "review", "En revisión"
                status_detail = live["error"] or "Sin actualización live disponible; esperando proveedor o inicio del partido."
                if not issues:
                    issues.append({"type": "missing_snapshot", "message": status_detail})
                    live["issues"] = issues
                    live["data_issue"] = issues[0]
        else:
            phase = live["phase"]
            if phase == "live":
                status_key, status_label = "live", "En vivo"
            elif phase == "halftime":
                status_key, status_label = "halftime", "Descanso"
            elif phase == "final_pending_r8":
                status_key, status_label = "final_pending", "Final pendiente de confirmar"
            elif phase == "scheduled":
                status_key, status_label = "scheduled", "Programado"
            else:
                status_key, status_label = "review", "En revisión"
            status_detail = live.get("status_detail") or ""
            if phase == "final_pending_r8":
                status_detail = (status_detail + " · " if status_detail else "") + "Final provisional ESPN; pendiente de confirmación R8 (NBA+ESPN)."
            if live["stale"]:
                status_detail = (status_detail + " · " if status_detail else "") + "Dato provisional obsoleto."
    # Do not expose any live probability/projection; provisional snapshots never settle.
    return {
        "bet_id": bet.get("id"),
        "id": bet.get("id"),
        "match_key": bet.get("match_key"),
        "match_name": bet.get("match_name"),
        "bookmaker": bet.get("bookmaker"),
        "market": bet.get("market"),
        "market_code": market_code,
        "market_label": MARKET_LABELS.get(market_code, bet.get("market") or market_code),
        "selection": bet.get("selection"),
        "player": bet.get("player"),
        "side": side,
        "line": line,
        "odds": odds,
        "stake_cop": stake,
        "potential_return_cop": _num(bet.get("potential_return_cop")),
        "profit_cop": _num(bet.get("profit_cop")),
        "created_at": bet.get("created_at"),
        "settled_at": bet.get("settled_at"),
        "raw_status": raw_status,
        "status_key": status_key,
        "status_label": status_label,
        "status_detail": status_detail,
        "ledger_status": raw_status,
        "auto_settle": bool(bet.get("auto_settle")),
        "tracking_scope": bet.get("tracking_scope"),
        "compatibility_status": bet.get("compatibility_status"),
        "compatibility_reason": bet.get("compatibility_reason"),
        "settlement_note": bet.get("settlement_note"),
        "settlement_source": bet.get("settlement_source"),
        "prediction_id": bet.get("prediction_id"),
        "risk_override": bool(bet.get("risk_override")),
        "registered": {
            "odds": odds, "line": line, "stake_cop": stake,
            "recorded_at": bet.get("registered_at") or bet.get("created_at"),
        },
        "identity": identity,
        "rules": rules,
        "evidence_review": evidence_review,
        "provisional": True,
        "notice": "Seguimiento provisional local; no es resultado final R8, no envía apuestas y no asigna probabilidad live.",
        "live": live,
    }


def build_live_bets_payload(
    db,
    *,
    now: Optional[datetime] = None,
    force: bool = False,
    refresh: bool = True,
) -> Dict[str, Any]:
    now_dt = _utc(now)
    report = (
        refresh_live_tracking(db, now=now_dt, force=force)
        if refresh else {"enabled": config.LIVE_TRACKING_ENABLED, "busy": False, "matches": []}
    )
    active = db.active_tracked_bets()
    by_key: Dict[str, List[Dict[str, Any]]] = {}
    for bet in active:
        by_key.setdefault(str(bet.get("match_key") or ""), []).append(bet)
    keys = sorted(by_key)
    latest_map = db.latest_live_snapshots()
    result_map = _result_states(db, keys)
    events: Dict[str, Any] = {}
    bets_out: List[Dict[str, Any]] = []
    for mk in keys:
        snapshot = latest_map.get(mk)
        state = db.get_live_fetch_state(mk)
        payload = (snapshot or {}).get("payload") or {}
        age = _age_seconds((snapshot or {}).get("captured_at"), now_dt)
        phase = (snapshot or {}).get("phase")
        stale_limit = config.LIVE_FINAL_REFRESH_SECONDS if phase == "final_pending_r8" else config.LIVE_STALE_SECONDS
        result_row = result_map.get(mk)
        events[mk] = {
            "match_key": mk,
            "provider": LIVE_PROVIDER,
            "provider_label": LIVE_PROVIDER_LABEL,
            "captured_at": (snapshot or {}).get("captured_at"),
            "age_seconds": age,
            "stale": bool(age is not None and age > stale_limit),
            "error": (state or {}).get("last_error"),
            "consecutive_failures": int((state or {}).get("consecutive_failures") or 0),
            "backoff_until": (state or {}).get("next_attempt_at"),
            "provisional": True,
            "phase": phase,
            "state": payload.get("state"),
            "period": payload.get("period"),
            "clock": payload.get("clock"),
            "home_score": payload.get("home_score"),
            "away_score": payload.get("away_score"),
            "status_detail": payload.get("status_detail"),
            "conflict": bool(payload.get("conflict") or (result_row or {}).get("state") == "review"),
            "conflict_reason": payload.get("conflict_reason") or ((result_row or {}).get("reason") if (result_row or {}).get("state") == "review" else None),
            "final_pending": bool(phase == "final_pending_r8" or (result_row or {}).get("confirmed")),
            "r8_confirmed": bool((result_row or {}).get("confirmed") and (result_row or {}).get("state") == "confirmed"),
            "polling_note": None,
        }
        for bet in sorted(by_key.get(mk) or [], key=lambda x: int(x.get("id") or 0), reverse=True):
            presented = present_bet_live(bet, snapshot, state, result_row, now_dt)
            bets_out.append(presented)
            if events[mk]["polling_note"] is None and presented["live"].get("polling_note"):
                events[mk]["polling_note"] = presented["live"]["polling_note"]
    return {
        "generated_at": now_dt.isoformat(),
        "enabled": bool(config.LIVE_TRACKING_ENABLED),
        "provider": LIVE_PROVIDER,
        "provider_label": LIVE_PROVIDER_LABEL,
        "provisional": True,
        "policy": "live_provisional_separate_from_r8_v1",
        "notice": "Datos live provisionales de ESPN; se separan de la evidencia final R8 y nunca liquidan apuestas.",
        "poll_interval_seconds": config.LIVE_POLL_SECONDS,
        "cache_seconds": config.LIVE_CACHE_SECONDS,
        "stale_after_seconds": config.LIVE_STALE_SECONDS,
        "pregame_window_minutes": config.LIVE_PREGAME_WINDOW_MINUTES,
        "backoff_seconds": {
            "base": config.LIVE_BACKOFF_BASE_SECONDS,
            "max": config.LIVE_BACKOFF_MAX_SECONDS,
        },
        "refresh_report": {k: report.get(k) for k in ("enabled", "checked", "fetched", "skipped", "errors", "busy")},
        "events": events,
        "bets": bets_out,
        "live_snapshot_counts": db.live_snapshot_counts(),
    }
