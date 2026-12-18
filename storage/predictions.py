"""Append-only forecasts and prospective results, independent of snapshot retention."""
from datetime import datetime, timezone
import hashlib
import json
import math

import config
from utils.model_identity import (
    current_model_fingerprint,
    effective_config_sha256,
    effective_config_values,
)
from utils.player_aliases import canonical_player
from utils.teams import normalize_name
from storage.lineage_provenance import (
    ensure_schema as ensure_lineage_provenance_schema,
    record_emission_provenance,
    canonical_json as _canonical_json,
    sha256_text as _sha256_text,
)
from storage.observation_lineage import (
    OBSERVATION_CONTRACT_KEY,
    OBSERVATION_LINEAGE_POLICY,
    build_relation_metadata,
    ensure_schema as ensure_observation_lineage_schema,
    link_execution,
)


def _first_present(mapping, *keys):
    if not isinstance(mapping, dict):
        return None
    for key in keys:
        value = mapping.get(key)
        if value is not None:
            return value
    return None


def _finite_number(value):
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _probability_value(value, *, percent=False):
    if value is None:
        return None
    try:
        prob = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(prob):
        return None
    if percent or prob > 1.0:
        prob /= 100.0
    if prob < 0.0 or prob > 1.0:
        return None
    return prob


def build_observations(
    analysis,
    issued,
    fingerprint,
    data_snapshot_id,
    experiment_id=None,
    *,
    include_relation_meta=False,
):
    """Pure deterministic observation builder shared by emission, backfill and replay.

    When candidate_audit and a pick describe the same opportunity, both records
    are merged (union of available fields) instead of silently discarding one:
    field_sources records the canonical origin, field_conflicts preserves both
    values when they disagree with an explicit priority criterion, and
    probability_status/inference_stage distinguish pre-inference rejections
    (legitimately without probabilities) from incomplete computed observations.
    """
    if isinstance(issued, str):
        issued_dt = datetime.fromisoformat(issued.replace("Z", "+00:00"))
        if issued_dt.tzinfo is None:
            issued_dt = issued_dt.replace(tzinfo=timezone.utc)
        issued = issued_dt.astimezone(timezone.utc)
    analysis = analysis if isinstance(analysis, dict) else {}
    contributions = {}

    source_priority = {
        "input_rejections": 0,
        "candidate_audit": 1,
        "tier_a": 2,
        "tier_b": 2,
        "tier_c": 2,
    }
    inference_fields = {
        "projection", "base_projection", "std", "std_n", "stat_weight", "market_probability",
        "push_probability", "push_prob_pct", "model_probability", "calibrated_probability",
        "raw_probability", "raw_probability_legacy", "stats_probability", "stats_prob_pct",
        "prob_pct", "est_prob_pct", "market_prob_pct", "ev_pct", "tier",
    }

    def _values_equal(left, right):
        if isinstance(left, (int, float)) and isinstance(right, (int, float)) and not isinstance(left, bool) and not isinstance(right, bool):
            try:
                return abs(float(left) - float(right)) <= 1e-9
            except (TypeError, ValueError):
                return False
        return left == right

    def add(record, reject_reason=None, fallback_player_key=None, source_kind=None, source_index=None):
        if not isinstance(record, dict):
            return
        match_key = str(record.get("match_key") or "")
        player = str(record.get("player") or "")
        player_key = normalize_name(canonical_player(player)) if player else (fallback_player_key or "")
        market = str(record.get("market_code") or record.get("market") or "")
        side = record.get("side")
        line = _finite_number(_first_present(record, "line", "market_line"))
        reason = str(
            reject_reason
            or _first_present(record, "reject_reason", "observation_reason", "reason")
            or "observational"
        ).strip() or "observational"
        dedupe_key = (match_key, player_key, market, str(side or ""), line)
        contributions.setdefault(dedupe_key, []).append({
            "record": record,
            "source_kind": str(source_kind or "unknown"),
            "source_index": int(source_index) if isinstance(source_index, int) else 0,
            "derived_reason": reason,
        })

    for idx, record in enumerate(analysis.get("input_rejections") or []):
        if not isinstance(record, dict):
            continue
        add(record, reject_reason=record.get("reject_reason") or "input_rejected",
            source_kind="input_rejections", source_index=idx)

    for idx, record in enumerate(analysis.get("candidate_audit") or []):
        if not isinstance(record, dict):
            continue
        reason = str(record.get("reason") or "").strip().lower()
        rejected = bool(
            reason not in ("qualified", "accepted", "pick")
            or record.get("reject_reason")
            or record.get("unpaired_market")
            or record.get("observational")
        )
        if rejected:
            add(record, source_kind="candidate_audit", source_index=idx)

    for bucket in ("tier_a", "tier_b", "tier_c"):
        for idx, pick in enumerate(analysis.get(bucket) or []):
            if not isinstance(pick, dict):
                continue
            reason = None
            if pick.get("reject_reason"):
                reason = pick.get("reject_reason")
            elif pick.get("market_style") == "one_sided":
                reason = "one_sided"
            elif pick.get("needs_review"):
                reason = "needs_review"
            elif str(pick.get("signal_status") or "").upper() in (
                "PAPER_SIGNAL", "REVIEW_BLOCKED", "OBSERVATIONAL", "REJECTED",
            ):
                reason = str(pick.get("signal_status")).lower()
            elif pick.get("bettable") is False:
                reason = "not_bettable"
            elif pick.get("observational"):
                reason = "observational"
            if reason is not None:
                add(pick, reject_reason=reason, source_kind=bucket, source_index=idx)

    observations = []
    for dedupe_key, entries in contributions.items():
        match_key, player_key, market, side_raw, line = dedupe_key
        # Sort ascending by explicit source priority; last wins canonical values.
        ordered = sorted(
            entries,
            key=lambda item: (source_priority.get(item["source_kind"], 1), item["source_index"]),
        )
        all_keys = []
        for item in ordered:
            for key in item["record"].keys():
                if key not in all_keys:
                    all_keys.append(key)
        merged = {}
        field_sources = {}
        field_sources_all = {}
        field_conflicts = {}
        for key in all_keys:
            present_entries = [item for item in ordered if item["record"].get(key) is not None]
            if not present_entries:
                continue
            chosen_item = present_entries[-1]
            chosen_value = chosen_item["record"].get(key)
            merged[key] = chosen_value
            field_sources[key] = chosen_item["source_kind"]
            field_sources_all[key] = [item["source_kind"] for item in present_entries]
            distinct = []
            for item in present_entries:
                value = item["record"].get(key)
                if not any(_values_equal(value, existing) for existing in distinct):
                    distinct.append(value)
            if len(distinct) > 1:
                values_by_source = {}
                values_detail = []
                for item in present_entries:
                    value = item["record"].get(key)
                    values_by_source[item["source_kind"]] = value
                    values_detail.append({
                        "source_kind": item["source_kind"],
                        "source_index": item["source_index"],
                        "value": value,
                    })
                field_conflicts[key] = {
                    "values_by_source": values_by_source,
                    "values": values_detail,
                    "chosen_source": chosen_item["source_kind"],
                    "chosen_value": chosen_value,
                    "criterion": "source_priority_pick>candidate_audit>input_rejections (last index within same kind)",
                }

        canonical_entry = ordered[-1]
        reason = canonical_entry["derived_reason"]
        reason_values = {}
        for item in ordered:
            if item["derived_reason"] != reason:
                reason_values[item["source_kind"]] = item["derived_reason"]
        if reason_values:
            reason_values[canonical_entry["source_kind"]] = reason
            field_conflicts["reject_reason"] = {
                "values_by_source": reason_values,
                "chosen_source": canonical_entry["source_kind"],
                "chosen_value": reason,
                "criterion": "source_priority_pick>candidate_audit>input_rejections for derived reject_reason",
            }
        merged["reject_reason"] = reason
        field_sources["reject_reason"] = canonical_entry["source_kind"]
        field_sources_all["reject_reason"] = [item["source_kind"] for item in ordered]

        # Preserve legacy probability parsing/fallbacks (backward compatible) while
        # recording whether raw/calibrated values were genuinely present.
        explicit_calibrated = _probability_value(merged.get("calibrated_probability"))
        if explicit_calibrated is None:
            explicit_calibrated = _probability_value(merged.get("model_probability"))
        if explicit_calibrated is None:
            explicit_calibrated = _probability_value(
                _first_present(merged, "prob_pct", "est_prob_pct"), percent=True
            )
        explicit_raw = _probability_value(merged.get("raw_probability"))
        if explicit_raw is None:
            explicit_raw = _probability_value(merged.get("stats_probability"))
        if explicit_raw is None:
            explicit_raw = _probability_value(merged.get("stats_prob_pct"), percent=True)
        calibrated = explicit_calibrated
        raw = explicit_raw
        if raw is None:
            raw = calibrated
        if calibrated is None:
            calibrated = raw

        has_inference_fields = any(
            merged.get(key) is not None for key in inference_fields
        )
        only_pre_inference = all(item["source_kind"] == "input_rejections" for item in ordered)
        inference_stage = (
            "pre_inference_rejection"
            if only_pre_inference and not has_inference_fields
            else "post_inference_observation"
        )
        if inference_stage == "pre_inference_rejection" and explicit_raw is None and explicit_calibrated is None:
            probability_status = "legitimately_absent_pre_inference"
        elif explicit_raw is not None and explicit_calibrated is not None:
            probability_status = "computed_complete"
        elif has_inference_fields or not only_pre_inference:
            probability_status = "computed_incomplete"
        else:
            probability_status = "legitimately_absent_pre_inference"

        payload = dict(merged)
        payload["reject_reason"] = reason
        payload.setdefault("data_snapshot_id", data_snapshot_id)
        payload["observation_contract"] = "observations_merge_v2"
        payload["inference_stage"] = inference_stage
        payload["probability_status"] = probability_status
        payload["field_sources"] = field_sources
        payload["field_sources_all"] = field_sources_all
        payload["field_conflicts"] = field_conflicts
        payload["contributing_sources"] = [
            {
                "source_kind": item["source_kind"],
                "source_index": item["source_index"],
                "derived_reason": item["derived_reason"],
            }
            for item in ordered
        ]
        obs_id = hashlib.sha256(json.dumps({
            "issued_at": issued.isoformat(),
            "match_key": match_key,
            "player_key": player_key,
            "market": market,
            "side": side_raw,
            "line": line,
            "reject_reason": reason,
            "model_fingerprint": fingerprint,
        }, sort_keys=True, default=str).encode()).hexdigest()
        player = str(merged.get("player") or canonical_entry["record"].get("player") or "")
        line_value = _first_present(merged, "line", "market_line")
        if line_value is None:
            line_value = line
        bookmaker = _first_present(merged, "bookmaker")
        if bookmaker is None and isinstance(merged.get("best"), dict):
            bookmaker = merged["best"].get("book")
        observation = {
            "id": obs_id,
            "issued_at": issued.isoformat(),
            "match_key": match_key,
            "player": player,
            "player_key": player_key,
            "market": market,
            "side": side_raw,
            "line": _finite_number(line_value),
            "market_line": _finite_number(line_value),
            "odds": _finite_number(merged.get("odds")),
            "bookmaker": str(bookmaker) if bookmaker is not None else None,
            "tier": merged.get("tier"),
            "raw_probability": raw,
            "calibrated_probability": calibrated,
            "reject_reason": reason,
            "data_snapshot_id": data_snapshot_id,
            "model_fingerprint": fingerprint,
            "experiment_id": experiment_id,
            "payload_json": json.dumps(payload, ensure_ascii=False, default=str),
        }
        if include_relation_meta:
            observation["relation_meta"] = build_relation_metadata(
                canonical_entry["record"], observation, analysis=analysis,
                source_kind=canonical_entry["source_kind"],
                source_index=canonical_entry["source_index"],
            )
        observations.append(observation)
    return observations

