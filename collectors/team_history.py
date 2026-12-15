"""Official NBA team game logs; no bookmaker credentials involved."""
from collections import defaultdict
from collectors.nba_stats import _current_nba_season, _season_rows
from utils.teams import team_to_abbr


def normalize_team_history(rows):
    grouped=defaultdict(list)
    for row in rows:
        if row.get("GAME_ID") and row.get("TEAM_ABBREVIATION"):
            grouped[str(row["GAME_ID"])].append(row)
    games=[]
    for game_id,pair in grouped.items():
        if len(pair)!=2:continue
        home=next((r for r in pair if " vs" in str(r.get("MATCHUP",""))),None)
        away=next((r for r in pair if " @ " in str(r.get("MATCHUP",""))),None)
        if not home or not away:continue
        try:
            hp,ap=float(home["PTS"]),float(away["PTS"])
            if hp<=0 or ap<=0 or hp==ap:continue
            games.append(dict(game_id=game_id,date=str(home["GAME_DATE"])[:10],
                home=team_to_abbr(home["TEAM_ABBREVIATION"]),away=team_to_abbr(away["TEAM_ABBREVIATION"]),
                home_points=hp,away_points=ap,margin=hp-ap,total=hp+ap))
        except (KeyError,TypeError,ValueError):continue
    return sorted(games,key=lambda g:(g["date"],g["game_id"]))


def fetch_team_history():
    from nba_api.stats.endpoints import leaguegamelog
    frame=_season_rows(leaguegamelog.LeagueGameLog,season=_current_nba_season(),
                      season_type_all_star="Regular Season",player_or_team_abbreviation="T",timeout=35)
    return normalize_team_history(frame.to_dict("records"))
