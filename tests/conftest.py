import os
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("DB_PATH", str(ROOT / "data" / "test_import.sqlite"))
os.environ['ENABLE_AUTO_SETTLEMENT']='false'


@pytest.fixture()
def tmp_path():
    """Sustituye el fixture de pytest para evitar el temp ACL de Windows."""
    base = ROOT / "test_tmp"
    base.mkdir(exist_ok=True)
    path = base / uuid.uuid4().hex
    path.mkdir(parents=True, exist_ok=True)
    return path


@pytest.fixture(autouse=True)
def offline_added_context_sources(monkeypatch):
    import collectors.availability as availability
    def unavailable(*args,**kwargs):raise RuntimeError("Official report unavailable in offline test")
    monkeypatch.setattr(availability,"http_get",unavailable)
    monkeypatch.setattr(availability,"enrich_schedule",lambda data,now=None:data)


@pytest.fixture(autouse=True)
def offline_schedule_consensus(monkeypatch):
    import collectors.schedule_consensus as schedule
    monkeypatch.setattr(schedule,"fetch_schedule",lambda db,now=None:{"games":[],"error":"offline test"})
