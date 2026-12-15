"""Execution constraints for the fixed trial; never change forecast probabilities."""


def apply_trial_policy(analysis,status):
    used_games=set()
    for bucket in ('tier_a','tier_b','tier_c'):
        for pick in analysis.get(bucket) or []:
            reason=None
            if status.get('state')!='active':reason='Prueba pausada o finalizada'
            elif pick.get('market_style')=='one_sided':reason='Falta cuota opuesta verificable'
            elif pick.get('bettable') and pick.get('match_key') in used_games:reason='Una recomendación monetaria por partido'
            pick['evidence_status']='experimental'
            if reason:
                pick.update(bettable=False,signal_status='PAPER_SIGNAL')
                pick.setdefault('payout',{}).update(stake_cop=0,return_cop=0,profit_cop=0)
                pick.setdefault('warnings',[]).append(reason)
            elif pick.get('bettable'):
                used_games.add(pick.get('match_key'))
    analysis['parlays']=[];analysis['paper_parlays']=[]
    analysis.setdefault('summary',{}).update(trial=status,parlays_count=0,paper_parlays_count=0,
        bettable_count=sum(bool(p.get('bettable')) for b in ('tier_a','tier_b','tier_c') for p in analysis.get(b,[])))
    return analysis
