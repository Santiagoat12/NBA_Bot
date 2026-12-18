"""Auditable pregame prop funnel, canonical offer units and M0 no-vig evidence.

Traceability contract:
raw provider payload -> reconciled event -> normalized prop -> canonical
provider offer (equivalent market representations deduplicated with refs to all
original rows) -> identity/timing/availability eligibility -> both sides + line +
bookmaker -> timestamps before emission/start -> M0 fair market probability
(Power devig) -> diagnostic input.

Denominators are explicit: raw provider rows, unique provider offers
(provider/event/player/market/period/line), valid Over/Under pairs, canonical
opportunities (across houses) and opportunities eligible after identity, timing
and availability. Fuzzy player-name matching is never used as identity evidence.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, Mapping, Optional, Tuple

from utils.availability_policy import assess_availability_coverage
from utils.player_aliases import canonical_player
from utils.player_identity import (
    CONTRADICTORY,
    UNKNOWN,
    VERIFIED,
    build_roster_index,
    verify_prop_identity,
)
from utils.teams import normalize_name

PREGAME_STATES = {"", "pre", "scheduled", "not_started", "pregame"}
LIVE_STATES = {"in", "live", "halftime"}
FINISHED_STATES = {"post", "final", "finished", "completed"}
_THRESHOLD_LABEL_RE = re.compile(r"^(\d+)\+$")
_NUMERIC_LABEL_RE = re.compile(r"^-?\d+(?:\.\d+)?$")


def _parse_ts(value: Any) -> Optional[datetime]:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _finite(value: Any) -> Optional[float]:
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def _valid_odds(value: Any) -> Optional[float]:
    number = _finite(value)
    return number if number is not None and number > 1.0 else None


def _capture_sort_key(index: int, prop: Mapping[str, Any]) -> Tuple[Any, ...]:
    captured = _parse_ts(prop.get("captured_at"))
    sf = str(prop.get("source_format") or "")
    priority = 0 if sf == "over_under" else (1 if sf == "threshold_yes_no" else 2)
    return (
        captured.timestamp() if captured else float("inf"),
        priority,
        index,
    )


def _prop_player_key(prop: Mapping[str, Any]) -> str:
    name = prop.get("canonical_player") or canonical_player(str(prop.get("player") or ""))
    return normalize_name(str(name or "")).strip()


def _normalize_prop_fields(prop: Mapping[str, Any]) -> Dict[str, Any]:
    player = str(prop.get("player") or "").strip()
    market = str(prop.get("market_code") or prop.get("market") or "").strip()
    line = _finite(prop.get("line"))
    over = _finite(prop.get("over_odds"))
    under = _finite(prop.get("under_odds"))
    bookmaker = str(prop.get("bookmaker") or prop.get("provider") or prop.get("book") or prop.get("source") or "").strip()
    captured_raw = prop.get("captured_at") or prop.get("odds_captured_at") or prop.get("timestamp")
    return {
        "match_key": str(prop.get("match_key") or "").strip(),
        "player": player,
        "player_key": _prop_player_key(prop),
        "market": market,
        "line": line,
        "over_odds": over,
        "under_odds": under,
        "bookmaker": bookmaker,
        "captured_at": captured_raw,
        "captured_dt": _parse_ts(captured_raw),
        "is_live": bool(prop.get("is_live")),
        "side": str(prop.get("side") or "").strip().lower(),
        "start_time": prop.get("start_time"),
    }


def _rules_signature(prop: Mapping[str, Any]) -> Optional[str]:
    explicit = prop.get("rules_key") or prop.get("resolution_key") or prop.get("rules_signature")
    if explicit:
        return str(explicit)
    period = str(prop.get("period") or "").strip().lower()
    market = str(prop.get("market") or prop.get("market_code") or "").strip()
    if period and market:
        return f"{market}|{period}"
    if prop.get("overtime_included") is True and market:
        return f"{market}|full_game_including_overtime"
    sf = str(prop.get("source_format") or "").strip()
    if market and sf in ("over_under", "threshold_yes_no"):
        return f"{market}|kambi_full_game_including_overtime"
    if market and not sf and not period and prop.get("overtime_included") is None:
        # Legacy/minimal provider rows without explicit rules metadata can only
        # be compared on a clearly marked unspecified-rules basis; any row with
        # explicit rules never merges with this fallback.
        return f"{market}|unspecified_provider_rules"
    return None


def _threshold_label_matches(prop: Mapping[str, Any]) -> bool:
    label = str(prop.get("line_label") or "").strip()
    line = _finite(prop.get("line"))
    match = _THRESHOLD_LABEL_RE.fullmatch(label)
    if not match or line is None:
        return False
    threshold = int(match.group(1))
    return abs((threshold - 0.5) - line) <= 1e-9


def _over_under_label_matches(prop: Mapping[str, Any]) -> bool:
    label = str(prop.get("line_label") or "").strip()
    line = _finite(prop.get("line"))
    if not label or line is None:
        return True
    if not _NUMERIC_LABEL_RE.fullmatch(label):
        return False
    return abs(float(label) - line) <= 1e-9


def _base_offer_key(prop: Mapping[str, Any]) -> Tuple[Any, ...]:
    norm = _normalize_prop_fields(prop)
    line = norm["line"]
    return (
        norm["match_key"],
        norm["bookmaker"],
        norm["player_key"],
        norm["market"],
        None if line is None else round(line, 6),
    )


def offers_equivalent(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    """Only declare two provider rows equivalent when key and resolution rules match.

    Kambi can expose the same full-game-overtime player stat both as an
    ``over_under`` betoffer and as a ``threshold_yes_no`` betoffer (``N+`` maps
    to line ``N-0.5``). They are equivalent only when provider, event, player,
    market, line, period/resolution signature, start time and live state agree,
    and the threshold label matches ``line+0.5``. Different rules are never
    collapsed.
    """
    if _base_offer_key(left) != _base_offer_key(right):
        return False
    rules_left, rules_right = _rules_signature(left), _rules_signature(right)
    if not rules_left or not rules_right or rules_left != rules_right:
        return False
    start_left, start_right = _parse_ts(left.get("start_time")), _parse_ts(right.get("start_time"))
    if start_left is not None and start_right is not None and start_left != start_right:
        return False
    if "is_live" in left and "is_live" in right and bool(left.get("is_live")) != bool(right.get("is_live")):
        return False
    sf_left = str(left.get("source_format") or "")
    sf_right = str(right.get("source_format") or "")
    if sf_left == "threshold_yes_no" and not _threshold_label_matches(left):
        return False
    if sf_right == "threshold_yes_no" and not _threshold_label_matches(right):
        return False
    if sf_left == "over_under" and not _over_under_label_matches(left):
        return False
    if sf_right == "over_under" and not _over_under_label_matches(right):
        return False
    allowed_formats = {"", "over_under", "threshold_yes_no"}
    if sf_left not in allowed_formats or sf_right not in allowed_formats:
        return False
    if sf_left == "threshold_yes_no" and sf_right == "over_under" and not (
        _threshold_label_matches(left) and _over_under_label_matches(right)
    ):
        return False
    if sf_right == "threshold_yes_no" and sf_left == "over_under" and not (
        _threshold_label_matches(right) and _over_under_label_matches(left)
    ):
        return False
    return True


def _row_ref(index: int, prop: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "row_index": int(index),
        "raw_provider_props_index": prop.get("raw_provider_props_index"),
        "source_format": prop.get("source_format"),
        "line_label": prop.get("line_label"),
        "over_odds": prop.get("over_odds"),
        "under_odds": prop.get("under_odds"),
        "captured_at": prop.get("captured_at"),
        "is_live": prop.get("is_live"),
        "start_time": prop.get("start_time"),
        "provider_betoffer_id": prop.get("provider_betoffer_id"),
        "provider_event_id": prop.get("provider_event_id"),
        "provider_market_id": prop.get("provider_market_id"),
        "provider_player_id": prop.get("provider_player_id"),
        "provider_team_participant_id": prop.get("provider_team_participant_id"),
        "provider_outcome_ids": prop.get("provider_outcome_ids"),
    }


def dedupe_prop_offers(props: Any) -> Dict[str, Any]:
    """Group equivalent provider representations into canonical offers.

    Every cluster keeps the indexes and key metadata of all original rows. The
    representative is a single original row (never a blend of odds from
    different rows): a valid two-sided row is preferred; conflicting two-sided
    rows are marked as an explicit conflict and not used as a pair.
    """
    rows = props if isinstance(props, (list, tuple)) else []
    clusters: list[Dict[str, Any]] = []
    invalid_rows = 0
    for index, prop in enumerate(rows):
        if not isinstance(prop, Mapping):
            invalid_rows += 1
            continue
        base = _base_offer_key(prop)
        target = None
        for cluster in clusters:
            if cluster["base_key"] == base and offers_equivalent(cluster["rows"][0][1], prop):
                target = cluster
                break
        if target is None:
            target = {"base_key": base, "rows": []}
            clusters.append(target)
        target["rows"].append((int(index), prop))

    offers: list[Dict[str, Any]] = []
    duplicate_groups: list[Dict[str, Any]] = []
    for cluster_index, cluster in enumerate(clusters):
        indexed_rows = cluster["rows"]
        two_sided = [
            (idx, prop) for idx, prop in indexed_rows
            if _valid_odds(prop.get("over_odds")) is not None and _valid_odds(prop.get("under_odds")) is not None
        ]
        conflict_reason = None
        if len({bool(prop.get("is_live")) for _, prop in indexed_rows}) > 1:
            conflict_reason = "duplicate_offer_state_conflict"
        starts = {_parse_ts(prop.get("start_time")) for _, prop in indexed_rows if _parse_ts(prop.get("start_time")) is not None}
        if len(starts) > 1:
            conflict_reason = conflict_reason or "duplicate_offer_time_conflict"
        if len(two_sided) > 1:
            odds_pairs = {
                (
                    round(_valid_odds(prop.get("over_odds")), 9),
                    round(_valid_odds(prop.get("under_odds")), 9),
                )
                for _, prop in two_sided
            }
            if len(odds_pairs) > 1:
                conflict_reason = conflict_reason or "duplicate_two_sided_conflict"
        chosen_pool = two_sided if two_sided else indexed_rows
        if len(two_sided) > 1 and conflict_reason != "duplicate_two_sided_conflict":
            # Identical duplicate two-sided representations: choose earliest capture deterministically.
            chosen_pool = sorted(two_sided, key=lambda item: _capture_sort_key(item[0], item[1]))
        elif conflict_reason:
            chosen_pool = sorted(indexed_rows, key=lambda item: _capture_sort_key(item[0], item[1]))
        else:
            chosen_pool = [min(chosen_pool, key=lambda item: _capture_sort_key(item[0], item[1]))]
        rep_index, rep_prop = chosen_pool[0]
        rep = copy.deepcopy(dict(rep_prop))
        source_indexes = sorted(idx for idx, _ in indexed_rows)
        rules_sig = _rules_signature(rep_prop)
        offer_digest = hashlib.sha1(
            json.dumps([list(cluster["base_key"]), rules_sig], sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()[:16]
        rep.update({
            "canonical_offer_id": f"offer-{offer_digest}",
            "cluster_index": cluster_index,
            "source_row_indexes": source_indexes,
            "source_rows": [_row_ref(idx, prop) for idx, prop in indexed_rows],
            "duplicate_group_size": len(indexed_rows),
            "duplicate_conflict": conflict_reason,
            "rules_signature": rules_sig,
        })
        offers.append(rep)
        if len(indexed_rows) > 1:
            duplicate_groups.append({
                "offer_id": rep["canonical_offer_id"],
                "base_key": list(cluster["base_key"]),
                "rules_signature": rules_sig,
                "duplicate_group_size": len(indexed_rows),
                "representative_row_index": rep_index,
                "source_row_indexes": source_indexes,
                "source_rows": [_row_ref(idx, prop) for idx, prop in indexed_rows],
                "conflict_reason": conflict_reason,
                "two_sided_rows": len(two_sided),
            })
    duplicate_groups.sort(key=lambda item: item["source_row_indexes"][0] if item["source_row_indexes"] else 0)
    fmt_pairs = Counter()
    for group in duplicate_groups:
        fmts = tuple(sorted(str(r.get("source_format") or "") for r in group["source_rows"]))
        fmt_pairs[fmts] += 1
    base_row_counts: Counter = Counter()
    for _, prop in ((i, p) for i, p in enumerate(rows) if isinstance(p, Mapping)):
        base_row_counts[_base_offer_key(prop)] += 1
    clusters_per_base: Counter = Counter(cluster["base_key"] for cluster in clusters)
    non_equivalent_split_keys = sum(
        1 for key, n in clusters_per_base.items() if n > 1
    )
    non_equivalent_rows = sum(
        base_row_counts[key] for key, n in clusters_per_base.items() if n > 1
    )
    by_bookmaker = Counter(str(o.get("bookmaker") or "") for o in offers)
    raw_by_bookmaker = Counter(
        str(p.get("bookmaker") or "") for _, p in ((i, p) for i, p in enumerate(rows) if isinstance(p, Mapping))
    )
    return {
        "offers": offers,
        "duplicates": {
            "raw_provider_rows": len(rows),
            "invalid_prop_rows": invalid_rows,
            "unique_provider_offers": len(offers),
            "duplicate_groups": len(duplicate_groups),
            "duplicate_equivalent_rows": sum(g["duplicate_group_size"] - 1 for g in duplicate_groups),
            "original_rows_represented": sum(g["duplicate_group_size"] for g in duplicate_groups),
            "conflict_groups": sum(1 for g in duplicate_groups if g.get("conflict_reason")),
            "non_equivalent_split_keys": non_equivalent_split_keys,
            "non_equivalent_rows_not_collapsed": non_equivalent_rows,
            "unique_provider_offers_by_bookmaker": dict(sorted(by_bookmaker.items())),
            "raw_provider_rows_by_bookmaker": dict(sorted(raw_by_bookmaker.items())),
            "format_pairs": {str(k): v for k, v in fmt_pairs.items()},
            "groups": duplicate_groups,
        },
    }


def _pregame_status(prop: Mapping[str, Any], event: Optional[Mapping[str, Any]], now: datetime) -> tuple[bool, Optional[str]]:
    if prop.get("is_live"):
        return False, "live"
    if not isinstance(event, Mapping):
        return False, "missing_event"
    if event.get("is_live"):
        return False, "live"
    if event.get("schedule_conflict"):
        return False, "schedule_conflict"
    verification = event.get("schedule_verification")
    if isinstance(verification, Mapping) and str(verification.get("status") or "") == "conflict":
        return False, "schedule_conflict"
    state = str(event.get("game_state") or "").strip().lower()
    if state in LIVE_STATES:
        return False, "live"
    if state in FINISHED_STATES:
        return False, "event_finished"
    if state not in PREGAME_STATES:
        return False, "event_state_not_pregame"
    start = _parse_ts(prop.get("start_time") or event.get("start_time"))
    if start is None:
        return False, "missing_start_time"
    if start <= now:
        return False, "event_started"
    return True, None


def _coverage_entry(numerator: int, denominator: int, label: str) -> Dict[str, Any]:
    pct = round((numerator / denominator) * 100.0, 2) if denominator else 0.0
    return {
        "numerator": int(numerator),
        "denominator": int(denominator),
        "pct": pct,
        "label": label,
    }


def _resolve_offer_identity(
    prop: Mapping[str, Any],
    event: Optional[Mapping[str, Any]],
    roster_index: Mapping[str, Any],
    roster_meta: Optional[Mapping[str, Any]],
    player_stats_provided: bool,
) -> Dict[str, Any]:
    if player_stats_provided:
        return verify_prop_identity(
            prop, event, roster_index,
            roster_meta=roster_meta,
            require_capture=True,
        )
    status = str(prop.get("identity_status") or "").strip().lower()
    if status in (VERIFIED, CONTRADICTORY, UNKNOWN):
        return {
            "status": status,
            "reason": prop.get("identity_reason") or (None if status == VERIFIED else "identity_not_verified"),
            "player_key": prop.get("player_identity_key") or _prop_player_key(prop),
            "player_team": prop.get("identity_player_team") or prop.get("player_team"),
            "player_id": prop.get("identity_player_id") or prop.get("player_id"),
            "evidence": prop.get("identity_evidence") or {},
        }
    return {
        "status": UNKNOWN,
        "reason": "roster_evidence_missing",
        "player_key": _prop_player_key(prop),
        "player_team": None,
        "player_id": None,
        "evidence": {},
    }


def audit_prop_pipeline(
    market_data: Any,
    injuries_data: Any = None,
    now: Any = None,
    *,
    raw_market_data: Any = None,
    player_stats: Any = None,
    roster_meta: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    current = _parse_ts(now) if now is not None else datetime.now(timezone.utc)
    current = current or datetime.now(timezone.utc)
    market = market_data if isinstance(market_data, Mapping) else {}
    events = market.get("events") if isinstance(market.get("events"), Mapping) else {}
    props = market.get("props") if isinstance(market.get("props"), list) else []
    raw_props = []
    if isinstance(raw_market_data, Mapping) and isinstance(raw_market_data.get("props"), list):
        raw_props = raw_market_data.get("props") or []
    raw_events = raw_market_data.get("events") if isinstance(raw_market_data, Mapping) and isinstance(raw_market_data.get("events"), Mapping) else {}

    coverage_raw_rows = assess_availability_coverage(market, injuries_data, current)
    dedupe = dedupe_prop_offers(props)
    offers = dedupe["offers"]
    duplicates = dedupe["duplicates"]
    offer_market = dict(market)
    offer_market["props"] = offers
    coverage = assess_availability_coverage(offer_market, injuries_data, current)
    assessments = coverage.get("event_assessments") or {}

    player_stats_provided = isinstance(player_stats, Mapping)
    roster_index = build_roster_index(player_stats) if player_stats_provided else {}
    if player_stats_provided and isinstance(roster_meta, Mapping):
        identity_context = dict(roster_meta)
    elif player_stats_provided:
        identity_context = {}
    else:
        identity_context = {}

    exclusions: Counter = Counter()
    events_with_props = Counter()
    for offer in offers:
        events_with_props[str(offer.get("match_key") or "")] += 1

    raw_row_count = len(raw_props) if raw_props else len(props)
    counts = {
        "props_received_raw": raw_row_count,
        "props_normalized": len(props),
        "raw_events": len(raw_events) if raw_events else len(events),
        "events_total": len(events),
        "events_with_props": sum(1 for k in events if events_with_props.get(k, 0) > 0),
        "unique_provider_offers": len(offers),
        "duplicate_equivalent_rows": int(duplicates.get("duplicate_equivalent_rows") or 0),
        "event_resolved": 0,
        "pregame_candidates": 0,
        "availability_eligible_pregame": 0,
        "identity_verified_offers": 0,
        "identity_contradictory_offers": 0,
        "identity_unknown_offers": 0,
        "valid_two_sided": 0,
        "m0_calculable": 0,
        "analysis_ready": 0,
        "live_excluded": 0,
    }
    m0_samples = []
    vig_values = []
    fair_errors = 0
    schema_counts = {
        "total_contracts": len(offers), "raw_total_contracts": raw_row_count,
        "valid_two_sided": 0, "one_sided": 0, "missing_odds": 0,
        "invalid_odds": 0, "missing_line": 0, "missing_bookmaker": 0,
        "timestamp_missing_or_invalid": 0, "timestamp_after_emission": 0,
        "timestamp_after_start": 0, "live_excluded": 0,
    }
    try:
        from models.hybrid_engine import remove_vig_two_way
    except Exception:  # pragma: no cover
        remove_vig_two_way = None

    identity_offer_status: Dict[int, str] = {}
    identity_reason_counts: Counter = Counter()
    identity_excluded_offers = 0
    canonical_offers: Dict[Tuple[Any, ...], Dict[str, Any]] = defaultdict(lambda: {"offers": 0, "houses": set(), "eligible_offers": 0, "valid_pairs": 0})
    offers_by_book: Counter = Counter()
    valid_pairs_by_book: Counter = Counter()

    for offer_index, offer in enumerate(offers):
        prop = _normalize_prop_fields(offer)
        match_key = prop["match_key"]
        book_key = prop["bookmaker"] or "<missing_bookmaker>"
        offers_by_book[book_key] += 1
        event = events.get(match_key)
        offer_identity = _resolve_offer_identity(
            offer, event, roster_index, identity_context if player_stats_provided else roster_meta,
            player_stats_provided,
        )
        status = str(offer_identity.get("status") or UNKNOWN)
        identity_offer_status[offer_index] = status
        if status == VERIFIED:
            counts["identity_verified_offers"] += 1
        elif status == CONTRADICTORY:
            counts["identity_contradictory_offers"] += 1
        else:
            counts["identity_unknown_offers"] += 1
        if offer_identity.get("reason"):
            identity_reason_counts[str(offer_identity["reason"])] += 1
        canonical_key = (
            match_key,
            offer_identity.get("player_key") or prop["player_key"],
            prop["market"],
            offer.get("rules_signature") or _rules_signature(offer) or "rules_unspecified",
            None if prop["line"] is None else round(prop["line"], 6),
        )
        canonical_entry = canonical_offers[canonical_key]
        canonical_entry["offers"] += 1
        if prop["bookmaker"]:
            canonical_entry["houses"].add(prop["bookmaker"])

        if offer.get("duplicate_conflict"):
            exclusions[str(offer["duplicate_conflict"])] += 1
            continue
        if not match_key or not isinstance(event, Mapping):
            exclusions["missing_event"] += 1
            continue
        counts["event_resolved"] += 1
        pregame_ok, pregame_reason = _pregame_status(prop, event, current)
        if not pregame_ok:
            exclusions[pregame_reason or "not_pregame"] += 1
            if pregame_reason == "live":
                counts["live_excluded"] += 1
                schema_counts["live_excluded"] += 1
            continue
        counts["pregame_candidates"] += 1
        assessment = assessments.get(match_key) or {}
        if not assessment.get("eligible"):
            reason = str(assessment.get("reason") or "availability_unknown").split(":", 1)[0]
            exclusions[reason] += 1
            continue
        counts["availability_eligible_pregame"] += 1
        if status != VERIFIED:
            identity_excluded_offers += 1
            exclusions[str(offer_identity.get("reason") or "identity_not_verified")] += 1
            continue
        canonical_entry["eligible_offers"] += 1

        over, under, line = prop["over_odds"], prop["under_odds"], prop["line"]
        if over is None and under is None:
            schema_counts["missing_odds"] += 1
            exclusions["missing_odds"] += 1
            continue
        if over is None or under is None:
            schema_counts["one_sided"] += 1
            exclusions["one_sided"] += 1
            continue
        if over <= 1.0 or under <= 1.0:
            schema_counts["invalid_odds"] += 1
            exclusions["invalid_odds"] += 1
            continue
        if line is None:
            schema_counts["missing_line"] += 1
            exclusions["missing_line"] += 1
            continue
        if not prop["bookmaker"]:
            schema_counts["missing_bookmaker"] += 1
            exclusions["missing_bookmaker"] += 1
            continue
        captured = prop["captured_dt"]
        if captured is None:
            schema_counts["timestamp_missing_or_invalid"] += 1
            exclusions["timestamp_missing_or_invalid"] += 1
            continue
        if captured > current:
            schema_counts["timestamp_after_emission"] += 1
            exclusions["timestamp_after_emission"] += 1
            continue
        start = _parse_ts(prop.get("start_time") or event.get("start_time"))
        if start is not None and captured > start:
            schema_counts["timestamp_after_start"] += 1
            exclusions["timestamp_after_start"] += 1
            continue
        schema_counts["valid_two_sided"] += 1
        counts["valid_two_sided"] += 1
        valid_pairs_by_book[book_key] += 1
        canonical_entry["valid_pairs"] += 1
        p_over = p_under = None
        if remove_vig_two_way is not None:
            try:
                p_over, p_under = remove_vig_two_way(over, under)
                if abs((p_over + p_under) - 1.0) > 1e-6 or not (0.0 <= p_over <= 1.0 and 0.0 <= p_under <= 1.0):
                    fair_errors += 1
            except Exception:
                p_over = p_under = None
                fair_errors += 1
        else:
            fair_errors += 1
        if p_over is not None and p_under is not None:
            vig_pct = (1.0 / over + 1.0 / under - 1.0) * 100.0
            vig_values.append(vig_pct)
            counts["m0_calculable"] += 1
            counts["analysis_ready"] += 1
            if len(m0_samples) < 10:
                m0_samples.append({
                    "match_key": match_key,
                    "player": prop["player"],
                    "player_key": offer_identity.get("player_key") or prop["player_key"],
                    "market": prop["market"],
                    "line": line,
                    "bookmaker": prop["bookmaker"],
                    "over_odds": over,
                    "under_odds": under,
                    "captured_at": prop["captured_at"],
                    "start_time": prop.get("start_time") or event.get("start_time"),
                    "p_over_novig": round(float(p_over), 6),
                    "p_under_novig": round(float(p_under), 6),
                    "overround_vig_pct": round(vig_pct, 3),
                    "availability_status": assessment.get("status"),
                    "identity_status": status,
                    "player_team": offer_identity.get("player_team"),
                    "player_id": offer_identity.get("player_id"),
                    "rules_signature": offer.get("rules_signature"),
                    "duplicate_group_size": offer.get("duplicate_group_size"),
                    "canonical_offer_id": offer.get("canonical_offer_id"),
                    "source_row_indexes": list(offer.get("source_row_indexes") or []),
                    "source_rows": list(offer.get("source_rows") or []),
                })

    unique_offers = len(offers)
    pregame = counts["pregame_candidates"]
    coverage_pct = round((counts["valid_two_sided"] / pregame) * 100.0, 2) if pregame else 0.0
    raw_rows_denom = raw_row_count
    raw_row_coverage_pct = round((counts["valid_two_sided"] / raw_rows_denom) * 100.0, 2) if raw_rows_denom else 0.0
    total_coverage_pct = round((counts["valid_two_sided"] / unique_offers) * 100.0, 2) if unique_offers else 0.0
    canonical_total = len(canonical_offers)
    canonical_eligible = sum(1 for v in canonical_offers.values() if v["eligible_offers"] > 0)
    canonical_with_pair = sum(1 for v in canonical_offers.values() if v["valid_pairs"] > 0)
    canonical_multi_house = sum(1 for v in canonical_offers.values() if len(v["houses"]) > 1)
    counts["canonical_opportunities_total"] = canonical_total
    counts["canonical_opportunities_eligible"] = canonical_eligible
    counts["canonical_opportunities_with_valid_pair"] = canonical_with_pair

    # Raw-row identity counts using annotations or verification per row.
    raw_rows_identity = Counter()
    identity_reason_rows = Counter()
    identity_source = props
    if raw_props and player_stats_provided and len(props) != len(raw_props):
        identity_source = raw_props
    for raw_prop in identity_source:
        if not isinstance(raw_prop, Mapping):
            raw_rows_identity[UNKNOWN] += 1
            identity_reason_rows["invalid_prop_row"] += 1
            continue
        event = events.get(str(raw_prop.get("match_key") or ""))
        if player_stats_provided:
            res = verify_prop_identity(
                raw_prop, event, roster_index,
                roster_meta=identity_context if player_stats_provided else roster_meta,
                require_capture=True,
            )
        else:
            annotated_status = str(raw_prop.get("identity_status") or "").strip().lower()
            if annotated_status in (VERIFIED, CONTRADICTORY, UNKNOWN):
                res = {"status": annotated_status, "reason": raw_prop.get("identity_reason")}
            else:
                res = {"status": UNKNOWN, "reason": "roster_evidence_missing"}
        raw_rows_identity[str(res.get("status") or UNKNOWN)] += 1
        if res.get("reason"):
            identity_reason_rows[str(res.get("reason"))] += 1

    raw_by_book = duplicates.get("raw_provider_rows_by_bookmaker") or {}
    coverage_by_book = {}
    for book in sorted(set(raw_by_book) | set(offers_by_book)):
        raw_n = int(raw_by_book.get(book, 0))
        offer_n = int(offers_by_book.get(book, 0))
        pair_n = int(valid_pairs_by_book.get(book, 0))
        coverage_by_book[book] = {
            "raw_provider_rows": raw_n,
            "unique_provider_offers": offer_n,
            "valid_two_sided_pairs": pair_n,
            "raw_row_valid_pair_historical": _coverage_entry(
                pair_n, raw_n,
                "pares Over/Under válidos / filas crudas del proveedor (referencia histórica; NO usar como cobertura principal)",
            ),
            "unique_offer_valid_pair": _coverage_entry(
                pair_n, offer_n,
                "pares Over/Under válidos / ofertas únicas del proveedor (cada casa es una oferta independiente)",
            ),
        }

    coverage_units = {
        "raw_row_valid_pair_historical": _coverage_entry(
            counts["valid_two_sided"], raw_rows_denom,
            "pares Over/Under válidos / filas crudas de props de proveedor (referencia histórica 14,9 % de Fase 12; NO usar como cobertura principal)",
        ),
        "unique_offer_valid_pair": _coverage_entry(
            counts["valid_two_sided"], unique_offers,
            "pares Over/Under válidos / ofertas únicas de proveedor (por proveedor/evento/jugador/mercado/reglas/línea; dedupe solo de representaciones equivalentes)",
        ),
        "unique_offer_identity_verified": _coverage_entry(
            sum(1 for s in identity_offer_status.values() if s == VERIFIED), unique_offers,
            "ofertas únicas con identidad jugador-equipo-partido verificada / ofertas únicas de proveedor",
        ),
        "unique_offer_availability_eligible": _coverage_entry(
            counts["availability_eligible_pregame"], unique_offers,
            "ofertas únicas prepartido availability-elegibles / ofertas únicas de proveedor",
        ),
        "canonical_opportunity_valid_pair": _coverage_entry(
            canonical_with_pair, canonical_total,
            "oportunidades canónicas (evento/jugador verificado/mercado/reglas/línea) con al menos un par Over/Under válido / oportunidades canónicas totales",
        ),
        "canonical_opportunity_eligible": _coverage_entry(
            canonical_eligible, canonical_total,
            "oportunidades canónicas con al menos una oferta elegible tras horario/availability/identidad / oportunidades canónicas totales",
        ),
        "by_bookmaker": coverage_by_book,
    }

    schedule_status = Counter(
        str((event.get("schedule_verification") or {}).get("status") or "missing")
        for event in events.values() if isinstance(event, Mapping)
    )
    return {
        "policy": coverage.get("policy"),
        "checked_at_utc": current.isoformat(),
        "identity_policy": "player_team_identity_exact_v1",
        "counts": counts,
        "exclusions": dict(sorted(exclusions.items())),
        "identity": {
            "policy": "player_team_identity_exact_v1",
            "roster_snapshot": {
                "snapshot_id": (roster_meta or {}).get("snapshot_id") if isinstance(roster_meta, Mapping) else None,
                "captured_at": (roster_meta or {}).get("captured_at") if isinstance(roster_meta, Mapping) else None,
                "entries": len(player_stats) if isinstance(player_stats, Mapping) else None,
            },
            "unique_offers": unique_offers,
            "unique_offers_verified": counts["identity_verified_offers"],
            "unique_offers_contradictory": counts["identity_contradictory_offers"],
            "unique_offers_unknown": counts["identity_unknown_offers"],
            "unique_offers_rejected": identity_excluded_offers,
            "raw_rows_verified": raw_rows_identity.get(VERIFIED, 0),
            "raw_rows_contradictory": raw_rows_identity.get(CONTRADICTORY, 0),
            "raw_rows_unknown": raw_rows_identity.get(UNKNOWN, 0),
            "offer_reasons": dict(sorted(identity_reason_counts.items())),
            "raw_row_reasons": dict(sorted(identity_reason_rows.items())),
            "fuzzy_matching_used": False,
        },
        "dedupe": duplicates,
        "units": {
            "definitions": {
                "raw_provider_rows": "Cada fila original de props devuelta por un proveedor antes de deduplicar.",
                "unique_provider_offers": "Oferta única por proveedor(casa)/evento/jugador/mercado/reglas/línea tras colapsar solo representaciones equivalentes (reglas de resolución, línea y push equivalentes), conservando refs a todas las filas originales. Casas distintas son ofertas independientes.",
                "valid_two_sided_pairs": "Oferta única de proveedor con Over y Under válidos en la misma fila/captura; nunca mezcla casas ni filas.",
                "canonical_opportunities": "Clave (evento, jugador verificado, mercado, reglas, línea) que agrupa ofertas de una o varias casas; se reporta aparte de las ofertas por casa.",
                "eligible_offers": "Ofertas únicas prepartido que superan identidad jugador-equipo-partido, horario y availability_both_teams_submitted_v1.",
                "eligible_canonical_opportunities": "Oportunidades canónicas con al menos una oferta elegible; las que además tienen par Over/Under válido se reportan como canonical_opportunities_with_valid_pair/M0.",
            },
            "raw_provider_rows": raw_rows_denom,
            "duplicate_equivalent_rows": int(duplicates.get("duplicate_equivalent_rows") or 0),
            "non_equivalent_rows_not_collapsed": int(duplicates.get("non_equivalent_rows_not_collapsed") or 0),
            "unique_provider_offers": unique_offers,
            "unique_provider_offers_by_bookmaker": dict(sorted(offers_by_book.items())),
            "valid_two_sided_pairs": counts["valid_two_sided"],
            "valid_two_sided_pairs_by_bookmaker": dict(sorted(valid_pairs_by_book.items())),
            "m0_calculable_pairs": counts["m0_calculable"],
            "canonical_opportunities": canonical_total,
            "canonical_opportunities_multi_house": canonical_multi_house,
            "canonical_opportunities_eligible": canonical_eligible,
            "canonical_opportunities_with_valid_pair": canonical_with_pair,
            "availability_eligible_offers": counts["availability_eligible_pregame"],
            "identity_verified_offers": counts["identity_verified_offers"],
            "coverage": coverage_units,
            "coverage_pct_primary": coverage_units["unique_offer_valid_pair"]["pct"],
            "coverage_pct_primary_label": coverage_units["unique_offer_valid_pair"]["label"],
            "legacy_raw_row_coverage_pct": raw_row_coverage_pct,
            "legacy_raw_row_coverage_label": coverage_units["raw_row_valid_pair_historical"]["label"],
        },
        "coverage": coverage_units,
        "m0": {
            "method": "power_devig (remove_vig_two_way)",
            "valid_two_sided": counts["valid_two_sided"],
            "no_vig_fair_prob_sum_errors": fair_errors,
            "avg_overround_vig_pct": round(sum(vig_values) / len(vig_values), 3) if vig_values else None,
            "min_vig_pct": round(min(vig_values), 3) if vig_values else None,
            "max_vig_pct": round(max(vig_values), 3) if vig_values else None,
            "coverage_pct_of_pregame": coverage_pct,
            "coverage_pct_of_total": total_coverage_pct,
            "coverage_pct_of_unique_offers": total_coverage_pct,
            "coverage_pct_of_raw_rows_legacy": raw_row_coverage_pct,
            "coverage_denominator": "unique_provider_offers_pregame",
            "coverage_pct_of_pregame_label": "pares Over/Under válidos / ofertas únicas de proveedor prepartido; el 14,9 % histórico de Fase 12 era 431/2.892 filas crudas (referencia histórica, no cobertura principal)",
            "coverage_pct_of_unique_offers_label": "pares Over/Under válidos / ofertas únicas de proveedor totales (431/2.604 = 16,55 % en Fase 12)",
            "sample_contracts": m0_samples,
        },
        "m0_evidence_counts": {
            **schema_counts,
            "coverage_pct": coverage_pct,
            "coverage_pct_unique_offers": total_coverage_pct,
            "coverage_pct_raw_rows_legacy": raw_row_coverage_pct,
            "raw_total_contracts": raw_row_count,
            "unique_provider_offers": len(offers),
            "duplicate_equivalent_rows": int(duplicates.get("duplicate_equivalent_rows") or 0),
            "total_contracts": len(offers),
        },
        "events": {
            "total": len(events),
            "schedule_verification_status": dict(schedule_status),
            "schedule_conflicts": sum(1 for e in events.values() if isinstance(e, Mapping) and e.get("schedule_conflict")),
            "availability_summary": {
                "status": coverage.get("status"),
                "policy": coverage.get("policy"),
                "reported_events": coverage.get("reported_events"),
                "report_events_eligible": coverage.get("report_events_eligible"),
                "report_events_excluded": coverage.get("report_events_excluded"),
                "report_excluded_event_keys": coverage.get("report_excluded_event_keys"),
                "eligible_teams": coverage.get("eligible_teams"),
                "excluded_teams": coverage.get("excluded_teams"),
            },
        },
        "availability_coverage": coverage,
        "availability_coverage_raw_rows": coverage_raw_rows,
        "raw_payload": {
            "raw_provided": bool(raw_props),
            "raw_props": len(raw_props) if raw_props else None,
            "raw_events": len(raw_events) if raw_events else None,
            "note": "Raw payload is stored separately before enrichment/reconciliation; this audit reads normalized market data plus optional raw counts.",
        },
    }
