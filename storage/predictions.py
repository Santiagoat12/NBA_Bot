"""Append-only forecasts and prospective results, independent of snapshot retention."""
from datetime import datetime, timezone
import hashlib
import json
import math

import config
from utils.model_identity import model_fingerprint, current_model_fingerprint
from utils.player_aliases import canonical_player
from utils.teams import normalize_name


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
                payload_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_prediction_model ON predictions(model_fingerprint, outcome_key, issued_at);
            CREATE TABLE IF NOT EXISTS prediction_results (
                prediction_id TEXT PRIMARY KEY REFERENCES predictions(id),
                actual_value REAL NOT NULL, result TEXT NOT NULL, settled_at TEXT NOT NULL
            );
            CREATE TRIGGER IF NOT EXISTS predictions_no_update BEFORE UPDATE ON predictions
            BEGIN SELECT RAISE(ABORT, 'predictions are immutable'); END;
            CREATE TRIGGER IF NOT EXISTS predictions_no_delete BEFORE DELETE ON predictions
            BEGIN SELECT RAISE(ABORT, 'predictions are immutable'); END;
            CREATE TRIGGER IF NOT EXISTS prediction_results_no_update BEFORE UPDATE ON prediction_results
            BEGIN SELECT RAISE(ABORT, 'prediction results are immutable'); END;
            CREATE TRIGGER IF NOT EXISTS prediction_results_no_delete BEFORE DELETE ON prediction_results
            BEGIN SELECT RAISE(ABORT, 'prediction results are immutable'); END;
        """)

    @staticmethod
    def _bet_request_hash(payload):
        return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    def record_predictions(self, analysis):
        issued = datetime.now(timezone.utc)
        fingerprint = current_model_fingerprint(self)
        with self._transaction() as conn:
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
                                   "model_fingerprint": fingerprint}
                        ident = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()
                        conn.execute("""INSERT OR IGNORE INTO predictions VALUES
                            (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                            (ident, issued.isoformat(), start.isoformat(), config.VERSION, fingerprint,
                             outcome, pick["match_key"], player, pick["market_code"], pick["side"],
                             line, pick["bookmaker"], odds, p_model, p_market, p_push,
                             int(not pick.get("needs_review") and pick.get("market_style", "two_way") == "two_way"), json.dumps(payload, ensure_ascii=False)))
                        pick["prediction_id"] = ident
                    except (KeyError, TypeError, ValueError):
                        continue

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

    def get_prediction_validation(self):
        from models.validation import evaluate_predictions
        conn = self._connect()
        try:
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM predictions WHERE model_fingerprint=? AND eligible=1 ORDER BY issued_at, id",
                (current_model_fingerprint(self),))]
            actuals = {r['outcome_key']: dict(r) for r in conn.execute("SELECT r.*,p.outcome_key FROM prediction_results r JOIN predictions p ON p.id=r.prediction_id WHERE r.source IN ('NBA','ESPN')")}
            for row in rows:
                actual = actuals.get(row['outcome_key'])
                if actual:
                    value=actual['actual_value']
                    row['result'] = ('EXCLUDED' if actual['result']=='EXCLUDED' else 'VOID' if value==row['line'] else
                                     'WON' if ((value>row['line'])==(row['side']=='over')) else 'LOST')
                row['market_style'] = json.loads(row['payload_json']).get('market_style','two_way')
            return evaluate_predictions(rows)
        finally:
            conn.close()
