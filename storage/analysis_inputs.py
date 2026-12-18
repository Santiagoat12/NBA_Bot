"""Pure preparation of the exact market input consumed by inference.

Shared by the refresh path and the deterministic offline replay tool so both
apply the identical availability/identity/conflict filtering and equivalent
offer deduplication to the immutable ``colombia_input`` snapshot.
"""
from __future__ import annotations

import copy
from typing import Any, Dict, List, Mapping, Tuple

from utils.prop_pipeline import dedupe_prop_offers


def prepare_analysis_market_input(
    colombia_snapshot: Mapping[str, Any],
) -> Tuple[Dict[str, Any], List[Dict[str, Any]], Dict[str, Any]]:
    """Return ``(analysis_market, input_rejections, dedupe_result)``.

    The input snapshot is never mutated. ``analysis_market["props"]`` contains
    the exact eligible unique offers passed to the engine; rejected unique
    offers keep their reason and source references separately for observation
    lineage.
    """
    source = colombia_snapshot if isinstance(colombia_snapshot, Mapping) else {}
    dedupe = dedupe_prop_offers(source.get("props") or [])
    analysis_props: List[Dict[str, Any]] = []
    input_rejections: List[Dict[str, Any]] = []
    for offer in dedupe["offers"]:
        rejection = None
        if offer.get("duplicate_conflict"):
            rejection = "duplicate_conflict:" + str(offer.get("duplicate_conflict"))
        elif offer.get("availability_eligible") is False:
            rejection = "availability:" + str(
                offer.get("availability_reason") or "availability_excluded"
            ).split(":", 1)[0]
        elif offer.get("identity_eligible") is not True:
            rejection = "identity_%s:%s" % (
                offer.get("identity_status") or "unknown",
                offer.get("identity_reason") or "identity_unverified",
            )
        if rejection:
            input_rejections.append({
                "match_key": offer.get("match_key"),
                "player": offer.get("player"),
                "canonical_player": offer.get("canonical_player"),
                "market_code": offer.get("market") or offer.get("market_code"),
                "market": offer.get("market") or offer.get("market_code"),
                "side": offer.get("side"),
                "line": offer.get("line"),
                "bookmaker": offer.get("bookmaker"),
                "odds": offer.get("over_odds") or offer.get("under_odds"),
                "reject_reason": rejection,
                "tier": None,
                "identity_status": offer.get("identity_status"),
                "identity_reason": offer.get("identity_reason"),
                "identity_evidence": offer.get("identity_evidence"),
                "availability_eligible": offer.get("availability_eligible"),
                "availability_reason": offer.get("availability_reason"),
                "canonical_offer_id": offer.get("canonical_offer_id"),
                "source_row_indexes": list(offer.get("source_row_indexes") or []),
                "source_rows": list(offer.get("source_rows") or []),
                "rules_signature": offer.get("rules_signature"),
            })
        else:
            analysis_props.append(offer)
    analysis_market = copy.deepcopy(dict(source))
    analysis_market["props"] = analysis_props
    return analysis_market, input_rejections, dedupe
