"""Prepare a separate WSL installation using an online SQLite backup."""
import argparse
import os
from pathlib import Path
import shutil
import sqlite3
import sys

from dotenv import dotenv_values, set_key

ROOT = Path(__file__).resolve().parents[1]


def prepare(source):
    source = Path(source).expanduser().resolve()
    if source == ROOT:
        raise ValueError("La carpeta de origen debe ser otra version")
    settings = dotenv_values(source / ".env")
    source_db = Path(settings.get("DB_PATH") or "data/nba_quant_v3.sqlite").expanduser()
    if not source_db.is_absolute():
        source_db = source / source_db
    target_db = ROOT / "data/nba_quant_v3.sqlite"
    if target_db.exists() or (ROOT / ".env").exists():
        raise ValueError("Destino ya preparado: no se sobrescriben datos ni .env")
    target_db.parent.mkdir(parents=True, exist_ok=True)
    if source_db.is_file():
        with sqlite3.connect("file:" + str(source_db) + "?mode=ro", uri=True) as src:
            with sqlite3.connect(str(target_db)) as dst:
                src.backup(dst)
    if (source / ".env").exists():
        shutil.copyfile(source / ".env", ROOT / ".env")
        os.chmod(ROOT / ".env", 0o600)
        # Even an absolute DB_PATH in the previous .env must not point to live data.
        set_key(str(ROOT / ".env"), "DB_PATH", "data/nba_quant_v3.sqlite")
    else:
        shutil.copyfile(ROOT / ".env.example", ROOT / ".env")
        os.chmod(ROOT / ".env", 0o600)
    os.chdir(ROOT)
    sys.path.insert(0, str(ROOT))
    # Respect this release's .env even when a venv was activated elsewhere.
    os.environ["DB_PATH"] = str(target_db)
    from storage.db import Database
    db = Database(str(target_db))
    with db._connect() as conn:
        check = conn.execute("PRAGMA integrity_check").fetchone()[0]
    if check != "ok":
        raise RuntimeError("Fallo de integridad SQLite: " + check)
    print("Preparado:", ROOT)
    print("SQLite independiente:", target_db)
    print("La instalacion anterior sigue intacta. Los picks heredados requieren recalculo.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", help="Carpeta de la version anterior")
    prepare(parser.parse_args().source)
