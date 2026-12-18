"""Automated, conservative per-market model selection for NBA Quant Bot 4.3.

This module is deliberately OUTSIDE the fingerprinted model packages
(``models/``, ``collectors/``, ``utils/``) so evaluating candidates never
changes the served model identity. It reads an existing SQLite database in
strict read-only mode (``mode=ro`` + ``PRAGMA query_only=ON``) and writes only
local JSON artifacts next to the database (ignored by Git).

Core principles
---------------
* Only verified populations are considered for decisions: ``prospective`` and
  ``diagnostic`` rows matching the current served model fingerprint. Legacy
  rows are reported and excluded (single-source ESPN history, no durable
  lineage, older model versions).
* Candidate probabilities are reconstructed ONLY from frozen issue payloads
  and registered distribution formulas. No current odds, later snapshots or
  future information are used.
* v3 (cierre B) evaluates ONLY development (train + validation) in
  EXPLORATORY mode. The holdout performance is closed in this block: no
  Brier/LogLoss/ECE/calibration/projection metric is computed or shown for the
  holdout. Confirmatory results are disabled until a sufficiency simulation
  exists; the fixed finite window protocol is prepared and BLOCKED.
* Selection uses one shared chronological match-day partition across all
  populations/markets. A future confirmatory window would have immutable start
  and end dates, a single consultation recorded in a ledger independent of
  candidate/predictor, and inherits any consumption recovered (or declared
  indeterminate) from v1/v2 ledgers/artifacts. New policy/candidate keys never
  erase a consumed window.
* The output is a decision, not an automatic promotion. No weights, served
  model, trial, bets or DB state are changed by this module. Runtime-root is
  supported so old emissions can be evaluated with the identity/config that
  produced them.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import random
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import quote

import numpy as np
from scipy import optimize

def _bootstrap_runtime_root() -> Optional[Path]:
    """Resolve an explicit runtime-root before importing config/models/utils.

    The wrapper preloads runtime-root modules, but the evaluator CLI must work
    on its own too. The root is verified (exists + config.py/models/utils) and
    placed first on sys.path so the predictive identity/config comes from the
    runtime that produced the emissions being evaluated.
    """
    raw = os.environ.get("NBA_RUNTIME_ROOT")
    for idx, arg in enumerate(list(sys.argv[1:])):
        if arg == "--runtime-root" and idx + 2 <= len(sys.argv[1:]):
            raw = sys.argv[idx + 2]
        elif arg.startswith("--runtime-root="):
            raw = arg.split("=", 1)[1]
    if not raw:
        return None
    root = Path(raw).expanduser().resolve()
    if not root.is_dir() or not (root / "config.py").is_file() or not (root / "models").is_dir() or not (root / "utils").is_dir():
        raise SystemExit(f"--runtime-root inválido o incompleto: {root}")
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    os.environ.setdefault("NBA_RUNTIME_ROOT", str(root))
    return root


_RUNTIME_ROOT = _bootstrap_runtime_root()
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    if _RUNTIME_ROOT is None:
        sys.path.insert(0, str(_ROOT))
    else:
        sys.path.append(str(_ROOT))

import config  # noqa: E402
from models.distributions import (  # noqa: E402
    gamma_poisson_over_under,
    negative_binomial_over_under,
    over_under_probability,
    poisson_over_under,
    truncated_normal_over_under,
)
from models.hybrid_engine import blend_log_odds  # noqa: E402
from models.validation import (  # noqa: E402
    HOLDOUT_SPLIT,
    SELECTION_SPLITS,
    require_selection_split,
)
from storage.invalidation import invalidated_ids  # noqa: E402
from storage.lineage_provenance import (  # noqa: E402
    build_classification_context,
    classify_prediction_row,
)
from utils.model_identity import (  # noqa: E402
    effective_config_sha256,
    model_fingerprint,
)

POLICY_VERSION = "market_selection_policy_v3"
LEGACY_POLICY_VERSION = "market_selection_policy_v1"
PREVIOUS_POLICY_VERSION = "market_selection_policy_v2"
LEGACY_POLICY_DEFINITION_SHA256 = "c39e706fdfb195f465faba19bc3a59b1947089134f3f3925c07c42c978e23dc7"
PREVIOUS_POLICY_DEFINITION_SHA256 = "8dbde803331f062b1e79ce8d9fe982177d78049993a26db8325da7c910cc0d29"
ARTIFACT_SCHEMA_VERSION = "market_selection_artifact_v3"
LEDGER_SCHEMA_VERSION = "market_selection_holdout_ledger_v3"
HOLDOUT_LEDGER_FILENAME = "holdout_ledger_v3.json"
PREVIOUS_HOLDOUT_LEDGER_FILENAME = "holdout_ledger_v2.json"
PROMOTION_REGISTRY_FILENAME = "promotion_proposals_v3.json"
PREVIOUS_PROMOTION_REGISTRY_FILENAME = "promotion_proposals_v2.json"
LEGACY_HOLDOUT_LEDGER_FILENAME = "holdout_ledger.json"
COMPARISON_LABEL = "exploratorio"
HOLDOUT_PERFORMANCE_ENABLED = False
CONFIRMATORY_EVALUATION_ENABLED = False
CONFIRMATORY_SUFFICIENCY_SIMULATION_AVAILABLE = False
MAX_CONFIRMATORY_WINDOWS = 2

MARKETS: Tuple[str, ...] = (
    "player_points",
    "player_rebounds",
    "player_assists",
    "player_threes",
    "player_pra",
    "player_pr",
    "player_pa",
    "player_ra",
)
MARKET_LABELS_ES = {
    "player_points": "Puntos",
    "player_rebounds": "Rebotes",
    "player_assists": "Asistencias",
    "player_threes": "Triples",
    "player_pra": "PRA",
    "player_pr": "Puntos + Rebotes",
    "player_pa": "Puntos + Asistencias",
    "player_ra": "Rebotes + Asistencias",
}

DIST_CANDIDATES: Tuple[str, ...] = (
    "poisson",
    "negative_binomial",
    "normal",
    "gamma_poisson",
)
DIST_TO_SERVED_FAMILY = {
    "poisson": "poisson",
    "negative_binomial": "negative_binomial",
    "normal": "truncated_normal",
    "gamma_poisson": "gamma_poisson",
}
DIST_LABELS = {
    "poisson": "Poisson",
    "negative_binomial": "Binomial negativa",
    "normal": "Normal truncada",
    "gamma_poisson": "Gamma-Poisson bayesiana",
}
CANDIDATE_LABELS = {
    "served": "Modelo vigente (probabilidad final emitida)",
    "m0": "Mercado sin margen M0 (referencia)",
    "current_stat": "Componente estadístico del vigente (sin mezcla de mercado)",
    "poisson": "Poisson + mezcla de mercado",
    "negative_binomial": "Binomial negativa + mezcla de mercado",
    "normal": "Normal truncada + mezcla de mercado",
    "gamma_poisson": "Gamma-Poisson + mezcla de mercado",
    "platt": "Calibración Platt sobre la probabilidad final emitida",
}

REQUIRED_LINEAGE_ROLES = (
    "colombia_raw_provider",
    "colombia_market_input",
    "player_stats",
    "team_metrics",
    "player_std",
    "injuries",
    "b2b",
    "analysis_context",
)
FINAL_RESULTS = ("WON", "LOST", "VOID", "EXCLUDED")
RESULTS_SOURCES = ("NBA", "ESPN")
DEFAULT_BOOTSTRAP_SAMPLES = 1000
DEFAULT_SEED = 430
DEFAULT_N_BINS = 10
SPLIT_RATIOS = {"train": 0.60, "val": 0.20, "holdout": 0.20}
HOLDOUT_FAMILY_ALPHA = 0.05
HOLDOUT_MARKET_COUNT = len(MARKETS)
VALIDATION_CONFIDENCE = 0.95
CALIBRATION_MIN_FIT_ROWS = 20
PLATT_L2 = 0.05
BOOTSTRAP_HOLDOUT_CONFIDENCE = 1.0 - (HOLDOUT_FAMILY_ALPHA / HOLDOUT_MARKET_COUNT)
ALPHA_PER_MARKET_WINDOW = HOLDOUT_FAMILY_ALPHA / (HOLDOUT_MARKET_COUNT * MAX_CONFIRMATORY_WINDOWS)
CONFIRMATORY_BOOTSTRAP_CONFIDENCE = 1.0 - ALPHA_PER_MARKET_WINDOW

STATUS_LABELS = {
    "conservar_modelo_vigente": "Conservar modelo vigente (comparación exploratoria de desarrollo)",
    "candidato_superior_validacion_exploratorio": "Candidato superior en validación (exploratorio; confirmación deshabilitada)",
    "candidato_superior_validacion_pendiente_confirmacion": "Candidato superior en validación; pendiente de confirmación",
    "candidato_confirmado_evaluacion_reservada_elegible_promocion": "Candidato confirmado en evaluación reservada; elegible para promoción",
    "evidencia_insuficiente": "Evidencia insuficiente",
    "comparacion_invalida_calidad_linaje": "Comparación inválida por calidad o linaje",
}

ECE_BIN_DEFINITION = (
    "10 bins de igual ancho 0.00-0.10 ... 0.90-1.00; último bin inclusivo; "
    "ECE = suma (n_bin/N) * |prob_media_bin - tasa_observada_bin|"
)
PROBABILITY_SPACE = "conditional_on_no_push"


# ---------------------------------------------------------------------------
# Basic helpers
# ---------------------------------------------------------------------------

def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _finite(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _prob(value: Any) -> Optional[float]:
    number = _finite(value)
    if number is None or not 0.0 < number < 1.0:
        return None
    return number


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


def _match_day(match_key: Any, start_time: Any = None) -> Optional[str]:
    key = str(match_key or "")
    if "_" in key:
        suffix = key.rsplit("_", 1)[-1]
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", suffix):
            return suffix
    dt = _parse_ts(start_time)
    return dt.date().isoformat() if dt else None


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_json(value: Any) -> str:
    return _sha256_text(_canonical_json(value))


def _round(value: Optional[float], digits: int = 6) -> Optional[float]:
    if value is None or not math.isfinite(float(value)):
        return None
    return round(float(value), digits)


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _table_columns(conn: sqlite3.Connection, name: str) -> set[str]:
    if not _table_exists(conn, name):
        return set()
    return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({name})").fetchall()}


def _connect_readonly(db_path: Path) -> sqlite3.Connection:
    uri = f"file:{quote(db_path.resolve().as_posix(), safe='/:')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def _logit(p: float) -> float:
    p = min(1.0 - 1e-6, max(1e-6, float(p)))
    return math.log(p / (1.0 - p))


def _sigmoid(x: float) -> float:
    if x >= 0:
        return 1.0 / (1.0 + math.exp(-x))
    z = math.exp(x)
    return z / (1.0 + z)


def _percentile(sorted_values: Sequence[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    n = len(sorted_values)
    if n == 1:
        return float(sorted_values[0])
    position = (n - 1) * (float(pct) / 100.0)
    lower = int(math.floor(position))
    upper = int(math.ceil(position))
    if lower == upper:
        return float(sorted_values[lower])
    frac = position - lower
    return float(sorted_values[lower] * (1.0 - frac) + sorted_values[upper] * frac)


# ---------------------------------------------------------------------------
# Served model catalog and policy (no changes to model/config)
# ---------------------------------------------------------------------------

def evaluation_code_sha256() -> str:
    return hashlib.sha256(Path(__file__).resolve().read_bytes()).hexdigest()


def source_git_commit() -> Optional[str]:
    try:
        import subprocess
        result = subprocess.run(
            ["git", "-C", str(_ROOT), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=3, check=False,
        )
        if result.returncode == 0:
            value = result.stdout.strip()
            if re.fullmatch(r"[0-9a-f]{40}", value):
                return value
    except Exception:
        pass
    return None


def predictive_runtime_identity() -> Dict[str, Any]:
    """Identity/config of the predictive runtime that labels emitted rows.

    When ``--runtime-root`` is active, config/models/utils are loaded from that
    verified root so old emissions are compared with the identity that
    produced them, never silently reinterpreted as the new checkout model.
    """
    cfg_file = Path(getattr(config, "__file__", "") or "").resolve()
    cfg_root = cfg_file.parent
    runtime_root = _RUNTIME_ROOT.resolve() if _RUNTIME_ROOT else None
    return {
        "served_model_fingerprint": model_fingerprint(),
        "effective_config_sha256": effective_config_sha256(),
        "config_root": str(cfg_root),
        "runtime_root": str(runtime_root) if runtime_root else None,
        "runtime_root_requested": bool(runtime_root),
        "runtime_root_verified": bool(runtime_root is not None and cfg_root == runtime_root),
    }


def served_model_catalog() -> Dict[str, Any]:
    """Describe the actually served per-market model from code/config.

    This is descriptive only; it does not change weights/config. Served
    probabilities in predictions are the recorded ``p_model`` values.
    """
    specs = {
        "player_points": {
            "primary_family": "truncated_normal",
            "distribution_label": "Normal truncada en 0 (moment-matched, corrección de continuidad en líneas enteras)",
            "fallbacks": [],
            "specifics": "La familia vigente en Puntos es la Normal truncada; por eso 'Normal truncada' no es un candidato independiente en este mercado.",
        },
        "player_rebounds": {
            "primary_family": "gamma_poisson",
            "distribution_label": "Gamma-Poisson predictiva bayesiana (varianza empírica/std shrinkage + incertidumbre de parámetro)",
            "fallbacks": ["negative_binomial", "poisson"],
            "specifics": "La familia vigente en Rebotes es Gamma-Poisson; no se presenta como candidato separado.",
        },
        "player_assists": {
            "primary_family": "gamma_poisson",
            "distribution_label": "Gamma-Poisson predictiva bayesiana (varianza empírica/std shrinkage + incertidumbre de parámetro)",
            "fallbacks": ["negative_binomial", "poisson"],
            "specifics": "La familia vigente en Asistencias es Gamma-Poisson; no se presenta como candidato separado.",
        },
        "player_threes": {
            "primary_family": "beta_binomial_3pt",
            "distribution_label": "Beta-Binomial jerárquica sobre intentos 3PA (volumen Poisson/NB + acierto 3P% regresado a Beta(36,64))",
            "fallbacks": ["gamma_poisson", "poisson"],
            "specifics": "Si falta volumen 3PA suficiente, over_under_probability usa Gamma-Poisson; el candidato Beta-Binomial no se duplica como alternativa.",
        },
        "player_pra": {
            "primary_family": "empirical_hybrid",
            "distribution_label": "CDF empírica proyectada + mezcla con Normal truncada (empirical_hybrid; peso empírico <= 55% según n)",
            "fallbacks": ["truncated_normal"],
            "specifics": "La familia vigente en PRA es empirical_hybrid; 'empirical' no se ofrece como candidato separado.",
        },
        "player_pr": {
            "primary_family": "empirical_hybrid",
            "distribution_label": "CDF empírica proyectada + mezcla con Normal truncada (empirical_hybrid; peso empírico <= 55% según n)",
            "fallbacks": ["truncated_normal"],
            "specifics": "La familia vigente en P+R es empirical_hybrid; 'empirical' no se ofrece como candidato separado.",
        },
        "player_pa": {
            "primary_family": "empirical_hybrid",
            "distribution_label": "CDF empírica proyectada + mezcla con Normal truncada (empirical_hybrid; peso empírico <= 55% según n)",
            "fallbacks": ["truncated_normal"],
            "specifics": "La familia vigente en P+A es empirical_hybrid; 'empirical' no se ofrece como candidato separado.",
        },
        "player_ra": {
            "primary_family": "empirical_hybrid",
            "distribution_label": "CDF empírica proyectada + mezcla con Normal truncada (empirical_hybrid; peso empírico <= 55% según n)",
            "fallbacks": ["truncated_normal"],
            "specifics": "La familia vigente en R+A es empirical_hybrid; 'empirical' no se ofrece como candidato separado.",
        },
    }
    weights = {m: float(config.MARKET_STAT_WEIGHTS.get(m, config.WEIGHT_STATS)) for m in MARKETS}
    out: Dict[str, Any] = {}
    for market in MARKETS:
        spec = specs[market]
        out[market] = {
            "market": market,
            "label": MARKET_LABELS_ES[market],
            **spec,
            "full_description": spec["distribution_label"],
            "projection_chain": [
                "Minutos esperados: EWMA (vida media 7) con ancla a media de temporada; recorte 4-44 min.",
                "Tasa por minuto: EWMA (vida media 16) + shrinkage empírico Bayes por minutos recientes (RATE_SHRINK_MINUTES=180).",
                "Especializaciones: 3PA/3P% Beta-Binomial en triples; potential_ast en asistencias; reb_chances en rebotes.",
                "Ajustes deportivos: rotación/lesiones (build_rotation_context), rival/pace/defensa/localía/blowout y B2B; tope de ajuste total configurado.",
                "Varianza: std empírico por jugador/mercado con shrinkage; inflado 1.20 si cambio mayor de rotación.",
            ],
            "market_blend": (
                "Probabilidad final = sigmoid(w_eff*logit(p_stat) + (1-w_eff)*logit(p_mercado Power no-vig)); "
                "w_eff parte de MARKET_STAT_WEIGHTS, se ajusta por liquidez/muestra/regreso de lesión y por selección adversa; "
                "EV = (1-p_push)*(p_final*cuota - 1)."
            ),
            "calibration_applied": (
                "No se aplica calibración post-hoc a la probabilidad servida. La columna histórica "
                "'calibrated_probability' es diagnóstico y no se usa para decidir."
            ),
            "base_market_stat_weight": weights[market],
            "weights_base_map": dict(config.MARKET_STAT_WEIGHTS),
            "effective_weight_note": (
                "En el código vigente _stat_weight limita el peso efectivo con min(0.25, MAX_STAT_WEIGHT, w); "
                "por eso el peso estadístico efectivo no supera 0.25 aunque MARKET_STAT_WEIGHTS sea 0.30-0.36 y "
                "MAX_STAT_WEIGHT=0.52. Es comportamiento documentado; Fase 19 no lo modifica."
            ),
            "active_weights_status": (
                "desconectado: active_model_registry(db) devuelve None; los snapshots model_registry y active_weights "
                "del torneo retrospectivo no afectan al modelo servido."
            ),
            "served_probability_source": "predictions.p_model (full precision) registrado al emitir; nunca se recalcula para evaluar al vigente",
            "known_aliases": (["normal"] if spec["primary_family"] == "truncated_normal" else []),
        }
    return {
        "model_version": config.VERSION,
        "model_fingerprint": model_fingerprint(),
        "model_policy": config.MODEL_POLICY,
        "markets": out,
        "game_markets": {
            "enabled": bool(config.ENABLE_GAME_PICKS),
            "note": "ENABLE_GAME_PICKS=false por defecto: no hay picks de partido servidos; esta evaluación cubre los 8 mercados de props de jugador.",
        },
        "active_model_registry": "desconectado (devuelve None); active_weights no se aplican en producción",
        "lab_vs_production": {
            "old_model_lab": (
                "El torneo retrospectivo antiguo (models/model_lab.py) evaluaba p_over de una distribución "
                "sobre snapshots simplificados y líneas sintéticas .5, sin mezcla de mercado, rotación, rival, B2B "
                "ni selección adversa. No equivalía a la probabilidad final emitida y su 'current' podía coincidir "
                "con 'normal' en Puntos (misma función truncada)."
            ),
            "new_market_selection_lab": (
                "El laboratorio de selección evalúa la probabilidad final emitida (predictions.p_model) y candidatos "
                "reconstruidos desde el payload congelado al emitir (projection, std, stat_weight, M0) sobre "
                "resultados R8 verificados; las líneas sintéticas no participan en la decisión."
            ),
        },
    }


def selection_policy() -> Dict[str, Any]:
    return {
        "policy_version": POLICY_VERSION,
        "comparison_label": COMPARISON_LABEL,
        "status_labels": dict(STATUS_LABELS),
        "primary_metric": (
            "Comparación exploratoria de desarrollo (solo train/validación, nunca holdout): diferencia pareada de "
            "Brier Score (candidato - vigente) en probabilidad final condicional a no-push sobre filas WON/LOST R8 "
            "verificadas. Negativa favorece al candidato. Sin simulación de suficiencia y sin ventana confirmatoria "
            "operativa, ninguna comparación se presenta como confirmatoria."
        ),
        "safety_metrics": [
            "Log Loss pareado exploratorio: el punto debe ser <= 0 y el extremo superior del IC 95% <= +0.01 en validación.",
            "ECE (10 bins) del candidato <= ECE del vigente + 0.01 en la misma población emparejada de validación.",
            "Cobertura de candidato reportada; si falta en filas emparejadas se reduce la intersección y se informa la pérdida.",
            "Sin ROI ni hit rate en la regla de decisión.",
            "Ninguna métrica de desempeño del bloque holdout se calcula ni se muestra en este bloque.",
        ],
        "validation_selection": (
            "Etiquetado exploratorio: se evalúan candidatos de distribución disponibles (excluyendo familias idénticas "
            "al vigente) y Platt si hay datos suficientes; se ordena por Brier pareado de validación sobre la partición "
            "cronológica compartida. La calibración Platt usa ajuste walk-forward en validación solo con train+val. "
            "El resultado es exploratorio y no habilita promoción ni consulta de holdout; la confirmación permanece "
            "deshabilitada hasta que exista una simulación de suficiencia aprobada."
        ),
        "policy_lineage": {
            "supersedes": PREVIOUS_POLICY_VERSION,
            "previous_policy_version": PREVIOUS_POLICY_VERSION,
            "previous_policy_definition_sha256": PREVIOUS_POLICY_DEFINITION_SHA256,
            "legacy_policy_version": LEGACY_POLICY_VERSION,
            "legacy_policy_definition_sha256": LEGACY_POLICY_DEFINITION_SHA256,
            "change_summary": (
                "v3 (cierre B) convierte toda comparación en exploratoria de desarrollo y cierra el desempeño del "
                "holdout (sin Brier/LogLoss/ECE/calibración/projection_metrics/gráficos de holdout). Usa una única "
                "partición cronológica compartida por mercados y poblaciones; añade contrato de ventana confirmatoria "
                "finita preparado y BLOQUEADO (fechas inmutables, consulta única, registro independiente de candidato "
                "y predictor, herencia de consumos v1/v2 y bloqueo por consumo indeterminado); identifica completo "
                "el procedimiento archivado (política, evaluador, runtime, candidato, parámetros, digests y semilla); "
                "propaga persist a toda escritura; etiqueta el ancla unilateral como observacional sin cambiar su "
                "cálculo; reporta sensibilidad unilateral en contrastes sin M0; hace consistente la captura de la API "
                "mediante copia SQLite backup API con metadatos; y fusiona candidate_audit+pick en observaciones con "
                "procedencia y conflictos. No cambia pesos, probabilidades servidas, trial, baseline ni holdout."
            ),
        },
        "comparison_populations": {
            "sin_requisito_m0": {
                "definition": (
                    "Oportunidades canónicas diagnostic/prospective del fingerprint vigente que pasan emisión "
                    "prepartido, payload congelado íntegro, incumbente válido, lado/línea, linaje pre-emisión y "
                    "verificación de resultado (las pendientes se reportan; las WON/LOST R8 se usan para métricas "
                    "exploratorias en validación). No exige M0."
                ),
                "participants": [
                    "served (predictions.p_model)",
                    "current_stat (componente estadístico registrado en payload)",
                    "raw_distribution_candidates (Poisson/NB/Normal/Gamma-Poisson sin mezcla de mercado)",
                    "platt (calibración de p_model con ajuste previo walk-forward)",
                ],
                "contrasts": [
                    "platt - served",
                    "current_stat - served",
                    "raw_distribution - current_stat (misma población emparejada por contraste)",
                ],
                "m0_required": False,
                "holdout": "No se consulta ni evalúa desempeño del holdout en este bloque.",
            },
            "con_requisito_m0": {
                "definition": (
                    "Intersección de la población elegible anterior con M0 Power no-vig de dos lados registrado al "
                    "emitir. Cada contraste empareja a todos sus participantes sobre exactamente las mismas filas."
                ),
                "participants": [
                    "served", "m0", "current_stat",
                    "blended_distribution_challengers (misma mezcla log-odds con M0 y stat_weight congelado)",
                    "platt",
                ],
                "m0_required": True,
                "reason": (
                    "M0 es la referencia de mercado; los challengers de distribución que aspiran a producción se "
                    "definen mezclados con M0 usando el stat_weight congelado y por tanto no son construibles sin M0."
                ),
                "holdout": "No se consulta ni evalúa desempeño del holdout en este bloque.",
            },
        },
        "comparison_procedure": (
            "Una sola partición cronológica de jornadas (misma asignación train/val/holdout) compartida por todos "
            "los mercados y por las poblaciones con y sin M0. Toda comparación es exploratoria y solo usa desarrollo: "
            "métricas en validación sobre filas emparejadas; train solo para ajustes previos (Platt). El bloque holdout "
            "se reporta únicamente en conteos/cobertura y nunca produce métricas de desempeño en este bloque. Bootstrap "
            "de diferencias pareadas remuestreando partidos completos (match_key), semilla fija y número de remuestreos "
            "registrado. Se reportan contrastes sin M0 con todas las filas y excluyendo market_style=one_sided."
        ),
        "dependence": (
            "Las observaciones del mismo partido comparten ritmo, lesiones y resultado; el bootstrap agrupa por match_key. "
            "Con 2 a 10 partidos el bootstrap por partido tiene muy pocas composiciones posibles y NO se presenta como "
            "inferencia confirmatoria. Los días de partido definen los bloques cronológicos y se reportan "
            "partidos/jornadas/jugadores independientes; la dependencia residual entre jornadas (back-to-back, forma, "
            "misma temporada) no se elimina con el bootstrap por partido."
        ),
        "multiplicity_control": (
            "En este bloque no hay consultas confirmatorias. Plan preregistrado para ventanas confirmatorias futuras: "
            f"alfa familia={HOLDOUT_FAMILY_ALPHA}; Bonferroni entre {HOLDOUT_MARKET_COUNT} mercados y "
            f"MAX_CONFIRMATORY_WINDOWS={MAX_CONFIRMATORY_WINDOWS} ventanas disjuntas planificadas => "
            f"alfa_por_mercado_y_ventana={ALPHA_PER_MARKET_WINDOW:.6f}; confianza bootstrap de dos colas "
            f"{CONFIRMATORY_BOOTSTRAP_CONFIDENCE*100:.4f}%. Cada ventana consume su cupo; los consumos heredados "
            "de v1/v2 y las ventanas ya consumidas cuentan contra el presupuesto; no hay reasignación de alfa ni "
            "optional stopping, y una ventana que se solape con fechas consumidas o indeterminadas no puede ser "
            "confirmatoria."
        ),
        "splits": {
            "method": "shared_chronological_match_day_blocks_60_20_20",
            "ratios": dict(SPLIT_RATIOS),
            "shared_across_populations": True,
            "shared_across_markets": True,
            "selection_splits": list(SELECTION_SPLITS),
            "holdout_split": HOLDOUT_SPLIT,
            "test_used_for_tuning": False,
            "minimum_days_for_three_blocks": 3,
            "holdout_performance_evaluated": False,
        },
        "sufficiency": (
            "No se usa un mínimo fijo como garantía ni se trata 'tres bloques' como suficiencia por sí sola. En este "
            "bloque solo se calculan contrastes exploratorios de desarrollo (train/validación): se exige población "
            "elegible con linaje congelado, tres bloques cronológicos compartidos y resultados R8 WON/LOST en "
            "train/validación; Platt además exige entradas válidas, >= "
            f"{CALIBRATION_MIN_FIT_ROWS} filas de ajuste con ambas clases y ajuste estrictamente anterior a cada día "
            "de validación. Para el contraste con M0 se exige intersección con M0 de dos lados, train con resultados "
            "R8 y validación con >=2 clusters de partido; si falta algo o los IC no son calculables se responde "
            "evidencia_insuficiente. La confirmación queda deshabilitada hasta aprobar la simulación de suficiencia."
        ),
        "confirmatory_protocol": {
            "enabled": CONFIRMATORY_EVALUATION_ENABLED,
            "holdout_performance_enabled": HOLDOUT_PERFORMANCE_ENABLED,
            "status_in_this_block": "blocked",
            "operational": False,
            "started": False,
            "blocked_reasons": [
                "simulacion_suficiencia_no_disponible",
                "rebaseline_explicito_no_realizado",
                "activacion_explicita_trial_no_realizada",
                "evaluacion_confirmatoria_deshabilitada_en_cierre_b",
            ],
            "window_contract": {
                "immutable_start_end_dates": True,
                "single_consultation": True,
                "no_growth_with_new_data": True,
                "independent_of_candidate_and_predictor": True,
                "overlap_with_consumed_or_indeterminate_forbidden": True,
                "alpha_spending": "bonferroni_fixed_max_windows",
                "max_confirmatory_windows": MAX_CONFIRMATORY_WINDOWS,
                "alpha_per_market_window": ALPHA_PER_MARKET_WINDOW,
                "note": (
                    "Mientras falten condiciones, no se fija ni declara operativa ninguna ventana confirmatoria; el "
                    "bloqueo incluye simulación de suficiencia, rebaseline explícito y activación explícita del trial."
                ),
            },
        },
        "sufficiency_simulation_requirements": {
            "status": "not_run_in_this_block",
            "integration_point": "CONFIRMATORY_SUFFICIENCY_SIMULATION_AVAILABLE",
            "required_checks": [
                "Estructura real de clusters por partido y dependencia entre props del mismo partido (mismo jugador/equipo/evento), no observaciones independientes.",
                "Cobertura empírica de los intervalos bootstrap y del IC de Brier bajo la estructura de clusters y tamaños de muestra esperados.",
                "Error tipo I por tamaño de efecto bajo la regla preregistrada (incluyendo multiplicidad entre 8 mercados y ventanas disjuntas).",
                "Sensibilidad por jornada (días con distinta cantidad de partidos, back-to-backs y dependencia serial entre jornadas).",
                "Advertencia explícita: con 2 a 10 partidos el bootstrap por partido tiene muy pocas composiciones posibles; no debe presentarse como inferencia confirmatoria.",
            ],
        },
        "unresolved_coverage_categories": (
            "resuelta_R8_binaria (WON/LOST verificados), pendiente (sin resultado R8 final), "
            "resuelta_R8_otras (VOID/EXCLUDED verificados), resultado_no_verificado_R8 (resultado registrado sin "
            "evidencia R8 válida) y excluida_pre_resultado (timing/payload/incumbente/lado-línea/linaje). "
            "Las causas de pendiente son excluyentes: error, discrepancia, ausencia_evidencia, otra_causa."
        ),
        "holdout_ledger": {
            "filename": HOLDOUT_LEDGER_FILENAME,
            "schema_version": LEDGER_SCHEMA_VERSION,
            "previous_v2_filename": PREVIOUS_HOLDOUT_LEDGER_FILENAME,
            "legacy_v1_filename": LEGACY_HOLDOUT_LEDGER_FILENAME,
            "legacy_v1_preserved": True,
            "legacy_v2_preserved": True,
            "inherits_previous_consumptions": True,
            "independent_of_candidate_and_predictor": True,
            "single_consultation": True,
            "immutable_window_dates": True,
            "note": (
                "v3 escribe solo su ledger separado si alguna vez se realiza una consulta confirmatoria (no ocurre en "
                "este bloque). Lee v1/v2 en modo solo lectura para heredar consumos; cambiar de candidato, política o "
                "añadir días no limpia un holdout ya observado. Consumos sin fechas reconstruibles son indeterminados "
                "y bloquean la reutilización confirmatoria."
            ),
        },
        "archived_result_identity": {
            "components": [
                "policy_version", "policy_definition_sha256", "evaluation_code_sha256",
                "served_model_fingerprint", "effective_config_sha256", "market", "candidate_id",
                "calibrator_parameters", "train_rows_digest", "validation_rows_digest",
                "holdout_rows_digest", "seed", "bootstrap_samples", "n_bins", "ece_bin_definition",
            ],
            "note": "Un cambio en cualquier componente invalida la reutilización y nunca permite reconsumir los mismos datos como nuevos.",
        },
        "degradation_policy": (
            "Si validación no muestra un challenger elegible se conserva el vigente. Toda comparación es exploratoria; "
            "la confirmación y cualquier promoción están deshabilitadas en este bloque. No se cambian pesos, modelo "
            "servido, active_weights, trial, apuestas ni baseline."
        ),
        "unilateral_anchor_policy": (
            "Las filas market_style=one_sided usan la implícita cruda acotada como ancla observacional sin margen "
            "conocido (anchor_kind=observational_implied_no_margin); su probabilidad y EV son diagnósticos "
            "condicionados a ese ancla, no probabilidades justas. No se aplica ONE_SIDED_MARGIN*0.5 ni corrección "
            "numérica; los contrastes sin M0 se reportan con todas las filas y excluyendo unilaterales."
        ),
        "target_population": {
            "evaluated_table": "predictions",
            "evaluated_population": "emisiones ya seleccionadas/aceptadas (picks/probabilidades emitidas) con linaje y R8",
            "not_evaluated": "funnel completo de prediction_observations (rechazos y observacionales pre-selección)",
            "question_answered": (
                "Entre las señales ya emitidas por el embudo, ¿una alternativa de probabilidad mejora Brier/LogLoss/"
                "calibración condicional en validación? No evalúa la calidad del enrutamiento, umbrales ni la ventaja "
                "del embudo frente a no emitir."
            ),
            "selection_bias": (
                "Condicionar a predictions (ya seleccionadas por tiers/needs_review/elegibilidad) trunca la población y "
                "puede sobreestimar calibración aparente; los rechazos de prediction_observations no se comparan aquí."
            ),
            "observations_proposal": {
                "status": "proposed_not_implemented",
                "steps": [
                    "Resolver y enlazar observaciones con observation_lineage_v1 y snapshots congelados por emisión.",
                    "Deduplicar entre predictions y prediction_observations por outcome_key/partido-jugador-mercado-línea y hora de emisión.",
                    "Aplicar la misma validación temporal y partición cronológica compartida sin usar holdout en este bloque.",
                    "Comparar de forma pareada served/current_stat/candidatos sobre la población combinada, reportando por separado aceptadas versus rechazadas y sesgo de selección.",
                    "Evaluar el contrato de observaciones (probabilidades crudas/calibradas/razón) antes de usar observaciones en métricas.",
                ],
            },
        },
        "probability_space": PROBABILITY_SPACE,
        "push_policy": (
            "Las probabilidades y métricas binarias usan P(ganar | no push) (WON=1, LOST=0); los VOID/push verificados "
            "se excluyen de Brier/LogLoss y se informa su tasa. EV usa (1-p_push)*p_condicional*cuota-1. "
            "No se mezclan probabilidades condicionales con incondicionales; p_unconditional = p_cond*(1-p_push) se "
            "reporta solo como referencia."
        ),
        "lineage_policy": (
            "Población de decisión: populations diagnostic/prospective con provenance verificada y model_fingerprint "
            "igual al del runtime activo (ver identity.predictive_runtime). Filas de otros fingerprints se reportan "
            "como excluidas por fingerprint (no como ausencia de datos). Filas legacy_imported se reportan aparte y se "
            "excluyen de decisiones. Se exige linaje completo a snapshots pre-emisión (roles requeridos, "
            "captura<=emisión, hash y fingerprint)."
        ),
        "line_sources": {
            "decision_input": "cuotas y líneas reales registradas al emitir (odds, line, p_market two-way Power no-vig)",
            "synthetic_lines_in_decision": False,
            "synthetic_lines_note": (
                "Las líneas sintéticas .5 de backtest/model_lab antiguo sirven solo para diagnóstico de distribución; "
                "no prueban superioridad frente al mercado ni rentabilidad y no entran en la decisión por mercado."
            ),
        },
        "promotion": {
            "automatic_promotion": False,
            "confirmation_enabled": CONFIRMATORY_EVALUATION_ENABLED,
            "requires": [
                "Simulación de suficiencia aprobada y ventana confirmatoria operativa no bloqueada",
                "Estado candidato confirmado en evaluación reservada (no disponible en este bloque)",
                "Propuesta registrada localmente con run_id, policy_version, fingerprint y dataset digest",
                "Ciclo de vida de experimento resuelto (sin experimento abierto afectado silenciosamente)",
                "Revisión explícita del operador y nuevo baseline/trial si corresponde; nunca activación automática",
            ],
        },
        "seed": DEFAULT_SEED,
        "bootstrap_samples": DEFAULT_BOOTSTRAP_SAMPLES,
        "ece_bins": DEFAULT_N_BINS,
        "ece_bin_definition": ECE_BIN_DEFINITION,
    }

def policy_definition_sha256() -> str:
    """Hash of the frozen default policy definition (runtime seeds excluded)."""
    return _sha256_json(selection_policy())


# ---------------------------------------------------------------------------
# Candidate probability reconstruction from frozen issue payloads
# ---------------------------------------------------------------------------

def _m0_from_row(row: Mapping[str, Any], payload: Mapping[str, Any]) -> Tuple[Optional[float], Optional[str]]:
    issued = _parse_ts(row.get("issued_at"))
    for key in ("odds_captured_at", "market_captured_at", "odds_timestamp"):
        raw = payload.get(key)
        if raw not in (None, ""):
            ts = _parse_ts(raw)
            if ts is None:
                return None, "market_timestamp_invalid"
            if issued is not None and ts > issued:
                return None, "market_timestamp_after_issue"
    style = str(payload.get("market_style") or "").strip().lower()
    method = str(payload.get("devig_method") or "").strip().lower()
    if style == "one_sided" or method == "unpaired_implied_anchor":
        return None, "one_sided_market_no_fair_price"
    if style != "two_way":
        return None, "market_style_not_two_way"
    if method != "power":
        return None, "devig_method_not_power"
    vig = _finite(payload.get("market_vig_pct"))
    if vig is None:
        return None, "market_vig_evidence_missing"
    stored = _prob(row.get("p_market"))
    payload_p = _prob(payload.get("market_probability"))
    if stored is None:
        return None, "m0_probability_invalid"
    if payload_p is not None and abs(payload_p - stored) > 1e-4:
        return None, "m0_payload_mismatch"
    return stored, None


def candidate_raw_probabilities(
    payload: Mapping[str, Any],
    *,
    side: str,
    line: float,
) -> Tuple[Dict[str, Dict[str, Any]], Optional[str]]:
    """Recompute count/distribution alternatives ONLY from frozen issue fields.

    Returns conditional-on-no-push probabilities plus p_push and unconditional
    reference values. Candidate parameters are explicit and registered.
    """
    side_norm = str(side or "").strip().lower()
    if side_norm not in ("over", "under"):
        return {}, "side_invalid"
    proj = _finite(payload.get("projection"))
    std = _finite(payload.get("std"))
    line_val = _finite(line)
    if proj is None or std is None or line_val is None:
        return {}, "missing_projection_std_or_line"
    if proj < 0 or std <= 0:
        return {}, "invalid_projection_or_std"
    projection = max(0.0, float(proj))
    std_val = float(std) if float(std) > 1e-6 else 1e-6
    n_obs_raw = _finite(payload.get("std_n"))
    if n_obs_raw is None:
        n_obs_raw = _finite(payload.get("gp_l10"))
    n_obs = max(3.0, min(35.0, float(n_obs_raw or 15.0)))
    variance = max(projection, std_val ** 2)
    dists: Dict[str, Tuple[Dict[str, Any], Dict[str, Any]]] = {
        "poisson": (
            poisson_over_under(projection, line_val),
            {"line": line_val, "projection": projection, "parameterization": "poisson(mean=projection)"},
        ),
        "negative_binomial": (
            negative_binomial_over_under(projection, variance, line_val),
            {
                "line": line_val,
                "projection": projection,
                "variance": variance,
                "parameterization": "negative_binomial_method_of_moments(mean=projection,var=max(projection,std^2))",
            },
        ),
        "normal": (
            truncated_normal_over_under(projection, std_val, line_val),
            {
                "line": line_val,
                "projection": projection,
                "std": std_val,
                "parameterization": "truncated_normal_zero(mean=projection,std=std,continuous_continuity_on_integer_lines)",
            },
        ),
        "gamma_poisson": (
            gamma_poisson_over_under(projection, variance, line_val, n_obs=n_obs),
            {
                "line": line_val,
                "projection": projection,
                "variance": variance,
                "n_obs": n_obs,
                "parameterization": "gamma_poisson(mean=projection,var=max(projection,std^2),n_obs=clamp(std_n/gp_l10,3,35))",
            },
        ),
    }
    out: Dict[str, Dict[str, Any]] = {}
    prob_key = "p_over" if side_norm == "over" else "p_under"
    for name, (dist, params) in dists.items():
        p_cond = _prob(dist.get(prob_key))
        p_push = _finite(dist.get("p_push")) or 0.0
        p_push = max(0.0, min(1.0, float(p_push)))
        if p_cond is None:
            continue
        out[name] = {
            "p_cond": float(p_cond),
            "p_push": p_push,
            "p_uncond_reference": float(p_cond * (1.0 - p_push)),
            "family": dist.get("family"),
            "params": params,
        }
    return out, None


def candidate_final_probability(
    raw: Mapping[str, Any],
    *,
    m0: float,
    stat_weight: float,
) -> Tuple[Optional[float], Optional[str]]:
    p = _prob(raw.get("p_cond"))
    w = _finite(stat_weight)
    m = _prob(m0)
    if p is None:
        return None, "raw_candidate_invalid"
    if w is None or not (0.0 <= w <= 1.0):
        return None, "stat_weight_missing_or_invalid"
    if m is None:
        return None, "m0_missing"
    return float(blend_log_odds(p, m, w)), None


# ---------------------------------------------------------------------------
# Calibration (Platt) and metrics
# ---------------------------------------------------------------------------

def fit_platt_calibrator(rows: Sequence[Mapping[str, Any]], *, selection_split: str) -> Dict[str, Any]:
    """Fit Platt scaling on an allowed pre-holdout split only.

    ``rows`` must contain ``p_model`` and binary ``y``. Passing ``test`` is a
    hard error (R4 guard).
    """
    chosen = require_selection_split(selection_split)
    usable = [
        (float(r["p_model"]), float(r["y"]))
        for r in rows
        if _prob(r.get("p_model")) is not None and r.get("y") in (0, 1, 0.0, 1.0)
    ]
    if len(usable) < CALIBRATION_MIN_FIT_ROWS:
        return {
            "available": False,
            "reason": f"insufficient_rows:{len(usable)}<{CALIBRATION_MIN_FIT_ROWS}",
            "selection_split": chosen,
            "n_fit": len(usable),
            "method": "platt_logistic_l2_v1",
        }
    ys = np.asarray([y for _, y in usable], dtype=float)
    if len(set(ys.tolist())) < 2:
        return {
            "available": False,
            "reason": "single_class_in_fit",
            "selection_split": chosen,
            "n_fit": len(usable),
            "method": "platt_logistic_l2_v1",
        }
    zs = np.asarray([_logit(p) for p, _ in usable], dtype=float)
    l2 = float(PLATT_L2)

    def objective(theta: np.ndarray) -> float:
        a, b = float(theta[0]), float(theta[1])
        logits = np.clip(a + b * zs, -30.0, 30.0)
        probs = 1.0 / (1.0 + np.exp(-logits))
        probs = np.clip(probs, 1e-9, 1.0 - 1e-9)
        nll = -float(np.mean(ys * np.log(probs) + (1.0 - ys) * np.log(1.0 - probs)))
        return nll + l2 * (a * a + (b - 1.0) ** 2)

    result = optimize.minimize(
        objective,
        x0=np.asarray([0.0, 1.0], dtype=float),
        bounds=[(-2.0, 2.0), (0.2, 2.0)],
        method="L-BFGS-B",
        options={"maxiter": 200},
    )
    if not result.success or result.x is None or not np.all(np.isfinite(result.x)):
        return {
            "available": False,
            "reason": "optimizer_failed",
            "selection_split": chosen,
            "n_fit": len(usable),
            "method": "platt_logistic_l2_v1",
        }
    a, b = float(result.x[0]), float(result.x[1])
    return {
        "available": True,
        "a": round(a, 8),
        "b": round(b, 8),
        "n_fit": len(usable),
        "observed_rate": round(float(ys.mean()), 6),
        "selection_split": chosen,
        "method": "platt_logistic_l2_v1",
        "l2": l2,
        "formula": "p_cal = sigmoid(a + b*logit(p_model))",
    }


def apply_platt(calibrator: Mapping[str, Any], p: float) -> Optional[float]:
    if not calibrator or not calibrator.get("available"):
        return None
    prob = _prob(p)
    if prob is None:
        return None
    a = _finite(calibrator.get("a"))
    b = _finite(calibrator.get("b"))
    if a is None or b is None:
        return None
    return _prob(_sigmoid(a + b * _logit(prob)))


def calibration_bins(
    probabilities: Sequence[float],
    outcomes: Sequence[float],
    *,
    n_bins: int = DEFAULT_N_BINS,
) -> List[Dict[str, Any]]:
    probs = np.asarray(probabilities, dtype=float)
    ys = np.asarray(outcomes, dtype=float)
    bins: List[Dict[str, Any]] = []
    if probs.size == 0:
        return bins
    edges = np.linspace(0.0, 1.0, int(n_bins) + 1)
    for i in range(int(n_bins)):
        lo, hi = float(edges[i]), float(edges[i + 1])
        if i == int(n_bins) - 1:
            mask = (probs >= lo) & (probs <= hi)
        else:
            mask = (probs >= lo) & (probs < hi)
        count = int(np.sum(mask))
        if count:
            mean_p = float(np.mean(probs[mask]))
            obs = float(np.mean(ys[mask]))
            bins.append({
                "bin": f"{lo:.2f}-{hi:.2f}",
                "lower": round(lo, 4),
                "upper": round(hi, 4),
                "n": count,
                "mean_probability": round(mean_p, 6),
                "observed_rate": round(obs, 6),
                "gap": round(obs - mean_p, 6),
            })
        else:
            bins.append({
                "bin": f"{lo:.2f}-{hi:.2f}",
                "lower": round(lo, 4),
                "upper": round(hi, 4),
                "n": 0,
                "mean_probability": None,
                "observed_rate": None,
                "gap": None,
            })
    return bins


def probability_metrics(
    probabilities: Sequence[float],
    outcomes: Sequence[float],
    *,
    n_bins: int = DEFAULT_N_BINS,
) -> Dict[str, Any]:
    probs = np.asarray(probabilities, dtype=float)
    ys = np.asarray(outcomes, dtype=float)
    if probs.size == 0:
        return {
            "n": 0,
            "comparison_label": COMPARISON_LABEL,
            "brier_score": None,
            "log_loss": None,
            "ece": None,
            "ece_bins": int(n_bins),
            "calibration_bins": [],
            "sharpness": None,
            "mean_probability": None,
            "observed_rate": None,
            "probability_space": PROBABILITY_SPACE,
        }
    clipped = np.clip(probs, 1e-6, 1.0 - 1e-6)
    brier = float(np.mean((probs - ys) ** 2))
    log_loss = float(-np.mean(ys * np.log(clipped) + (1.0 - ys) * np.log(1.0 - clipped)))
    bins = calibration_bins(probs, ys, n_bins=n_bins)
    ece = 0.0
    for item in bins:
        if item["n"]:
            ece += (item["n"] / probs.size) * abs(item["observed_rate"] - item["mean_probability"])
    return {
        "n": int(probs.size),
        "comparison_label": COMPARISON_LABEL,
        "brier_score": round(brier, 6),
        "log_loss": round(log_loss, 6),
        "ece": round(float(ece), 6),
        "ece_bins": int(n_bins),
        "calibration_bins": bins,
        "sharpness": {
            "mean_abs_deviation_from_half": round(float(np.mean(np.abs(probs - 0.5))), 6),
            "std_probability": round(float(np.std(probs)), 6),
        },
        "mean_probability": round(float(np.mean(probs)), 6),
        "observed_rate": round(float(np.mean(ys)), 6),
        "probability_space": PROBABILITY_SPACE,
    }


def paired_loss_differences(
    rows: Sequence[Mapping[str, Any]],
    *,
    candidate_key: str,
    incumbent_key: str = "served",
    bootstrap_samples: int = DEFAULT_BOOTSTRAP_SAMPLES,
    seed: int = DEFAULT_SEED,
    cluster_unit: str = "match_key",
    confidence_levels: Sequence[float] = (VALIDATION_CONFIDENCE,),
) -> Dict[str, Any]:
    """Paired Brier/LogLoss differences (candidate - incumbent), clustered."""
    usable: List[Dict[str, Any]] = []
    for row in rows:
        y = row.get("y")
        if y not in (0, 1, 0.0, 1.0):
            continue
        probs = row.get("probs") or {}
        p_a = _prob(probs.get(candidate_key))
        p_b = _prob(probs.get(incumbent_key))
        if p_a is None or p_b is None:
            continue
        cluster = str(row.get(cluster_unit) or row.get("match_key") or "")
        if not cluster:
            continue
        usable.append({"cluster": cluster, "y": float(y), "p_a": p_a, "p_b": p_b})
    usable.sort(key=lambda r: (r["cluster"], r["y"], r["p_a"], r["p_b"]))
    levels = sorted({float(level) for level in confidence_levels})
    empty = {
        "candidate": candidate_key,
        "incumbent": incumbent_key,
        "comparison_label": COMPARISON_LABEL,
        "evidence_scope": "development_validation_only",
        "n": len(usable),
        "clusters": len({r["cluster"] for r in usable}),
        "cluster_unit": cluster_unit,
        "resamples": max(50, int(bootstrap_samples)),
        "seed": int(seed),
        "difference_definition": "mean(loss_candidate - loss_incumbent); negative favors candidate",
        "confidence_levels": levels,
        "brier_difference": {
            "mean": None,
            "ci": {},
            "insufficient_reason": None,
        },
        "log_loss_difference": {
            "mean": None,
            "ci": {},
            "insufficient_reason": None,
        },
    }
    if len(usable) < 2:
        empty["brier_difference"]["insufficient_reason"] = "fewer_than_2_paired_observations"
        empty["log_loss_difference"]["insufficient_reason"] = "fewer_than_2_paired_observations"
        return empty
    clusters: Dict[str, List[int]] = defaultdict(list)
    for idx, row in enumerate(usable):
        clusters[row["cluster"]].append(idx)
    keys = sorted(clusters)
    if len(keys) < 2:
        empty["brier_difference"]["insufficient_reason"] = "fewer_than_2_clusters"
        empty["log_loss_difference"]["insufficient_reason"] = "fewer_than_2_clusters"
        empty["brier_difference"]["mean"] = round(float(np.mean([(r["p_a"] - r["y"]) ** 2 - (r["p_b"] - r["y"]) ** 2 for r in usable])), 6)
        empty["log_loss_difference"]["mean"] = round(float(np.mean([
            -((r["y"]) * math.log(max(1e-6, r["p_a"])) + (1 - r["y"]) * math.log(max(1e-6, 1 - r["p_a"])))
            - (-((r["y"]) * math.log(max(1e-6, r["p_b"])) + (1 - r["y"]) * math.log(max(1e-6, 1 - r["p_b"]))))
            for r in usable
        ])), 6)
        return empty
    brier_diffs = [(r["p_a"] - r["y"]) ** 2 - (r["p_b"] - r["y"]) ** 2 for r in usable]
    ll_diffs = []
    for r in usable:
        qa = min(1.0 - 1e-6, max(1e-6, r["p_a"]))
        qb = min(1.0 - 1e-6, max(1e-6, r["p_b"]))
        la = -(r["y"] * math.log(qa) + (1.0 - r["y"]) * math.log(1.0 - qa))
        lb = -(r["y"] * math.log(qb) + (1.0 - r["y"]) * math.log(1.0 - qb))
        ll_diffs.append(la - lb)
    rng = random.Random(int(seed))
    boot_b: List[float] = []
    boot_l: List[float] = []
    n_resamples = max(50, int(bootstrap_samples))
    n_clusters = len(keys)
    for _ in range(n_resamples):
        picked_idx: List[int] = []
        for _ in range(n_clusters):
            key = keys[rng.randrange(n_clusters)]
            picked_idx.extend(clusters[key])
        boot_b.append(sum(brier_diffs[i] for i in picked_idx) / len(picked_idx))
        boot_l.append(sum(ll_diffs[i] for i in picked_idx) / len(picked_idx))
    boot_b.sort()
    boot_l.sort()
    out = dict(empty)
    out["n"] = len(usable)
    out["clusters"] = n_clusters
    for name, observed, boot in (
        ("brier_difference", brier_diffs, boot_b),
        ("log_loss_difference", ll_diffs, boot_l),
    ):
        ci = {}
        for level in levels:
            alpha = 1.0 - float(level)
            lo = _percentile(boot, (alpha / 2.0) * 100.0)
            hi = _percentile(boot, (1.0 - alpha / 2.0) * 100.0)
            ci[f"{level:.6f}"] = [round(float(lo), 6), round(float(hi), 6)]
        out[name] = {
            "mean": round(float(np.mean(observed)), 6),
            "ci": ci,
            "insufficient_reason": None,
        }
    return out


def projection_metrics(rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    usable = []
    for row in rows:
        proj = _finite(row.get("projection"))
        actual = _finite(row.get("actual_value"))
        if proj is None or actual is None:
            continue
        usable.append((proj, actual, _finite(row.get("std"))))
    if not usable:
        return {"n": 0, "mae": None, "rmse": None, "bias": None, "interval_coverage": None}
    errors = [actual - proj for proj, actual, _ in usable]
    mae = float(np.mean([abs(e) for e in errors]))
    rmse = float(math.sqrt(np.mean([e * e for e in errors])))
    bias = float(np.mean(errors))
    interval = {
        "n": 0,
        "covered": 0,
        "coverage_pct": None,
        "mean_width": None,
        "definition": "approximation projection +/- 1.645*std_from_issue_payload (90% normal interval); not a stored model interval",
    }
    widths = []
    covered = 0
    for proj, actual, std in usable:
        if std is None or std <= 0:
            continue
        half = 1.645 * std
        widths.append(2.0 * half)
        if proj - half <= actual <= proj + half:
            covered += 1
    interval["n"] = len(widths)
    interval["covered"] = covered
    interval["coverage_pct"] = round(covered / len(widths) * 100.0, 2) if widths else None
    interval["mean_width"] = round(float(np.mean(widths)), 3) if widths else None
    return {
        "n": len(usable),
        "mae": round(mae, 4),
        "rmse": round(rmse, 4),
        "bias": round(bias, 4),
        "interval_coverage": interval,
    }


# ---------------------------------------------------------------------------
# Data loading and verification (read-only)
# ---------------------------------------------------------------------------

def _load_result_evidence(conn: sqlite3.Connection) -> Dict[str, List[Dict[str, Any]]]:
    out: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    if not _table_exists(conn, "result_evidence"):
        return {}
    for row in conn.execute("SELECT * FROM result_evidence ORDER BY id").fetchall():
        item = dict(row)
        raw = item.get("payload_json")
        try:
            item["payload"] = json.loads(str(raw)) if raw else {}
        except (TypeError, ValueError):
            item["payload"] = {}
        item["_raw_sha256"] = hashlib.sha256(str(raw).encode("utf-8")).hexdigest() if raw is not None else None
        out[str(item.get("match_key") or "")].append(item)
    return dict(out)


def _load_result_games(conn: sqlite3.Connection) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    if not _table_exists(conn, "result_games"):
        return out
    for row in conn.execute("SELECT * FROM result_games").fetchall():
        item = dict(row)
        raw = item.get("payload_json")
        try:
            item["payload"] = json.loads(str(raw)) if raw else {}
        except (TypeError, ValueError):
            item["payload"] = {}
        item["_raw_sha256"] = hashlib.sha256(str(raw).encode("utf-8")).hexdigest() if raw is not None else None
        out[str(item.get("match_key") or "")] = item
    return out


def verify_result_r8(
    row: Mapping[str, Any],
    result_games: Mapping[str, Mapping[str, Any]],
    evidence_by_match: Mapping[str, Sequence[Mapping[str, Any]]],
) -> Dict[str, Any]:
    """Verify a recorded diagnostic/prospective result with durable R8 evidence.

    Requires result_games confirmed/state=confirmed with matching digest,
    canonical payload final/source/match_key, both independent NBA and ESPN
    evidence rows matching declared digests and payloads, and prediction source
    matching the canonical payload source. Legacy rows are not passed here.
    """
    result = row.get("result")
    if result is None:
        return {"status": "pending", "verified": False, "reasons": ["no_result_recorded"]}
    normalized = str(result).strip().upper()
    if normalized not in FINAL_RESULTS:
        return {"status": "unverified", "verified": False, "reasons": ["result_value_invalid"]}
    match_key = str(row.get("match_key") or "")
    reasons: List[str] = []
    rg = result_games.get(match_key)
    if rg is None:
        reasons.append("no_result_games_evidence")
    else:
        if int(rg.get("confirmed") or 0) != 1:
            reasons.append("evidence_not_confirmed")
        if str(rg.get("state") or "") != "confirmed":
            reasons.append("evidence_state_not_confirmed")
        payload = rg.get("payload") or {}
        digest = str(rg.get("digest") or "")
        raw_sha = rg.get("_raw_sha256")
        if not digest or not raw_sha or raw_sha != digest:
            reasons.append("evidence_digest_mismatch")
        if not isinstance(payload, dict) or not payload:
            reasons.append("evidence_payload_missing")
        else:
            if payload.get("final") is not True:
                reasons.append("evidence_not_final")
            if str(payload.get("match_key") or "") != match_key:
                reasons.append("evidence_match_key_mismatch")
            if payload.get("source") not in RESULTS_SOURCES:
                reasons.append("evidence_source_invalid")
        sources_raw = rg.get("sources_json")
        sources: Dict[str, Any] = {}
        if sources_raw:
            try:
                parsed_sources = json.loads(str(sources_raw))
                if isinstance(parsed_sources, dict):
                    sources = parsed_sources
            except (TypeError, ValueError):
                reasons.append("result_sources_json_invalid")
        evidence_rows = list(evidence_by_match.get(match_key, []))
        evidence_by_id = {str(e.get("id")): e for e in evidence_rows}
        evidence_by_source = {str(e.get("source")): e for e in evidence_rows}
        for source in RESULTS_SOURCES:
            meta = sources.get(source)
            if not isinstance(meta, dict):
                reasons.append(f"result_sources_missing_{source.lower()}")
                continue
            ev_id = str(meta.get("evidence_id") or "")
            ev = evidence_by_id.get(ev_id) or evidence_by_source.get(source)
            if ev is None:
                reasons.append(f"result_evidence_missing_{source.lower()}")
                continue
            if str(ev.get("source")) != source:
                reasons.append(f"result_evidence_source_mismatch_{source.lower()}")
            ev_payload = ev.get("payload") or {}
            ev_raw = ev.get("_raw_sha256")
            declared = str(meta.get("digest") or "")
            if not declared or ev_raw != declared or str(ev.get("payload_sha256") or "") != declared:
                reasons.append(f"result_evidence_digest_mismatch_{source.lower()}")
            if not isinstance(ev_payload, dict) or ev_payload.get("final") is not True:
                reasons.append(f"result_evidence_not_final_{source.lower()}")
            if str(ev_payload.get("match_key") or "") != match_key:
                reasons.append(f"result_evidence_match_mismatch_{source.lower()}")
            if str(ev_payload.get("source") or "") != source:
                reasons.append(f"result_evidence_payload_source_mismatch_{source.lower()}")
        # Canonical digest must match one of the independent evidences.
        if len(sources) >= 2:
            declared_digests = {str(v.get("digest") or "") for v in sources.values() if isinstance(v, dict)}
            if digest not in declared_digests:
                reasons.append("canonical_digest_not_linked_to_sources")
    source = row.get("result_source")
    if source not in RESULTS_SOURCES:
        reasons.append("result_source_missing_or_invalid")
    elif isinstance(rg, Mapping) and isinstance(rg.get("payload"), Mapping):
        if str(source) != str(rg["payload"].get("source") or ""):
            reasons.append("result_source_mismatch")
    unique = sorted(set(reasons))
    return {
        "status": "verified" if not unique else "unverified",
        "verified": not unique,
        "result": normalized,
        "reasons": unique,
    }


def _validate_lineage(
    prediction_id: str,
    refs: Sequence[Mapping[str, Any]],
    *,
    issued_dt: Optional[datetime],
    served_fp: str,
    snapshot_lookup,
    verify_hashes: bool = True,
) -> Tuple[bool, List[str]]:
    reasons: List[str] = []
    if not refs:
        return False, ["no_durable_lineage_references"]
    roles_present = {str(ref.get("role") or "") for ref in refs}
    missing_roles = [role for role in REQUIRED_LINEAGE_ROLES if role not in roles_present]
    if missing_roles:
        reasons.append("missing_roles:" + ",".join(missing_roles))
    for ref in refs:
        role = str(ref.get("role") or "")
        snap = snapshot_lookup(ref.get("snapshot_id"))
        if not snap.get("exists"):
            reasons.append(f"{role}:snapshot_missing")
            continue
        if str(snap.get("kind") or "") != str(ref.get("snapshot_kind") or ""):
            reasons.append(f"{role}:snapshot_kind_mismatch")
        captured = _parse_ts(ref.get("captured_at") or snap.get("created_at"))
        if issued_dt is None or captured is None or captured > issued_dt:
            reasons.append(f"{role}:snapshot_after_issue")
        if issued_dt is not None and ref.get("issued_at"):
            ref_issued = _parse_ts(ref.get("issued_at"))
            if ref_issued != issued_dt:
                reasons.append(f"{role}:issued_at_mismatch")
        if str(ref.get("model_fingerprint") or "") != served_fp:
            reasons.append(f"{role}:fingerprint_mismatch")
        declared = str(ref.get("payload_sha256") or "")
        actual = str(snap.get("payload_sha256") or "")
        if verify_hashes and (not declared or not actual or declared != actual):
            reasons.append(f"{role}:payload_hash_mismatch")
    unique = sorted(set(reasons))
    return not unique, unique


def _split_days(days: Sequence[str]) -> Dict[str, List[str]]:
    ordered = sorted(set(days))
    n = len(ordered)
    if n < 3:
        return {"train": [], "val": [], "holdout": []}
    n_train = min(n - 2, max(1, int(n * SPLIT_RATIOS["train"])))
    n_val = min(n - n_train - 1, max(1, int(n * SPLIT_RATIOS["val"])))
    n_hold = n - n_train - n_val
    return {
        "train": ordered[:n_train],
        "val": ordered[n_train:n_train + n_val],
        "holdout": ordered[n_train + n_val:n_train + n_val + n_hold],
    }


def _market_challengers(
    incumbent_families: Sequence[str],
    *,
    has_platt: bool,
) -> Tuple[List[str], Dict[str, str]]:
    """Return challenger ids and alias map; never duplicate incumbent family."""
    families = {str(f) for f in incumbent_families if f}
    challengers: List[str] = []
    aliases: Dict[str, str] = {}
    for cid in DIST_CANDIDATES:
        family = DIST_TO_SERVED_FAMILY[cid]
        if families and families == {family}:
            aliases[cid] = f"identico_al_vigente:{family}"
        else:
            challengers.append(cid)
    if has_platt:
        challengers.append("platt")
    return challengers, aliases


def _pending_cause_for_row(
    row: Mapping[str, Any],
    result_games: Mapping[str, Mapping[str, Any]],
) -> Tuple[str, str]:
    """Clasifica una oportunidad pendiente en causa primaria excluyente."""
    match_key = str(row.get("match_key") or "")
    rg = result_games.get(match_key)
    if rg is None:
        return "ausencia_evidencia", "sin_resultado_registrado_ni_evidencia_R8"
    state = str(rg.get("state") or "").strip().lower()
    reason = str(rg.get("reason") or "").strip()
    low = reason.lower()
    if state == "review":
        return "discrepancia", reason[:240] or "result_games_en_review"
    if any(tok in low for tok in ("no coincide", "contradic", "discrepan", "review")):
        return "discrepancia", reason[:240]
    if any(tok in low for tok in (
        "error", "exception", "timeout", "unavailable", "fallo", "failed", "http", "connection",
    )):
        return "error", reason[:240] or "error_consulta_proveedor"
    if any(tok in low for tok in (
        "falta", "sin evidencia", "sin resultado", "pendiente", "not_final", "no final",
        "aun no", "aún no", "no confirm", "proveedor", "incompleto",
    )):
        return "ausencia_evidencia", reason[:240] or "evidencia_final_ausente"
    if state == "confirmed":
        return "otra_causa", reason[:240] or "resultado_confirmado_no_aplicado"
    return "otra_causa", reason[:240] or f"result_games_estado_{state or 'desconocido'}"


def _event_state_at_cutoff(start_time: Any, now_dt: datetime) -> str:
    start_dt = _parse_ts(start_time)
    if start_dt is None:
        return "estado_desconocido"
    return "prepartido_al_corte" if start_dt > now_dt else "iniciado_o_posterior_sin_resultado_al_corte"


def _paired_contrast(
    rows: Sequence[Mapping[str, Any]],
    *,
    candidate_id: str,
    reference_id: str,
    value_fn,
    space: str,
    population_n: int,
    bootstrap_samples: int,
    seed: int,
    n_bins: int,
    m0_required: bool = False,
    market_style_filter: str = "all",
) -> Dict[str, Any]:
    pairs: List[Tuple[Mapping[str, Any], float, float]] = []
    for r in rows:
        cand = _prob(value_fn(r, candidate_id))
        ref = _prob(value_fn(r, reference_id))
        if cand is not None and ref is not None and r.get("y") in (0, 1, 0.0, 1.0):
            pairs.append((r, cand, ref))
    block: Dict[str, Any] = {
        "candidate_id": candidate_id,
        "reference_id": reference_id,
        "candidate_label": CANDIDATE_LABELS.get(candidate_id, candidate_id),
        "reference_label": CANDIDATE_LABELS.get(reference_id, reference_id),
        "space": space,
        "probability_space": PROBABILITY_SPACE,
        "comparison_label": COMPARISON_LABEL,
        "evidence_scope": "development_validation_only",
        "market_style_filter": market_style_filter,
        "m0_required_for_this_contrast": bool(m0_required),
        "used_for_final_promotion": False,
        "used_for_confirmatory_decision": False,
        "population_rows": population_n,
        "paired_n": len(pairs),
        "paired_clusters": len({str(r.get("match_key") or "") for r, _, _ in pairs if r.get("match_key")}),
        "coverage_pct": round(len(pairs) / population_n * 100.0, 2) if population_n else 0.0,
        "paired_differences": None,
        "candidate_metrics": None,
        "reference_metrics": None,
        "reason": None,
    }
    if not pairs:
        block["reason"] = "sin_filas_emparejadas_en_validacion"
        return block
    comp_rows = [
        {
            "match_key": r.get("match_key"),
            "match_day": r.get("match_day"),
            "y": float(r.get("y")),
            "probs": {"candidate": cand, "reference": ref},
        }
        for r, cand, ref in pairs
    ]
    diff = paired_loss_differences(
        comp_rows,
        candidate_key="candidate",
        incumbent_key="reference",
        bootstrap_samples=bootstrap_samples,
        seed=seed,
        confidence_levels=(VALIDATION_CONFIDENCE,),
    )
    block["paired_differences"] = diff
    block["candidate_metrics"] = probability_metrics(
        [cand for _, cand, _ in pairs], [float(r["y"]) for r, _, _ in pairs], n_bins=n_bins
    )
    block["reference_metrics"] = probability_metrics(
        [ref for _, _, ref in pairs], [float(r["y"]) for r, _, _ in pairs], n_bins=n_bins
    )
    return block


def _evaluate_non_m0_contrasts(
    market: str,
    eligible_rows: Sequence[Mapping[str, Any]],
    *,
    bootstrap_samples: int,
    seed: int,
    n_bins: int,
    split_days: Optional[Mapping[str, Sequence[str]]] = None,
    shared_days: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Contraste exploratorio de desarrollo/validación sin requisito M0 (v3).

    Usa la MISMA partición cronológica compartida que el contraste con M0 (no
    recalcula splits solo con sus días). Las métricas usan solo validación;
    holdout nunca se evalúa en desempeño. Platt exige ajuste previo con
    >= CALIBRATION_MIN_FIT_ROWS filas y ambas clases. Reporta contrastes con
    todas las filas y excluyendo market_style=one_sided.
    """
    rows = []
    for r in eligible_rows:
        local = dict(r)
        local["m0_valid"] = bool(r.get("m0_valid"))
        rows.append(local)
    days = sorted({str(r.get("match_day")) for r in rows if r.get("match_day")})
    if split_days is None:
        split_days = _split_days(list(shared_days or days))
    split_days = {name: list(split_days.get(name) or []) for name in ("train", "val", "holdout")}
    has_three_blocks = bool(split_days["train"] and split_days["val"] and split_days["holdout"])
    day_to_split = {day: name for name, values in split_days.items() for day in values}
    for r in rows:
        r["split"] = day_to_split.get(str(r.get("match_day") or ""), "unsplit")
    resolved = [r for r in rows if r.get("status") == "resolved"]
    val_res_all = [r for r in resolved if r.get("split") == "val"]
    val_res_excl_one_sided = [
        r for r in val_res_all if str(r.get("market_style") or "").strip().lower() != "one_sided"
    ]
    counts = {
        "eligible_rows": len(rows),
        "eligible_with_m0": sum(1 for r in rows if r.get("m0_valid")),
        "eligible_without_m0": sum(1 for r in rows if not r.get("m0_valid")),
        "resolved_rows": len(resolved),
        "resolved_with_m0": sum(1 for r in resolved if r.get("m0_valid")),
        "resolved_without_m0": sum(1 for r in resolved if not r.get("m0_valid")),
        "train_resolved_rows": sum(1 for r in resolved if r.get("split") == "train"),
        "validation_resolved_rows": len(val_res_all),
        "holdout_resolved_rows": sum(1 for r in resolved if r.get("split") == "holdout"),
        "validation_clusters": len({
            str(r.get("match_key") or "") for r in val_res_all if r.get("match_key")
        }),
        "validation_one_sided_rows": sum(
            1 for r in val_res_all if str(r.get("market_style") or "").strip().lower() == "one_sided"
        ),
        "validation_without_one_sided_rows": len(val_res_excl_one_sided),
        "validation_two_way_rows": sum(
            1 for r in val_res_all if str(r.get("market_style") or "").strip().lower() == "two_way"
        ),
        "match_days": len(days),
    }
    out: Dict[str, Any] = {
        "population": "eligible_sin_requisito_m0",
        "comparison_label": COMPARISON_LABEL,
        "evidence_scope": "development_validation_only",
        "m0_required": False,
        "holdout_consulted": False,
        "holdout_performance_computed": False,
        "units": "oportunidades canónicas diagnostic/prospective del fingerprint vigente",
        "counts": counts,
        "time_cuts": {
            "all_days": days,
            "shared_split_days": sorted(set(day_to_split)),
            **{name: {"days": list(split_days[name])} for name in ("train", "val", "holdout")},
        },
        "split_method": "shared_chronological_match_day_blocks_60_20_20",
        "aliases": {},
        "walk_forward_platt_fits": [],
        "contrasts": {},
        "contrasts_excluding_one_sided": {},
        "one_sided_sensitivity_note": (
            "Se reportan los mismos contrastes sin M0 con todas las filas elegibles de validación y excluyendo "
            "market_style=one_sided. En unilaterales el ancla es la implícita cruda sin margen conocido "
            "(observacional); su sesgo puede dominar served-current_stat, por lo que la diferencia entre ambos "
            "bloques debe interpretarse como sensibilidad exploratoria, no como evidencia confirmatoria."
        ),
        "status": "evidencia_insuficiente",
        "missing": [],
        "note": (
            "Contrastes exploratorios sin M0 para calibración/componentes/distribuciones crudas. No sustituyen la "
            "confirmación de un challenger final mezclado con M0; el holdout no se consulta ni evalúa en desempeño."
        ),
    }
    if not has_three_blocks:
        out["missing"].append(
            f"Jornadas elegibles suficientes para separar train/val/holdout (hay {len(set(shared_days or days))} "
            "jornada(s) compartidas; se requieren al menos 3 bloques cronológicos)."
        )
        return out
    train_res = [r for r in resolved if r.get("split") == "train"]
    val_res = val_res_all
    if not train_res or not val_res:
        out["missing"].append(
            "Resultados R8 verificados WON/LOST en train y validación para contrastes sin M0."
        )
        return out
    families = sorted({str(r.get("distribution")) for r in rows if r.get("distribution")})
    raw_challengers, raw_aliases = _market_challengers(families, has_platt=False)
    out["aliases"] = dict(raw_aliases)
    # Platt walk-forward: train + días de validación estrictamente anteriores al día evaluado.
    val_days = sorted({str(r["match_day"]) for r in val_res if r.get("match_day")})
    platt_by_id: Dict[str, float] = {}
    for day in val_days:
        fit_rows = [
            r for r in resolved
            if r.get("split") == "train"
            or (r.get("split") == "val" and str(r.get("match_day") or "") < day)
        ]
        if fit_rows:
            fit = fit_platt_calibrator(fit_rows, selection_split="val")
        else:
            fit = {
                "available": False, "reason": "no_prior_rows", "selection_split": "val",
                "n_fit": 0, "method": "platt_logistic_l2_v1",
            }
        out["walk_forward_platt_fits"].append({"day": day, **fit})
        if fit.get("available"):
            for r in val_res:
                if r.get("match_day") == day:
                    p_cal = apply_platt(fit, float(r["p_model"]))
                    if p_cal is not None:
                        platt_by_id[str(r.get("id"))] = p_cal

    def final_value(r: Mapping[str, Any], key: str) -> Optional[float]:
        if key == "served":
            return _prob(r.get("p_model"))
        if key == "current_stat":
            return _prob(r.get("p_stat_component"))
        if key == "platt":
            return platt_by_id.get(str(r.get("id")))
        return None

    def raw_value(r: Mapping[str, Any], key: str) -> Optional[float]:
        if key == "current_stat":
            return _prob(r.get("p_stat_component"))
        return _prob((r.get("raw_probs") or {}).get(key))

    def _build_contrasts(population_rows: Sequence[Mapping[str, Any]], filter_label: str) -> Dict[str, Any]:
        population_n = len(population_rows)
        blocks: Dict[str, Any] = {}
        blocks["served_vs_current_stat"] = _paired_contrast(
            population_rows,
            candidate_id="current_stat", reference_id="served",
            value_fn=final_value, space="final_condicional_no_push_sin_m0",
            population_n=population_n, bootstrap_samples=bootstrap_samples, seed=seed, n_bins=n_bins,
            m0_required=False, market_style_filter=filter_label,
        )
        blocks["served_vs_platt"] = _paired_contrast(
            population_rows,
            candidate_id="platt", reference_id="served",
            value_fn=final_value, space="final_condicional_no_push_calibracion_sin_m0",
            population_n=population_n, bootstrap_samples=bootstrap_samples, seed=seed, n_bins=n_bins,
            m0_required=False, market_style_filter=filter_label,
        )
        for cid in raw_challengers:
            blocks[f"raw_{cid}_vs_current_stat"] = _paired_contrast(
                population_rows,
                candidate_id=cid, reference_id="current_stat",
                value_fn=raw_value, space="componente_estadistico_crudo_sin_mezcla_m0",
                population_n=population_n, bootstrap_samples=bootstrap_samples, seed=seed, n_bins=n_bins,
                m0_required=False, market_style_filter=filter_label,
            )
        return blocks

    out["contrasts"] = _build_contrasts(val_res, "all")
    out["contrasts_excluding_one_sided"] = _build_contrasts(val_res_excl_one_sided, "excluding_one_sided")
    any_pairs = any((block.get("paired_n") or 0) > 0 for block in out["contrasts"].values())
    if any_pairs:
        out["status"] = "contrastes_sin_m0_disponibles"
    else:
        out["missing"].append(
            "Filas emparejadas con resultado en validación para contrastes sin M0 (componente estadístico/Platt)."
        )
    return out


