from pathlib import Path
import pytest
from storage.db import Database
from tools.upgrade_runtime import prepare_once

def test_upgrade_keeps_latest_source_bets_and_is_idempotent(tmp_path):
    source=tmp_path/"nba-quant-bot-v4.2.1";target=tmp_path/"nba-quant-bot-v4.2.2"
    (source/"data").mkdir(parents=True);(target/"data").mkdir(parents=True)
    old=Database(str(source/"data/nba_quant_v3.sqlite"));new=Database(str(target/"data/nba_quant_v3.sqlite"))
    bid=old.add_bet("Game","BetPlay","Points","A",1.9,500)
    new.save_snapshot("picks",{"summary":{"version":"new"}})
    marker=target/"data/.upgrade_from";marker.write_text(str(source))
    assert prepare_once(target)
    result=Database(str(target/"data/nba_quant_v3.sqlite"))
    assert result.get_bankroll()["current_cop"]==29500
    assert result.list_bets()[0]["id"]==bid
    assert result.get_latest_snapshot("picks")["data"]["summary"]["version"]=="new"
    assert list((target/"data/backups").glob("source-*.sqlite"))
    assert not prepare_once(target)

def test_upgrade_rejects_external_source_path(tmp_path):
    root=tmp_path/"nba-quant-bot-v4.2.2";(root/"data").mkdir(parents=True)
    (root/"data/.upgrade_from").write_text(str(tmp_path.parent/"unexpected"))
    with pytest.raises(ValueError,match="Unexpected upgrade source"):prepare_once(root)


def test_upgrade_tolerates_new_columns_and_cleans_wal_sidecars(tmp_path):
    import sqlite3
    source=tmp_path/"nba-quant-bot-v4.2.2";target=tmp_path/"nba-quant-bot-v4.2.3"
    (source/"data").mkdir(parents=True);(target/"data").mkdir(parents=True)
    old=Database(str(source/"data/nba_quant_v3.sqlite"));new=Database(str(target/"data/nba_quant_v3.sqlite"))
    old.add_bet("Game","BetPlay","Points","A",1.9,500)
    new.save_snapshot("picks",{"summary":{"version":"prepared"}})
    # El esquema preparado puede traer columnas que el archivo original aun no tiene.
    conn=sqlite3.connect(target/"data/nba_quant_v3.sqlite")
    conn.execute("ALTER TABLE snapshots ADD COLUMN new_metric TEXT")
    conn.execute("UPDATE snapshots SET new_metric='x'")
    conn.commit();conn.close()
    # Restos WAL/SHM de una ejecucion previa: deben desaparecer antes del swap.
    (target/"data/nba_quant_v3.sqlite-wal").write_bytes(b"")
    (target/"data/nba_quant_v3.sqlite-shm").write_bytes(b"")
    (target/"data/.upgrade_from").write_text(str(source))
    assert prepare_once(target)
    assert not (target/"data/nba_quant_v3.sqlite-wal").exists()
    assert not (target/"data/nba_quant_v3.sqlite-shm").exists()
    assert not (target/"data/upgrade-merged.sqlite").exists()
    result=Database(str(target/"data/nba_quant_v3.sqlite"))
    assert result.get_bankroll()["current_cop"]==29500
    assert result.list_bets()[0]["selection"]=="A"
    assert result.get_latest_snapshot("picks")["data"]["summary"]["version"]=="prepared"
    conn=sqlite3.connect(target/"data/nba_quant_v3.sqlite")
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
        assert conn.execute("SELECT COUNT(*) FROM snapshots WHERE kind='picks'").fetchone()[0]==1
    finally:conn.close()
    assert not prepare_once(target)
