import copy
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor
import pytest

import config
from collectors.results import normalize_boxscore
from collectors import colombia_scraper as scraper
from models.settlement import grade_contract
from models.trial_policy import apply_trial_policy
from models.validation import evaluate_predictions
from storage.db import Database
from utils.teams import make_match_key
from pathlib import Path
from collectors.results import normalize_espn_summary

START='2026-11-10T23:00:00+00:00'
KEY=make_match_key('BOS','LAL','2026-11-10')
NOW=datetime(2026,11,11,4,tzinfo=timezone.utc)


def box(status=3):
    def team(name,points,player):
        return dict(teamTricode=name,score=points,players=[dict(name=player,personId=points,played='1',
            statistics=dict(points=points,reboundsTotal=10,assists=5,threePointersMade=2)),
            dict(name='Bench '+name,personId=points+100,played='0',statistics={})])
    return dict(game=dict(gameId='0022600001',gameStatus=status,period=4,gameTimeUTC=START,
                         homeTeam=team('BOS',30,'Test Player'),awayTeam=team('LAL',10,'Other Player')))


def final_game(source='NBA'):
    game = normalize_boxscore(box(), KEY, '0022600001')
    game['source'] = source
    return game


def confirm_both(db, *, now=NOW, nba=None, espn=None):
    nba = nba or final_game('NBA')
    espn = espn or final_game('ESPN')
    assert not db.observe_result(KEY, nba, now)
    assert db.observe_result(KEY, espn, now + timedelta(seconds=1))
    return db


def db_final(tmp_path):
    db=Database(str(tmp_path/'test.sqlite'))
    confirm_both(db)
    return db


def contract(**changes):
    row=dict(match_key=KEY,market_code='player_points',player='Test Player',side='over',line=20.5)
    row.update(changes);return row


def add(db,**changes):
    row=contract(**changes)
    return db.add_bet('LAL @ BOS','BetPlay','Puntos',row.pop('selection','Test Player'),1.9,500,
                      execution_context={'auto_settle':True},**row)


@pytest.mark.parametrize('status',[1,2])
def test_never_grade_nonfinal(status):assert normalize_boxscore(box(status),KEY,'0022600001') is None


@pytest.mark.parametrize('change',['id','score','team','date','missing_stat'])
def test_reject_ambiguous_or_partial_box(change):
    data=box();g=data['game']
    if change=='id':g['gameId']='different'
    if change=='score':g['homeTeam']['score']=100
    if change=='team':g['homeTeam']['teamTricode']='MIA'
    if change=='date':g['gameTimeUTC']='2026-11-12T23:00:00Z'
    if change=='missing_stat':del g['homeTeam']['players'][0]['statistics']['assists']
    with pytest.raises((ValueError,KeyError)):normalize_boxscore(data,KEY,'0022600001')


@pytest.mark.parametrize('row,result',[(contract(),'WON'),(contract(side='under'),'LOST'),
    (contract(line=30),'VOID'),(contract(market_code='player_pra',line=44.5),'WON'),
    (contract(market_code='moneyline',selection='BOS'),'WON'),
    (contract(market_code='spread',selection='LAL',line=20),'VOID'),
    (contract(market_code='total',side='under',line=41),'WON')])
def test_supported_contracts(row,result):assert grade_contract(row,final_game())['result']==result


def test_dnp_and_unknown_not_losses():
    assert grade_contract(contract(player='Bench BOS'),final_game())['status']=='not_played'
    assert grade_contract(contract(player='Wrong Player'),final_game())['status']=='review'


