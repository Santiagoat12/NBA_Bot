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
    # Same training/validation, flipped holdout outcomes: v3 closes holdout
    # performance, so the entire exploratory result must be identical.
    db_normal, _ = _fixture_db(tmp_path / "normal", holdout_mode="normal")
    db_flip, _ = _fixture_db(tmp_path / "flip", holdout_mode="flip")
    a = _evaluate(db_normal, tmp_path / "normal" / "eval")
    b = _evaluate(db_flip, tmp_path / "flip" / "eval")
    ma = a["markets"][MARKET]
    mb = b["markets"][MARKET]
    assert ma["decision"]["candidate_id"] is not None
    assert ma["decision"]["status"] == "candidato_superior_validacion_exploratorio"
    assert mb["decision"]["status"] == ma["decision"]["status"]
    assert ma["decision"]["comparison_label"] == "exploratorio"
    assert ma["decision"]["promotion_eligible"] is False
    assert ma["decision"]["incumbent_retained"] is True
    assert ma["aliases"] == mb["aliases"]
    assert ma["splits"] == mb["splits"]
    assert ma["calibration"]["platt_train_fit"] == mb["calibration"]["platt_train_fit"]
    assert ma["calibration"]["holdout_fit"] is None and mb["calibration"]["holdout_fit"] is None
    assert ma["validation"]["candidates"].keys() == mb["validation"]["candidates"].keys()
    for cand in ma["validation"]["candidates"]:
        assert ma["validation"]["candidates"][cand]["selection_eligibility"] == mb["validation"]["candidates"][cand]["selection_eligibility"]
        assert ma["validation"]["candidates"][cand]["paired_differences"] == mb["validation"]["candidates"][cand]["paired_differences"]
    assert ma["metrics"] == mb["metrics"]
    assert "holdout" not in ma["metrics"]
    assert ma["projection_metrics"]["holdout"] == {
        "status": "withheld", "metrics_computed": False,
        "reason": "holdout_performance_disabled_phase19_closure_b",
    }
    assert ma["holdout_state"]["consulted"] is False
    assert a["holdout_consulted"] is False
    out_dir = tmp_path / "normal" / "eval"
    assert not (out_dir / ms.HOLDOUT_LEDGER_FILENAME).exists()
    assert not (out_dir / ms.PROMOTION_REGISTRY_FILENAME).exists()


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
    assert market["decision"]["status"] == "candidato_superior_validacion_exploratorio"
    assert market["decision"]["candidate_id"] is not None
    assert market["decision"]["comparison_label"] == "exploratorio"
    assert market["decision"]["promotion_eligible"] is False
    assert market["holdout_state"]["consulted"] is False
    assert market["promotion_proposal"]["status"] == "none"
    assert market["promotion_proposal"]["eligible"] is False
    assert not (tmp_path / "pending" / "eval" / ms.HOLDOUT_LEDGER_FILENAME).exists()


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
    assert entry1["decision"]["status"] == entry2["decision"]["status"] == "candidato_superior_validacion_exploratorio"
    assert entry1["decision"]["candidate_id"] == entry2["decision"]["candidate_id"]
    assert entry1["decision"]["comparison_label"] == "exploratorio"
    assert entry1["validation"]["candidates"] == entry2["validation"]["candidates"]
    assert entry1["calibration"]["platt_train_fit"] == entry2["calibration"]["platt_train_fit"]
    assert entry1["calibration"]["holdout_fit"] == entry2["calibration"]["holdout_fit"] is None
    assert entry1["holdout"]["paired"] is None and entry2["holdout"]["paired"] is None
    assert entry1["holdout_state"]["consulted"] is False
    assert entry2["holdout_state"]["consulted"] is False
    assert entry1["holdout_state"]["reused_archived_result"] is False
    # Fresh output dir with same data yields same decision deterministically.
    third = _evaluate(db_path, tmp_path / "repeat" / "eval2")
    assert third["markets"][MARKET]["decision"]["status"] == entry1["decision"]["status"]
    assert third["markets"][MARKET]["decision"]["candidate_id"] == entry1["decision"]["candidate_id"]
    assert third["run_id"] == first["run_id"]
    # v3 never writes ledgers/proposals while confirmation is disabled.
    assert not (out / ms.HOLDOUT_LEDGER_FILENAME).exists()
    assert not (out / ms.PROMOTION_REGISTRY_FILENAME).exists()
    assert first["identity"]["policy_version"] == ms.POLICY_VERSION == "market_selection_policy_v3"
    assert first["identity"]["policy_definition_sha256"] == ms.policy_definition_sha256()
    assert first["identity"]["policy_definition_sha256"] != ms.PREVIOUS_POLICY_DEFINITION_SHA256
    assert first["identity"]["policy_definition_sha256"] != ms.LEGACY_POLICY_DEFINITION_SHA256
    assert first["policy"]["policy_lineage"]["supersedes"] == ms.PREVIOUS_POLICY_VERSION
    # v1 ledger preserved verbatim; its undated hash entry is reported as an
    # indeterminate inherited consumption, never as zero consultations.
    assert (out / ms.LEGACY_HOLDOUT_LEDGER_FILENAME).read_text(encoding="utf-8") == legacy_text
    prior = second["summary"]["prior_holdout_consultations"]
    assert prior["legacy_v1_ledger_present"] is True
    assert prior["legacy_v1_consulted_windows"] == 1
    assert prior["previous_consulted_windows"] == 1
    assert prior["recovered_consumptions"] == 0
    assert prior["indeterminate_consumptions"] == 1
    assert second["summary"]["confirmatory_protocol"]["status"] == "blocked"
    assert second["summary"]["confirmatory_protocol"]["operational"] is False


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
    assert market["decision"]["status"] == "candidato_superior_validacion_exploratorio"
    assert market["decision"]["promotion_eligible"] is False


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