def _holdout_performance_guard() -> bool:
    """Single guard for any holdout performance computation.

    Deliberately closed in Fase 19 cierre B: no holdout Brier/LogLoss/ECE/
    calibration/projection/pairwise metric may execute while this returns
    False. Keeping the guard centralized makes the closure auditable and
    leaves the integration point for a future, separately approved phase.
    """
    return bool(HOLDOUT_PERFORMANCE_ENABLED and CONFIRMATORY_EVALUATION_ENABLED)


def _rows_digest(rows: Sequence[Mapping[str, Any]]) -> str:
    """Stable digest of evaluated rows (identity/features/outcomes, no metrics)."""
    material = []
    for r in sorted(rows, key=lambda x: str(x.get("id"))):
        material.append({
            "id": r.get("id"),
            "market": r.get("market"),
            "match_key": r.get("match_key"),
            "match_day": r.get("match_day"),
            "match_style": r.get("market_style"),
            "side": r.get("side"),
            "line": r.get("line"),
            "issued_at": r.get("issued_at"),
            "start_time": r.get("start_time"),
            "model_fingerprint": r.get("model_fingerprint"),
            "model_version": r.get("model_version"),
            "p_model": r.get("p_model"),
            "m0": r.get("m0"),
            "m0_valid": r.get("m0_valid"),
            "projection": r.get("projection"),
            "std": r.get("std"),
            "stat_weight": r.get("stat_weight"),
            "odds": r.get("odds"),
            "result": r.get("result"),
            "result_source": r.get("result_source"),
            "y": r.get("y"),
            "status": r.get("status"),
            "split": r.get("split"),
        })
    return _sha256_json(material)


