"""Fase 16: entrega efectiva de UI, linaje de observaciones, replay y avisos."""
from __future__ import annotations

import copy
import hashlib
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import config
from models import calibration_audit
from models.trial_policy import apply_trial_policy
from storage.db import Database
from storage.lineage_provenance import (
    record_emission_provenance,
    register_provenance_rows,
    register_provenance_set,
)
from storage.observation_lineage import (
    OBSERVATION_CONTRACT_KEY,
    OBSERVATION_LINEAGE_POLICY,
    resolve_observation_lineage,
)
from storage.predictions import build_observations
from tools.backfill_observation_lineage import backfill_observation_lineage
from utils.model_identity import model_fingerprint

ROLES = (
    "colombia_raw_provider", "colombia_market_input", "player_stats", "team_metrics",
    "player_std", "injuries", "b2b", "analysis_context",
)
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


def _insert_snapshot(conn, kind, payload, created_at):
    raw = json.dumps(payload, ensure_ascii=False, default=str)
    cur = conn.execute(
        "INSERT INTO snapshots (created_at, kind, payload_json) VALUES (?, ?, ?)",
        (created_at.isoformat() if isinstance(created_at, datetime) else str(created_at), kind, raw),
    )
    return {"id": int(cur.lastrowid), "kind": kind, "created_at": created_at, "payload_json": raw,
            "sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest()}


def _obs_candidate(**overrides):
    base = {
        "match_key": "BOS_vs_LAL_2026-12-18",
        "player": "Rejected Guy",
        "player_key": "rejected guy",
        "market_code": "player_points",
        "side": "over",
        "line": 20.5,
        "bookmaker": "BetPlay",
        "odds": 1.9,
        "raw_probability": 0.45,
        "calibrated_probability": 0.44,
        "reason": "below_threshold",
        "canonical_offer_id": "offer-test-1",
        "source_row_indexes": [0],
        "source_rows": [{
            "row_index": 0, "provider_betoffer_id": 101, "provider_event_id": 202,
            "provider_market_id": 303, "provider_player_id": 404,
            "provider_outcome_ids": {"over": 505, "under": 506},
            "source_format": "over_under", "line_label": "20.5",
            "captured_at": "2026-12-17T20:00:00+00:00",
            "start_time": "2026-12-18T02:00:00+00:00",
        }],
        "identity_status": "verified",
        "identity_reason": None,
        "identity_player_id": "p-1",
        "identity_player_team": "BOS",
        "identity_evidence": {"source": "player_stats_snapshot", "roster_snapshot_id": 77},
        "start_time": "2026-12-18T02:00:00+00:00",
    }
    base.update(overrides)
    return base


def _insert_observation_row(conn, obs):
    conn.execute(
        """INSERT INTO prediction_observations
           (id, issued_at, match_key, player, player_key, market, side, line, market_line,
            odds, bookmaker, tier, raw_probability, calibrated_probability, reject_reason,
            data_snapshot_id, model_fingerprint, payload_json, experiment_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            obs["id"], obs["issued_at"], obs["match_key"], obs["player"], obs["player_key"],
            obs["market"], obs["side"], obs["line"], obs["market_line"], obs["odds"],
            obs["bookmaker"], obs["tier"], obs["raw_probability"], obs["calibrated_probability"],
            obs["reject_reason"], obs["data_snapshot_id"], obs["model_fingerprint"],
            obs["payload_json"], obs["experiment_id"],
        ),
    )


def _insert_prediction_row(conn, ident, issued, fp, data_snapshot_id, match_key="BOS_vs_LAL_2026-12-18"):
    payload = {
        "kind": "prop", "player": "Test Player", "match_key": match_key,
        "market_code": "player_points", "side": "over", "line": 20.5,
        "bookmaker": "BetPlay", "odds": 1.9, "start_time": (issued + timedelta(hours=3)).isoformat(),
        "model_probability": 0.6, "market_probability": 0.52, "push_probability": 0.0,
        "issued_at": issued.isoformat(), "model_version": config.VERSION,
        "model_fingerprint": fp, "data_snapshot_id": data_snapshot_id,
    }
    conn.execute(
        """INSERT INTO predictions
           (id, issued_at, start_time, model_version, model_fingerprint, outcome_key,
            match_key, player_key, market, side, line, bookmaker, odds, p_model,
            p_market, p_push, eligible, payload_json, data_snapshot_id, experiment_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            ident, issued.isoformat(), (issued + timedelta(hours=3)).isoformat(), config.VERSION,
            fp, f"out-{ident}", match_key, "test player", "player_points", "over", 20.5,
            "BetPlay", 1.9, 0.6, 0.52, 0.0, 1, json.dumps(payload), data_snapshot_id, None,
        ),
    )


def _build_complete_emission_fixture(tmp_path, *, fp=None):
    db = Database(str(tmp_path / "emission.sqlite"))
    issued = datetime.now(timezone.utc) - timedelta(seconds=1)
    analysis_time = issued - timedelta(minutes=2)
    fp = fp or model_fingerprint()
    snap_id = None
    roles = []
    with db._transaction() as conn:
        for idx, role in enumerate(ROLES):
            snap = _insert_snapshot(
                conn, ROLE_KINDS[role], {"role": role, "idx": idx, "fp": fp},
                issued - timedelta(minutes=10 - idx),
            )
            if role == "colombia_raw_provider":
                snap_id = snap["id"]
            roles.append({
                "role": role, "snapshot_id": snap["id"], "provider": "fixture",
                "transformation": "fixture", "metadata": {"role": role},
            })
    analysis = {
        "summary": {
            "version": config.VERSION,
            "availability_coverage": {
                "policy": "availability_both_teams_submitted_v1",
                "status": "ok",
                "official_report_status": "ok",
                "official_report_at": "2026-12-17T20:00:00+00:00",
                "report_events_total": 1,
                "report_events_eligible": 1,
                "report_excluded_event_keys": {},
            },
        },
        "tier_a": [], "tier_b": [], "tier_c": [],
        "candidate_audit": [_obs_candidate()],
    }
    return db, analysis, roles, issued, analysis_time, fp, snap_id


def _serve_client(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from api import server

    db = Database(str(tmp_path / "api-phase16.sqlite"))
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(config, "ENABLE_CLOSING_SCHEDULER", False)
    monkeypatch.setattr(config, "AUTO_REFRESH", False)
    monkeypatch.setattr(config, "ENABLE_AUTO_SETTLEMENT", False)
    return server, TestClient(server.app, headers={"Host": "127.0.0.1"}, raise_server_exceptions=False), db


def test_served_index_static_headers_and_ui_build_identity(monkeypatch, tmp_path):
    server, client, _db = _serve_client(monkeypatch, tmp_path)
    try:
        root = client.get("/")
        assert root.status_code == 200
        assert "no-store" in root.headers.get("cache-control", "")
        assert root.headers.get("pragma") == "no-cache"
        html = root.text
        assert f'name="ui-build" content="{server.UI_BUILD_ID}"' in html
        assert f"window.__UI_BUILD__=" in html
        assert "trial_status_logic.js" in html
        asset_urls = re.findall(r'(?:src|href)="(/static/[^"?]+)(?:\?v=([^"]+))?"', html)
        assert asset_urls
        assert all(version == server.UI_ASSET_VERSION for _, version in asset_urls)

        version = client.get("/api/ui-version")
        assert version.status_code == 200
        body = version.json()
        assert body["product_version"] == config.VERSION
        assert body["ui_build_id"] == server.UI_BUILD_ID
        assert body["ui_version"] == f"{config.VERSION}+ui.{server.UI_BUILD_ID}"
        assert body["asset_version"] == server.UI_ASSET_VERSION
        assert body["asset_sha256"]["observability_logic.js"]
        raw_text = json.dumps(body)
        assert "/home/" not in raw_text and "C:\\" not in raw_text and "API_TOKEN" not in raw_text
        assert client.get("/health").json()["ui_build_id"] == server.UI_BUILD_ID

        static_dir = Path(server.STATIC_DIR)
        for name in ("observability_logic.js", "trial.js", "trial_status_logic.js",
                     "observability.css", "theme.css", "slate_logic.js"):
            disk_hash = hashlib.sha256((static_dir / name).read_bytes()).hexdigest()
            versioned = client.get(f"/static/{name}?v={server.UI_ASSET_VERSION}")
            assert versioned.status_code == 200
            assert "immutable" in versioned.headers.get("cache-control", "")
            assert hashlib.sha256(versioned.content).hexdigest() == disk_hash
            unversioned = client.get(f"/static/{name}")
            assert unversioned.status_code == 200
            assert "no-cache" in unversioned.headers.get("cache-control", "")
            assert "immutable" not in unversioned.headers.get("cache-control", "")
        # Old hardcoded URL version is never treated as immutable after a deploy.
        old_url = client.get("/static/observability_logic.js?v=4.3.0")
        assert old_url.status_code == 200
        assert "no-cache" in old_url.headers.get("cache-control", "")
    finally:
        client.close()


def test_new_observation_lineage_resolves_offers_identity_availability_result_and_is_protected(tmp_path):
    db, analysis, roles, issued, analysis_time, fp, snap_id = _build_complete_emission_fixture(tmp_path)
    trial_state = {
        "state": "not_started", "status": None, "experiment_id": None,
        "compatible": True, "close_kind": None, "legacy_closed": False, "fingerprint": None,
    }
    emission = db.record_predictions(
        analysis, data_snapshot_id=snap_id, model_fingerprint=fp,
        lineage_snapshots=roles, issued_at=issued,
        execution_context={
            "reconciled_raw_snapshot_id": snap_id,
            "analysis_time_utc": analysis_time.isoformat(),
            "trial_state": trial_state,
        },
        return_emission=True,
    )
    assert emission["observations_count"] == 1
    assert emission["analysis_run_manifest_snapshot_id"]
    obs_id = emission["observation_ids"][0]
    manifest_id = emission["analysis_run_manifest_snapshot_id"]
    picks_id = emission["picks_snapshot_id"]
    conn = db._connect()
    try:
        manifest_snap = conn.execute("SELECT kind, payload_json FROM snapshots WHERE id=?", (manifest_id,)).fetchone()
        manifest = json.loads(manifest_snap["payload_json"])
        assert manifest_snap["kind"] == "analysis_run_manifest"
        assert manifest["observation_ids"] == [obs_id]
        assert manifest["observation_lineage_policy"] == OBSERVATION_LINEAGE_POLICY
        assert manifest["issued_at"] == issued.isoformat()
        assert len(manifest["input_snapshots"]) == len(ROLES)
        assert manifest["observation_data_snapshot_id"] == snap_id
        rel = conn.execute("SELECT * FROM observation_lineage WHERE observation_id=?", (obs_id,)).fetchone()
        assert rel is not None and rel["policy"] == OBSERVATION_LINEAGE_POLICY
        assert rel["manifest_snapshot_id"] == manifest_id and rel["picks_snapshot_id"] == picks_id
        refs = {r["snapshot_id"] for r in conn.execute(
            "SELECT snapshot_id FROM analysis_run_snapshot_refs WHERE manifest_snapshot_id=?", (manifest_id,)
        ).fetchall()}
        assert {manifest_id, picks_id, snap_id} <= refs
        assert {r["snapshot_id"] for r in roles} <= refs
        # Resultado confirmado posterior queda resoluble sin tocar la observación.
        with db._transaction() as c:
            c.execute(
                """INSERT INTO prediction_observation_results
                   (observation_id, event_key, reject_reason, line, market_line,
                    raw_probability, calibrated_probability, issued_at, model_fingerprint,
                    actual_value, result, settled_at, source, evidence_digest, r8_confirmed)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (obs_id, f"evt-{obs_id}", "below_threshold", 20.5, 20.5, 0.45, 0.44,
                 issued.isoformat(), fp, 0, "LOST", (issued + timedelta(hours=5)).isoformat(),
                 "NBA+ESPN", "digest", 1),
            )
        resolved = resolve_observation_lineage(conn, obs_id, include_source_rows=True)
        assert resolved["status"] == "complete"
        assert resolved["policy"] == OBSERVATION_LINEAGE_POLICY
        assert resolved["issues"] == []
        assert all(resolved["checks"].values())
        assert resolved["execution"]["input_snapshots"]
        assert resolved["execution"]["model_fingerprint"] == fp
        assert resolved["offer"]["canonical_offer_id"] == "offer-test-1"
        assert resolved["offer"]["provider_refs"][0]["provider_betoffer_id"] == 101
        assert resolved["offer"]["source_rows"][0]["provider_outcome_ids"]["over"] == 505
        assert resolved["identity_availability"]["identity"]["status"] == "verified"
        assert resolved["identity_availability"]["identity"]["roster_snapshot_id"] == 77
        assert resolved["identity_availability"]["availability"]["policy"] == "availability_both_teams_submitted_v1"
        assert resolved["identity_availability"]["availability"]["event_eligible"] is True
        assert resolved["observation"]["raw_probability"] == pytest.approx(0.45)
        assert resolved["observation"]["calibrated_probability"] == pytest.approx(0.44)
        assert resolved["observation"]["reject_reason"] == "below_threshold"
        assert resolved["result"]["result"] == "LOST" and resolved["result"]["r8_confirmed"] == 1
        # Snapshots y relaciones son inmutables y no se pueden borrar/podar.
        for sid in (manifest_id, picks_id, snap_id, roles[0]["snapshot_id"]):
            with pytest.raises(sqlite3.IntegrityError):
                with db._transaction() as c:
                    c.execute("UPDATE snapshots SET payload_json='{}' WHERE id=?", (sid,))
            with pytest.raises(sqlite3.IntegrityError):
                with db._transaction() as c:
                    c.execute("DELETE FROM snapshots WHERE id=?", (sid,))
        with pytest.raises(sqlite3.IntegrityError):
            with db._transaction() as c:
                c.execute("UPDATE observation_lineage SET policy='tampered'")
        with pytest.raises(sqlite3.IntegrityError):
            with db._transaction() as c:
                c.execute("DELETE FROM observation_lineage")
        with pytest.raises(sqlite3.IntegrityError):
            with db._transaction() as c:
                c.execute("DELETE FROM analysis_run_snapshot_refs")
    finally:
        conn.close()
    report = calibration_audit.assess_snapshots_quality(db, now=issued)
    totals = report["lineage"]["observation_lineage"]["totals"]
    assert totals["post_contract_total"] == 1
    assert totals["post_contract_complete"] == 1
    assert totals["post_contract_incomplete"] == 0
    obs_stats = report["lineage"]["observations"]["populations"]["diagnostic"]
    assert obs_stats["complete_verifiable_lineage"] == 1
    assert obs_stats["replay_verifiable"] == 1
    assert obs_stats["replay_not_verifiable"] == 0
    assert report["status"] == "ok"
    assert "diagnostic_observation_lineage_incomplete" not in {b["code"] for b in report["badges"]}
    assert "diagnostic_observations_reconstruction_limited" not in {b["code"] for b in report["badges"]}


def test_post_contract_observation_without_lineage_is_a_visible_new_failure(tmp_path):
    db = Database(str(tmp_path / "post-contract-missing.sqlite"))
    now = datetime.now(timezone.utc)
    fp = model_fingerprint()
    with db._transaction() as conn:
        snap = _insert_snapshot(conn, "colombia_raw", {"events": {}}, now - timedelta(minutes=5))
        obs = {
            "id": "obs-new-missing", "issued_at": now.isoformat(),
            "match_key": "BOS_vs_LAL_2026-12-18", "player": "New Guy",
            "player_key": "new guy", "market": "player_points", "side": "over",
            "line": 20.5, "market_line": 20.5, "odds": 1.9, "bookmaker": "BetPlay",
            "tier": None, "raw_probability": 0.4, "calibrated_probability": 0.39,
            "reject_reason": "below_threshold", "data_snapshot_id": snap["id"],
            "model_fingerprint": fp, "experiment_id": None,
            "payload_json": json.dumps({"reason": "below_threshold"}),
        }
        _insert_observation_row(conn, obs)
        record_emission_provenance(
            conn, row_type="observation", row_ids=[obs["id"]], experiment_id=None,
            data_snapshot_id=snap["id"], model_fingerprint=fp, issued_at=now.isoformat(),
            lineage_roles=[], evidence_extra={OBSERVATION_CONTRACT_KEY: OBSERVATION_LINEAGE_POLICY},
        )
    report = calibration_audit.assess_snapshots_quality(db, now=now)
    totals = report["lineage"]["observation_lineage"]["totals"]
    assert totals["pre_contract_reconstruction_limited"] == 0
    assert totals["post_contract_total"] == 1
    assert totals["post_contract_incomplete"] == 1
    assert report["status"] == "error"
    codes = {b["code"]: b for b in report["badges"]}
    assert "diagnostic_observation_lineage_incomplete" in codes
    assert codes["diagnostic_observation_lineage_incomplete"]["level"] == "critical"
    assert "diagnostic_observations_reconstruction_limited" not in codes
    assert report["lineage"]["real_failures"]["post_contract_observation_lineage_incomplete"] == 1


def test_backfill_links_only_exact_manifest_reconstruction_and_keeps_limited(tmp_path):
    db = Database(str(tmp_path / "backfill.sqlite"))
    now = datetime.now(timezone.utc)
    old_exact_issued = now - timedelta(hours=4)
    old_tamper_issued = now - timedelta(hours=3)
    limited_issued = now - timedelta(hours=2)
    fp_exact, fp_tamper, fp_limited = "fp-exact", "fp-tamper", "fp-limited"
    with db._transaction() as conn:
        # Legacy provenance for synthetic prediction rows so only observation
        # reconstruction is under test in the quality report.
        register_provenance_set(
            conn, set_id="legacy-preds-test", population="legacy_imported",
            row_type="prediction", evidence={"origin": "test", "ids_sha256": "abc"},
            registered_at=now.isoformat(),
        )
        register_provenance_rows(
            conn, set_id="legacy-preds-test", row_type="prediction",
            population="legacy_imported", row_ids=["pred-exact", "pred-tamper"],
            registered_at=now.isoformat(),
        )
        # Shared input snapshots valid before analysis.
        input_snaps = {}
        for idx, role in enumerate(ROLES):
            snap = _insert_snapshot(
                conn, ROLE_KINDS[role], {"role": role, "idx": idx},
                now - timedelta(hours=6) + timedelta(seconds=idx),
            )
            input_snaps[role] = snap
        data_snap = _insert_snapshot(conn, "colombia_raw", {"events": {}}, now - timedelta(hours=7))

        def make_run(tag, issued, fp, tamper=False):
            analysis = {
                "summary": {"version": config.VERSION},
                "tier_a": [], "tier_b": [], "tier_c": [],
                "candidate_audit": [_obs_candidate(
                    match_key=f"BOS_vs_LAL_{tag}",
                    canonical_offer_id=f"offer-{tag}",
                    raw_probability=0.45,
                )],
            }
            built = build_observations(analysis, issued, fp, data_snap["id"], include_relation_meta=False)
            for obs in built:
                _insert_observation_row(conn, obs)
            _insert_prediction_row(conn, f"pred-{tag}", issued, fp, data_snap["id"], match_key=f"BOS_vs_LAL_{tag}")
            saved_analysis = copy.deepcopy(analysis)
            if tamper:
                saved_analysis["candidate_audit"][0]["raw_probability"] = 0.41
            picks = _insert_snapshot(conn, "picks", saved_analysis, issued + timedelta(seconds=1))
            input_list = [{
                "role": role,
                "snapshot_id": input_snaps[role]["id"],
                "snapshot_kind": input_snaps[role]["kind"],
                "captured_at": input_snaps[role]["created_at"].isoformat(),
                "payload_sha256": input_snaps[role]["sha256"],
            } for role in ROLES]
            manifest_payload = {
                "kind": "analysis_run_manifest", "manifest_version": "1.0",
                "run_id": f"picks:{picks['id']}", "created_at": (issued + timedelta(seconds=2)).isoformat(),
                "picks_snapshot_id": picks["id"], "reconciled_raw_snapshot_id": data_snap["id"],
                "analysis_time_utc": (issued - timedelta(seconds=5)).isoformat(),
                "model_version": config.VERSION, "policy": config.MODEL_POLICY,
                "model_fingerprint": fp, "config_sha256": "cfg", "config_values": {},
                "trial_state": {"state": "closed", "experiment_id": None},
                "input_snapshots": input_list,
                "prediction_ids": [f"pred-{tag}"],
            }
            manifest = _insert_snapshot(conn, "analysis_run_manifest", manifest_payload, issued + timedelta(seconds=3))
            return built, manifest

        exact_built, exact_manifest = make_run("exact", old_exact_issued, fp_exact, tamper=False)
        tamper_built, tamper_manifest = make_run("tamper", old_tamper_issued, fp_tamper, tamper=True)
        # An older observation without manifest remains reconstruction limited.
        limited_analysis = {
            "summary": {"version": config.VERSION}, "tier_a": [], "tier_b": [], "tier_c": [],
            "candidate_audit": [_obs_candidate(match_key="BOS_vs_LAL_limited", canonical_offer_id="offer-limited")],
        }
        limited_built = build_observations(
            limited_analysis, limited_issued, fp_limited, data_snap["id"], include_relation_meta=False
        )
        for obs in limited_built:
            _insert_observation_row(conn, obs)
    before = backfill_observation_lineage(db.db_path, dry_run=True, now=now)
    assert before["linked_observations"] == len(exact_built)
    assert before["remaining_unlinked"]["total"] == len(tamper_built) + len(limited_built)
    assert before["db_sha256_before"] == before["db_sha256_after"]
    assert before["after_counts"]["observation_lineage"] == 0
    result = backfill_observation_lineage(db.db_path, now=now)
    assert result["linked_observations"] == len(exact_built)
    assert result["remaining_unlinked"]["total"] == len(tamper_built) + len(limited_built)
    assert result["mutation"] == {"predictions_updated": 0, "observations_updated": 0, "snapshots_updated": 0}
    by_manifest = {m["manifest_snapshot_id"]: m for m in result["manifests"]}
    assert by_manifest[exact_manifest["id"]]["status"] == "matched_exact"
    assert by_manifest[tamper_manifest["id"]]["status"] == "skipped"
    assert by_manifest[tamper_manifest["id"]]["reason"] == "exact_observation_set_match_failed"
    conn = db._connect()
    try:
        linked_ids = {r["observation_id"] for r in conn.execute("SELECT observation_id FROM observation_lineage")}
        assert linked_ids == {o["id"] for o in exact_built}
        for obs in tamper_built + limited_built:
            assert obs["id"] not in linked_ids
            resolved = resolve_observation_lineage(conn, obs["id"], include_source_rows=False)
            assert resolved["status"] == "reconstruction_limited"
        resolved_exact = resolve_observation_lineage(conn, exact_built[0]["id"], include_source_rows=True)
        assert resolved_exact["status"] == "complete"
        assert resolved_exact["policy"] == "observation_lineage_manifest_reconstruction_v1"
        # Snapshot protection covers manifest/picks/input snapshots even for old runs.
        for sid in (exact_manifest["id"], by_manifest[exact_manifest["id"]]["picks_snapshot_id"], data_snap["id"]):
            with pytest.raises(sqlite3.IntegrityError):
                with db._transaction() as c:
                    c.execute("DELETE FROM snapshots WHERE id=?", (sid,))
    finally:
        conn.close()
    rerun = backfill_observation_lineage(db.db_path, now=now + timedelta(minutes=1))
    assert rerun["linked_observations"] == result["linked_observations"]
    assert rerun["db_sha256_before"] == rerun["db_sha256_after"]
    report = calibration_audit.assess_snapshots_quality(db, now=now)
    totals = report["lineage"]["observation_lineage"]["totals"]
    assert totals["pre_contract_total"] == 3
    assert totals["pre_contract_backfill_complete"] == len(exact_built)
    assert totals["pre_contract_reconstruction_limited"] == 2
    assert report["lineage"]["real_failures"]["observation_lineage_metadata_contradictions"] == 0
    limited_badge = next(b for b in report["badges"] if b["code"] == "diagnostic_observations_reconstruction_limited")
    assert limited_badge["level"] == "warning"
    assert limited_badge["details"]["pre_contract_reconstruction_limited"] == 2
    assert limited_badge["details"]["pre_contract_backfill_complete"] == len(exact_built)


def test_apply_trial_policy_is_idempotent_and_picks_api_dedupes_legacy_warnings(monkeypatch, tmp_path):
    status = {"state": "closed", "status": "closed", "experimental_state": "not_activated"}
    pick = {
        "match_key": "BOS_vs_LAL_2026-12-18", "market_style": "two_way", "needs_review": True,
        "bettable": True, "signal_status": "BETTABLE", "tier": "B",
        "model_probability": 0.64, "market_probability": 0.58, "odds": 1.8,
        "warnings": ["Prueba no iniciada, pausada o finalizada", "Prueba no iniciada, pausada o finalizada"],
        "payout": {"stake_cop": 500},
    }
    analysis = {"tier_a": [], "tier_b": [copy.deepcopy(pick)], "tier_c": [], "summary": {}}
    baseline = copy.deepcopy(analysis)
    for _ in range(3):
        apply_trial_policy(analysis, status)
    result_pick = analysis["tier_b"][0]
    assert result_pick["warnings"].count("Prueba no iniciada, pausada o finalizada") == 1
    assert sum(1 for d in result_pick["warning_details"] if d["code"] == "trial_not_active") == 1
    assert result_pick["warning_details"][0]["scope"] == "BOS_vs_LAL_2026-12-18"
    assert result_pick["signal_status"] == "PAPER_SIGNAL" and result_pick["bettable"] is False
    assert result_pick["payout"]["stake_cop"] == 0
    assert result_pick["model_probability"] == pytest.approx(baseline["tier_b"][0]["model_probability"])
    assert result_pick["market_probability"] == pytest.approx(baseline["tier_b"][0]["market_probability"])
    assert result_pick["odds"] == baseline["tier_b"][0]["odds"]
    assert result_pick["tier"] == baseline["tier_b"][0]["tier"]

    # Snapshot persisted by the previous code already had duplicated warnings.
    server, client, db = _serve_client(monkeypatch, tmp_path)
    try:
        fp = model_fingerprint()
        future = (datetime.now(timezone.utc) + timedelta(hours=4)).isoformat()
        legacy_pick = {
            "kind": "prop", "tier": "B", "player": "Snapshot Player", "match_key": "BOS_vs_LAL_2026-12-18",
            "market_code": "player_points", "side": "over", "line": 20.5,
            "bookmaker": "BetPlay", "odds": 1.9, "start_time": future,
            "model_probability": 0.61, "market_probability": 0.54, "push_probability": 0.0,
            "stats_prob_pct": 60, "market_prob_pct": 54, "est_prob_pct": 61,
            "market_style": "two_way", "needs_review": True, "bettable": False,
            "signal_status": "PAPER_SIGNAL", "tier": "B",
            "warnings": ["Prueba no iniciada, pausada o finalizada", "Prueba no iniciada, pausada o finalizada"],
            "payout": {"stake_cop": 0, "return_cop": 0, "profit_cop": 0},
        }
        snapshot_payload = {
            "summary": {"version": config.VERSION, "model_fingerprint": fp, "tier_b_count": 1},
            "tier_a": [], "tier_b": [legacy_pick], "tier_c": [],
            "parlays": [], "paper_parlays": [],
        }
        db.save_snapshot("picks", snapshot_payload)
        response = client.get("/api/nba/picks")
        assert response.status_code == 200
        body = response.json()
        api_pick = body["tier_b"][0]
        assert api_pick["warnings"].count("Prueba no iniciada, pausada o finalizada") == 1
        assert sum(1 for d in api_pick.get("warning_details", []) if d["code"] == "trial_not_active") == 1
        assert api_pick["signal_status"] == "PAPER_SIGNAL" and api_pick["bettable"] is False
        assert api_pick["model_probability"] == pytest.approx(0.61)
        # La API pública sanea claves *_cop; el stake queda bloqueado por estado/paper.
        assert api_pick["payout"].get("stake_cop", 0) == 0
        assert api_pick["bettable"] is False and api_pick["signal_status"] == "PAPER_SIGNAL"
        # Aplicar de nuevo sobre la misma respuesta no acumula avisos.
        once = copy.deepcopy(api_pick)
        apply_trial_policy({"tier_a": [], "tier_b": [api_pick], "tier_c": [], "summary": {}}, {"state": "closed"})
        assert api_pick["warnings"] == once["warnings"]
        assert api_pick["warning_details"] == once["warning_details"]
    finally:
        client.close()


def _refresh_fixture_payloads(now):
    from zoneinfo import ZoneInfo
    start = now + timedelta(hours=4)
    date_et = start.astimezone(ZoneInfo("America/New_York")).date().isoformat()
    match_key = f"LAL_vs_MIN_{date_et}"
    stats = {
        "test player": {
            "player": "Test Player", "team": "MIN", "player_id": "p1", "min_season": 32.0, "gp": 12,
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
    }
    team_metrics = {"MIN": {"pace": 100.0, "def_rtg": 108.0}, "LAL": {"pace": 101.0, "def_rtg": 110.0}}
    base = {
        "match_key": match_key, "home_abbr": "MIN", "away_abbr": "LAL",
        "player": "Test Player", "canonical_player": "Test Player",
        "market": "player_points", "line": 20.5, "line_label": "20.5",
        "over_odds": 1.9, "under_odds": 1.95, "bookmaker": "BetPlay",
        "captured_at": now.isoformat(), "start_time": start.isoformat(), "is_live": False,
        "source_format": "over_under", "period": "full_game_including_overtime", "overtime_included": True,
        "rules_signature": "player_points|kambi_full_game_including_overtime",
    }
    raw = {
        "events": {match_key: {"start_time": start.isoformat(), "home_abbr": "MIN", "away_abbr": "LAL",
                               "game_state": "pre"}},
        "props": [dict(base), {**base, "player": "Rival Player", "canonical_player": "Rival Player"}],
        "markets": [], "book_counts": {}, "errors": {}, "scraper_stats": {},
    }
    return match_key, stats, team_metrics, raw


def _patch_refresh_collectors(monkeypatch, now, match_key, raw):
    from api import server
    from collectors import schedule_consensus
    import collectors.availability as avail_mod

    monkeypatch.setattr(server, "fetch_all_colombia", lambda **kwargs: copy.deepcopy(raw))
    monkeypatch.setattr(server, "fetch_nba_injuries", lambda **kwargs: {"by_player": {}, "by_team": {}})
    monkeypatch.setattr(avail_mod, "enrich_availability", lambda injuries, player_stats, events: {
        **injuries, "official_report_at": now.isoformat(),
        "by_event": {match_key: {"teams": {"MIN": "submitted", "LAL": "submitted"},
                                 "by_team": {"MIN": [], "LAL": []}}},
    })
    monkeypatch.setattr(avail_mod, "enrich_schedule", lambda data, now=None: data)
    monkeypatch.setattr(server, "fetch_back_to_back_teams",
                        lambda *args, **kwargs: {"team_b2b_type": {}, "team_b2b_by_date": {}})
    monkeypatch.setattr(schedule_consensus, "fetch_schedule", lambda db: {"games": []})
    monkeypatch.setattr(schedule_consensus, "reconcile_schedule", lambda data, official: data)


def test_refresh_captures_enriched_player_stats_snapshot_for_exact_replay(tmp_path, monkeypatch):
    from api import server
    from tools.replay_analysis import replay_run

    now = datetime.now(timezone.utc)
    match_key, stats, team_metrics, raw = _refresh_fixture_payloads(now)
    db_path = tmp_path / "fresh-stats.sqlite"
    db = Database(str(db_path))
    monkeypatch.setattr(server, "db", db)
    _patch_refresh_collectors(monkeypatch, now, match_key, raw)
    monkeypatch.setattr(server, "fetch_player_baselines", lambda: copy.deepcopy(stats))
    monkeypatch.setattr(server, "fetch_team_advanced_metrics", lambda: copy.deepcopy(team_metrics))
    # fetch_player_positions devuelve posiciones sin mutar; build_player_std_snapshot
    # escribe entry["position"] en player_stats antes de la inferencia.
    monkeypatch.setattr(server, "fetch_player_positions", lambda *a, **k: {"test player": "C"})
    from zoneinfo import ZoneInfo
    fixture_start = datetime.fromisoformat(raw["events"][match_key]["start_time"])
    scope_day = "today" if fixture_start.astimezone(ZoneInfo("America/Bogota")).date() == now.astimezone(ZoneInfo("America/Bogota")).date() else "tomorrow"
    refresh = server.perform_refresh(True, scope_day=scope_day)
    assert refresh["ok"] is True
    manifest_id = refresh["analysis_run_manifest_snapshot_id"]
    conn = db._connect()
    try:
        manifest = json.loads(conn.execute(
            "SELECT payload_json FROM snapshots WHERE id=?", (manifest_id,)
        ).fetchone()["payload_json"])
        roles = {i["role"]: i["snapshot_id"] for i in manifest["input_snapshots"]}
        ps_payload = json.loads(conn.execute(
            "SELECT payload_json FROM snapshots WHERE id=?", (roles["player_stats"],)
        ).fetchone()["payload_json"])
        std_payload = json.loads(conn.execute(
            "SELECT payload_json FROM snapshots WHERE id=?", (roles["player_std"],)
        ).fetchone()["payload_json"])
        assert ps_payload["test player"]["position"] == "C"
        assert std_payload["test player"]["position"] == "C"
    finally:
        conn.close()
    final = replay_run(db_path, manifest_snapshot_id=manifest_id)
    assert final["status"] == "reproducible" and final["reproducible"] is True, json.dumps({
        "reasons": final.get("reasons"),
        "diff_counts": (final.get("comparison") or {}).get("difference_counts"),
        "missing_inputs": final.get("missing_inputs"),
    }, ensure_ascii=False, default=str)[:3000]
    assert final["comparison"]["total_differences"] == 0
    assert final["comparison"]["observations_vs_db"]["status"] == "matched"
    assert final["comparison"]["observations_vs_db"]["lineage_ok"] is True


def test_refresh_cached_player_stats_mutation_is_captured_in_new_snapshot(tmp_path, monkeypatch):
    from api import server
    from tools.replay_analysis import replay_run

    now = datetime.now(timezone.utc)
    match_key, stats, team_metrics, raw = _refresh_fixture_payloads(now)
    db_path = tmp_path / "cached-stats.sqlite"
    db = Database(str(db_path))
    monkeypatch.setattr(server, "db", db)
    old = (now - timedelta(days=2)).isoformat()
    with db._transaction() as conn:
        for kind, payload, created in (
            ("player_stats", stats, now.isoformat()),
            ("team_metrics", team_metrics, now.isoformat()),
            # player_std vencido fuerza fetch_player_positions/build_player_std_snapshot
            # sobre el player_stats cacheado (mutado en sitio).
            ("player_std", {"test player": {"position": "SF", "stats": {}}}, old),
        ):
            conn.execute(
                "INSERT INTO snapshots (created_at, kind, payload_json) VALUES (?, ?, ?)",
                (created, kind, json.dumps(payload)),
            )
        cached_ps_id = conn.execute(
            "SELECT MAX(id) FROM snapshots WHERE kind='player_stats'"
        ).fetchone()[0]
    _patch_refresh_collectors(monkeypatch, now, match_key, raw)
    monkeypatch.setattr(server, "fetch_player_baselines",
                        lambda: (_ for _ in ()).throw(AssertionError("no debe descargar stats frescas")))
    monkeypatch.setattr(server, "fetch_player_positions", lambda *a, **k: {"test player": "C"})
    from zoneinfo import ZoneInfo
    fixture_start = datetime.fromisoformat(raw["events"][match_key]["start_time"])
    scope_day = "today" if fixture_start.astimezone(ZoneInfo("America/Bogota")).date() == now.astimezone(ZoneInfo("America/Bogota")).date() else "tomorrow"
    refresh = server.perform_refresh(False, scope_day=scope_day)
    assert refresh["ok"] is True
    manifest_id = refresh["analysis_run_manifest_snapshot_id"]
    conn = db._connect()
    try:
        manifest = json.loads(conn.execute(
            "SELECT payload_json FROM snapshots WHERE id=?", (manifest_id,)
        ).fetchone()["payload_json"])
        roles = {i["role"]: i["snapshot_id"] for i in manifest["input_snapshots"]}
        assert roles["player_stats"] != cached_ps_id
        ps_payload = json.loads(conn.execute(
            "SELECT payload_json FROM snapshots WHERE id=?", (roles["player_stats"],)
        ).fetchone()["payload_json"])
        assert ps_payload["test player"]["position"] == "C"
    finally:
        conn.close()
    final = replay_run(db_path, manifest_snapshot_id=manifest_id)
    assert final["status"] == "reproducible" and final["reproducible"] is True, json.dumps({
        "reasons": final.get("reasons"),
        "diff_counts": (final.get("comparison") or {}).get("difference_counts"),
        "missing_inputs": final.get("missing_inputs"),
    }, ensure_ascii=False, default=str)[:3000]
    assert final["comparison"]["observations_vs_db"]["status"] == "matched"


def test_conflict_identity_normalization_rule_is_explicit_and_preserves_ambiguity():
    now = datetime(2026, 12, 17, 22, 0, tzinfo=timezone.utc)
    events = {
        "M1_2026-12-17": {"home_abbr": "BOS", "away_abbr": "LAL",
                          "start_time": "2026-12-18T00:00:00+00:00"},
    }
    props = [{"match_key": "M1_2026-12-17"}]
    snapshot = {
        "id": 9, "created_at": now.isoformat(),
        "data": {
            "fetched_at": now.isoformat(), "official_report_at": now.isoformat(),
            "by_player": {
                "label guy": {
                    "player": "Label Guy", "canonical_player": "Label Guy", "team": "BOS",
                    "status": "DAY-TO-DAY", "updated_at": now.isoformat(),
                    "detail": "Questionable for tonight.",
                },
                "wrong team": {
                    "player": "Wrong Team", "canonical_player": "Wrong Team", "team": "BOS",
                    "status": "OUT", "updated_at": now.isoformat(),
                    "detail": "Team announcement.",
                },
            },
            "by_team": {},
            "by_event": {
                "M1_2026-12-17": {
                    "teams": {"BOS": "submitted", "LAL": "submitted"},
                    "by_team": {
                        "BOS": [
                            {"player": "Label Guy", "canonical_player": "Label Guy", "team": "BOS",
                             "status": "QUESTIONABLE", "updated_at": now.isoformat(),
                             "detail": "NBA official", "source": "NBA oficial"},
                        ],
                        "LAL": [
                            {"player": "Wrong Team", "canonical_player": "Wrong Team", "team": "LAL",
                             "status": "QUESTIONABLE", "updated_at": now.isoformat(),
                             "detail": "NBA official", "source": "NBA oficial"},
                        ],
                    },
                },
            },
        },
    }
    report = calibration_audit.assess_injuries_quality(snapshot, now=now, events=events, props=props)
    conflicts = {c["player"]: c for c in report["details"]["conflicts"]}
    label = conflicts["Label Guy"]
    assert label["rule"] == "status_family_equivalence"
    assert label["association_status"] == "matched_exact_canonical_name_and_team"
    assert label["clinical_equivalence_claimed"] is False
    assert "no se afirma equivalencia clínica" in label["rule_description"]
    assert label["unresolved"] is True
    wrong = conflicts["Wrong Team"]
    assert wrong["rule"] == "team_mismatch"
    assert wrong["association_status"] == "ambiguous"
    assert wrong["clinical_equivalence_claimed"] is False
    assert wrong["unresolved"] is True
    breakdown = report["details"]["conflict_breakdown"]
    assert breakdown["association_status_counts"]["ambiguous"] == 1
    assert "GAME_TIME_UNCERTAIN" in breakdown["identity_or_normalization_rule"]