# ---------------------------------------------------------------------------
# Cierre B — Parte I (evaluador, protocolo v3 y observaciones)
# ---------------------------------------------------------------------------

def test_i1_no_write_mode_does_not_write_artifacts_ledger_or_registry(tmp_path):
    db_path, _ = _fixture_db(tmp_path / "i1")
    out = tmp_path / "i1" / "inspect"
    out.mkdir(parents=True)
    v1_sentinel = b'{"schema_version":"market_selection_holdout_ledger_v1","consulted":{"keep":"me"}}\n'
    v2_sentinel = b'{"schema_version":"market_selection_holdout_ledger_v2","consulted":{"keep":"me"}}\n'
    (out / ms.LEGACY_HOLDOUT_LEDGER_FILENAME).write_bytes(v1_sentinel)
    (out / ms.PREVIOUS_HOLDOUT_LEDGER_FILENAME).write_bytes(v2_sentinel)
    artifact = ms.evaluate_market_selection(
        db_path, output_dir=out, now=FIXED_NOW, bootstrap_samples=80, seed=430, n_bins=10, persist=False
    )
    assert artifact["holdout_consulted"] is False
    assert artifact["summary"]["persist"] is False
    assert (out / ms.LEGACY_HOLDOUT_LEDGER_FILENAME).read_bytes() == v1_sentinel
    assert (out / ms.PREVIOUS_HOLDOUT_LEDGER_FILENAME).read_bytes() == v2_sentinel
    assert not (out / "latest.json").exists()
    assert not (out / "runs").exists()
    assert not (out / ms.HOLDOUT_LEDGER_FILENAME).exists()
    assert not (out / ms.PROMOTION_REGISTRY_FILENAME).exists()


