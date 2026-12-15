"""Persistent final-result confirmation, restart-safe retries, and evidence."""
import hashlib
import json
from datetime import datetime, timedelta, timezone
import config
from models.settlement import grade_contract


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
        """)
        self._ensure_column(conn, "bets", "auto_settle", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column(conn, "bets", "settlement_note", "TEXT")
        self._ensure_column(conn, "bets", "settlement_source", "TEXT")
        self._ensure_column(conn, "prediction_results", "source", "TEXT NOT NULL DEFAULT 'manual'")

    def set_bet_automation(self, bet_id, enabled):
        with self._transaction() as conn:
            row = conn.execute("SELECT * FROM bets WHERE id=?", (bet_id,)).fetchone()
            if not row or row["status"] != "PENDING":
                raise ValueError("Solo apuestas pendientes")
            if enabled and (not row["match_key"] or not (row["market_code"] or "").startswith("player_") and row["market_code"] not in ("moneyline", "spread", "total")):
                raise ValueError("Contrato sin identidad o mercado compatible")
            conn.execute("UPDATE bets SET auto_settle=?, settlement_note=? WHERE id=?",
                         (int(enabled), "Esperando resultado NBA final" if enabled else "Liquidación manual", bet_id))

    def observe_result(self, match_key, game, now=None):
        now = now or datetime.now(timezone.utc)
        stamp = now.isoformat()
        if game is None:
            with self._transaction() as conn:
                conn.execute("INSERT INTO result_games(match_key,checked_at,state,reason) VALUES (?,?,'pending','NBA aún no confirma final') ON CONFLICT(match_key) DO UPDATE SET checked_at=excluded.checked_at", (match_key, stamp))
            return False
        if not game.get("final") or game.get("match_key") != match_key or game.get("source") not in ("NBA","ESPN"):
            raise ValueError("Evidencia final inválida")
        if datetime.fromisoformat(game['start_time']) > now-timedelta(minutes=90):
            raise ValueError('Final inconsistente con la hora de inicio')
        payload = json.dumps(game, sort_keys=True, ensure_ascii=False)
        digest = hashlib.sha256(payload.encode()).hexdigest()
        with self._transaction() as conn:
            old = conn.execute("SELECT * FROM result_games WHERE match_key=?", (match_key,)).fetchone()
            if old and old["confirmed"] and old["digest"] != digest:
                conn.execute("UPDATE result_games SET state='review',reason='NBA corrigió el resultado; revisar sin reabonar automáticamente',checked_at=? WHERE match_key=?", (stamp,match_key))
                return False
            first = old["first_seen"] if old and old["digest"] == digest else stamp
            confirmed = (now-datetime.fromisoformat(first)).total_seconds() >= config.SETTLEMENT_CONFIRM_SECONDS
            conn.execute("""INSERT INTO result_games VALUES (?,?,?,?,?,?,?,?)
              ON CONFLICT(match_key) DO UPDATE SET payload_json=excluded.payload_json,digest=excluded.digest,
              first_seen=excluded.first_seen,checked_at=excluded.checked_at,confirmed=excluded.confirmed,
              state=excluded.state,reason=excluded.reason""",
              (match_key,payload,digest,first,stamp,int(confirmed),'confirmed' if confirmed else 'confirming',
               'Final '+game['source']+' verificado' if confirmed else 'Esperando segunda consulta estable'))
        return confirmed

    def official_game(self, match_key):
        conn=self._connect()
        try:
            row=conn.execute("SELECT payload_json FROM result_games WHERE match_key=? AND confirmed=1 AND state='confirmed'",(match_key,)).fetchone()
            return json.loads(row[0]) if row else None
        finally:conn.close()

    def result_candidates(self, now=None):
        now=now or datetime.now(timezone.utc)
        # Preserve older pending bets, but bound forecast catch-up to 30 days.
        with self._transaction() as conn:
            rows=conn.execute("""SELECT match_key,MIN(start_time) start_time FROM predictions p
              LEFT JOIN prediction_results r ON p.id=r.prediction_id
              WHERE r.prediction_id IS NULL AND p.start_time<=? AND p.start_time>=?
              GROUP BY match_key""",((now-timedelta(minutes=90)).isoformat(),(now-timedelta(days=30)).isoformat())).fetchall()
            keys={r["match_key"] for r in rows}
            for row in conn.execute("SELECT DISTINCT match_key FROM bets WHERE auto_settle=1 AND status='PENDING'"):
                try:
                    day=datetime.fromisoformat(row[0].rsplit('_',1)[-1]).replace(tzinfo=timezone.utc)
                    if day<=now:keys.add(row[0])
                except (ValueError,AttributeError):continue
            checked={r['match_key']:r['checked_at'] or '' for r in conn.execute('SELECT match_key,checked_at FROM result_games')}
        return sorted(keys,key=lambda k:(checked.get(k,''),k))[:config.SETTLEMENT_MAX_GAMES]

    def apply_official_result(self, match_key):
        game=self.official_game(match_key)
        if not game:return dict(predictions=0,bets=0,review=0)
        count=dict(predictions=0,bets=0,review=0)
        stamp=datetime.now(timezone.utc).isoformat()
        with self._transaction() as conn:
            rows=conn.execute("SELECT p.* FROM predictions p LEFT JOIN prediction_results r ON p.id=r.prediction_id WHERE p.match_key=? AND r.prediction_id IS NULL",(match_key,)).fetchall()
            for row in rows:
                graded=grade_contract(dict(row),game)
                if graded['status'] not in ('graded','not_played'):continue
                conn.execute("INSERT OR IGNORE INTO prediction_results(prediction_id,actual_value,result,settled_at,source) VALUES (?,?,?,?,?)",
                  (row['id'],graded.get('actual',0),graded.get('result','EXCLUDED'),stamp,game['source']))
                count['predictions']+=1
            bets=[dict(r) for r in conn.execute("SELECT * FROM bets WHERE match_key=? AND auto_settle=1 AND status='PENDING'",(match_key,))]
        for bet in bets:
            graded=grade_contract(bet,game)
            if graded['status']!='graded':
                with self._transaction() as conn:
                    conn.execute('UPDATE bets SET settlement_note=? WHERE id=? AND status=\'PENDING\'',(graded['reason'],bet['id']))
                count['review']+=1
                continue
            # settle_bet checks PENDING inside its money transaction: retries and
            # concurrent manual settlement cannot credit the ledger twice.
            updated=self.settle_bet(bet['id'],graded['result'],official_evidence=dict(game_id=game['game_id'],actual=graded['actual'],source_url=game['source_url']))
            count['bets']+=bool(updated)
        return count

    def settlement_status(self):
        conn=self._connect()
        try:
            pending=conn.execute("SELECT COUNT(*) FROM bets WHERE status='PENDING' AND auto_settle=1").fetchone()[0]
            rows=[dict(r) for r in conn.execute('SELECT match_key,state,reason,checked_at FROM result_games ORDER BY checked_at DESC LIMIT 15')]
            last=conn.execute("SELECT MAX(created_at) FROM settlement_audit WHERE source IN ('NBA','ESPN')").fetchone()[0]
            return dict(enabled=config.ENABLE_AUTO_SETTLEMENT,poll_seconds=config.SETTLEMENT_POLL_SECONDS,pending_auto=pending,last_settled_at=last,games=rows)
        finally:conn.close()
