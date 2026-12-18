"""Fase 11: sonda acotada de props prepartido y verificacion M0 (solo lectura DB).

Reutiliza el camino de normalizacion existente (``fetch_all_colombia``,
``enrich_schedule``, ``reconcile_schedule``, ``annotate_market_availability``,
``audit_prop_pipeline`` y ``remove_vig_two_way``). No crea una segunda ruta de
normalizacion ni escribe snapshots, predicciones o trial_run.

Salida:
- payload crudo de proveedores guardado antes de transformar;
- resumen JSON sin secretos con estados por proveedor, calendario, disponibilidad,
  embudo, auditoria estricta de estado/duplicados y muestra M0 determinista.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple
from urllib.parse import quote
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config
from models.hybrid_engine import remove_vig_two_way
from utils.availability_policy import annotate_market_availability, report_state
from utils.model_identity import model_fingerprint
from utils.player_aliases import canonical_player
from utils.player_identity import annotate_market_identity, build_roster_index
from utils.prop_pipeline import audit_prop_pipeline, dedupe_prop_offers
from utils.teams import normalize_name

BOGOTA = ZoneInfo("America/Bogota")
NEW_YORK = ZoneInfo("America/New_York")
UTC = timezone.utc

LIVE_STATES = {"in", "live", "halftime"}
FINISHED_STATES = {"post", "final", "finished", "completed"}
PREGAME_STATES = {"pre", "scheduled", "not_started", "pregame"}
EXPLICIT_PREGAME_STATES = PREGAME_STATES
DEFAULT_SAMPLE_SIZE = 10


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
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _iso_utc(value: Any) -> Optional[str]:
    dt = _parse_ts(value)
    return dt.isoformat() if dt else None


def _local_iso(value: Any, zone: ZoneInfo) -> Optional[str]:
    dt = _parse_ts(value)
    return dt.astimezone(zone).isoformat() if dt else None


def _finite(value: Any) -> Optional[float]:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _valid_odds(value: Any) -> Optional[float]:
    num = _finite(value)
    return num if num is not None and num > 1.0 else None


def _is_true_flag(value: Any) -> bool:
    if value is True:
        return True
    if isinstance(value, (int, float)) and value == 1:
        return True
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes", "live", "started"}
    return False


def probe_state_class(prop: Mapping[str, Any], event: Optional[Mapping[str, Any]], now: datetime) -> str:
    """Clasificacion estricta de estado temporal para la sonda.

    Exige estado pregame explicito o, como minimo, bandera ``is_live`` False
    explicita junto con ``start_time`` futuro. La ausencia simultanea de estado
    e ``is_live`` queda como estado desconocido (nunca prepartido).
    """
    prop = prop if isinstance(prop, Mapping) else {}
    event = event if isinstance(event, Mapping) else {}
    state = str(event.get("game_state") or "").strip().lower()
    if _is_true_flag(prop.get("is_live")) or _is_true_flag(event.get("is_live")) or state in LIVE_STATES:
        return "live"
    if state in FINISHED_STATES:
        return "finished"
    start = _parse_ts(prop.get("start_time") or event.get("start_time"))
    if start is not None and start <= now:
        return "event_started"
    if state in EXPLICIT_PREGAME_STATES:
        return "pregame_explicit_state"
    prop_has = "is_live" in prop and prop.get("is_live") is not None
    event_has = "is_live" in event and event.get("is_live") is not None
    if (prop_has and not _is_true_flag(prop.get("is_live"))) or (
        event_has and not _is_true_flag(event.get("is_live")) and start is not None
    ):
        return "pregame_explicit_nonlive_flag"
    return "unknown_temporal_or_state"


def _opportunity_key(prop: Mapping[str, Any]) -> Tuple[str, str, str, str]:
    player = str(prop.get("canonical_player") or canonical_player(str(prop.get("player") or "")))
    player_key = normalize_name(player)
    line = _finite(prop.get("line"))
    return (
        str(prop.get("match_key") or ""),
        player_key,
        str(prop.get("market") or prop.get("market_code") or ""),
        "" if line is None else f"{line:.6f}",
    )


def _exact_row_signature(prop: Mapping[str, Any]) -> str:
    payload = {
        k: prop.get(k) for k in (
            "match_key", "bookmaker", "player", "canonical_player", "market", "line",
            "over_odds", "under_odds", "captured_at", "is_live", "start_time", "source_format",
            "line_label",
        )
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def duplicate_stats(props: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    rows = [p for p in props if isinstance(p, Mapping)]
    exact = Counter(_exact_row_signature(p) for p in rows)
    provider_keys = Counter(
        (
            str(p.get("match_key") or ""),
            str(p.get("bookmaker") or ""),
            normalize_name(str(p.get("canonical_player") or canonical_player(str(p.get("player") or "")))),
            str(p.get("market") or p.get("market_code") or ""),
            str(_finite(p.get("line"))),
        )
        for p in rows
    )
    opportunity_keys = Counter(_opportunity_key(p) for p in rows)
    exact_dupes = sum(v - 1 for v in exact.values() if v > 1)
    provider_dupes = sum(v - 1 for v in provider_keys.values() if v > 1)
    opp_dupes = sum(v - 1 for v in opportunity_keys.values() if v > 1)
    dedupe = dedupe_prop_offers(rows)
    dup = dedupe["duplicates"]
    return {
        "rows": len(rows),
        "unique_exact_rows": len(exact),
        "exact_duplicate_extra_rows": exact_dupes,
        "duplicate_provider_offer_extra_rows": provider_dupes,
        "duplicate_opportunity_extra_rows": opp_dupes,
        "unique_provider_offer_keys": len(provider_keys),
        "unique_opportunities": len(opportunity_keys),
        "raw_provider_rows": int(dup.get("raw_provider_rows") or len(rows)),
        "unique_provider_offers_equivalent_dedupe": int(dup.get("unique_provider_offers") or 0),
        "duplicate_groups_equivalent": int(dup.get("duplicate_groups") or 0),
        "duplicate_equivalent_extra_rows": int(dup.get("duplicate_equivalent_rows") or 0),
        "non_equivalent_rows_not_collapsed": int(dup.get("non_equivalent_rows_not_collapsed") or 0),
        "conflict_groups": int(dup.get("conflict_groups") or 0),
        "format_pairs": {
            str(k): v for k, v in (dup.get("format_pairs") or {}).items()
        },
        "unique_provider_offers_by_bookmaker": dup.get("unique_provider_offers_by_bookmaker") or {},
        "raw_provider_rows_by_bookmaker": dup.get("raw_provider_rows_by_bookmaker") or {},
    }


def _player_collision_check(props: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    by_key: Dict[str, set] = defaultdict(set)
    for p in props:
        if not isinstance(p, Mapping) or not p.get("player"):
            continue
        raw = str(p.get("player")).strip()
        canon = canonical_player(raw)
        key = normalize_name(canon)
        by_key[key].add((raw, canon))
    collisions = {
        key: sorted(values)
        for key, values in by_key.items()
        if len({canon for _, canon in values}) > 1
    }
    return {
        "distinct_normalized_player_keys": len(by_key),
        "collisions": collisions,
        "collision_count": len(collisions),
    }


def classified_message(exc: Exception) -> str:
    text = str(exc) or type(exc).__name__
    return text[:240]


def _provider_statuses(raw: Mapping[str, Any]) -> Dict[str, Any]:
    raw_props = raw.get("props") if isinstance(raw.get("props"), list) else []
    raw_markets = raw.get("markets") if isinstance(raw.get("markets"), list) else []
    errors = raw.get("errors") if isinstance(raw.get("errors"), dict) else {}
    stats = raw.get("scraper_stats") if isinstance(raw.get("scraper_stats"), dict) else {}
    book_counts = raw.get("book_counts") if isinstance(raw.get("book_counts"), dict) else {}
    prop_counts = Counter(str(p.get("bookmaker") or "") for p in raw_props if isinstance(p, Mapping))
    market_counts = Counter(str(m.get("bookmaker") or "") for m in raw_markets if isinstance(m, Mapping))
    captured_by_book: Dict[str, List[str]] = defaultdict(list)
    for p in raw_props:
        if isinstance(p, Mapping):
            ts = _iso_utc(p.get("captured_at"))
            if ts:
                captured_by_book[str(p.get("bookmaker") or "")].append(ts)
    endpoints = {
        "Rushbet": "Kambi listView + betoffer/event detail (player props)",
        "BetPlay": "Kambi listView + betoffer/event detail (player props)",
        "Stake": "Stake CO basketball/NBA listing HTML/JSON (no player props emitted by collector)",
        "Betano": "Betano CO agenda candidates (markets only; collector emits no player props)",
    }
    out: Dict[str, Any] = {}
    for name in ("Rushbet", "BetPlay", "Stake", "Betano"):
        error = errors.get(name)
        st = stats.get(name) if isinstance(stats.get(name), dict) else None
        pcount = int(prop_counts.get(name, 0))
        mcount = int(market_counts.get(name, 0))
        cap = sorted(captured_by_book.get(name, []))
        reasons = (st or {}).get("reasons") or {}
        detail_error = int(reasons.get("detail_error") or 0) if isinstance(reasons, Mapping) else 0
        if error:
            low = str(error).lower()
            if "403" in low or "forbidden" in low or "cloudflare" in low or "just a moment" in low:
                status = "failed_access_denied"
            elif "404" in low:
                status = "failed_not_found"
            elif "timeout" in low or "timed out" in low:
                status = "failed_timeout"
            else:
                status = "failed_provider"
        elif name == "Betano":
            status = "responded_no_player_props_collector" if (book_counts.get(name, 0) or mcount) else "responded_empty_without_props_or_events"
        elif name == "Stake":
            status = "responded_no_props_collected" if mcount else "responded_without_props"
        elif pcount <= 0:
            status = "responded_no_prop_markets_published" if st is not None else "responded_without_props"
            if detail_error:
                status = "responded_with_detail_errors_no_props"
        else:
            all_live = all(_is_true_flag(p.get("is_live")) for p in raw_props if isinstance(p, Mapping) and p.get("bookmaker") == name)
            status = "responded_props_live_only" if all_live else "responded_with_props"
        out[name] = {
            "status": status,
            "error": str(error) if error else None,
            "query_type_endpoint": endpoints[name],
            "book_counts_total_raw_quotes": book_counts.get(name),
            "props_rows": pcount,
            "markets_rows": mcount,
            "prop_betoffers": (st or {}).get("prop_betoffers"),
            "prop_outcomes": (st or {}).get("prop_outcomes"),
            "scraper_discard_reasons": dict(reasons) if isinstance(reasons, Mapping) else {},
            "detail_error_count": detail_error,
            "captured_at_min": cap[0] if cap else None,
            "captured_at_max": cap[-1] if cap else None,
            "has_scraper_stats": bool(st),
        }
    return out


def _scraper_discards(stats: Mapping[str, Any]) -> Dict[str, Any]:
    total: Counter = Counter()
    by_book: Dict[str, Dict[str, int]] = {}
    for book, body in stats.items():
        if not isinstance(body, Mapping):
            continue
        reasons = body.get("reasons") if isinstance(body.get("reasons"), Mapping) else {}
        by_book[str(book)] = {str(k): int(v) for k, v in reasons.items()}
        for key, value in reasons.items():
            total[str(key)] += int(value or 0)
    return {"total": dict(sorted(total.items(), key=lambda kv: (-kv[1], kv[0]))), "by_book": by_book}


def load_latest_player_stats_readonly(db_path: Optional[str] = None) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], Optional[str]]:
    """Read latest player_stats snapshot in SQLite mode=ro (no writes)."""
    configured = db_path or getattr(config, "DB_PATH", None) or "data/nba_quant_v3.sqlite"
    path = Path(configured)
    if not path.is_absolute():
        path = (Path.cwd() / path).resolve()
    if not path.is_file():
        return None, None, f"player_stats_db_missing:{configured}"
    try:
        uri = f"file:{quote(path.as_posix(), safe='/:')}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA query_only=ON")
            row = conn.execute(
                "SELECT id, created_at, payload_json FROM snapshots "
                "WHERE kind='player_stats' ORDER BY id DESC LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return None, None, f"player_stats_read_error:{type(exc).__name__}"
    if row is None:
        return None, None, "player_stats_snapshot_missing"
    try:
        data = json.loads(row["payload_json"])
    except (TypeError, ValueError):
        return None, None, "player_stats_payload_invalid"
    if not isinstance(data, dict) or not data:
        return None, None, "player_stats_payload_empty"
    meta = {
        "snapshot_id": int(row["id"]),
        "captured_at": row["created_at"],
        "source": "player_stats_snapshot",
        "db_path_readonly": str(path),
        "entries": len(data),
    }
    return data, meta, None


def _raw_row_categories(raw_props: List[Mapping[str, Any]], work_events: Mapping[str, Any], now: datetime) -> Dict[str, int]:
    counts = Counter()
    for prop in raw_props:
        if not isinstance(prop, Mapping):
            counts["invalid_prop_row"] += 1
            continue
        event = work_events.get(str(prop.get("match_key") or "")) if isinstance(work_events, Mapping) else None
        cls = probe_state_class(prop, event, now)
        counts[f"state::{cls}"] += 1
        if "is_live" not in prop or prop.get("is_live") is None:
            counts["missing_is_live_field"] += 1
        if cls == "pregame_explicit_state" or cls == "pregame_explicit_nonlive_flag":
            over = _valid_odds(prop.get("over_odds"))
            under = _valid_odds(prop.get("under_odds"))
            if over is not None and under is not None:
                counts["future_two_sided_raw"] += 1
            elif (over is None) != (under is None):
                counts["future_one_sided_raw"] += 1
            else:
                counts["future_missing_or_invalid_odds_raw"] += 1
        if prop.get("suspended") is True or str(prop.get("market_status") or prop.get("status") or "").lower() in {
            "suspended", "closed", "not_open", "not_open_for_betting"
        }:
            counts["explicit_suspended_or_closed_raw"] += 1
    return dict(sorted(counts.items()))


def _m0_detail(sample: Mapping[str, Any], raw_index: Optional[int], raw_file: str, raw_sha: str,
               prop: Mapping[str, Any], event: Mapping[str, Any], coverage: Mapping[str, Any]) -> Dict[str, Any]:
    over = float(sample["over_odds"])
    under = float(sample["under_odds"])
    p_over, p_under = remove_vig_two_way(over, under)
    implied_over, implied_under = 1.0 / over, 1.0 / under
    implied_sum = implied_over + implied_under
    overround = implied_sum - 1.0
    vig_pct = (1.0 / over + 1.0 / under - 1.0) * 100.0
    k_power = None
    if 0.0 < implied_over < 1.0 and p_over > 0.0:
        k_power = math.log(p_over) / math.log(implied_over)
    line = float(sample["line"])
    assessment = (coverage.get("event_assessments") or {}).get(str(sample["match_key"]), {})
    same_row_fields = all(
        prop.get(k) == sample.get(k) for k in ("match_key", "bookmaker", "player", "market", "line")
    ) and float(prop.get("over_odds")) == over and float(prop.get("under_odds")) == under
    return {
        "match_key": sample["match_key"],
        "player": sample["player"],
        "market": sample["market"],
        "line": line,
        "line_push_possible": bool(line.is_integer()),
        "bookmaker": sample["bookmaker"],
        "over_odds": over,
        "under_odds": under,
        "implied_over": round(implied_over, 9),
        "implied_under": round(implied_under, 9),
        "overround_decimal": round(overround, 9),
        "overround_pct": round(overround * 100.0, 6),
        "market_vig_pct": round(vig_pct, 6),
        "market_vig_pct_definition": "(1/over_odds + 1/under_odds - 1) * 100, percentage points of implied overround",
        "devig_method": "power",
        "devig_parameters": {
            "equation": "p_over_raw^k + p_under_raw^k = 1",
            "p_raw": "1/decimal_odds",
            "k_bounds": [1.0, 50.0] if overround > 0 else [0.05, 1.0],
            "k_estimated_from_fair_prob": round(k_power, 9) if k_power is not None else None,
        },
        "p_over_novig": round(p_over, 9),
        "p_under_novig": round(p_under, 9),
        "p_over_novig_pipeline": sample.get("p_over_novig"),
        "p_under_novig_pipeline": sample.get("p_under_novig"),
        "fair_prob_sum": round(p_over + p_under, 12),
        "fair_prob_sum_error": abs((p_over + p_under) - 1.0),
        "fair_prob_sum_within_1e6": abs((p_over + p_under) - 1.0) <= 1e-6,
        "pipeline_sample_matches": (
            round(p_over, 6) == round(float(sample.get("p_over_novig")), 6)
            and round(p_under, 6) == round(float(sample.get("p_under_novig")), 6)
            and round(vig_pct, 3) == round(float(sample.get("overround_vig_pct")), 3)
        ),
        "probability_definition": "conditional win probability given no push (two-way market odds devigged for over/under)",
        "push_treatment_note": (
            "Integer line can push; M0 fair probabilities are conditional on no push. "
            "M2 stores p_push separately and engine EV discounts (1 - p_push); binary validation "
            "scores WON/LOST and excludes VOID, so M2-vs-M0 comparison uses the same conditional definition."
        ),
        "captured_at": sample.get("captured_at"),
        "captured_at_utc": _iso_utc(sample.get("captured_at")),
        "captured_at_bogota": _local_iso(sample.get("captured_at"), BOGOTA),
        "start_time": sample.get("start_time"),
        "start_time_utc": _iso_utc(sample.get("start_time") or event.get("start_time")),
        "start_time_bogota": _local_iso(sample.get("start_time") or event.get("start_time"), BOGOTA),
        "start_time_new_york": _local_iso(sample.get("start_time") or event.get("start_time"), NEW_YORK),
        "match_date_et": (str(sample.get("match_key") or "").rsplit("_", 1)[-1]),
        "availability_status": assessment.get("status"),
        "availability_eligible": bool(assessment.get("eligible")),
        "availability_reason": assessment.get("reason"),
        "availability_teams": assessment.get("teams"),
        "raw_props_index": raw_index,
        "raw_payload_file": raw_file,
        "raw_payload_sha256": raw_sha,
        "same_provider_row_both_sides": bool(same_row_fields),
        "identity": {
            "status": sample.get("identity_status") or prop.get("identity_status"),
            "reason": prop.get("identity_reason"),
            "player_team": sample.get("player_team") or prop.get("identity_player_team"),
            "player_id": sample.get("player_id") or prop.get("identity_player_id"),
            "evidence": prop.get("identity_evidence") or {},
            "fuzzy_matching_used": False,
        },
        "canonical_offer": {
            "canonical_offer_id": sample.get("canonical_offer_id") or prop.get("canonical_offer_id"),
            "rules_signature": sample.get("rules_signature") or prop.get("rules_signature"),
            "duplicate_group_size": sample.get("duplicate_group_size") or prop.get("duplicate_group_size"),
            "source_row_indexes": list(sample.get("source_row_indexes") or prop.get("source_row_indexes") or []),
            "source_rows": list(sample.get("source_rows") or prop.get("source_rows") or []),
        },
        "refs": {
            "raw_payload": {"file": raw_file, "sha256": raw_sha, "props_index": raw_index},
            "raw_payload_source_rows": list(sample.get("source_rows") or prop.get("source_rows") or []),
            "reconciled_event": {
                "match_key": event.get("match_key", sample["match_key"]),
                "start_time": event.get("start_time"),
                "game_state": event.get("game_state"),
                "is_live": event.get("is_live"),
                "schedule_verification": event.get("schedule_verification"),
            },
            "normalized_prop": {
                "same_provider_row_both_sides": same_row_fields,
                "provider": prop.get("bookmaker"),
                "player": prop.get("player"),
                "canonical_player": prop.get("canonical_player"),
                "player_key": normalize_name(str(prop.get("canonical_player") or canonical_player(str(prop.get("player") or "")))),
                "market": prop.get("market"),
                "line": prop.get("line"),
                "captured_at": prop.get("captured_at"),
                "identity_status": prop.get("identity_status"),
                "identity_reason": prop.get("identity_reason"),
                "availability_eligible": prop.get("availability_eligible"),
            },
            "probe_snapshot_ref": "in_memory_read_only_no_db_snapshot_written",
        },
    }


def _sample_sort_key(prop: Mapping[str, Any]) -> Tuple[Any, ...]:
    line = _finite(prop.get("line"))
    return (
        _iso_utc(prop.get("start_time") or "") or "9999",
        str(prop.get("bookmaker") or ""),
        str(prop.get("canonical_player") or prop.get("player") or "").casefold(),
        str(prop.get("market") or prop.get("market_code") or ""),
        line if line is not None else float("inf"),
        str(prop.get("captured_at") or ""),
    )


def build_probe_summary(
    *,
    out_dir: Path,
    started_at: datetime,
    raw: Mapping[str, Any],
    calendar_raw: Any,
    calendar_payload: Mapping[str, Any],
    calendar_error: Optional[str],
    schedule_enrich_errors: List[str],
    official_availability: Mapping[str, Any],
    availability_fetch_error: Optional[str],
    work_events: Mapping[str, Any],
    annotated_colombia: Mapping[str, Any],
    pipeline: Mapping[str, Any],
    raw_file: str,
    raw_sha256: str,
    code_root: str,
    fingerprint: str,
    sample_size: int = DEFAULT_SAMPLE_SIZE,
    identity_summary: Optional[Mapping[str, Any]] = None,
    dedupe_summary: Optional[Mapping[str, Any]] = None,
    identity_meta: Optional[Mapping[str, Any]] = None,
    identity_error: Optional[str] = None,
) -> Dict[str, Any]:
    probe_now = started_at
    raw_props = raw.get("props") if isinstance(raw.get("props"), list) else []
    raw_props_list = [p for p in raw_props if isinstance(p, Mapping)]
    annotated_props = [p for p in (annotated_colombia.get("props") or []) if isinstance(p, Mapping)]
    coverage = pipeline.get("availability_coverage") or {}
    counts = pipeline.get("counts") or {}
    exclusions = pipeline.get("exclusions") or {}
    m0 = pipeline.get("m0") or {}

    duplicates = duplicate_stats(raw_props_list)
    collisions = _player_collision_check(raw_props_list)
    raw_categories = _raw_row_categories(raw_props_list, work_events, probe_now)
    raw_odds_shape = Counter()
    for prop in raw_props_list:
        over = _valid_odds(prop.get("over_odds"))
        under = _valid_odds(prop.get("under_odds"))
        if over is not None and under is not None:
            raw_odds_shape["two_sided_valid"] += 1
        elif (over is None) != (under is None):
            raw_odds_shape["one_sided"] += 1
        else:
            raw_odds_shape["missing_or_invalid_both"] += 1
    state_counts = Counter(str((ev or {}).get("game_state") or "<missing>") for ev in work_events.values() if isinstance(ev, Mapping))
    live_value_counts = Counter(
        "missing" if ("is_live" not in p or p.get("is_live") is None) else str(p.get("is_live"))
        for p in raw_props_list
    )
    contradictions = Counter()
    for prop in raw_props_list:
        event = work_events.get(str(prop.get("match_key") or "")) if isinstance(work_events, Mapping) else None
        state = str((event or {}).get("game_state") or "").strip().lower() if isinstance(event, Mapping) else ""
        prop_live = _is_true_flag(prop.get("is_live"))
        event_live = _is_true_flag((event or {}).get("is_live")) if isinstance(event, Mapping) else False
        if prop_live != event_live and event is not None and state not in {"", "unknown"}:
            contradictions["prop_live_flag_differs_from_event_live_flag"] += 1
        if prop_live and state in FINISHED_STATES:
            contradictions["prop_live_true_but_event_finished"] += 1
        if not prop_live and state in LIVE_STATES:
            contradictions["prop_live_false_but_event_live"] += 1

    # Sorted copy reuses the exact audit_prop_pipeline; sort only affects which
    # valid contracts appear in its first-N sample list, not counts or M0 values.
    # The caller passes pipeline computed on sorted props; keep explicit contract.
    samples = list(m0.get("sample_contracts") or [])[:sample_size]
    m0_details: List[Dict[str, Any]] = []
    for sample in samples:
        match_idx = None
        match_prop = None
        source_indexes = [int(i) for i in (sample.get("source_row_indexes") or []) if isinstance(i, int)]
        candidates = source_indexes + [
            i for i in range(len(annotated_props)) if i not in source_indexes
        ]
        for idx in candidates:
            if not (0 <= idx < len(annotated_props)):
                continue
            prop = annotated_props[idx]
            if prop.get("canonical_offer_id") == sample.get("canonical_offer_id"):
                match_idx, match_prop = idx, prop
                break
            if (
                prop.get("match_key") == sample.get("match_key")
                and prop.get("bookmaker") == sample.get("bookmaker")
                and prop.get("player") == sample.get("player")
                and prop.get("market") == sample.get("market")
                and _finite(prop.get("line")) == _finite(sample.get("line"))
                and _valid_odds(prop.get("over_odds")) == _valid_odds(sample.get("over_odds"))
                and _valid_odds(prop.get("under_odds")) == _valid_odds(sample.get("under_odds"))
                and prop.get("captured_at") == sample.get("captured_at")
            ):
                match_idx, match_prop = idx, prop
                break
        if match_prop is None and source_indexes:
            idx = next((i for i in source_indexes if 0 <= i < len(annotated_props)), None)
            if idx is not None:
                match_idx, match_prop = idx, annotated_props[idx]
        if match_prop is None:
            continue
        raw_idx = None
        explicit_raw_idx = match_prop.get("raw_provider_props_index")
        if isinstance(explicit_raw_idx, int) and 0 <= explicit_raw_idx < len(raw_props_list):
            raw_idx = explicit_raw_idx
        elif match_idx is not None and (not source_indexes or match_idx in source_indexes):
            raw_idx = int(match_idx) if 0 <= int(match_idx) < len(raw_props_list) else None
        elif source_indexes:
            raw_idx = source_indexes[0] if 0 <= source_indexes[0] < len(raw_props_list) else None
        if raw_idx is not None:
            raw_candidate = raw_props_list[raw_idx]
            if not (
                raw_candidate.get("match_key") == match_prop.get("match_key")
                and raw_candidate.get("bookmaker") == match_prop.get("bookmaker")
                and raw_candidate.get("player") == match_prop.get("player")
                and raw_candidate.get("market") == match_prop.get("market")
            ):
                raw_idx = None
        event = work_events.get(str(sample["match_key"]), {}) if isinstance(work_events, Mapping) else {}
        detail = _m0_detail(sample, raw_idx, raw_file, raw_sha256, match_prop, event, coverage)
        detail["raw_row_index_verified"] = raw_idx is not None
        detail["same_provider_row_both_sides"] = bool(detail["refs"]["normalized_prop"]["same_provider_row_both_sides"])
        detail["in_engine_input_filtered"] = bool(
            match_prop.get("availability_eligible") is not False
            and match_prop.get("identity_eligible") is True
            and not match_prop.get("duplicate_conflict")
        )
        m0_details.append(detail)

    sample_state_ok = True
    sample_identity_ok = bool(m0_details)
    for detail in m0_details:
        ev = detail["refs"]["reconciled_event"]
        prop = next((p for p in annotated_props if p.get("match_key") == detail["match_key"]
                     and p.get("bookmaker") == detail["bookmaker"] and p.get("player") == detail["player"]
                     and p.get("market") == detail["market"] and p.get("line") == detail["line"]
                     and p.get("captured_at") == detail["captured_at"]), {})
        if probe_state_class(prop, ev, probe_now) not in {"pregame_explicit_state", "pregame_explicit_nonlive_flag"}:
            sample_state_ok = False
        if (detail.get("identity") or {}).get("status") != "verified" or not prop.get("identity_eligible"):
            sample_identity_ok = False
    valid_two_sided = int(counts.get("valid_two_sided") or 0)
    m0_calculable = int(counts.get("m0_calculable") or 0)
    probe_confirms_m0 = bool(
        valid_two_sided > 0
        and m0_calculable == valid_two_sided
        and m0_details
        and len(m0_details) == min(valid_two_sided, sample_size)
        and all(d["fair_prob_sum_within_1e6"] and d["pipeline_sample_matches"] and d["same_provider_row_both_sides"] for d in m0_details)
        and sample_state_ok
        and sample_identity_ok
        and int(m0.get("no_vig_fair_prob_sum_errors") or 0) == 0
    )
    identity_block = dict(identity_summary or {})
    identity_block["roster_load_error"] = identity_error
    if identity_meta is not None:
        identity_block["roster_snapshot_loaded"] = dict(identity_meta)
    dedupe_block = {
        k: v for k, v in (dedupe_summary or {}).items() if k != "groups"
    }
    local_event_rows = []
    for mk in sorted((raw.get("events") or {}).keys()):
        event = work_events.get(mk, {}) if isinstance(work_events, Mapping) else {}
        start = event.get("start_time") or (raw.get("events") or {}).get(mk, {}).get("start_time")
        assessment = (coverage.get("event_assessments") or {}).get(mk, {})
        local_event_rows.append({
            "match_key": mk,
            "start_time": start,
            "start_time_utc": _iso_utc(start),
            "start_time_bogota": _local_iso(start, BOGOTA),
            "start_time_new_york": _local_iso(start, NEW_YORK),
            "start_time_local_colombia": _local_iso(start, BOGOTA),
            "timezone_note": "America/Bogota == UTC-5 == America/New_York EST in December",
            "game_state": event.get("game_state"),
            "is_live": event.get("is_live"),
            "schedule_source": event.get("schedule_source"),
            "schedule_verification": event.get("schedule_verification"),
            "availability_status": assessment.get("status"),
            "availability_eligible": assessment.get("eligible"),
            "availability_reason": assessment.get("reason"),
        })
    # Calendar future games summary (NBA ScheduleLeagueV2 normalized rows).
    future_games = []
    for game in calendar_payload.get("games") or []:
        start_dt = _parse_ts(game.get("start_time"))
        if start_dt is not None and start_dt > probe_now:
            future_games.append({
                "match_key": game.get("match_key"),
                "start_time_utc": start_dt.isoformat(),
                "start_time_bogota": start_dt.astimezone(BOGOTA).isoformat(),
                "start_time_new_york": start_dt.astimezone(NEW_YORK).isoformat(),
                "game_state": game.get("game_state"),
                "nba_game_id": game.get("nba_game_id"),
                "source": game.get("source"),
            })
    future_games.sort(key=lambda x: (x["start_time_utc"], x["match_key"]))
    report_state_info = report_state(
        official_availability.get("_injuries_data") if isinstance(official_availability, Mapping) else {},
        probe_now,
    )
    available_summary = {
        "status": report_state_info.get("status"),
        "fetch_status": "ok" if not availability_fetch_error else "error",
        "error": availability_fetch_error,
        "report_state": report_state_info,
        "official_report_at": official_availability.get("report_at"),
        "official_report_at_utc": _iso_utc(official_availability.get("report_at")),
        "official_report_at_bogota": _local_iso(official_availability.get("report_at"), BOGOTA),
        "source_url": official_availability.get("source_url"),
        "events_in_report": len((official_availability.get("by_event") or {})) if isinstance(official_availability.get("by_event"), Mapping) else 0,
        "coverage": {
            k: coverage.get(k) for k in (
                "policy", "status", "reason", "official_report_status", "official_report_at",
                "report_age_minutes", "fresh", "reported_events", "report_events_total",
                "report_events_eligible", "report_events_excluded", "report_excluded_event_keys",
                "team_cells", "excluded_teams", "market_events_total", "market_events_eligible",
                "market_events_excluded", "excluded_market_by_reason", "opportunities_total",
                "opportunities_eligible", "opportunities_excluded", "opportunity_exclusion_reasons",
                "coverage_note",
            )
        },
        "event_teams": {
            str(k): {"teams": dict((v or {}).get("teams") or {})}
            for k, v in ((official_availability.get("by_event") or {}).items() if isinstance(official_availability.get("by_event"), Mapping) else [])
            if isinstance(v, Mapping)
        },
    }
    events_public = []
    for mk, ev in sorted(work_events.items()):
        if not isinstance(ev, Mapping):
            continue
        # Keep only events with local provider provenance OR next 48h upcoming;
        # avoids a 1300-row calendar dump while retaining auditable future slate.
        start_dt = _parse_ts(ev.get("start_time"))
        is_local = mk in (raw.get("events") or {})
        if not is_local and not (start_dt is not None and probe_now < start_dt <= probe_now + timedelta(days=3)):
            continue
        events_public.append({
            "match_key": mk,
            "start_time": ev.get("start_time"),
            "start_time_bogota": _local_iso(ev.get("start_time"), BOGOTA),
            "game_state": ev.get("game_state"),
            "is_live": ev.get("is_live"),
            "schedule_source": ev.get("schedule_source"),
            "schedule_verification": ev.get("schedule_verification"),
            "local_provider_event": bool(is_local),
        })
    verdict = "PREGAME_M0_CANDIDATES_FOUND" if probe_confirms_m0 else (
        "NO_PREGAME_M0_CANDIDATES" if valid_two_sided == 0 else "PREGAME_ROWS_REQUIRE_REVIEW"
    )
    return {
        "phase": "fase11_pregame_m0_probe",
        "probe_version": "1.0",
        "verdict": verdict,
        "started_at_utc": started_at.isoformat(),
        "started_at_bogota": started_at.astimezone(BOGOTA).isoformat(),
        "finished_at_utc": datetime.now(UTC).isoformat(),
        "timezone_primary": "America/Bogota",
        "timezone_utc": "UTC",
        "timezone_note": "America/Bogota is UTC-5; America/New_York is UTC-5 (EST) in December 2026; match_key date is ET date.",
        "code_root": code_root,
        "model_fingerprint": fingerprint,
        "model_version": config.VERSION,
        "model_policy": config.MODEL_POLICY,
        "read_only_db": True,
        "db_written": False,
        "trial_activated": False,
        "odds_api_consulted": False,
        "providers_consulted": ["Rushbet (Kambi)", "BetPlay (Kambi)", "Stake CO", "Betano CO", "NBA ScheduleLeagueV2", "ESPN scoreboard schedule enrichment", "NBA official availability report", "Latest player_stats snapshot (read-only identity evidence)"],
        "providers_not_consulted": ["The Odds API (no credits consumed)", "ESPN injuries list (not required for availability cells in probe)", "NBA player stats/team stats live endpoints (not modified during probe; roster evidence read from latest snapshot only)"],
        "raw_payload": {
            "file": raw_file,
            "sha256": raw_sha256,
            "bytes": len(json.dumps(raw, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")),
            "raw_captured_at_top_level": raw.get("captured_at"),
            "raw_captured_at_top_level_utc": _iso_utc(raw.get("captured_at")),
            "raw_captured_at_top_level_bogota": _local_iso(raw.get("captured_at"), BOGOTA),
        },
        "providers": _provider_statuses(raw),
        "scraper_discards": _scraper_discards(raw.get("scraper_stats") or {}),
        "calendar": {
            "status": "ok" if not calendar_error else "error",
            "error": calendar_error,
            "source": calendar_payload.get("source"),
            "fetched_at": calendar_payload.get("fetched_at"),
            "fetched_at_utc": _iso_utc(calendar_payload.get("fetched_at")),
            "fetched_at_bogota": _local_iso(calendar_payload.get("fetched_at"), BOGOTA),
            "raw_sha256": hashlib.sha256(json.dumps(calendar_raw, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")).hexdigest() if calendar_raw is not None else None,
            "games_total": len(calendar_payload.get("games") or []),
            "future_games_total": len(future_games),
            "future_games_next_10": future_games[:10],
            "espn_schedule_enrich_errors": list(schedule_enrich_errors),
            "local_events": local_event_rows,
            "work_events_summary_total": len(work_events),
        },
        "availability_source": available_summary,
        "funnel": {
            "unit_notes": {
                "raw_provider_rows": "Cada fila original de props devuelta por un proveedor antes de deduplicar.",
                "unique_provider_offers": "Oferta unica por proveedor(casa)/evento/jugador/mercado/reglas/linea; over_under y threshold_yes_no solo se colapsan si reglas, linea y push son equivalentes; casas distintas son ofertas independientes.",
                "market_pairs": "Pares Over/Under evaluados dentro de la misma oferta unica del mismo proveedor/casa (nunca mezcla casas ni filas).",
                "canonical_opportunities": "Clave (evento, jugador verificado, mercado, reglas, linea) que agrupa ofertas de una o varias casas; se reporta aparte de las ofertas por casa.",
                "eligible_opportunities": "Oportunidad canonica con al menos una oferta que supera identidad jugador-equipo-partido, horario y availability_both_teams_submitted_v1.",
                "counts": "counts/exclusions de audit_prop_pipeline sobre ofertas unicas (los duplicados equivalentes no se cuentan como rechazos ni observaciones); las filas crudas se reportan como denominador historico etiquetado.",
            },
            "raw_provider_rows_total": len(raw_props_list),
            "raw_markets_rows_total": len(raw.get("markets") or []),
            "raw_prop_rows_duplicates": duplicates,
            "raw_prop_rows_missing_is_live_field": int(live_value_counts.get("missing", 0)),
            "raw_prop_rows_live_flag_values": dict(sorted(live_value_counts.items())),
            "raw_prop_rows_odds_shape": dict(sorted(raw_odds_shape.items())),
            "raw_prop_rows_categories": raw_categories,
            "player_identity_check": collisions,
            "identity": identity_block,
            "dedupe": dedupe_block,
            "units": pipeline.get("units") or {},
            "counts": counts,
            "exclusions": exclusions,
            "m0_summary": {k: v for k, v in m0.items() if k != "sample_contracts"},
            "m0_sample_contracts_count": len(samples),
            "availability_coverage_selected": available_summary["coverage"],
            "events_with_props_total": counts.get("events_with_props"),
        },
        "identity": identity_block,
        "dedupe": dedupe_block,
        "m0_units_and_coverage": pipeline.get("units") or {},
        "reconciled_events_upcoming_sample": events_public[:80],
        "reconciled_events_upcoming_total": len(events_public),
        "strict_audit": {
            "state_class_counts_raw_props": raw_categories,
            "work_events_game_state_counts": dict(sorted(state_counts.items())),
            "is_live_vs_event_state_contradictions": dict(sorted(contradictions.items())),
            "sample_state_evidence_ok": sample_state_ok,
            "sample_identity_verified_ok": sample_identity_ok,
            "pipeline_vs_probe_notes": {
                "probe_excludes_unknown_state": True,
                "probe_state_classes": sorted({"live", "finished", "event_started", "pregame_explicit_state", "pregame_explicit_nonlive_flag", "unknown_temporal_or_state"}),
                "pipeline_used": "audit_prop_pipeline (shared Phase 10/13 path with exact identity and equivalent-offer dedupe)",
            },
            "m0_confirmed_by_probe": probe_confirms_m0,
            "m0_requires_engine_refresh": bool(valid_two_sided > 0),
        },
        "sample_selection": {
            "rule": "sort valid/eligible normalized provider rows by (start_time, bookmaker, canonical/player, market, line, captured_at) before audit_prop_pipeline; take first N from pipeline sample_contracts",
            "sample_size": sample_size,
            "n_selected": len(m0_details),
            "selected_before_looking_at_probabilities": True,
            "probability_blind_rule": "ordering fields exclude over/under odds, EV, model probability and tier",
        },
        "m0_sample_verification": m0_details,
        "engine_and_persistence": {
            "performed": False,
            "reason": "Probe is read-only and does not write staging DB; manual diagnostic refresh is only performed when valid pregame candidates exist and sources are available.",
            "diagnostic_refresh_required": bool(valid_two_sided > 0),
            "persisted_predictions_by_probe": 0,
            "persisted_observations_by_probe": 0,
            "engine_m0_comparison": "not_run_no_valid_candidates" if valid_two_sided == 0 else "pending_manual_refresh",
        },
        "secrets_included": False,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Sonda acotada de props prepartido y verificacion M0 (sin escribir DB)")
    parser.add_argument("--out-dir", required=True, help="Directorio de evidencia (se crean archivos nuevos, nunca se sobrescriben)")
    parser.add_argument("--sample-size", type=int, default=DEFAULT_SAMPLE_SIZE, help="Tamano de muestra M0 determinista (default 10)")
    args = parser.parse_args(argv)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    probe_started = datetime.now(UTC)
    stamp = probe_started.strftime("%Y%m%dT%H%M%SZ")
    raw_path = out_dir / f"props_probe_raw_{stamp}.json"
    calendar_path = out_dir / f"calendar_raw_nba_{stamp}.json"
    summary_path = out_dir / f"probe_summary_{stamp}.json"
    for path in (raw_path, calendar_path, summary_path):
        if path.exists():
            raise FileExistsError(f"No se sobrescribe evidencia existente: {path}")

    # Disable optional debug sample writes; does not alter provider payload or model fingerprint.
    config.KAMBI_DEBUG_SAMPLE = False
    code_root = str(Path(__file__).resolve().parents[1])
    fingerprint = model_fingerprint()

    # 1) Consulta local unica a casas configuradas. Guardar crudo antes de transformar.
    import logging

    probe_logs: List[Dict[str, Any]] = []

    class _ProviderLogHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            if len(probe_logs) >= 80:
                return
            try:
                message = record.getMessage()
            except Exception:
                message = str(record.msg)
            probe_logs.append({
                "level": record.levelname,
                "logger": record.name,
                "message": str(message)[:300],
            })

    log_handler = _ProviderLogHandler()
    log_handler.setLevel(logging.WARNING)
    captured_loggers = [
        logging.getLogger("collectors.colombia_scraper"),
        logging.getLogger("utils.rate_limiter"),
    ]
    for lg in captured_loggers:
        lg.addHandler(log_handler)
    fetch_started = datetime.now(UTC)
    try:
        from collectors.colombia_scraper import fetch_all_colombia
        raw = fetch_all_colombia(include_props=True)
    finally:
        for lg in captured_loggers:
            lg.removeHandler(log_handler)
    fetch_finished = datetime.now(UTC)
    raw_text = json.dumps(raw, sort_keys=True, ensure_ascii=False, default=str)
    raw_sha = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
    raw_path.write_text(raw_text, encoding="utf-8")

    # 2) Calendario NBA oficial una vez + enriquecimiento de horario existente.
    calendar_error = None
    calendar_raw: Any = None
    calendar_payload: Dict[str, Any] = {"games": [], "source": "NBA ScheduleLeagueV2", "fetched_at": None}
    try:
        from nba_api.stats.endpoints.scheduleleaguev2 import ScheduleLeagueV2
        from collectors.schedule_consensus import SOURCE as NBA_SCHEDULE_SOURCE, normalize_schedule
        cal_started = datetime.now(UTC)
        calendar_raw = ScheduleLeagueV2(timeout=18).get_dict()
        cal_finished = datetime.now(UTC)
        normalized_games = normalize_schedule(calendar_raw)
        if not normalized_games:
            raise ValueError("NBA ScheduleLeagueV2 returned empty schedule")
        calendar_payload = {
            "games": normalized_games,
            "source": NBA_SCHEDULE_SOURCE,
            "fetched_at": cal_finished.isoformat(),
            "fetch_started_at": cal_started.isoformat(),
            "error": None,
        }
        calendar_path.write_text(json.dumps(calendar_raw, sort_keys=True, ensure_ascii=False, default=str), encoding="utf-8")
    except Exception as exc:
        calendar_error = f"{type(exc).__name__}: {classified_message(exc)}"
        calendar_payload["error"] = calendar_error
        calendar_path.write_text(json.dumps({"error": calendar_error}), encoding="utf-8")

    work = copy.deepcopy(raw)
    from collectors.availability import enrich_availability, enrich_schedule, fetch_official_availability
    from collectors.schedule_consensus import reconcile_schedule
    schedule_now = datetime.now(UTC)
    work = enrich_schedule(work, now=schedule_now)
    schedule_enrich_errors = list(work.get("schedule_errors") or [])
    work = reconcile_schedule(work, calendar_payload, now=schedule_now)
    work_events = work.get("events") or {}

    # 3) Reporte oficial de disponibilidad (R7) una sola vez, sin lesiones ESPN ni stats.
    official_availability: Dict[str, Any] = {}
    availability_fetch_error: Optional[str] = None
    try:
        official = fetch_official_availability()
        injuries_data = {
            "official_report_at": official.get("report_at"),
            "official_source_url": official.get("source_url"),
            "by_event": official.get("by_event") or {},
        }
        official_availability = {
            "report_at": official.get("report_at"),
            "source_url": official.get("source_url"),
            "by_event": official.get("by_event") or {},
            "_injuries_data": injuries_data,
        }
    except Exception as exc:
        availability_fetch_error = f"{type(exc).__name__}: {classified_message(exc)}"
        injuries_data = {"availability_error": availability_fetch_error}
        official_availability = {"_injuries_data": injuries_data, "error": availability_fetch_error}

    # 4) Mismo camino que refresh: disponibilidad + identidad exacta verificada
    # contra player_stats (lectura SQLite mode=ro), dedupe equivalente y auditoria.
    emission_at = datetime.now(UTC)
    player_stats_data, roster_meta, identity_load_error = load_latest_player_stats_readonly()
    annotated_colombia, _coverage = annotate_market_availability(work, injuries_data, emission_at)
    annotated_colombia, identity_summary = annotate_market_identity(
        annotated_colombia, player_stats_data or {}, roster_meta,
        now=emission_at, require_capture=True,
    )
    for raw_index, prop in enumerate(annotated_colombia.get("props") or []):
        if isinstance(prop, dict):
            prop["raw_provider_props_index"] = raw_index
    prop_dedupe = dedupe_prop_offers(annotated_colombia.get("props") or [])
    dedupe_summary = prop_dedupe.get("duplicates") or {}
    sorted_props = sorted(
        [p for p in (annotated_colombia.get("props") or []) if isinstance(p, Mapping)],
        key=_sample_sort_key,
    )
    audit_input = dict(annotated_colombia)
    audit_input["props"] = sorted_props
    annotated_for_summary = dict(annotated_colombia)
    annotated_for_summary["props"] = sorted_props
    pipeline = audit_prop_pipeline(
        audit_input, injuries_data, emission_at, raw_market_data=raw,
        player_stats=player_stats_data, roster_meta=roster_meta,
    )

    # Keep report state details; _injuries_data helper is stripped from summary.
    summary = build_probe_summary(
        out_dir=out_dir,
        started_at=probe_started,
        raw=raw,
        calendar_raw=calendar_raw,
        calendar_payload=calendar_payload,
        calendar_error=calendar_error,
        schedule_enrich_errors=schedule_enrich_errors,
        official_availability=official_availability,
        availability_fetch_error=availability_fetch_error,
        work_events=work_events,
        annotated_colombia=annotated_for_summary,
        pipeline=pipeline,
        raw_file=raw_path.name,
        raw_sha256=raw_sha,
        code_root=code_root,
        fingerprint=fingerprint,
        sample_size=args.sample_size,
        identity_summary=identity_summary,
        dedupe_summary=dedupe_summary,
        identity_meta=roster_meta,
        identity_error=identity_load_error,
    )
    summary["fetch_window"] = {
        "started_at_utc": fetch_started.isoformat(),
        "finished_at_utc": fetch_finished.isoformat(),
        "elapsed_seconds": round((fetch_finished - fetch_started).total_seconds(), 2),
        "calendar_started_at_utc": calendar_payload.get("fetch_started_at"),
        "calendar_finished_at_utc": calendar_payload.get("fetched_at"),
        "raw_file": raw_path.name,
        "raw_sha256": raw_sha,
        "calendar_raw_file": calendar_path.name if calendar_path.exists() else None,
        "calendar_error": calendar_error,
        "availability_error": availability_fetch_error,
        "provider_warning_error_log": probe_logs,
    }
    for provider_body in summary["providers"].values():
        provider_body["fetched_at_utc"] = fetch_finished.isoformat()
        provider_body["fetched_at_bogota"] = fetch_finished.astimezone(BOGOTA).isoformat()
        provider_body["raw_top_level_captured_at"] = raw.get("captured_at")
        provider_body["raw_top_level_captured_at_bogota"] = _local_iso(raw.get("captured_at"), BOGOTA)
    # Translate reference to injuries data in availability summary cleanly.
    final_report_state = report_state(official_availability.get("_injuries_data") or {}, emission_at)
    summary["availability_source"]["report_state"] = final_report_state
    summary["availability_source"]["status"] = final_report_state.get("status")
    summary["availability_source"].pop("event_teams", None)
    summary["availability_source"]["events_in_report"] = len(official_availability.get("by_event") or {}) if isinstance(official_availability.get("by_event"), Mapping) else 0
    summary["raw_payload"]["bytes"] = raw_path.stat().st_size
    summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    printable = {
        "verdict": summary["verdict"],
        "started_at_utc": summary["started_at_utc"],
        "started_at_bogota": summary["started_at_bogota"],
        "raw_payload": summary["raw_payload"],
        "providers": {name: {"status": body["status"], "props_rows": body["props_rows"], "error": body["error"]} for name, body in summary["providers"].items()},
        "funnel_counts": summary["funnel"]["counts"],
        "funnel_exclusions": summary["funnel"]["exclusions"],
        "identity_summary": summary["identity"],
        "dedupe": summary["dedupe"],
        "m0_summary": summary["funnel"]["m0_summary"],
        "availability_coverage": {k: summary["availability_source"]["coverage"].get(k) for k in ("status", "policy", "report_events_total", "report_events_eligible", "report_events_excluded", "team_cells", "excluded_teams")},
        "strict_audit": summary["strict_audit"],
        "m0_sample_count": summary["sample_selection"]["n_selected"],
        "raw_file": str(raw_path),
        "summary_file": str(summary_path),
    }
    print(json.dumps(printable, indent=2, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
