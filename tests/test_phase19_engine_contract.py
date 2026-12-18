"""Fase 19 cierre B — Parte II: contrato del motor (sin cambiar probabilidades servidas)."""
from __future__ import annotations

import copy

import pytest

import config
from models import hybrid_engine
from models.funnel import Funnel
from models.trial_policy import apply_trial_policy

STATS = {
    "lebron james": {
        "player": "LeBron James",
        "canonical_player": "LeBron James",
        "player_id": 2544,
        "team": "LAL",
        "position": "SF",
        "gp": 15, "gp_l10": 10, "gp_l5": 5,
        "min_season": 35.0, "min_l10": 35.0, "min_l5": 35.0,
        "season": {"player_points": 26.0},
        "l10": {"player_points": 27.0},
        "l5": {"player_points": 28.0},
        "game_logs": {"player_points": [22, 24, 26, 28, 30, 21, 23, 25, 27, 29, 24, 26, 28, 30, 32]},
        "minutes_logs": [35] * 15,
    }
}
PLAYER_STD = {
    "lebron james": {
        "position": "SF",
        "stats": {"player_points": {"std": 5.0, "n": 15, "source": "empirical_shrunk"}},
    }
}
TWO_WAY_PROP = {
    "match_key": "LAL_vs_BOS_2026-12-02", "match_name": "Lakers @ Celtics",
    "home_abbr": "BOS", "away_abbr": "LAL", "bookmaker": "BetPlay",
    "player": "LeBron James", "market": "player_points", "line": 22.5,
    "over_odds": 1.85, "under_odds": 1.95, "is_live": False, "spread": 3.0,
    "start_time": "2099-01-01T00:00:00+00:00",
}
ONE_SIDED_PROP = {
    "match_key": "LAL_vs_BOS_2026-12-03", "match_name": "Lakers @ Celtics",
    "home_abbr": "BOS", "away_abbr": "LAL", "bookmaker": "BetPlay",
    "player": "LeBron James", "market": "player_points", "line": 20.5,
    "line_label": "21+", "over_odds": 1.63, "under_odds": None, "is_live": False,
    "spread": 2.0, "start_time": "2099-01-01T00:00:00+00:00",
}


def _evaluate(props, *, block_needs_review, allow_one_sided=True, monkeypatch=None):
    old_block = config.BLOCK_NEEDS_REVIEW_STAKE
    old_allow = config.ALLOW_ONE_SIDED_PROPS
    try:
        if monkeypatch is not None:
            monkeypatch.setattr(config, "BLOCK_NEEDS_REVIEW_STAKE", block_needs_review)
            monkeypatch.setattr(config, "ALLOW_ONE_SIDED_PROPS", allow_one_sided)
        else:
            config.BLOCK_NEEDS_REVIEW_STAKE = block_needs_review
            config.ALLOW_ONE_SIDED_PROPS = allow_one_sided
        funnel = Funnel()
        picks = hybrid_engine.evaluate_player_props(
            copy.deepcopy(props), copy.deepcopy(STATS),
            {"BOS": {"pace": 100, "def_rtg": 114}},
            {"by_team": {}, "by_player": {}},
            {"b2b_teams": [], "team_b2b_type": {}},
            1_000_000, player_std=copy.deepcopy(PLAYER_STD), diagnostics=funnel,
        )
        return picks, funnel
    finally:
        if monkeypatch is None:
            config.BLOCK_NEEDS_REVIEW_STAKE = old_block
            config.ALLOW_ONE_SIDED_PROPS = old_allow


GOLDEN_TWO_WAY = {
    "model_probability": 0.5760643129058544,
    "market_probability": 0.5142248202704882,
    "ev_pct": 6.57,
    "est_prob_pct": 57.6,
    "tier": "B",
    "projection": 26.38,
    "std": 5.0,
    "push_probability": 0.0,
    "stat_weight": 0.205,
}
GOLDEN_ONE_SIDED = {
    "model_probability": 0.6850378773626492,
    "market_probability": 0.6134969325153374,
    "ev_pct": 11.66,
    "est_prob_pct": 68.5,
    "tier": "C",
    "projection": 26.38,
    "std": 5.0,
    "push_probability": 0.0,
    "stat_weight": 0.205,
}


def test_golden_two_sided_probabilities_ev_tier_and_state_unchanged(monkeypatch):
    picks_block, _ = _evaluate([TWO_WAY_PROP], block_needs_review=True, allow_one_sided=False, monkeypatch=monkeypatch)
    picks_open, _ = _evaluate([TWO_WAY_PROP], block_needs_review=False, allow_one_sided=False, monkeypatch=monkeypatch)
    assert len(picks_block) == 1 and len(picks_open) == 1
    for pick in (picks_block[0], picks_open[0]):
        for key, expected in GOLDEN_TWO_WAY.items():
            assert pick[key] == pytest.approx(expected, abs=1e-12) if isinstance(expected, float) else pick[key] == expected
        assert pick["market_style"] == "two_way"
        assert pick["anchor_kind"] == "power_no_vig_two_way"
    assert picks_block[0]["needs_review"] is True
    assert picks_block[0]["bettable"] is False and picks_block[0]["signal_status"] == "REVIEW_BLOCKED"
    assert picks_block[0]["payout"]["stake_cop"] == 0
    assert picks_open[0]["needs_review"] is True
    assert picks_open[0]["bettable"] is True and picks_open[0]["signal_status"] == "BETTABLE"
    assert picks_open[0]["payout"]["stake_cop"] == 1900
    assert picks_open[0]["model_probability"] == picks_block[0]["model_probability"]


