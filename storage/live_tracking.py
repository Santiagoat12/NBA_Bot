"""Durable local live-tracking registration + provisional snapshots.

Live snapshots are explicitly provisional and stored separately from final R8
result evidence (result_games/result_evidence/result_raw_evidence). Nothing in
this module settles bets or alters final results.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional


def _as_utc(value: Any) -> Optional[datetime]:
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


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_sha(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class LiveTrackingStore:
    def _init_live_tracking_schema(self, conn) -> None:
        for col, ddl in (
            ("tracking_scope", "TEXT DEFAULT 'legacy_imported'"),
            ("compatibility_status", "TEXT DEFAULT 'unverified'"),
            ("compatibility_reason", "TEXT"),
            ("bet_identity_json", "TEXT"),
            ("bet_rules_json", "TEXT"),
            ("registered_odds", "REAL"),
            ("registered_line", "REAL"),
            ("registered_stake_cop", "REAL"),
            ("registered_at", "TEXT"),
        ):
            self._ensure_column(conn, "bets", col, ddl)
        conn.executescript(
            """
            DROP TRIGGER IF EXISTS bets_frozen_terms_no_update;
            CREATE TRIGGER bets_frozen_terms_no_update
            BEFORE UPDATE OF odds, stake_cop, line, match_key, player, side,
                             market_code, bookmaker, market, selection,
                             registered_odds, registered_line, registered_stake_cop,
                             registered_at
            ON bets
            BEGIN
                SELECT RAISE(ABORT, 'bet terms are frozen');
            END;

            CREATE TABLE IF NOT EXISTS live_provisional_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                match_key TEXT NOT NULL,
                provider TEXT NOT NULL,
                event_id TEXT,
                captured_at TEXT NOT NULL,
                observed_at TEXT NOT NULL,
                phase TEXT NOT NULL,
                state TEXT NOT NULL,
                final_pending INTEGER NOT NULL DEFAULT 0,
                provisional INTEGER NOT NULL DEFAULT 1,
                payload_sha256 TEXT NOT NULL,
                identity_json TEXT,
                payload_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_live_prov_match
                ON live_provisional_snapshots(match_key, id DESC);
            CREATE TRIGGER IF NOT EXISTS live_provisional_no_update
            BEFORE UPDATE ON live_provisional_snapshots
            BEGIN SELECT RAISE(ABORT, 'live provisional snapshots are immutable'); END;
            CREATE TRIGGER IF NOT EXISTS live_provisional_no_delete
            BEFORE DELETE ON live_provisional_snapshots
            BEGIN SELECT RAISE(ABORT, 'live provisional snapshots are immutable'); END;

            CREATE TABLE IF NOT EXISTS live_provider_cache (
                cache_key TEXT PRIMARY KEY,
                provider TEXT NOT NULL,
                captured_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                payload_sha256 TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS live_fetch_state (
                match_key TEXT PRIMARY KEY,
                provider TEXT,
                last_attempt_at TEXT,
                last_success_at TEXT,
                consecutive_failures INTEGER NOT NULL DEFAULT 0,
                next_attempt_at TEXT,
                last_error TEXT
            );
            """
        )

    # ------------------------------------------------------------------
    # Provisional live snapshots (append-only, separate from R8)
    # ------------------------------------------------------------------
    def save_live_provisional_snapshot(
        self,
        match_key: str,
        *,
        provider: str,
        event_id: Optional[str],
        phase: str,
        state: str,
        payload: Dict[str, Any],
        captured_at: Optional[datetime] = None,
        observed_at: Optional[datetime] = None,
        identity: Optional[Dict[str, Any]] = None,
        final_pending: bool = False,
    ) -> Dict[str, Any]:
        captured = _as_utc(captured_at or datetime.now(timezone.utc)) or datetime.now(timezone.utc)
        observed = _as_utc(observed_at or datetime.now(timezone.utc)) or datetime.now(timezone.utc)
        raw_json = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
        digest = _canonical_sha(payload)
        with self._transaction() as conn:
            cur = conn.execute(
                """INSERT INTO live_provisional_snapshots
                   (match_key, provider, event_id, captured_at, observed_at, phase, state,
                    final_pending, provisional, payload_sha256, identity_json, payload_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)""",
                (
                    str(match_key), str(provider), str(event_id or ""),
                    captured.isoformat(), observed.isoformat(), str(phase), str(state),
                    int(bool(final_pending)), digest,
                    json.dumps(identity or {}, sort_keys=True, ensure_ascii=False, default=str),
                    raw_json,
                ),
            )
            sid = int(cur.lastrowid)
        return {
            "id": sid, "match_key": str(match_key), "provider": str(provider),
            "event_id": str(event_id or ""), "captured_at": captured.isoformat(),
            "observed_at": observed.isoformat(), "phase": str(phase), "state": str(state),
            "final_pending": bool(final_pending), "provisional": True,
            "payload_sha256": digest, "identity": identity or {}, "payload": payload,
        }

    def latest_live_snapshot(self, match_key: str) -> Optional[Dict[str, Any]]:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM live_provisional_snapshots WHERE match_key=? ORDER BY id DESC LIMIT 1",
                (str(match_key),),
            ).fetchone()
            if not row:
                return None
            out = dict(row)
            try:
                out["payload"] = json.loads(out.get("payload_json") or "{}")
            except (TypeError, ValueError):
                out["payload"] = {}
            try:
                out["identity"] = json.loads(out.get("identity_json") or "{}")
            except (TypeError, ValueError):
                out["identity"] = {}
            return out
        finally:
            conn.close()

    def latest_live_snapshots(self) -> Dict[str, Dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                """SELECT s.* FROM live_provisional_snapshots s
                   JOIN (SELECT match_key, MAX(id) AS max_id FROM live_provisional_snapshots GROUP BY match_key) m
                     ON m.max_id = s.id"""
            ).fetchall()
            out: Dict[str, Dict[str, Any]] = {}
            for row in rows:
                item = dict(row)
                try:
                    item["payload"] = json.loads(item.get("payload_json") or "{}")
                except (TypeError, ValueError):
                    item["payload"] = {}
                try:
                    item["identity"] = json.loads(item.get("identity_json") or "{}")
                except (TypeError, ValueError):
                    item["identity"] = {}
                out[str(item["match_key"])] = item
            return out
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Provider response cache / per-match backoff
    # ------------------------------------------------------------------
    def get_live_provider_cache(self, cache_key: str, now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
        now_utc = _as_utc(now or datetime.now(timezone.utc)) or datetime.now(timezone.utc)
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM live_provider_cache WHERE cache_key=?", (str(cache_key),)
            ).fetchone()
            if not row:
                return None
            expires = _as_utc(row["expires_at"])
            if expires is None or expires <= now_utc:
                return None
            try:
                payload = json.loads(row["payload_json"])
            except (TypeError, ValueError):
                return None
            return {
                "cache_key": str(cache_key), "provider": row["provider"],
                "captured_at": row["captured_at"], "expires_at": row["expires_at"],
                "payload_sha256": row["payload_sha256"], "payload": payload,
            }
        finally:
            conn.close()

    def save_live_provider_cache(
        self,
        cache_key: str,
        provider: str,
        payload: Any,
        *,
        captured_at: Optional[datetime] = None,
        ttl_seconds: int = 15,
    ) -> Dict[str, Any]:
        captured = _as_utc(captured_at or datetime.now(timezone.utc)) or datetime.now(timezone.utc)
        expires = captured + timedelta(seconds=max(1, int(ttl_seconds)))
        raw_json = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
        digest = _canonical_sha(payload)
        with self._transaction() as conn:
            conn.execute(
                """INSERT INTO live_provider_cache
                   (cache_key, provider, captured_at, expires_at, payload_sha256, payload_json)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(cache_key) DO UPDATE SET
                     provider=excluded.provider, captured_at=excluded.captured_at,
                     expires_at=excluded.expires_at, payload_sha256=excluded.payload_sha256,
                     payload_json=excluded.payload_json""",
                (str(cache_key), str(provider), captured.isoformat(), expires.isoformat(), digest, raw_json),
            )
        return {"cache_key": str(cache_key), "provider": str(provider),
                "captured_at": captured.isoformat(), "expires_at": expires.isoformat(),
                "payload_sha256": digest, "payload": payload}

    def get_live_fetch_state(self, match_key: str) -> Optional[Dict[str, Any]]:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM live_fetch_state WHERE match_key=?", (str(match_key),)
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def update_live_fetch_state(
        self,
        match_key: str,
        *,
        provider: str = "ESPN_live",
        success: bool = False,
        error: Optional[str] = None,
        now: Optional[datetime] = None,
        backoff_base_seconds: int = 15,
        backoff_max_seconds: int = 120,
        next_attempt_at: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        now_utc = _as_utc(now or datetime.now(timezone.utc)) or datetime.now(timezone.utc)
        with self._transaction() as conn:
            old = conn.execute(
                "SELECT * FROM live_fetch_state WHERE match_key=?", (str(match_key),)
            ).fetchone()
            failures = int(old["consecutive_failures"] or 0) if old else 0
            last_success = old["last_success_at"] if old else None
            if success:
                failures = 0
                last_success = now_utc.isoformat()
                next_attempt = (now_utc + timedelta(seconds=max(1, int(backoff_base_seconds)))).isoformat()
                err_text = None
            else:
                failures += 1
                if next_attempt_at is not None:
                    next_attempt = _as_utc(next_attempt_at).isoformat()
                else:
                    delay = min(int(backoff_max_seconds), int(backoff_base_seconds) * (2 ** max(0, failures - 1)))
                    next_attempt = (now_utc + timedelta(seconds=delay)).isoformat()
                err_text = str(error or "Error consultando proveedor live")[:300]
            conn.execute(
                """INSERT INTO live_fetch_state
                   (match_key, provider, last_attempt_at, last_success_at, consecutive_failures,
                    next_attempt_at, last_error)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(match_key) DO UPDATE SET
                     provider=excluded.provider, last_attempt_at=excluded.last_attempt_at,
                     last_success_at=excluded.last_success_at,
                     consecutive_failures=excluded.consecutive_failures,
                     next_attempt_at=excluded.next_attempt_at, last_error=excluded.last_error""",
                (str(match_key), provider, now_utc.isoformat(), last_success, failures, next_attempt, err_text),
            )
            row = conn.execute(
                "SELECT * FROM live_fetch_state WHERE match_key=?", (str(match_key),)
            ).fetchone()
            return dict(row)
        return {"match_key": str(match_key), "provider": provider}

    # ------------------------------------------------------------------
    # Bets helpers
    # ------------------------------------------------------------------
    def active_tracked_bets(self, match_keys: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        conn = self._connect()
        try:
            sql = (
                "SELECT * FROM bets WHERE status='PENDING' AND tracking_scope='local_tracking_v1' "
                "AND compatibility_status='compatible' AND match_key IS NOT NULL AND match_key != ''"
            )
            params: List[Any] = []
            if match_keys:
                keys = [str(k) for k in match_keys]
                sql += " AND match_key IN (" + ",".join("?" for _ in keys) + ")"
                params.extend(keys)
            sql += " ORDER BY id DESC"
            return [dict(r) for r in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()

    def get_bet(self, bet_id: int) -> Optional[Dict[str, Any]]:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM bets WHERE id=?", (int(bet_id),)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def live_snapshot_counts(self) -> Dict[str, int]:
        conn = self._connect()
        try:
            return {
                "provisional_snapshots": int(
                    conn.execute("SELECT COUNT(*) FROM live_provisional_snapshots").fetchone()[0]
                )
            }
        finally:
            conn.close()
