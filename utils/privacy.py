"""Remove personal execution amounts from public market responses."""
import copy

def public_payload(value):
    if isinstance(value, dict):
        return {k: public_payload(v) for k, v in value.items()
                if not k.endswith("_cop") and k not in {
                    "risk_context", "bankroll", "player_exposure", "market_exposure",
                    "in_play", "total_profit", "roi_pct"}}
    if isinstance(value, list):
        return [public_payload(v) for v in value]
    return copy.deepcopy(value)