def test_golden_one_sided_probabilities_ev_tier_unchanged_and_anchor_observational(monkeypatch):
    picks_block, _ = _evaluate([ONE_SIDED_PROP], block_needs_review=True, monkeypatch=monkeypatch)
    picks_open, funnel = _evaluate([ONE_SIDED_PROP], block_needs_review=False, monkeypatch=monkeypatch)
    assert len(picks_block) == 1 and len(picks_open) == 1
    for pick in (picks_block[0], picks_open[0]):
        for key, expected in GOLDEN_ONE_SIDED.items():
            assert pick[key] == pytest.approx(expected, abs=1e-12) if isinstance(expected, float) else pick[key] == expected
        assert pick["market_style"] == "one_sided"
        assert pick["anchor_kind"] == "observational_implied_no_margin"
        assert pick["devig_method"] == "unpaired_implied_anchor"
        assert pick["one_sided_margin"] == 0.0
        assert pick["raw_market_implied_probability"] == pytest.approx(1.0 / 1.63, abs=1e-12)
        assert pick["raw_market_implied_prob_pct"] == pytest.approx((1.0 / 1.63) * 100.0, abs=0.01)
        assert pick["market_probability"] == pytest.approx(1.0 / 1.63, abs=1e-12)
    assert any(
        c.get("anchor_kind") == "observational_implied_no_margin"
        and c.get("raw_market_implied_probability") == pytest.approx(1.0 / 1.63, abs=1e-12)
        for c in funnel.candidates
    )
    # Unconditional engine block even with BLOCK_NEEDS_REVIEW_STAKE=false.
    for pick in (picks_block[0], picks_open[0]):
        assert pick["needs_review"] is True
        assert pick["bettable"] is False
        assert pick["signal_status"] == "REVIEW_BLOCKED"
        assert pick["signal_status"] != "BETTABLE"
        assert pick["payout"]["stake_cop"] == 0
    # Trial open through apply_trial_policy remains non-executable and keeps probabilities.
    analysis = {"tier_a": [], "tier_b": [], "tier_c": [copy.deepcopy(picks_open[0])], "summary": {}}
    apply_trial_policy(analysis, {"state": "open"})
    patched = analysis["tier_c"][0]
    assert patched["bettable"] is False
    assert patched["signal_status"] == "PAPER_SIGNAL"
    assert patched["payout"]["stake_cop"] == 0
    assert patched["model_probability"] == pytest.approx(picks_open[0]["model_probability"])
    assert patched["ev_pct"] == picks_open[0]["ev_pct"]
    assert patched["tier"] == picks_open[0]["tier"]
    # Intentional difference vs pre-fix behavior:
    assert picks_open[0]["bettable"] is False and picks_open[0]["payout"]["stake_cop"] == 0


def test_one_sided_margin_constant_is_inert(monkeypatch):
    base_pick, _ = _evaluate([ONE_SIDED_PROP], block_needs_review=True, monkeypatch=monkeypatch)
    monkeypatch.setattr(config, "ONE_SIDED_MARGIN", 0.77)
    changed_pick, _ = _evaluate([ONE_SIDED_PROP], block_needs_review=True, monkeypatch=monkeypatch)
    assert changed_pick[0]["market_probability"] == base_pick[0]["market_probability"]
    assert changed_pick[0]["model_probability"] == base_pick[0]["model_probability"]
    assert changed_pick[0]["ev_pct"] == base_pick[0]["ev_pct"]
    assert changed_pick[0]["market_vig_pct"] == 0.0


def test_payload_contract_v2_fields_present_in_pick_and_candidate_audit(monkeypatch):
    required = {
        "payload_contract_version", "anchor_kind", "raw_market_implied_probability",
        "raw_market_implied_prob_pct", "p_stat_over_full_precision",
        "p_stat_under_full_precision", "p_market_over_full_precision",
        "p_market_under_full_precision", "w_base_full_precision",
        "w_eff_full_precision", "push_probability_full_precision",
        "projection_full_precision", "std_full_precision", "n_books",
    }
    for prop, allow_one in ((TWO_WAY_PROP, False), (ONE_SIDED_PROP, True)):
        picks, funnel = _evaluate([prop], block_needs_review=True, allow_one_sided=allow_one, monkeypatch=monkeypatch)
        assert picks
        pick = picks[0]
        assert required <= set(pick)
        assert pick["payload_contract_version"] == "payload_contract_v2"
        assert pick["n_books"] == 1
        assert pick["push_probability_full_precision"] == pick["push_probability"]
        assert pick["std_full_precision"] == 5.0
        assert pick["projection_full_precision"] == pytest.approx(pick["projection"], abs=0.01)
        assert pick["w_eff_full_precision"] == pytest.approx(pick["stat_weight"], abs=0.0006)
        assert 0.15 <= pick["w_base_full_precision"] <= 0.25
        assert 0.0 < pick["p_stat_over_full_precision"] < 1.0
        assert 0.0 < pick["p_stat_under_full_precision"] < 1.0
        assert 0.0 < pick["p_market_over_full_precision"] < 1.0
        assert 0.0 <= pick["p_market_under_full_precision"] < 1.0
        assert any(required <= set(c) for c in funnel.candidates)
        for candidate in funnel.candidates:
            if candidate.get("match_key") == prop["match_key"]:
                assert required <= set(candidate)
                assert candidate["payload_contract_version"] == "payload_contract_v2"
                assert candidate["projection_full_precision"] == pytest.approx(pick["projection_full_precision"])
                assert candidate["std_full_precision"] == pytest.approx(5.0)