def archived_result_identity(
    *,
    policy_version: str,
    policy_definition_sha256: str,
    evaluator_code_sha256: str,
    served_model_fingerprint: str,
    effective_config_sha256: str,
    market: str,
    candidate_id: Optional[str],
    calibrator_parameters: Optional[Mapping[str, Any]],
    train_rows_digest: str,
    validation_rows_digest: str,
    holdout_rows_digest: str,
    seed: int,
    bootstrap_samples: int,
    n_bins: int,
    ece_bin_definition: str = ECE_BIN_DEFINITION,
) -> Dict[str, Any]:
    """Complete procedure identity for reusing an archived result.

    Any change in policy, evaluator, runtime/config, candidate, fitted
    parameters, train/validation/holdout digests, seed, resamples or bin
    definition changes the identity, invalidating reuse without making the
    same data eligible for a fresh consultation.
    """
    components = {
        "policy_version": str(policy_version),
        "policy_definition_sha256": str(policy_definition_sha256),
        "evaluator_code_sha256": str(evaluator_code_sha256),
        "served_model_fingerprint": str(served_model_fingerprint),
        "effective_config_sha256": str(effective_config_sha256),
        "market": str(market),
        "candidate_id": candidate_id,
        "calibrator_parameters": copy.deepcopy(dict(calibrator_parameters or {})),
        "train_rows_digest": str(train_rows_digest),
        "validation_rows_digest": str(validation_rows_digest),
        "holdout_rows_digest": str(holdout_rows_digest),
        "seed": int(seed),
        "bootstrap_samples": int(bootstrap_samples),
        "n_bins": int(n_bins),
        "ece_bin_definition": str(ece_bin_definition),
    }
    return {
        **components,
        "procedure_identity_sha256": _sha256_json(components),
        "reuse_rule": (
            "Un cambio en cualquier componente invalida la reutilización del resultado archivado; "
            "no permite volver a consultar los mismos datos como si fueran nuevos."
        ),
    }


