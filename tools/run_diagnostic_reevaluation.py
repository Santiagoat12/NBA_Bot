#!/usr/bin/env python3
"""Re-evaluación diagnóstica reproducible: resultados -> copia -> evaluación -> informe.

Este wrapper offline (fuera de los paquetes cubiertos por el fingerprint del
modelo servido) encadena:

1. Selección explícita de la población ``diagnostic`` del fingerprint vigente
   (nunca legacy ni otros fingerprints), acotada por jornada y ventana temporal.
2. Consulta/guardado idempotente de evidencia R8 y resultados para las
   predicciones y observaciones diagnósticas seleccionadas.
3. Creación de una copia consistente nueva con la API de backup de SQLite.
4. Evaluación read-only sobre esa copia con ``tools/market_selection.py``.
5. Tabla de cobertura e informe con el contrato de la Fase 19.

No activa trial ni schedulers, no hace rebaseline, no dispara refresh de
inferencia, no modifica predicciones/observaciones emitidas, no liquida ni toca
apuestas y no usa la base histórica. No imprime secretos.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import os
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import quote


def _bootstrap_runtime_root() -> Optional[Path]:
    raw = os.environ.get("NBA_RUNTIME_ROOT")
    argv = list(sys.argv[1:])
    for idx, arg in enumerate(argv):
        if arg == "--runtime-root" and idx + 1 < len(argv):
            raw = argv[idx + 1]
        elif arg.startswith("--runtime-root="):
            raw = arg.split("=", 1)[1]
    if not raw:
        return None
    root = Path(raw).expanduser().resolve()
    if not root.exists():
        raise SystemExit(f"--runtime-root no existe: {root}")
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    return root


_RUNTIME_ROOT = _bootstrap_runtime_root()

# Preload runtime-root modules (staging .env + served models) before loading
# the sibling evaluator from this checkout. This keeps the served fingerprint
# computed with the runtime root's effective configuration while the evaluator
# code/hash comes from the versioned repository file.
import config as _runtime_config  # noqa: E402,F401
import models.distributions as _runtime_distributions  # noqa: E402,F401
import models.hybrid_engine as _runtime_hybrid_engine  # noqa: E402,F401
import models.validation as _runtime_validation  # noqa: E402,F401
from collectors.results import fetch_result_evidence  # noqa: E402
from collectors.settlement_service import _record_unavailable  # noqa: E402
from models.settlement import grade_contract  # noqa: E402
from storage.db import Database  # noqa: E402
from storage.invalidation import invalidated_ids  # noqa: E402
from storage.lineage_provenance import (  # noqa: E402
    build_classification_context,
    classify_observation_row,
    classify_prediction_row,
)
import storage.lineage_provenance as _runtime_lineage_provenance  # noqa: E402,F401
import storage.invalidation as _runtime_invalidation  # noqa: E402,F401
from utils.model_identity import model_fingerprint  # noqa: E402
import utils.model_identity as _runtime_model_identity  # noqa: E402,F401


def _load_evaluator():
    module_path = Path(__file__).resolve().with_name("market_selection.py")
    spec = importlib.util.spec_from_file_location("market_selection_diagnostic_reeval", module_path)
    if spec is None or spec.loader is None:
        raise RuntimeError("No se pudo cargar tools/market_selection.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MS = _load_evaluator()


def _parse_ts(value: Any) -> Optional[datetime]:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _match_day(match_key: Any, start_time: Any = None) -> Optional[str]:
    key = str(match_key or "")
    if "_" in key:
        suffix = key.rsplit("_", 1)[-1]
        if len(suffix) == 10 and suffix[4] == "-" and suffix[7] == "-":
            return suffix
    dt = _parse_ts(start_time)
    return dt.date().isoformat() if dt else None


def _connect_readonly(db_path: Path) -> sqlite3.Connection:
    uri = f"file:{quote(db_path.resolve().as_posix(), safe='/:')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _table_columns(conn: sqlite3.Connection, name: str) -> set[str]:
    if not _table_exists(conn, name):
        return set()
    return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({name})").fetchall()}


def _canonical_digest(payload: Mapping[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _observation_event_key(row: Mapping[str, Any]) -> str:
    return json.dumps([
        str(row.get("match_key") or ""),
        str(row.get("player_key") or ""),
        str(row.get("market") or ""),
        str(row.get("side") or "").lower(),
        row.get("line"),
    ], sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# 1. Explicit diagnostic population selection (read-only)
# ---------------------------------------------------------------------------

def select_diagnostic_population(
    db_path: str | Path,
    *,
    served_fp: str,
    match_days: Optional[Sequence[str]],
    now: datetime,
    min_post_start_minutes: int = 90,
    max_age_days: int = 30,
) -> Dict[str, Any]:
    """Select only diagnostic/current-fingerprint rows within window/days."""
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"SQLite no encontrado: {path}")
    upper_cut = now - timedelta(minutes=max(0, int(min_post_start_minutes)))
    lower_cut = now - timedelta(days=max(1, int(max_age_days)))
    wanted_days = set(match_days or []) or None
    skipped: Counter = Counter()
    pred_targets: List[Dict[str, Any]] = []
    obs_targets: List[Dict[str, Any]] = []
    pred_by_match: Dict[str, List[str]] = {}
    obs_by_match: Dict[str, List[str]] = {}
    selected_match_keys: set[str] = set()
    conn = _connect_readonly(path)
    try:
        ctx = build_classification_context(conn)
        invalid_pred = invalidated_ids(conn, "prediction")
        invalid_obs = invalidated_ids(conn, "observation")
        pred_cols = _table_columns(conn, "predictions")
        result_cols = _table_columns(conn, "prediction_results")
        has_results = _table_exists(conn, "prediction_results") and "prediction_id" in result_cols
        select_cols = [
            "p.id", "p.issued_at", "p.start_time", "p.model_version", "p.model_fingerprint",
            "p.outcome_key", "p.match_key", "p.player_key", "p.market", "p.side", "p.line",
            "p.bookmaker", "p.odds", "p.p_model", "p.p_market", "p.p_push", "p.eligible",
            "p.payload_json",
        ]
        if "data_snapshot_id" in pred_cols:
            select_cols.append("p.data_snapshot_id")
        else:
            select_cols.append("NULL AS data_snapshot_id")
        if "experiment_id" in pred_cols:
            select_cols.append("p.experiment_id")
        else:
            select_cols.append("NULL AS experiment_id")
        if has_results:
            select_cols.append("r.result AS result")
            sql = (
                "SELECT " + ", ".join(select_cols)
                + " FROM predictions p LEFT JOIN prediction_results r ON r.prediction_id=p.id "
                "ORDER BY p.issued_at, p.id"
            )
        else:
            select_cols.append("NULL AS result")
            sql = "SELECT " + ", ".join(select_cols) + " FROM predictions p ORDER BY p.issued_at, p.id"
        for row in conn.execute(sql).fetchall():
            row = dict(row)
            rid = str(row["id"])
            start_dt = _parse_ts(row.get("start_time"))
            if start_dt is None:
                skipped["prediction_start_time_invalid"] += 1
                continue
            if start_dt > upper_cut:
                skipped["prediction_before_cutoff_window"] += 1
                continue
            if start_dt < lower_cut:
                skipped["prediction_older_than_max_age"] += 1
                continue
            day = _match_day(row.get("match_key"), row.get("start_time"))
            if wanted_days is not None and day not in wanted_days:
                skipped["prediction_day_not_selected"] += 1
                continue
            if str(row.get("model_fingerprint") or "") != served_fp:
                skipped["prediction_other_fingerprint"] += 1
                continue
            classification = classify_prediction_row(row, ctx)
            if str(classification.get("population") or "unclassified") != "diagnostic":
                skipped[f"prediction_population_{classification.get('population') or 'unclassified'}"] += 1
                continue
            if rid in invalid_pred:
                skipped["prediction_invalidated"] += 1
                continue
            match_key = str(row.get("match_key") or "")
            if not match_key:
                skipped["prediction_without_match_key"] += 1
                continue
            selected_match_keys.add(match_key)
            pred_by_match.setdefault(match_key, []).append(rid)
            pred_targets.append({
                "id": rid,
                "match_key": match_key,
                "match_day": day,
                "has_result": row.get("result") is not None,
            })
        if selected_match_keys:
            obs_cols = _table_columns(conn, "prediction_observations")
            obs_result_cols = _table_columns(conn, "prediction_observation_results")
            obs_has_results = _table_exists(conn, "prediction_observation_results") and "observation_id" in obs_result_cols
            base_obs_cols = [
                "o.id", "o.issued_at", "o.match_key", "o.player", "o.player_key", "o.market",
                "o.side", "o.line", "o.market_line", "o.odds", "o.bookmaker", "o.tier",
                "o.raw_probability", "o.calibrated_probability", "o.reject_reason",
                "o.data_snapshot_id", "o.model_fingerprint", "o.payload_json",
            ]
            if "experiment_id" in obs_cols:
                base_obs_cols.append("o.experiment_id")
            else:
                base_obs_cols.append("NULL AS experiment_id")
            if obs_has_results:
                base_obs_cols.append("r.result AS result")
                obs_sql = (
                    "SELECT " + ", ".join(base_obs_cols)
                    + " FROM prediction_observations o LEFT JOIN prediction_observation_results r "
                    "ON r.observation_id=o.id WHERE o.model_fingerprint=? ORDER BY o.issued_at, o.id"
                )
            else:
                base_obs_cols.append("NULL AS result")
                obs_sql = (
                    "SELECT " + ", ".join(base_obs_cols)
                    + " FROM prediction_observations o WHERE o.model_fingerprint=? ORDER BY o.issued_at, o.id"
                )
            for row in conn.execute(obs_sql, (served_fp,)).fetchall():
                row = dict(row)
                match_key = str(row.get("match_key") or "")
                if match_key not in selected_match_keys:
                    continue
                oid = str(row["id"])
                if oid in invalid_obs:
                    skipped["observation_invalidated"] += 1
                    continue
                classification = classify_observation_row(row, ctx)
                if str(classification.get("population") or "unclassified") != "diagnostic":
                    skipped[f"observation_population_{classification.get('population') or 'unclassified'}"] += 1
                    continue
                obs_by_match.setdefault(match_key, []).append(oid)
                obs_targets.append({
                    "id": oid,
                    "match_key": match_key,
                    "has_result": row.get("result") is not None,
                })
    finally:
        conn.close()
    existing_pred = sum(1 for r in pred_targets if r["has_result"])
    existing_obs = sum(1 for r in obs_targets if r["has_result"])
    return {
        "served_fingerprint": served_fp,
        "population": "diagnostic",
        "match_days_filter": sorted(wanted_days) if wanted_days else None,
        "window": {
            "now_utc": now.astimezone(timezone.utc).isoformat(),
            "min_post_start_minutes": int(min_post_start_minutes),
            "max_age_days": int(max_age_days),
            "eligible_start_utc_max": upper_cut.isoformat(),
            "eligible_start_utc_min": lower_cut.isoformat(),
        },
        "match_keys": sorted(selected_match_keys),
        "prediction_ids_by_match": {k: sorted(v) for k, v in sorted(pred_by_match.items())},
        "observation_ids_by_match": {k: sorted(v) for k, v in sorted(obs_by_match.items())},
        "selected_match_keys": len(selected_match_keys),
        "selected_predictions": len(pred_targets),
        "selected_observations": len(obs_targets),
        "existing_prediction_results": existing_pred,
        "existing_observation_results": existing_obs,
        "skipped_counts": dict(sorted(skipped.items())),
    }


# ---------------------------------------------------------------------------
# 2. Idempotent persistence for selected diagnostic population (no bets)
# ---------------------------------------------------------------------------

def _read_result_game(db: Database, match_key: str) -> Optional[Dict[str, Any]]:
    conn = db._connect()
    try:
        row = conn.execute(
            "SELECT payload_json, digest, confirmed, state FROM result_games WHERE match_key=?",
            (match_key,),
        ).fetchone()
        if not row or not row["confirmed"] or row["state"] != "confirmed":
            return None
        try:
            game = json.loads(row["payload_json"] or "null")
        except (TypeError, ValueError):
            return None
        return game if isinstance(game, dict) else None
    finally:
        conn.close()


def _read_selected_rows(db: Database, table: str, ids: Sequence[str]) -> List[Dict[str, Any]]:
    if not ids:
        return []
    conn = db._connect()
    try:
        out: List[Dict[str, Any]] = []
        chunk_size = 400
        for i in range(0, len(ids), chunk_size):
            chunk = list(ids[i:i + chunk_size])
            marks = ",".join("?" for _ in chunk)
            cols = [str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
            select = "*" if "payload_json" in cols else "*"
            for row in conn.execute(f"SELECT {select} FROM {table} WHERE id IN ({marks})", chunk).fetchall():
                out.append(dict(row))
        return out
    finally:
        conn.close()


def _persist_results_for_match(
    db: Database,
    match_key: str,
    game: Mapping[str, Any],
    prediction_ids: Sequence[str],
    observation_ids: Sequence[str],
    *,
    served_fp: str,
    now_iso: str,
) -> Dict[str, int]:
    counts = Counter()
    source = str(game.get("source") or "")
    digest = _canonical_digest(game)
    # Predictions: only rows from the selected diagnostic population (verified fp).
    pred_rows = _read_selected_rows(db, "predictions", prediction_ids)
    with db._transaction() as conn:
        existing_pred = {
            str(r["prediction_id"]) for r in conn.execute(
                f"SELECT prediction_id FROM prediction_results WHERE prediction_id IN ({','.join('?' for _ in pred_rows)})",
                [str(r["id"]) for r in pred_rows],
            ).fetchall()
        } if pred_rows else set()
        for row in pred_rows:
            rid = str(row["id"])
            if rid in existing_pred:
                counts["prediction_results_existing"] += 1
                continue
            if str(row.get("model_fingerprint") or "") != served_fp:
                counts["prediction_skipped_fingerprint"] += 1
                continue
            graded = grade_contract(dict(row), dict(game))
            if graded.get("status") not in ("graded", "not_played"):
                counts["prediction_grade_review"] += 1
                continue
            if graded.get("status") == "graded":
                actual = float(graded.get("actual") or 0)
                result = str(graded.get("result") or "EXCLUDED")
            else:
                actual = 0.0
                result = "EXCLUDED"
            cur = conn.execute(
                "INSERT OR IGNORE INTO prediction_results(prediction_id,actual_value,result,settled_at,source) "
                "VALUES (?,?,?,?,?)",
                (rid, actual, result, now_iso, source),
            )
            if cur.rowcount:
                counts["prediction_results_new"] += 1

    # Diagnostic observations: only selected IDs (already classified diagnostic).
    obs_rows = _read_selected_rows(db, "prediction_observations", observation_ids)
    with db._transaction() as conn:
        existing_obs = {
            str(r["observation_id"]) for r in conn.execute(
                f"SELECT observation_id FROM prediction_observation_results WHERE observation_id IN ({','.join('?' for _ in obs_rows)})",
                [str(r["id"]) for r in obs_rows],
            ).fetchall()
        } if obs_rows else set()
        for obs in obs_rows:
            oid = str(obs["id"])
            if oid in existing_obs:
                counts["observation_results_existing"] += 1
                continue
            if str(obs.get("model_fingerprint") or "") != served_fp:
                counts["observation_skipped_fingerprint"] += 1
                continue
            contract_row = {
                **obs,
                "market_code": obs.get("market"),
                "market": obs.get("market"),
                "player_key": obs.get("player_key") or obs.get("player"),
                "player": obs.get("player"),
                "side": obs.get("side"),
                "line": obs.get("line"),
            }
            graded = grade_contract(contract_row, dict(game))
            if graded.get("status") not in ("graded", "not_played"):
                counts["observation_grade_review"] += 1
                continue
            if graded.get("status") == "graded":
                actual = float(graded.get("actual") or 0)
                result = str(graded.get("result") or "EXCLUDED")
            else:
                actual = 0.0
                result = "EXCLUDED"
            event_key = _observation_event_key(obs)
            cur = conn.execute(
                """INSERT OR IGNORE INTO prediction_observation_results
                   (observation_id, event_key, reject_reason, line, market_line,
                    raw_probability, calibrated_probability, issued_at, model_fingerprint,
                    actual_value, result, settled_at, source, evidence_digest, r8_confirmed)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)""",
                (
                    oid, event_key, str(obs.get("reject_reason") or "observational"),
                    obs.get("line"), obs.get("market_line"),
                    obs.get("raw_probability"), obs.get("calibrated_probability"),
                    obs.get("issued_at"), str(obs.get("model_fingerprint") or ""),
                    actual, result, now_iso, source, digest,
                ),
            )
            if cur.rowcount:
                counts["observation_results_new"] += 1
    return dict(counts)


def persist_diagnostic_results(
    db_path: str | Path,
    target: Mapping[str, Any],
    *,
    served_fp: str,
    now: datetime,
    fetch_fn: Optional[Callable[[Any, str], Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """Resolve providers and persist results/evidence only for target rows.

    Never calls apply_official_result/settle_bet/run_settlement: bets,
    settlement_audit and bankroll are not modified. If the selected rows and
    match keys already have confirmed results, this is a strict no-op (no
    provider query, no DB write).
    """
    match_keys = list(target.get("match_keys") or [])
    pred_by_match: Dict[str, List[str]] = target.get("prediction_ids_by_match") or {}
    obs_by_match: Dict[str, List[str]] = target.get("observation_ids_by_match") or {}
    base_report: Dict[str, Any] = {
        "selected_match_keys": len(match_keys),
        "selected_predictions": int(target.get("selected_predictions") or 0),
        "selected_observations": int(target.get("selected_observations") or 0),
        "existing_prediction_results_before": int(target.get("existing_prediction_results") or 0),
        "existing_observation_results_before": int(target.get("existing_observation_results") or 0),
        "confirmed_match_keys_existing": 0,
        "newly_confirmed_match_keys": 0,
        "unconfirmed_match_keys": 0,
        "no_evidence_match_keys": 0,
        "fetch_errors": 0,
        "evidence_rows_added": 0,
        "prediction_results_new": 0,
        "prediction_results_existing": 0,
        "prediction_grade_review": 0,
        "observation_results_new": 0,
        "observation_results_existing": 0,
        "observation_grade_review": 0,
        "prediction_skipped_fingerprint": 0,
        "observation_skipped_fingerprint": 0,
        "strict_noop": False,
        "bets_touched": False,
        "provider_query_executed": False,
    }
    if not match_keys:
        base_report["strict_noop"] = True
        return base_report
    now_iso = now.astimezone(timezone.utc).isoformat()
    # Fast no-op read-only check (avoids even opening Database writes).
    conn = _connect_readonly(Path(db_path))
    try:
        complete = True
        for key in match_keys:
            rg = conn.execute(
                "SELECT confirmed, state FROM result_games WHERE match_key=?", (key,)
            ).fetchone()
            if not rg or not rg["confirmed"] or rg["state"] != "confirmed":
                complete = False
                break
            pids = pred_by_match.get(key) or []
            if pids:
                marks = ",".join("?" for _ in pids)
                n = conn.execute(
                    f"SELECT COUNT(*) FROM prediction_results WHERE prediction_id IN ({marks})", pids
                ).fetchone()[0]
                if n < len(pids):
                    complete = False
                    break
            oids = obs_by_match.get(key) or []
            if oids:
                marks = ",".join("?" for _ in oids)
                n = conn.execute(
                    f"SELECT COUNT(*) FROM prediction_observation_results WHERE observation_id IN ({marks})", oids
                ).fetchone()[0]
                if n < len(oids):
                    complete = False
                    break
    finally:
        conn.close()
    if complete:
        base_report["strict_noop"] = True
        base_report["confirmed_match_keys_existing"] = len(match_keys)
        base_report["prediction_results_existing"] = base_report["selected_predictions"]
        base_report["observation_results_existing"] = base_report["selected_observations"]
        return base_report

    db = Database(str(db_path))
    fetch = fetch_fn or fetch_result_evidence
    report = Counter({k: int(v) if isinstance(v, (int, float)) else 0 for k, v in base_report.items() if k not in ("strict_noop", "bets_touched", "provider_query_executed")})
    report["provider_query_executed"] = False
    for key in match_keys:
        was_confirmed = False
        game_obj = _read_result_game(db, key)
        if game_obj is not None:
            was_confirmed = True
            report["confirmed_match_keys_existing"] += 1
        else:
            report["provider_query_executed"] = True
            try:
                fetched = fetch(db, key) or {}
            except Exception as exc:
                report["fetch_errors"] += 1
                _record_unavailable(db, key, "Consulta pendiente: " + type(exc).__name__, now)
                fetched = {"evidence": [], "errors": {"fetch": type(exc).__name__}}
            evidence = [g for g in (fetched.get("evidence") or []) if isinstance(g, dict)]
            errors = fetched.get("errors") or {}
            if not evidence:
                detail = ", ".join(f"{src}={why}" for src, why in sorted(errors.items()))
                _record_unavailable(
                    db, key,
                    "Sin evidencia final disponible de proveedores independientes" + (f": {detail}" if detail else ""),
                    now,
                )
                report["no_evidence_match_keys"] += 1
                report["unconfirmed_match_keys"] += 1
                continue
            for game in evidence:
                source = str(game.get("source") or "")
                digest = _canonical_digest(game)
                c = db._connect()
                try:
                    exists = c.execute(
                        "SELECT 1 FROM result_evidence WHERE match_key=? AND source=? AND payload_sha256=? LIMIT 1",
                        (key, source, digest),
                    ).fetchone()
                finally:
                    c.close()
                if exists:
                    continue
                confirmed = bool(db.observe_result(key, game, now=now))
                report["evidence_rows_added"] += 1
                if confirmed:
                    game_obj = _read_result_game(db, key)
            if game_obj is None:
                game_obj = _read_result_game(db, key)
            if game_obj is None:
                report["unconfirmed_match_keys"] += 1
                continue
            if not was_confirmed:
                report["newly_confirmed_match_keys"] += 1
        rows_counts = _persist_results_for_match(
            db, key, game_obj,
            pred_by_match.get(key) or [],
            obs_by_match.get(key) or [],
            served_fp=served_fp,
            now_iso=now_iso,
        )
        for name, value in rows_counts.items():
            report[name] += int(value)
    out: Dict[str, Any] = dict(base_report)
    out.update({k: (int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else v) for k, v in report.items()})
    out["strict_noop"] = False
    out["bets_touched"] = False
    return out


# ---------------------------------------------------------------------------
# 3. Consistent SQLite copy with backup API
# ---------------------------------------------------------------------------

def create_consistent_copy(
    source_db: str | Path,
    output_dir: str | Path,
    *,
    now: Optional[datetime] = None,
) -> Tuple[Path, Dict[str, Any], Path]:
    src_path = Path(source_db).resolve()
    if not src_path.exists():
        raise FileNotFoundError(f"SQLite no encontrado: {src_path}")
    copies_dir = Path(output_dir).resolve() / "copies"
    copies_dir.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(f"file:{quote(src_path.as_posix(), safe='/:')}?mode=ro", uri=True)
    dst_path = None
    dst = None
    try:
        backup_started = datetime.now(timezone.utc)
        stamp = backup_started.strftime("%Y%m%dT%H%M%SZ")
        candidate = copies_dir / f"nba_quant_v3_consistent_copy_{stamp}.sqlite"
        suffix = 1
        while candidate.exists():
            candidate = copies_dir / f"nba_quant_v3_consistent_copy_{stamp}_{suffix}.sqlite"
            suffix += 1
        dst_path = candidate
        dst = sqlite3.connect(str(dst_path))
        src.backup(dst, pages=-1, sleep=0.1)
        dst.commit()
        integrity = str(dst.execute("PRAGMA integrity_check").fetchone()[0])
        journal_mode = str(dst.execute("PRAGMA journal_mode").fetchone()[0])
        page_count = int(dst.execute("PRAGMA page_count").fetchone()[0])
    finally:
        if dst is not None:
            dst.close()
        src.close()
    created = datetime.now(timezone.utc)
    meta = {
        "kind": "sqlite3_backup_api_consistent_copy",
        "sqlite_backup_api": True,
        "created_at_utc": created.isoformat(),
        "backup_started_at_utc": backup_started.isoformat(),
        "sha256": _sha256_file(dst_path),
        "size_bytes": int(dst_path.stat().st_size),
        "integrity_check": integrity,
        "journal_mode": journal_mode,
        "page_count": page_count,
        "source_filename": src_path.name,
        "copy_filename": dst_path.name,
        "note": (
            "Copia consistente creada con la API de backup de SQLite; el hash de la base activa "
            "no se asume constante."
        ),
    }
    meta_path = dst_path.with_suffix(".metadata.json")
    _write_text_atomic(meta_path, json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
    return dst_path, meta, meta_path


# ---------------------------------------------------------------------------
# 4. Report rendering (contract: coverage BEFORE metrics/decisions)
# ---------------------------------------------------------------------------

def _fmt_ci(ci: Any) -> str:
    if isinstance(ci, (list, tuple)) and len(ci) == 2:
        return f"[{ci[0]:.4f}, {ci[1]:.4f}]"
    return "—"


def _market_metrics_section(artifact: Mapping[str, Any]) -> str:
    summary = artifact.get("summary") or {}
    lines: List[str] = []
    any_metric = False
    for m in summary.get("markets") or []:
        market = m.get("market")
        label = m.get("label") or market
        has_metrics = bool(m.get("has_metrics"))
        val_cands = m.get("validation_candidates") or {}
        non_m0 = m.get("non_m0_contrasts") or {}
        non_m0_contrasts = non_m0.get("contrasts") or {}
        if has_metrics and val_cands:
            any_metric = True
            lines.append(f"### {label}")
            lines.append("")
            lines.append("| Candidato (exploratorio) | n pareado | clusters | Brier dif. | IC95 Brier | LogLoss dif. | IC95 LogLoss | Cobertura | Elegible exploratorio |")
            lines.append("|---|---:|---:|---:|---|---:|---|---:|---|")
            for cid, block in sorted(val_cands.items()):
                diff = block.get("paired_differences") or {}
                b = (diff.get("brier_difference") or {})
                ll = (diff.get("log_loss_difference") or {})
                sel = block.get("selection_eligibility") or {}
                lines.append(
                    f"| {cid} | {block.get('paired_n', 0)} | {block.get('paired_clusters', 0)} | "
                    f"{b.get('mean') if b.get('mean') is not None else '—'} | {_fmt_ci((b.get('ci') or {}).get('0.950000'))} | "
                    f"{ll.get('mean') if ll.get('mean') is not None else '—'} | {_fmt_ci((ll.get('ci') or {}).get('0.950000'))} | "
                    f"{block.get('coverage_pct', 0)}% | {sel.get('eligible_for_exploratory_candidate', False)} |"
                )
            hold = m.get("holdout_state") or {}
            if hold.get("consulted"):
                conf = (m.get("metrics") or {}).get("holdout") or {}
                lines.append("")
                lines.append(
                    f"Holdout consultado una vez: estado={hold.get('status')}; "
                    f"candidato={conf.get('selected_candidate_id')}; reutilizado={hold.get('reused_archived_result')}."
                )
            else:
                lines.append("")
                lines.append("Holdout reservado no consultado en esta corrida.")
            lines.append("")
        if non_m0.get("status") == "contrastes_sin_m0_disponibles" and non_m0_contrasts:
            any_metric = True
            lines.append(f"### {label} — contrastes sin requisito M0 (validación, sin holdout)")
            lines.append("")
            lines.append("| Contraste | Espacio | n pareado | clusters | Brier dif. | IC95 Brier | LogLoss dif. | IC95 LogLoss | Cobertura |")
            lines.append("|---|---|---:|---:|---:|---|---:|---|---:|")
            for cname, block in sorted(non_m0_contrasts.items()):
                if not block.get("paired_n"):
                    continue
                diff = block.get("paired_differences") or {}
                b = diff.get("brier_difference") or {}
                ll = diff.get("log_loss_difference") or {}
                lines.append(
                    f"| {cname} | {block.get('space')} | {block.get('paired_n', 0)} | {block.get('paired_clusters', 0)} | "
                    f"{b.get('mean') if b.get('mean') is not None else '—'} | {_fmt_ci((b.get('ci') or {}).get('0.950000'))} | "
                    f"{ll.get('mean') if ll.get('mean') is not None else '—'} | {_fmt_ci((ll.get('ci') or {}).get('0.950000'))} | "
                    f"{block.get('coverage_pct', 0)}% |"
                )
            lines.append("")
    if not any_metric:
        lines.append(
            "No hay condiciones para evaluación confirmatoria ni métricas permitidas por la política en esta corrida. "
            "No se fabrican métricas, intervalos ni ganadores; la decisión es `evidencia_insuficiente` y se conserva el modelo vigente."
        )
    return "\n".join(lines).rstrip() + "\n"


def render_report(
    artifact: Mapping[str, Any],
    *,
    resolution_report: Mapping[str, Any],
    copy_meta: Mapping[str, Any],
    target: Mapping[str, Any],
    previous_artifact: Optional[Mapping[str, Any]] = None,
) -> str:
    summary = artifact.get("summary") or {}
    policy_version = summary.get("policy_version") or artifact.get("policy", {}).get("policy_version")
    lines: List[str] = []
    lines.append(f"# Informe de reevaluación diagnóstica por mercado — {artifact.get('run_id')}")
    lines.append("")
    lines.append(f"Generado UTC: {artifact.get('generated_at_utc')} · Política `{policy_version}` · Esquema `{artifact.get('artifact_schema_version')}`")
    lines.append("")
    lines.append("## 1. Identidad de la copia consistente")
    lines.append("")
    lines.append(f"- Archivo: `{copy_meta.get('copy_filename')}`")
    lines.append(f"- Tipo: `{copy_meta.get('kind')}` (`sqlite_backup_api={copy_meta.get('sqlite_backup_api')}`)")
    lines.append(f"- Creada UTC: `{copy_meta.get('created_at_utc')}` (backup iniciado `{copy_meta.get('backup_started_at_utc')}`)")
    lines.append(f"- SHA-256: `{copy_meta.get('sha256')}`")
    lines.append(f"- Tamaño: {copy_meta.get('size_bytes')} bytes · páginas: {copy_meta.get('page_count')}")
    lines.append(f"- Integridad: `{copy_meta.get('integrity_check')}` · journal_mode: `{copy_meta.get('journal_mode')}`")
    lines.append(f"- Fingerprint servido registrado: `{artifact.get('identity', {}).get('served_model_fingerprint')}`")
    lines.append(f"- Evaluador SHA-256: `{artifact.get('identity', {}).get('evaluation_code_sha256')}`")
    lines.append(f"- Política SHA-256: `{artifact.get('identity', {}).get('policy_definition_sha256')}`")
    lines.append("")
    lines.append("## 2. Corte temporal y población")
    lines.append("")
    window = target.get("window") or {}
    lines.append(f"- Corte de evaluación: `{artifact.get('generated_at_utc')}`")
    lines.append(
        f"- Ventana de selección: `start_time` entre `{window.get('eligible_start_utc_min')}` y "
        f"`{window.get('eligible_start_utc_max')}` (mín. {window.get('min_post_start_minutes')} min tras inicio; "
        f"edad máx. {window.get('max_age_days')} días)."
    )
    lines.append(f"- Filtro de jornadas: `{target.get('match_days_filter') or 'todas las elegibles en ventana'}`")
    lines.append(f"- Población objetivo: `diagnostic` del fingerprint vigente; partidos seleccionados={target.get('selected_match_keys', 0)}, predicciones={target.get('selected_predictions', 0)}, observaciones={target.get('selected_observations', 0)}.")
    pops = artifact.get("populations") or {}
    if pops:
        lines.append("- Poblaciones clasificadas en la copia: " + ", ".join(
            f"{k}={v.get('total_rows', 0)}" for k, v in sorted(pops.items())
        ) + ".")
    lines.append(f"- Dataset digest: `{artifact.get('dataset_identity', {}).get('dataset_digest')}`; filas candidatas de decisión: {artifact.get('dataset_identity', {}).get('decision_candidate_rows')}.")
    lines.append("")
    lines.append("## 3. Tabla de cobertura por mercado (antes de métricas)")
    lines.append("")
    lines.append("Unidades: oportunidades canónicas (primera emisión no invalidada por `outcome_key`). `Con M0` y `Sin M0` particionan las oportunidades canónicas. Las celdas con formato `c/s` separan `con M0 / sin M0`. Los totales reconcilian: canónicas = Con M0 + Sin M0 = suma de categorías de resolución.")
    lines.append("")
    lines.append("| Mercado | Oport. canónicas | Con M0 | Sin M0 | R8 confirmados WON/LOST (c/s) | Pendientes (c/s) | VOID/EXCLUDED R8 (c/s) | No verificadas R8 (c/s) | Excluidas pre-resultado (c/s) | Partidos distintos | Jornadas distintas |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    markets = summary.get("markets") or []
    for m in markets:
        cov = m.get("coverage") or {}
        exp = cov.get("expanded_coverage") or {}
        rb = exp.get("resolution_by_m0") or {}
        w = rb.get("with_m0") or {}
        wo = rb.get("without_m0") or {}
        def pair(cat: str) -> str:
            return f"{w.get(cat, 0)}/{wo.get(cat, 0)}"
        void_excl_pair = (
            f"{w.get('resuelta_R8_void', 0) + w.get('resuelta_R8_excluded', 0)}/"
            f"{wo.get('resuelta_R8_void', 0) + wo.get('resuelta_R8_excluded', 0)}"
        )
        lines.append(
            f"| {m.get('label') or m.get('market')} | {cov.get('canonical_opportunities', 0)} | "
            f"{cov.get('with_m0_two_way_valid_opportunities', 0)} | {cov.get('without_m0_two_way_valid_opportunities', 0)} | "
            f"{pair('resuelta_R8_binaria')} | {pair('pendiente')} | {void_excl_pair} | "
            f"{pair('resultado_no_verificado_R8')} | {pair('excluida_pre_resultado')} | "
            f"{cov.get('canonical_matches', 0)} | {cov.get('canonical_match_days', 0)} |"
        )
    lines.append("")
    lines.append("### 3.1 Pendientes: causa y estado del evento (mismas oportunidades canónicas)")
    lines.append("")
    lines.append("| Mercado | Pendientes | Error | Discrepancia | Ausencia de evidencia | Otra causa | Prepartido al corte | Iniciado/posterior sin resultado | Estado desconocido |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|")
    for m in markets:
        exp = (m.get("coverage") or {}).get("expanded_coverage") or {}
        rt = exp.get("resolution_totals") or {}
        c = exp.get("pending_causes_totals") or {}
        e = exp.get("pending_by_event_state_totals") or {}
        lines.append(
            f"| {m.get('label') or m.get('market')} | {rt.get('pendiente', 0)} | {c.get('error', 0)} | "
            f"{c.get('discrepancia', 0)} | {c.get('ausencia_evidencia', 0)} | {c.get('otra_causa', 0)} | "
            f"{e.get('prepartido_al_corte', 0)} | {e.get('iniciado_o_posterior_sin_resultado_al_corte', 0)} | "
            f"{e.get('estado_desconocido', 0)} |"
        )
    lines.append("")
    lines.append("## 4. Resultados nuevos, ya existentes y no resueltos")
    lines.append("")
    lines.append(f"- Partidos seleccionados: {resolution_report.get('selected_match_keys', 0)}; predicciones seleccionadas: {resolution_report.get('selected_predictions', 0)}; observaciones seleccionadas: {resolution_report.get('selected_observations', 0)}.")
    lines.append(f"- Resultados de predicción nuevos: {resolution_report.get('prediction_results_new', 0)}; ya existentes: {resolution_report.get('existing_prediction_results_before', 0)} (+{resolution_report.get('prediction_results_existing', 0)} vistos en persistencia); en revisión de grado: {resolution_report.get('prediction_grade_review', 0)}.")
    lines.append(f"- Resultados de observación nuevos: {resolution_report.get('observation_results_new', 0)}; ya existentes: {resolution_report.get('existing_observation_results_before', 0)} (+{resolution_report.get('observation_results_existing', 0)} vistos en persistencia); en revisión de grado: {resolution_report.get('observation_grade_review', 0)}.")
    lines.append(f"- Partidos con resultado confirmado ya existente: {resolution_report.get('confirmed_match_keys_existing', 0)}; confirmados nuevos: {resolution_report.get('newly_confirmed_match_keys', 0)}; sin confirmar: {resolution_report.get('unconfirmed_match_keys', 0)}; sin evidencia final: {resolution_report.get('no_evidence_match_keys', 0)}; errores de consulta: {resolution_report.get('fetch_errors', 0)}; filas de evidencia añadidas: {resolution_report.get('evidence_rows_added', 0)}.")
    lines.append(f"- No resueltos en la copia (oportunidades canónicas): " + ", ".join(
        f"{m.get('label')}={((m.get('coverage') or {}).get('expanded_coverage') or {}).get('resolution_totals', {}).get('pendiente', 0)}"
        for m in markets
    ) + ". Sin resultado R8 final en esta corrida cuando corresponda.")
    lines.append("")
    lines.append("## 5. Motivos de exclusión")
    lines.append("")
    for m in markets:
        cov = m.get("coverage") or {}
        exp = cov.get("expanded_coverage") or {}
        reasons = exp.get("exclusion_reasons_total") or {}
        lines.append(
            f"- {m.get('label')}: excluidas pre-resultado={sum(reasons.values())}; "
            f"detalle={reasons or 'sin exclusiones pre-resultado'}; "
            f"filas invalidadas={cov.get('invalidated_rows', 0)}; duplicados excluidos={cov.get('duplicate_canonical_excluded_rows', 0)}; "
            f"base M0={cov.get('base_eligible_opportunities', 0)}; población elegible sin M0={cov.get('non_m0_eligible_opportunities', 0)}."
        )
    lines.append("")
    lines.append("## 6. Partidos y jornadas")
    lines.append("")
    lines.append("| Mercado | Partidos canónicos distintos | Jornadas canónicas distintas | Partidos con M0 | Partidos sin M0 |")
    lines.append("|---|---:|---:|---:|---:|")
    for m in markets:
        cov = m.get("coverage") or {}
        exp = cov.get("expanded_coverage") or {}
        lines.append(
            f"| {m.get('label') or m.get('market')} | {cov.get('canonical_matches', 0)} | {cov.get('canonical_match_days', 0)} | "
            f"{exp.get('partidos_con_m0', 0)} | {exp.get('partidos_sin_m0', 0)} |"
        )
    lines.append("")
    lines.append("Los partidos/jornadas son distintos dentro de cada mercado y no se suman entre mercados. El estado de evento es el del corte de evaluación; no implica finalización.")
    lines.append("")
    lines.append("## 7. Estado del holdout")
    lines.append("")
    prior = summary.get("prior_holdout_consultations") or {}
    protocol = summary.get("confirmatory_protocol") or {}
    lines.append(
        f"- Ledger v3: `{prior.get('ledger_filename', 'holdout_ledger_v3.json')}` (no escrito en este bloque); "
        f"consumos heredados v1/v2/v3: {prior.get('previous_consulted_windows', 0)} "
        f"(reconstruidos={prior.get('recovered_consumptions', 0)}, indeterminados={prior.get('indeterminate_consumptions', 0)}); "
        f"v1 presente={prior.get('legacy_v1_ledger_present', False)} (consultas={prior.get('legacy_v1_consulted_windows', 0)}); "
        f"v2 presente={prior.get('legacy_v2_ledger_present', False)} (consultas={prior.get('legacy_v2_consulted_windows', 0)}); "
        "ambos preservados sin sobrescribir."
    )
    lines.append(
        f"- Protocolo confirmatorio v3: estado={protocol.get('status', 'blocked')}; operativo={protocol.get('operational', False)}; "
        f"iniciado={protocol.get('started', False)}; motivos={', '.join(protocol.get('blocked_reasons') or []) or '—'}."
    )
    lines.append("- Holdout consultado en esta corrida: False; desempeño del holdout: no calculado (cerrado en cierre B).")
    for m in markets:
        hs = m.get("holdout_state") or {}
        lines.append(
            f"- {m.get('label')}: consultado={hs.get('consulted', False)}; reutilizado={hs.get('reused_archived_result', False)}; estado={hs.get('status', 'not_consulted')}; desempeño_calculado={hs.get('performance_metrics_computed', False)}."
        )
    lines.append("")
    lines.append("---")
    lines.append("")
    lines.append("## 8. Métricas permitidas por la política, incertidumbre y decisión por mercado")
    lines.append("")
    lines.append("### 8.1 Métricas e incertidumbre")
    lines.append("")
    lines.append(_market_metrics_section(artifact))
    lines.append("### 8.2 Decisión por mercado")
    lines.append("")
    lines.append("| Mercado | Estado | Candidato | Vigente retenido | Elegible promoción | Motivos | Qué falta |")
    lines.append("|---|---|---|---|---|---|---|")
    for m in markets:
        d = m.get("decision") or {}
        lines.append(
            f"| {m.get('label') or m.get('market')} | {d.get('status')} | {d.get('candidate_id') or '—'} | "
            f"{d.get('incumbent_retained')} | {d.get('promotion_eligible')} | "
            f"{'; '.join(d.get('reason_codes') or []) or '—'} | {'; '.join(d.get('missing') or []) or '—'} |"
        )
    lines.append("")
    lines.append("### 8.3 Limitaciones")
    lines.append("")
    lines.append("- Toda comparación es exploratoria de desarrollo; no se afirma superioridad predictiva, calibración futura ni rentabilidad. El holdout no se consultó ni se evaluó en desempeño.")
    lines.append("- La confirmación está deshabilitada hasta una simulación de suficiencia; el protocolo de ventana confirmatoria está preparado y bloqueado.")
    lines.append("- Los contrastes sin M0 (calibración/componentes/distribuciones crudas) no sustituyen la confirmación de un challenger final mezclado con M0; la decisión de promoción usa la intersección con M0 válido.")
    lines.append("- La dependencia residual entre jornadas (back-to-back, forma, misma temporada) no la elimina el bootstrap agrupado por partido.")
    lines.append("- Las líneas sintéticas no participan en la decisión; cualquier métrica de proyección usa payload congelado y no es intervalo oficial del modelo.")
    lines.append("- Los partidos/jornadas pendientes y las exclusiones se reportan en las tablas anteriores; no se imputan resultados.")
    lines.append("")
    lines.append("### 8.4 Cambios respecto de la evaluación anterior")
    lines.append("")
    if previous_artifact:
        prev_summary = previous_artifact.get("summary") or {}
        prev_markets = {m.get("market"): m for m in (prev_summary.get("markets") or [])}
        lines.append(f"- Evaluación previa: run `{prev_summary.get('run_id') or previous_artifact.get('run_id')}`, política `{prev_summary.get('policy_version') or previous_artifact.get('policy', {}).get('policy_version')}`, fecha `{prev_summary.get('generated_at_utc') or previous_artifact.get('generated_at_utc')}`.")
        lines.append("")
        lines.append("| Mercado | Estado anterior | Estado actual | Candidato anterior | Candidato actual |")
        lines.append("|---|---|---|---|---|")
        for m in markets:
            code = m.get("market")
            pm = prev_markets.get(code) or {}
            pd = pm.get("decision") or {}
            cd = m.get("decision") or {}
            lines.append(
                f"| {m.get('label') or code} | {pd.get('status') or '—'} | {cd.get('status')} | "
                f"{pd.get('candidate_id') or '—'} | {cd.get('candidate_id') or '—'} |"
            )
    else:
        lines.append("- Sin evaluación previa en el directorio de salida; no hay comparación de cambio de decisiones.")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Resuelve resultados diagnósticos seleccionados, crea copia consistente, reevalúa e informa (sin tocar apuestas/trial/modelo)."
    )
    parser.add_argument("--db", required=True, help="Ruta a la SQLite de staging (solo se escribirán resultados/evidencia de la población seleccionada).")
    parser.add_argument("--output-dir", default=None, help="Directorio local de artefactos (por defecto market_evaluations junto a la DB).")
    parser.add_argument("--runtime-root", default=str(_RUNTIME_ROOT) if _RUNTIME_ROOT else None, help="Raíz de runtime (config/.env y modelos servidos); normalmente el staging WSL.")
    parser.add_argument("--population", default="diagnostic", choices=("diagnostic",), help="Población explícita; solo diagnostic está permitida.")
    parser.add_argument("--match-days", default=None, help="Días de partido YYYY-MM-DD separados por coma; si se omite, todas las jornadas elegibles en ventana.")
    parser.add_argument("--bootstrap-samples", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=430)
    parser.add_argument("--min-post-start-minutes", type=int, default=90)
    parser.add_argument("--max-age-days", type=int, default=30)
    parser.add_argument("--now", default=None, help="Timestamp UTC ISO opcional para pruebas reproducibles.")
    args = parser.parse_args(argv)
    if args.runtime_root and _RUNTIME_ROOT is None:
        # If runtime root was only passed via argv on an already-imported module (tests), do not re-import.
        pass
    db_path = Path(args.db).expanduser().resolve()
    out_dir = Path(args.output_dir).expanduser().resolve() if args.output_dir else (db_path.parent / "market_evaluations")
    now_dt = _parse_ts(args.now) if args.now else datetime.now(timezone.utc)
    if now_dt is None:
        raise SystemExit("--now inválido")
    match_days = None
    if args.match_days:
        match_days = [d.strip() for d in str(args.match_days).split(",") if d.strip()]
        for day in match_days:
            if len(day) != 10 or day[4] != "-" or day[7] != "-":
                raise SystemExit(f"--match-days inválido: {day}")
    served_fp = model_fingerprint()
    previous_path = out_dir / "latest.json"
    previous_artifact = None
    if previous_path.exists():
        try:
            previous_artifact = json.loads(previous_path.read_text(encoding="utf-8"))
        except Exception:
            previous_artifact = None
    target = select_diagnostic_population(
        db_path,
        served_fp=served_fp,
        match_days=match_days,
        now=now_dt,
        min_post_start_minutes=args.min_post_start_minutes,
        max_age_days=args.max_age_days,
    )
    resolution_report = persist_diagnostic_results(
        db_path,
        target,
        served_fp=served_fp,
        now=now_dt,
    )
    copy_path, copy_meta, meta_path = create_consistent_copy(db_path, out_dir, now=now_dt)
    artifact = MS.evaluate_market_selection(
        copy_path,
        output_dir=out_dir,
        now=now_dt,
        bootstrap_samples=max(50, int(args.bootstrap_samples)),
        seed=int(args.seed),
        n_bins=10,
        persist=True,
        copy_metadata=copy_meta,
    )
    report_text = render_report(
        artifact,
        resolution_report=resolution_report,
        copy_meta=copy_meta,
        target=target,
        previous_artifact=previous_artifact,
    )
    reports_dir = out_dir / "reports"
    run_report = reports_dir / f"{artifact.get('run_id')}.md"
    latest_report = reports_dir / "latest.md"
    _write_text_atomic(run_report, report_text)
    _write_text_atomic(latest_report, report_text)
    summary = artifact.get("summary") or {}
    print(f"Reevaluación diagnóstica completada — run_id={artifact.get('run_id')} política={summary.get('policy_version')}")
    print(f"Copia consistente: {copy_meta.get('copy_filename')} · creada={copy_meta.get('created_at_utc')} · sha256={copy_meta.get('sha256')} · integrity={copy_meta.get('integrity_check')}")
    print(
        f"Población objetivo: partidos={target.get('selected_match_keys', 0)} predicciones={target.get('selected_predictions', 0)} "
        f"observaciones={target.get('selected_observations', 0)} · estricto_noop={resolution_report.get('strict_noop')} · "
        f"resultados nuevos pred={resolution_report.get('prediction_results_new', 0)} obs={resolution_report.get('observation_results_new', 0)}"
    )
    print(f"Metadato copia: {meta_path}")
    print(f"Informe: {run_report}")
    print(f"Informe último: {latest_report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
