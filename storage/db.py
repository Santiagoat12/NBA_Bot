"""Persistencia SQLite v3.2: WAL, transacciones, CLV y control de exposicion.

Compatibilidad: las tablas de v2.2 se migran con ``ALTER TABLE``; no se
borra ni se recrea ``odds_history`` ni ``bets``.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
from typing import Any, Dict, Iterator, List, Optional, Tuple

import config
from utils.player_aliases import canonical_player
from utils.teams import normalize_name
from storage.predictions import PredictionStore
from storage.closing import ClosingStore
from storage.settlement import SettlementStore
from storage.live_tracking import LiveTrackingStore
from storage.trial import TrialStore

try:  # pragma: no cover - sqlite3 siempre esta en stdlib
    from sqlite3 import Connection
except Exception:  # pragma: no cover
    Connection = Any  # type: ignore


_IMMUTABLE_SNAPSHOT_KINDS = frozenset({
    "baseline_seed", "rebaseline_seed", "experiment_seed", "preflight_report",
    "preflight_report_original", "legacy_trial_archive", "analysis_run_manifest",
})


def _as_utc(value: str) -> Optional[datetime]:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


class ExposureLimitError(ValueError):
    """La apuesta supera un limite de riesgo configurado."""


class BankrollError(ValueError):
    """No hay bankroll suficiente."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _local_tz() -> ZoneInfo:
    try:
        return ZoneInfo(config.TIMEZONE)
    except Exception:
        return ZoneInfo("UTC")


def _today_local() -> str:
    """Fecha operativa local (default America/Bogota), no UTC."""
    return datetime.now(_local_tz()).date().isoformat()


def _local_day_bounds_utc() -> Tuple[str, str]:
    tz = _local_tz()
    today = datetime.now(tz).date()
    start = datetime.combine(today, time.min, tzinfo=tz).astimezone(timezone.utc)
    end = datetime.combine(today, time.max, tzinfo=tz).astimezone(timezone.utc)
    return start.isoformat(), end.isoformat()


# Compatibilidad con tests/scripts viejos.
def _today_utc() -> str:
    return _today_local()


def _json_map(raw: Any) -> Dict[str, float]:
    if not raw:
        return {}
    if isinstance(raw, dict):
        data = raw
    else:
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return {}
    out: Dict[str, float] = {}
    for key, value in (data or {}).items():
        try:
            out[str(key)] = float(value)
        except (TypeError, ValueError):
            continue
    return out


