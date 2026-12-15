"""Per-book closing lines; legacy cross-book closes are excluded from readiness."""
from datetime import datetime, timezone
import math

from utils.player_aliases import canonical_player
from utils.teams import normalize_name


def _identity(player, selection):
    return normalize_name(canonical_player(player)) if player else selection or ""


class ClosingStore:
    def save_closing_lines(self, rows):
        saved = 0
        now = datetime.now(timezone.utc).isoformat()
        with self._transaction() as conn:
            for row in rows or []:
                odds = float(row.get("closing_odds", row.get("odds")) or 0)
                if not math.isfinite(odds) or odds <= 1:
                    continue
                player = _identity(row.get("player"), "") if row.get("player") else None
                selection = _identity(row.get("player"), row.get("selection"))
                market, match = row["market"], row["match_key"]
                side, line, book = row.get("side"), row.get("line"), row.get("bookmaker") or ""
                captured = row.get("captured_at") or now
                existing = conn.execute("""SELECT id, captured_at FROM closing_lines
                    WHERE match_key=? AND market=? AND selection=? AND side IS ? AND line IS ?
                        AND bookmaker=? AND pricing_basis='same_book' ORDER BY captured_at DESC LIMIT 1""",
                    (match, market, selection, side, line, book)).fetchone()
                if existing and existing["captured_at"] >= captured:
                    continue
                if existing:
                    conn.execute("UPDATE closing_lines SET closing_odds=?, captured_at=? WHERE id=?",
                                 (odds, captured, existing["id"]))
                else:
                    conn.execute("""INSERT INTO closing_lines(match_key, market, selection, player, side,
                        line, bookmaker, closing_odds, captured_at, pricing_basis)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'same_book')""",
                        (match, market, selection, player, side, line, book, odds, captured))
                saved += 1
                # Only update the same venue and observations that predate this close.
                candidates = conn.execute("""SELECT id, player, selection, captured_at FROM odds_history
                    WHERE match_key=? AND market=? AND side IS ? AND line IS ? AND bookmaker=?""",
                    (match, market, side, line, book)).fetchall()
                for item in candidates:
                    if _identity(item["player"], item["selection"]) == selection and item["captured_at"] <= captured:
                        conn.execute("UPDATE odds_history SET closing_odds=?, closing_at=? WHERE id=?",
                                     (odds, captured, item["id"]))
                bets = conn.execute("""SELECT * FROM bets WHERE match_key=?
                    AND COALESCE(market_code,market)=? AND side IS ? AND line IS ? AND bookmaker=?""",
                    (match, market, side, line, book)).fetchall()
                for bet in bets:
                    if _identity(bet["player"], bet["selection"]) == selection and bet["created_at"] <= captured:
                        conn.execute("UPDATE bets SET odds_close=?, clv=?, clv_basis='same_book' WHERE id=?",
                                     (odds, math.log(float(bet["odds"])/odds), bet["id"]))
        return saved

    def get_closing_line(self, match_key, market, selection="", player=None, side=None, line=None, bookmaker=None):
        conn = self._connect()
        try:
            rows = conn.execute("""SELECT * FROM closing_lines WHERE match_key=? AND market=?
                AND side IS ? AND line IS ? AND pricing_basis='same_book'
                ORDER BY closing_odds DESC, captured_at DESC""", (match_key, market, side, line)).fetchall()
            target = _identity(player, selection)
            options = [dict(r) for r in rows if _identity(r["player"], r["selection"]) == target
                       and (bookmaker is None or r["bookmaker"] == bookmaker)]
            return options[0] if options else None
        finally:
            conn.close()

    def compute_clv(self, bet_id):
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM bets WHERE id=?", (bet_id,)).fetchone()
            if not row:
                raise ValueError("Apuesta no encontrada")
            bet = dict(row)
            args = dict(match_key=bet["match_key"], market=bet["market_code"] or bet["market"],
                        selection=bet["selection"], player=bet["player"], side=bet["side"], line=bet["line"])
            same = self.get_closing_line(**args, bookmaker=bet["bookmaker"]) if bet["match_key"] else None
            best = self.get_closing_line(**args) if bet["match_key"] else None
            if not same or same["captured_at"] < bet["created_at"]:
                return dict(bet_id=bet_id, available=False, odds_bet=bet["odds"],
                            reason="Sin cierre verificable de la misma casa", basis="same_book")
            clv = math.log(float(bet["odds"])/same["closing_odds"])
            return dict(bet_id=bet_id, available=True, odds_bet=bet["odds"],
                        closing_odds=same["closing_odds"], clv_log=round(clv,5),
                        clv_pct=round(math.expm1(clv)*100,3), closing_at=same["captured_at"],
                        closing_book=same["bookmaker"], basis="same_book",
                        market_best_closing_odds=best["closing_odds"] if best else None,
                        market_best_clv_pct=round((float(bet["odds"])/best["closing_odds"]-1)*100,3) if best else None)
        finally:
            conn.close()
