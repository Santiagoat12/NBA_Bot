"""Fase 19: wrapper offline resultados -> copia consistente -> reevaluación -> informe."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import config
from storage.db import Database
from storage.lineage_provenance import register_provenance_rows, register_provenance_set
from tools import market_selection as ms
from tools import run_diagnostic_reevaluation as wrapper
from utils.model_identity import model_fingerprint
from utils.player_aliases import canonical_player
from utils.teams import normalize_name

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
TARGET_DAY = "2026-12-18"
OTHER_DAY = "2026-12-19"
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


def _fixture_db(tmp_path: Path):
    path = tmp_path / "wrapper_fixture.sqlite"
    db = Database(str(path))
    fp = model_fingerprint()
    captured = _iso(NOW - timedelta(days=10))
    player_key = normalize_name(canonical_player("Test Player"))
    with db._transaction() as conn:
        snapshots = {}
        for role in REQUIRED_ROLES:
            text = json.dumps({"fixture": role}, sort_keys=True, ensure_ascii=False)
            cur = conn.execute(
                "INSERT INTO snapshots (created_at, kind, payload_json) VALUES (?, ?, ?)",
                (captured, ROLE_KINDS[role], text),
            )
            snapshots[role] = (int(cur.lastrowid), hashlib.sha256(text.encode()).hexdigest())
        register_provenance_set(
            conn, set_id="wrapper_diag_preds", population="diagnostic", row_type="prediction",
            evidence={"fixture": True}, registered_at=captured,
        )

        def add_prediction(
            *,
            day: str,
            player: str,
            player_key_value: str,
            side: str,
            line: float,
            model_fp: str,
            provenance: bool = True,
            invalidate: bool = False,
            snapshot_id: int | None = None,
        ) -> str:
            start = datetime.fromisoformat(f"{day}T23:00:00+00:00")
            issued = start - timedelta(hours=4)
            market_code = "player_points"
            outcome_key = json.dumps(
                [f"BOS_vs_LAL_{day}", player_key_value, market_code, float(line)],
                sort_keys=True, ensure_ascii=False,
            )
            payload = {
                "kind": "prop", "player": player, "market": ms.MARKET_LABELS_ES[market_code],
                "market_code": market_code, "side": side, "line": float(line), "line_label": f"{line:g}",
                "odds": 1.9, "bookmaker": "BetPlay", "match_key": f"BOS_vs_LAL_{day}",
                "match_name": "LAL @ BOS", "start_time": _iso(start),
                "model_probability": 0.55, "market_probability": 0.5,
                "stats_prob_pct": 50.0, "est_prob_pct": 55.0,
                "push_probability": 0.0, "push_pct": 0.0,
                "projection": 16.0, "base_projection": 16.0,
                "std": 4.0, "std_n": 20.0, "expected_minutes": 30.0,
                "rate_per_min": 0.5, "projection_method": "minutes_x_rate",
                "stat_weight": 0.2, "market_style": "two_way", "devig_method": "power",
                "market_vig_pct": 4.0, "distribution": "truncated_normal", "tier": "B",
                "signal_status": "PAPER_SIGNAL", "needs_review": True, "bettable": False,
                "issued_at": _iso(issued), "model_version": config.VERSION,
                "model_fingerprint": model_fp, "data_snapshot_id": snapshots["colombia_raw_provider"][0],
                "warnings": [],
            }
            ident = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()
            payload_text = json.dumps(payload, ensure_ascii=False, default=str)
            conn.execute(
                """INSERT INTO predictions
                   (id, issued_at, start_time, model_version, model_fingerprint, outcome_key,
                    match_key, player_key, market, side, line, bookmaker, odds, p_model,
                    p_market, p_push, eligible, payload_json, data_snapshot_id, experiment_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)""",
                (ident, _iso(issued), _iso(start), config.VERSION, model_fp, outcome_key,
                 f"BOS_vs_LAL_{day}", player_key_value, market_code, side, float(line),
                 "BetPlay", 1.9, 0.55, 0.5, 0.0, 1, payload_text,
                 snapshot_id if snapshot_id is not None else snapshots["colombia_raw_provider"][0]),
            )
            if provenance:
                for role in REQUIRED_ROLES:
                    sid, digest = snapshots[role]
                    conn.execute(
                        """INSERT OR IGNORE INTO prediction_lineage
                           (prediction_id, snapshot_id, role, snapshot_kind, provider, captured_at,
                            issued_at, transformation, model_fingerprint, payload_sha256, metadata_json)
                           VALUES (?, ?, ?, ?, 'fixture', ?, ?, 'fixture', ?, ?, '{}')""",
                        (ident, sid, role, ROLE_KINDS[role], captured, _iso(issued), fp, digest),
                    )
                register_provenance_rows(
                    conn, set_id="wrapper_diag_preds", row_type="prediction",
                    population="diagnostic", row_ids=[ident], registered_at=captured,
                )
            if invalidate:
                conn.execute(
                    """INSERT INTO prediction_invalidations
                       (target_type, target_id, invalidated_at, reason, policy, evidence_json, actor, model_fingerprint)
                       VALUES ('prediction', ?, ?, 'fixture', 'wrapper_test', '{}', 'test', ?)""",
                    (ident, _iso(NOW), model_fp),
                )
            return ident

        selected_ids = {
            "over": add_prediction(
                day=TARGET_DAY, player="Test Player", player_key_value=player_key,
                side="over", line=10.5, model_fp=fp,
            ),
            "under": add_prediction(
                day=TARGET_DAY, player="Test Player", player_key_value=player_key,
                side="under", line=10.5, model_fp=fp,
            ),
        }
        other_day_id = add_prediction(
            day=OTHER_DAY, player="Test Player", player_key_value=player_key,
            side="over", line=10.5, model_fp=fp,
        )
        other_fp_id = add_prediction(
            day=TARGET_DAY, player="Test Player", player_key_value=player_key,
            side="over", line=10.5, model_fp="otherfingerprint",
        )
        unclassified_id = add_prediction(
            day=TARGET_DAY, player="Unclassified Player", player_key_value="unclassified player",
            side="over", line=10.5, model_fp=fp, provenance=False,
        )
        invalidated_id = add_prediction(
            day=TARGET_DAY, player="Invalidated Player", player_key_value="invalidated player",
            side="over", line=10.5, model_fp=fp, invalidate=True,
        )
        # Diagnostic observation linked by existing snapshot reference (no stored provenance needed).
        obs_id = "obs-diag-1"
        conn.execute(
            """INSERT INTO prediction_observations
               (id, issued_at, match_key, player, player_key, market, side, line, market_line,
                odds, bookmaker, tier, raw_probability, calibrated_probability, reject_reason,
                data_snapshot_id, model_fingerprint, payload_json, experiment_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)""",
            (obs_id, _iso(datetime.fromisoformat(f"{TARGET_DAY}T19:00:00+00:00")),
             f"BOS_vs_LAL_{TARGET_DAY}", "Test Player", player_key, "player_points", "under",
             10.5, 10.5, 1.9, "BetPlay", "C", 0.5, 0.5, "edge_within_noise",
             snapshots["colombia_raw_provider"][0], fp, json.dumps({"fixture": "obs"}, sort_keys=True)),
        )
        # Existing pending compatible auto_settle bet: wrapper must NEVER settle it.
        conn.execute(
            """INSERT INTO bets
               (created_at, match_name, bookmaker, market, selection, tier, odds, stake_cop,
                potential_return_cop, status, profit_cop, match_key, market_code, player, side, line,
                tracking_scope, compatibility_status, auto_settle)
               VALUES (?, 'LAL @ BOS', 'BetPlay', 'Puntos', 'Test Player Más de 10.5', 'B', 1.9, 1000,
                       1900, 'PENDING', 0, ?, 'player_points', 'Test Player', 'over', 10.5,
                       'local_tracking_v1', 'compatible', 1)""",
            (_iso(NOW - timedelta(hours=2)), f"BOS_vs_LAL_{TARGET_DAY}"),
        )
    return path, {
        "fp": fp,
        "player_key": player_key,
        "selected_ids": selected_ids,
        "obs_id": obs_id,
        "excluded_ids": [other_day_id, other_fp_id, unclassified_id, invalidated_id],
    }


def _fake_evidence_factory(info):
    def fake_fetch(db, match_key):
        if match_key != f"BOS_vs_LAL_{TARGET_DAY}":
            return {"evidence": [], "errors": {"NBA": "not_final", "ESPN": "not_final"}}
        start_iso = "2026-12-18T23:00:00+00:00"
        players = {info["player_key"]: {"played": True, "stats": {"player_points": 16.0}}}
        games = []
        for source in ("NBA", "ESPN"):
            games.append({
                "final": True, "source": source, "match_key": match_key,
                "game_id": f"g-{source.lower()}-1", "home": "BOS", "away": "LAL",
                "home_score": 110, "away_score": 100, "start_time": start_iso,
                "provider_start_time": start_iso, "scheduled_start_time": start_iso,
                "captured_at": _iso(NOW - timedelta(minutes=20)),
                "players": players,
            })
        return {"evidence": games, "errors": {}}
    return fake_fetch


def test_selection_only_targets_explicit_diagnostic_population_and_is_idempotent(tmp_path, monkeypatch):
    db_path, info = _fixture_db(tmp_path)
    target = wrapper.select_diagnostic_population(
        db_path, served_fp=info["fp"], match_days=[TARGET_DAY], now=NOW,
    )
    assert target["population"] == "diagnostic"
    assert target["match_keys"] == [f"BOS_vs_LAL_{TARGET_DAY}"]
    assert target["selected_match_keys"] == 1
    assert target["selected_predictions"] == 2  # over + under
    assert set(target["prediction_ids_by_match"][f"BOS_vs_LAL_{TARGET_DAY}"]) == set(info["selected_ids"].values())
    assert target["selected_observations"] == 1
    assert target["observation_ids_by_match"][f"BOS_vs_LAL_{TARGET_DAY}"] == [info["obs_id"]]
    assert target["existing_prediction_results"] == 0
    assert target["existing_observation_results"] == 0
    assert target["skipped_counts"].get("prediction_day_not_selected", 0) >= 1
    assert target["skipped_counts"].get("prediction_other_fingerprint", 0) >= 1
    assert target["skipped_counts"].get("prediction_invalidated", 0) == 1
    assert target["skipped_counts"].get("prediction_population_unclassified", 0) >= 1

    calls = {"n": 0}
    fake_fetch = _fake_evidence_factory(info)
    def counted_fetch(db, key):
        calls["n"] += 1
        return fake_fetch(db, key)
    monkeypatch.setattr(wrapper, "fetch_result_evidence", counted_fetch)
    report1 = wrapper.persist_diagnostic_results(
        db_path, target, served_fp=info["fp"], now=NOW,
    )
    assert report1["provider_query_executed"] is True
    assert calls["n"] == 1
    assert report1["newly_confirmed_match_keys"] == 1
    assert report1["evidence_rows_added"] == 2
    assert report1["prediction_results_new"] == 2
    assert report1["observation_results_new"] == 1
    assert report1["strict_noop"] is False
    assert report1["bets_touched"] is False

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        results = {r["prediction_id"]: dict(r) for r in conn.execute("SELECT * FROM prediction_results")}
        assert set(results) == set(info["selected_ids"].values())
        assert results[info["selected_ids"]["over"]]["result"] == "WON"
        assert results[info["selected_ids"]["under"]]["result"] == "LOST"
        assert results[info["selected_ids"]["over"]]["source"] == "NBA"
        obs_results = [dict(r) for r in conn.execute("SELECT * FROM prediction_observation_results")]
        assert len(obs_results) == 1
        assert obs_results[0]["observation_id"] == info["obs_id"]
        assert obs_results[0]["result"] == "LOST"
        assert obs_results[0]["r8_confirmed"] == 1
        rg = conn.execute("SELECT digest, payload_json FROM result_games WHERE match_key=?", (f"BOS_vs_LAL_{TARGET_DAY}",)).fetchone()
        expected_digest = hashlib.sha256(
            json.dumps(json.loads(rg["payload_json"]), sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()
        assert rg["digest"] == expected_digest
        assert obs_results[0]["evidence_digest"] == expected_digest
        # Bets and bankroll untouched (including a compatible auto_settle PENDING bet).
        bets = [dict(r) for r in conn.execute("SELECT * FROM bets")]
        assert len(bets) == 1 and bets[0]["status"] == "PENDING" and bets[0]["settled_at"] is None
        assert bets[0]["auto_settle"] == 1 and bets[0]["tracking_scope"] == "local_tracking_v1"
        assert conn.execute("SELECT COUNT(*) FROM settlement_audit").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM result_evidence").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM result_games WHERE state='confirmed' AND confirmed=1").fetchone()[0] == 1
        # Excluded rows have no results.
        for eid in info["excluded_ids"]:
            assert conn.execute("SELECT 1 FROM prediction_results WHERE prediction_id=?", (eid,)).fetchone() is None
    finally:
        conn.close()

    # Second pass: strict no-op, no provider call, no new evidence/results.
    target2 = wrapper.select_diagnostic_population(
        db_path, served_fp=info["fp"], match_days=[TARGET_DAY], now=NOW,
    )
    assert target2["existing_prediction_results"] == 2
    assert target2["existing_observation_results"] == 1
    def fail_fetch(db, key):
        raise AssertionError("fetch must not be called on strict no-op")
    monkeypatch.setattr(wrapper, "fetch_result_evidence", fail_fetch)
    report2 = wrapper.persist_diagnostic_results(
        db_path, target2, served_fp=info["fp"], now=NOW,
    )
    assert report2["strict_noop"] is True
    assert report2["provider_query_executed"] is False
    assert report2["prediction_results_new"] == 0
    assert report2["observation_results_new"] == 0
    conn = sqlite3.connect(str(db_path))
    try:
        assert conn.execute("SELECT COUNT(*) FROM result_evidence").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM prediction_results").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM prediction_observation_results").fetchone()[0] == 1
    finally:
        conn.close()


def test_main_chains_copy_evaluation_and_report_without_bets_or_holdout(tmp_path, monkeypatch):
    db_path, info = _fixture_db(tmp_path)
    out_dir = tmp_path / "out"
    fake_fetch = _fake_evidence_factory(info)
    monkeypatch.setattr(wrapper, "fetch_result_evidence", fake_fetch)
    rc = wrapper.main([
        "--db", str(db_path), "--output-dir", str(out_dir),
        "--population", "diagnostic", "--match-days", TARGET_DAY,
        "--now", _iso(NOW), "--bootstrap-samples", "50",
    ])
    assert rc == 0
    latest = json.loads((out_dir / "latest.json").read_text(encoding="utf-8"))
    summary = latest["summary"]
    assert latest["policy"]["policy_version"] == ms.POLICY_VERSION == "market_selection_policy_v3"
    assert latest["artifact_schema_version"] == ms.ARTIFACT_SCHEMA_VERSION
    assert summary["policy_version"] == ms.POLICY_VERSION
    assert summary["source_copy"]["kind"] == "sqlite3_backup_api_consistent_copy"
    assert summary["source_copy"]["is_consistent_copy"] is True
    copy_path = out_dir / "copies" / summary["source_copy"]["copy_filename"]
    assert copy_path.exists()
    meta = json.loads(copy_path.with_suffix(".metadata.json").read_text(encoding="utf-8"))
    assert meta["sha256"] == wrapper._sha256_file(copy_path) == summary["source_copy"]["sha256"]
    assert meta["integrity_check"] == "ok"
    assert meta["sqlite_backup_api"] is True
    # Holdout not consulted (only one match day, results insufficient).
    assert latest["holdout_consulted"] is False
    assert summary["decision_counts"].get("evidencia_insuficiente") == len(ms.MARKETS)
    assert not (out_dir / ms.HOLDOUT_LEDGER_FILENAME).exists()

    reports = sorted((out_dir / "reports").glob("*.md"))
    assert len(reports) >= 2  # run_id report + latest.md
    report_text = (out_dir / "reports" / "latest.md").read_text(encoding="utf-8")
    headings = [
        "## 1. Identidad de la copia consistente",
        "## 2. Corte temporal y población",
        "## 3. Tabla de cobertura por mercado (antes de métricas)",
        "## 4. Resultados nuevos, ya existentes y no resueltos",
        "## 5. Motivos de exclusión",
        "## 6. Partidos y jornadas",
        "## 7. Estado del holdout",
        "## 8. Métricas permitidas por la política, incertidumbre y decisión por mercado",
    ]
    positions = [report_text.index(h) for h in headings]
    assert positions == sorted(positions)
    assert report_text.count("## 3. Tabla de cobertura") == 1
    # Coverage table appears before any metrics/decision section.
    assert positions[2] < positions[7]
    assert "| Puntos | 2 |" in report_text  # 2 canonical opportunities on selected day
    assert "Resultados de predicción nuevos: 2" in report_text
    assert "Resultados de observación nuevos: 1" in report_text
    assert "No hay condiciones para evaluación confirmatoria" in report_text
    assert "holdout" in report_text.lower()
    assert "diagnostic" in report_text.lower()
    assert "local_tracking_v1" not in report_text or "bets" not in report_text.lower()
    # DB invariants: predictions/observations/trial untouched, bet never settled.
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        bets = [dict(r) for r in conn.execute("SELECT * FROM bets")]
        assert len(bets) == 1 and bets[0]["status"] == "PENDING" and bets[0]["settled_at"] is None
        assert conn.execute("SELECT COUNT(*) FROM settlement_audit").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM prediction_results").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM prediction_observation_results").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM result_games WHERE confirmed=1 AND state='confirmed'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM predictions").fetchone()[0] == 6
        assert conn.execute("SELECT COUNT(*) FROM prediction_observations").fetchone()[0] == 1
    finally:
        conn.close()