def _empty_decision(
    market: str,
    status_code: str,
    *,
    reason_codes: Sequence[str],
    missing: Sequence[str],
    what_next: Sequence[str],
    incumbent_retained: bool = True,
    candidate_id: Optional[str] = None,
    evidence_summary: str,
) -> Dict[str, Any]:
    return {
        "market": market,
        "market_label": MARKET_LABELS_ES.get(market, market),
        "status": status_code,
        "status_label": STATUS_LABELS[status_code],
        "comparison_label": COMPARISON_LABEL,
        "evidence_scope": "development_exploratory_only",
        "confirmatory": False,
        "candidate_id": candidate_id,
        "candidate_label": CANDIDATE_LABELS.get(candidate_id) if candidate_id else None,
        "incumbent_retained": incumbent_retained,
        "promotion_eligible": False,
        "reason_codes": list(reason_codes),
        "missing": list(missing),
        "what_next": list(what_next),
        "summary": evidence_summary,
    }


def _evaluate_market(
    market: str,
    *,
    base_rows: List[Dict[str, Any]],
    funnel: Counter,
    candidate_rows_seen: int,
    served_fp: str,
    policy: Mapping[str, Any],
    bootstrap_samples: int,
    seed: int,
    n_bins: int,
    output_dir: Path,
    evaluation_code_sha: str,
    dataset_digest: str,
    run_id: str,
    now_iso: str,
    persist: bool = True,
    shared_split_days: Optional[Mapping[str, Sequence[str]]] = None,
    shared_days: Optional[Sequence[str]] = None,
    predictive_runtime: Optional[Mapping[str, Any]] = None,
    fingerprint_exclusions: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    # One chronological partition shared by every population/market. Never
    # recalculate splits from a candidate/population subset in v3.
    day_to_split: Dict[str, str] = {}
    if shared_split_days is not None:
        split_days = {name: list(shared_split_days.get(name) or []) for name in ("train", "val", "holdout")}
        day_to_split = {str(day): name for name, values in split_days.items() for day in values}
        all_days = sorted(set(str(d) for d in (shared_days or list(day_to_split.keys())) if d))
    else:
        days_here = sorted({str(r.get("match_day")) for r in base_rows if r.get("match_day")})
        split_days = _split_days(days_here)
        day_to_split = {day: name for name, values in split_days.items() for day in values}
        all_days = sorted(set(days_here))
    has_three_blocks = bool(split_days["train"] and split_days["val"] and split_days["holdout"])
    for row in base_rows:
        row["split"] = day_to_split.get(str(row.get("match_day") or ""), "unsplit")

    resolved_rows = [r for r in base_rows if r.get("status") == "resolved"]
    pending_rows = [r for r in base_rows if r.get("status") == "pending"]
    void_rows = [r for r in base_rows if r.get("status") == "push_void"]
    excluded_outcome_rows = [r for r in base_rows if r.get("status") == "excluded_result"]
    family_counts = Counter(str(r.get("distribution") or "unknown") for r in base_rows)
    most_common_families = sorted({r.get("distribution") for r in base_rows if r.get("distribution")})
    challengers_configured, aliases = _market_challengers(
        most_common_families, has_platt=True,
    )

    def split_counts(split_name: str) -> Dict[str, Any]:
        items = [r for r in base_rows if r.get("split") == split_name]
        resolved = [r for r in items if r.get("status") == "resolved"]
        clusters = len({r["match_key"] for r in resolved})
        return {
            "days": list(split_days.get(split_name, [])),
            "rows": len(items),
            "resolved_rows": len(resolved),
            "pending_rows": sum(1 for r in items if r.get("status") == "pending"),
            "push_void_rows": sum(1 for r in items if r.get("status") == "push_void"),
            "excluded_result_rows": sum(1 for r in items if r.get("status") == "excluded_result"),
            "resolved_match_clusters": clusters,
            "resolved_players": len({r.get("player_key") for r in resolved if r.get("player_key")}),
        }

    eligibility_summary = {
        "rows_seen_for_market": candidate_rows_seen,
        "funnel": dict(sorted(funnel.items())),
        "base_eligible_rows": len(base_rows),
        "resolved_rows": len(resolved_rows),
        "pending_rows": len(pending_rows),
        "push_void_rows": len(void_rows),
        "excluded_result_rows": len(excluded_outcome_rows),
        "lineage_invalid_rows": int(funnel.get("lineage_incomplete", 0)),
        "payload_integrity_invalid_rows": int(funnel.get("frozen_payload_integrity_mismatch", 0)),
        "incumbent_distribution_families": dict(sorted(family_counts.items())),
    }
    population_counts = Counter(r.get("population") for r in base_rows)
    split_summary = {name: split_counts(name) for name in ("train", "val", "holdout")}
    train_rows = [r for r in base_rows if r.get("split") == "train"]
    val_rows = [r for r in base_rows if r.get("split") == "val"]
    holdout_rows = [r for r in base_rows if r.get("split") == "holdout"]
    train_digest = _rows_digest(train_rows)
    validation_digest = _rows_digest(val_rows)
    holdout_digest = _rows_digest(holdout_rows)
    runtime = dict(predictive_runtime or {})
    common_entry: Dict[str, Any] = {
        "market": market,
        "market_label": MARKET_LABELS_ES.get(market, market),
        "comparison_label": COMPARISON_LABEL,
        "evidence_scope": "development_exploratory_only",
        "served_model": {
            "distribution_families_observed": dict(sorted(family_counts.items())),
            "probability_source": "predictions.p_model at issue (nunca recalculada para evaluar al vigente)",
            "market_blend": "log-odds con M0 Power no-vig usando payload.stat_weight",
            "active_weights_wired": False,
        },
        "aliases": aliases,
        "candidates_configured": list(DIST_CANDIDATES) + ["platt", "m0"],
        "candidates_challengers": list(challengers_configured),
        "eligibility": eligibility_summary,
        "population_counts": dict(sorted(population_counts.items())),
        "split_method": "shared_chronological_match_day_blocks_60_20_20",
        "splits": split_summary,
        "time_cuts": {
            "all_days": all_days,
            "shared_split_days": sorted(day_to_split),
            **{name: {"days": list(split_days[name])} for name in ("train", "val", "holdout")},
        },
        "lineage_validation": "structural+hash de snapshots pre-emisión; ver policy.lineage_policy",
        "holdout_state": {
            "consulted": False,
            "reused_archived_result": False,
            "window_key": None,
            "rows_digest": None,
            "consulted_at": None,
            "status": "reserved_not_consulted_performance_disabled",
            "performance_metrics_computed": False,
            "confirmatory_protocol_status": "blocked",
        },
        "calibration": {"platt_train_fit": None, "walk_forward_validation": [], "holdout_fit": None},
        "validation": {"candidates": {}, "comparison_label": COMPARISON_LABEL, "evidence_scope": "development_validation_only"},
        "holdout": {
            "evaluated": False,
            "selected_candidate": None,
            "paired": None,
            "performance_metrics_computed": False,
            "confirmation": {
                "confirmed": False,
                "status": "disabled",
                "reasons": ["evaluacion_confirmatoria_deshabilitada_en_cierre_b"],
            },
        },
        "metrics": {},
        "coverage_by_candidate": {},
        "exclusions": {},
        "projection_metrics": {},
        "market_component": {},
        "profitability_descriptive": {
            "computed": False,
            "flat_unit_roi_pct": None,
            "note": "Solo se reporta ROI descriptivo del vigente si hay cuotas reales y resultados R8; nunca se usa para seleccionar.",
        },
        "synthetic_lines_used_in_decision": False,
        "line_source": "real_market_lines_recorded_at_issue",
        "holdout_metrics_consulted_once": False,
        "holdout_performance_computed": False,
        "persist_requested": bool(persist),
        "fingerprint_exclusions": dict(fingerprint_exclusions or {}),
    }

    def _current_procedure_identity(candidate_id: Optional[str] = None,
                                   calibrator_parameters: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        return archived_result_identity(
            policy_version=str(policy.get("policy_version") or POLICY_VERSION),
            policy_definition_sha256=str(policy.get("policy_definition_sha256") or policy_definition_sha256()),
            evaluator_code_sha256=evaluation_code_sha,
            served_model_fingerprint=served_fp,
            effective_config_sha256=str(runtime.get("effective_config_sha256") or effective_config_sha256()),
            market=market,
            candidate_id=candidate_id,
            calibrator_parameters=calibrator_parameters,
            train_rows_digest=train_digest,
            validation_rows_digest=validation_digest,
            holdout_rows_digest=holdout_digest,
            seed=seed,
            bootstrap_samples=bootstrap_samples,
            n_bins=n_bins,
        )

    common_entry["procedure_identity"] = _current_procedure_identity()
    common_entry["rows_digests"] = {
        "train": train_digest,
        "validation": validation_digest,
        "holdout": holdout_digest,
    }

    def _finish_no_persist() -> Dict[str, Any]:
        # v3 never writes holdout ledgers/proposals in this block; keep persist
        # flag threading explicit for any future write path.
        return common_entry

    # Structural validity checks before declaring insufficient/invalid.
    if not base_rows:
        fp_ex = dict(fingerprint_exclusions or {})
        fp_ex_count = int(fp_ex.get("rows", 0))
        lineage_failures = int(funnel.get("lineage_incomplete", 0)) + int(funnel.get("frozen_payload_integrity_mismatch", 0))
        if candidate_rows_seen > 0 and lineage_failures > 0 and lineage_failures >= candidate_rows_seen:
            status = "comparacion_invalida_calidad_linaje"
            reason_codes = ["lineage_o_integridad_congelada_invalida_en_todas_las_filas"]
            missing = ["Linaje durable completo (snapshots pre-emisión, hashes y fingerprint) en las filas diagnostic/prospective"]
            what_next = ["Reparar o regenerar la procedencia/linaje de las filas antes de comparar modelos."]
            summary_text = (
                f"No se puede comparar {MARKET_LABELS_ES[market]}: las {candidate_rows_seen} filas candidatas "
                "tienen linaje o integridad de payload congelado inválidos."
            )
        else:
            status = "evidencia_insuficiente"
            reason_codes = ["sin_filas_elegibles_con_M0_y_linaje_para_decision"]
            if fp_ex_count > 0:
                reason_codes.append("filas_de_otros_fingerprints_excluidas")
            if funnel.get("m0_unavailable", 0) or funnel.get("one_sided_market_no_fair_price", 0):
                reason_codes.append("mercado_sin_par_over_under_valido_para_M0")
            if funnel.get("unverified_result_r8", 0):
                reason_codes.append("resultados_sin_verificacion_R8_suficiente")
            missing = ["Filas diagnostic/prospective del fingerprint vigente con M0 de dos lados, linaje verificado y (cuando existan) resultados R8 confirmados."]
            if fp_ex_count > 0:
                fp_map = fp_ex.get("by_fingerprint") or {}
                missing.append(
                    f"Filas de otros fingerprints excluidas por identidad (no son ausencia de datos): {fp_ex_count} "
                    f"en {len(fp_map)} fingerprint(s) distinto(s)."
                )
            if funnel.get("one_sided_market_no_fair_price", 0) or funnel.get("m0_unavailable", 0):
                missing.append(f"Pares Over/Under válidos para M0: {funnel.get('m0_unavailable', 0) + funnel.get('one_sided_market_no_fair_price', 0)} filas quedaron fuera por mercado unilateral/sin M0.")
            what_next = ["Acumular pares Over/Under reales con resultados finales R8 confirmados antes de decidir; usar runtime-root si se evalúan emisiones de otro fingerprint."]
            summary_text = (
                f"No hay población elegible suficiente para {MARKET_LABELS_ES[market]}: "
                f"{candidate_rows_seen} filas candidatas, 0 con todos los requisitos de mercado, linaje y resultado "
                f"(filas excluidas por fingerprint distinto: {fp_ex_count})."
            )
        decision = _empty_decision(
            market, status, reason_codes=reason_codes, missing=missing, what_next=what_next,
            incumbent_retained=True, evidence_summary=summary_text,
        )
        common_entry["decision"] = decision
        common_entry["promotion_proposal"] = {
            "status": "none",
            "eligible": False,
            "comparison_label": COMPARISON_LABEL,
            "note": "No hay propuesta: la decisión conserva el modelo vigente.",
        }
        common_entry["candidates_evaluated"] = []
        common_entry["summary_evidence"] = summary_text
        common_entry["evidence_state"] = {"has_metrics": False, "comparison_label": COMPARISON_LABEL}
        return _finish_no_persist()

    if not has_three_blocks:
        decision = _empty_decision(
            market, "evidencia_insuficiente",
            reason_codes=["no_hay_tres_bloques_cronologicos_de_jornadas"],
            missing=[f"Jornadas elegibles suficientes para separar la partición cronológica compartida train/val/holdout (hay {len(set(all_days))} jornada(s); se requieren al menos 3 bloques)."],
            what_next=["Acumular al menos tres jornadas elegibles con resultados R8 verificados para validación exploratoria; el holdout no se consulta."],
            evidence_summary=(
                f"Hay {len(base_rows)} filas elegibles de {MARKET_LABELS_ES[market]} en {len(set(all_days))} jornada(s), "
                "pero no se pueden formar tres bloques cronológicos compartidos; se conserva el modelo vigente."
            ),
        )
        common_entry["decision"] = decision
        common_entry["promotion_proposal"] = {"status": "none", "eligible": False, "comparison_label": COMPARISON_LABEL, "note": "Evidencia insuficiente."}
        common_entry["candidates_evaluated"] = []
        common_entry["summary_evidence"] = decision["summary"]
        common_entry["evidence_state"] = {"has_metrics": False, "comparison_label": COMPARISON_LABEL}
        return _finish_no_persist()

    # Candidate availability on base rows (inputs present) for coverage reporting.
    coverage_base = {
        "served": sum(1 for r in base_rows if _prob(r.get("p_model")) is not None),
        "m0": sum(1 for r in base_rows if _prob(r.get("m0")) is not None),
    }
    for cid in DIST_CANDIDATES:
        coverage_base[cid] = sum(
            1 for r in base_rows
            if r.get("inputs_available", {}).get("projection_std")
            and r.get("inputs_available", {}).get("stat_weight")
            and cid not in aliases
        )
    coverage_base["platt"] = coverage_base["served"]
    common_entry["coverage_by_candidate"]["base_rows"] = coverage_base

    train_resolved = [r for r in resolved_rows if r.get("split") == "train"]
    val_resolved = [r for r in resolved_rows if r.get("split") == "val"]
    holdout_resolved = [r for r in resolved_rows if r.get("split") == "holdout"]
    train_clusters = len({r["match_key"] for r in train_resolved})
    val_clusters = len({r["match_key"] for r in val_resolved})
    train_fit = fit_platt_calibrator(train_resolved, selection_split="train") if train_resolved else {
        "available": False, "reason": "no_train_resolved_rows", "selection_split": "train", "n_fit": 0,
        "method": "platt_logistic_l2_v1",
    }
    common_entry["calibration"]["platt_train_fit"] = train_fit

    # Pre-selection sufficiency: verified train and validation outcomes/clusters.
    if not train_resolved or train_clusters < 2:
        decision = _empty_decision(
            market, "evidencia_insuficiente",
            reason_codes=["train_sin_resultados_R8_suficientes_o_clusters"],
            missing=[f"Resultados R8 verificados en el bloque train con al menos 2 partidos (hay {len(train_resolved)} filas, {train_clusters} partidos)."],
            what_next=["Completar la verificación R8 de resultados en el bloque cronológico inicial."],
            evidence_summary=(
                f"El bloque train de {MARKET_LABELS_ES[market]} tiene {len(train_resolved)} resultados R8 en "
                f"{train_clusters} partidos; no alcanza para una comparación con incertidumbre."
            ),
        )
        common_entry["decision"] = decision
        common_entry["promotion_proposal"] = {"status": "none", "eligible": False, "comparison_label": COMPARISON_LABEL, "note": "Evidencia insuficiente."}
        common_entry["candidates_evaluated"] = []
        common_entry["summary_evidence"] = decision["summary"]
        common_entry["evidence_state"] = {"has_metrics": False, "comparison_label": COMPARISON_LABEL}
        return _finish_no_persist()
    if not val_resolved or val_clusters < 2:
        decision = _empty_decision(
            market, "evidencia_insuficiente",
            reason_codes=["validacion_sin_resultados_R8_suficientes_o_clusters"],
            missing=[f"Resultados R8 verificados en validación con al menos 2 partidos (hay {len(val_resolved)} filas, {val_clusters} partidos)."],
            what_next=["Esperar resultados R8 del bloque de validación; el holdout no se consulta."],
            evidence_summary=(
                f"La validación de {MARKET_LABELS_ES[market]} tiene {len(val_resolved)} resultados R8 en "
                f"{val_clusters} partidos; no se puede seleccionar con incertidumbre."
            ),
        )
        common_entry["decision"] = decision
        common_entry["promotion_proposal"] = {"status": "none", "eligible": False, "comparison_label": COMPARISON_LABEL, "note": "Evidencia insuficiente."}
        common_entry["candidates_evaluated"] = []
        common_entry["summary_evidence"] = decision["summary"]
        common_entry["evidence_state"] = {"has_metrics": False, "comparison_label": COMPARISON_LABEL}
        return _finish_no_persist()

    # Walk-forward Platt probabilities for validation: fit on strictly earlier days only.
    val_days_ordered = sorted({r["match_day"] for r in val_resolved})
    walk_forward_fits: List[Dict[str, Any]] = []
    for day in val_days_ordered:
        fit_rows = [r for r in resolved_rows if r["split"] == "train" or (r["split"] == "val" and str(r["match_day"]) < day)]
        fit = fit_platt_calibrator(fit_rows, selection_split="val") if fit_rows else {
            "available": False, "reason": "no_prior_rows", "selection_split": "val", "n_fit": 0,
            "method": "platt_logistic_l2_v1",
        }
        walk_forward_fits.append({"day": day, **fit})
        if fit.get("available"):
            for r in val_resolved:
                if r["match_day"] == day:
                    r["probs"]["platt"] = apply_platt(fit, r["p_model"])
    common_entry["calibration"]["walk_forward_validation"] = walk_forward_fits

    # Numeric candidate equivalence (two challengers with identical vectors).
    numeric_alias_reasons: Dict[str, str] = {}
    active_challengers = [c for c in challengers_configured if c not in aliases]
    for i, cand in enumerate(active_challengers):
        for prior in active_challengers[:i]:
            if prior in numeric_alias_reasons:
                continue
            pairs = [
                (r["probs"].get(cand), r["probs"].get(prior))
                for r in val_resolved
                if _prob(r["probs"].get(cand)) is not None and _prob(r["probs"].get(prior)) is not None
            ]
            if pairs and all(abs(a - b) <= 1e-12 for a, b in pairs):
                numeric_alias_reasons[cand] = f"identico_en_validacion_a:{prior}"
                break
    for cand, reason in numeric_alias_reasons.items():
        aliases[cand] = reason
    common_entry["aliases"] = aliases
    challengers = [c for c in active_challengers if c not in numeric_alias_reasons]

    # Validation metrics for incumbent + all configured candidates + references.
    all_metric_keys = ["served", "m0", "current_stat"] + list(DIST_CANDIDATES) + ["platt"]
    val_prob_metrics: Dict[str, Any] = {}
    val_candidate_results: Dict[str, Any] = {}
    for key in all_metric_keys:
        usable = [r for r in val_resolved if _prob(r["probs"].get(key)) is not None]
        probs = [float(r["probs"][key]) for r in usable]
        ys = [float(r["y"]) for r in usable]
        met = probability_metrics(probs, ys, n_bins=n_bins)
        val_prob_metrics[key] = {
            "n": len(usable),
            "metrics": met,
            "comparison_label": COMPARISON_LABEL,
            "is_challenger": key in challengers,
            "label": CANDIDATE_LABELS.get(key, key),
        }
    for cand in challengers:
        paired = [
            r for r in val_resolved
            if _prob(r["probs"].get(cand)) is not None and _prob(r["probs"].get("served")) is not None
        ]
        diff = paired_loss_differences(
            val_resolved, candidate_key=cand, incumbent_key="served",
            bootstrap_samples=bootstrap_samples, seed=seed,
            confidence_levels=(VALIDATION_CONFIDENCE,),
        )
        cand_probs = [float(r["probs"][cand]) for r in paired]
        inc_probs = [float(r["probs"]["served"]) for r in paired]
        ys = [float(r["y"]) for r in paired]
        cand_met = probability_metrics(cand_probs, ys, n_bins=n_bins)
        inc_met = probability_metrics(inc_probs, ys, n_bins=n_bins)
        brier_ci = (diff.get("brier_difference", {}).get("ci") or {}).get(f"{VALIDATION_CONFIDENCE:.6f}")
        ll_ci = (diff.get("log_loss_difference", {}).get("ci") or {}).get(f"{VALIDATION_CONFIDENCE:.6f}")
        ll_mean = diff.get("log_loss_difference", {}).get("mean")
        primary_ok = bool(brier_ci and brier_ci[1] < 0)
        safety_ll_ok = bool(ll_mean is not None and ll_mean <= 0 and ll_ci and ll_ci[1] <= 0.01)
        safety_ece_ok = bool(cand_met.get("ece") is not None and inc_met.get("ece") is not None and cand_met["ece"] <= inc_met["ece"] + 0.01)
        ci_available = bool(brier_ci and ll_ci)
        eligible = bool(cand_met["n"] > 0 and ci_available and primary_ok and safety_ll_ok and safety_ece_ok)
        reasons = []
        if not paired:
            reasons.append("sin_filas_emparejadas")
        if not ci_available:
            reasons.append("ic_no_calculable_menos_de_2_clusters")
        if ci_available and not primary_ok:
            reasons.append("brier_no_supera_ic95")
        if ci_available and not safety_ll_ok:
            reasons.append("log_loss_seguridad")
        if not safety_ece_ok:
            reasons.append("ece_seguridad")
        reasons.append("confirmacion_deshabilitada_hasta_simulacion_suficiencia")
        val_candidate_results[cand] = {
            "candidate": cand,
            "label": CANDIDATE_LABELS.get(cand, cand),
            "comparison_label": COMPARISON_LABEL,
            "evidence_scope": "development_validation_only",
            "paired_n": len(paired),
            "paired_clusters": len({r["match_key"] for r in paired}),
            "coverage_pct": round(len(paired) / len(val_resolved) * 100.0, 2) if val_resolved else 0.0,
            "metrics": cand_met,
            "incumbent_metrics_on_paired": inc_met,
            "paired_differences": diff,
            "selection_eligibility": {
                "eligible_for_exploratory_candidate": eligible,
                "eligible_for_holdout": False,
                "confirmatory_confirmation_enabled": False,
                "primary_brier_ci_upper_below_zero": primary_ok,
                "safety_log_loss_ok": safety_ll_ok,
                "safety_ece_ok": safety_ece_ok,
                "reasons": reasons,
            },
        }
    common_entry["validation"]["candidates"] = val_candidate_results
    common_entry["metrics"]["validation"] = val_prob_metrics
    common_entry["metrics"]["validation_projection"] = projection_metrics(val_resolved)
    if _holdout_performance_guard():
        # Guard deliberately closed in this block; only reachable if both
        # constants are explicitly enabled by a future approved phase.
        holdout_projection = projection_metrics(holdout_resolved)
    else:
        holdout_projection = {
            "status": "withheld",
            "metrics_computed": False,
            "reason": "holdout_performance_disabled_phase19_closure_b",
        }
    common_entry["projection_metrics"] = {
        "train": projection_metrics(train_resolved),
        "val": projection_metrics(val_resolved),
        "holdout": holdout_projection,
    }
    common_entry["metrics"]["validation_incumbent_components"] = {
        "served_vs_m0": paired_loss_differences(
            val_resolved, candidate_key="served", incumbent_key="m0",
            bootstrap_samples=bootstrap_samples, seed=seed,
        ),
        "current_stat_vs_m0": paired_loss_differences(
            val_resolved, candidate_key="current_stat", incumbent_key="m0",
            bootstrap_samples=bootstrap_samples, seed=seed,
        ),
        "served_vs_current_stat": paired_loss_differences(
            val_resolved, candidate_key="served", incumbent_key="current_stat",
            bootstrap_samples=bootstrap_samples, seed=seed,
        ),
    }
    stat_weights = [float(r["stat_weight"]) for r in base_rows if _finite(r.get("stat_weight")) is not None]
    market_vigs = [float(r["market_vig_pct"]) for r in base_rows if _finite(r.get("market_vig_pct")) is not None]
    common_entry["market_component"] = {
        "stat_weight_mean": _round(float(np.mean(stat_weights)), 4) if stat_weights else None,
        "stat_weight_min": _round(min(stat_weights), 4) if stat_weights else None,
        "stat_weight_max": _round(max(stat_weights), 4) if stat_weights else None,
        "market_vig_pct_mean": _round(float(np.mean(market_vigs)), 4) if market_vigs else None,
        "note": (
            "La probabilidad final mezcla el componente estadístico y M0; los componentes se comparan por separado "
            "para no atribuir al modelo deportivo una mejora procedente del precio de mercado."
        ),
        "component_metrics_validation": {
            "served": val_prob_metrics["served"]["metrics"],
            "current_stat": val_prob_metrics["current_stat"]["metrics"],
            "m0": val_prob_metrics["m0"]["metrics"],
        },
    }
    priced_roi = []
    for r in val_resolved:
        if _prob(r["probs"].get("served")) is None or r.get("y") not in (0.0, 1.0):
            continue
        odds = _finite(r.get("odds"))
        if odds is None or odds <= 1.0:
            continue
        priced_roi.append((float(odds) - 1.0) if float(r["y"]) == 1.0 else -1.0)
    common_entry["profitability_descriptive"] = {
        "computed": bool(priced_roi),
        "comparison_label": COMPARISON_LABEL,
        "n_priced": len(priced_roi),
        "flat_unit_roi_pct": round(float(np.mean(priced_roi)) * 100.0, 4) if priced_roi else None,
        "used_for_selection": False,
        "note": "Solo descriptivo sobre cuotas reales registradas al emitir; no demuestra rentabilidad ni participa en la decisión.",
    }

    # Exploratory challenger selection from validation only. Confirmation and
    # holdout performance remain disabled in this block.
    eligible_challengers = [
        c for c in challengers
        if val_candidate_results.get(c, {}).get("selection_eligibility", {}).get("eligible_for_exploratory_candidate")
    ]
    selected_candidate: Optional[str] = None
    if eligible_challengers:
        def _rank_key(cid: str):
            res = val_candidate_results[cid]
            return (
                res["paired_differences"]["brier_difference"]["mean"],
                res["paired_differences"]["log_loss_difference"]["mean"],
                cid,
            )
        selected_candidate = sorted(eligible_challengers, key=_rank_key)[0]
        decision = _empty_decision(
            market, "candidato_superior_validacion_exploratorio",
            reason_codes=[
                "mejor_challenger_exploratorio_en_validacion",
                "confirmacion_deshabilitada_hasta_simulacion_suficiencia",
                "holdout_no_consultado",
            ],
            missing=[
                "Simulación de suficiencia aprobada (estructura de clusters, cobertura, error tipo I y sensibilidad por jornada) para habilitar confirmación.",
                "Ventana confirmatoria operativa no bloqueada; el holdout no se consultó ni evaluó en desempeño.",
            ],
            what_next=[
                "Mantener el modelo vigente: el resultado es exploratorio y no autoriza promoción.",
                "Completar la simulación de suficiencia y, si corresponde, un protocolo confirmatorio activado explícitamente antes de consultar el holdout.",
            ],
            candidate_id=selected_candidate,
            incumbent_retained=True,
            evidence_summary=(
                f"En {MARKET_LABELS_ES[market]}, {CANDIDATE_LABELS.get(selected_candidate, selected_candidate)} obtuvo "
                "el mejor Brier pareado en validación bajo la partición cronológica compartida, pero la comparación es "
                "EXPLORATORIA: la confirmación está deshabilitada y el holdout no se consultó ni evaluó; se conserva el "
                "modelo vigente."
            ),
        )
        decision["comparison_label"] = COMPARISON_LABEL
        decision["evidence_scope"] = "development_exploratory_only"
        decision["exploratory_candidate_id"] = selected_candidate
        decision["confirmation"] = {
            "confirmed": False,
            "status": "disabled",
            "reasons": [
                "simulacion_suficiencia_no_disponible",
                "evaluacion_confirmatoria_deshabilitada_en_cierre_b",
                "holdout_no_consultado",
            ],
        }
        decision["holdout_consulted"] = False
        decision["validation_candidates_compared"] = list(challengers)
        calibrator_params = None
        if selected_candidate == "platt":
            calibrator_params = {
                "train_fit": train_fit,
                "walk_forward_validation": walk_forward_fits,
            }
        common_entry["procedure_identity"] = _current_procedure_identity(selected_candidate, calibrator_params)
        common_entry["decision"] = decision
        common_entry["candidates_evaluated"] = list(challengers)
        common_entry["promotion_proposal"] = {
            "status": "none",
            "eligible": False,
            "comparison_label": COMPARISON_LABEL,
            "policy_version": POLICY_VERSION,
            "market": market,
            "candidate_id": selected_candidate,
            "note": "Resultado exploratorio sin confirmación; no se registra propuesta ni se escribe ledger/registro.",
        }
        common_entry["summary_evidence"] = decision["summary"]
        common_entry["evidence_state"] = {
            "has_metrics": True,
            "comparison_label": COMPARISON_LABEL,
            "selected_exploratory_candidate": selected_candidate,
        }
        return _finish_no_persist()

    # No challenger passed exploratory validation criteria: classify as before.
    any_paired = any(
        val_candidate_results.get(c, {}).get("paired_n", 0) > 0
        for c in challengers
    )
    any_ci = any(
        bool(((val_candidate_results.get(c, {}).get("paired_differences") or {}).get("brier_difference", {}).get("ci")))
        for c in challengers
    )
    if not any_paired and challengers:
        decision = _empty_decision(
            market, "comparacion_invalida_calidad_linaje",
            reason_codes=["sin_cobertura_de_candidatos_alternativos_en_validacion"],
            missing=["Insumos congelados suficientes (projection/std/stat_weight/M0) para reconstruir candidatos en las filas emparejadas."],
            what_next=["Revisar payloads de emisión o linaje antes de repetir la evaluación."],
            evidence_summary=(
                f"No se pudo reconstruir ningún candidato alternativo emparejado para {MARKET_LABELS_ES[market]}."
            ),
        )
        common_entry["decision"] = decision
        common_entry["candidates_evaluated"] = []
        common_entry["promotion_proposal"] = {"status": "none", "eligible": False, "comparison_label": COMPARISON_LABEL, "note": "Comparación inválida."}
        common_entry["summary_evidence"] = decision["summary"]
        common_entry["evidence_state"] = {"has_metrics": True, "comparison_label": COMPARISON_LABEL}
        return _finish_no_persist()
    if not any_ci:
        decision = _empty_decision(
            market, "evidencia_insuficiente",
            reason_codes=["incertidumbre_no_calculable_en_validacion"],
            missing=["Al menos 2 partidos emparejados de validación para estimar incertidumbre bootstrap exploratoria."],
            what_next=["Acumular resultados R8 de más partidos en validación; no se consulta holdout."],
            evidence_summary=(
                f"La validación de {MARKET_LABELS_ES[market]} no permite estimar incertidumbre pareada con los datos disponibles."
            ),
        )
        common_entry["decision"] = decision
        common_entry["candidates_evaluated"] = []
        common_entry["promotion_proposal"] = {"status": "none", "eligible": False, "comparison_label": COMPARISON_LABEL, "note": "Evidencia insuficiente."}
        common_entry["summary_evidence"] = decision["summary"]
        common_entry["evidence_state"] = {"has_metrics": True, "comparison_label": COMPARISON_LABEL}
        return _finish_no_persist()
    decision = _empty_decision(
        market, "conservar_modelo_vigente",
        reason_codes=["ningun_candidato_supera_al_vigente_en_validacion_exploratoria"],
        missing=[],
        what_next=[
            "No hay base para cambiar el modelo de este mercado con la comparación exploratoria actual. "
            "Seguir acumulando resultados R8 de nuevas jornadas para futuras evaluaciones.",
        ],
        incumbent_retained=True,
        evidence_summary=(
            f"En {MARKET_LABELS_ES[market]}, ningún candidato disponible superó al vigente en validación "
            f"bajo la regla preregistrada (exploratorio; holdout no consultado); se conserva el modelo actual. "
            f"Alternativas comparadas: {', '.join(CANDIDATE_LABELS.get(c, c) for c in challengers)}."
        ),
    )
    decision["validation_candidates_compared"] = list(challengers)
    common_entry["decision"] = decision
    common_entry["candidates_evaluated"] = list(challengers)
    common_entry["promotion_proposal"] = {"status": "none", "eligible": False, "comparison_label": COMPARISON_LABEL, "note": "Se conserva el modelo vigente."}
    common_entry["summary_evidence"] = decision["summary"]
    common_entry["evidence_state"] = {"has_metrics": True, "comparison_label": COMPARISON_LABEL}
    return _finish_no_persist()


def _promotion_proposal(
    decision: Mapping[str, Any],
    market: str,
    run_id: str,
    served_fp: str,
    candidate_id: Optional[str],
    dataset_digest: str,
) -> Dict[str, Any]:
    status = str(decision.get("status") or "")
    if not CONFIRMATORY_EVALUATION_ENABLED:
        return {
            "status": "none",
            "eligible": False,
            "comparison_label": COMPARISON_LABEL,
            "policy_version": POLICY_VERSION,
            "market": market,
            "candidate_id": candidate_id,
            "note": "Confirmación deshabilitada en cierre B: no se registra propuesta de promoción.",
        }
    if status == "candidato_superior_validacion_pendiente_confirmacion":
        proposal_status = "pending_confirmation"
    elif status == "candidato_confirmado_evaluacion_reservada_elegible_promocion":
        proposal_status = "ready_for_separate_promotion"
    else:
        return {
            "status": "none",
            "eligible": False,
            "comparison_label": COMPARISON_LABEL,
            "policy_version": POLICY_VERSION,
            "market": market,
            "candidate_id": candidate_id,
            "note": "No se registra propuesta: la decisión no habilita promoción.",
        }
    proposal_core = {
        "policy_version": POLICY_VERSION,
        "market": market,
        "market_label": MARKET_LABELS_ES.get(market, market),
        "candidate_id": candidate_id,
        "candidate_label": CANDIDATE_LABELS.get(candidate_id),
        "served_model_fingerprint": served_fp,
        "dataset_digest": dataset_digest,
        "automatic_promotion": False,
        "changes_served_model": False,
        "changes_active_weights": False,
        "changes_trial": False,
        "requires": list(selection_policy()["promotion"]["requires"]),
    }
    proposal_id = "mp-" + _sha256_json({**proposal_core, "status": proposal_status})[:16]
    return {
        "proposal_id": proposal_id,
        "status": proposal_status,
        "eligible": proposal_status == "ready_for_separate_promotion",
        "run_id": run_id,
        **proposal_core,
        "note": (
            "Propuesta local registrada; no modifica pesos, modelo servido, active_weights, trial ni apuestas. "
            "Cualquier promoción posterior exige flujo explícito, versionado y compatible con el ciclo de vida del experimento."
        ),
    }


def _load_json_file(path: Path, default: Any) -> Any:
    try:
        if not path.exists():
            return default
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _upsert_promotion_registry(output_dir: Path, proposal: Mapping[str, Any], *, market: str, created_at: str) -> None:
    if not proposal or proposal.get("status") == "none":
        return
    path = output_dir / PROMOTION_REGISTRY_FILENAME
    registry = _load_json_file(path, default={"schema_version": "market_selection_promotion_registry_v2", "proposals": []})
    if not isinstance(registry.get("proposals"), list):
        registry = {"schema_version": "market_selection_promotion_registry_v2", "proposals": []}
    proposal_id = str(proposal.get("proposal_id") or "")
    if not proposal_id:
        return
    updated = False
    for idx, item in enumerate(registry["proposals"]):
        if isinstance(item, dict) and str(item.get("proposal_id")) == proposal_id:
            registry["proposals"][idx] = {**item, "last_seen_at": created_at, "artifact_run_id": proposal.get("run_id")}
            updated = True
            break
    if not updated:
        registry["proposals"].append({
            "proposal_id": proposal_id,
            "market": market,
            "status": proposal.get("status"),
            "candidate_id": proposal.get("candidate_id"),
            "policy_version": POLICY_VERSION,
            "served_model_fingerprint": proposal.get("served_model_fingerprint"),
            "dataset_digest": proposal.get("dataset_digest"),
            "first_seen_at": created_at,
            "last_seen_at": created_at,
            "artifact_run_id": proposal.get("run_id"),
            "note": proposal.get("note"),
        })
    _write_json_atomic(path, registry)


# ---------------------------------------------------------------------------
# Holdout consumption recovery, confirmatory protocol (prepared + blocked)
# and consistent copy helper (SQLite backup API)
# ---------------------------------------------------------------------------

def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _iso_days_between(start_day: Any, end_day: Any) -> Optional[List[str]]:
    try:
        start = datetime.fromisoformat(str(start_day)).date()
        end = datetime.fromisoformat(str(end_day)).date()
    except (TypeError, ValueError):
        return None
    if end < start:
        return None
    span = (end - start).days
    if span > 3700:
        return None
    return [(start.fromordinal(start.toordinal() + i)).isoformat() for i in range(span + 1)]


def _extract_dates_from_entry(entry: Mapping[str, Any]) -> List[str]:
    explicit = entry.get("holdout_days")
    if isinstance(explicit, list):
        return sorted({str(d) for d in explicit if d})
    for key in ("consumed_dates", "dates", "holdout_dates"):
        val = entry.get(key)
        if isinstance(val, list):
            return sorted({str(d) for d in val if d})
    if entry.get("window_start_day") and entry.get("window_end_day"):
        days = _iso_days_between(entry.get("window_start_day"), entry.get("window_end_day"))
        if days is not None:
            return days
    for container_key in ("split_dates", "time_cuts"):
        cont = entry.get(container_key)
        if isinstance(cont, Mapping):
            hold = cont.get("holdout")
            if isinstance(hold, Mapping):
                days = hold.get("days")
                if isinstance(days, list):
                    return sorted({str(d) for d in days if d})
            elif isinstance(hold, list):
                return sorted({str(d) for d in hold if d})
    return []


def _artifact_index(output_dir: Path) -> List[Dict[str, Any]]:
    paths: List[Path] = []
    latest = output_dir / "latest.json"
    if latest.is_file():
        paths.append(latest)
    runs_dir = output_dir / "runs"
    if runs_dir.is_dir():
        paths.extend(sorted(runs_dir.glob("*.json")))
    entries: List[Dict[str, Any]] = []
    for path in paths:
        obj = _load_json_file(path, default=None)
        if not isinstance(obj, dict):
            continue
        policy_version = str((obj.get("policy") or {}).get("policy_version") or (obj.get("summary") or {}).get("policy_version") or "")
        schema = str(obj.get("artifact_schema_version") or "")
        identity = obj.get("identity") if isinstance(obj.get("identity"), dict) else {}
        served_fp = str(identity.get("served_model_fingerprint") or (obj.get("summary") or {}).get("served_model_fingerprint") or "")
        markets_obj = obj.get("markets") if isinstance(obj.get("markets"), dict) else {}
        summary_markets = ((obj.get("summary") or {}).get("markets") or []) if isinstance(obj.get("summary"), dict) else []
        summary_by_market = {str(m.get("market")): m for m in summary_markets if isinstance(m, dict)}
        for market_code, market_entry in markets_obj.items():
            if not isinstance(market_entry, dict):
                continue
            summary_entry = summary_by_market.get(str(market_code)) or {}
            time_cuts = market_entry.get("time_cuts") or summary_entry.get("time_cuts") or {}
            split_days: Dict[str, List[str]] = {}
            for name in ("train", "val", "holdout"):
                node = time_cuts.get(name)
                if isinstance(node, dict) and isinstance(node.get("days"), list):
                    split_days[name] = [str(d) for d in node["days"] if d]
                elif isinstance(node, list):
                    split_days[name] = [str(d) for d in node if d]
            holdout_state = market_entry.get("holdout_state") or summary_entry.get("holdout_state") or {}
            procedure_identity = market_entry.get("procedure_identity") or {}
            entries.append({
                "artifact_file": path.name,
                "artifact_schema_version": schema,
                "policy_version": policy_version,
                "run_id": str(obj.get("run_id") or ""),
                "generated_at_utc": str(obj.get("generated_at_utc") or ""),
                "served_fingerprint": served_fp,
                "market": str(market_code),
                "split_days": split_days,
                "holdout_days": list(split_days.get("holdout") or []),
                "window_key": str(holdout_state.get("window_key") or ""),
                "rows_digest": str(holdout_state.get("rows_digest") or procedure_identity.get("holdout_rows_digest") or ""),
                "consulted": bool(holdout_state.get("consulted")),
                "consulted_at": holdout_state.get("consulted_at"),
            })
    return entries


def recover_holdout_consumptions(output_dir: str | Path) -> Dict[str, Any]:
    """Read-only recovery of v1/v2/v3 holdout consumptions from ledgers+artifacts.

    Ledger window keys are hashes and older ledgers store no dates, so dates
    are recovered only when an explicit field or a matching artifact exposes
    them. Entries whose dates/scope cannot be reconstructed are marked
    ``indeterminate`` (never treated as zero consultations) and block any
    confirmatory window.
    """
    out_dir = Path(output_dir)
    artifacts = _artifact_index(out_dir)
    by_window: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    by_rows_digest: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for art in artifacts:
        if art.get("window_key"):
            by_window[str(art["window_key"])].append(art)
        if art.get("rows_digest"):
            by_rows_digest[str(art["rows_digest"])].append(art)

    ledger_specs = (
        ("v1", out_dir / LEGACY_HOLDOUT_LEDGER_FILENAME),
        ("v2", out_dir / PREVIOUS_HOLDOUT_LEDGER_FILENAME),
        ("v3", out_dir / HOLDOUT_LEDGER_FILENAME),
    )
    recovered: List[Dict[str, Any]] = []
    indeterminate: List[Dict[str, Any]] = []
    ledger_info: Dict[str, Any] = {}
    for version, path in ledger_specs:
        info: Dict[str, Any] = {
            "version": version,
            "filename": path.name,
            "present": bool(path.exists()),
            "consulted_entries": 0,
            "status": "absent",
            "preserved_read_only": True,
        }
        if not path.exists():
            ledger_info[version] = info
            continue
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            info["status"] = "unreadable"
            indeterminate.append({
                "ledger_version": version,
                "ledger_filename": path.name,
                "entry_key": "<unreadable>",
                "reason": "ledger_unreadable_or_invalid_json",
            })
            ledger_info[version] = info
            continue
        consulted = obj.get("consulted") if isinstance(obj, dict) else None
        if not isinstance(consulted, dict):
            info["status"] = "invalid_structure"
            indeterminate.append({
                "ledger_version": version,
                "ledger_filename": path.name,
                "entry_key": "<missing_consulted_mapping>",
                "reason": "ledger_consulted_mapping_missing",
            })
            ledger_info[version] = info
            continue
        info["consulted_entries"] = len(consulted)
        info["status"] = "read_ok"
        info["schema_version"] = obj.get("schema_version") if isinstance(obj, dict) else None
        for entry_key, entry in consulted.items():
            entry = entry if isinstance(entry, dict) else {}
            explicit_dates = _extract_dates_from_entry(entry)
            rec_window_key = str(entry.get("window_key") or entry_key)
            rec_rows_digest = str(entry.get("rows_digest") or "")
            matches: List[Dict[str, Any]] = []
            seen_match_keys = set()
            for art in by_window.get(rec_window_key, []) + (by_rows_digest.get(rec_rows_digest, []) if rec_rows_digest else []):
                mk = (art.get("artifact_file"), art.get("market"), tuple(art.get("holdout_days") or []))
                if mk not in seen_match_keys:
                    seen_match_keys.add(mk)
                    matches.append(art)
            matches_with_dates = [m for m in matches if m.get("holdout_days")]
            if explicit_dates:
                dates = explicit_dates
                match_basis = "explicit_dates_in_ledger_entry"
                matched_artifacts = []
                market = entry.get("market")
                policy_version = entry.get("policy_version")
                served_fp = entry.get("served_model_fingerprint") or entry.get("served_fingerprint")
            elif matches_with_dates:
                dates = sorted({d for m in matches_with_dates for d in (m.get("holdout_days") or [])})
                match_basis = "matched_artifact_window_key_or_rows_digest"
                matched_artifacts = [str(m.get("artifact_file")) for m in matches_with_dates]
                markets_found = sorted({str(m.get("market")) for m in matches_with_dates if m.get("market")})
                market = markets_found[0] if len(markets_found) == 1 else ",".join(markets_found)
                policies = sorted({str(m.get("policy_version")) for m in matches_with_dates if m.get("policy_version")})
                policy_version = policies[0] if len(policies) == 1 else ",".join(policies)
                fps = sorted({str(m.get("served_fingerprint")) for m in matches_with_dates if m.get("served_fingerprint")})
                served_fp = fps[0] if len(fps) == 1 else ",".join(fps)
            else:
                reason = (
                    "hash_key_no_matching_artifact_with_split_dates"
                    if (not matches) else "matching_artifact_without_holdout_dates"
                )
                indeterminate.append({
                    "ledger_version": version,
                    "ledger_filename": path.name,
                    "entry_key": rec_window_key,
                    "entry_key_prefix": rec_window_key[:16],
                    "consulted_at": entry.get("consulted_at"),
                    "rows_digest_prefix": rec_rows_digest[:16] if rec_rows_digest else None,
                    "reason": reason,
                })
                continue
            recovered.append({
                "ledger_version": version,
                "ledger_filename": path.name,
                "entry_key": rec_window_key,
                "consulted_at": entry.get("consulted_at"),
                "rows_digest": rec_rows_digest or None,
                "market": market,
                "policy_version": policy_version,
                "served_fingerprint": served_fp,
                "dates": dates,
                "date_range": {"start_day": dates[0], "end_day": dates[-1]} if dates else None,
                "match_basis": match_basis,
                "matched_artifacts": matched_artifacts,
            })
        ledger_info[version] = info

    # Artifacts can also evidence a consultation even if the ledger file is
    # missing; never treat that incomplete history as zero consultations.
    known_consumption_keys = {str(rec.get("entry_key")) for rec in recovered if rec.get("entry_key")}
    known_rows_digests = {str(rec.get("rows_digest")) for rec in recovered if rec.get("rows_digest")}
    known_ind_keys = {str(ind.get("entry_key")) for ind in indeterminate if ind.get("entry_key")}
    for art in artifacts:
        if not art.get("consulted"):
            continue
        art_key = str(art.get("window_key") or "")
        art_rows = str(art.get("rows_digest") or "")
        if (art_key and (art_key in known_consumption_keys or art_key in known_ind_keys)) or (
            art_rows and art_rows in known_rows_digests
        ):
            continue
        if art.get("holdout_days"):
            recovered.append({
                "ledger_version": "artifact",
                "ledger_filename": art.get("artifact_file"),
                "entry_key": art_key or f"artifact:{art.get('artifact_file')}:{art.get('market')}",
                "consulted_at": art.get("consulted_at"),
                "rows_digest": art_rows or None,
                "market": art.get("market"),
                "policy_version": art.get("policy_version"),
                "served_fingerprint": art.get("served_fingerprint"),
                "dates": sorted(art["holdout_days"]),
                "date_range": {"start_day": min(art["holdout_days"]), "end_day": max(art["holdout_days"])},
                "match_basis": "artifact_holdout_state_consulted_true",
                "matched_artifacts": [str(art.get("artifact_file"))],
            })
            if art_key:
                known_consumption_keys.add(art_key)
            if art_rows:
                known_rows_digests.add(art_rows)
        else:
            indeterminate.append({
                "ledger_version": "artifact",
                "ledger_filename": art.get("artifact_file"),
                "entry_key": art_key or f"artifact:{art.get('artifact_file')}:{art.get('market')}",
                "entry_key_prefix": (art_key or str(art.get("artifact_file") or ""))[:16],
                "consulted_at": art.get("consulted_at"),
                "rows_digest_prefix": art_rows[:16] if art_rows else None,
                "reason": "artifact_reports_consulted_holdout_without_split_dates",
            })

    consumed_dates = sorted({d for rec in recovered for d in (rec.get("dates") or [])})
    return {
        "schema_version": "holdout_consumption_recovery_v1",
        "output_dir_files_read_only": True,
        "ledgers": ledger_info,
        "artifacts_indexed": len(artifacts),
        "total_consumptions": len(recovered) + len(indeterminate),
        "recovered_count": len(recovered),
        "indeterminate_count": len(indeterminate),
        "recovered": recovered,
        "indeterminate": indeterminate,
        "consumed_dates": consumed_dates,
        "has_indeterminate": bool(indeterminate),
        "blocking_reasons": (
            ["consumo_holdout_indeterminado_presente"] if indeterminate else []
        ),
        "note": (
            "Lectura solo-lectura de ledgers v1/v2/v3 y artefactos runs/latest; ningún ledger se modifica. "
            "Un historial con entradas indeterminadas no equivale a cero consultas y bloquea la reutilización "
            "confirmatoria de la población potencialmente afectada."
        ),
    }


def _window_dates_list(window_start_day: Any, window_end_day: Any) -> Optional[List[str]]:
    return _iso_days_between(window_start_day, window_end_day)


def confirmatory_window_status(
    *,
    window_start_day: Optional[str],
    window_end_day: Optional[str],
    recovery: Mapping[str, Any],
    policy_version: str = POLICY_VERSION,
    candidate_id: Optional[str] = None,
    predictor_fingerprint: Optional[str] = None,
    preconditions: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Assess a prospective confirmatory window without consulting any data.

    Consumption identity is independent of policy/candidate/predictor: changing
    them never clears an observed window. The window is built to be finite,
    with immutable start/end dates and no growth when new days arrive; in this
    block it is always BLOCKED/NOT OPERATIONAL.
    """
    pre = dict(preconditions or {})
    dates = _window_dates_list(window_start_day, window_end_day) if window_start_day and window_end_day else None
    consumed_dates = set(str(d) for d in (recovery.get("consumed_dates") or []))
    overlap = sorted(set(dates) & consumed_dates) if dates else []
    blocked: List[str] = ["evaluacion_confirmatoria_deshabilitada_en_cierre_b"]
    if not CONFIRMATORY_SUFFICIENCY_SIMULATION_AVAILABLE or not pre.get("sufficiency_simulation_completed"):
        blocked.append("simulacion_suficiencia_no_disponible")
    if not pre.get("baseline_compatible_and_rebaselined"):
        blocked.append("rebaseline_explicito_no_realizado")
    if not pre.get("prospective_trial_active"):
        blocked.append("activacion_explicita_trial_no_realizada")
    if not dates:
        blocked.append("fechas_de_ventana_no_fijadas")
    if dates and overlap:
        blocked.append("ventana_se_solapa_con_fechas_consumidas")
    if int(recovery.get("indeterminate_count") or 0) > 0:
        blocked.append("consumo_holdout_indeterminado_presente_bloquea_reutilizacion_confirmatoria")
    if not dates:
        window_key = None
    else:
        # Key deliberately omits policy/candidate/predictor so changing any of
        # them cannot reopen the same consumed calendar window.
        window_key = _sha256_json({
            "scope": "market_selection_props_v1",
            "start_day": dates[0],
            "end_day": dates[-1],
            "dates": dates,
        })
    return {
        "comparison_label": COMPARISON_LABEL,
        "status": "blocked",
        "operational": False,
        "started": False,
        "window_frozen": False,
        "start_day": dates[0] if dates else None,
        "end_day": dates[-1] if dates else None,
        "window_dates": dates or [],
        "window_key_independent_of_candidate_and_predictor": window_key,
        "policy_version_metadata": str(policy_version),
        "candidate_id_metadata": candidate_id,
        "predictor_fingerprint_metadata": predictor_fingerprint,
        "blocked_reasons": sorted(set(blocked)),
        "overlap_with_consumed_dates": overlap,
        "consumed_dates_count": len(consumed_dates),
        "indeterminate_consumptions_count": int(recovery.get("indeterminate_count") or 0),
        "single_consultation": True,
        "immutable_dates": True,
        "no_growth_with_new_data": True,
        "alpha_control": {
            "method": "bonferroni_fixed_max_windows",
            "family_alpha": HOLDOUT_FAMILY_ALPHA,
            "markets": HOLDOUT_MARKET_COUNT,
            "max_confirmatory_windows": MAX_CONFIRMATORY_WINDOWS,
            "alpha_per_market_window": ALPHA_PER_MARKET_WINDOW,
            "bootstrap_confidence_two_sided": CONFIRMATORY_BOOTSTRAP_CONFIDENCE,
            "justification": (
                "Ventanas disjuntas planificadas de antemano comparten el presupuesto FWER; Bonferroni entre "
                "mercados y ventanas evita inflación por consultas sucesivas u optional stopping. No se reasigna "
                "alfa ni se abre una ventana nueva por cambiar política, candidato o predictor."
            ),
        },
    }


def build_confirmatory_protocol(
    output_dir: str | Path,
    *,
    policy_version: str = POLICY_VERSION,
    window_start_day: Optional[str] = None,
    window_end_day: Optional[str] = None,
    dataset_days: Optional[Sequence[str]] = None,
    candidate_id: Optional[str] = None,
    predictor_fingerprint: Optional[str] = None,
    preconditions: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    recovery = recover_holdout_consumptions(output_dir)
    window = confirmatory_window_status(
        window_start_day=window_start_day,
        window_end_day=window_end_day,
        recovery=recovery,
        policy_version=policy_version,
        candidate_id=candidate_id,
        predictor_fingerprint=predictor_fingerprint,
        preconditions=preconditions,
    )
    blocked = sorted(set(window["blocked_reasons"] + [
        "ventana_confirmatoria_no_fijada_ni_operativa_en_este_bloque",
    ]))
    public_recovery = {
        "schema_version": recovery.get("schema_version"),
        "artifacts_indexed": recovery.get("artifacts_indexed"),
        "ledgers": recovery.get("ledgers"),
        "total_consumptions": recovery.get("total_consumptions"),
        "recovered_count": recovery.get("recovered_count"),
        "indeterminate_count": recovery.get("indeterminate_count"),
        "consumed_dates": recovery.get("consumed_dates"),
        "recovered": [
            {k: rec.get(k) for k in ("ledger_version", "ledger_filename", "market", "policy_version", "dates", "match_basis", "consulted_at")}
            for rec in recovery.get("recovered", [])
        ],
        "indeterminate": [
            {k: ind.get(k) for k in ("ledger_version", "ledger_filename", "entry_key_prefix", "consulted_at", "reason")}
            for ind in recovery.get("indeterminate", [])
        ],
        "note": recovery.get("note"),
    }
    return {
        "protocol_version": "market_selection_confirmatory_protocol_v3",
        "comparison_label": COMPARISON_LABEL,
        "status": "blocked",
        "operational": False,
        "started": False,
        "window_frozen": False,
        "window": window,
        "blocked_reasons": blocked,
        "dataset_days_count": len(set(str(d) for d in (dataset_days or []) if d)),
        "dataset_days_outside_window_never_added": True,
        "consumption_recovery": public_recovery,
        "alpha_policy": window["alpha_control"],
        "note": (
            "Protocolo preparado y BLOQUEADO: no se declara iniciado ningún experimento ni ventana confirmatoria "
            "operativa; el holdout no se consulta ni evalúa en desempeño en este bloque."
        ),
    }


def create_consistent_copy(
    source_db: str | Path,
    output_dir: str | Path,
    *,
    now: Optional[datetime] = None,
) -> Tuple[Path, Dict[str, Any], Path]:
    """Create a consistent SQLite copy with backup API + metadata (same as wrapper)."""
    src_path = Path(source_db).resolve()
    if not src_path.exists():
        raise FileNotFoundError(f"SQLite no encontrado: {src_path}")
    copies_dir = Path(output_dir).resolve() / "copies"
    copies_dir.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(f"file:{quote(src_path.as_posix(), safe='/:')}?mode=ro", uri=True)
    dst_path = None
    dst = None
    try:
        backup_started = datetime.now(timezone.utc)
        stamp = backup_started.strftime("%Y%m%dT%H%M%SZ")
        candidate = copies_dir / f"nba_quant_v3_consistent_copy_{stamp}.sqlite"
        suffix = 1
        while candidate.exists():
            candidate = copies_dir / f"nba_quant_v3_consistent_copy_{stamp}_{suffix}.sqlite"
            suffix += 1
        dst_path = candidate
        dst = sqlite3.connect(str(dst_path))
        src.backup(dst, pages=-1, sleep=0.1)
        dst.commit()
        integrity = str(dst.execute("PRAGMA integrity_check").fetchone()[0])
        journal_mode = str(dst.execute("PRAGMA journal_mode").fetchone()[0])
        page_count = int(dst.execute("PRAGMA page_count").fetchone()[0])
    finally:
        if dst is not None:
            dst.close()
        src.close()
    created = datetime.now(timezone.utc)
    meta = {
        "kind": "sqlite3_backup_api_consistent_copy",
        "sqlite_backup_api": True,
        "created_at_utc": created.isoformat(),
        "backup_started_at_utc": backup_started.isoformat(),
        "sha256": _sha256_file(dst_path),
        "size_bytes": int(dst_path.stat().st_size),
        "integrity_check": integrity,
        "journal_mode": journal_mode,
        "page_count": page_count,
        "source_filename": src_path.name,
        "copy_filename": dst_path.name,
        "note": (
            "Copia consistente creada con la API de backup de SQLite; el hash de la base activa "
            "no se asume constante."
        ),
    }
    meta_path = dst_path.with_suffix(".metadata.json")
    _write_json_atomic(meta_path, meta)
    return dst_path, meta, meta_path


# ---------------------------------------------------------------------------
# Population/database orchestration
# ---------------------------------------------------------------------------

def _load_prediction_rows(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    cols = _table_columns(conn, "predictions")
    rcols = _table_columns(conn, "prediction_results")
    has_results = _table_exists(conn, "prediction_results") and "prediction_id" in rcols
    select = [
        "p.id", "p.issued_at", "p.start_time", "p.model_version", "p.model_fingerprint",
        "p.outcome_key", "p.match_key", "p.player_key", "p.market", "p.side", "p.line",
        "p.bookmaker", "p.odds", "p.p_model", "p.p_market", "p.p_push", "p.eligible",
    ]
    if "data_snapshot_id" in cols:
        select.append("p.data_snapshot_id")
    else:
        select.append("NULL AS data_snapshot_id")
    if "experiment_id" in cols:
        select.append("p.experiment_id")
    else:
        select.append("NULL AS experiment_id")
    if has_results:
        select.extend([
            "r.actual_value AS actual_value", "r.result AS result",
            "r.settled_at AS settled_at",
            ("r.source AS result_source" if "source" in rcols else "NULL AS result_source"),
        ])
        sql = (
            "SELECT " + ", ".join(select) + " FROM predictions p "
            "LEFT JOIN prediction_results r ON r.prediction_id=p.id ORDER BY p.issued_at, p.id"
        )
    else:
        select.extend([
            "NULL AS actual_value", "NULL AS result", "NULL AS settled_at",
            "NULL AS result_source",
        ])
        sql = "SELECT " + ", ".join(select) + " FROM predictions p ORDER BY p.issued_at, p.id"
    return [dict(r) for r in conn.execute(sql).fetchall()]


def _fetch_payloads(conn: sqlite3.Connection, ids: Sequence[str]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    chunk_size = 400
    for i in range(0, len(ids), chunk_size):
        chunk = list(ids[i:i + chunk_size])
        if not chunk:
            continue
        placeholders = ",".join("?" for _ in chunk)
        for row in conn.execute(
            f"SELECT id, payload_json FROM predictions WHERE id IN ({placeholders})", chunk
        ).fetchall():
            out[str(row["id"])] = str(row["payload_json"] or "")
    return out


def _fetch_lineage(conn: sqlite3.Connection, ids: Sequence[str]) -> Dict[str, List[Dict[str, Any]]]:
    out: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    if not _table_exists(conn, "prediction_lineage"):
        return {}
    chunk_size = 400
    for i in range(0, len(ids), chunk_size):
        chunk = list(ids[i:i + chunk_size])
        if not chunk:
            continue
        placeholders = ",".join("?" for _ in chunk)
        for row in conn.execute(
            f"""SELECT prediction_id, snapshot_id, role, snapshot_kind, provider, captured_at,
                       issued_at, transformation, model_fingerprint, payload_sha256, metadata_json
                FROM prediction_lineage WHERE prediction_id IN ({placeholders})
                ORDER BY prediction_id, role, snapshot_id, id""",
            chunk,
        ).fetchall():
            out[str(row["prediction_id"])].append(dict(row))
    return dict(out)


def _build_population_summary(
    rows: Sequence[Mapping[str, Any]],
    *,
    served_fp: str,
    populations_by_id: Mapping[str, str],
    invalidated: set[str],
) -> Dict[str, Any]:
    summary: Dict[str, Any] = {}
    for pop in ("legacy_imported", "diagnostic", "prospective", "unclassified"):
        items = [r for r in rows if populations_by_id.get(str(r["id"]), "unclassified") == pop]
        days = sorted({
            day for r in items
            if (day := _match_day(r.get("match_key"), r.get("start_time"))) is not None
        })
        results = Counter()
        invalidated_count = 0
        versions = Counter()
        fps = Counter()
        markets = Counter()
        matching_fp = 0
        matching_fp_markets = Counter()
        for r in items:
            if str(r["id"]) in invalidated:
                invalidated_count += 1
                continue
            result = r.get("result")
            results[str(result).upper() if result is not None else "PENDING"] += 1
            versions[str(r.get("model_version") or "unknown")] += 1
            fp = str(r.get("model_fingerprint") or "")
            fps[fp[:12] if fp else "missing"] += 1
            market = str(r.get("market") or "")
            markets[market] += 1
            if fp == served_fp:
                matching_fp += 1
                matching_fp_markets[market] += 1
        entry = {
            "total_rows": len(items),
            "invalidated_rows": invalidated_count,
            "date_min": days[0] if days else None,
            "date_max": days[-1] if days else None,
            "match_days": len(days),
            "model_versions": dict(sorted(versions.items())),
            "fingerprints_top": dict(fps.most_common(10)),
            "raw_results": dict(sorted(results.items())),
            "markets": dict(sorted(markets.items())),
            "rows_matching_served_fingerprint": matching_fp,
            "markets_matching_served_fingerprint": dict(sorted(matching_fp_markets.items())),
        }
        if pop == "legacy_imported":
            entry["decision_eligible"] = False
            entry["decision_exclusion_reason"] = (
                "legacy_imported: copia histórica importada, versiones 4.1-4.2, sin linaje durable de snapshots y "
                "resultados históricos ESPN de una sola fuente (result_evidence vacío). Se reporta como auditoría, "
                "no se usa para decidir el modelo vigente."
            )
        elif pop == "diagnostic":
            entry["decision_eligible"] = True
            entry["note"] = "diagnostic no es prospective; solo filas con fingerprint vigente, linaje y M0 válidos pueden evaluarse."
        elif pop == "prospective":
            entry["decision_eligible"] = True
            entry["note"] = "prospective requiere experimento moderno identificado; no hay experimento activo en staging."
        else:
            entry["decision_eligible"] = False
            entry["decision_exclusion_reason"] = "unclassified: procedencia insuficiente o contradictoria."
        summary[pop] = entry
    return summary


def _dataset_identity(
    conn: sqlite3.Connection,
    *,
    decision_rows: Sequence[Mapping[str, Any]],
    served_fp: str,
) -> Dict[str, Any]:
    snap_count = conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] if _table_exists(conn, "snapshots") else 0
    snap_max = conn.execute("SELECT MAX(id) FROM snapshots").fetchone()[0] if _table_exists(conn, "snapshots") else None
    id_digest_rows = [
        [str(r["id"]), str(r.get("issued_at") or ""), str(r.get("model_fingerprint") or ""),
         str(r.get("result") or ""), str(r.get("result_source") or "")]
        for r in sorted(decision_rows, key=lambda x: str(x["id"]))
    ]
    rows_digest = _sha256_json(id_digest_rows)
    digest = _sha256_json({
        "snapshots_count": snap_count,
        "snapshots_max_id": snap_max,
        "decision_rows": id_digest_rows,
    })
    return {
        "snapshots_count": int(snap_count),
        "snapshots_max_id": snap_max,
        "decision_candidate_rows": len(decision_rows),
        "decision_rows_sha256": rows_digest,
        "dataset_digest": digest,
    }


def evaluate_market_selection(
    db_path: str | Path,
    *,
    output_dir: Optional[str | Path] = None,
    now: Optional[datetime] = None,
    bootstrap_samples: int = DEFAULT_BOOTSTRAP_SAMPLES,
    seed: int = DEFAULT_SEED,
    n_bins: int = DEFAULT_N_BINS,
    persist: bool = True,
    verify_lineage_hashes: bool = True,
    copy_metadata: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Evaluate all 8 prop markets on a read-only DB and return the artifact.

    For real evaluation ``db_path`` should be a consistent snapshot created with
    the SQLite backup API from the live staging DB; ``copy_metadata`` records
    its identity/date/hash. The module never writes to the evaluated SQLite
    file (``mode=ro`` + ``PRAGMA query_only=ON``).
    """
    now_dt = now or _utc_now()
    now_iso = now_dt.astimezone(timezone.utc).isoformat()
    db_file = Path(db_path).resolve()
    if not db_file.exists():
        raise FileNotFoundError(f"SQLite no encontrado: {db_file}")
    out_dir = Path(output_dir).resolve() if output_dir is not None else (db_file.parent / "market_evaluations")
    served_fp = model_fingerprint()
    runtime_identity = predictive_runtime_identity()
    effective_config_sha = runtime_identity["effective_config_sha256"]
    eval_sha = evaluation_code_sha256()
    policy_def_hash = policy_definition_sha256()
    policy = selection_policy()
    policy["bootstrap_samples"] = int(bootstrap_samples)
    policy["seed"] = int(seed)
    policy["ece_bins"] = int(n_bins)
    policy["policy_definition_sha256"] = policy_def_hash
    catalog = served_model_catalog()
    source_copy: Dict[str, Any] = {}
    allowed_copy_fields = (
        "kind", "created_at_utc", "sha256", "size_bytes", "integrity_check",
        "journal_mode", "source_filename", "copy_filename", "sqlite_backup_api",
        "note",
    )
    if isinstance(copy_metadata, Mapping):
        for key in allowed_copy_fields:
            if key in copy_metadata and copy_metadata[key] is not None:
                source_copy[key] = copy_metadata[key]
        source_copy.setdefault("copy_filename", db_file.name)
    if not source_copy:
        source_copy = {
            "kind": "direct_db_path_without_copy_metadata",
            "copy_filename": db_file.name,
            "note": "Sin metadato de copia consistente; para decisión real usar una copia creada con sqlite3 backup API.",
        }
    source_copy["is_consistent_copy"] = str(source_copy.get("kind") or "") in {
        "sqlite3_backup_api_consistent_copy", "sqlite3_backup_api", "consistent_sqlite_backup_copy",
    }
    consumption_recovery = recover_holdout_consumptions(out_dir)
    ledger_v1_info = (consumption_recovery.get("ledgers") or {}).get("v1") or {}
    ledger_v2_info = (consumption_recovery.get("ledgers") or {}).get("v2") or {}
    prior_holdout_summary = {
        "schema_version": LEDGER_SCHEMA_VERSION,
        "ledger_filename": HOLDOUT_LEDGER_FILENAME,
        "previous_consulted_windows": int(consumption_recovery.get("total_consumptions") or 0),
        "policy_version": POLICY_VERSION,
        "legacy_v1_ledger_filename": LEGACY_HOLDOUT_LEDGER_FILENAME,
        "legacy_v1_ledger_present": bool(ledger_v1_info.get("present")),
        "legacy_v1_consulted_windows": int(ledger_v1_info.get("consulted_entries") or 0),
        "legacy_v1_ledger_preserved": True,
        "legacy_v2_ledger_filename": PREVIOUS_HOLDOUT_LEDGER_FILENAME,
        "legacy_v2_ledger_present": bool(ledger_v2_info.get("present")),
        "legacy_v2_consulted_windows": int(ledger_v2_info.get("consulted_entries") or 0),
        "legacy_v2_ledger_preserved": True,
        "recovered_consumptions": int(consumption_recovery.get("recovered_count") or 0),
        "indeterminate_consumptions": int(consumption_recovery.get("indeterminate_count") or 0),
        "consumed_dates": list(consumption_recovery.get("consumed_dates") or []),
        "has_indeterminate_consumption": bool(consumption_recovery.get("has_indeterminate")),
        "consumption_recovery": {
            "artifacts_indexed": consumption_recovery.get("artifacts_indexed"),
            "total_consumptions": consumption_recovery.get("total_consumptions"),
            "recovered_count": consumption_recovery.get("recovered_count"),
            "indeterminate_count": consumption_recovery.get("indeterminate_count"),
            "ledgers": consumption_recovery.get("ledgers"),
            "recovered": [
                {k: rec.get(k) for k in ("ledger_version", "ledger_filename", "market", "policy_version", "dates", "match_basis", "consulted_at")}
                for rec in consumption_recovery.get("recovered", [])
            ],
            "indeterminate": [
                {k: ind.get(k) for k in ("ledger_version", "ledger_filename", "entry_key_prefix", "consulted_at", "reason")}
                for ind in consumption_recovery.get("indeterminate", [])
            ],
            "note": consumption_recovery.get("note"),
        },
        "note": (
            "Ledger v3 separado y solo-lectura para v1/v2: los consumos previos se heredan por fechas (o quedan "
            "indeterminados si la clave hash no permite reconstruirlas). Cambiar de política, candidato o añadir días "
            "no limpia un holdout ya observado ni permite reconsumir fechas consumidas/indeterminadas."
        ),
    }

    conn = _connect_readonly(db_file)
    try:
        light_rows = _load_prediction_rows(conn)
        ctx = build_classification_context(conn)
        invalid_pred = invalidated_ids(conn, "prediction")
        invalid_obs = invalidated_ids(conn, "observation")
        result_games = _load_result_games(conn)
        evidence_by_match = _load_result_evidence(conn)
        # Classify all lightweight rows once; provenance map for population summary.
        populations_by_id: Dict[str, str] = {}
        decision_light: List[Dict[str, Any]] = []
        decision_ids: List[str] = []
        fingerprint_exclusions_by_market: Dict[str, Dict[str, Any]] = {
            m: {"rows": 0, "by_fingerprint": {}} for m in MARKETS
        }
        fingerprint_exclusion_global: Dict[str, Any] = {"rows": 0, "by_fingerprint": {}}
        for row in light_rows:
            rid = str(row["id"])
            classification = classify_prediction_row(row, ctx)
            pop = str(classification.get("population") or "unclassified")
            populations_by_id[rid] = pop
            row_fp = str(row.get("model_fingerprint") or "")
            if pop in ("diagnostic", "prospective"):
                if row_fp == served_fp:
                    decision_light.append(row)
                    decision_ids.append(rid)
                else:
                    fp_key = row_fp or "missing"
                    fingerprint_exclusion_global["rows"] += 1
                    fingerprint_exclusion_global["by_fingerprint"][fp_key] = (
                        fingerprint_exclusion_global["by_fingerprint"].get(fp_key, 0) + 1
                    )
                    market_row = str(row.get("market") or "")
                    if market_row in MARKETS:
                        bucket = fingerprint_exclusions_by_market[market_row]
                        bucket["rows"] += 1
                        bucket["by_fingerprint"][fp_key] = bucket["by_fingerprint"].get(fp_key, 0) + 1
        fingerprint_exclusions_global = {
            "reason": "model_fingerprint_distinto_al_runtime_activo",
            "rows": int(fingerprint_exclusion_global["rows"]),
            "distinct_fingerprints": len(fingerprint_exclusion_global["by_fingerprint"]),
            "by_fingerprint": dict(sorted(
                fingerprint_exclusion_global["by_fingerprint"].items(), key=lambda kv: (-kv[1], kv[0])
            )),
            "by_market": {
                m: {
                    "rows": int(fingerprint_exclusions_by_market[m]["rows"]),
                    "by_fingerprint": dict(sorted(
                        fingerprint_exclusions_by_market[m]["by_fingerprint"].items(), key=lambda kv: (-kv[1], kv[0])
                    )),
                }
                for m in MARKETS
            },
            "note": (
                "Filas diagnostic/prospective de otro fingerprint excluidas por identidad del runtime activo. "
                "No se reinterpretan como pertenecientes al modelo nuevo ni como ausencia de datos; usar "
                "--runtime-root con la identidad/configuración que produjo esas emisiones si corresponde evaluarlas."
            ),
        }
        population_summary = _build_population_summary(
            light_rows, served_fp=served_fp,
            populations_by_id=populations_by_id, invalidated=invalid_pred,
        )
        dataset_identity = _dataset_identity(conn, decision_rows=decision_light, served_fp=served_fp)
        payloads = _fetch_payloads(conn, decision_ids)
        lineage_by_id = _fetch_lineage(conn, decision_ids)

        snapshot_cache: Dict[int, Dict[str, Any]] = {}

        def snapshot_lookup(snapshot_id: Any) -> Dict[str, Any]:
            try:
                ident = int(snapshot_id)
            except (TypeError, ValueError):
                return {"exists": False}
            if ident in snapshot_cache:
                return snapshot_cache[ident]
            found = conn.execute(
                "SELECT id, kind, created_at, payload_json FROM snapshots WHERE id=?", (ident,)
            ).fetchone()
            if found is None:
                snapshot_cache[ident] = {"exists": False}
                return snapshot_cache[ident]
            raw_payload = str(found["payload_json"] or "")
            hash_value = hashlib.sha256(raw_payload.encode("utf-8")).hexdigest() if verify_lineage_hashes else None
            info = {
                "exists": True,
                "id": ident,
                "kind": found["kind"],
                "created_at": found["created_at"],
                "payload_sha256": hash_value,
                "hash_verified": bool(verify_lineage_hashes),
            }
            snapshot_cache[ident] = info
            return info

        # Per-market collections and funnel counters.
        # v2: ``market_eligible`` contains canonical opportunities passing all
        # M0-independent checks; ``market_base`` is its M0-valid intersection
        # used for M0/final-blend comparisons and promotion decisions.
        market_eligible: Dict[str, List[Dict[str, Any]]] = {m: [] for m in MARKETS}
        market_base: Dict[str, List[Dict[str, Any]]] = {m: [] for m in MARKETS}
        market_canonical_records: Dict[str, List[Dict[str, Any]]] = {m: [] for m in MARKETS}
        market_funnels: Dict[str, Counter] = {m: Counter() for m in MARKETS}
        market_seen: Counter = Counter()
        market_lineage_invalid: Counter = Counter()
        market_integrity_invalid: Counter = Counter()
        market_exclusion_details: Dict[str, Counter] = {m: Counter() for m in MARKETS}
        seen_outcome_keys: Dict[str, set[str]] = {m: set() for m in MARKETS}
        market_canonical_days: Dict[str, set[str]] = {m: set() for m in MARKETS}
        market_canonical_matches: Dict[str, set[str]] = {m: set() for m in MARKETS}
        market_canonical_players: Dict[str, set[str]] = {m: set() for m in MARKETS}
        duplicate_rows = 0

        def _record_canonical(
            market: str,
            rec: Dict[str, Any],
            *,
            category: str,
            exclusion_reason: Optional[str] = None,
            pending_cause: Optional[str] = None,
            pending_detail: Optional[str] = None,
        ) -> None:
            rg = result_games.get(str(rec.get("match_key") or ""))
            if category == "pendiente" and pending_cause is None:
                cause, detail = _pending_cause_for_row({"match_key": rec.get("match_key"), "result": rec.get("result")}, result_games)
                pending_cause, pending_detail = cause, detail
            if category == "pendiente" and pending_cause is None:
                pending_cause, pending_detail = "otra_causa", str((rg or {}).get("reason") or "pendiente")[:240]
            rec.update({
                "resolution_category": category,
                "exclusion_reason": exclusion_reason,
                "pending_cause": pending_cause if category == "pendiente" else None,
                "pending_detail": pending_detail if category == "pendiente" else None,
                "event_state": _event_state_at_cutoff(rec.get("start_time"), now_dt),
            })
            market_canonical_records[market].append(rec)

        # decision_light is ordered by issued_at, id from SQL; canonical
        # opportunity = first non-invalidated emission per outcome_key.
        for row in decision_light:
            rid = str(row["id"])
            market = str(row.get("market") or "")
            if market not in MARKETS:
                continue
            market_seen[market] += 1
            funnel = market_funnels[market]
            funnel["rows_matching_fingerprint"] += 1
            if rid in invalid_pred:
                funnel["invalidated"] += 1
                continue
            funnel["not_invalidated"] += 1
            outcome_key = str(row.get("outcome_key") or "")
            if not outcome_key:
                outcome_key = _sha256_json([
                    row.get("match_key"), row.get("player_key"), market, _finite(row.get("line")),
                ])
            if outcome_key in seen_outcome_keys[market]:
                funnel["duplicate_outcome_key_excluded"] += 1
                duplicate_rows += 1
                continue
            seen_outcome_keys[market].add(outcome_key)
            funnel["canonical_opportunities"] += 1
            day_seen = _match_day(row.get("match_key"), row.get("start_time"))
            if day_seen:
                market_canonical_days[market].add(day_seen)
            if row.get("match_key"):
                market_canonical_matches[market].add(str(row.get("match_key")))
            if row.get("player_key"):
                market_canonical_players[market].add(str(row.get("player_key")))
            rec: Dict[str, Any] = {
                "id": rid,
                "market": market,
                "match_key": str(row.get("match_key") or ""),
                "match_day": day_seen,
                "start_time": str(row.get("start_time") or ""),
                "outcome_key": outcome_key,
                "m0_valid": False,
                "m0_reason": "not_evaluated",
                "result": row.get("result"),
            }
            issued_dt = _parse_ts(row.get("issued_at"))
            start_dt = _parse_ts(row.get("start_time"))
            if issued_dt is None or start_dt is None or issued_dt >= start_dt:
                funnel["invalid_timestamps_or_not_pregame"] += 1
                _record_canonical(market, rec, category="excluida_pre_resultado", exclusion_reason="timing_or_not_pregame")
                continue
            funnel["timing_valid"] += 1

            raw_payload = payloads.get(rid)
            try:
                payload = json.loads(raw_payload) if raw_payload else None
            except (TypeError, ValueError):
                payload = None
            if not isinstance(payload, dict) or not payload:
                funnel["payload_missing"] += 1
                _record_canonical(market, rec, category="excluida_pre_resultado", exclusion_reason="payload_missing")
                continue
            payload_hash_ok = _sha256_text(json.dumps(payload, sort_keys=True, default=str)) == rid
            if not payload_hash_ok:
                funnel["frozen_payload_integrity_mismatch"] += 1
                market_integrity_invalid[market] += 1
                _record_canonical(market, rec, category="excluida_pre_resultado", exclusion_reason="frozen_payload_integrity_mismatch")
                continue
            payload_fp = str(payload.get("model_fingerprint") or "")
            if payload_fp and payload_fp != served_fp:
                funnel["payload_fingerprint_mismatch"] += 1
                _record_canonical(market, rec, category="excluida_pre_resultado", exclusion_reason="payload_fingerprint_mismatch")
                continue
            funnel["payload_integrity_ok"] += 1
            payload_distribution = str(payload.get("distribution") or "unknown")

            m0, m0_reason = _m0_from_row(row, payload)
            rec["m0_valid"] = m0 is not None
            rec["m0_reason"] = m0_reason
            if m0 is None:
                if m0_reason == "one_sided_market_no_fair_price":
                    funnel["one_sided_market_no_fair_price"] += 1
                else:
                    funnel["m0_unavailable"] += 1
                    if m0_reason:
                        market_exclusion_details[market][f"m0:{m0_reason}"] += 1
            else:
                funnel["two_way_m0_valid"] += 1

            p_model = _prob(row.get("p_model"))
            if p_model is None:
                funnel["incumbent_probability_invalid"] += 1
                _record_canonical(market, rec, category="excluida_pre_resultado", exclusion_reason="incumbent_probability_invalid")
                continue
            payload_model_p = _prob(payload.get("model_probability"))
            if payload_model_p is not None and abs(payload_model_p - p_model) > 1e-4:
                funnel["incumbent_payload_mismatch"] += 1
                _record_canonical(market, rec, category="excluida_pre_resultado", exclusion_reason="incumbent_payload_mismatch")
                continue
            funnel["incumbent_valid"] += 1
            payload_market_style = str(payload.get("market_style") or "").strip().lower() or "unknown"

            side = str(row.get("side") or "").strip().lower()
            line = _finite(row.get("line"))
            if side not in ("over", "under") or line is None:
                funnel["side_or_line_invalid"] += 1
                _record_canonical(market, rec, category="excluida_pre_resultado", exclusion_reason="side_or_line_invalid")
                continue

            # Verify durable lineage/hashes pre-emission (expensive only for rows passing basics).
            refs = lineage_by_id.get(rid, [])
            lineage_ok, lineage_reasons = _validate_lineage(
                rid, refs, issued_dt=issued_dt, served_fp=served_fp, snapshot_lookup=snapshot_lookup,
                verify_hashes=verify_lineage_hashes,
            )
            if not lineage_ok:
                funnel["lineage_incomplete"] += 1
                market_lineage_invalid[market] += 1
                for reason in lineage_reasons[:3]:
                    market_exclusion_details[market][f"lineage:{reason}"] += 1
                _record_canonical(market, rec, category="excluida_pre_resultado", exclusion_reason="lineage_incomplete")
                continue
            funnel["lineage_valid"] += 1

            result_verification = verify_result_r8(row, result_games, evidence_by_match)
            if result_verification.get("status") == "unverified":
                funnel["unverified_result_r8"] += 1
                for reason in (result_verification.get("reasons") or [])[:3]:
                    market_exclusion_details[market][f"result:{reason}"] += 1
                _record_canonical(
                    market, rec, category="resultado_no_verificado_R8",
                    exclusion_reason=";".join(result_verification.get("reasons") or [])[:3] or "unverified_result_r8",
                )
                continue
            if result_verification.get("status") == "pending":
                status = "pending"
                result_norm = None
                y_value = None
            else:
                result_norm = result_verification.get("result")
                if result_norm in ("WON", "LOST"):
                    status = "resolved"
                    y_value = 1.0 if result_norm == "WON" else 0.0
                elif result_norm == "VOID":
                    status = "push_void"
                    y_value = None
                else:
                    status = "excluded_result"
                    y_value = None
            if status == "excluded_result":
                funnel["excluded_result_not_binary"] += 1
            elif status == "push_void":
                funnel["push_void_rows"] += 1
            elif status == "resolved":
                funnel["resolved_wonlost_rows"] += 1
            else:
                funnel["pending_result_rows"] += 1

            match_day = _match_day(row.get("match_key"), row.get("start_time"))
            if not match_day:
                funnel["invalid_match_day"] += 1
                _record_canonical(market, rec, category="excluida_pre_resultado", exclusion_reason="invalid_match_day")
                continue
            stat_weight = _finite(payload.get("stat_weight"))
            projection = _finite(payload.get("projection"))
            std = _finite(payload.get("std"))
            stats_prob_pct = _finite(payload.get("stats_prob_pct"))
            p_stat_component = _prob(stats_prob_pct / 100.0) if stats_prob_pct is not None else _prob(payload.get("stats_probability"))
            row_inputs = {
                "projection_std": bool(projection is not None and std is not None and projection >= 0 and std > 0),
                "stat_weight": bool(stat_weight is not None and 0.0 <= stat_weight <= 1.0),
            }
            base_row: Dict[str, Any] = {
                "id": rid,
                "population": populations_by_id.get(rid, "unclassified"),
                "model_fingerprint": served_fp,
                "model_version": row.get("model_version"),
                "market": market,
                "player_key": row.get("player_key"),
                "match_key": str(row.get("match_key") or ""),
                "match_day": match_day,
                "outcome_key": outcome_key,
                "issued_at": str(row.get("issued_at") or ""),
                "start_time": str(row.get("start_time") or ""),
                "side": side,
                "line": float(line),
                "bookmaker": row.get("bookmaker"),
                "odds": _finite(row.get("odds")),
                "p_model": p_model,
                "m0": m0,
                "m0_valid": m0 is not None,
                "m0_reason": m0_reason,
                "stat_weight": stat_weight,
                "market_vig_pct": _finite(payload.get("market_vig_pct")),
                "market_style": payload_market_style,
                "devig_method": str(payload.get("devig_method") or "").strip().lower() or None,
                "anchor_kind": payload.get("anchor_kind"),
                "payload_distribution": payload_distribution,
                "distribution": payload_distribution,
                "projection": projection,
                "std": std,
                "expected_minutes": _finite(payload.get("expected_minutes")),
                "p_stat_component": p_stat_component,
                "actual_value": _finite(row.get("actual_value")),
                "result": result_norm,
                "result_source": row.get("result_source"),
                "settled_at": row.get("settled_at"),
                "status": status,
                "y": y_value,
                "inputs_available": row_inputs,
                "probs": {},
                "raw_probs": {},
                "p_push_candidates": {},
                "payload_checks": {"frozen_payload_hash_ok": True},
            }
            if status == "resolved":
                raw_candidates, raw_error = candidate_raw_probabilities(payload, side=side, line=float(line))
                if raw_error:
                    market_exclusion_details[market][f"candidate_inputs:{raw_error}"] += 1
                elif raw_candidates:
                    for cid, raw in raw_candidates.items():
                        base_row["raw_probs"][cid] = raw["p_cond"]
                        base_row["p_push_candidates"][cid] = raw["p_push"]
                        if m0 is not None and row_inputs["stat_weight"]:
                            blended, blend_error = candidate_final_probability(
                                raw, m0=m0, stat_weight=float(stat_weight),
                            )
                            if blended is not None:
                                base_row["probs"][cid] = blended
                base_row["probs"]["served"] = p_model
                if m0 is not None:
                    base_row["probs"]["m0"] = m0
                if p_stat_component is not None:
                    base_row["probs"]["current_stat"] = p_stat_component
            market_eligible[market].append(base_row)
            if m0 is not None:
                market_base[market].append(copy.deepcopy(base_row))
            if status == "resolved":
                _record_canonical(market, rec, category="resuelta_R8_binaria")
            elif status == "push_void":
                _record_canonical(market, rec, category="resuelta_R8_void")
            elif status == "excluded_result":
                _record_canonical(market, rec, category="resuelta_R8_excluded")
            else:
                rec["result"] = None
                cause, detail = _pending_cause_for_row({"match_key": row.get("match_key"), "result": None}, result_games)
                _record_canonical(market, rec, category="pendiente", pending_cause=cause, pending_detail=detail)
    finally:
        conn.close()

    # One shared chronological partition across all markets and populations
    # (with/without M0). Uses the union of canonical opportunity days plus
    # any base-eligible day, then assigns the same day->split map everywhere.
    shared_days = sorted({
        day
        for m in MARKETS
        for day in (
            set(market_canonical_days.get(m) or set())
            | {str(r.get("match_day")) for r in market_eligible.get(m, []) if r.get("match_day")}
            | {str(r.get("match_day")) for r in market_base.get(m, []) if r.get("match_day")}
        )
        if day
    })
    shared_split_days = _split_days(shared_days)
    confirmatory_protocol = build_confirmatory_protocol(
        out_dir,
        policy_version=POLICY_VERSION,
        dataset_days=shared_days,
    )

    # Deterministic run identity includes policy, served model, evaluation code,
    # runtime config identity, dataset digest and bootstrap/seed settings.
    run_seed = {
        "policy_version": POLICY_VERSION,
        "policy_definition_sha256": policy_def_hash,
        "served_fingerprint": served_fp,
        "effective_config_sha256": effective_config_sha,
        "evaluation_code_sha256": eval_sha,
        "dataset_digest": dataset_identity["dataset_digest"],
        "bootstrap_samples": int(bootstrap_samples),
        "seed": int(seed),
        "n_bins": int(n_bins),
    }
    run_id = "ms-" + _sha256_json(run_seed)[:16]

    # Coverage per market BEFORE metrics/decisions (units: canonical opportunities,
    # except the explicitly named raw invalidated/duplicate row counters).
    RESOLUTION_CATEGORIES = (
        "resuelta_R8_binaria",
        "resuelta_R8_void",
        "resuelta_R8_excluded",
        "pendiente",
        "resultado_no_verificado_R8",
        "excluida_pre_resultado",
    )
    PENDING_CAUSES = ("error", "discrepancia", "ausencia_evidencia", "otra_causa")
    PENDING_EVENT_STATES = (
        "prepartido_al_corte",
        "iniciado_o_posterior_sin_resultado_al_corte",
        "estado_desconocido",
    )
    coverage_by_market: Dict[str, Dict[str, Any]] = {}
    coverage_definitions = {
        "canonical_opportunity": (
            "primera emisión no invalidada por outcome_key estable (match, jugador, mercado y línea) en población "
            "diagnostic/prospective con fingerprint del modelo vigente; representaciones repetidas de refrescos no cuentan."
        ),
        "units": (
            "Todas las cifras principales están en oportunidades canónicas. invalidated_rows y "
            "duplicate_canonical_excluded_rows se informan sobre filas crudas para auditoría. "
            "Todas las columnas de la tabla expandida (con/sin M0, resolución, pendientes, partidos y jornadas) "
            "están en las mismas oportunidades canónicas; partidos y jornadas se cuentan distintos por mercado."
        ),
        "m0_two_way_valid_opportunities": (
            "Subconjunto de oportunidades canónicas con M0 Power no-vig de dos lados registrado al emitir; "
            "filas one-sided/sin M0 se excluyen de este conteo. En v2 las oportunidades sin M0 no se descartan de "
            "los contrastes que no requieren M0."
        ),
        "with_m0_two_way_valid_opportunities": "Oportunidades canónicas con M0 Power no-vig de dos lados válido.",
        "without_m0_two_way_valid_opportunities": (
            "Oportunidades canónicas sin M0 válido de dos lados (típicamente one-sided/sin cuota opuesta o sin "
            "p_market válido). Se reportan y participan en contrastes sin requisito M0 si pasan el resto de filtros."
        ),
        "confirmed_r8_results": (
            "Subconjunto de la base con M0 válido y resultado final WON/LOST confirmado por evidencia R8 de dos "
            "fuentes independientes (NBA y ESPN) verificada; VOID/push, excluidos y no verificados se reportan aparte. "
            "El desglose de todas las oportunidades canónicas con/sin M0 está en expanded_coverage.resolution_by_m0."
        ),
        "base_eligible_opportunities": (
            "Oportunidades canónicas que pasan emisión prepartido, payload congelado, M0 de dos lados, linaje y "
            "verificación de resultado (las pendientes también cuentan aquí para medir brecha de resultados). "
            "Es la base del contraste con M0 y de la decisión de promoción; non_m0_eligible_opportunities cuenta "
            "la población elegible sin exigir M0."
        ),
        "non_m0_eligible_opportunities": (
            "Oportunidades canónicas que pasan prepartido, payload, incumbente, lado/línea, linaje y verificación "
            "de resultado sin exigir M0; población del contraste sin M0 (calibración/componentes/distribuciones crudas)."
        ),
        "resolution_by_m0": (
            "Cruce de categorías de resolución excluyentes (resuelta_R8_binaria, resuelta_R8_void, "
            "resuelta_R8_excluded, pendiente, resultado_no_verificado_R8, excluida_pre_resultado) con presencia/ausencia "
            "de M0 válido; cada lado suma exactamente las oportunidades canónicas con/sin M0."
        ),
        "pending_causes": (
            "Causas excluyentes de pendiente: error (fallo de consulta/proveedor), discrepancia (review/evidencia "
            "contradictoria), ausencia_evidencia (sin resultado/evidencia final registrada) y otra_causa."
        ),
        "pending_by_event_state": (
            "Estado del evento al corte de evaluación: prepartido_al_corte si start_time > generated_at_utc; "
            "iniciado_o_posterior_sin_resultado_al_corte si start_time <= corte y no hay resultado registrado; "
            "estado_desconocido si falta start_time. No afirma que el partido haya finalizado."
        ),
    }

    def _resolution_for_market(market: str) -> Dict[str, Any]:
        records = market_canonical_records[market]
        resolution_by_m0 = {
            side: {cat: 0 for cat in RESOLUTION_CATEGORIES}
            for side in ("with_m0", "without_m0")
        }
        pending_causes = {
            side: {cause: 0 for cause in PENDING_CAUSES}
            for side in ("with_m0", "without_m0")
        }
        pending_event = {
            side: {state: 0 for state in PENDING_EVENT_STATES}
            for side in ("with_m0", "without_m0")
        }
        exclusion_reasons: Counter = Counter()
        pending_details: Counter = Counter()
        matches_with: set[str] = set()
        matches_without: set[str] = set()
        days_with: set[str] = set()
        days_without: set[str] = set()
        for rec in records:
            side = "with_m0" if rec.get("m0_valid") else "without_m0"
            category = str(rec.get("resolution_category") or "excluida_pre_resultado")
            if category not in RESOLUTION_CATEGORIES:
                category = "excluida_pre_resultado"
            resolution_by_m0[side][category] += 1
            mk = str(rec.get("match_key") or "")
            day = str(rec.get("match_day") or "")
            if mk:
                (matches_with if side == "with_m0" else matches_without).add(mk)
            if day:
                (days_with if side == "with_m0" else days_without).add(day)
            if category == "pendiente":
                cause = str(rec.get("pending_cause") or "otra_causa")
                if cause not in PENDING_CAUSES:
                    cause = "otra_causa"
                pending_causes[side][cause] += 1
                estate = str(rec.get("event_state") or "estado_desconocido")
                if estate not in PENDING_EVENT_STATES:
                    estate = "estado_desconocido"
                pending_event[side][estate] += 1
                pending_details[str(rec.get("pending_detail") or cause)] += 1
            if category == "excluida_pre_resultado" and rec.get("exclusion_reason"):
                exclusion_reasons[str(rec.get("exclusion_reason"))] += 1
        totals_by_category = {
            cat: resolution_by_m0["with_m0"][cat] + resolution_by_m0["without_m0"][cat]
            for cat in RESOLUTION_CATEGORIES
        }
        total = len(records)
        with_m0_total = sum(resolution_by_m0["with_m0"].values())
        without_m0_total = sum(resolution_by_m0["without_m0"].values())
        return {
            "resolution_by_m0": resolution_by_m0,
            "resolution_totals": totals_by_category,
            "pending_causes_by_m0": pending_causes,
            "pending_causes_totals": {
                cause: pending_causes["with_m0"][cause] + pending_causes["without_m0"][cause]
                for cause in PENDING_CAUSES
            },
            "pending_by_event_state_by_m0": pending_event,
            "pending_by_event_state_totals": {
                state: pending_event["with_m0"][state] + pending_event["without_m0"][state]
                for state in PENDING_EVENT_STATES
            },
            "pending_details_top": dict(pending_details.most_common(10)),
            "exclusion_reasons_total": dict(sorted(exclusion_reasons.items())),
            "canonical_opportunities_total": total,
            "with_m0_total": with_m0_total,
            "without_m0_total": without_m0_total,
            "partidos_con_m0": len(matches_with),
            "partidos_sin_m0": len(matches_without),
            "jornadas_con_m0": len(days_with),
            "jornadas_sin_m0": len(days_without),
            "reconciles": (
                with_m0_total + without_m0_total == total
                and sum(totals_by_category.values()) == total
                and sum(sum(v.values()) for v in pending_causes.values()) == totals_by_category["pendiente"]
                and sum(sum(v.values()) for v in pending_event.values()) == totals_by_category["pendiente"]
            ),
        }

    for market in MARKETS:
        funnel = market_funnels[market]
        base = market_base[market]
        eligible = market_eligible[market]
        resolved = [r for r in base if r.get("status") == "resolved"]
        base_days = sorted({str(r.get("match_day")) for r in base if r.get("match_day")})
        resolved_days = sorted({str(r.get("match_day")) for r in resolved if r.get("match_day")})
        base_matches = len({str(r.get("match_key")) for r in base if r.get("match_key")})
        resolved_matches = len({str(r.get("match_key")) for r in resolved if r.get("match_key")})
        canonical_n = int(funnel.get("canonical_opportunities", 0))
        base_n = len(base)
        expanded = _resolution_for_market(market)
        # v1-compatible fields are expressed on the M0-valid base so old UI
        # columns remain reconcilable; expanded_coverage exposes the full cross.
        with_m0_res = expanded["resolution_by_m0"]["with_m0"]
        coverage_by_market[market] = {
            "market": market,
            "label": MARKET_LABELS_ES[market],
            "raw_rows_matching_served_fingerprint": int(funnel.get("rows_matching_fingerprint", 0)),
            "invalidated_rows": int(funnel.get("invalidated", 0)),
            "duplicate_canonical_excluded_rows": int(funnel.get("duplicate_outcome_key_excluded", 0)),
            "canonical_opportunities": canonical_n,
            "canonical_match_days": len(market_canonical_days[market]),
            "canonical_matches": len(market_canonical_matches[market]),
            "canonical_players": len(market_canonical_players[market]),
            "m0_two_way_valid_opportunities": expanded["with_m0_total"],
            "with_m0_two_way_valid_opportunities": expanded["with_m0_total"],
            "without_m0_two_way_valid_opportunities": expanded["without_m0_total"],
            "m0_excluded_one_sided_or_unavailable": expanded["without_m0_total"],
            "lineage_excluded_opportunities": int(funnel.get("lineage_incomplete", 0)),
            "payload_integrity_or_fingerprint_excluded": int(
                funnel.get("frozen_payload_integrity_mismatch", 0)
                + funnel.get("payload_missing", 0)
                + funnel.get("payload_fingerprint_mismatch", 0)
            ),
            "confirmed_r8_results": int(with_m0_res["resuelta_R8_binaria"]),
            "pending_results": int(with_m0_res["pendiente"]),
            "push_void_results": int(with_m0_res["resuelta_R8_void"]),
            "excluded_results_not_binary": int(with_m0_res["resuelta_R8_excluded"]),
            "unverified_results_excluded": int(with_m0_res["resultado_no_verificado_R8"]),
            "base_eligible_opportunities": base_n,
            "non_m0_eligible_opportunities": len(eligible),
            "excluded_opportunities_total": max(0, canonical_n - base_n),
            "base_eligible_match_days": len(base_days),
            "base_eligible_matches": base_matches,
            "base_eligible_players": len({str(r.get("player_key")) for r in base if r.get("player_key")}),
            "resolved_match_days": len(resolved_days),
            "resolved_matches": resolved_matches,
            "canonical_days": sorted(market_canonical_days[market]),
            "base_eligible_days": base_days,
            "resolved_days": resolved_days,
            "fingerprint_excluded_rows": int((fingerprint_exclusions_by_market.get(market) or {}).get("rows", 0)),
            "fingerprint_exclusions": {
                "rows": int((fingerprint_exclusions_by_market.get(market) or {}).get("rows", 0)),
                "by_fingerprint": dict((fingerprint_exclusions_by_market.get(market) or {}).get("by_fingerprint", {})),
            },
            "shared_split_days_assigned": {
                "train": len(shared_split_days.get("train") or []),
                "val": len(shared_split_days.get("val") or []),
                "holdout": len(shared_split_days.get("holdout") or []),
            },
            "exclusions_by_reason": dict(sorted(funnel.items())),
            "expanded_coverage": expanded,
        }

    decision_entries: Dict[str, Any] = {}
    holdout_consulted_any = False
    promotion_ready: List[str] = []
    for market in MARKETS:
        entry = _evaluate_market(
            market,
            base_rows=market_base[market],
            funnel=market_funnels[market],
            candidate_rows_seen=market_seen[market],
            served_fp=served_fp,
            policy=policy,
            bootstrap_samples=bootstrap_samples,
            seed=seed,
            n_bins=n_bins,
            output_dir=out_dir,
            evaluation_code_sha=eval_sha,
            dataset_digest=dataset_identity["dataset_digest"],
            run_id=run_id,
            now_iso=now_iso,
            persist=persist,
            shared_split_days=shared_split_days,
            shared_days=shared_days,
            predictive_runtime=runtime_identity,
            fingerprint_exclusions=fingerprint_exclusions_by_market[market],
        )
        entry["non_m0_contrasts"] = _evaluate_non_m0_contrasts(
            market,
            market_eligible[market],
            bootstrap_samples=bootstrap_samples,
            seed=seed,
            n_bins=n_bins,
            split_days=shared_split_days,
            shared_days=shared_days,
        )
        entry["coverage"] = coverage_by_market[market]
        decision_entries[market] = entry
        if entry.get("holdout_state", {}).get("consulted"):
            holdout_consulted_any = True
        if entry.get("decision", {}).get("promotion_eligible"):
            promotion_ready.append(market)
        decision_entries[market]["dataset_digest"] = dataset_identity["dataset_digest"]

    # Compact summary for UI/API (full artifact remains local).
    summary_markets = []
    for market in MARKETS:
        entry = decision_entries[market]
        decision = entry.get("decision") or {}
        eligibility = entry.get("eligibility") or {}
        splits = entry.get("splits") or {}
        summary_markets.append({
            "market": market,
            "label": MARKET_LABELS_ES[market],
            "comparison_label": COMPARISON_LABEL,
            "evidence_scope": "development_exploratory_only",
            "holdout_performance_computed": False,
            "fingerprint_exclusions": dict(entry.get("fingerprint_exclusions") or {}),
            "procedure_identity": entry.get("procedure_identity") or {},
            "rows_digests": entry.get("rows_digests") or {},
            "served_model": {
                "label": catalog["markets"][market]["distribution_label"],
                "primary_family": catalog["markets"][market]["primary_family"],
                "short": (
                    "Normal truncada + mezcla con mercado" if market == "player_points"
                    else "Gamma-Poisson + mezcla con mercado" if market in ("player_rebounds", "player_assists")
                    else "Beta-Binomial 3PA + mezcla con mercado" if market == "player_threes"
                    else "CDF empírica + Normal truncada + mezcla con mercado"
                ),
                "base_market_stat_weight": catalog["markets"][market]["base_market_stat_weight"],
                "active_weights_wired": False,
                "observed_families": entry.get("served_model", {}).get("distribution_families_observed", {}),
            },
            "decision": {
                "status": decision.get("status"),
                "status_label": decision.get("status_label"),
                "comparison_label": decision.get("comparison_label", COMPARISON_LABEL),
                "evidence_scope": decision.get("evidence_scope", "development_exploratory_only"),
                "confirmatory": decision.get("confirmatory", False),
                "candidate_id": decision.get("candidate_id"),
                "candidate_label": decision.get("candidate_label"),
                "exploratory_candidate_id": decision.get("exploratory_candidate_id"),
                "incumbent_retained": decision.get("incumbent_retained", True),
                "promotion_eligible": decision.get("promotion_eligible", False),
                "reason_codes": decision.get("reason_codes", []),
                "missing": decision.get("missing", []),
                "what_next": decision.get("what_next", []),
                "confirmation": decision.get("confirmation"),
                "summary": decision.get("summary", entry.get("summary_evidence", "")),
            },
            "aliases": entry.get("aliases", {}),
            "candidates_configured": entry.get("candidates_configured", []),
            "candidates_challengers": entry.get("candidates_challengers", []),
            "candidates_evaluated": entry.get("candidates_evaluated", []),
            "eligibility": {
                "rows_seen_for_market": eligibility.get("rows_seen_for_market", 0),
                "base_eligible_rows": eligibility.get("base_eligible_rows", 0),
                "resolved_rows": eligibility.get("resolved_rows", 0),
                "pending_rows": eligibility.get("pending_rows", 0),
                "push_void_rows": eligibility.get("push_void_rows", 0),
                "excluded_result_rows": eligibility.get("excluded_result_rows", 0),
                "funnel": eligibility.get("funnel", {}),
                "incumbent_distribution_families": eligibility.get("incumbent_distribution_families", {}),
            },
            "splits": splits,
            "time_cuts": entry.get("time_cuts", {}),
            "holdout_state": entry.get("holdout_state", {}),
            "coverage": coverage_by_market[market],
            "expanded_coverage": coverage_by_market[market].get("expanded_coverage"),
            "non_m0_contrasts": entry.get("non_m0_contrasts", {}),
            "has_metrics": bool(entry.get("evidence_state", {}).get("has_metrics")),
            "metrics_available": bool((entry.get("metrics") or {}).get("validation")),
            "validation_candidates": entry.get("validation", {}).get("candidates", {}),
            "metrics": entry.get("metrics", {}),
            "coverage_by_candidate": entry.get("coverage_by_candidate", {}),
            "projection_metrics": entry.get("projection_metrics", {}),
            "market_component": entry.get("market_component", {}),
            "profitability_descriptive": entry.get("profitability_descriptive", {}),
            "calibration": {
                "platt_train_fit": (entry.get("calibration") or {}).get("platt_train_fit"),
                "holdout_fit": (entry.get("calibration") or {}).get("holdout_fit"),
                "walk_forward_validation_fits": len((entry.get("calibration") or {}).get("walk_forward_validation") or []),
            },
            "promotion_proposal": entry.get("promotion_proposal", {"status": "none", "eligible": False}),
            "synthetic_lines_used_in_decision": False,
            "line_source": "real_market_lines_recorded_at_issue",
        })

    decision_counts = Counter((m["decision"]["status"] or "unknown") for m in summary_markets)
    holdout_consulted_any = False
    promotion_ready = []
    summary = {
        "artifact_schema_version": ARTIFACT_SCHEMA_VERSION,
        "run_id": run_id,
        "generated_at_utc": now_iso,
        "policy_version": POLICY_VERSION,
        "policy_definition_sha256": policy_def_hash,
        "comparison_label": COMPARISON_LABEL,
        "evidence_scope": "development_exploratory_only",
        "previous_policy_version": PREVIOUS_POLICY_VERSION,
        "previous_policy_definition_sha256": PREVIOUS_POLICY_DEFINITION_SHA256,
        "legacy_policy_version": LEGACY_POLICY_VERSION,
        "legacy_policy_definition_sha256": LEGACY_POLICY_DEFINITION_SHA256,
        "served_model_version": config.VERSION,
        "served_model_fingerprint": served_fp,
        "effective_config_sha256": effective_config_sha,
        "evaluation_code_sha256": eval_sha,
        "evaluator_code_sha256": eval_sha,
        "source_git_commit": source_git_commit(),
        "source_database": {
            "db_filename": db_file.name,
            "read_only": True,
            "is_consistent_copy": bool(source_copy.get("is_consistent_copy")),
            "copy_created_at_utc": source_copy.get("created_at_utc"),
            "copy_sha256": source_copy.get("sha256"),
        },
        "source_copy": dict(source_copy),
        "dataset_identity": dataset_identity,
        "fingerprint_exclusions": fingerprint_exclusions_global,
        "confirmatory_protocol": confirmatory_protocol,
        "coverage_definitions": coverage_definitions,
        "coverage_by_market": coverage_by_market,
        "prior_holdout_consultations": prior_holdout_summary,
        "holdout_consulted": False,
        "holdout_performance_computed": False,
        "holdout_performance_enabled": False,
        "confirmatory_evaluation_enabled": False,
        "decision_counts": dict(sorted(decision_counts.items())),
        "markets": summary_markets,
        "synthetic_lines_used_in_decision": False,
        "m0_reference_requires_two_way_pair": True,
        "persist": bool(persist),
        "note": "Evaluación read-only exploratoria (desarrollo): no modifica pesos, modelo servido, active_weights, trial, apuestas ni baseline; holdout no consultado ni evaluado en desempeño.",
    }
    artifact = {
        "artifact_schema_version": ARTIFACT_SCHEMA_VERSION,
        "run_id": run_id,
        "generated_at_utc": now_iso,
        "comparison_label": COMPARISON_LABEL,
        "evidence_scope": "development_exploratory_only",
        "policy": policy,
        "served_model": catalog,
        "identity": {
            "served_model_fingerprint": served_fp,
            "evaluator_code_sha256": eval_sha,
            "evaluation_code_sha256": eval_sha,
            "policy_version": POLICY_VERSION,
            "policy_definition_sha256": policy_def_hash,
            "source_git_commit": source_git_commit(),
            "dataset_digest": dataset_identity["dataset_digest"],
            "predictive_runtime": {
                "served_model_fingerprint": served_fp,
                "effective_config_sha256": effective_config_sha,
                "config_root": runtime_identity.get("config_root"),
                "runtime_root": runtime_identity.get("runtime_root"),
                "runtime_root_requested": runtime_identity.get("runtime_root_requested"),
                "runtime_root_verified": runtime_identity.get("runtime_root_verified"),
            },
            "separation_note": (
                "Identidades separadas: (a) evaluator_code_sha256 cubre tools/market_selection.py; "
                "(b) predictive_runtime.served_model_fingerprint cubre models/collectors/utils/config y "
                "effective_config_sha256 cubre la configuración efectiva del runtime activo (runtime-root incluido); "
                "(c) dataset_digest cubre solo los datos evaluados. policy_definition_sha256 cubre la política "
                "congelada v3 (que declara supersedes v2 y su hash). La evaluación no modifica el modelo servido ni "
                "sus exclusiones de fingerprint."
            ),
        },
        "source": {
            "db_filename": db_file.name,
            "read_only": True,
            "sqlite_uri": f"file:{quote(db_file.as_posix(), safe='/:')}?mode=ro",
            "consistent_copy": dict(source_copy),
        },
        "source_copy": dict(source_copy),
        "coverage_definitions": coverage_definitions,
        "coverage_by_market": coverage_by_market,
        "fingerprint_exclusions": fingerprint_exclusions_global,
        "confirmatory_protocol": confirmatory_protocol,
        "prior_holdout_consultations": prior_holdout_summary,
        "populations": population_summary,
        "dataset_identity": dataset_identity,
        "time_cuts": {
            "generated_at_utc": now_iso,
            "split_method": "shared_chronological_match_day_blocks_60_20_20",
            "all_days": shared_days,
            "shared_split_days": {
                name: list(shared_split_days.get(name) or []) for name in ("train", "val", "holdout")
            },
            "per_market": {
                m: decision_entries[m].get("time_cuts") for m in MARKETS
            },
        },
        "candidates": {
            "labels": dict(CANDIDATE_LABELS),
            "distribution_parameters": {
                "poisson": "poisson_over_under(mean=projection)",
                "negative_binomial": "negative_binomial_over_under(mean=projection,var=max(projection,std^2))",
                "normal": "truncated_normal_over_under(mean=projection,std=std)",
                "gamma_poisson": "gamma_poisson_over_under(mean=projection,var=max(projection,std^2),n_obs=clamp(std_n/gp_l10,3,35))",
                "platt": "Platt L2 sobre p_model; ajuste solo train/val walk-forward; formulario registrado en cada ajuste",
                "m0": "probabilidad no-vig Power de dos lados registrada al emitir",
            },
            "comparison_spaces": {
                "sin_m0": "probs finales (served/current_stat/platt) y raw_probs (distribuciones crudas vs current_stat); no exige M0",
                "con_m0": "probs mezcladas log-odds con M0 usando stat_weight congelado; incluye m0 como referencia; exige M0 de dos lados",
            },
            "line_source_policy": "decision solo con líneas/cuotas reales al emitir; líneas sintéticas excluidas de decisiones",
        },
        "markets": decision_entries,
        "summary": summary,
        "holdout_ledger_used": False,
        "promotion_ready_markets": [],
        "holdout_consulted": False,
        "holdout_performance_computed": False,
        "no_model_changes": True,
    }
    if persist:
        out_dir.mkdir(parents=True, exist_ok=True)
        runs_dir = out_dir / "runs"
        _write_json_atomic(runs_dir / f"{run_id}.json", artifact)
        _write_json_atomic(out_dir / "latest.json", artifact)
    return artifact


def load_latest_artifact(output_dir: str | Path) -> Optional[Dict[str, Any]]:
    path = Path(output_dir) / "latest.json"
    try:
        if not path.exists():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("artifact_schema_version") == ARTIFACT_SCHEMA_VERSION:
            return data
    except Exception:
        return None
    return None


def artifact_summary_for_api(artifact: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """Return UI-safe summary (no sqlite URI/source path)."""
    if not artifact:
        return None
    summary = dict(artifact.get("summary") or {})
    summary["policy_version"] = artifact.get("policy", {}).get("policy_version") or summary.get("policy_version")
    summary["run_id"] = artifact.get("run_id")
    summary["generated_at_utc"] = artifact.get("generated_at_utc")
    summary["served_model_fingerprint"] = artifact.get("identity", {}).get("served_model_fingerprint")
    summary["evaluation_code_sha256"] = artifact.get("identity", {}).get("evaluation_code_sha256")
    summary["policy_definition_sha256"] = artifact.get("identity", {}).get("policy_definition_sha256")
    summary["dataset_identity"] = artifact.get("dataset_identity")
    summary["source_copy"] = artifact.get("source_copy")
    return summary


def render_console_summary(artifact: Mapping[str, Any]) -> str:
    summary = artifact.get("summary") or {}
    source_copy = artifact.get("source_copy") or {}
    lines = [
        f"Evaluación de selección por mercado — run_id={artifact.get('run_id')} · alcance={summary.get('comparison_label', COMPARISON_LABEL)}",
        f"Fecha UTC: {artifact.get('generated_at_utc')}",
        f"Política: {artifact.get('policy', {}).get('policy_version')} (esquema {artifact.get('artifact_schema_version')}, hash definición {str(artifact.get('policy', {}).get('policy_definition_sha256') or '')[:16]}…) · fingerprint vigente: {artifact.get('identity', {}).get('served_model_fingerprint', '')[:16]}…",
        f"Evaluador: {str(artifact.get('identity', {}).get('evaluation_code_sha256') or '')[:16]}… · config efectiva: {str(artifact.get('identity', {}).get('predictive_runtime', {}).get('effective_config_sha256') or '')[:16]}… · Dataset: {artifact.get('dataset_identity', {}).get('dataset_digest', '')[:16]}… · filas candidatas: {artifact.get('dataset_identity', {}).get('decision_candidate_rows')}",
        f"Copia evaluada: {source_copy.get('copy_filename', '—')} · tipo={source_copy.get('kind')} · creada={source_copy.get('created_at_utc', '—')} · sha256={source_copy.get('sha256', '—')}",
        "Poblaciones: " + ", ".join(
            f"{pop}={info.get('total_rows', 0)}" for pop, info in (artifact.get("populations") or {}).items()
        ),
        f"Exclusiones por fingerprint distinto: {(summary.get('fingerprint_exclusions') or {}).get('rows', 0)} filas en {(summary.get('fingerprint_exclusions') or {}).get('distinct_fingerprints', 0)} fingerprint(s)",
        f"Consumos holdout heredados: {(summary.get('prior_holdout_consultations') or {}).get('previous_consulted_windows', 0)} "
        f"(reconstruidos={(summary.get('prior_holdout_consultations') or {}).get('recovered_consumptions', 0)}, "
        f"indeterminados={(summary.get('prior_holdout_consultations') or {}).get('indeterminate_consumptions', 0)}) · "
        f"holdout consultado={summary.get('holdout_consulted', False)} · protocolo confirmatorio={(summary.get('confirmatory_protocol') or {}).get('status', 'blocked')}",
        "Cobertura por mercado (unidades: oportunidades canónicas; antes de interpretar métricas):",
    ]
    for market in MARKETS:
        cov = (summary.get("coverage_by_market") or {}).get(market) or {}
        exp = cov.get("expanded_coverage") or {}
        res_t = exp.get("resolution_totals") or {}
        cause_t = exp.get("pending_causes_totals") or {}
        ev_t = exp.get("pending_by_event_state_totals") or {}
        lines.append(
            f"  - {MARKET_LABELS_ES[market]}: oportunidades canónicas={cov.get('canonical_opportunities', 0)}"
            f" · con M0={cov.get('with_m0_two_way_valid_opportunities', cov.get('m0_two_way_valid_opportunities', 0))}"
            f" · sin M0={cov.get('without_m0_two_way_valid_opportunities', 0)}"
            f" · filas crudas={cov.get('raw_rows_matching_served_fingerprint', 0)}"
            f" · R8 confirmados={'—' if not exp else res_t.get('resuelta_R8_binaria', 0)}"
            f" · pendientes={'—' if not exp else res_t.get('pendiente', 0)}"
            f" · errores={cause_t.get('error', 0)} · discrepancias={cause_t.get('discrepancia', 0)}"
            f" · ausencia_evidencia={cause_t.get('ausencia_evidencia', 0)} · otra_causa={cause_t.get('otra_causa', 0)}"
            f" · prepartido={ev_t.get('prepartido_al_corte', 0)}"
            f" · iniciado/final_sin_resultado={ev_t.get('iniciado_o_posterior_sin_resultado_al_corte', 0)}"
            f" · partidos_canónicos={cov.get('canonical_matches', 0)} · jornadas_canónicas={cov.get('canonical_match_days', 0)}"
            f" · base_M0={cov.get('base_eligible_opportunities', 0)}"
            f" · no_M0_requerido={cov.get('non_m0_eligible_opportunities', 0)}"
            f" · excluidas_base_M0={cov.get('excluded_opportunities_total', 0)}"
        )
    lines.append("Decisiones: " + ", ".join(f"{k}={v}" for k, v in sorted((summary.get("decision_counts") or {}).items())))
    lines.append("Mercados:")
    for m in summary.get("markets", []):
        dec = m.get("decision") or {}
        elig = m.get("eligibility") or {}
        lines.append(
            f"  - {m.get('label')}: {dec.get('status')} · elegibles={elig.get('base_eligible_rows', 0)}"
            f" · resueltos={elig.get('resolved_rows', 0)} · pendientes={elig.get('pending_rows', 0)}"
        )
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Evaluación read-only de selección estadística por mercado (sin cambios de modelo/pesos/trial)."
    )
    parser.add_argument("--db", default=config.DB_PATH, help="Ruta SQLite de solo lectura.")
    parser.add_argument("--output-dir", default=None, help="Directorio local de artefactos (por defecto data/market_evaluations junto a la DB).")
    parser.add_argument("--runtime-root", default=str(_RUNTIME_ROOT) if _RUNTIME_ROOT else None, help="Raíz de runtime verificada (config/models/utils) cuyas emisiones se evalúan; debe pasarse al arrancar el proceso.")
    parser.add_argument("--bootstrap-samples", type=int, default=DEFAULT_BOOTSTRAP_SAMPLES)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--n-bins", type=int, default=DEFAULT_N_BINS)
    parser.add_argument("--json", action="store_true", help="Imprimir el resumen JSON además del resumen legible.")
    parser.add_argument("--no-write", action="store_true", help="No escribir artefactos/ledger/registro (solo inspección).")
    parser.add_argument("--now", default=None, help="Timestamp UTC ISO opcional para reproducibilidad de pruebas.")
    parser.add_argument(
        "--copy-metadata",
        default=None,
        help="JSON con identidad/fecha/hash de la copia consistente evaluada (sqlite3 backup API).",
    )
    args = parser.parse_args(argv)
    now = _parse_ts(args.now) if args.now else None
    copy_metadata = None
    if args.copy_metadata:
        copy_meta_path = Path(args.copy_metadata)
        if not copy_meta_path.exists():
            raise FileNotFoundError(f"Metadato de copia no encontrado: {copy_meta_path}")
        copy_metadata = json.loads(copy_meta_path.read_text(encoding="utf-8"))
    artifact = evaluate_market_selection(
        args.db,
        output_dir=args.output_dir,
        now=now,
        bootstrap_samples=max(50, int(args.bootstrap_samples)),
        seed=int(args.seed),
        n_bins=max(2, int(args.n_bins)),
        persist=not args.no_write,
        copy_metadata=copy_metadata,
    )
    print(render_console_summary(artifact))
    if args.json:
        print(json.dumps(artifact["summary"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