def test_i2_shared_split_legacy_consumption_recovery_and_indeterminate_block(tmp_path):
    db_path, info = _fixture_db(tmp_path / "i2")
    art = _evaluate(db_path, tmp_path / "i2" / "eval")
    tc = art["time_cuts"]
    assert tc["split_method"] == "shared_chronological_match_day_blocks_60_20_20"
    assert tc["shared_split_days"]["train"] and tc["shared_split_days"]["val"] and tc["shared_split_days"]["holdout"]
    for market in ms.MARKETS:
        entry = art["markets"][market]
        assert entry["time_cuts"]["train"]["days"] == tc["shared_split_days"]["train"]
        assert entry["time_cuts"]["val"]["days"] == tc["shared_split_days"]["val"]
        assert entry["time_cuts"]["holdout"]["days"] == tc["shared_split_days"]["holdout"]
        assert entry["non_m0_contrasts"]["time_cuts"]["train"]["days"] == tc["shared_split_days"]["train"]
        assert entry["non_m0_contrasts"]["time_cuts"]["val"]["days"] == tc["shared_split_days"]["val"]
        assert entry["non_m0_contrasts"]["time_cuts"]["holdout"]["days"] == tc["shared_split_days"]["holdout"]
        assert entry["non_m0_contrasts"]["split_method"] == "shared_chronological_match_day_blocks_60_20_20"

    # Recover v1/v2 consumptions when artifacts expose split dates; never modify ledgers.
    legacy_out = tmp_path / "i2" / "legacy"
    (legacy_out / "runs").mkdir(parents=True)
    legacy_out.mkdir(parents=True, exist_ok=True)
    def _legacy_artifact(policy_version, window_key, rows_digest, holdout_days):
        return {
            "artifact_schema_version": "market_selection_artifact_v2",
            "run_id": f"legacy-{policy_version}",
            "policy": {"policy_version": policy_version},
            "identity": {"served_model_fingerprint": info["fp"]},
            "markets": {
                MARKET: {
                    "time_cuts": {"holdout": {"days": holdout_days}},
                    "holdout_state": {"window_key": window_key, "rows_digest": rows_digest, "consulted": True},
                }
            },
            "summary": {"markets": []},
        }
    (legacy_out / "runs" / "legacy-v1.json").write_text(json.dumps(_legacy_artifact(
        "market_selection_policy_v1", "v1-window-key", "v1-rows", ["2026-12-16", "2026-12-17"]
    )), encoding="utf-8")
    (legacy_out / "runs" / "legacy-v2.json").write_text(json.dumps(_legacy_artifact(
        "market_selection_policy_v2", "v2-window-key", "v2-rows", ["2026-12-18", "2026-12-19"]
    )), encoding="utf-8")
    v1_text = json.dumps({"schema_version": "market_selection_holdout_ledger_v1", "consulted": {
        "v1-window-key": {"consulted_at": "2026-12-10T00:00:00+00:00", "rows_digest": "v1-rows"}
    }}, sort_keys=True)
    v2_text = json.dumps({"schema_version": "market_selection_holdout_ledger_v2", "consulted": {
        "v2-window-key": {"consulted_at": "2026-12-11T00:00:00+00:00", "rows_digest": "v2-rows"}
    }}, sort_keys=True)
    (legacy_out / ms.LEGACY_HOLDOUT_LEDGER_FILENAME).write_text(v1_text, encoding="utf-8")
    (legacy_out / ms.PREVIOUS_HOLDOUT_LEDGER_FILENAME).write_text(v2_text, encoding="utf-8")
    recovery = ms.recover_holdout_consumptions(legacy_out)
    assert recovery["total_consumptions"] == 2
    assert recovery["recovered_count"] == 2
    assert recovery["indeterminate_count"] == 0
    assert recovery["consumed_dates"] == ["2026-12-16", "2026-12-17", "2026-12-18", "2026-12-19"]
    assert set(recovery["ledgers"]["v1"]["present"] is True for _ in [0]) and recovery["ledgers"]["v1"]["status"] == "read_ok"
    assert recovery["ledgers"]["v2"]["status"] == "read_ok"
    # Evaluation inherits consumptions but writes nothing to v1/v2 and is still blocked.
    evaluated = _evaluate(db_path, legacy_out)
    assert (legacy_out / ms.LEGACY_HOLDOUT_LEDGER_FILENAME).read_text(encoding="utf-8") == v1_text
    assert (legacy_out / ms.PREVIOUS_HOLDOUT_LEDGER_FILENAME).read_text(encoding="utf-8") == v2_text
    assert not (legacy_out / ms.HOLDOUT_LEDGER_FILENAME).exists()
    prior = evaluated["summary"]["prior_holdout_consultations"]
    assert prior["recovered_consumptions"] == 2
    assert prior["indeterminate_consumptions"] == 0
    assert prior["consumed_dates"] == recovery["consumed_dates"]
    # A confirmatory window overlapping consumed dates is blocked; changing
    # candidate/policy/predictor or adding new days does not clear it.
    overlapping_default = ms.confirmatory_window_status(
        window_start_day="2026-12-17", window_end_day="2026-12-19", recovery=recovery,
    )
    overlapping_changed = ms.confirmatory_window_status(
        window_start_day="2026-12-17", window_end_day="2026-12-19", recovery=recovery,
        policy_version="other_policy", candidate_id="platt", predictor_fingerprint="otherfp",
    )
    assert overlapping_default["status"] == "blocked" and overlapping_default["operational"] is False
    assert "ventana_se_solapa_con_fechas_consumidas" in overlapping_default["blocked_reasons"]
    assert overlapping_changed["window_key_independent_of_candidate_and_predictor"] == overlapping_default["window_key_independent_of_candidate_and_predictor"]
    assert "ventana_se_solapa_con_fechas_consumidas" in overlapping_changed["blocked_reasons"]
    # Adding future dataset days never grows/clears the consumed window.
    protocol_more_days = ms.build_confirmatory_protocol(
        legacy_out, window_start_day="2026-12-17", window_end_day="2026-12-19",
        dataset_days=["2026-12-16", "2026-12-17", "2026-12-18", "2026-12-19", "2026-12-25"],
    )
    assert protocol_more_days["status"] == "blocked" and protocol_more_days["window_frozen"] is False
    assert protocol_more_days["window"]["start_day"] == "2026-12-17"
    assert protocol_more_days["window"]["end_day"] == "2026-12-19"
    assert "ventana_se_solapa_con_fechas_consumidas" in protocol_more_days["blocked_reasons"]
    assert protocol_more_days["dataset_days_outside_window_never_added"] is True

    # Undated hash-only ledger entry is INDETERMINATE, not zero consultations, and blocks.
    ind_out = tmp_path / "i2" / "indeterminate"
    ind_out.mkdir(parents=True)
    (ind_out / ms.PREVIOUS_HOLDOUT_LEDGER_FILENAME).write_text(json.dumps({
        "schema_version": "market_selection_holdout_ledger_v2",
        "consulted": {"hash-only-without-artifact": {"consulted_at": "2026-12-12T00:00:00+00:00"}},
    }), encoding="utf-8")
    rec_ind = ms.recover_holdout_consumptions(ind_out)
    assert rec_ind["recovered_count"] == 0
    assert rec_ind["indeterminate_count"] == 1
    assert rec_ind["has_indeterminate"] is True
    assert "consumo_holdout_indeterminado_presente" in rec_ind["blocking_reasons"]
    status_ind = ms.confirmatory_window_status(
        window_start_day="2026-12-25", window_end_day="2026-12-26", recovery=rec_ind,
    )
    assert status_ind["status"] == "blocked"
    assert any("indeterminado" in reason for reason in status_ind["blocked_reasons"])


