"""Fase 19: selección estadística automatizada por mercado y preparación estable.

Cubren el procedimiento (no ventaja estadística): splits cronológicos, holdout
consultado una vez, duplicados, linaje/R8/invalidaciones, push, conservación del
vigente, reproducibilidad, separación de promoción y correspondencia con el
modelo servido. Todas las pruebas usan SQLite temporal y fixtures sintéticos.
"""
from __future__ import annotations

import copy
import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

import config
from api import research_routes, server
from storage.db import Database
from storage.invalidation import invalidated_ids
from storage.lineage_provenance import (
    register_provenance_rows,
    register_provenance_set,
)
from tools import market_selection as ms
from utils.model_identity import active_model_registry, model_fingerprint

FIXED_NOW = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
MARKET = "player_points"
REQUIRED_ROLES = ms.REQUIRED_LINEAGE_ROLES
ROLE_KINDS = {
    "colombia_raw_provider": "colombia_raw",
    "colombia_market_input": "colombia_input",
    "player_stats": "player_stats",
    "team_metrics": "team_metrics",
    "player_std": "player_std",
    "injuries": "injuries",
    "b2b": "b2b",
    "analysis_context": "analysis_context",
}


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _fixture_db(
    tmp_path: Path,
    *,
    days: int = 20,
    holdout_mode: str = "normal",  # normal | pending | flip
    no_lineage: bool = False,
    remove_espn_evidence_match: str | None = None,
    push_row: bool = False,
    duplicate_row: bool = False,
    served_strong: bool = False,
    no_m0_one_sided: bool = False,
    one_sided_under: bool = False,
    omit_projection_val: bool = False,
) -> tuple[Path, dict]:
    path = tmp_path / "fixture.sqlite"
    db = Database(str(path))
    fp = model_fingerprint()
    base_issued = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)
    captured = _iso(base_issued - timedelta(hours=2))
    snapshots: dict[str, tuple[int, str]] = {}
    prediction_ids: list[str] = []
    match_keys: list[str] = []
    day_dates = [base_issued + timedelta(days=i) for i in range(days)]
    split_days_all = ms._split_days([d.date().isoformat() for d in day_dates])
    holdout_days = set(split_days_all["holdout"])
    val_days_for_omit = set(split_days_all["val"])
    first_val_day = min(
        (d.date().isoformat() for d in day_dates if d.date().isoformat() in val_days_for_omit),
        default=None,
    )
    with db._transaction() as conn:
        for role in REQUIRED_ROLES:
            kind = ROLE_KINDS[role]
            payload_text = json.dumps({"fixture": role, "policy": "fase19"}, sort_keys=True, ensure_ascii=False)
            cur = conn.execute(
                "INSERT INTO snapshots (created_at, kind, payload_json) VALUES (?, ?, ?)",
                (captured, kind, payload_text),
            )
            snapshots[role] = (int(cur.lastrowid), hashlib.sha256(payload_text.encode()).hexdigest())
        conn.execute(
            "INSERT INTO trial_run (id, started_at, ends_at, fingerprint, policy, model_fingerprint, experiment_id, status) "
            "VALUES (1, ?, ?, ?, ?, ?, NULL, 'closed')",
            (_iso(base_issued - timedelta(days=30)), _iso(base_issued - timedelta(days=16)), fp, config.MODEL_POLICY, fp),
        )
        conn.execute("UPDATE trial_run SET close_kind='legacy_unidentified', closed_at=? WHERE id=1", (captured,))
        register_provenance_set(
            conn, set_id="fixture_diagnostic_predictions", population="diagnostic",
            row_type="prediction", evidence={"fixture": True, "origin": "phase19_test"},
            registered_at=captured,
        )

        def insert_evidence_and_game(mkey: str, day_iso: str, actual_over: float, result_over: str, result_under: str) -> None:
            # Canonical NBA evidence + independent ESPN evidence (R8 two-source).
            evidence_payloads = {}
            evidence_ids = {}
            evidence_meta = {}
            sources_to_insert = ("NBA",) if mkey == remove_espn_evidence_match else ("NBA", "ESPN")
            for source in sources_to_insert:
                payload = {
                    "final": True, "source": source, "match_key": mkey,
                    "game_id": f"{mkey}-{source}", "home_score": 110, "away_score": 100,
                    "start_time": day_iso, "players": {},
                }
                text = json.dumps(payload, sort_keys=True, ensure_ascii=False)
                digest = hashlib.sha256(text.encode()).hexdigest()
                cur = conn.execute(
                    """INSERT INTO result_evidence
                       (match_key, source, game_id, observed_at, captured_at, payload_sha256,
                        identity_json, payload_json)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (mkey, source, f"{mkey}-{source}", _iso(FIXED_NOW - timedelta(hours=1)),
                     _iso(FIXED_NOW - timedelta(hours=1)), digest,
                     json.dumps({"match_key": mkey, "source": source, "game_id": f"{mkey}-{source}"}, sort_keys=True),
                     text),
                )
                evidence_payloads[source] = (text, digest)
                evidence_ids[source] = int(cur.lastrowid)
                evidence_meta[source] = {
                    "evidence_id": int(cur.lastrowid), "digest": digest,
                    "observed_at": _iso(FIXED_NOW - timedelta(hours=1)),
                }
            canonical_text, canonical_digest = evidence_payloads["NBA"]
            sources_json = json.dumps(evidence_meta, sort_keys=True, ensure_ascii=False)
            columns = {r[1] for r in conn.execute("PRAGMA table_info(result_games)").fetchall()}
            if "sources_json" in columns:
                conn.execute(
                    """INSERT OR REPLACE INTO result_games
                       (match_key, payload_json, digest, first_seen, checked_at, confirmed, state, reason,
                        sources_json, confirmed_at, review_reason)
                       VALUES (?, ?, ?, ?, ?, 1, 'confirmed', 'Final verificado por acuerdo independiente NBA y ESPN',
                               ?, ?, NULL)""",
                    (mkey, canonical_text, canonical_digest, _iso(FIXED_NOW - timedelta(hours=1)),
                     _iso(FIXED_NOW - timedelta(hours=1)), sources_json,
                     _iso(FIXED_NOW - timedelta(hours=1))),
                )
            else:
                conn.execute(
                    """INSERT OR REPLACE INTO result_games
                       (match_key, payload_json, digest, first_seen, checked_at, confirmed, state, reason)
                       VALUES (?, ?, ?, ?, ?, 1, 'confirmed', 'Final verificado')""",
                    (mkey, canonical_text, canonical_digest, _iso(FIXED_NOW - timedelta(hours=1)),
                     _iso(FIXED_NOW - timedelta(hours=1))),
                )

        def add_prediction(
            *,
            day_idx: int,
            player_suffix: str,
            side: str,
            side_y: float,
            result: str | None,
            actual_value: float | None,
            line: float = 10.5,
            p_model: float = 0.55,
            projection: float = 16.0,
            std: float = 4.0,
            outcome_key_override: str | None = None,
            issued_at_override: str | None = None,
            match_key_override: str | None = None,
            omit_projection: bool = False,
        ) -> str:
            day_dt = day_dates[day_idx]
            day = day_dt.date().isoformat()
            mkey = match_key_override or f"BOS_vs_LAL_{day}"
            start = day_dt.replace(hour=23, minute=0, second=0, microsecond=0)
            issued_dt = base_issued + timedelta(days=day_idx)
            issued_text = issued_at_override or _iso(issued_dt)
            player = f"Player {side} {day_idx} {player_suffix}".strip()
            player_key = f"player_{side}_{day_idx}_{player_suffix}".strip()
            outcome_key = outcome_key_override or json.dumps(
                [mkey, player_key.lower(), MARKET, float(line)], sort_keys=True, ensure_ascii=False,
            )
            is_one_sided = bool(no_m0_one_sided or (one_sided_under and side == "under"))
            payload = {
                "kind": "prop", "player": player, "market": ms.MARKET_LABELS_ES[MARKET],
                "market_code": MARKET, "side": side, "line": float(line), "line_label": f"{line:g}",
                "odds": 1.9, "bookmaker": "BetPlay", "match_key": mkey,
                "match_name": "LAL @ BOS", "start_time": _iso(start),
                "model_probability": float(p_model), "market_probability": 0.5,
                "stats_prob_pct": 50.0, "est_prob_pct": float(p_model) * 100.0,
                "push_probability": 0.0, "push_prob_pct": 0.0,
                "projection": float(projection), "base_projection": float(projection),
                "std": float(std), "std_n": 20.0, "expected_minutes": 30.0,
                "rate_per_min": 0.5, "projection_method": "minutes_x_rate",
                "stat_weight": 0.8, "market_style": "one_sided" if is_one_sided else "two_way",
                "devig_method": "unpaired_implied_anchor" if is_one_sided else "power",
                "market_vig_pct": 0.0 if is_one_sided else 4.0,
                "distribution": "truncated_normal", "tier": "B",
                "signal_status": "PAPER_SIGNAL", "needs_review": True, "bettable": False,
                "issued_at": issued_text, "model_version": config.VERSION,
                "model_fingerprint": fp, "data_snapshot_id": snapshots["colombia_raw_provider"][0],
                "warnings": [],
            }
            if omit_projection:
                payload.pop("projection", None)
                payload.pop("base_projection", None)
            ident = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()
            payload_text = json.dumps(payload, ensure_ascii=False, default=str)
            conn.execute(
                """INSERT INTO predictions
                   (id, issued_at, start_time, model_version, model_fingerprint, outcome_key,
                    match_key, player_key, market, side, line, bookmaker, odds, p_model,
                    p_market, p_push, eligible, payload_json, data_snapshot_id, experiment_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)""",
                (ident, issued_text, _iso(start), config.VERSION, fp, outcome_key,
                 mkey, player_key, MARKET, side, float(line), "BetPlay", 1.9, float(p_model),
                 0.5 if not is_one_sided else 0.501, 0.0, 1 if side_y else 0,
                 payload_text, snapshots["colombia_raw_provider"][0]),
            )
            if not no_lineage:
                for role in REQUIRED_ROLES:
                    sid, digest = snapshots[role]
                    conn.execute(
                        """INSERT OR IGNORE INTO prediction_lineage
                           (prediction_id, snapshot_id, role, snapshot_kind, provider, captured_at,
                            issued_at, transformation, model_fingerprint, payload_sha256, metadata_json)
                           VALUES (?, ?, ?, ?, 'fixture', ?, ?, 'fixture', ?, ?, '{}')""",
                        (ident, sid, role, ROLE_KINDS[role], captured, issued_text, fp, digest),
                    )
            if result is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO prediction_results(prediction_id, actual_value, result, settled_at, source) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (ident, float(actual_value or 0.0), result, _iso(FIXED_NOW - timedelta(hours=1)), "NBA"),
                )
            prediction_ids.append(ident)
            if mkey not in match_keys:
                match_keys.append(mkey)
            return ident

        for idx in range(days):
            day = day_dates[idx].date().isoformat()
            mkey = f"BOS_vs_LAL_{day}"
            is_holdout = day in holdout_days
            is_flip = is_holdout and holdout_mode == "flip"
            pending = holdout_mode == "pending" and is_holdout
            result_over = ("LOST" if is_flip else "WON")
            result_under = ("WON" if is_flip else "LOST")
            p_over = 0.50 if served_strong else 0.55
            p_under = 0.50 if served_strong else 0.45
            add_prediction(
                day_idx=idx, player_suffix="over", side="over", side_y=1.0,
                result=None if pending else result_over, actual_value=None if pending else 16.0,
                p_model=p_over,
                omit_projection=bool(omit_projection_val and day == first_val_day),
            )
            add_prediction(
                day_idx=idx, player_suffix="under", side="under", side_y=0.0,
                result=None if pending else result_under, actual_value=None if pending else 16.0,
                p_model=p_under,
            )
            if not pending:
                insert_evidence_and_game(mkey, _iso(day_dates[idx].replace(hour=23)), 16.0, result_over, result_under)
            if push_row and idx == 0:
                add_prediction(
                    day_idx=idx, player_suffix="push", side="over", side_y=0.0,
                    result="VOID", actual_value=10.0, line=10.0, p_model=0.55,
                )
            if duplicate_row and idx == 2:
                add_prediction(
                    day_idx=idx, player_suffix="over", side="over", side_y=1.0,
                    result=result_over, actual_value=16.0, p_model=p_over,
                    outcome_key_override=json.dumps(
                        [mkey, f"player_over_{idx}_{'over'}".lower(), MARKET, 10.5],
                        sort_keys=True, ensure_ascii=False,
                    ),
                    issued_at_override=_iso(base_issued + timedelta(days=idx, hours=1)),
                )
        register_provenance_rows(
            conn, set_id="fixture_diagnostic_predictions", row_type="prediction",
            population="diagnostic", row_ids=prediction_ids, registered_at=captured,
        )
    return path, {"prediction_ids": prediction_ids, "match_keys": match_keys, "fp": fp, "days": day_dates, "holdout_days": holdout_days}


def _evaluate(db_path: Path, out_dir: Path, **kwargs):
    return ms.evaluate_market_selection(
        db_path,
        output_dir=out_dir,
        now=FIXED_NOW,
        bootstrap_samples=kwargs.pop("bootstrap_samples", 150),
        seed=430,
        n_bins=10,
        **kwargs,
    )


def test_selection_requires_calibration_and_optimization_guards():
    rows = [{"p_model": 0.4 + (i % 5) * 0.05, "y": i % 2} for i in range(60)]
    cal_train = ms.fit_platt_calibrator(rows, selection_split="train")
    assert cal_train["available"] is True
    with pytest.raises(ValueError, match="holdout"):
        ms.fit_platt_calibrator(rows, selection_split="test")
    assert ms.require_selection_split("val") == "val"
    with pytest.raises(ValueError, match="holdout"):
        ms.require_selection_split("test")


def test_changing_test_rows_does_not_change_selection_or_pre_test_calibration(tmp_path):
    # Same training/validation, flipped holdout outcomes.
    db_normal, _ = _fixture_db(tmp_path / "normal", holdout_mode="normal")
    db_flip, _ = _fixture_db(tmp_path / "flip", holdout_mode="flip")
    a = _evaluate(db_normal, tmp_path / "normal" / "eval")
    b = _evaluate(db_flip, tmp_path / "flip" / "eval")
    ma = a["markets"][MARKET]
    mb = b["markets"][MARKET]
    assert ma["decision"]["candidate_id"] is not None
    assert ma["decision"]["status"] == "candidato_confirmado_evaluacion_reservada_elegible_promocion"
    assert mb["decision"]["status"] != ma["decision"]["status"]
    assert ma["decision"]["incumbent_retained"] is False
    assert mb["decision"]["incumbent_retained"] is True
    assert ma["aliases"] == mb["aliases"]
    assert ma["splits"] == mb["splits"]
    assert ma["calibration"]["platt_train_fit"] == mb["calibration"]["platt_train_fit"]
    assert ma["calibration"]["holdout_fit"] == mb["calibration"]["holdout_fit"]
    assert ma["validation"]["candidates"].keys() == mb["validation"]["candidates"].keys()
    for cand in ma["validation"]["candidates"]:
        assert ma["validation"]["candidates"][cand]["selection_eligibility"] == mb["validation"]["candidates"][cand]["selection_eligibility"]
        assert ma["validation"]["candidates"][cand]["paired_differences"] == mb["validation"]["candidates"][cand]["paired_differences"]
    assert ma["metrics"]["holdout"] != mb["metrics"]["holdout"]


def test_paired_population_and_coverage_loss_are_explicit(tmp_path):
    db_path, info = _fixture_db(tmp_path / "coverage", omit_projection_val=True)
    art = _evaluate(db_path, tmp_path / "coverage" / "eval")
    market = art["markets"][MARKET]
    # Incumbent/M0/Platt cover all validation rows; distribution candidates miss the
    # row emitted without frozen projection and report the coverage loss explicitly.
    served_n = market["metrics"]["validation"]["served"]["n"]
    candidates = market["validation"]["candidates"]
    assert candidates
    assert served_n == 8
    for cand, block in candidates.items():
        assert block["paired_n"] <= served_n
        assert block["coverage_pct"] <= 100.0
        if cand in ms.DIST_CANDIDATES and cand in candidates:
            assert block["paired_n"] < served_n
        if cand == "platt":
            assert block["paired_n"] == served_n
    assert market["eligibility"]["exclusions"] if "exclusions" in market["eligibility"] else True


def test_duplicates_do_not_inflate_sample(tmp_path):
    db_base, _ = _fixture_db(tmp_path / "base")
    db_dup, _ = _fixture_db(tmp_path / "dup", duplicate_row=True)
    a = _evaluate(db_base, tmp_path / "base" / "eval")
    b = _evaluate(db_dup, tmp_path / "dup" / "eval")
    ea = a["markets"][MARKET]["eligibility"]
    eb = b["markets"][MARKET]["eligibility"]
    assert eb["base_eligible_rows"] == ea["base_eligible_rows"]
    assert eb["funnel"].get("duplicate_outcome_key_excluded", 0) == 1
    assert b["markets"][MARKET]["decision"]["status"] == a["markets"][MARKET]["decision"]["status"]
    assert b["markets"][MARKET]["validation"]["candidates"] == a["markets"][MARKET]["validation"]["candidates"]


def test_invalidations_and_unverified_results_are_excluded(tmp_path):
    db_path, info = _fixture_db(tmp_path / "invalidation")
    inv_id = info["prediction_ids"][0]
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            """INSERT INTO prediction_invalidations
               (target_type, target_id, invalidated_at, reason, policy, evidence_json, actor, model_fingerprint)
               VALUES ('prediction', ?, ?, 'fixture', 'phase19_test', '{}', 'test', ?)""",
            (inv_id, _iso(FIXED_NOW), info["fp"]),
        )
    art = _evaluate(db_path, tmp_path / "invalidation" / "eval")
    elig = art["markets"][MARKET]["eligibility"]
    assert elig["funnel"].get("invalidated", 0) == 1
    assert elig["base_eligible_rows"] == 39  # 40 base rows - 1 invalidated
    conn_check = sqlite3.connect(str(db_path))
    try:
        assert inv_id in invalidated_ids(conn_check, "prediction")
    finally:
        conn_check.close()

    # Missing independent ESPN evidence makes results unverified and excluded from metrics.
    bad_day = info["days"][1].date().isoformat()
    db_bad, _ = _fixture_db(tmp_path / "unverified", remove_espn_evidence_match=f"BOS_vs_LAL_{bad_day}")
    bad = _evaluate(db_bad, tmp_path / "unverified" / "eval")
    elig_bad = bad["markets"][MARKET]["eligibility"]
    assert elig_bad["funnel"].get("unverified_result_r8", 0) == 2
    assert elig_bad["resolved_rows"] == 38
    assert (
        bad["markets"][MARKET]["metrics"]["validation"]["served"]["n"]
        == bad["markets"][MARKET]["splits"]["val"]["resolved_rows"]
    )


def test_missing_lineage_all_rows_invalid_comparison_and_partial_reports(tmp_path):
    db_all, _ = _fixture_db(tmp_path / "nolineage", no_lineage=True)
    art = _evaluate(db_all, tmp_path / "nolineage" / "eval")
    decision = art["markets"][MARKET]["decision"]
    assert decision["status"] == "comparacion_invalida_calidad_linaje"
    assert decision["incumbent_retained"] is True
    assert art["markets"][MARKET]["eligibility"]["funnel"].get("lineage_incomplete", 0) == 40

    # A single prediction with missing lineage in an otherwise valid fixture is excluded;
    # the comparison remains valid on the rest.
    db_part, _ = _fixture_db(tmp_path / "partial")
    with sqlite3.connect(str(db_part)) as conn:
        target = conn.execute("SELECT id FROM predictions ORDER BY issued_at, id LIMIT 1").fetchone()[0]
        conn.execute("DROP TRIGGER IF EXISTS prediction_lineage_no_delete")
        conn.execute("DELETE FROM prediction_lineage WHERE prediction_id=?", (target,))
    part = _evaluate(db_part, tmp_path / "partial" / "eval")
    assert part["markets"][MARKET]["eligibility"]["funnel"].get("lineage_incomplete", 0) == 1
    assert part["markets"][MARKET]["eligibility"]["base_eligible_rows"] == 39
    assert part["markets"][MARKET]["decision"]["status"] in ms.STATUS_LABELS


def test_push_and_conditional_probability_space(tmp_path):
    raw, err = ms.candidate_raw_probabilities(
        {"projection": 16.0, "std": 4.0, "std_n": 20.0},
        side="over", line=10.0,
    )
    assert err is None
    poisson = raw["poisson"]
    assert 0.0 < poisson["p_push"] < 1.0
    assert 0.0 < poisson["p_cond"] < 1.0
    assert poisson["p_uncond_reference"] == pytest.approx(poisson["p_cond"] * (1.0 - poisson["p_push"]))
    db_path, info = _fixture_db(tmp_path / "push", push_row=True)
    art = _evaluate(db_path, tmp_path / "push" / "eval")
    market = art["markets"][MARKET]
    assert market["eligibility"]["push_void_rows"] >= 1
    assert market["metrics"]["validation"]["served"]["metrics"]["probability_space"] == "conditional_on_no_push"
    # The verified VOID row is counted as push but never enters binary WON/LOST metrics.
    assert market["eligibility"]["resolved_rows"] == 40
    assert market["eligibility"]["base_eligible_rows"] == 41
    assert market["metrics"]["validation"]["served"]["metrics"]["n"] <= 16
    assert art["policy"]["probability_space"] == "conditional_on_no_push"


def test_insufficient_evidence_keeps_incumbent_and_explains_missing(tmp_path):
    # Single day with pending/absent results: no three chronological blocks.
    db_path, _ = _fixture_db(tmp_path / "one_day", days=1, holdout_mode="pending")
    # days=1 -> all days are holdout per _split_days; ensure no results for all rows.
    art = _evaluate(db_path, tmp_path / "one_day" / "eval")
    market = art["markets"][MARKET]
    assert market["decision"]["status"] == "evidencia_insuficiente"
    assert market["decision"]["incumbent_retained"] is True
    assert market["decision"]["missing"]
    assert market["holdout_state"]["consulted"] is False
    assert art["summary"]["synthetic_lines_used_in_decision"] is False
    assert art["summary"]["decision_counts"]["evidencia_insuficiente"] == len(ms.MARKETS)


def test_pending_holdout_gives_pending_confirmation_without_consulting_holdout(tmp_path):
    db_path, _ = _fixture_db(tmp_path / "pending", holdout_mode="pending")
    art = _evaluate(db_path, tmp_path / "pending" / "eval")
    market = art["markets"][MARKET]
    assert market["decision"]["status"] == "candidato_superior_validacion_pendiente_confirmacion"
    assert market["decision"]["candidate_id"] is not None
    assert market["holdout_state"]["consulted"] is False
    assert market["promotion_proposal"]["status"] == "pending_confirmation"
    assert market["promotion_proposal"]["eligible"] is False


def test_incumbent_retained_when_challengers_do_not_beat_validation(tmp_path):
    db_path, _ = _fixture_db(tmp_path / "strong", served_strong=True)
    art = _evaluate(db_path, tmp_path / "strong" / "eval")
    market = art["markets"][MARKET]
    assert market["decision"]["status"] == "conservar_modelo_vigente"
    assert market["decision"]["incumbent_retained"] is True
    assert market["decision"]["promotion_eligible"] is False
    assert market["holdout_state"]["consulted"] is False


def test_identical_inputs_reproduce_decision_and_holdout_reuse_ledger(tmp_path):
    db_path, _ = _fixture_db(tmp_path / "repeat")
    out = tmp_path / "repeat" / "eval"
    out.mkdir(parents=True, exist_ok=True)
    legacy_ledger = {"schema_version": "market_selection_holdout_ledger_v1", "consulted": {"v1-window": {"consulted_at": "2026-12-01T00:00:00+00:00"}}}
    legacy_text = json.dumps(legacy_ledger, sort_keys=True)
    (out / ms.LEGACY_HOLDOUT_LEDGER_FILENAME).write_text(legacy_text, encoding="utf-8")
    first = _evaluate(db_path, out)
    second = _evaluate(db_path, out)
    entry1 = first["markets"][MARKET]
    entry2 = second["markets"][MARKET]
    assert entry1["decision"]["status"] == entry2["decision"]["status"] == "candidato_confirmado_evaluacion_reservada_elegible_promocion"
    assert entry1["decision"]["candidate_id"] == entry2["decision"]["candidate_id"]
    assert entry1["validation"]["candidates"] == entry2["validation"]["candidates"]
    assert entry1["calibration"]["platt_train_fit"] == entry2["calibration"]["platt_train_fit"]
    assert entry1["calibration"]["holdout_fit"] == entry2["calibration"]["holdout_fit"]
    assert entry1["holdout"]["paired"] == entry2["holdout"]["paired"]
    assert entry1["holdout_state"]["reused_archived_result"] is False
    assert entry2["holdout_state"]["reused_archived_result"] is True
    assert entry2["holdout_state"]["consulted"] is True
    # Fresh output dir with same data yields same decision deterministically.
    third = _evaluate(db_path, tmp_path / "repeat" / "eval2")
    assert third["markets"][MARKET]["decision"]["status"] == entry1["decision"]["status"]
    assert third["markets"][MARKET]["decision"]["candidate_id"] == entry1["decision"]["candidate_id"]
    assert third["run_id"] == first["run_id"]
    ledger = json.loads((out / ms.HOLDOUT_LEDGER_FILENAME).read_text(encoding="utf-8"))
    assert ledger["schema_version"] == ms.LEDGER_SCHEMA_VERSION
    assert ledger["consulted"]
    proposals = json.loads((out / ms.PROMOTION_REGISTRY_FILENAME).read_text(encoding="utf-8"))
    assert proposals["proposals"]
    assert all(p["status"] in ("pending_confirmation", "ready_for_separate_promotion") for p in proposals["proposals"])
    assert first["identity"]["policy_version"] == ms.POLICY_VERSION == "market_selection_policy_v2"
    assert first["identity"]["policy_definition_sha256"] == ms.policy_definition_sha256()
    assert first["identity"]["policy_definition_sha256"] != ms.LEGACY_POLICY_DEFINITION_SHA256
    assert first["policy"]["policy_lineage"]["supersedes"] == ms.LEGACY_POLICY_VERSION
    # v1 ledger preserved verbatim and not reused as v2 ledger.
    assert (out / ms.LEGACY_HOLDOUT_LEDGER_FILENAME).read_text(encoding="utf-8") == legacy_text
    assert second["summary"]["prior_holdout_consultations"]["legacy_v1_ledger_present"] is True
    assert second["summary"]["prior_holdout_consultations"]["legacy_v1_consulted_windows"] == 1
    assert second["summary"]["prior_holdout_consultations"]["previous_consulted_windows"] >= 1


def test_evaluating_candidates_does_not_change_model_weights_trial_bets_or_db(tmp_path):
    db_path, info = _fixture_db(tmp_path / "nowrite")
    before = {
        "weights": copy.deepcopy(config.MARKET_STAT_WEIGHTS),
        "weight_stats": config.WEIGHT_STATS,
        "fingerprint": model_fingerprint(),
    }
    conn = sqlite3.connect(str(db_path))
    try:
        snap_before = conn.execute("SELECT COUNT(*), COALESCE(MAX(id),0) FROM snapshots").fetchone()
        pred_before = conn.execute("SELECT COUNT(*) FROM predictions").fetchone()[0]
        bets_before = conn.execute("SELECT COUNT(*) FROM bets").fetchone()[0]
        trial_before = dict(zip(["experiment_id", "status", "fingerprint"], conn.execute(
            "SELECT experiment_id, status, fingerprint FROM trial_run WHERE id=1"
        ).fetchone()))
        before_bytes = db_path.read_bytes()
    finally:
        conn.close()
    art = _evaluate(db_path, tmp_path / "nowrite" / "eval")
    assert art["no_model_changes"] is True
    assert config.MARKET_STAT_WEIGHTS == before["weights"]
    assert config.WEIGHT_STATS == before["weight_stats"]
    assert model_fingerprint() == before["fingerprint"]
    assert active_model_registry(object()) is None
    after_bytes = db_path.read_bytes()
    assert after_bytes == before_bytes
    conn = sqlite3.connect(str(db_path))
    try:
        assert conn.execute("SELECT COUNT(*), COALESCE(MAX(id),0) FROM snapshots").fetchone() == snap_before
        assert conn.execute("SELECT COUNT(*) FROM predictions").fetchone()[0] == pred_before
        assert conn.execute("SELECT COUNT(*) FROM bets").fetchone()[0] == bets_before
        trial_after = dict(zip(["experiment_id", "status", "fingerprint"], conn.execute(
            "SELECT experiment_id, status, fingerprint FROM trial_run WHERE id=1"
        ).fetchone()))
        assert trial_after == trial_before
    finally:
        conn.close()


def test_report_distinguishes_real_market_lines_from_synthetic_lines(tmp_path):
    db_path, _ = _fixture_db(tmp_path / "lines")
    art = _evaluate(db_path, tmp_path / "lines" / "eval")
    assert art["policy"]["line_sources"]["synthetic_lines_in_decision"] is False
    assert art["policy"]["line_sources"]["decision_input"].startswith("cuotas y líneas reales")
    assert art["summary"]["synthetic_lines_used_in_decision"] is False
    for market in art["summary"]["markets"]:
        assert market["line_source"] == "real_market_lines_recorded_at_issue"
        assert market["synthetic_lines_used_in_decision"] is False
    assert "líneas sintéticas" in art["policy"]["line_sources"]["synthetic_lines_note"]


def test_lab_flow_matches_served_model_and_excludes_duplicate_alias_candidates(tmp_path):
    catalog = ms.served_model_catalog()
    assert catalog["active_model_registry"].startswith("desconectado")
    assert catalog["markets"]["player_points"]["primary_family"] == "truncated_normal"
    assert catalog["markets"]["player_rebounds"]["primary_family"] == "gamma_poisson"
    assert catalog["markets"]["player_assists"]["primary_family"] == "gamma_poisson"
    assert catalog["markets"]["player_threes"]["primary_family"] == "beta_binomial_3pt"
    for combo in ("player_pra", "player_pr", "player_pa", "player_ra"):
        assert catalog["markets"][combo]["primary_family"] == "empirical_hybrid"
    assert catalog["markets"]["player_points"]["known_aliases"] == ["normal"]
    # Verify production distribution functions really return those families.
    proj_payload = {"projection": 22.0, "std": 5.0}
    raw_points, err = ms.candidate_raw_probabilities(
        {**proj_payload, "std_n": 20.0}, side="over", line=20.5,
    )
    assert err is None
    served_points = over_under_probability_for_test("player_points", 22.0, 5.0, 20.5, None, {"use_bayesian_gp": True})
    assert served_points["family"] == "truncated_normal"
    assert raw_points["normal"]["p_cond"] == pytest.approx(served_points["p_over"])
    db_path, _ = _fixture_db(tmp_path / "labflow")
    art = _evaluate(db_path, tmp_path / "labflow" / "eval")
    market = art["markets"][MARKET]
    assert "normal" in market["aliases"]
    assert "normal" not in market["validation"]["candidates"]
    assert market["served_model"]["probability_source"].startswith("predictions.p_model")
    assert market["decision"]["status"] == "candidato_confirmado_evaluacion_reservada_elegible_promocion"


def over_under_probability_for_test(stat_key, proj, std, line, samples, extra):
    from models.distributions import over_under_probability
    return over_under_probability(stat_key, proj, std, line, samples=samples, extra=extra)


def test_api_market_selection_endpoint_serves_latest_artifact_and_requires_token_for_run(tmp_path, monkeypatch):
    db_path, _ = _fixture_db(tmp_path / "api")
    database = Database(str(db_path))
    app = FastAPI()

    def verify_token(request: Request):
        if request.headers.get("x-api-token") != "test-secret":
            raise HTTPException(status_code=401, detail="Unauthorized")

    research_routes.register_research_routes(
        app, lambda: database, verify_token, threading.Lock(), lambda *a, **k: {"ok": True}
    )
    with TestClient(app) as client:
        response = client.get("/api/analytics/market-selection")
        assert response.status_code == 200
        body = response.json()
        assert body["policy_version"] == ms.POLICY_VERSION
        assert body["policy"]["policy_version"] == ms.POLICY_VERSION
        assert "served_models" in body
        assert body["artifact_available"] is False
        assert body["summary"] is None
        assert client.post("/api/analytics/market-selection/run").status_code == 401
        started = client.post("/api/analytics/market-selection/run", headers={"X-API-Token": "test-secret"})
        assert started.status_code == 202
        # TestClient executes BackgroundTasks before returning; job should be done now.
        after = client.get("/api/analytics/market-selection").json()
        assert after["artifact_available"] is True
        assert after["summary"]["policy_version"] == ms.POLICY_VERSION
        assert len(after["summary"]["markets"]) == len(ms.MARKETS)
        assert after["artifact_matches_current_model"] is True
        assert after["job"]["stage"] == "done"
        assert "sqlite_uri" not in json.dumps(after["summary"]).lower()
        artifact_file = tmp_path / "api" / "market_evaluations" / "latest.json"
        assert artifact_file.exists()
        assert json.loads(artifact_file.read_text(encoding="utf-8"))["no_model_changes"] is True


def test_mutating_future_logs_does_not_change_prior_features_or_frozen_candidate():
    from models.quant_v4 import project_minutes_and_rate
    from models.rotation import dated_logs, recent_form

    dates = [f"2026-12-{d:02d}" for d in range(1, 21)]
    values = [20.0 + (i % 5) for i in range(20)]
    pstat = {
        "player": "Future Test", "team": "BOS", "position": "SF",
        "game_dates": dates, "minutes_logs": [30.0 + (i % 3) for i in range(20)],
        "game_logs": {"player_points": values},
        "min_season": 31.0, "gp": 20, "gp_l10": 10, "gp_l5": 5,
        "l10": {"player_points": 21.0}, "l5": {"player_points": 22.0},
        "season": {"player_points": 21.0}, "min_l10": 31.0, "min_l5": 31.0,
    }
    before = "2026-12-16"
    # Snapshot known before t uses only strictly prior rows (0..14).
    past_pstat = copy.deepcopy(pstat)
    past_pstat["game_dates"] = dates[:15]
    past_pstat["minutes_logs"] = pstat["minutes_logs"][:15]
    past_pstat["game_logs"] = {"player_points": values[:15]}
    proj_before = project_minutes_and_rate(past_pstat, "player_points", 21.0)
    # Mutate only rows on/after t in the full data source.
    mutated = copy.deepcopy(pstat)
    for idx in range(15, 20):
        mutated["minutes_logs"][idx] = 4.0 if idx % 2 else 44.0
        mutated["game_logs"]["player_points"][idx] = 0.0 if idx % 2 else 99.0
    assert dated_logs(mutated, "player_points", before) == dated_logs(pstat, "player_points", before)
    assert recent_form(mutated, "player_points", 20.5, before) == recent_form(pstat, "player_points", 20.5, before)
    # Frozen issue payload reconstruction does not depend on any future log.
    payload = {"projection": proj_before["base_projection"], "std": 4.0, "std_n": 20.0}
    raw_before, _ = ms.candidate_raw_probabilities(payload, side="over", line=20.5)
    raw_after, _ = ms.candidate_raw_probabilities(dict(payload), side="over", line=20.5)
    assert raw_before == raw_after


def test_coverage_by_market_units_and_consistent_copy_metadata(tmp_path):
    db_path, _ = _fixture_db(tmp_path / "coverage_units", holdout_mode="pending")
    copy_meta = {
        "kind": "sqlite3_backup_api_consistent_copy",
        "created_at_utc": "2026-12-18T19:45:00+00:00",
        "sha256": "a" * 64,
        "size_bytes": 4096,
        "integrity_check": "ok",
        "copy_filename": "fixture.copy.sqlite",
        "source_filename": "fixture.sqlite",
        "sqlite_backup_api": True,
    }
    art = ms.evaluate_market_selection(
        db_path, output_dir=tmp_path / "coverage_units" / "eval", now=FIXED_NOW,
        bootstrap_samples=100, seed=430, n_bins=10, copy_metadata=copy_meta,
    )
    summary = art["summary"]
    cov = summary["coverage_by_market"][MARKET]
    # 20 matches x 2 canonical opportunities = 40; all two-way with M0; 32 R8
    # confirmed (24 train + 8 val) and 8 holdout rows still pending.
    assert cov["canonical_opportunities"] == 40
    assert cov["raw_rows_matching_served_fingerprint"] == 40
    assert cov["invalidated_rows"] == 0
    assert cov["duplicate_canonical_excluded_rows"] == 0
    assert cov["m0_two_way_valid_opportunities"] == 40
    assert cov["confirmed_r8_results"] == 32
    assert cov["pending_results"] == 8
    assert cov["base_eligible_opportunities"] == 40
    assert cov["excluded_opportunities_total"] == 0
    assert cov["base_eligible_matches"] == 20
    assert cov["base_eligible_match_days"] == 20
    assert cov["resolved_match_days"] == 16
    assert summary["coverage_definitions"]["units"]
    assert "coverage_by_market" in summary and "coverage_by_market" in art
    assert summary["source_copy"]["sha256"] == "a" * 64
    assert summary["source_database"]["is_consistent_copy"] is True
    assert summary["source_copy"]["created_at_utc"] == "2026-12-18T19:45:00+00:00"
    assert art["source"]["consistent_copy"]["kind"] == "sqlite3_backup_api_consistent_copy"
    assert summary["policy_definition_sha256"] == ms.policy_definition_sha256()
    assert summary["prior_holdout_consultations"]["previous_consulted_windows"] == 0
    # Every market has a coverage entry drawn from the same canonical units.
    assert set(summary["coverage_by_market"]) == set(ms.MARKETS)
    for market in ms.MARKETS:
        c = summary["coverage_by_market"][market]
        assert c["confirmed_r8_results"] <= c["m0_two_way_valid_opportunities"] <= c["canonical_opportunities"]


def test_v2_separates_non_m0_contrasts_from_m0_intersection(tmp_path):
    db_path, _ = _fixture_db(tmp_path / "mixed_m0", one_sided_under=True)
    art = _evaluate(db_path, tmp_path / "mixed_m0" / "eval")
    market = art["markets"][MARKET]
    cov = art["summary"]["coverage_by_market"][MARKET]
    exp = cov["expanded_coverage"]
    assert cov["canonical_opportunities"] == 40
    assert cov["with_m0_two_way_valid_opportunities"] == 20
    assert cov["without_m0_two_way_valid_opportunities"] == 20
    assert cov["base_eligible_opportunities"] == 20
    assert cov["non_m0_eligible_opportunities"] == 40
    assert exp["reconciles"] is True
    assert exp["resolution_by_m0"]["with_m0"]["resuelta_R8_binaria"] == 20
    assert exp["resolution_by_m0"]["without_m0"]["resuelta_R8_binaria"] == 20
    assert exp["resolution_totals"]["resuelta_R8_binaria"] == 40
    assert exp["pending_causes_totals"] == {"error": 0, "discrepancia": 0, "ausencia_evidencia": 0, "otra_causa": 0}
    nm = market["non_m0_contrasts"]
    assert nm["status"] == "contrastes_sin_m0_disponibles"
    assert nm["holdout_consulted"] is False
    assert nm["counts"]["eligible_rows"] == 40
    assert nm["counts"]["eligible_with_m0"] == 20
    assert nm["counts"]["eligible_without_m0"] == 20
    assert nm["counts"]["resolved_rows"] == 40
    assert nm["counts"]["resolved_without_m0"] == 20
    assert nm["counts"]["validation_resolved_rows"] == 8
    # Platt calibration and component contrasts use all validation rows (with and without M0).
    assert nm["contrasts"]["served_vs_platt"]["paired_n"] == 8
    assert nm["contrasts"]["served_vs_current_stat"]["paired_n"] == 8
    assert nm["contrasts"]["served_vs_platt"]["m0_required_for_this_contrast"] is False
    # Raw distribution alternatives are compared against current_stat on all validation rows.
    for cid in ("poisson", "negative_binomial", "gamma_poisson"):
        block = nm["contrasts"][f"raw_{cid}_vs_current_stat"]
        assert block["paired_n"] == 8, cid
        assert block["m0_required_for_this_contrast"] is False
        assert block["used_for_final_promotion"] is False
    assert "raw_normal_vs_current_stat" not in nm["contrasts"]  # alias of served Normal truncada
    # Decision path remains on the M0-valid intersection (20 rows).
    assert market["eligibility"]["base_eligible_rows"] == 20
    assert market["eligibility"]["resolved_rows"] == 20
    assert market["decision"]["status"] in ms.STATUS_LABELS


def test_v2_zero_m0_population_reports_non_m0_contrasts_without_promoting(tmp_path):
    db_path, _ = _fixture_db(tmp_path / "zero_m0", no_m0_one_sided=True)
    art = _evaluate(db_path, tmp_path / "zero_m0" / "eval")
    market = art["markets"][MARKET]
    cov = art["summary"]["coverage_by_market"][MARKET]
    exp = cov["expanded_coverage"]
    assert cov["canonical_opportunities"] == 40
    assert cov["with_m0_two_way_valid_opportunities"] == 0
    assert cov["without_m0_two_way_valid_opportunities"] == 40
    assert cov["base_eligible_opportunities"] == 0
    assert cov["non_m0_eligible_opportunities"] == 40
    assert cov["confirmed_r8_results"] == 0  # legacy field on M0 base
    assert exp["reconciles"] is True
    assert exp["resolution_by_m0"]["with_m0"]["resuelta_R8_binaria"] == 0
    assert exp["resolution_by_m0"]["without_m0"]["resuelta_R8_binaria"] == 40
    assert exp["resolution_totals"]["resuelta_R8_binaria"] == 40
    # The non-M0 contrast is evaluated rather than hidden by the M0 filter.
    nm = market["non_m0_contrasts"]
    assert nm["status"] == "contrastes_sin_m0_disponibles"
    assert nm["counts"]["eligible_rows"] == 40
    assert nm["counts"]["resolved_rows"] == 40
    assert nm["counts"]["resolved_without_m0"] == 40
    assert nm["contrasts"]["served_vs_platt"]["paired_n"] == 8
    assert nm["contrasts"]["raw_poisson_vs_current_stat"]["paired_n"] == 8
    assert nm["walk_forward_platt_fits"]
    assert nm["holdout_consulted"] is False
    # No M0/final-blend population => no promotion decision; incumbent retained.
    assert market["decision"]["status"] == "evidencia_insuficiente"
    assert market["decision"]["incumbent_retained"] is True
    assert market["decision"]["promotion_eligible"] is False
    assert market["holdout_state"]["consulted"] is False


def test_v2_non_m0_contrasts_do_not_fabricate_metrics_without_three_blocks(tmp_path):
    db_path, _ = _fixture_db(tmp_path / "few_days", days=2, no_m0_one_sided=True)
    art = _evaluate(db_path, tmp_path / "few_days" / "eval")
    market = art["markets"][MARKET]
    nm = market["non_m0_contrasts"]
    assert nm["status"] == "evidencia_insuficiente"
    assert nm["contrasts"] == {}
    assert nm["missing"]
    assert market["decision"]["status"] == "evidencia_insuficiente"
    assert market["decision"]["incumbent_retained"] is True


def test_candidate_conditional_metrics_use_conditional_space_and_push_flagged():
    # Direct consistency check of helper used by all candidates.
    raw, _ = ms.candidate_raw_probabilities({"projection": 22.0, "std": 5.0, "std_n": 20.0}, side="over", line=21.5)
    assert raw["normal"]["p_push"] == 0.0
    metric = ms.probability_metrics([0.8, 0.2], [1.0, 0.0])
    assert metric["n"] == 2
    assert metric["brier_score"] == pytest.approx(0.04)
    assert metric["probability_space"] == "conditional_on_no_push"
    bins = ms.calibration_bins([0.05, 0.95], [0.0, 1.0], n_bins=10)
    assert len(bins) == 10
    assert bins[0]["n"] == 1 and bins[-1]["n"] == 1
