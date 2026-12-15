"""Bounded free NBA queries; persistent state and isolated failures per game."""
from datetime import datetime,timezone
import threading
from collectors.results import fetch_result

LOCK=threading.Lock()


def run_settlement(db):
    if not LOCK.acquire(blocking=False):return dict(busy=True)
    report=dict(checked=0,predictions=0,bets=0,review=0,errors=0)
    try:
        for key in db.result_candidates():
            try:
                game=fetch_result(db,key)
                report['checked']+=1
                if db.observe_result(key,game):
                    counts=db.apply_official_result(key)
                    for k,v in counts.items():report[k]+=v
            except Exception as exc:
                # Persist a concise failure without URLs, tokens, or traceback.
                report['errors']+=1
                with db._transaction() as conn:
                    conn.execute("""INSERT INTO result_games(match_key,checked_at,state,reason) VALUES (?,?,'error',?)
                      ON CONFLICT(match_key) DO UPDATE SET checked_at=excluded.checked_at,reason=excluded.reason""",
                      (key,datetime.now(timezone.utc).isoformat(),'Consulta pendiente: '+type(exc).__name__))
        db.save_snapshot('settlement_run',dict(**report,checked_at=datetime.now(timezone.utc).isoformat()))
        return report
    finally:LOCK.release()