def test_i3_archived_result_identity_covers_complete_procedure(tmp_path):
    base = dict(
        policy_version="p", policy_definition_sha256="p" * 64, evaluator_code_sha256="e" * 64,
        served_model_fingerprint="f" * 64, effective_config_sha256="c" * 64, market=MARKET,
        candidate_id="platt", calibrator_parameters={"a": 0.1, "b": 1.1},
        train_rows_digest="t" * 64, validation_rows_digest="v" * 64, holdout_rows_digest="h" * 64,
        seed=430, bootstrap_samples=1000, n_bins=10,
    )
    baseline = ms.archived_result_identity(**base)["procedure_identity_sha256"]
    changes = {
        "policy_version": "p2", "policy_definition_sha256": "q" * 64,
        "evaluator_code_sha256": "r" * 64, "served_model_fingerprint": "g" * 64,
        "effective_config_sha256": "d" * 64, "market": "player_rebounds",
        "candidate_id": "poisson", "calibrator_parameters": {"a": 0.2, "b": 1.1},
        "train_rows_digest": "u" * 64, "validation_rows_digest": "w" * 64,
        "holdout_rows_digest": "i" * 64, "seed": 431, "bootstrap_samples": 2000, "n_bins": 20,
    }
    for key, value in changes.items():
        changed = dict(base)
        changed[key] = value
        assert ms.archived_result_identity(**changed)["procedure_identity_sha256"] != baseline, key

    db_normal, _ = _fixture_db(tmp_path / "i3n")
    db_flip, _ = _fixture_db(tmp_path / "i3f", holdout_mode="flip")
    a = _evaluate(db_normal, tmp_path / "i3n" / "eval")
    b = _evaluate(db_flip, tmp_path / "i3f" / "eval")
    ident = a["identity"]
    assert ident["evaluator_code_sha256"] == ident["evaluation_code_sha256"] == ms.evaluation_code_sha256()
    assert ident["predictive_runtime"]["served_model_fingerprint"] == ident["served_model_fingerprint"]
    assert ident["predictive_runtime"]["effective_config_sha256"]
    assert ident["dataset_digest"]
    ma, mb = a["markets"][MARKET], b["markets"][MARKET]
    assert ma["procedure_identity"]["procedure_identity_sha256"] != mb["procedure_identity"]["procedure_identity_sha256"]
    assert ma["procedure_identity"]["holdout_rows_digest"] != mb["procedure_identity"]["holdout_rows_digest"]
    assert ma["procedure_identity"]["validation_rows_digest"] == mb["procedure_identity"]["validation_rows_digest"]
    assert ma["validation"]["candidates"] == mb["validation"]["candidates"]


