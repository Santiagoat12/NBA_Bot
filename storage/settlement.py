"""Persistent final-result confirmation, restart-safe retries, and evidence.

R8 policy for new confirmations:
- Every observation is validated for provider identity (game_id, teams, date,
  final flag and coherent boxscore) before it is stored.
- The full evidence history is append-only in ``result_evidence`` with source,
  capture/observation timestamp, game_id, payload SHA-256 and payload JSON.
- A result is only marked confirmed when the latest NBA and ESPN final
  evidences agree on match identity, final score and player boxscore. A missing
  provider keeps the game pending with an explicit reason; disagreement keeps
  it in review. Elapsed time alone never confirms a result.
- Contradictory evidence after confirmation flags ``review`` without
  overwriting the previously confirmed payload/digest or re-settling ledger
  rows. A manual auditable correction procedure is required to resolve it.
"""
import hashlib
import json
from datetime import datetime, timedelta, timezone

import config
from models.settlement import grade_contract


def _as_utc(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _score(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number < 0 or not number.is_integer():
        return None
    return int(number)


def _iso_or_empty(value):
    parsed = _as_utc(value)
    return parsed.isoformat() if parsed else ""


def _game_signature(game):
    game = game if isinstance(game, dict) else {}
    players = {}
    raw_players = game.get("players")
    if isinstance(raw_players, dict):
        for name, entry in raw_players.items():
            if not isinstance(entry, dict):
                continue
            stats = entry.get("stats") if isinstance(entry.get("stats"), dict) else {}
            clean_stats = {}
            for key, value in stats.items():
                try:
                    clean_stats[str(key)] = float(value)
                except (TypeError, ValueError):
                    clean_stats[str(key)] = str(value)
            players[str(name)] = {
                "played": bool(entry.get("played")),
                "stats": clean_stats,
            }
    has_explicit_semantics = any(
        key in game for key in ("provider_start_time", "scheduled_start_time", "actual_start_time")
    )
    provider_dt = _as_utc(game.get("provider_start_time") or game.get("start_time"))
    if has_explicit_semantics:
        scheduled_dt = _as_utc(game.get("scheduled_start_time"))
        actual_dt = _as_utc(game.get("actual_start_time"))
    else:
        # Legacy fixture/contract: start_time was the only timestamp and was
        # compared as a single scheduled/provider value.
        scheduled_dt = provider_dt
        actual_dt = None
    semantics = str(game.get("provider_start_time_semantics") or "").strip().lower()
    if not semantics:
        if not has_explicit_semantics:
            semantics = "scheduled"
        elif actual_dt is not None and provider_dt is not None and (
            provider_dt.replace(second=0, microsecond=0)
            == actual_dt.replace(second=0, microsecond=0)
        ):
            semantics = "actual_start_minute"
        elif scheduled_dt is not None and provider_dt is not None and provider_dt == scheduled_dt:
            semantics = "scheduled"
        else:
            semantics = "unresolved"
    reschedule = game.get("reschedule_evidence")
    reschedule = dict(reschedule) if isinstance(reschedule, dict) else {}
    return {
        "match_key": str(game.get("match_key") or ""),
        "home": str(game.get("home") or ""),
        "away": str(game.get("away") or ""),
        "home_score": _score(game.get("home_score")),
        "away_score": _score(game.get("away_score")),
        "start_time": _iso_or_empty(game.get("start_time")),
        "provider_start_time": provider_dt.isoformat() if provider_dt else "",
        "scheduled_start_time": scheduled_dt.isoformat() if scheduled_dt else "",
        "actual_start_time": actual_dt.isoformat() if actual_dt else "",
        "captured_at": _iso_or_empty(game.get("captured_at")),
        "provider_start_time_semantics": semantics,
        "reschedule_evidence": reschedule,
        "players": players,
    }


def _same_minute(left_iso, right_iso):
    left, right = _as_utc(left_iso), _as_utc(right_iso)
    if left is None or right is None:
        return False
    return left.replace(second=0, microsecond=0) == right.replace(second=0, microsecond=0)


def _match_key_date_et(match_key):
    text = str(match_key or "")
    if "_" not in text:
        return None
    raw_date = text.rsplit("_", 1)[-1]
    try:
        from datetime import date
        return date.fromisoformat(raw_date)
    except ValueError:
        return None


def _temporal_differences(left, right):
    """Compare like-with-like temporal semantics; never widen a tolerance.

    - scheduled vs scheduled: exact equality required (disagreement => review).
    - actual vs actual: exact equality required when both are evidenced.
    - provider vs provider: only comparable when both refer to the same
      demonstrated semantic concept. NBA ``gameTimeUTC`` is scheduled (matches
      official schedule); ESPN ``competition.date`` is accepted as an
      actual-start minute only when first-play wallclock evidence confirms it.
    - scheduled vs actual: not forced equal; ordered (actual >= scheduled), sports
      date derived from scheduled ET date, and delays >24h require explicit
      reschedule evidence.
    """
    from zoneinfo import ZoneInfo
    differences = []
    l_sched, r_sched = left["scheduled_start_time"], right["scheduled_start_time"]
    l_actual, r_actual = left["actual_start_time"], right["actual_start_time"]
    l_prov, r_prov = left["provider_start_time"], right["provider_start_time"]
    l_sem, r_sem = left["provider_start_time_semantics"], right["provider_start_time_semantics"]
    if (left.get("reschedule_evidence") or {}).get("scheduled_start_time_mismatch") is True or (
        right.get("reschedule_evidence") or {}
    ).get("scheduled_start_time_mismatch") is True:
        differences.append("scheduled_start_time_mismatch")
    if l_sched and r_sched and l_sched != r_sched:
        if "scheduled_start_time_mismatch" not in differences:
            differences.append("scheduled_start_time_mismatch")
    if l_actual and r_actual and l_actual != r_actual:
        differences.append("actual_start_time_mismatch")
    if l_prov and r_prov and l_prov != r_prov:
        l_is_scheduled = bool(l_sched and l_prov == l_sched and l_sem == "scheduled")
        r_is_scheduled = bool(r_sched and r_prov == r_sched and r_sem == "scheduled")
        l_is_actual = bool(
            l_sem == "actual_start_minute"
            and (not l_actual or _same_minute(l_prov, l_actual))
        )
        r_is_actual = bool(
            r_sem == "actual_start_minute"
            and (not r_actual or _same_minute(r_prov, r_actual))
        )
        if l_is_scheduled and r_is_scheduled:
            if "scheduled_start_time_mismatch" not in differences:
                differences.append("scheduled_start_time_mismatch")
        elif l_is_actual and r_is_actual:
            if "actual_start_time_mismatch" not in differences:
                differences.append("actual_start_time_mismatch")
        elif {l_is_scheduled, r_is_scheduled} == {True, False} and (
            (l_is_scheduled and r_is_actual) or (r_is_scheduled and l_is_actual)
        ):
            sched_iso = l_prov if l_is_scheduled else r_prov
            actual_iso = (
                (r_actual or r_prov) if l_is_scheduled else (l_actual or l_prov)
            )
            sched_dt, actual_dt = _as_utc(sched_iso), _as_utc(actual_iso)
            if sched_dt and actual_dt:
                if actual_dt < sched_dt:
                    differences.append("actual_start_before_scheduled")
                delta = actual_dt - sched_dt
                if delta > timedelta(hours=24):
                    explicit = bool(
                        (left.get("reschedule_evidence") or {}).get("explicit_reschedule_detected")
                        or (right.get("reschedule_evidence") or {}).get("explicit_reschedule_detected")
                    )
                    if not explicit:
                        differences.append("start_time_delay_unexplained")
                key_date = _match_key_date_et(left["match_key"])
                if key_date is not None:
                    et = ZoneInfo("America/New_York")
                    if sched_dt.astimezone(et).date() != key_date:
                        # Scheduled time itself defines the official sports date;
                        # only flag when scheduled time disagrees with match_key.
                        differences.append("scheduled_date_mismatch")
        elif (l_is_scheduled or r_is_scheduled):
            # One provider's time has demonstrated scheduled semantics and the
            # other provider's timestamp semantics are unresolved (no actual
            # tip evidence): keep review rather than assuming equivalence.
            if "start_time_semantics_unresolved" not in differences:
                differences.append("start_time_semantics_unresolved")
        else:
            # Legacy single timestamp or unknown semantics: exact comparison
            # preserved as before.
            if l_sched and r_sched and l_sched == r_sched:
                pass
            else:
                differences.append("start_time_mismatch")
    return differences


def compare_final_evidence(nba_game, espn_game):
    """Compare provider-independent normalized finals; return differences."""
    left = _game_signature(nba_game)
    right = _game_signature(espn_game)
    differences = []
    for field in ("match_key", "home", "away", "home_score", "away_score"):
        if left[field] != right[field]:
            differences.append(f"{field}_mismatch")
    differences.extend(_temporal_differences(left, right))
    left_players = left["players"]
    right_players = right["players"]
    if set(left_players) != set(right_players):
        differences.append("players_set_mismatch")
    for name in sorted(set(left_players) & set(right_players)):
        if left_players[name]["played"] != right_players[name]["played"]:
            differences.append(f"player_participation_mismatch:{name}")
        if left_players[name]["stats"] != right_players[name]["stats"]:
            differences.append(f"player_stats_mismatch:{name}")
    return {
        "agree": not differences,
        "differences": differences,
        "identity": {
            "match_key": left["match_key"],
            "home": left["home"],
            "away": left["away"],
            "home_score": left["home_score"],
            "away_score": left["away_score"],
            "start_time": left["start_time"],
            "temporal": {
                "provider_start_time": {
                    "NBA": left["provider_start_time"],
                    "ESPN": right["provider_start_time"],
                },
                "scheduled_start_time": {
                    "NBA": left["scheduled_start_time"],
                    "ESPN": right["scheduled_start_time"],
                },
                "actual_start_time": {
                    "NBA": left["actual_start_time"],
                    "ESPN": right["actual_start_time"],
                },
                "captured_at": {
                    "NBA": left["captured_at"],
                    "ESPN": right["captured_at"],
                },
                "provider_semantics": {
                    "NBA": left["provider_start_time_semantics"],
                    "ESPN": right["provider_start_time_semantics"],
                },
                "reschedule_evidence": {
                    "NBA": left["reschedule_evidence"],
                    "ESPN": right["reschedule_evidence"],
                },
            },
        },
    }


def _validate_final_game(game, match_key, now):
    if not isinstance(game, dict):
        raise ValueError("Evidencia final inválida")
    if game.get("final") is not True or game.get("match_key") != match_key:
        raise ValueError("Evidencia final inválida")
    source = game.get("source")
    if source not in ("NBA", "ESPN"):
        raise ValueError("Evidencia final inválida")
    if not str(game.get("game_id") or "").strip():
        raise ValueError("Identidad de partido sin game_id")
    home, away = str(game.get("home") or ""), str(game.get("away") or "")
    if not home or not away or home == away:
        raise ValueError("Identidad de equipos inválida")
    home_score, away_score = _score(game.get("home_score")), _score(game.get("away_score"))
    if home_score is None or away_score is None:
        raise ValueError("Marcador final inválido")
    if home_score == away_score:
        raise ValueError("Marcador final empatado")
    for key in ("start_time", "provider_start_time", "scheduled_start_time", "actual_start_time", "captured_at"):
        if game.get(key) is not None and _as_utc(game.get(key)) is None:
            raise ValueError("Hora de inicio inválida")
    reference_start = _as_utc(game.get("scheduled_start_time") or game.get("provider_start_time") or game.get("start_time"))
    if reference_start is None:
        raise ValueError("Hora de inicio inválida")
    if reference_start > now - timedelta(minutes=90):
        raise ValueError("Final inconsistente con la hora de inicio")
    actual_start = _as_utc(game.get("actual_start_time"))
    if actual_start is not None and actual_start > now:
        raise ValueError("Hora real de inicio futura")
    if game.get("reschedule_evidence") is not None and not isinstance(game.get("reschedule_evidence"), dict):
        raise ValueError("Evidencia de reprogramación inválida")
    players = game.get("players")
    if not isinstance(players, dict) or not players:
        raise ValueError("Boxscore final ausente")
    for name, entry in players.items():
        if not str(name or "").strip() or not isinstance(entry, dict):
            raise ValueError("Identidad de jugador ambigua")
        if not isinstance(entry.get("played"), bool) or not isinstance(entry.get("stats"), dict):
            raise ValueError("Boxscore de jugador inválido")
    return source


class SettlementStore:
    def _init_result_schema(self, conn):
        conn.executescript("""
          CREATE TABLE IF NOT EXISTS result_games (
            match_key TEXT PRIMARY KEY, payload_json TEXT, digest TEXT,
            first_seen TEXT, checked_at TEXT, confirmed INTEGER NOT NULL DEFAULT 0,
            state TEXT NOT NULL DEFAULT 'pending', reason TEXT);
          CREATE TABLE IF NOT EXISTS settlement_audit (
            id INTEGER PRIMARY KEY, bet_id INTEGER NOT NULL, source TEXT NOT NULL,
            game_id TEXT, result TEXT NOT NULL, actual_value REAL, created_at TEXT NOT NULL,
            payload_json TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS result_evidence (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            match_key TEXT NOT NULL,
            source TEXT NOT NULL,
            game_id TEXT,
            observed_at TEXT NOT NULL,
            captured_at TEXT NOT NULL,
            payload_sha256 TEXT NOT NULL,
            identity_json TEXT NOT NULL,
            payload_json TEXT NOT NULL);
          CREATE INDEX IF NOT EXISTS idx_result_evidence_match
            ON result_evidence(match_key, source, id);
          CREATE TRIGGER IF NOT EXISTS result_evidence_no_update
            BEFORE UPDATE ON result_evidence
            BEGIN SELECT RAISE(ABORT, 'result evidence is immutable'); END;
          CREATE TRIGGER IF NOT EXISTS result_evidence_no_delete
            BEFORE DELETE ON result_evidence
            BEGIN SELECT RAISE(ABORT, 'result evidence is immutable'); END;
          CREATE TABLE IF NOT EXISTS result_raw_evidence (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            match_key TEXT NOT NULL,
            source TEXT NOT NULL,
            game_id TEXT,
            endpoint TEXT,
            captured_at TEXT NOT NULL,
            payload_sha256 TEXT NOT NULL,
            payload_json TEXT NOT NULL);
          CREATE INDEX IF NOT EXISTS idx_result_raw_evidence_match
            ON result_raw_evidence(match_key, source, id);
          CREATE TRIGGER IF NOT EXISTS result_raw_evidence_no_update
            BEFORE UPDATE ON result_raw_evidence
            BEGIN SELECT RAISE(ABORT, 'raw result evidence is immutable'); END;
          CREATE TRIGGER IF NOT EXISTS result_raw_evidence_no_delete
            BEFORE DELETE ON result_raw_evidence
            BEGIN SELECT RAISE(ABORT, 'raw result evidence is immutable'); END;
          CREATE TABLE IF NOT EXISTS prediction_observation_results (
            observation_id TEXT PRIMARY KEY,
            event_key TEXT NOT NULL UNIQUE,
            reject_reason TEXT NOT NULL,
            line REAL,
            market_line REAL,
            raw_probability REAL,
            calibrated_probability REAL,
            issued_at TEXT NOT NULL,
            model_fingerprint TEXT NOT NULL,
            actual_value REAL NOT NULL,
            result TEXT NOT NULL,
            settled_at TEXT NOT NULL,
            source TEXT NOT NULL,
            evidence_digest TEXT,
            r8_confirmed INTEGER NOT NULL DEFAULT 1);
          CREATE INDEX IF NOT EXISTS idx_observation_results_event
            ON prediction_observation_results(event_key);
          CREATE TRIGGER IF NOT EXISTS prediction_observation_results_no_update
            BEFORE UPDATE ON prediction_observation_results
            BEGIN SELECT RAISE(ABORT, 'observation results are immutable'); END;
          CREATE TRIGGER IF NOT EXISTS prediction_observation_results_no_delete
            BEFORE DELETE ON prediction_observation_results
            BEGIN SELECT RAISE(ABORT, 'observation results are immutable'); END;
        """)
        for column, ddl in (
            ("sources_json", "TEXT"),
            ("confirmed_at", "TEXT"),
            ("review_reason", "TEXT"),
        ):
            self._ensure_column(conn, "result_games", column, ddl)
        self._ensure_column(conn, "bets", "auto_settle", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column(conn, "bets", "settlement_note", "TEXT")
        self._ensure_column(conn, "bets", "settlement_source", "TEXT")
        self._ensure_column(conn, "prediction_results", "source", "TEXT NOT NULL DEFAULT 'manual'")

    def save_result_raw(self, match_key, source, game_id, endpoint, payload, captured_at=None):
        """Persist raw provider payload append-only before normalization."""
        stamp = _as_utc(captured_at or datetime.now(timezone.utc)).isoformat()
        raw_json = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
        digest = hashlib.sha256(raw_json.encode("utf-8")).hexdigest()
        with self._transaction() as conn:
            cur = conn.execute(
                """INSERT INTO result_raw_evidence
                   (match_key, source, game_id, endpoint, captured_at, payload_sha256, payload_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (str(match_key), str(source), str(game_id or ""), str(endpoint or ""),
                 stamp, digest, raw_json),
            )
            return {"id": int(cur.lastrowid), "payload_sha256": digest, "captured_at": stamp}

    @staticmethod
    def _store_result_game(
        conn, match_key, payload_json, digest, first_seen, checked_at, confirmed,
        state, reason, sources_json, confirmed_at, review_reason,
    ):
        conn.execute(
            """INSERT INTO result_games
               (match_key, payload_json, digest, first_seen, checked_at, confirmed,
                state, reason, sources_json, confirmed_at, review_reason)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(match_key) DO UPDATE SET
                 payload_json=excluded.payload_json,
                 digest=excluded.digest,
                 first_seen=excluded.first_seen,
                 checked_at=excluded.checked_at,
                 confirmed=excluded.confirmed,
                 state=excluded.state,
                 reason=excluded.reason,
                 sources_json=excluded.sources_json,
                 confirmed_at=excluded.confirmed_at,
                 review_reason=excluded.review_reason""",
            (
                match_key, payload_json, digest, first_seen, checked_at, int(confirmed),
                state, reason, sources_json, confirmed_at, review_reason,
            ),
        )

    def set_bet_automation(self, bet_id, enabled):
        with self._transaction() as conn:
            row = conn.execute("SELECT * FROM bets WHERE id=?", (bet_id,)).fetchone()
            if not row or row["status"] != "PENDING":
                raise ValueError("Solo apuestas pendientes")
            scope = str(row["tracking_scope"] or "legacy_imported") if "tracking_scope" in row.keys() else "legacy_imported"
            compat = str(row["compatibility_status"] or "unverified") if "compatibility_status" in row.keys() else "unverified"
            if scope != config.LIVE_TRACKING_SCOPE:
                raise ValueError("Registro histórico/importado fuera del alcance de cierre automático local")
            if enabled and compat != "compatible":
                raise ValueError("Registro no verificado como compatible para cierre automático")
            if enabled and (not row["match_key"] or not (row["market_code"] or "").startswith("player_") and row["market_code"] not in ("moneyline", "spread", "total")):
                raise ValueError("Contrato sin identidad o mercado compatible")
            conn.execute(
                "UPDATE bets SET auto_settle=?, settlement_note=? WHERE id=?",
                (int(enabled), "Esperando resultado NBA final R8; registro local" if enabled else "Liquidación manual", bet_id),
            )

    def observe_result(self, match_key, game, now=None):
        now = _as_utc(now or datetime.now(timezone.utc))
        stamp = now.isoformat()
        if game is None:
            with self._transaction() as conn:
                old = conn.execute(
                    "SELECT confirmed, state, review_reason FROM result_games WHERE match_key=?",
                    (match_key,),
                ).fetchone()
                if old and ((old["confirmed"] and old["state"] == "confirmed") or old["state"] == "review"):
                    # Never erase a confirmed/review state merely because a
                    # later poll returned no payload.
                    conn.execute(
                        "UPDATE result_games SET checked_at=? WHERE match_key=?",
                        (stamp, match_key),
                    )
                    return False
                conn.execute(
                    """INSERT INTO result_games
                       (match_key, checked_at, confirmed, state, reason, review_reason)
                       VALUES (?, ?, 0, 'pending', 'NBA aún no confirma final', NULL)
                       ON CONFLICT(match_key) DO UPDATE SET
                         checked_at=excluded.checked_at,
                         state=CASE WHEN result_games.confirmed=1 THEN result_games.state ELSE 'pending' END,
                         reason=CASE WHEN result_games.confirmed=1 THEN result_games.reason ELSE excluded.reason END""",
                    (match_key, stamp),
                )
            return False
        source = _validate_final_game(game, match_key, now)
        payload = json.dumps(game, sort_keys=True, ensure_ascii=False)
        digest = hashlib.sha256(payload.encode()).hexdigest()
        identity = _game_signature(game)
        identity_payload = json.dumps(
            {**identity, "game_id": str(game.get("game_id")), "source": source,
             "source_url": game.get("source_url"),
             "provider": game.get("provider"),
             "provider_endpoint": game.get("provider_endpoint"),
             "raw_payload_sha256": game.get("raw_payload_sha256")},
            sort_keys=True, ensure_ascii=False,
        )
        with self._transaction() as conn:
            conn.execute(
                """INSERT INTO result_evidence
                   (match_key, source, game_id, observed_at, captured_at,
                    payload_sha256, identity_json, payload_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (match_key, source, str(game.get("game_id")), stamp, stamp,
                 digest, identity_payload, payload),
            )
            old = conn.execute(
                "SELECT * FROM result_games WHERE match_key=?", (match_key,)
            ).fetchone()
            # Preserve already-confirmed results unless new evidence contradicts
            # them; a contradiction flags review for auditable manual handling
            # without rewriting the confirmed payload/digest.
            if old and old["confirmed"] and old["state"] == "confirmed":
                canonical = None
                try:
                    canonical = json.loads(old["payload_json"] or "null")
                except (TypeError, ValueError):
                    canonical = None
                if isinstance(canonical, dict):
                    comparison = compare_final_evidence(canonical, game)
                    if comparison["agree"]:
                        conn.execute(
                            "UPDATE result_games SET checked_at=? WHERE match_key=?",
                            (stamp, match_key),
                        )
                        return True
                reason = "Evidencia posterior contradice un resultado ya confirmado; revisar sin reabonar automáticamente"
                conn.execute(
                    """UPDATE result_games
                       SET state='review', confirmed=0, reason=?, review_reason=?, checked_at=?
                       WHERE match_key=?""",
                    (reason, reason, stamp, match_key),
                )
                return False
            if old and old["state"] == "review" and old["confirmed_at"]:
                # A post-confirmation contradiction remains sticky until a
                # separate auditable correction procedure is applied.
                conn.execute(
                    "UPDATE result_games SET checked_at=? WHERE match_key=?",
                    (stamp, match_key),
                )
                return False
            evidence_rows = conn.execute(
                "SELECT id, source, observed_at, payload_sha256, payload_json "
                "FROM result_evidence WHERE match_key=? ORDER BY id",
                (match_key,),
            ).fetchall()
            latest = {}
            for evidence in evidence_rows:
                if evidence["source"] in ("NBA", "ESPN"):
                    latest[evidence["source"]] = evidence
            first_seen = min(
                (row["observed_at"] for row in evidence_rows), default=stamp
            )
            sources = {
                name: {
                    "evidence_id": int(row["id"]),
                    "digest": row["payload_sha256"],
                    "observed_at": row["observed_at"],
                }
                for name, row in sorted(latest.items())
            }
            sources_json = json.dumps(sources, sort_keys=True, ensure_ascii=False)
            if len(latest) == 1:
                present = next(iter(latest))
                missing = "ESPN" if present == "NBA" else "NBA"
                row = latest[present]
                self._store_result_game(
                    conn, match_key, row["payload_json"], row["payload_sha256"],
                    first_seen, stamp, 0, "pending",
                    f"Falta evidencia independiente de {missing} (recibido {present})",
                    sources_json, None, None,
                )
                return False
            nba_row, espn_row = latest.get("NBA"), latest.get("ESPN")
            nba_game = json.loads(nba_row["payload_json"])
            espn_game = json.loads(espn_row["payload_json"])
            comparison = compare_final_evidence(nba_game, espn_game)
            if comparison["agree"]:
                # Deterministic canonical payload: NBA evidence when both agree.
                canonical_row = nba_row
                self._store_result_game(
                    conn, match_key, canonical_row["payload_json"],
                    canonical_row["payload_sha256"], first_seen, stamp, 1,
                    "confirmed", "Final verificado por acuerdo independiente NBA y ESPN",
                    sources_json, stamp, None,
                )
                return True
            reason = "Evidencia NBA y ESPN no coincide: " + ", ".join(
                comparison["differences"]
            )
            self._store_result_game(
                conn, match_key, nba_row["payload_json"], nba_row["payload_sha256"],
                first_seen, stamp, 0, "review", reason,
                sources_json, None, reason,
            )
            return False

    def official_game(self, match_key):
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT payload_json FROM result_games WHERE match_key=? AND confirmed=1 AND state='confirmed'",
                (match_key,),
            ).fetchone()
            return json.loads(row[0]) if row else None
        finally:
            conn.close()

    def result_candidates(self, now=None):
        now = now or datetime.now(timezone.utc)
        # Preserve older pending bets, but bound forecast catch-up to 30 days.
        with self._transaction() as conn:
            rows = conn.execute("""SELECT match_key,MIN(start_time) start_time FROM predictions p
              LEFT JOIN prediction_results r ON p.id=r.prediction_id
              WHERE r.prediction_id IS NULL AND p.start_time<=? AND p.start_time>=?
              GROUP BY match_key""", ((now - timedelta(minutes=90)).isoformat(), (now - timedelta(days=30)).isoformat())).fetchall()
            keys = {r["match_key"] for r in rows}
            for row in conn.execute(
                "SELECT DISTINCT match_key FROM bets WHERE auto_settle=1 AND status='PENDING' "
                "AND tracking_scope=? AND compatibility_status='compatible'",
                (config.LIVE_TRACKING_SCOPE,),
            ):
                try:
                    day = datetime.fromisoformat(row[0].rsplit('_', 1)[-1]).replace(tzinfo=timezone.utc)
                    if day <= now: keys.add(row[0])
                except (ValueError, AttributeError):
                    continue
            checked = {r['match_key']: r['checked_at'] or '' for r in conn.execute('SELECT match_key,checked_at FROM result_games')}
        return sorted(keys, key=lambda k: (checked.get(k, ''), k))[:config.SETTLEMENT_MAX_GAMES]

    @staticmethod
    def _observation_event_key(row):
        return json.dumps([
            str(row.get("match_key") or ""),
            str(row.get("player_key") or ""),
            str(row.get("market") or ""),
            str(row.get("side") or "").lower(),
            row.get("line"),
        ], sort_keys=True, ensure_ascii=False, separators=(",", ":"))

    def apply_official_result(self, match_key):
        game = self.official_game(match_key)
        if not game:
            return dict(predictions=0, bets=0, review=0, observations=0)
        count = dict(predictions=0, bets=0, review=0, observations=0)
        stamp = datetime.now(timezone.utc).isoformat()
        evidence_digest = hashlib.sha256(
            json.dumps(game, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()
        with self._transaction() as conn:
            rows = conn.execute("SELECT p.* FROM predictions p LEFT JOIN prediction_results r ON p.id=r.prediction_id WHERE p.match_key=? AND r.prediction_id IS NULL", (match_key,)).fetchall()
            for row in rows:
                graded = grade_contract(dict(row), game)
                if graded['status'] not in ('graded', 'not_played'):
                    continue
                conn.execute("INSERT OR IGNORE INTO prediction_results(prediction_id,actual_value,result,settled_at,source) VALUES (?,?,?,?,?)",
                  (row['id'], graded.get('actual', 0), graded.get('result', 'EXCLUDED'), stamp, game['source']))
                count['predictions'] += 1
            obs_rows = conn.execute(
                """SELECT o.* FROM prediction_observations o
                   LEFT JOIN prediction_observation_results r ON r.observation_id=o.id
                   WHERE o.match_key=? AND r.observation_id IS NULL""",
                (match_key,),
            ).fetchall()
            for obs in obs_rows:
                observation = dict(obs)
                contract_row = {
                    **observation,
                    "market_code": observation.get("market"),
                    "market": observation.get("market"),
                    "player_key": observation.get("player_key") or observation.get("player"),
                    "player": observation.get("player"),
                    "side": observation.get("side"),
                    "line": observation.get("line"),
                }
                graded = grade_contract(contract_row, game)
                if graded["status"] not in ("graded", "not_played"):
                    continue
                actual_value = float(graded.get("actual") or 0)
                result = graded.get("result", "EXCLUDED") if graded["status"] == "graded" else "EXCLUDED"
                event_key = self._observation_event_key(observation)
                cur = conn.execute(
                    """INSERT OR IGNORE INTO prediction_observation_results
                       (observation_id, event_key, reject_reason, line, market_line,
                        raw_probability, calibrated_probability, issued_at,
                        model_fingerprint, actual_value, result, settled_at, source,
                        evidence_digest, r8_confirmed)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)""",
                    (
                        observation.get("id"), event_key,
                        str(observation.get("reject_reason") or "observational"),
                        observation.get("line"), observation.get("market_line"),
                        observation.get("raw_probability"),
                        observation.get("calibrated_probability"),
                        observation.get("issued_at"),
                        str(observation.get("model_fingerprint") or ""),
                        actual_value, result, stamp, game["source"], evidence_digest,
                    ),
                )
                if cur.rowcount:
                    count["observations"] += 1
            bets = [dict(r) for r in conn.execute(
                "SELECT * FROM bets WHERE match_key=? AND auto_settle=1 AND status='PENDING' "
                "AND tracking_scope=? AND compatibility_status='compatible'",
                (match_key, config.LIVE_TRACKING_SCOPE),
            )]
        for bet in bets:
            graded = grade_contract(bet, game)
            if graded['status'] != 'graded':
                with self._transaction() as conn:
                    conn.execute('UPDATE bets SET settlement_note=? WHERE id=? AND status=\'PENDING\'', (graded['reason'], bet['id']))
                count['review'] += 1
                continue
            # settle_bet checks PENDING inside its money transaction: retries and
            # concurrent manual settlement cannot credit the ledger twice.
            updated = self.settle_bet(bet['id'], graded['result'], official_evidence=dict(game_id=game['game_id'], actual=graded['actual'], source_url=game['source_url']))
            count['bets'] += bool(updated)
        return count

    def settlement_status(self):
        conn = self._connect()
        try:
            pending = conn.execute(
                "SELECT COUNT(*) FROM bets WHERE status='PENDING' AND auto_settle=1 "
                "AND tracking_scope=? AND compatibility_status='compatible'",
                (config.LIVE_TRACKING_SCOPE,),
            ).fetchone()[0]
            historical_excluded = conn.execute(
                "SELECT COUNT(*) FROM bets WHERE status='PENDING' AND auto_settle=1 "
                "AND NOT (tracking_scope=? AND compatibility_status='compatible')",
                (config.LIVE_TRACKING_SCOPE,),
            ).fetchone()[0]
            rows = [dict(r) for r in conn.execute('SELECT match_key,state,reason,checked_at FROM result_games ORDER BY checked_at DESC LIMIT 15')]
            last = conn.execute("SELECT MAX(created_at) FROM settlement_audit WHERE source IN ('NBA','ESPN')").fetchone()[0]
            evidence_count = conn.execute("SELECT COUNT(*) FROM result_evidence").fetchone()[0]
            return dict(
                enabled=config.ENABLE_AUTO_SETTLEMENT,
                poll_seconds=config.SETTLEMENT_POLL_SECONDS,
                pending_auto=int(pending),
                historical_auto_excluded=int(historical_excluded),
                tracking_scope=config.LIVE_TRACKING_SCOPE,
                last_settled_at=last,
                games=rows,
                evidence_history_count=int(evidence_count),
            )
        finally:
            conn.close()