class PredictionStore:
    def _init_prediction_schema(self, conn):
        for name in ("operation_id", "request_hash", "prediction_id"):
            self._ensure_column(conn, "bets", name, "TEXT")
        self._ensure_column(conn, "bets", "risk_override", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column(conn, "bets", "execution_context", "TEXT")
        conn.executescript("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_bets_operation ON bets(operation_id);
            CREATE TABLE IF NOT EXISTS predictions (
                id TEXT PRIMARY KEY, issued_at TEXT NOT NULL, start_time TEXT NOT NULL,
                model_version TEXT NOT NULL, model_fingerprint TEXT NOT NULL,
                outcome_key TEXT NOT NULL, match_key TEXT NOT NULL, player_key TEXT NOT NULL,
                market TEXT NOT NULL, side TEXT NOT NULL, line REAL NOT NULL,
                bookmaker TEXT NOT NULL, odds REAL NOT NULL, p_model REAL NOT NULL,
                p_market REAL NOT NULL, p_push REAL NOT NULL, eligible INTEGER NOT NULL,
                payload_json TEXT NOT NULL, data_snapshot_id INTEGER,
                experiment_id TEXT
            );
            CREATE TABLE IF NOT EXISTS prediction_results (
                prediction_id TEXT PRIMARY KEY REFERENCES predictions(id),
                actual_value REAL NOT NULL, result TEXT NOT NULL, settled_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS prediction_observations (
                id TEXT PRIMARY KEY, issued_at TEXT NOT NULL,
                match_key TEXT NOT NULL, player TEXT NOT NULL, player_key TEXT NOT NULL,
                market TEXT NOT NULL, side TEXT, line REAL, market_line REAL,
                odds REAL, bookmaker TEXT, tier TEXT,
                raw_probability REAL, calibrated_probability REAL,
                reject_reason TEXT NOT NULL, data_snapshot_id INTEGER,
                model_fingerprint TEXT NOT NULL, payload_json TEXT NOT NULL,
                experiment_id TEXT
            );
            CREATE TABLE IF NOT EXISTS prediction_lineage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                prediction_id TEXT NOT NULL,
                snapshot_id INTEGER NOT NULL,
                role TEXT NOT NULL,
                snapshot_kind TEXT,
                provider TEXT,
                captured_at TEXT NOT NULL,
                issued_at TEXT NOT NULL,
                transformation TEXT,
                model_fingerprint TEXT NOT NULL,
                payload_sha256 TEXT,
                metadata_json TEXT NOT NULL DEFAULT '{}',
                UNIQUE(prediction_id, role, snapshot_id)
            );
            CREATE TABLE IF NOT EXISTS prediction_invalidations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                target_type TEXT NOT NULL CHECK(target_type IN ('prediction','observation')),
                target_id TEXT NOT NULL,
                invalidated_at TEXT NOT NULL,
                reason TEXT NOT NULL,
                policy TEXT NOT NULL,
                evidence_json TEXT NOT NULL DEFAULT '{}',
                actor TEXT,
                model_fingerprint TEXT,
                UNIQUE(target_type, target_id)
            );
            CREATE INDEX IF NOT EXISTS idx_prediction_invalidations_target
                ON prediction_invalidations(target_type, target_id);
            CREATE TRIGGER IF NOT EXISTS predictions_no_update BEFORE UPDATE ON predictions
            BEGIN SELECT RAISE(ABORT, 'predictions are immutable'); END;
            CREATE TRIGGER IF NOT EXISTS predictions_no_delete BEFORE DELETE ON predictions
            BEGIN SELECT RAISE(ABORT, 'predictions are immutable'); END;
            CREATE TRIGGER IF NOT EXISTS prediction_results_no_update BEFORE UPDATE ON prediction_results
            BEGIN SELECT RAISE(ABORT, 'prediction results are immutable'); END;
            CREATE TRIGGER IF NOT EXISTS prediction_results_no_delete BEFORE DELETE ON prediction_results
            BEGIN SELECT RAISE(ABORT, 'prediction results are immutable'); END;
            CREATE TRIGGER IF NOT EXISTS prediction_observations_no_update BEFORE UPDATE ON prediction_observations
            BEGIN SELECT RAISE(ABORT, 'prediction observations are immutable'); END;
            CREATE TRIGGER IF NOT EXISTS prediction_observations_no_delete BEFORE DELETE ON prediction_observations
            BEGIN SELECT RAISE(ABORT, 'prediction observations are immutable'); END;
            CREATE TRIGGER IF NOT EXISTS prediction_lineage_no_update BEFORE UPDATE ON prediction_lineage
            BEGIN SELECT RAISE(ABORT, 'prediction lineage is immutable'); END;
            CREATE TRIGGER IF NOT EXISTS prediction_lineage_no_delete BEFORE DELETE ON prediction_lineage
            BEGIN SELECT RAISE(ABORT, 'prediction lineage is immutable'); END;
            CREATE TRIGGER IF NOT EXISTS prediction_invalidations_no_update BEFORE UPDATE ON prediction_invalidations
            BEGIN SELECT RAISE(ABORT, 'prediction invalidations are immutable'); END;
            CREATE TRIGGER IF NOT EXISTS prediction_invalidations_no_delete BEFORE DELETE ON prediction_invalidations
            BEGIN SELECT RAISE(ABORT, 'prediction invalidations are immutable'); END;
        """)
        self._ensure_column(conn, "predictions", "data_snapshot_id", "INTEGER")
        self._ensure_column(conn, "predictions", "experiment_id", "TEXT")
        self._ensure_column(conn, "prediction_observations", "experiment_id", "TEXT")
        conn.executescript("""
            CREATE INDEX IF NOT EXISTS idx_prediction_model
                ON predictions(model_fingerprint, outcome_key, issued_at);
            CREATE INDEX IF NOT EXISTS idx_prediction_snapshot
                ON predictions(data_snapshot_id);
            CREATE INDEX IF NOT EXISTS idx_prediction_experiment
                ON predictions(experiment_id, issued_at);
            CREATE INDEX IF NOT EXISTS idx_observation_model
                ON prediction_observations(model_fingerprint, issued_at);
            CREATE INDEX IF NOT EXISTS idx_observation_snapshot
                ON prediction_observations(data_snapshot_id);
            CREATE INDEX IF NOT EXISTS idx_observation_match
                ON prediction_observations(match_key, issued_at);
            CREATE INDEX IF NOT EXISTS idx_prediction_lineage_prediction
                ON prediction_lineage(prediction_id);
            CREATE INDEX IF NOT EXISTS idx_prediction_lineage_snapshot
                ON prediction_lineage(snapshot_id);
        """)
        ensure_lineage_provenance_schema(conn)
        ensure_observation_lineage_schema(conn)

    @staticmethod
    def _bet_request_hash(payload):
        return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    @staticmethod
    def _snapshot_exists(conn, snapshot_id):
        if snapshot_id is None:
            return None
        try:
            ident = int(snapshot_id)
        except (TypeError, ValueError):
            return None
        row = conn.execute("SELECT id FROM snapshots WHERE id=?", (ident,)).fetchone()
        return int(row["id"]) if row else None

    @staticmethod
    def _parse_utc(value):
        if value is None:
            return None
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    @classmethod
    def _active_experiment_for_issue(cls, conn, issued, fingerprint):
        """Return experiment_id only for a currently open, matching window.

        A closed experiment or a prediction emitted after ends_at/closed_at is
        never linked retroactively. Existing rows without a link remain
        unlinked; membership is not inferred later from dates alone.
        """
        row = conn.execute(
            "SELECT experiment_id, fingerprint, model_fingerprint, started_at, "
            "ends_at, status, closed_at FROM trial_run WHERE id=1"
        ).fetchone()
        if row is None:
            return None
        if str(row["status"] or "open") != "open":
            return None
        experiment_id = row["experiment_id"]
        if not experiment_id:
            return None
        exp_fp = row["model_fingerprint"] or row["fingerprint"]
        if exp_fp and str(exp_fp) != str(fingerprint):
            return None
        if row["fingerprint"] and str(row["fingerprint"]) != str(fingerprint):
            return None
        start = cls._parse_utc(row["started_at"])
        end = cls._parse_utc(row["ends_at"])
        closed_at = cls._parse_utc(row["closed_at"])
        if start is None or end is None or issued is None:
            return None
        if issued < start or issued > end:
            return None
        if closed_at is not None and issued > closed_at:
            return None
        return str(experiment_id)

    def _normalize_lineage_specs(self, conn, source, analysis, issued, fingerprint):
        """Resolve durable input snapshot references captured at/before issue."""
        raw = source
        if raw is None and isinstance(analysis, dict):
            raw = analysis.get("input_lineage")
            if raw is None and isinstance(analysis.get("summary"), dict):
                raw = analysis["summary"].get("input_lineage")
        items = []
        if isinstance(raw, dict):
            for role, value in raw.items():
                if isinstance(value, dict):
                    item = dict(value)
                    item.setdefault("role", role)
                else:
                    item = {"role": role, "snapshot_id": value}
                items.append(item)
        elif isinstance(raw, (list, tuple)):
            for value in raw:
                if isinstance(value, dict):
                    items.append(dict(value))
        specs = []
        for item in items:
            role = str(item.get("role") or item.get("name") or "").strip()
            snapshot_id = item.get("snapshot_id", item.get("id"))
            if not role or snapshot_id is None:
                continue
            try:
                ident = int(snapshot_id)
            except (TypeError, ValueError):
                continue
            snap = conn.execute(
                "SELECT id, kind, created_at, payload_json FROM snapshots WHERE id=?",
                (ident,),
            ).fetchone()
            if snap is None:
                continue
            captured = self._parse_utc(snap["created_at"])
            # Never attach a snapshot created after the forecast was issued:
            # it could contain post-issue data and cannot explain this forecast.
            if captured is None or issued is None or captured > issued:
                continue
            metadata = item.get("metadata")
            if not isinstance(metadata, dict):
                metadata = {}
            specs.append({
                "snapshot_id": int(snap["id"]),
                "role": role,
                "snapshot_kind": snap["kind"],
                "provider": None if item.get("provider") is None else str(item.get("provider")),
                "captured_at": captured.isoformat(),
                "transformation": (
                    None if (item.get("transformation") or item.get("transform")) is None
                    else str(item.get("transformation") or item.get("transform"))
                ),
                "model_fingerprint": fingerprint,
                "payload_sha256": hashlib.sha256(str(snap["payload_json"]).encode("utf-8")).hexdigest(),
                "metadata_json": json.dumps(metadata, sort_keys=True, ensure_ascii=False, default=str),
            })
        # De-duplicate identical role/snapshot references deterministically.
        deduped = {}
        for spec in specs:
            key = (spec["role"], spec["snapshot_id"])
            deduped.setdefault(key, spec)
        return list(deduped.values())

    @staticmethod
    def _insert_lineage_rows(conn, prediction_id, specs, issued, fingerprint):
        for spec in specs:
            conn.execute(
                """INSERT OR IGNORE INTO prediction_lineage
                   (prediction_id, snapshot_id, role, snapshot_kind, provider,
                    captured_at, issued_at, transformation, model_fingerprint,
                    payload_sha256, metadata_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    prediction_id, spec["snapshot_id"], spec["role"],
                    spec["snapshot_kind"], spec["provider"], spec["captured_at"],
                    issued.isoformat(), spec["transformation"], fingerprint,
                    spec["payload_sha256"], spec["metadata_json"],
                ),
            )

    def _resolve_data_snapshot_id(self, conn, analysis, provided, issued, fingerprint):
        if provided is not None:
            resolved = self._snapshot_exists(conn, provided)
            if resolved is None:
                raise ValueError("data_snapshot_id inexistente")
            return resolved
        summary = analysis.get("summary") if isinstance(analysis, dict) else None
        candidate = analysis.get("data_snapshot_id") if isinstance(analysis, dict) else None
        if candidate is None and isinstance(summary, dict):
            candidate = summary.get("data_snapshot_id")
        if candidate is not None:
            resolved = self._snapshot_exists(conn, candidate)
            if resolved is not None:
                return resolved
        trial = conn.execute("SELECT data_snapshot_id FROM trial_run WHERE id=1").fetchone()
        if trial is not None and trial["data_snapshot_id"] is not None:
            resolved = self._snapshot_exists(conn, trial["data_snapshot_id"])
            if resolved is not None:
                return resolved
        row = conn.execute("SELECT id FROM snapshots ORDER BY id DESC LIMIT 1").fetchone()
        if row:
            return int(row["id"])
        # Garantiza linaje resoluble incluso en llamadas directas sin snapshot previo.
        payload = {
            "kind": "prediction_data_seed",
            "issued_at": issued.isoformat(),
            "model_fingerprint": fingerprint,
            "version": config.VERSION,
        }
        cur = conn.execute(
            "INSERT INTO snapshots (created_at, kind, payload_json) VALUES (?, ?, ?)",
            (
                issued.isoformat(), "prediction_data_seed",
                json.dumps(payload, sort_keys=True, ensure_ascii=False),
            ),
        )
        return int(cur.lastrowid)

    @staticmethod
    def _first_present(mapping, *keys):
        if not isinstance(mapping, dict):
            return None
        for key in keys:
            value = mapping.get(key)
            if value is not None:
                return value
        return None

    @classmethod
    def _probability(cls, value, *, percent=False):
        if value is None:
            return None
        try:
            prob = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(prob):
            return None
        if percent or prob > 1.0:
            prob /= 100.0
        if prob < 0.0 or prob > 1.0:
            return None
        return prob

    @staticmethod
    def _number(value):
        if value is None:
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return number if math.isfinite(number) else None

    def _build_observations(self, analysis, issued, fingerprint, data_snapshot_id, experiment_id=None):
        return build_observations(
            analysis, issued, fingerprint, data_snapshot_id,
            experiment_id=experiment_id, include_relation_meta=False,
        )

    def record_predictions(
        self,
        analysis,
        data_snapshot_id=None,
        model_fingerprint=None,
        lineage_snapshots=None,
        *,
        issued_at=None,
        execution_context=None,
        return_emission=False,
    ):
        if isinstance(issued_at, datetime):
            issued = issued_at
            if issued.tzinfo is None:
                issued = issued.replace(tzinfo=timezone.utc)
            issued = issued.astimezone(timezone.utc)
        elif isinstance(issued_at, str) and issued_at:
            parsed_issued = self._parse_utc(issued_at)
            issued = parsed_issued or datetime.now(timezone.utc)
        else:
            issued = datetime.now(timezone.utc)
        fingerprint = model_fingerprint or current_model_fingerprint(self)
        exec_ctx = dict(execution_context) if isinstance(execution_context, dict) else None
        with self._transaction() as conn:
            resolved_snapshot_id = self._resolve_data_snapshot_id(
                conn, analysis, data_snapshot_id, issued, fingerprint
            )
            experiment_id = self._active_experiment_for_issue(conn, issued, fingerprint)
            lineage_specs = self._normalize_lineage_specs(
                conn, lineage_snapshots, analysis, issued, fingerprint
            )
            emitted_prediction_ids = []
            emitted_observation_ids = []
            lineage_roles = [spec.get("role") for spec in lineage_specs if spec.get("role")]
            for bucket in ("tier_a", "tier_b", "tier_c"):
                for pick in analysis.get(bucket) or []:
                    if pick.get("kind") != "prop":
                        continue
                    try:
                        start = datetime.fromisoformat(str(pick["start_time"]).replace("Z", "+00:00"))
                        if start.tzinfo is None:
                            start = start.replace(tzinfo=timezone.utc)
                        if start <= issued:
                            continue
                        p_model = float(pick.get("model_probability", float(pick["est_prob_pct"]) / 100))
                        p_market = float(pick.get("market_probability", float(pick["market_prob_pct"]) / 100))
                        p_push = float(pick.get("push_probability", float(pick.get("push_prob_pct") or 0) / 100))
                        odds, line = float(pick["odds"]), float(pick["line"])
                        if (not all(math.isfinite(x) for x in (p_model, p_market, p_push, odds, line))
                                or not 0 < p_model < 1 or not 0 < p_market < 1 or odds <= 1):
                            continue
                        player = normalize_name(canonical_player(pick["player"]))
                        outcome = json.dumps([pick["match_key"], player, pick["market_code"], line])
                        payload = {**pick, "issued_at": issued.isoformat(), "model_version": config.VERSION,
                                   "model_fingerprint": fingerprint,
                                   "data_snapshot_id": resolved_snapshot_id}
                        if experiment_id is not None:
                            payload["experiment_id"] = experiment_id
                        ident = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()
                        cur = conn.execute("""INSERT OR IGNORE INTO predictions
                            (id, issued_at, start_time, model_version, model_fingerprint, outcome_key,
                             match_key, player_key, market, side, line, bookmaker, odds, p_model,
                             p_market, p_push, eligible, payload_json, data_snapshot_id, experiment_id)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                            (ident, issued.isoformat(), start.isoformat(), config.VERSION, fingerprint,
                             outcome, pick["match_key"], player, pick["market_code"], pick["side"],
                             line, pick["bookmaker"], odds, p_model, p_market, p_push,
                             int(not pick.get("needs_review") and pick.get("market_style", "two_way") == "two_way"),
                             json.dumps(payload, ensure_ascii=False, default=str), resolved_snapshot_id,
                             experiment_id))
                        if cur.rowcount:
                            self._bump_trial_prediction_count(conn, fingerprint, issued, experiment_id)
                        if lineage_specs:
                            self._insert_lineage_rows(conn, ident, lineage_specs, issued, fingerprint)
                        emitted_prediction_ids.append(ident)
                        pick["prediction_id"] = ident
                    except (KeyError, TypeError, ValueError):
                        continue
            observations = build_observations(
                analysis, issued, fingerprint, resolved_snapshot_id,
                experiment_id=experiment_id, include_relation_meta=True,
            )
            for observation in observations:
                conn.execute("""INSERT OR IGNORE INTO prediction_observations
                    (id, issued_at, match_key, player, player_key, market, side, line, market_line,
                     odds, bookmaker, tier, raw_probability, calibrated_probability, reject_reason,
                     data_snapshot_id, model_fingerprint, payload_json, experiment_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (observation["id"], observation["issued_at"], observation["match_key"],
                     observation["player"], observation["player_key"], observation["market"],
                     observation["side"], observation["line"], observation["market_line"],
                     observation["odds"], observation["bookmaker"], observation["tier"],
                     observation["raw_probability"], observation["calibrated_probability"],
                     observation["reject_reason"], observation["data_snapshot_id"],
                     observation["model_fingerprint"], observation["payload_json"],
                     observation.get("experiment_id")))
                emitted_observation_ids.append(observation["id"])
            picks_snapshot_id = None
            manifest_snapshot_id = None
            execution_id = None
            if exec_ctx is not None or observations:
                now_dt = datetime.now(timezone.utc)
                now_iso = now_dt.isoformat()
                picks_raw = json.dumps(analysis, ensure_ascii=False, default=str)
                cur = conn.execute(
                    "INSERT INTO snapshots (created_at, kind, payload_json) VALUES (?, ?, ?)",
                    (now_iso, "picks", picks_raw),
                )
                picks_snapshot_id = int(cur.lastrowid)
                input_snapshots_manifest = []
                for spec in lineage_specs:
                    try:
                        metadata = json.loads(spec.get("metadata_json") or "{}")
                    except (TypeError, ValueError):
                        metadata = {}
                    input_snapshots_manifest.append({
                        "role": spec["role"],
                        "snapshot_id": int(spec["snapshot_id"]),
                        "snapshot_kind": spec["snapshot_kind"],
                        "captured_at": spec["captured_at"],
                        "provider": spec["provider"],
                        "transformation": spec["transformation"],
                        "metadata": metadata if isinstance(metadata, dict) else {},
                        "payload_sha256": spec["payload_sha256"],
                    })
                prediction_ids = [
                    pick.get("prediction_id")
                    for bucket in ("tier_a", "tier_b", "tier_c")
                    for pick in (analysis.get(bucket) or [])
                    if pick.get("prediction_id")
                ]
                compact_trial_state = None
                if exec_ctx and isinstance(exec_ctx.get("trial_state"), dict):
                    compact_trial_state = dict(exec_ctx["trial_state"])
                if not compact_trial_state:
                    trow = conn.execute("SELECT * FROM trial_run WHERE id=1").fetchone()
                    if trow is not None:
                        tr = dict(trow)
                        t_status = str(tr.get("status") or "open")
                        t_legacy = t_status == "closed" and str(tr.get("close_kind") or "") == "legacy_unidentified"
                        compact_trial_state = {
                            "state": "closed" if t_status == "closed" else (
                                "open" if str(tr.get("fingerprint") or "") == fingerprint else "changed"
                            ),
                            "status": t_status,
                            "experiment_id": tr.get("experiment_id"),
                            "compatible": str(tr.get("fingerprint") or "") == fingerprint,
                            "close_kind": tr.get("close_kind"),
                            "legacy_closed": t_legacy,
                            "fingerprint": tr.get("fingerprint"),
                        }
                    else:
                        compact_trial_state = {
                            "state": "not_started", "status": None, "experiment_id": None,
                            "compatible": True, "close_kind": None, "legacy_closed": False,
                            "fingerprint": None,
                        }
                observation_ids = sorted(str(obs["id"]) for obs in observations)
                observation_ids_sha256 = _sha256_text(_canonical_json(observation_ids))
                reconciled_raw = None
                if exec_ctx:
                    reconciled_raw = exec_ctx.get("reconciled_raw_snapshot_id")
                if reconciled_raw in (None, ""):
                    reconciled_raw = resolved_snapshot_id
                analysis_time_utc = (
                    exec_ctx.get("analysis_time_utc")
                    if exec_ctx and exec_ctx.get("analysis_time_utc")
                    else issued.isoformat()
                )
                execution_id = f"picks:{picks_snapshot_id}"
                run_manifest = {
                    "kind": "analysis_run_manifest",
                    "manifest_version": "1.0",
                    "run_id": execution_id,
                    "created_at": now_iso,
                    "picks_snapshot_id": picks_snapshot_id,
                    "reconciled_raw_snapshot_id": reconciled_raw,
                    "analysis_time_utc": analysis_time_utc,
                    "analysis_scope": (exec_ctx or {}).get("analysis_scope"),
                    "issued_at": issued.isoformat(),
                    "model_version": config.VERSION,
                    "policy": config.MODEL_POLICY,
                    "model_fingerprint": fingerprint,
                    "config_sha256": effective_config_sha256(),
                    "config_values": effective_config_values(),
                    "trial_state": compact_trial_state,
                    "input_snapshots": input_snapshots_manifest,
                    "prediction_ids": prediction_ids,
                    "observation_ids": observation_ids,
                    "observation_count": len(observation_ids),
                    "observation_ids_sha256": observation_ids_sha256,
                    "observation_data_snapshot_id": resolved_snapshot_id,
                    "observation_experiment_id": experiment_id,
                    "observation_lineage_policy": OBSERVATION_LINEAGE_POLICY,
                }
                cur = conn.execute(
                    "INSERT INTO snapshots (created_at, kind, payload_json) VALUES (?, ?, ?)",
                    (now_iso, "analysis_run_manifest",
                     json.dumps(run_manifest, ensure_ascii=False, default=str)),
                )
                manifest_snapshot_id = int(cur.lastrowid)
                relation_entries = []
                for observation in observations:
                    meta = observation.get("relation_meta") or {}
                    relation_entries.append({
                        "observation_id": observation["id"],
                        "offer_reference": meta.get("offer_reference") or {},
                        "identity_availability": meta.get("identity_availability") or {},
                        "source_reference": meta.get("source_reference") or {},
                        "evidence": meta.get("evidence") or {},
                    })
                link_execution(
                    conn,
                    execution_id=execution_id,
                    manifest_snapshot_id=manifest_snapshot_id,
                    picks_snapshot_id=picks_snapshot_id,
                    data_snapshot_id=resolved_snapshot_id,
                    input_snapshots=[
                        {
                            "role": item["role"],
                            "snapshot_id": item["snapshot_id"],
                            "payload_sha256": item["payload_sha256"],
                        }
                        for item in input_snapshots_manifest
                    ],
                    observations=relation_entries,
                    policy=OBSERVATION_LINEAGE_POLICY,
                    recorded_at=issued,
                )
            # Durably tag emitted rows as diagnostic/prospective without touching
            # immutable prediction rows. Future row lineage defects remain
            # attributable to the correct population even if a reference breaks.
            record_emission_provenance(
                conn, row_type="prediction", row_ids=emitted_prediction_ids,
                experiment_id=experiment_id, data_snapshot_id=resolved_snapshot_id,
                model_fingerprint=fingerprint, issued_at=issued.isoformat(),
                lineage_roles=lineage_roles,
            )
            record_emission_provenance(
                conn, row_type="observation", row_ids=emitted_observation_ids,
                experiment_id=experiment_id, data_snapshot_id=resolved_snapshot_id,
                model_fingerprint=fingerprint, issued_at=issued.isoformat(),
                lineage_roles=lineage_roles,
                evidence_extra={OBSERVATION_CONTRACT_KEY: OBSERVATION_LINEAGE_POLICY},
            )
            emission_summary = {
                "issued_at": issued.isoformat(),
                "prediction_ids": list(emitted_prediction_ids),
                "observation_ids": list(emitted_observation_ids),
                "observations_count": len(emitted_observation_ids),
                "picks_snapshot_id": picks_snapshot_id,
                "analysis_run_manifest_snapshot_id": manifest_snapshot_id,
                "execution_id": execution_id,
                "model_fingerprint": fingerprint,
            }
        return emission_summary if return_emission else None

    def get_prediction_observations(self, limit=200, match_key=None, include_invalidated=True):
        from storage.invalidation import invalidated_ids
        conn = self._connect()
        try:
            params = []
            where = ""
            if match_key is not None:
                where = "WHERE match_key=?"
                params.append(match_key)
            params.append(max(1, min(int(limit), 1000)))
            rows = conn.execute(
                f"""SELECT * FROM prediction_observations {where}
                    ORDER BY issued_at DESC, id DESC LIMIT ?""",
                params,
            ).fetchall()
            invalid_ids = invalidated_ids(conn, "observation")
            result = []
            for row in rows:
                item = dict(row)
                try:
                    item["payload"] = json.loads(item.get("payload_json") or "{}")
                except (TypeError, ValueError):
                    item["payload"] = {}
                item["invalidated"] = str(item.get("id")) in invalid_ids
                if item["invalidated"] and not include_invalidated:
                    continue
                result.append(item)
            return result
        finally:
            conn.close()

    def list_prediction_observations(self, limit=200, match_key=None, include_invalidated=True):
        return self.get_prediction_observations(
            limit=limit, match_key=match_key, include_invalidated=include_invalidated
        )

    def invalidate_prediction_rows(
        self,
        target_type,
        target_ids,
        reason,
        *,
        evidence=None,
        policy="player_identity_audit_v1",
        invalidated_at=None,
        actor=None,
        model_fingerprint=None,
    ):
        """Mark predictions/observations invalid without mutating original rows.

        Invalidation is append-only in ``prediction_invalidations``; reports and
        consumers exclude invalidated ids while the underlying predictions,
        observations, results and lineage remain intact and auditable.
        """
        if target_type not in ("prediction", "observation"):
            raise ValueError("target_type debe ser prediction u observation")
        reason_text = str(reason or "").strip()
        if not reason_text:
            raise ValueError("Motivo de invalidación obligatorio")
        ids = []
        for value in target_ids or []:
            text = str(value or "").strip()
            if text and text not in ids:
                ids.append(text)
        if not ids:
            raise ValueError("Se requiere al menos un target_id")
        now = invalidated_at or datetime.now(timezone.utc)
        if isinstance(now, datetime):
            if now.tzinfo is None:
                now = now.replace(tzinfo=timezone.utc)
            now_text = now.astimezone(timezone.utc).isoformat()
        else:
            parsed = self._parse_utc(now)
            now_text = parsed.isoformat() if parsed else datetime.now(timezone.utc).isoformat()
        evidence_payload = dict(evidence) if isinstance(evidence, dict) else {"detail": evidence}
        evidence_json = json.dumps(evidence_payload, sort_keys=True, ensure_ascii=False, default=str)
        table = "predictions" if target_type == "prediction" else "prediction_observations"
        inserted_rows = []
        already = 0
        with self._transaction() as conn:
            existing = {
                str(row["id"]) for row in conn.execute(f"SELECT id FROM {table}").fetchall()
            }
            missing = [ident for ident in ids if ident not in existing]
            if missing:
                raise ValueError(f"{target_type}_not_found:" + ",".join(missing[:5]))
            for ident in ids:
                before = conn.execute(
                    "SELECT id FROM prediction_invalidations WHERE target_type=? AND target_id=?",
                    (target_type, ident),
                ).fetchone()
                if before is not None:
                    already += 1
                    continue
                cur = conn.execute(
                    """INSERT INTO prediction_invalidations
                       (target_type, target_id, invalidated_at, reason, policy,
                        evidence_json, actor, model_fingerprint)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (target_type, ident, now_text, reason_text, str(policy),
                     evidence_json, None if actor is None else str(actor),
                     None if model_fingerprint is None else str(model_fingerprint)),
                )
                inserted_rows.append({
                    "id": int(cur.lastrowid),
                    "target_type": target_type,
                    "target_id": ident,
                    "invalidated_at": now_text,
                    "reason": reason_text,
                    "policy": str(policy),
                    "evidence": evidence_payload,
                    "actor": None if actor is None else str(actor),
                    "model_fingerprint": None if model_fingerprint is None else str(model_fingerprint),
                })
        return {
            "target_type": target_type,
            "requested": len(ids),
            "invalidated": len(inserted_rows),
            "already_invalidated": already,
            "rows": inserted_rows,
            "original_rows_deleted": 0,
            "original_rows_updated": 0,
            "policy": str(policy),
            "reason": reason_text,
            "invalidated_at": now_text,
        }

    def list_prediction_invalidations(self, target_type=None, target_id=None):
        from storage.invalidation import invalidation_records
        conn = self._connect()
        try:
            ids = {str(target_id)} if target_id is not None else None
            return invalidation_records(conn, target_type=target_type, target_ids=ids)
        finally:
            conn.close()

    def list_prediction_lineage(self, prediction_id=None):
        """Return immutable input-snapshot references for emitted predictions."""
        conn = self._connect()
        try:
            if prediction_id is None:
                rows = conn.execute(
                    "SELECT * FROM prediction_lineage ORDER BY prediction_id, role, snapshot_id, id"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM prediction_lineage WHERE prediction_id=? "
                    "ORDER BY role, snapshot_id, id",
                    (str(prediction_id),),
                ).fetchall()
            out = []
            for row in rows:
                item = dict(row)
                try:
                    item["metadata"] = json.loads(item.get("metadata_json") or "{}")
                except (TypeError, ValueError):
                    item["metadata"] = {}
                out.append(item)
            return out
        finally:
            conn.close()

    def _check_prediction_link(self, conn, ident, match, market, player, side, line, book, allow_different_book=False):
        row = conn.execute("SELECT * FROM predictions WHERE id=?", (ident,)).fetchone()
        if not row:
            raise ValueError("Prediccion inexistente")
        expected = (row["match_key"], row["market"], row["player_key"], row["side"], row["line"], row["bookmaker"])
        actual = (match, market, normalize_name(canonical_player(player or "")), side, line, book)
        if (expected[:-1] != actual[:-1]) or (not allow_different_book and expected[-1] != actual[-1]):
            raise ValueError("La apuesta no coincide con la prediccion original")

    def settle_prediction(self, ident, actual_value):
        actual = float(actual_value)
        if not math.isfinite(actual) or actual < 0 or not actual.is_integer():
            raise ValueError("El resultado NBA debe ser un conteo entero no negativo")
        now = datetime.now(timezone.utc)
        with self._transaction() as conn:
            row = conn.execute("SELECT * FROM predictions WHERE id=?", (ident,)).fetchone()
            if not row:
                raise ValueError("Prediccion inexistente")
            if datetime.fromisoformat(row["start_time"]) > now:
                raise ValueError("El partido todavia no ha comenzado")
            from models.settlement import grade_contract
            proof = conn.execute("SELECT payload_json FROM result_games WHERE match_key=? AND confirmed=1 AND state='confirmed'", (row['match_key'],)).fetchone()
            if not proof:
                raise ValueError('Primero verifica el resultado final NBA desde Mis apuestas')
            grade = grade_contract(dict(row), json.loads(proof[0]))
            if grade.get('status') != 'graded' or grade.get('actual') != actual:
                raise ValueError('El conteo no coincide con el resultado final NBA')
            if actual == row["line"]:
                result = "VOID"
            else:
                won = actual > row["line"] if row["side"] == "over" else actual < row["line"]
                result = "WON" if won else "LOST"
            previous = conn.execute("""SELECT r.actual_value FROM prediction_results r
                JOIN predictions p ON p.id=r.prediction_id WHERE p.match_key=? AND p.player_key=? AND p.market=? AND r.result!='EXCLUDED' LIMIT 1""",
                (row["match_key"],row['player_key'],row['market'])).fetchone()
            if previous and previous["actual_value"] != actual:
                raise ValueError("Resultado contradictorio para el mismo evento y linea")
            old = conn.execute("SELECT * FROM prediction_results WHERE prediction_id=?", (ident,)).fetchone()
            if old:
                if old["actual_value"] != actual:
                    raise ValueError("Resultado ya registrado; conservar trazabilidad")
                return dict(old)
            conn.execute("INSERT INTO prediction_results(prediction_id,actual_value,result,settled_at,source) VALUES (?, ?, ?, ?, ?)", (ident, actual, result, now.isoformat(),json.loads(proof[0])['source']))
            return dict(prediction_id=ident, actual_value=actual, result=result, settled_at=now.isoformat(),source=json.loads(proof[0])['source'])

    def operation_exists(self, operation_id):
        if not operation_id:
            return False
        conn = self._connect()
        try:
            return conn.execute("SELECT 1 FROM bets WHERE operation_id=?", (operation_id,)).fetchone() is not None
        finally:
            conn.close()

    @staticmethod
    def _bump_trial_prediction_count(conn, fingerprint, issued, experiment_id=None):
        row = conn.execute(
            "SELECT experiment_id, fingerprint, model_fingerprint, started_at, ends_at, "
            "status, closed_at FROM trial_run WHERE id=1"
        ).fetchone()
        if not row:
            return
        if experiment_id is None or row["experiment_id"] != experiment_id:
            return
        exp_fp = row["model_fingerprint"] or row["fingerprint"]
        if row["fingerprint"] != fingerprint or (exp_fp and exp_fp != fingerprint):
            return
        if (row["status"] or "open") != "open":
            return
        try:
            start = datetime.fromisoformat(str(row["started_at"]).replace("Z", "+00:00"))
            end = datetime.fromisoformat(str(row["ends_at"]).replace("Z", "+00:00"))
            closed_at = (
                datetime.fromisoformat(str(row["closed_at"]).replace("Z", "+00:00"))
                if row["closed_at"] else None
            )
        except (TypeError, ValueError):
            return
        if start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        if closed_at is not None and closed_at.tzinfo is None:
            closed_at = closed_at.replace(tzinfo=timezone.utc)
        if start <= issued <= end and (closed_at is None or issued <= closed_at):
            conn.execute(
                "UPDATE trial_run SET prediction_count=prediction_count+1 WHERE id=1"
            )

    def get_calibration_audit(self, *, now=None, experiment=None, n_bins=10):
        from models.calibration_audit import build_calibration_audit
        return build_calibration_audit(self, now=now, experiment=experiment, n_bins=n_bins)

    def get_data_quality_report(self, *, now=None):
        from models.calibration_audit import build_data_quality_report
        return build_data_quality_report(self, now=now)

    def get_diagnostic_report(self, *, now=None, experiment=None, n_bins=10, limit=100):
        from models.calibration_audit import build_diagnostic_report
        return build_diagnostic_report(
            self, now=now, experiment=experiment, n_bins=n_bins, limit=limit
        )

    def get_prediction_validation(self):
        from models.validation import evaluate_predictions
        from storage.invalidation import invalidated_ids
        conn = self._connect()
        try:
            invalid_predictions = invalidated_ids(conn, "prediction")
            invalid_observations = invalidated_ids(conn, "observation")
            trial = conn.execute("SELECT * FROM trial_run WHERE id=1").fetchone()
            if trial is None:
                diagnostic_count = int(conn.execute(
                    "SELECT COUNT(*) FROM predictions WHERE eligible=1"
                ).fetchone()[0])
                result = evaluate_predictions([], experiment=None)
                result.update(
                    experiment_state="not_started",
                    experiment_id=None,
                    diagnostic_predictions_excluded=diagnostic_count,
                    invalidated_predictions_excluded=len(invalid_predictions),
                    invalidated_observations_excluded=len(invalid_observations),
                    reason="Aún no iniciado: no hay experimento prospectivo activo",
                )
                return result
            experiment = dict(trial)
            # Legacy rows without experiment_id or seed cannot be retroactively
            # attributed to a prospective experiment/evaluation.
            if not experiment.get("experiment_id") or not experiment.get("data_snapshot_id"):
                diagnostic_count = int(conn.execute(
                    "SELECT COUNT(*) FROM predictions WHERE eligible=1"
                ).fetchone()[0])
                result = evaluate_predictions([], experiment=None)
                legacy_closed = str(experiment.get("close_kind") or "") == "legacy_unidentified"
                result.update(
                    experiment_state="legacy_unidentified",
                    legacy_closed=legacy_closed,
                    experiment_id=None,
                    diagnostic_predictions_excluded=diagnostic_count,
                    legacy_predictions_excluded=diagnostic_count,
                    invalidated_predictions_excluded=len(invalid_predictions),
                    invalidated_observations_excluded=len(invalid_observations),
                    reason=(
                        "Trial legacy sin identidad suficiente (sin experiment_id/semilla): "
                        "las predicciones históricas no se evalúan como evidencia prospectiva"
                    ),
                )
                return result
            fingerprint = experiment["fingerprint"]
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM predictions WHERE model_fingerprint=? AND eligible=1 ORDER BY issued_at, id",
                (fingerprint,))]
            invalidated_rows = [r for r in rows if str(r.get("id")) in invalid_predictions]
            rows = [r for r in rows if str(r.get("id")) not in invalid_predictions]
            blocked = str(experiment.get("status") or "") == "blocked"
            actuals = {r['outcome_key']: dict(r) for r in conn.execute("SELECT r.*,p.outcome_key FROM prediction_results r JOIN predictions p ON p.id=r.prediction_id WHERE r.source IN ('NBA','ESPN')")}
            for row in rows:
                actual = actuals.get(row['outcome_key'])
                if actual:
                    value=actual['actual_value']
                    row['result'] = ('EXCLUDED' if actual['result']=='EXCLUDED' else 'VOID' if value==row['line'] else
                                     'WON' if ((value>row['line'])==(row['side']=='over')) else 'LOST')
                row['market_style'] = json.loads(row['payload_json']).get('market_style','two_way')
            result = evaluate_predictions([] if blocked else rows, experiment=experiment)
            result.update(
                invalidated_predictions_excluded=len(invalidated_rows),
                invalidated_observations_excluded=len(invalid_observations),
            )
            if blocked:
                result.update(
                    experiment_state="blocked",
                    reason="Experimento bloqueado: no se evalúa como evidencia prospectiva",
                )
            return result
        finally:
            conn.close()