def test_confirmation_requires_restart_safe_independent_providers_then_reviews_changes(tmp_path):
    db=Database(str(tmp_path/'repeat.sqlite'))
    nba_game=final_game('NBA')
    espn_game=final_game('ESPN')
    # A single provider (even stable across restart) never confirms by time.
    assert not db.observe_result(KEY,nba_game,NOW)
    db=Database(db.db_path)
    assert not db.observe_result(KEY,nba_game,NOW+timedelta(seconds=10))
    pending=db._connect().execute(
        "SELECT state,confirmed,reason FROM result_games WHERE match_key=?",(KEY,)
    ).fetchone()
    assert pending['state']=='pending' and pending['confirmed']==0
    assert 'ESPN' in pending['reason']
    assert db.observe_result(KEY,espn_game,NOW+timedelta(seconds=20))
    # A later contradiction flags review and keeps the old confirmed payload.
    before=db._connect().execute(
        "SELECT payload_json,digest FROM result_games WHERE match_key=?",(KEY,)
    ).fetchone()
    changed=copy.deepcopy(nba_game)
    changed['players']['test player']['stats']['player_assists']=6
    assert not db.observe_result(KEY,changed,NOW+timedelta(seconds=100))
    after=db._connect().execute(
        "SELECT state,confirmed,payload_json,digest,reason FROM result_games WHERE match_key=?",(KEY,)
    ).fetchone()
    assert after['state']=='review' and after['confirmed']==0
    assert after['payload_json']==before['payload_json'] and after['digest']==before['digest']
    assert db.official_game(KEY) is None
    history=db._connect().execute(
        "SELECT source,COUNT(*) n FROM result_evidence WHERE match_key=? GROUP BY source",(KEY,)
    ).fetchall()
    assert {row['source']:row['n'] for row in history}=={'NBA':3,'ESPN':1}


def test_auto_settlement_atomic_idempotent_and_audited(tmp_path):
    db=db_final(tmp_path);bid=add(db)
    with ThreadPoolExecutor(max_workers=2) as pool:list(pool.map(lambda _:db.apply_official_result(KEY),range(2)))
    assert db.list_bets()[0]['status']=='WON'
    assert db.get_bankroll()['current_cop']==30450
    db.apply_official_result(KEY)
    assert db.get_bankroll()['current_cop']==30450
    with db._transaction() as c:
        assert c.execute('SELECT COUNT(*) FROM settlement_audit WHERE bet_id=?',(bid,)).fetchone()[0]==1


def test_manual_result_wins_race_and_is_not_overwritten(tmp_path):
    db=db_final(tmp_path);bid=add(db)
    db.settle_bet(bid,'VOID');db.apply_official_result(KEY)
    assert db.get_bankroll()['current_cop']==30000
    assert db.list_bets()[0]['settlement_source']=='manual'


def test_dnp_pending_and_money_not_returned(tmp_path):
    db=db_final(tmp_path);add(db,player='Bench BOS')
    assert db.apply_official_result(KEY)['review']==1
    assert db.list_bets()[0]['status']=='PENDING'
    assert db.get_bankroll()['current_cop']==29500


def test_provider_revision_never_recredits(tmp_path):
    db=db_final(tmp_path);add(db);db.apply_official_result(KEY)
    changed=final_game();changed['players']['test player']['stats']['player_points']=0
    assert not db.observe_result(KEY,changed,NOW+timedelta(hours=1))
    assert db.official_game(KEY) is None
    assert db.get_bankroll()['current_cop']==30450


def test_pause_automatic_settlement(tmp_path):
    db=db_final(tmp_path);bid=add(db);db.set_bet_automation(bid,False)
    assert db.apply_official_result(KEY)['bets']==0
    assert db.list_bets()[0]['status']=='PENDING'


def test_trial_persists_freeze_and_expires(tmp_path,monkeypatch):
    db=Database(str(tmp_path/'trial.sqlite'));t=db.start_trial_once(NOW)
    assert Database(db.db_path).start_trial_once(NOW+timedelta(days=4))['ends_at']==t['ends_at']
    assert db.trial_status(NOW+timedelta(days=14))['state']=='closed'
    monkeypatch.setattr(config,'K_EDGE',3)
    assert db.trial_status(NOW)['state']=='changed'


def test_trial_one_bet_per_match_and_zero_after_end():
    picks=[dict(match_key=KEY,bettable=True,market_style='two_way',payout={'stake_cop':500}) for _ in range(2)]
    a=dict(tier_a=picks)
    apply_trial_policy(a,{'state':'active'})
    assert [p['bettable'] for p in picks]==[True,False]
    apply_trial_policy(a,{'state':'finished'})
    assert all(p['payout']['stake_cop']==0 for p in picks)


