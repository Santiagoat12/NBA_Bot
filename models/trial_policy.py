"""Execution constraints for the fixed trial; never change forecast probabilities."""


def _dedupe_warnings(pick):
    """Normalize legacy and structured pick warnings idempotently.

    Older snapshots persisted duplicated trial-policy warnings. Applying the
    policy repeatedly must not accumulate copies or alter classification,
    probabilities or stake beyond the first application.
    """
    raw = pick.get('warnings')
    if not isinstance(raw, list):
        raw = []
    seen = set()
    deduped = []
    for item in raw:
        if isinstance(item, dict):
            key = (str(item.get('code') or ''), str(item.get('scope') or 'pick'), str(item.get('message') or ''))
            if key in seen:
                continue
            seen.add(key)
            deduped.append(item)
        else:
            text = str(item)
            if not text or text in seen:
                continue
            seen.add(text)
            deduped.append(text)
    if deduped or raw:
        pick['warnings'] = deduped
    # Structured codes/scope kept separately for dedupe and audit; legacy
    # warning strings remain visible for existing UI/tests.
    details = pick.get('warning_details')
    if isinstance(details, list):
        seen_detail = set()
        clean_details = []
        for item in details:
            if not isinstance(item, dict):
                continue
            key = (str(item.get('code') or ''), str(item.get('scope') or 'pick'), str(item.get('message') or ''))
            if key in seen_detail:
                continue
            seen_detail.add(key)
            clean_details.append(item)
        pick['warning_details'] = clean_details


def _append_warning(pick, message, *, code, scope='pick'):
    _dedupe_warnings(pick)
    warnings = pick.setdefault('warnings', [])
    if message not in warnings:
        warnings.append(message)
    details = pick.setdefault('warning_details', [])
    key = (str(code), str(scope), str(message))
    if not any(
        isinstance(item, dict)
        and (str(item.get('code') or ''), str(item.get('scope') or 'pick'), str(item.get('message') or '')) == key
        for item in details
    ):
        details.append({'code': str(code), 'scope': str(scope), 'message': str(message)})


def apply_trial_policy(analysis, status):
    used_games = set()
    state = (status or {}).get('state')
    for bucket in ('tier_a', 'tier_b', 'tier_c'):
        for pick in analysis.get(bucket) or []:
            _dedupe_warnings(pick)
            reason = None
            code = None
            if state not in ('open', 'active'):
                reason = 'Prueba no iniciada, pausada o finalizada'
                code = 'trial_not_active'
            elif pick.get('market_style') == 'one_sided':
                reason = 'Falta cuota opuesta verificable'
                code = 'one_sided_market'
            elif pick.get('bettable') and pick.get('match_key') in used_games:
                reason = 'Una recomendación monetaria por partido'
                code = 'one_money_recommendation_per_game'
            pick['evidence_status'] = 'experimental'
            if reason:
                pick.update(bettable=False, signal_status='PAPER_SIGNAL')
                pick.setdefault('payout', {}).update(stake_cop=0, return_cop=0, profit_cop=0)
                _append_warning(pick, reason, code=code, scope=str(pick.get('match_key') or 'pick'))
            elif pick.get('bettable'):
                used_games.add(pick.get('match_key'))
    analysis['parlays'] = []
    analysis['paper_parlays'] = []
    analysis.setdefault('summary', {}).update(
        trial=status, parlays_count=0, paper_parlays_count=0,
        bettable_count=sum(
            bool(p.get('bettable'))
            for b in ('tier_a', 'tier_b', 'tier_c')
            for p in analysis.get(b, [])
        ),
    )
    return analysis