def test_i3b_fingerprint_exclusions_reported_and_runtime_root_verified(tmp_path):
    db_path, info = _fixture_db(tmp_path / "i3b")
    other_fp = "b" * 64
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT * FROM predictions WHERE market='player_points' ORDER BY issued_at, id LIMIT 1"
        ).fetchone()
        columns = [d[0] for d in conn.execute("SELECT * FROM predictions LIMIT 0").description]
        values = dict(zip(columns, row))
        new_id = "other-fp-row-1"
        values.update({
            "id": new_id, "model_fingerprint": other_fp, "outcome_key": "other-fp-outcome-key",
            "player_key": "other fingerprint player", "side": "under",
        })
        placeholders = ",".join("?" for _ in columns)
        conn.execute(
            f"INSERT INTO predictions ({','.join(columns)}) VALUES ({placeholders})",
            [values[c] for c in columns],
        )
        set_row = conn.execute("SELECT set_id, population, row_type, policy FROM lineage_provenance_sets LIMIT 1").fetchone()
        conn.execute(
            "INSERT OR IGNORE INTO lineage_provenance (row_type, row_id, population, set_id, policy, registered_at) "
            "VALUES ('prediction', ?, ?, ?, ?, ?)",
            (new_id, set_row[1], set_row[0], set_row[3], _iso(FIXED_NOW)),
        )
        conn.commit()
    finally:
        conn.close()
    art = _evaluate(db_path, tmp_path / "i3b" / "eval")
    ex = art["summary"]["fingerprint_exclusions"]
    assert ex["rows"] == 1
    assert ex["by_fingerprint"][other_fp] == 1
    assert ex["by_market"]["player_points"]["rows"] == 1
    assert art["markets"][MARKET]["coverage"]["fingerprint_excluded_rows"] == 1
    assert art["markets"][MARKET]["coverage"]["fingerprint_exclusions"]["by_fingerprint"][other_fp] == 1

    # Runtime-root bootstrap loads config/models/utils from a verified root and
    # records it as the predictive runtime identity.
    import shutil
    import subprocess
    import sys
    root = tmp_path / "runtime_root"
    root.mkdir()
    checkout = Path(__file__).resolve().parents[1]
    shutil.copy2(checkout / "config.py", root / "config.py")
    for folder in ("models", "collectors", "utils", "storage"):
        shutil.copytree(checkout / folder, root / folder)
    with open(root / "models" / "hybrid_engine.py", "a", encoding="utf-8") as handle:
        handle.write("\n# runtime-root-identity-test-marker\n")
    code = (
        "import json, sys\n"
        f"sys.path.insert(0, {str(checkout)!r})\n"
        f"sys.argv = ['market_selection.py', '--runtime-root', {str(root)!r}]\n"
        "from tools import market_selection as ms\n"
        "print(json.dumps({'fp': ms.model_fingerprint(), 'runtime': ms.predictive_runtime_identity()}))\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], cwd=str(root), capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["runtime"]["runtime_root_verified"] is True
    assert Path(payload["runtime"]["config_root"]).resolve() == root.resolve()
    assert payload["runtime"]["served_model_fingerprint"] == payload["fp"]
    from utils.model_identity import model_fingerprint as checkout_fp
    assert payload["fp"] != checkout_fp()


def test_i4_api_uses_consistent_copy_not_live_db(tmp_path, monkeypatch):
    db_path, _ = _fixture_db(tmp_path / "i4")
    database = Database(str(db_path))
    app = FastAPI()
    def verify_token(request: Request):
        if request.headers.get("x-api-token") != "test-secret":
            raise HTTPException(status_code=401, detail="Unauthorized")
    research_routes.register_research_routes(
        app, lambda: database, verify_token, threading.Lock(), lambda *a, **k: {"ok": True}
    )
    calls = []
    original = research_routes.evaluate_market_selection
    def wrapped(db_arg, **kwargs):
        calls.append((Path(db_arg).resolve(), dict(kwargs.get("copy_metadata") or {})))
        return original(db_arg, **kwargs)
    monkeypatch.setattr(research_routes, "evaluate_market_selection", wrapped)
    with TestClient(app) as client:
        response = client.post("/api/analytics/market-selection/run", headers={"X-API-Token": "test-secret"})
        assert response.status_code == 202
    assert len(calls) == 1
    evaluated_path, copy_meta = calls[0]
    assert evaluated_path != db_path.resolve()
    assert evaluated_path.parent == (tmp_path / "i4" / "market_evaluations" / "copies").resolve()
    assert evaluated_path.exists()
    assert copy_meta["kind"] == "sqlite3_backup_api_consistent_copy"
    assert copy_meta["sqlite_backup_api"] is True
    assert copy_meta["integrity_check"] == "ok"
    assert copy_meta["sha256"]
    assert (evaluated_path.with_suffix(".metadata.json")).exists()


def test_i5_holdout_performance_never_computed(tmp_path, monkeypatch):
    db_path, info = _fixture_db(tmp_path / "i5")
    holdout_days = set(info["holdout_days"])
    calls = {"projection": 0, "paired": 0, "platt": 0}
    original_projection = ms.projection_metrics
    original_paired = ms.paired_loss_differences
    original_platt = ms.fit_platt_calibrator
    def checked_projection(rows, *a, **k):
        assert not any(str(r.get("match_day")) in holdout_days for r in rows)
        calls["projection"] += 1
        return original_projection(rows, *a, **k)
    def checked_paired(rows, *a, **k):
        assert not any(str(r.get("match_day")) in holdout_days for r in rows)
        calls["paired"] += 1
        return original_paired(rows, *a, **k)
    def checked_platt(rows, *a, **k):
        assert not any(str(r.get("match_day")) in holdout_days for r in rows)
        calls["platt"] += 1
        return original_platt(rows, *a, **k)
    monkeypatch.setattr(ms, "projection_metrics", checked_projection)
    monkeypatch.setattr(ms, "paired_loss_differences", checked_paired)
    monkeypatch.setattr(ms, "fit_platt_calibrator", checked_platt)
    assert ms._holdout_performance_guard() is False
    art = _evaluate(db_path, tmp_path / "i5" / "eval")
    assert calls["projection"] > 0 and calls["paired"] > 0 and calls["platt"] > 0
    market = art["markets"][MARKET]
    assert "holdout" not in (market.get("metrics") or {})
    assert market["projection_metrics"]["holdout"] == {
        "status": "withheld", "metrics_computed": False,
        "reason": "holdout_performance_disabled_phase19_closure_b",
    }
    assert market["holdout"]["performance_metrics_computed"] is False
    assert market["holdout"]["paired"] is None
    assert market["holdout_state"]["consulted"] is False
    assert art["holdout_consulted"] is False
    assert art["holdout_performance_computed"] is False


def test_i6_confirmation_disabled_and_exploratory_labels(tmp_path):
    db_path, _ = _fixture_db(tmp_path / "i6")
    art = _evaluate(db_path, tmp_path / "i6" / "eval")
    assert ms.CONFIRMATORY_EVALUATION_ENABLED is False
    assert ms.HOLDOUT_PERFORMANCE_ENABLED is False
    assert ms.CONFIRMATORY_SUFFICIENCY_SIMULATION_AVAILABLE is False
    assert art["comparison_label"] == "exploratorio"
    assert art["policy"]["policy_version"] == "market_selection_policy_v3"
    assert art["policy"]["comparison_label"] == "exploratorio"
    assert art["policy"]["confirmatory_protocol"]["status_in_this_block"] == "blocked"
    assert art["policy"]["sufficiency_simulation_requirements"]["integration_point"] == "CONFIRMATORY_SUFFICIENCY_SIMULATION_AVAILABLE"
    reqs = " ".join(art["policy"]["sufficiency_simulation_requirements"]["required_checks"]).lower()
    for keyword in ("clusters", "dependencia", "cobertura", "error tipo i", "sensibilidad por jornada", "2 a 10"):
        assert keyword in reqs
    protocol = art["summary"]["confirmatory_protocol"]
    assert protocol["status"] == "blocked"
    assert protocol["operational"] is False and protocol["started"] is False
    assert protocol["window_frozen"] is False
    assert "simulacion_suficiencia_no_disponible" in protocol["blocked_reasons"]
    assert "rebaseline_explicito_no_realizado" in protocol["blocked_reasons"]
    assert "activacion_explicita_trial_no_realizada" in protocol["blocked_reasons"]
    for market in ms.MARKETS:
        entry = art["markets"][market]
        assert entry["decision"]["status"] not in (
            "candidato_confirmado_evaluacion_reservada_elegible_promocion",
            "candidato_superior_validacion_pendiente_confirmacion",
        )
        assert entry["decision"]["comparison_label"] == "exploratorio"
        assert entry["decision"]["promotion_eligible"] is False
        assert entry["holdout"]["confirmation"]["confirmed"] is False
        assert entry["holdout"]["confirmation"]["status"] == "disabled"
        assert entry["holdout_state"]["consulted"] is False
        assert entry["validation"]["comparison_label"] == "exploratorio"
    assert art["promotion_ready_markets"] == []
    out = tmp_path / "i6" / "eval"
    assert not (out / ms.HOLDOUT_LEDGER_FILENAME).exists()
    assert not (out / ms.PROMOTION_REGISTRY_FILENAME).exists()


def test_i7_non_m0_reports_with_and_without_one_sided_rows(tmp_path):
    db_path, _ = _fixture_db(tmp_path / "i7", one_sided_under=True)
    art = _evaluate(db_path, tmp_path / "i7" / "eval")
    nm = art["markets"][MARKET]["non_m0_contrasts"]
    assert nm["comparison_label"] == "exploratorio"
    assert nm["holdout_consulted"] is False and nm["holdout_performance_computed"] is False
    assert nm["counts"]["validation_one_sided_rows"] == 4
    assert nm["counts"]["validation_without_one_sided_rows"] == 4
    for name in ("served_vs_platt", "served_vs_current_stat", "raw_poisson_vs_current_stat"):
        block_all = nm["contrasts"][name]
        block_excl = nm["contrasts_excluding_one_sided"][name]
        assert block_all["comparison_label"] == "exploratorio"
        assert block_excl["comparison_label"] == "exploratorio"
        assert block_all["market_style_filter"] == "all"
        assert block_excl["market_style_filter"] == "excluding_one_sided"
        assert block_all["paired_n"] == 8
        assert block_excl["paired_n"] == 4
    assert "one_sided" in nm["one_sided_sensitivity_note"]
    assert "observacional" in art["policy"]["unilateral_anchor_policy"]


def test_i8_target_population_metadata_documents_scope_and_proposal():
    policy = ms.selection_policy()
    target = policy["target_population"]
    assert target["evaluated_table"] == "predictions"
    assert "prediction_observations" in target["not_evaluated"]
    assert "selección" in target["selection_bias"].lower() or "seleccion" in target["selection_bias"].lower()
    proposal = target["observations_proposal"]
    assert proposal["status"] == "proposed_not_implemented"
    steps = " ".join(proposal["steps"]).lower()
    assert "observation_lineage" in steps and "deduplicar" in steps and "validación temporal" in steps


def test_i9_build_observations_merges_audit_and_pick_with_provenance_and_conflicts():
    from storage.predictions import build_observations
    issued = "2026-12-18T15:00:00+00:00"
    def audit(player, line, **overrides):
        rec = {
            "match_key": "BOS_vs_LAL_2026-12-18", "player": player, "market_code": "player_points",
            "side": "over", "line": line, "odds": 1.9, "bookmaker": "BetPlay",
            "reason": "edge_within_noise", "tier": "B", "raw_probability": 0.6,
            "calibrated_probability": 0.64, "stats_prob_pct": 60.0, "prob_pct": 64.0,
            "projection": 20.0, "identity_status": "verified",
        }
        rec.update(overrides)
        return rec
    def pick(player, line, **overrides):
        rec = {
            "match_key": "BOS_vs_LAL_2026-12-18", "player": player, "market_code": "player_points",
            "side": "over", "line": line, "odds": 1.9, "bookmaker": "BetPlay",
            "tier": "B", "stats_prob_pct": 60.0, "model_probability": 0.65,
            "market_probability": 0.52, "push_probability": 0.0, "std": 4.0, "stat_weight": 0.2,
            "needs_review": True, "market_style": "two_way", "signal_status": "REVIEW_BLOCKED",
            "bettable": False,
        }
        rec.update(overrides)
        return rec
    analysis = {
        "input_rejections": [{
            "match_key": "BOS_vs_LAL_2026-12-18", "player": "Pre Infer", "market_code": "player_points",
            "side": "under", "line": 15.5, "reject_reason": "availability_not_submitted",
        }],
        "candidate_audit": [
            audit("Merge No Conflict", 20.5),
            audit("Merge With Conflict", 21.5, tier="C"),
            audit("Incomplete Computed", 22.5, raw_probability=None, calibrated_probability=None,
                  stats_prob_pct=None, prob_pct=None, reason="below_threshold"),
        ],
        "tier_a": [], "tier_c": [],
        "tier_b": [
            pick("Merge No Conflict", 20.5),
            pick("Merge With Conflict", 21.5, tier="B"),
        ],
    }
    built = build_observations(analysis, issued, "f" * 64, data_snapshot_id=7, experiment_id=None)
    by_player = {obs["player"]: obs for obs in built}
    assert set(by_player) == {"Pre Infer", "Merge No Conflict", "Merge With Conflict", "Incomplete Computed"}
    # Merge without conflict: union of fields and per-field source recorded.
    no_conflict = by_player["Merge No Conflict"]
    payload = json.loads(no_conflict["payload_json"])
    assert payload["std"] == 4.0 and payload["stat_weight"] == 0.2
    assert payload["push_probability"] == 0.0 and payload["market_probability"] == 0.52
    assert payload["raw_probability"] == 0.6 and payload["calibrated_probability"] == 0.64
    assert payload["projection"] == 20.0
    assert payload["field_sources"]["std"] == "tier_b"
    assert payload["field_sources"]["raw_probability"] == "candidate_audit"
    assert payload["field_sources_all"]["std"] == ["tier_b"]
    assert "std" not in payload["field_conflicts"]
    assert payload["probability_status"] == "computed_complete"
    assert payload["inference_stage"] == "post_inference_observation"
    assert no_conflict["raw_probability"] == pytest.approx(0.6)
    assert no_conflict["calibrated_probability"] == pytest.approx(0.64)
    # Merge with conflict: both values preserved and explicit criterion marked.
    conflict = by_player["Merge With Conflict"]
    cpayload = json.loads(conflict["payload_json"])
    assert cpayload["tier"] == "B"  # pick wins explicit priority
    assert cpayload["field_conflicts"]["tier"]["values_by_source"]["candidate_audit"] == "C"
    assert cpayload["field_conflicts"]["tier"]["values_by_source"]["tier_b"] == "B"
    assert cpayload["field_conflicts"]["tier"]["chosen_source"] == "tier_b"
    assert "source_priority" in cpayload["field_conflicts"]["tier"]["criterion"]
    assert cpayload["field_conflicts"]["reject_reason"]["values_by_source"]["candidate_audit"] == "edge_within_noise"
    assert conflict["reject_reason"] == "needs_review"
    # Pre-inference rejection legitimately lacks probabilities (not marked incomplete computed).
    pre = by_player["Pre Infer"]
    ppayload = json.loads(pre["payload_json"])
    assert ppayload["probability_status"] == "legitimately_absent_pre_inference"
    assert ppayload["inference_stage"] == "pre_inference_rejection"
    assert pre["raw_probability"] is None and pre["calibrated_probability"] is None
    assert ppayload["field_sources"]["reject_reason"] == "input_rejections"
    assert "std" not in ppayload
    # Post-inference computed observation with missing probabilities is distinguished.
    incomplete = by_player["Incomplete Computed"]
    ipayload = json.loads(incomplete["payload_json"])
    assert ipayload["inference_stage"] == "post_inference_observation"
    assert ipayload["probability_status"] == "computed_incomplete"
    assert incomplete["raw_probability"] is None and incomplete["calibrated_probability"] is None
    assert "std" not in ipayload
    # Deterministic/backward-compatible schema.
    again = build_observations(analysis, issued, "f" * 64, data_snapshot_id=7, experiment_id=None)
    assert [o["id"] for o in again] == [o["id"] for o in built]
    for obs in built:
        for key in ("id", "issued_at", "match_key", "player", "player_key", "market", "side",
                    "line", "market_line", "odds", "bookmaker", "tier", "raw_probability",
                    "calibrated_probability", "reject_reason", "data_snapshot_id",
                    "model_fingerprint", "payload_json"):
            assert key in obs


def test_i10_policy_v3_hash_frozen_and_evaluator_keeps_model_fingerprint(tmp_path):
    from utils.model_identity import model_fingerprint
    before = model_fingerprint()
    policy_hash = ms.policy_definition_sha256()
    assert ms.POLICY_VERSION == "market_selection_policy_v3"
    assert ms.ARTIFACT_SCHEMA_VERSION == "market_selection_artifact_v3"
    assert ms.LEDGER_SCHEMA_VERSION == "market_selection_holdout_ledger_v3"
    db_path, _ = _fixture_db(tmp_path / "i10")
    art = _evaluate(db_path, tmp_path / "i10" / "eval")
    assert art["identity"]["policy_definition_sha256"] == policy_hash
    assert art["summary"]["policy_definition_sha256"] == policy_hash
    assert model_fingerprint() == before
    assert art["policy"]["confirmatory_protocol"]["enabled"] is False
    assert art["summary"]["confirmatory_protocol"]["status"] == "blocked"