def test_missing_results_block_validation_and_pushes_count_in_roi():
    rows=[dict(outcome_key=str(i),match_key=f'G_2026-11-{i%14+1:02d}',issued_at='2026-10-01T00:00:00Z',
        start_time='2026-11-01T00:00:00Z',p_model=.7,p_market=.5,odds=1.9,
        result=('WON' if i%10<7 else 'LOST') if i<280 else None) for i in range(2800)]
    result=evaluate_predictions(rows,now=NOW)
    assert not result['passed'] and result['coverage_pct']==10
    pair=[dict(rows[0],result='WON'),dict(rows[1],result='VOID')]
    assert evaluate_predictions(pair,now=NOW)['flat_unit_roi_pct']==pytest.approx(45)


def test_kambi_timestamp_is_response_time(monkeypatch):
    before='2099-01-10T22:59:30+00:00';after='2099-01-10T23:00:30+00:00';clock={'now':before}
    event=dict(id=1,homeName='Boston Celtics',awayName='Los Angeles Lakers',start='2099-01-10T23:00:00Z',state='NOT_STARTED')
    offer=dict(criterion={'englishLabel':'Points scored by the player - including overtime'},
               outcomes=[dict(status='OPEN',participant='Test Player',line=24500,odds=1900,type='OT_OVER')])
    def request(url,**kwargs):
        if 'listView' in url:return SimpleNamespace(data={'events':[dict(event=event,betOffers=[])]})
        clock['now']=after;return SimpleNamespace(data={'betOffers':[offer]})
    monkeypatch.setattr(scraper,'http_get_json',request);monkeypatch.setattr(scraper,'_now_iso',lambda:clock['now'])
    monkeypatch.setattr(config,'KAMBI_DEBUG_SAMPLE',False)
    assert scraper.fetch_kambi_operator('BetPlay')['props'][0]['captured_at']==after


def test_real_espn_fixture_full_game_and_dnp():
    payload=json.loads((Path(__file__).parent/'fixtures/espn_final_401937107.json').read_text())
    game=normalize_espn_summary(payload,'CHA_vs_NYK_2026-12-10','401937107')
    assert game['source']=='ESPN' and game['final']
    assert game['players']['karl anthony towns']['stats']['player_points']==33
    assert len(game['players'])==25
    assert any(not p['played'] for p in game['players'].values())
    payload['header']['competitions'][0]['status']['type']['completed']=False
    assert normalize_espn_summary(payload,'CHA_vs_NYK_2026-12-10','401937107') is None


def test_espn_alone_stays_pending_and_both_providers_settle(tmp_path):
    db=Database(str(tmp_path/'espn.sqlite'))
    espn=final_game('ESPN')
    assert not db.observe_result(KEY,espn,NOW)
    assert not db.observe_result(KEY,espn,NOW+timedelta(minutes=3))
    pending=db._connect().execute(
        "SELECT state,confirmed,reason FROM result_games WHERE match_key=?",(KEY,)
    ).fetchone()
    assert pending['state']=='pending' and pending['confirmed']==0
    assert 'NBA' in pending['reason']
    add(db)
    assert db.apply_official_result(KEY)['bets']==0
    assert db.list_bets()[0]['status']=='PENDING'
    assert db.observe_result(KEY,final_game('NBA'),NOW+timedelta(minutes=4))
    db.apply_official_result(KEY)
    assert db.list_bets()[0]['settlement_source']=='NBA'
    assert db.get_bankroll()['current_cop']==30450
    evidence=db._connect().execute(
        "SELECT source,payload_sha256,observed_at FROM result_evidence WHERE match_key=? ORDER BY id",(KEY,)
    ).fetchall()
    assert {row['source'] for row in evidence}=={'NBA','ESPN'}
    assert all(row['observed_at'] and row['payload_sha256'] for row in evidence)
