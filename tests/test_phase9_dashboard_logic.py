"""Fase 9: dashboard semantics, interpreted rules and metric explanations."""
from pathlib import Path

import config
from storage.db import Database

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "api" / "static"


def test_dashboard_static_contract_for_jornada_rules_and_explanations():
    index = (STATIC / "index.html").read_text(encoding="utf-8")
    logic = (STATIC / "slate_logic.js").read_text(encoding="utf-8")
    theme = (STATIC / "theme.css").read_text(encoding="utf-8")

    assert "/static/slate_logic.js" in index
    assert 'id="slate-rules-body"' in index
    assert 'id="slate-metrics-help"' in index
    assert 'id="picks-metrics-help"' in index
    assert 'id="parlays-body"' in index

    # Exact interpreted rules (Spanish decimal comma, −, ×, ≤) and explicit
    # separation between evaluable parlays and paper simulations.
    for text in (
        "Combinadas evaluables: 0",
        "Simulaciones en papel: 0",
        "Cuota máxima: 2,50",
        "Factor supuesto de correlación: ×0,85",
        "Ajuste supuesto del modelo: visitante −5,5 % · local −3,5 %",
        "ENABLE_PARLAYS = false",
        "state.parlays",
        "state.paperParlays",
        "No disponible",
        "EV*",
        "Wilson LB",
        "Brier",
        "ECE",
    ):
        assert text in index, text
    assert "state.parlays.length ? state.parlays : state.paperParlays" not in index
    assert "g.home_b2b !== 'none' ? 1 : 0" not in index
    assert "g.away_b2b !== 'none' ? 1 : 0" not in index
    assert "B2B visita (-5.5%) vs local (-3.5%)" not in index
    assert "Prob. aj. (×0.85)" not in index
    assert "const totalBet = state.picks.filter(p => p.signal_status === 'BETTABLE').length;" not in index

    # The pure module computes the same rules and uses correct Unicode signs.
    assert "Cuota máxima:" in logic
    assert "Factor supuesto de correlación:" in logic
    assert "Ajuste supuesto del modelo: visitante" in logic
    assert "no validado" in logic
    assert "countB2BAlerts" in logic
    assert "summarizeTierA" in logic
    assert "summarizeParlays" in logic
    assert "metricExplanation" in logic
    assert "No disponible" in logic
    assert "state.paperParlays" in logic

    # Visible/expandable explanations with accessible semantics, plus
    # responsive safety for the new cards.
    assert "Población:" in index and "Muestra:" in index
    assert "aria-labelledby" in index
    assert "metric-help" in theme and "rules-grid" in theme
    assert ".parlay-groups" in theme
    assert "overflow-wrap: anywhere" in theme
    assert "@media (max-width: 900px)" in theme
    assert "@media (max-width: 560px)" in theme


def test_picks_payload_exposes_parlay_config_and_model_assumptions(tmp_path, monkeypatch):
    from api import server

    db = Database(str(tmp_path / "payload-rules.sqlite"))
    fingerprint = server.current_model_fingerprint(db)
    db.save_snapshot(
        "picks",
        {
            "summary": {"version": config.VERSION, "model_fingerprint": fingerprint},
            "tier_a": [],
            "tier_b": [],
            "tier_c": [],
            "parlays": [],
            "paper_parlays": [],
        },
    )
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(config, "ENABLE_PARLAYS", False)
    payload = server._current_picks_payload()
    assert payload["parlays_enabled"] is False
    assert payload["parlay_rules"]["enabled"] is False
    assert payload["parlay_rules"]["max_odds"] == config.MAX_PARLAY_ODDS
    assert payload["parlay_rules"]["correlation_penalty"] == config.PARLAY_CORRELATION_PENALTY
    assert payload["parlay_rules"]["correlation_assumption"] == "fixed_unvalidated_heuristic"
    assert payload["model_assumptions"]["b2b_away_factor"] == 0.945
    assert payload["model_assumptions"]["b2b_home_factor"] == 0.965
    assert payload["model_assumptions"]["bootstrap_samples"] == config.BOOTSTRAP_SAMPLES
    assert payload["parlays"] == [] and payload["paper_parlays"] == []

    monkeypatch.setattr(config, "ENABLE_PARLAYS", True)
    payload_enabled = server._current_picks_payload()
    assert payload_enabled["parlays_enabled"] is True
    assert payload_enabled["parlay_rules"]["enabled"] is True
