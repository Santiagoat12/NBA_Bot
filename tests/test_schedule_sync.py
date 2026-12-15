from datetime import datetime,timedelta,timezone
import pytest
from api.server import _event_is_upcoming

def test_schedule_only_future_pregame():
 now=datetime.now(timezone.utc)
 assert _event_is_upcoming({"start_time":(now+timedelta(hours=1)).isoformat()},now)
 assert not _event_is_upcoming({"start_time":now.isoformat()},now)
 assert not _event_is_upcoming({"start_time":(now-timedelta(seconds=1)).isoformat()},now)
 assert not _event_is_upcoming({},now)

@pytest.mark.parametrize("status",["in","post","finished","final","completed","cancelled"])
def test_terminal_status_overrides_future_timestamp(status):
 now=datetime.now(timezone.utc)
 assert not _event_is_upcoming({"start_time":(now+timedelta(hours=1)).isoformat(),"game_state":status},now)
