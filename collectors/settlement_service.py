"""Bounded free NBA queries; persistent state and isolated failures per game."""
from datetime import datetime, timezone
import threading
from collectors.results import fetch_result_evidence

LOCK = threading.Lock()


def _record_unavailable(db, match_key, reason, now):
    stamp = now.isoformat()
    with db._transaction() as conn:
        old = conn.execute(
            "SELECT confirmed, state, review_reason FROM result_games WHERE match_key=?",
            (match_key,),
        ).fetchone()
        if old and ((old["confirmed"] and old["state"] == "confirmed") or old["state"] == "review"):
            conn.execute(
                "UPDATE result_games SET checked_at=? WHERE match_key=?",
                (stamp, match_key),
            )
            return
        conn.execute(
            """INSERT INTO result_games
               (match_key, checked_at, confirmed, state, reason, review_reason)
               VALUES (?, ?, 0, 'pending', ?, NULL)
               ON CONFLICT(match_key) DO UPDATE SET
                 checked_at=excluded.checked_at,
                 state='pending',
                 reason=excluded.reason
               WHERE result_games.confirmed=0 AND result_games.state!='review'""",
            (match_key, stamp, reason),
        )


def run_settlement(db):
    if not LOCK.acquire(blocking=False):
        return dict(busy=True)
    report = dict(checked=0, predictions=0, bets=0, review=0, observations=0, evidence=0, errors=0)
    try:
        for key in db.result_candidates():
            try:
                fetched = fetch_result_evidence(db, key)
                report["checked"] += 1
                evidence = fetched.get("evidence") or []
                errors = fetched.get("errors") or {}
                if not evidence:
                    detail = ", ".join(f"{source}={reason}" for source, reason in sorted(errors.items()))
                    _record_unavailable(
                        db, key,
                        "Sin evidencia final disponible de proveedores independientes" + (f": {detail}" if detail else ""),
                        datetime.now(timezone.utc),
                    )
                    if errors:
                        report["errors"] += 1
                    continue
                confirmed = False
                for game in evidence:
                    report["evidence"] += 1
                    if db.observe_result(key, game):
                        confirmed = True
                if confirmed:
                    counts = db.apply_official_result(key)
                    for name, value in counts.items():
                        report[name] = int(report.get(name, 0)) + int(value)
            except Exception as exc:
                # Persist a concise failure without URLs, tokens, or traceback.
                report["errors"] += 1
                _record_unavailable(
                    db, key,
                    "Consulta pendiente: " + type(exc).__name__,
                    datetime.now(timezone.utc),
                )
        db.save_snapshot("settlement_run", dict(**report, checked_at=datetime.now(timezone.utc).isoformat()))
        return report
    finally:
        LOCK.release()