class Database(PredictionStore, ClosingStore, SettlementStore, LiveTrackingStore, TrialStore):
    def __init__(self, db_path: str = config.DB_PATH):
        self.db_path = db_path
        os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
        self._init_schema()

    # ------------------------------------------------------------------
    # Conexion / transacciones
    # ------------------------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=20, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    @staticmethod
    def _ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_snapshots_kind_time
                    ON snapshots(kind, created_at DESC);

                CREATE TABLE IF NOT EXISTS colombia_raw (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    captured_at TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'fetch_all_colombia',
                    payload_sha256 TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_colombia_raw_time
                    ON colombia_raw(captured_at DESC, id DESC);
                CREATE TRIGGER IF NOT EXISTS colombia_raw_no_update
                BEFORE UPDATE ON colombia_raw
                BEGIN SELECT RAISE(ABORT, 'colombia_raw is immutable'); END;
                CREATE TRIGGER IF NOT EXISTS colombia_raw_no_delete
                BEFORE DELETE ON colombia_raw
                BEGIN SELECT RAISE(ABORT, 'colombia_raw is immutable'); END;

                CREATE TABLE IF NOT EXISTS odds_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    captured_at TEXT NOT NULL,
                    match_key TEXT NOT NULL,
                    bookmaker TEXT NOT NULL,
                    market TEXT NOT NULL,
                    selection TEXT NOT NULL,
                    line REAL,
                    odds REAL NOT NULL,
                    player TEXT,
                    side TEXT,
                    closing_odds REAL,
                    closing_at TEXT,
                    result TEXT,
                    bet_id INTEGER
                );
                CREATE INDEX IF NOT EXISTS idx_odds_hist_lookup
                    ON odds_history(match_key, market, selection, captured_at DESC);

                CREATE TABLE IF NOT EXISTS closing_lines (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    match_key TEXT NOT NULL,
                    market TEXT NOT NULL,
                    selection TEXT NOT NULL,
                    player TEXT,
                    side TEXT,
                    line REAL,
                    bookmaker TEXT,
                    closing_odds REAL NOT NULL,
                    captured_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_closing_lookup
                    ON closing_lines(match_key, market, selection, captured_at DESC);

                CREATE TABLE IF NOT EXISTS bankroll_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    initial_cop REAL NOT NULL,
                    current_cop REAL NOT NULL,
                    updated_at TEXT NOT NULL,
                    daily_exposure_cop REAL DEFAULT 0,
                    daily_exposure_date TEXT,
                    player_exposure_cop TEXT DEFAULT '{}',
                    market_exposure_cop TEXT DEFAULT '{}'
                );

                CREATE TABLE IF NOT EXISTS bets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    match_name TEXT NOT NULL,
                    bookmaker TEXT NOT NULL,
                    market TEXT NOT NULL,
                    selection TEXT NOT NULL,
                    tier TEXT DEFAULT 'B',
                    odds REAL NOT NULL,
                    stake_cop REAL NOT NULL,
                    potential_return_cop REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    profit_cop REAL DEFAULT 0,
                    settled_at TEXT,
                    match_key TEXT,
                    market_code TEXT,
                    player TEXT,
                    side TEXT,
                    line REAL,
                    odds_close REAL,
                    clv REAL
                );
                CREATE TABLE IF NOT EXISTS player_positions (
                    player_key TEXT PRIMARY KEY,
                    player_name TEXT,
                    position TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )

            self._ensure_column(conn, "closing_lines", "pricing_basis", "TEXT DEFAULT 'legacy_best'")
            self._ensure_column(conn, "bets", "clv_basis", "TEXT")
            self._init_prediction_schema(conn)
            self._init_result_schema(conn)
            self._init_live_tracking_schema(conn)
            self._init_trial_schema(conn)

            # Migraciones idempotentes sobre instalaciones v2.2.
            for col, ddl in (
                ("player", "TEXT"),
                ("side", "TEXT"),
                ("closing_odds", "REAL"),
                ("closing_at", "TEXT"),
                ("result", "TEXT"),
                ("bet_id", "INTEGER"),
            ):
                self._ensure_column(conn, "odds_history", col, ddl)
            for col, ddl in (
                ("daily_exposure_cop", "REAL DEFAULT 0"),
                ("daily_exposure_date", "TEXT"),
                ("player_exposure_cop", "TEXT DEFAULT '{}'"),
                ("market_exposure_cop", "TEXT DEFAULT '{}'"),
            ):
                self._ensure_column(conn, "bankroll_state", col, ddl)
            for col, ddl in (
                ("match_key", "TEXT"),
                ("market_code", "TEXT"),
                ("player", "TEXT"),
                ("side", "TEXT"),
                ("line", "REAL"),
                ("odds_close", "REAL"),
                ("clv", "REAL"),
            ):
                self._ensure_column(conn, "bets", col, ddl)

            conn.executescript(
                """
                CREATE INDEX IF NOT EXISTS idx_odds_clv
                    ON odds_history(match_key, market, selection, closing_at);
                CREATE INDEX IF NOT EXISTS idx_odds_bet
                    ON odds_history(bet_id);
                CREATE INDEX IF NOT EXISTS idx_bets_created
                    ON bets(created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_bets_player
                    ON bets(player, status);
                CREATE INDEX IF NOT EXISTS idx_bets_market
                    ON bets(market_code, status);

                DROP TRIGGER IF EXISTS snapshots_seed_no_update;
                CREATE TRIGGER snapshots_seed_no_update
                BEFORE UPDATE ON snapshots
                WHEN OLD.kind IN ('baseline_seed', 'rebaseline_seed', 'experiment_seed', 'preflight_report', 'preflight_report_original', 'legacy_trial_archive', 'analysis_run_manifest')
                  AND (
                      NEW.id IS NOT OLD.id
                      OR NEW.kind IS NOT OLD.kind
                      OR NEW.payload_json IS NOT OLD.payload_json
                  )
                BEGIN SELECT RAISE(ABORT, 'seed snapshot content is immutable'); END;

                DROP TRIGGER IF EXISTS snapshots_protected_no_delete;
                CREATE TRIGGER snapshots_protected_no_delete
                BEFORE DELETE ON snapshots
                BEGIN
                    SELECT RAISE(ABORT, 'protected snapshot cannot be deleted')
                    WHERE OLD.kind IN ('baseline_seed', 'rebaseline_seed', 'experiment_seed', 'preflight_report', 'preflight_report_original', 'legacy_trial_archive', 'analysis_run_manifest')
                       OR EXISTS (SELECT 1 FROM predictions WHERE data_snapshot_id = OLD.id)
                       OR EXISTS (SELECT 1 FROM prediction_observations WHERE data_snapshot_id = OLD.id)
                       OR EXISTS (SELECT 1 FROM prediction_lineage WHERE snapshot_id = OLD.id)
                       OR EXISTS (
                           SELECT 1 FROM trial_run
                           WHERE data_snapshot_id = OLD.id OR preflight_snapshot_id = OLD.id
                              OR preflight_original_snapshot_id = OLD.id
                              OR preflight_revalidated_snapshot_id = OLD.id
                              OR legacy_archive_snapshot_id = OLD.id
                       )
                       OR EXISTS (
                           SELECT 1 FROM trial_history
                           WHERE data_snapshot_id = OLD.id OR rebaseline_snapshot_id = OLD.id
                              OR preflight_snapshot_id = OLD.id
                              OR preflight_original_snapshot_id = OLD.id
                              OR preflight_revalidated_snapshot_id = OLD.id
                       );
                END;
                """
            )

            row = conn.execute("SELECT id FROM bankroll_state WHERE id = 1").fetchone()
            if not row:
                conn.execute(
                    """
                    INSERT INTO bankroll_state
                        (id, initial_cop, current_cop, updated_at, daily_exposure_cop,
                         daily_exposure_date, player_exposure_cop, market_exposure_cop)
                    VALUES (1, ?, ?, ?, 0, ?, '{}', '{}')
                    """,
                    (config.INITIAL_BANKROLL_COP, config.INITIAL_BANKROLL_COP, _utc_now(), _today_local()),
                )
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Snapshots / linaje
    # ------------------------------------------------------------------
    @staticmethod
    def _referenced_snapshot_ids(conn: sqlite3.Connection) -> set[int]:
        referenced: set[int] = set()
        for table, column in (
            ("predictions", "data_snapshot_id"),
            ("prediction_observations", "data_snapshot_id"),
            ("prediction_lineage", "snapshot_id"),
            ("trial_run", "data_snapshot_id"),
            ("trial_run", "preflight_snapshot_id"),
            ("trial_run", "preflight_original_snapshot_id"),
            ("trial_run", "preflight_revalidated_snapshot_id"),
            ("trial_run", "legacy_archive_snapshot_id"),
            ("trial_history", "preflight_snapshot_id"),
            ("trial_history", "preflight_original_snapshot_id"),
            ("trial_history", "preflight_revalidated_snapshot_id"),
        ):
            columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            if column not in columns:
                continue
            for row in conn.execute(
                f"SELECT DISTINCT {column} FROM {table} WHERE {column} IS NOT NULL"
            ).fetchall():
                try:
                    referenced.add(int(row[0]))
                except (TypeError, ValueError):
                    continue
        tables = {
            str(r[0]) for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "analysis_run_snapshot_refs" in tables:
            for row in conn.execute(
                "SELECT DISTINCT snapshot_id FROM analysis_run_snapshot_refs WHERE snapshot_id IS NOT NULL"
            ).fetchall():
                try:
                    referenced.add(int(row[0]))
                except (TypeError, ValueError):
                    continue
        if "observation_lineage" in tables:
            for column in ("manifest_snapshot_id", "picks_snapshot_id", "data_snapshot_id"):
                for row in conn.execute(
                    f"SELECT DISTINCT {column} FROM observation_lineage WHERE {column} IS NOT NULL"
                ).fetchall():
                    try:
                        referenced.add(int(row[0]))
                    except (TypeError, ValueError):
                        continue
        return referenced

    @classmethod
    def _prune_snapshots(cls, conn: sqlite3.Connection, now: datetime) -> int:
        """Retencion por ventana temporal, nunca por conteo fijo.

        Protege snapshots inmutables y cualquier snapshot referenciado por
        predicciones, observaciones rechazadas o experimentos.
        """
        try:
            days = float(getattr(config, "SNAPSHOT_RETENTION_DAYS", 30))
        except (TypeError, ValueError):
            days = 30.0
        if not math.isfinite(days) or days < 0:
            return 0
        cutoff = now - timedelta(days=days)
        referenced = cls._referenced_snapshot_ids(conn)
        to_delete: List[int] = []
        for row in conn.execute("SELECT id, kind, created_at FROM snapshots").fetchall():
            snapshot_id = int(row["id"])
            if snapshot_id in referenced or row["kind"] in _IMMUTABLE_SNAPSHOT_KINDS:
                continue
            created = _as_utc(row["created_at"])
            if created is None:
                # Ante fecha ilegible se conserva: nunca borrar evidencia dudosa.
                continue
            if created < cutoff:
                to_delete.append(snapshot_id)
        if to_delete:
            conn.executemany("DELETE FROM snapshots WHERE id = ?", [(i,) for i in to_delete])
        return len(to_delete)

    def save_snapshot(self, kind: str, payload: Any) -> int:
        now = datetime.now(timezone.utc)
        with self._transaction() as conn:
            cur = conn.execute(
                "INSERT INTO snapshots (created_at, kind, payload_json) VALUES (?, ?, ?)",
                (now.isoformat(), kind, json.dumps(payload, ensure_ascii=False, default=str)),
            )
            snapshot_id = int(cur.lastrowid)
            self._prune_snapshots(conn, now)
            return snapshot_id

    def get_latest_snapshot(self, kind: str) -> Optional[Dict[str, Any]]:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT id, created_at, payload_json FROM snapshots WHERE kind = ? ORDER BY id DESC LIMIT 1",
                (kind,),
            ).fetchone()
            if not row:
                return None
            return {"id": int(row["id"]), "created_at": row["created_at"], "data": json.loads(row["payload_json"])}
        finally:
            conn.close()

    def get_snapshot(self, snapshot_id: int) -> Optional[Dict[str, Any]]:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT id, kind, created_at, payload_json FROM snapshots WHERE id = ?",
                (int(snapshot_id),),
            ).fetchone()
            if not row:
                return None
            return {
                "id": int(row["id"]),
                "kind": row["kind"],
                "created_at": row["created_at"],
                "data": json.loads(row["payload_json"]),
            }
        finally:
            conn.close()

    def save_colombia_raw(
        self, payload: Any, captured_at: Optional[str] = None, source: str = "fetch_all_colombia"
    ) -> int:
        """Guarda el payload crudo en una tabla append-only con commit propio.

        La transaccion dedicada se confirma al salir del contexto antes de que
        el llamador enriquezca o reconcilie el payload en memoria. Si el
        refresco falla despues, la evidencia cruda permanece persistida.
        """
        stamp = captured_at or _utc_now()
        payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
        digest = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
        with self._transaction() as conn:
            cur = conn.execute(
                """INSERT INTO colombia_raw (captured_at, source, payload_sha256, payload_json)
                   VALUES (?, ?, ?, ?)""",
                (stamp, source, digest, payload_json),
            )
            return int(cur.lastrowid)

    def get_latest_colombia_raw(self) -> Optional[Dict[str, Any]]:
        conn = self._connect()
        try:
            row = conn.execute(
                """SELECT id, captured_at, source, payload_sha256, payload_json
                   FROM colombia_raw ORDER BY id DESC LIMIT 1"""
            ).fetchone()
            if not row:
                return None
            return {
                "id": int(row["id"]),
                "captured_at": row["captured_at"],
                "source": row["source"],
                "payload_sha256": row["payload_sha256"],
                "data": json.loads(row["payload_json"]),
            }
        finally:
            conn.close()

    def list_colombia_raw(self, limit: int = 20) -> List[Dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                """SELECT id, captured_at, source, payload_sha256, payload_json
                   FROM colombia_raw ORDER BY id DESC LIMIT ?""",
                (max(1, min(int(limit), 500)),),
            ).fetchall()
            return [
                {
                    "id": int(row["id"]),
                    "captured_at": row["captured_at"],
                    "source": row["source"],
                    "payload_sha256": row["payload_sha256"],
                    "data": json.loads(row["payload_json"]),
                }
                for row in rows
            ]
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Odds / CLV
    # ------------------------------------------------------------------
    def record_odds_batch(self, rows: List[Dict[str, Any]]) -> None:
        if not rows:
            return
        now = _utc_now()
        with self._transaction() as conn:
            conn.executemany(
                """
                INSERT INTO odds_history
                    (captured_at, match_key, bookmaker, market, selection, line, odds,
                     player, side)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        r.get("captured_at") or now,
                        r["match_key"],
                        r["bookmaker"],
                        r["market"],
                        r["selection"],
                        r.get("line"),
                        r["odds"],
                        r.get("player"),
                        r.get("side"),
                    )
                    for r in rows
                ],
            )

    def get_clv_summary(self, current_model_only: bool = False) -> Dict[str, Any]:
        conn = self._connect()
        try:
            if current_model_only:
                from utils.model_identity import current_model_fingerprint
                # Split tickets and later refreshes of one outcome count once.
                candidates = conn.execute("""SELECT b.tier, b.market, b.clv, p.outcome_key
                    FROM bets b JOIN predictions p ON p.id=b.prediction_id
                    WHERE b.clv IS NOT NULL AND b.clv_basis='same_book'
                        AND p.model_fingerprint=? ORDER BY b.created_at, b.id""",
                    (current_model_fingerprint(self),)).fetchall()
                seen = set()
                rows = []
                for row in candidates:
                    if row["outcome_key"] not in seen:
                        seen.add(row["outcome_key"])
                        rows.append(row)
            else:
                rows = conn.execute(
                    "SELECT tier, market, clv FROM bets WHERE clv IS NOT NULL AND clv_basis='same_book'"
                ).fetchall()
        finally:
            conn.close()
        by_tier: Dict[str, List[float]] = {}
        by_market: Dict[str, List[float]] = {}
        for row in rows:
            clv = float(row["clv"])
            by_tier.setdefault(str(row["tier"] or "?"), []).append(clv)
            by_market.setdefault(str(row["market"] or "?"), []).append(clv)

        def _agg(values: List[float]) -> Dict[str, Any]:
            if not values:
                return {"n": 0, "avg_clv_pct": 0.0, "positive_rate": 0.0}
            return {
                "n": len(values),
                "avg_clv_pct": round((math.exp(sum(values) / len(values)) - 1.0) * 100, 3),
                "positive_rate": round(sum(1 for v in values if v > 0) / len(values), 3),
            }

        return {
            "n": len(rows),
            "by_tier": {k: _agg(v) for k, v in sorted(by_tier.items())},
            "by_market": {k: _agg(v) for k, v in sorted(by_market.items())},
        }

    # ------------------------------------------------------------------
    # Bankroll / exposicion
    # ------------------------------------------------------------------
    def _bankroll_row(self, conn: sqlite3.Connection) -> Dict[str, Any]:
        row = conn.execute("SELECT * FROM bankroll_state WHERE id = 1").fetchone()
        if not row:
            raise BankrollError("bankroll_state no inicializado")
        return dict(row)

    def get_bankroll(self) -> Dict[str, Any]:
        conn = self._connect()
        try:
            st = dict(self._bankroll_row(conn))
            stats = conn.execute(
                """
                SELECT
                    COUNT(*) as total_bets,
                    SUM(CASE WHEN status = 'WON' THEN 1 ELSE 0 END) as won,
                    SUM(CASE WHEN status = 'LOST' THEN 1 ELSE 0 END) as lost,
                    SUM(CASE WHEN status = 'PENDING' THEN 1 ELSE 0 END) as pending,
                    COALESCE(SUM(CASE WHEN status IN ('WON','LOST') THEN stake_cop ELSE 0 END), 0) as staked_settled,
                    COALESCE(SUM(CASE WHEN status IN ('WON','LOST') THEN profit_cop ELSE 0 END), 0) as total_profit,
                    COALESCE(SUM(CASE WHEN status = 'PENDING' THEN stake_cop ELSE 0 END), 0) as in_play_cop
                FROM bets
                """
            ).fetchone()
            st.update(dict(stats))
            staked = float(st["staked_settled"] or 0)
            st["roi_pct"] = round((float(st["total_profit"] or 0) / staked) * 100, 2) if staked > 0 else 0.0
            if st.get("daily_exposure_date") != _today_local():
                st["daily_exposure_cop"] = 0.0
            st["player_exposure"] = _json_map(st.get("player_exposure_cop"))
            st["market_exposure"] = _json_map(st.get("market_exposure_cop"))
            st["limits"] = {
                "max_stake_pct": config.MAX_STAKE_PCT,
                "max_daily_exposure_pct": config.MAX_DAILY_EXPOSURE_PCT,
                "max_player_exposure_pct": config.MAX_PLAYER_EXPOSURE_PCT,
                "max_market_exposure_pct": config.MAX_MARKET_EXPOSURE_PCT,
            }
            return st
        finally:
            conn.close()

    def set_bankroll(self, new_cop: float) -> None:
        if not math.isfinite(float(new_cop)) or float(new_cop) < 0:
            raise ValueError("Bankroll no puede ser negativo")
        with self._transaction() as conn:
            conn.execute(
                "UPDATE bankroll_state SET current_cop = ?, updated_at = ? WHERE id = 1",
                (float(new_cop), _utc_now()),
            )

    def add_bet(
        self,
        match_name: str,
        bookmaker: str,
        market: str,
        selection: str,
        odds: float,
        stake_cop: float,
        tier: str = "B",
        *,
        match_key: Optional[str] = None,
        market_code: Optional[str] = None,
        player: Optional[str] = None,
        side: Optional[str] = None,
        line: Optional[float] = None,
        enforce_limits: bool = True,
        operation_id: Optional[str] = None,
        prediction_id: Optional[str] = None,
        execution_context: Optional[Dict[str, Any]] = None,
        tracking_scope: Optional[str] = None,
        compatibility_status: Optional[str] = None,
        compatibility_reason: Optional[str] = None,
        bet_identity: Optional[Dict[str, Any]] = None,
        bet_rules: Optional[Dict[str, Any]] = None,
    ) -> int:
        odds = float(odds)
        stake = float(stake_cop)
        if not math.isfinite(odds) or odds <= 1.0:
            raise ValueError("La cuota debe ser > 1.00")
        if not math.isfinite(stake) or stake <= 0:
            raise ValueError("El stake debe ser > 0")
        tier = (tier or "B").upper()
        if tier not in ("A", "B", "C"):
            raise ValueError("Tier debe ser A, B o C")
        player_key = normalize_name(canonical_player(player)) if player else ""
        market_key = market_code or market
        scope_value = str(tracking_scope or config.LIVE_TRACKING_SCOPE).strip() or "legacy_imported"
        compat = str(
            compatibility_status
            if compatibility_status is not None
            else ("compatible" if scope_value == config.LIVE_TRACKING_SCOPE else "unverified")
        ).strip().lower()
        if compat not in ("compatible", "review", "incompatible", "unverified"):
            compat = "review"

        with self._transaction() as conn:
            request_hash = self._bet_request_hash(dict(match_name=match_name, bookmaker=bookmaker, market=market,
                selection=selection, odds=odds, stake_cop=stake, tier=tier, match_key=match_key,
                market_code=market_code, player=player, side=side, line=line, prediction_id=prediction_id,
                risk_override=not enforce_limits, user_notes=(execution_context or {}).get("user_notes","")))
            if operation_id:
                prior = conn.execute("SELECT id, request_hash FROM bets WHERE operation_id = ?", (operation_id,)).fetchone()
                if prior:
                    if prior["request_hash"] != request_hash:
                        raise ValueError("operation_id reutilizado con datos diferentes")
                    return int(prior["id"])
            if prediction_id:
                self._check_prediction_link(conn, prediction_id, match_key, market_code or market, player, side, line, bookmaker,
                                            allow_different_book=not enforce_limits)
            st = self._bankroll_row(conn)
            current = float(st["current_cop"])
            pending = float(
                conn.execute("SELECT COALESCE(SUM(stake_cop), 0) FROM bets WHERE status='PENDING'").fetchone()[0]
            )
            equity = max(current, 0.0) + pending
            if stake > current:
                raise BankrollError(f"Bankroll insuficiente: disponible {current:.0f} COP")
            if enforce_limits:
                if stake > equity * config.MAX_STAKE_PCT + 1e-6:
                    raise ExposureLimitError(
                        f"Stake {stake:.0f} supera MAX_STAKE_PCT={config.MAX_STAKE_PCT:.0%} del equity"
                    )

            today = _today_local()
            daily_used = float(st.get("daily_exposure_cop") or 0.0)
            if st.get("daily_exposure_date") != today:
                daily_used = 0.0
            player_map = _json_map(st.get("player_exposure_cop"))
            market_map = _json_map(st.get("market_exposure_cop"))

            if enforce_limits:
                risk_equity = max(1.0, equity)
                if daily_used + stake > risk_equity * config.MAX_DAILY_EXPOSURE_PCT + 1e-6:
                    raise ExposureLimitError(
                        f"Exposicion diaria superaria {config.MAX_DAILY_EXPOSURE_PCT:.0%} del equity"
                    )
                if player_key and player_map.get(player_key, 0.0) + stake > risk_equity * config.MAX_PLAYER_EXPOSURE_PCT + 1e-6:
                    raise ExposureLimitError(
                        f"Exposicion por jugador superaria {config.MAX_PLAYER_EXPOSURE_PCT:.0%} del equity"
                    )
                if market_map.get(market_key, 0.0) + stake > risk_equity * config.MAX_MARKET_EXPOSURE_PCT + 1e-6:
                    raise ExposureLimitError(
                        f"Exposicion por mercado superaria {config.MAX_MARKET_EXPOSURE_PCT:.0%} del equity"
                    )

            if not math.isfinite(stake * odds):
                raise ValueError("Importe o retorno fuera de rango")
            potential = round(stake * odds, 2)
            registered_at = _utc_now()
            cur = conn.execute(
                """
                INSERT INTO bets
                    (created_at, match_name, bookmaker, market, selection, tier, odds,
                     stake_cop, potential_return_cop, status, match_key, market_code,
                     player, side, line, tracking_scope, compatibility_status,
                     compatibility_reason, bet_identity_json, bet_rules_json,
                     registered_odds, registered_line, registered_stake_cop, registered_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    registered_at,
                    match_name,
                    bookmaker,
                    market,
                    selection,
                    tier,
                    odds,
                    stake,
                    potential,
                    match_key,
                    market_code,
                    player,
                    side,
                    line,
                    scope_value,
                    compat,
                    (str(compatibility_reason) if compatibility_reason else None),
                    json.dumps(bet_identity or {}, ensure_ascii=False, default=str),
                    json.dumps(bet_rules or {}, ensure_ascii=False, default=str),
                    odds,
                    line,
                    stake,
                    registered_at,
                ),
            )
            bet_id = int(cur.lastrowid)
            conn.execute("UPDATE bets SET operation_id=?, request_hash=?, prediction_id=?, risk_override=?, execution_context=? WHERE id=?",
                         (operation_id, request_hash, prediction_id, int(not enforce_limits),
                          json.dumps(execution_context or {},ensure_ascii=False), bet_id))
            if (execution_context or {}).get('auto_settle'):
                simple_supported = bool(
                    match_key and (
                        (market_code or '').startswith('player_')
                        or market_code in ('moneyline', 'spread', 'total')
                    )
                )
                if compat != 'compatible' or scope_value != config.LIVE_TRACKING_SCOPE:
                    note = "Cierre automático no activado: " + (
                        compatibility_reason or "registro no verificado para cierre local"
                    )
                    conn.execute(
                        "UPDATE bets SET auto_settle=0, settlement_note=? WHERE id=?",
                        (note[:300], bet_id),
                    )
                elif not simple_supported:
                    conn.execute(
                        "UPDATE bets SET auto_settle=0, settlement_note=? WHERE id=?",
                        ("Cierre automático no activado: mercado o combinada no soportada; revisar", bet_id),
                    )
                else:
                    conn.execute(
                        "UPDATE bets SET auto_settle=1, settlement_note=? WHERE id=?",
                        ("Esperando resultado NBA final R8; registro local", bet_id),
                    )

            if player_key:
                player_map[player_key] = round(player_map.get(player_key, 0.0) + stake, 2)
            market_map[market_key] = round(market_map.get(market_key, 0.0) + stake, 2)

            conn.execute(
                """
                UPDATE bankroll_state
                SET current_cop = current_cop - ?, updated_at = ?,
                    daily_exposure_cop = ?, daily_exposure_date = ?,
                    player_exposure_cop = ?, market_exposure_cop = ?
                WHERE id = 1
                """,
                (
                    stake,
                    _utc_now(),
                    round(daily_used + stake, 2),
                    today,
                    json.dumps(player_map, ensure_ascii=False),
                    json.dumps(market_map, ensure_ascii=False),
                ),
            )
            conn.execute(
                """
                INSERT INTO odds_history
                    (captured_at, match_key, bookmaker, market, selection, line, odds,
                     player, side, bet_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _utc_now(),
                    match_key or "",
                    bookmaker,
                    market_code or market,
                    selection,
                    line,
                    odds,
                    player,
                    side,
                    bet_id,
                ),
            )
            return bet_id

    def settle_bet(self, bet_id: int, result: str, *, official_evidence=None) -> Optional[Dict[str, Any]]:
        result = result.upper()
        if result not in ("WON", "LOST", "VOID"):
            raise ValueError("Resultado debe ser WON, LOST o VOID")
        with self._transaction() as conn:
            row = conn.execute("SELECT * FROM bets WHERE id = ?", (bet_id,)).fetchone()
            if not row or row["status"] != "PENDING":
                return None
            if official_evidence:
                from models.settlement import grade_contract
                proof = conn.execute("SELECT payload_json FROM result_games WHERE match_key=? AND confirmed=1 AND state='confirmed'", (row['match_key'],)).fetchone()
                row_scope = str(row["tracking_scope"] or "legacy_imported") if "tracking_scope" in row.keys() else "legacy_imported"
                row_compat = str(row["compatibility_status"] or "unverified") if "compatibility_status" in row.keys() else "unverified"
                if (
                    row_scope != config.LIVE_TRACKING_SCOPE
                    or row_compat != "compatible"
                    or not row['auto_settle']
                    or not proof
                ):
                    return None
                game = json.loads(proof[0])
                grade = grade_contract(dict(row), game)
                if grade.get('result') != result or game['game_id'] != official_evidence['game_id']:
                    raise ValueError('El resultado no coincide con la evidencia NBA')
            if row["prediction_id"]:
                forecast = conn.execute("SELECT start_time FROM predictions WHERE id=?", (row["prediction_id"],)).fetchone()
                if forecast and datetime.fromisoformat(forecast["start_time"]) > datetime.now(timezone.utc):
                    raise ValueError("El partido todavia no ha comenzado")
            stake = float(row["stake_cop"])
            odds = float(row["odds"])
            if result == "WON":
                returned = round(stake * odds, 2)
                profit = round(returned - stake, 2)
            elif result == "VOID":
                returned = stake
                profit = 0.0
            else:
                returned = 0.0
                profit = -stake

            conn.execute(
                "UPDATE bets SET status = ?, profit_cop = ?, settled_at = ? WHERE id = ?",
                (result, profit, _utc_now(), bet_id),
            )
            if returned > 0:
                conn.execute(
                    "UPDATE bankroll_state SET current_cop = current_cop + ?, updated_at = ? WHERE id = 1",
                    (returned, _utc_now()),
                )
            # Exposicion pendiente por jugador/mercado: se libera al liquidar.
            st = self._bankroll_row(conn)
            player_map = _json_map(st.get("player_exposure_cop"))
            market_map = _json_map(st.get("market_exposure_cop"))
            player_key = normalize_name(canonical_player(row["player"])) if row["player"] else ""
            market_key = row["market_code"] or row["market"]
            if player_key and player_key in player_map:
                player_map[player_key] = round(max(0.0, player_map[player_key] - stake), 2)
            if market_key in market_map:
                market_map[market_key] = round(max(0.0, market_map[market_key] - stake), 2)
            conn.execute(
                "UPDATE bankroll_state SET player_exposure_cop = ?, market_exposure_cop = ? WHERE id = 1",
                (json.dumps(player_map, ensure_ascii=False), json.dumps(market_map, ensure_ascii=False)),
            )
            conn.execute(
                "UPDATE odds_history SET result = ? WHERE bet_id = ?",
                (result, bet_id),
            )
            source = game['source'] if official_evidence else 'manual'
            conn.execute("UPDATE bets SET settlement_source=?,settlement_note=? WHERE id=?",
                         (source, 'Final '+source+' verificado; registro local, no confirmación de pago de la casa' if official_evidence else 'Resultado confirmado manualmente',bet_id))
            conn.execute("INSERT INTO settlement_audit(bet_id,source,game_id,result,actual_value,created_at,payload_json) VALUES (?,?,?,?,?,?,?)",
                         (bet_id,source,(official_evidence or {}).get('game_id'),result,(official_evidence or {}).get('actual'),_utc_now(),json.dumps(official_evidence or {})))
            updated = dict(conn.execute("SELECT * FROM bets WHERE id = ?", (bet_id,)).fetchone())
            return updated

    def list_bets(self, status: Optional[str] = None, limit: int = 20) -> List[Dict[str, Any]]:
        conn = self._connect()
        try:
            if status:
                rows = conn.execute(
                    "SELECT * FROM bets WHERE status = ? ORDER BY id DESC LIMIT ?",
                    (status.upper(), limit),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM bets ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def pending_exposure(self) -> Dict[str, Any]:
        """Exposicion viva calculada desde la tabla, para auditar los campos."""
        conn = self._connect()
        try:
            today = _today_local()
            tz = _local_tz()
            rows = conn.execute("SELECT created_at, stake_cop FROM bets").fetchall()
            daily = 0.0
            for row in rows:
                try:
                    created = datetime.fromisoformat(str(row["created_at"]).replace("Z", "+00:00"))
                    if created.tzinfo is None:
                        created = created.replace(tzinfo=timezone.utc)
                    if created.astimezone(tz).date().isoformat() == today:
                        daily += float(row["stake_cop"] or 0.0)
                except (TypeError, ValueError):
                    continue
            pending = conn.execute(
                "SELECT COALESCE(SUM(stake_cop),0) FROM bets WHERE status='PENDING'"
            ).fetchone()[0]
            return {"daily_stakes": float(daily or 0), "pending_cop": float(pending or 0)}
        finally:
            conn.close()

    def get_odds_history(
        self,
        *,
        match_key: Optional[str] = None,
        market: Optional[str] = None,
        line: Optional[float] = None,
        player: Optional[str] = None,
        limit: int = 120,
    ) -> List[Dict[str, Any]]:
        """Historial de cuotas para el panel de detalle del dashboard."""
        clauses: List[str] = []
        params: List[Any] = []
        if match_key:
            clauses.append("match_key = ?")
            params.append(match_key)
        if market:
            clauses.append("market = ?")
            params.append(market)
        if line is not None:
            clauses.append("line = ?")
            params.append(float(line))
        if player:
            clauses.append("(player = ? OR selection = ?)")
            params.extend([player, player])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        conn = self._connect()
        try:
            rows = conn.execute(
                f"""
                SELECT captured_at, match_key, bookmaker, market, selection, line,
                       odds, player, side, closing_odds, closing_at, bet_id
                FROM odds_history
                {where}
                ORDER BY captured_at DESC, id DESC
                LIMIT ?
                """,
                (*params, min(max(int(limit), 1), 500)),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def get_player_positions(self, max_age_days: Optional[int] = None) -> Dict[str, str]:
        ttl_days = config.POSITIONS_TTL_DAYS if max_age_days is None else int(max_age_days)
        conn = self._connect()
        try:
            if ttl_days and ttl_days > 0:
                cutoff = datetime.now(timezone.utc).timestamp() - ttl_days * 86400
                cutoff_iso = datetime.fromtimestamp(cutoff, tz=timezone.utc).isoformat()
                rows = conn.execute(
                    "SELECT player_key, position FROM player_positions WHERE updated_at >= ?",
                    (cutoff_iso,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT player_key, position FROM player_positions").fetchall()
            return {str(row["player_key"]): str(row["position"]) for row in rows if row["position"]}
        finally:
            conn.close()

    def get_captured_closing_keys(self, date_prefix: Optional[str] = None) -> set[tuple[str, str]]:
        """Recupera (fecha, match_key) ya guardados en closing_lines para sobrevivir reinicios."""
        conn = self._connect()
        try:
            if date_prefix:
                rows = conn.execute(
                    "SELECT DISTINCT match_key FROM closing_lines WHERE match_key LIKE ?",
                    (f"%_{date_prefix}",),
                ).fetchall()
            else:
                rows = conn.execute("SELECT DISTINCT match_key FROM closing_lines").fetchall()
            out: set[tuple[str, str]] = set()
            for row in rows:
                mk = str(row["match_key"] or "")
                if mk:
                    out.add((mk.rsplit("_", 1)[-1], mk))
            return out
        finally:
            conn.close()

    def get_validation_summary(self) -> Dict[str, Any]:
        """Metricas de validacion en modo papel (CLV, volumen por tier y metas)."""
        clv = self.get_clv_summary(current_model_only=True)
        conn = self._connect()
        try:
            settled_rows = conn.execute(
                "SELECT tier, market, status, odds, stake_cop, profit_cop, clv FROM bets WHERE status IN ('WON', 'LOST')"
            ).fetchall()
            total_bets = int(conn.execute("SELECT COUNT(*) FROM bets").fetchone()[0])
            pending_bets = int(conn.execute("SELECT COUNT(*) FROM bets WHERE status = 'PENDING'").fetchone()[0])
            closing_count = int(conn.execute("SELECT COUNT(*) FROM closing_lines").fetchone()[0])
        finally:
            conn.close()

        by_tier: Dict[str, Dict[str, Any]] = {}
        for tier_name, target in (
            ("A", config.PAPER_TARGET_TIER_A),
            ("B", config.PAPER_TARGET_TIER_B),
            ("C", config.PAPER_TARGET_TIER_C),
        ):
            t_rows = [r for r in settled_rows if str(r["tier"] or "").upper() == tier_name]
            won = sum(1 for r in t_rows if r["status"] == "WON")
            staked = sum(float(r["stake_cop"] or 0.0) for r in t_rows)
            profit = sum(float(r["profit_cop"] or 0.0) for r in t_rows)
            clv_info = (clv.get("by_tier") or {}).get(tier_name) or {"n": 0, "avg_clv_pct": 0.0, "positive_rate": 0.0}
            by_tier[tier_name] = {
                "settled": len(t_rows),
                "won": won,
                "win_rate_pct": round((won / len(t_rows)) * 100, 1) if t_rows else 0.0,
                "roi_pct": round((profit / staked) * 100, 2) if staked > 0 else 0.0,
                "clv_n": clv_info["n"],
                "avg_clv_pct": clv_info["avg_clv_pct"],
                "clv_positive_rate_pct": round(clv_info["positive_rate"] * 100, 1),
                "target_n": target,
                "progress_pct": round(min(100.0, (clv_info["n"] / max(1, target)) * 100), 1),
            }

        clv_n = int(clv.get("n") or 0)
        settled_n = len(settled_rows)
        ready_clv = clv_n >= config.PAPER_TARGET_CLV_TOTAL
        calibration = self.get_prediction_validation()
        ready_cal = calibration["passed"]
        tier_a_clv = by_tier["A"]["avg_clv_pct"]
        tier_a_ready = by_tier["A"]["clv_n"] >= config.PAPER_TARGET_TIER_A and tier_a_clv > 1.0

        return {
            "calibration": calibration,
            "total_bets": total_bets,
            "settled_bets": settled_n,
            "pending_bets": pending_bets,
            "closing_lines_stored": closing_count,
            "clv": clv,
            "by_tier": by_tier,
            "targets": {
                "clv_total": config.PAPER_TARGET_CLV_TOTAL,
                "calibration_total": config.PAPER_TARGET_CALIBRATION_TOTAL,
                "tier_a": config.PAPER_TARGET_TIER_A,
                "tier_b": config.PAPER_TARGET_TIER_B,
                "tier_c": config.PAPER_TARGET_TIER_C,
            },
            "readiness": {
                "clv_progress_pct": round(min(100.0, (clv_n / max(1, config.PAPER_TARGET_CLV_TOTAL)) * 100), 1),
                "calibration_progress_pct": round(
                    min(100.0, (calibration["n"] / max(1, config.PAPER_TARGET_CALIBRATION_TOTAL)) * 100), 1
                ),
                "ready_for_real_money": bool(ready_clv and ready_cal and tier_a_ready),
                "verdict": (
                    "Evidencia prospectiva inicial suficiente; requiere revision manual"
                    if (ready_clv and ready_cal and tier_a_ready)
                    else "Modo papel obligatorio: falta evidencia estadistica (CLV y calibracion)"
                ),
            },
        }

    def upsert_player_positions(self, positions: Dict[str, str]) -> int:
        if not positions:
            return 0
        now = _utc_now()
        with self._transaction() as conn:
            conn.executemany(
                """
                INSERT INTO player_positions (player_key, player_name, position, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(player_key) DO UPDATE SET
                    position = excluded.position,
                    updated_at = excluded.updated_at
                """,
                [(key, key, str(pos).upper(), now) for key, pos in positions.items() if pos],
            )
        return len(positions)

    def purge_old_odds(self, days: int = config.ODDS_HISTORY_DAYS) -> int:
        days = max(1, int(days))
        cutoff = datetime.now(timezone.utc).timestamp() - days * 86400
        cutoff_iso = datetime.fromtimestamp(cutoff, tz=timezone.utc).isoformat()
        with self._transaction() as conn:
            cur = conn.execute(
                "DELETE FROM odds_history WHERE captured_at < ? AND bet_id IS NULL",
                (cutoff_iso,),
            )
            return int(cur.rowcount or 0)
