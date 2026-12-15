"""Preserve the source ledger when switching to a prepared independent version."""
from pathlib import Path
import sqlite3,shutil,os,time


def _columns(conn, schema, table):
    return [row[1] for row in conn.execute(f'PRAGMA {schema}.table_info("{table}")')]


def _remove_sidecars(path):
    """Delete SQLite ``-wal``/``-shm`` leftovers for a database path."""
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(path) + suffix)
        if sidecar.exists():
            sidecar.unlink()


def prepare_once(root):
    root=Path(root).resolve();marker=root/"data/.upgrade_from"
    if not marker.exists():return False
    source=Path(marker.read_text().strip()).resolve()
    if source.parent!=root.parent or not source.name.startswith("nba-quant-bot-v") or source==root:
        raise ValueError("Unexpected upgrade source")
    origin=source/"data/nba_quant_v3.sqlite";target=root/"data/nba_quant_v3.sqlite"
    if not origin.is_file() or not target.is_file():raise ValueError("Prepared database or original database missing")
    backups=root/"data/backups";backups.mkdir(exist_ok=True);stamp=time.strftime("%Y%m%d-%H%M%S")
    original_backup=backups/("source-"+stamp+".sqlite")
    prepared_backup=backups/("prepared-"+stamp+".sqlite")
    # The source ledger is opened read-only: never mutate the previous install.
    origin_conn=sqlite3.connect(f"file:{origin}?mode=ro",uri=True)
    backup_conn=sqlite3.connect(original_backup)
    try:origin_conn.backup(backup_conn)
    finally:backup_conn.close();origin_conn.close()
    target_conn=sqlite3.connect(target);backup_conn=sqlite3.connect(prepared_backup)
    try:target_conn.backup(backup_conn)
    finally:backup_conn.close();target_conn.close()

    merged=root/"data/upgrade-merged.sqlite";shutil.copy2(original_backup,merged)
    _remove_sidecars(merged)
    c=sqlite3.connect(merged)
    try:
        c.execute("ATTACH DATABASE ? AS prepared",(str(target),))
        for table,sql in c.execute("SELECT name,sql FROM prepared.sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall():
            if table in ("bets","bankroll_state"):continue
            if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone():c.execute(sql)
            # A newer prepared DB may carry columns the original file does not
            # have yet: copy only the intersection to avoid OperationalError.
            prepared_cols=_columns(c,"prepared",table)
            main_cols=set(_columns(c,"main",table))
            cols=[name for name in prepared_cols if name in main_cols]
            if table in ("snapshots","odds_history","closing_lines") and "id" in cols:cols.remove("id")
            if not cols:continue
            names=",".join('"'+x+'"' for x in cols)
            c.execute(f'INSERT OR IGNORE INTO main."{table}" ({names}) SELECT {names} FROM prepared."{table}" EXCEPT SELECT {names} FROM main."{table}"')
        if c.execute("SELECT 1 FROM prepared.sqlite_master WHERE type='table' AND name='snapshots'").fetchone():
            for kind in ("picks","colombia_raw","injuries","b2b","model_registry","team_models","team_history","nba_schedule","odds_reference","odds_api_account"):
                row=c.execute("SELECT created_at,kind,payload_json FROM prepared.snapshots WHERE kind=? ORDER BY id DESC LIMIT 1",(kind,)).fetchone()
                if row and not c.execute("SELECT 1 FROM snapshots WHERE created_at=? AND kind=?",(row[0],kind)).fetchone():
                    c.execute("INSERT INTO snapshots(created_at,kind,payload_json) VALUES(?,?,?)",row)
        c.commit()
        if c.execute("PRAGMA integrity_check").fetchone()[0]!="ok":raise ValueError("Merged database failed integrity check")
        c.execute("DETACH DATABASE prepared")
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:c.close()
    # Every connection is closed now. Remove WAL/SHM leftovers (both the merged
    # file and the old target) before the atomic replace so no stale journal can
    # be replayed against the new database.
    _remove_sidecars(merged)
    _remove_sidecars(target)
    os.replace(merged,target)
    marker.rename(root/"data/.upgrade_completed")
    return True
