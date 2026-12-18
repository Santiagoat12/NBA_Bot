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
* Selection uses chronological train/validation/holdout blocks. Hyper-
  parameters/calibration never see the holdout; the holdout is consulted once
  per market/candidate/window and recorded in a local ledger (repeated runs
  with identical data reuse the archived result instead of treating the
  holdout as fresh).
* The output is a decision, not an automatic promotion. No weights, served
  model, trial, bets or DB state are changed by this module.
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

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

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
from utils.model_identity import model_fingerprint  # noqa: E402

POLICY_VERSION = "market_selection_policy_v2"
LEGACY_POLICY_VERSION = "market_selection_policy_v1"
LEGACY_POLICY_DEFINITION_SHA256 = "c39e706fdfb195f465faba19bc3a59b1947089134f3f3925c07c42c978e23dc7"
ARTIFACT_SCHEMA_VERSION = "market_selection_artifact_v2"
LEDGER_SCHEMA_VERSION = "market_selection_holdout_ledger_v2"
HOLDOUT_LEDGER_FILENAME = "holdout_ledger_v2.json"
PROMOTION_REGISTRY_FILENAME = "promotion_proposals_v2.json"
LEGACY_HOLDOUT_LEDGER_FILENAME = "holdout_ledger.json"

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

STATUS_LABELS = {
    "conservar_modelo_vigente": "Conservar modelo vigente",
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
        "status_labels": dict(STATUS_LABELS),
        "primary_metric": (
            "Diferencia pareada de Brier Score (candidato - vigente) en probabilidad final condicional a no-push, "
            "sobre filas WON/LOST R8 verificadas. Negativa favorece al candidato. En holdout exige IC bootstrap "
            f"al {BOOTSTRAP_HOLDOUT_CONFIDENCE*100:.4f}% (Bonferroni sobre {HOLDOUT_MARKET_COUNT} mercados) "
            "completamente por debajo de 0."
        ),
        "safety_metrics": [
            "Log Loss pareado: el punto debe ser <= 0 y el extremo superior del IC 95% <= +0.01 (tolerancia de no degradación).",
            "ECE (10 bins) del candidato <= ECE del vigente + 0.01 en la misma población emparejada.",
            "Cobertura de candidato reportada; si falta en filas emparejadas se reduce la intersección y se informa la pérdida.",
            "Sin ROÍ ni hit rate en la regla de decisión.",
        ],
        "validation_selection": (
            "Un único challenger por mercado: se evalúan candidatos de distribución disponibles (excluyendo familias "
            "idénticas al vigente) y Platt si hay datos suficientes; se ordena por Brier pareado de validación y solo "
            "pasa a holdout el mejor que cumpla superioridad Brier (IC95% < 0) y seguridad (LogLoss/ECE). "
            "La calibración Platt usa ajuste walk-forward en validación y reajuste solo con train+val antes del holdout."
        ),
        "policy_lineage": {
            "supersedes": LEGACY_POLICY_VERSION,
            "legacy_policy_definition_sha256": LEGACY_POLICY_DEFINITION_SHA256,
            "change_summary": (
                "v2 corrige el acoplamiento de poblaciones de v1: las comparaciones que no requieren M0 "
                "(calibración Platt sobre p_model, vigente vs componente estadístico y distribuciones crudas vs "
                "componente estadístico del vigente) se evalúan sobre oportunidades elegibles con resultado sin "
                "exigir M0; las comparaciones con M0 y los challengers de distribución mezclados para producción "
                "se restringen a la intersección con M0 válido de dos lados. Añade tabla de cobertura cruzada "
                "resolución x M0 y usa ledger/registro v2 separados para no sobrescribir artefactos v1."
            ),
        },
        "comparison_populations": {
            "sin_requisito_m0": {
                "definition": (
                    "Oportunidades canónicas diagnostic/prospective del fingerprint vigente que pasan emisión "
                    "prepartido, payload congelado íntegro, incumbente válido, lado/línea, linaje pre-emisión y "
                    "verificación de resultado (las pendientes se reportan; las WON/LOST R8 se usan para métricas "
                    "en validation). No exige M0."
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
                "holdout": "No se consulta holdout para estos contrastes de desarrollo/validación.",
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
            },
        },
        "comparison_procedure": (
            "Dos contrastes separados con la misma población para todos los participantes de cada contraste: "
            "(a) sin requisito M0 sobre oportunidades elegibles con resultado (comparaciones de calibración y "
            "componentes/distribuciones crudas); (b) con M0 sobre la intersección con M0 válido (referencia M0 y "
            "challengers finales mezclados para la decisión de promoción). Cada fila emparejada requiere ambos "
            "participantes disponibles; se reportan cobertura, pérdidas e intersección. Bootstrap de diferencias "
            "pareadas remuestreando partidos completos (match_key), semilla fija y número de remuestreos registrado."
        ),
        "dependence": (
            "Las observaciones del mismo partido comparten ritmo, lesiones y resultado; el bootstrap agrupa por match_key. "
            "Los días de partido definen los bloques cronológicos y se reportan partidos/jornadas/jugadores independientes. "
            "La dependencia residual entre jornadas (equipos en back-to-back, forma temporal, misma temporada) no se "
            "elimina con el bootstrap por partido; los bloques cronológicos y la validación walk-forward de Platt "
            "mitigan fuga temporal, pero los IC no modelan correlación serial entre jornadas."
        ),
        "multiplicity_control": (
            "Secuencia: selección de un solo challenger con validación (sin mirar holdout) y, si pasa, una única prueba "
            f"en holdout por mercado. Entre los {HOLDOUT_MARKET_COUNT} mercados se aplica Bonferroni: "
            f"alpha_familia={HOLDOUT_FAMILY_ALPHA}, alpha_por_mercado={HOLDOUT_FAMILY_ALPHA/HOLDOUT_MARKET_COUNT:.5f}; "
            "el IC de Brier en holdout se calcula a esa confianza ajustada."
        ),
        "splits": {
            "method": "chronological_match_day_blocks",
            "ratios": dict(SPLIT_RATIOS),
            "selection_splits": list(SELECTION_SPLITS),
            "holdout_split": HOLDOUT_SPLIT,
            "test_used_for_tuning": False,
            "minimum_days_for_three_blocks": 3,
        },
        "sufficiency": (
            "No se usa un mínimo fijo como garantía ni se trata 'tres bloques' como suficiencia por sí sola. "
            "Para contraste sin M0 se exige población elegible con linaje congelado, tres bloques cronológicos y "
            "resultados R8 WON/LOST en train/validación; Platt además exige entradas válidas, >= "
            f"{CALIBRATION_MIN_FIT_ROWS} filas de ajuste con ambas clases y ajuste estrictamente anterior a cada día "
            "de validación/holdout. Para contraste con M0 y decisión de promoción se exige además intersección con M0 "
            "de dos lados, train con resultados R8, validación con >=2 clusters de partido y holdout solo se consulta "
            "cuando tiene resultados R8 y >=2 clusters emparejados; si falta algo o los IC no son calculables se "
            "responde evidencia_insuficiente. La ausencia de M0 no exime de estos requisitos a Platt."
        ),
        "unresolved_coverage_categories": (
            "resuelta_R8_binaria (WON/LOST verificados), pendiente (sin resultado R8 final), "
            "resuelta_R8_otras (VOID/EXCLUDED verificados), resultado_no_verificado_R8 (resultado registrado sin "
            "evidencia R8 válida) y excluida_pre_resultado (timing/payload/incumbente/lado-línea/linaje). "
            "Las causas de pendiente son excluyentes: error, discrepancia, ausencia_evidencia, otra_causa."
        ),
        "holdout_ledger": {
            "filename": HOLDOUT_LEDGER_FILENAME,
            "legacy_v1_filename": LEGACY_HOLDOUT_LEDGER_FILENAME,
            "legacy_v1_preserved": True,
            "note": "v2 usa un ledger separado; el ledger v1 existente no se sobrescribe ni se reutiliza como ventana v2.",
        },
        "degradation_policy": (
            "Si validación no muestra un challenger elegible se conserva el vigente. Si el holdout no confirma Brier o "
            "degrada LogLoss/ECE se conserva el vigente. Resultados contradictorios nunca promueven. "
            "Promoción operativa separada: no se cambian pesos, modelo servido, trial, apuestas ni baseline."
        ),
        "probability_space": PROBABILITY_SPACE,
        "push_policy": (
            "Las probabilidades y métricas binarias usan P(ganar | no push) (WON=1, LOST=0); los VOID/push verificados "
            "se excluyen de Brier/LogLoss y se informa su tasa. EV usa (1-p_push)*p_condicional*cuota-1. "
            "No se mezclan probabilidades condicionales con incondicionales; p_unconditional = p_cond*(1-p_push) se "
            "reporta solo como referencia."
        ),
        "lineage_policy": (
            "Población de decisión: populations diagnostic/prospective con provenance verificada y model_fingerprint "
            "igual al vigente. Filas legacy_imported se reportan aparte y se excluyen de decisiones (sin linaje durable, "
            "modelos 4.1-4.2 y resultados históricos ESPN de una sola fuente). diagnostic no se denomina prospective. "
            "Se exige linaje completo a snapshots pre-emisión (roles requeridos, captura<=emisión, hash y fingerprint)."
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
            "requires": [
                "Estado candidato_confirmado_evaluacion_reservada_elegible_promocion",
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
        "m0_required_for_this_contrast": False,
        "used_for_final_promotion": False,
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
) -> Dict[str, Any]:
    """Contraste de desarrollo/validación sin requisito M0 (policy v2).

    Todas las filas elegibles (con o sin M0) se dividen cronológicamente por
    jornada. Las métricas de este bloque usan solo validación; el holdout no se
    consulta. Platt exige ajuste previo con >= CALIBRATION_MIN_FIT_ROWS filas y
    ambas clases. Las distribuciones crudas se comparan contra el componente
    estadístico del vigente (misma población emparejada), no contra M0.
    """
    rows = []
    for r in eligible_rows:
        local = dict(r)
        local["m0_valid"] = bool(r.get("m0_valid"))
        rows.append(local)
    days = sorted({str(r.get("match_day")) for r in rows if r.get("match_day")})
    split_days = _split_days(days)
    has_three_blocks = bool(split_days["train"] and split_days["val"] and split_days["holdout"])
    day_to_split = {day: name for name, values in split_days.items() for day in values}
    for r in rows:
        r["split"] = day_to_split.get(str(r.get("match_day") or ""), "unsplit")
    resolved = [r for r in rows if r.get("status") == "resolved"]
    counts = {
        "eligible_rows": len(rows),
        "eligible_with_m0": sum(1 for r in rows if r.get("m0_valid")),
        "eligible_without_m0": sum(1 for r in rows if not r.get("m0_valid")),
        "resolved_rows": len(resolved),
        "resolved_with_m0": sum(1 for r in resolved if r.get("m0_valid")),
        "resolved_without_m0": sum(1 for r in resolved if not r.get("m0_valid")),
        "train_resolved_rows": sum(1 for r in resolved if r.get("split") == "train"),
        "validation_resolved_rows": sum(1 for r in resolved if r.get("split") == "val"),
        "holdout_resolved_rows": sum(1 for r in resolved if r.get("split") == "holdout"),
        "validation_clusters": len({
            str(r.get("match_key") or "") for r in resolved if r.get("split") == "val" and r.get("match_key")
        }),
        "match_days": len(days),
    }
    out: Dict[str, Any] = {
        "population": "eligible_sin_requisito_m0",
        "m0_required": False,
        "holdout_consulted": False,
        "units": "oportunidades canónicas diagnostic/prospective del fingerprint vigente",
        "counts": counts,
        "time_cuts": {
            "all_days": days,
            **{name: {"days": list(split_days[name])} for name in ("train", "val", "holdout")},
        },
        "split_method": "chronological_match_day_blocks_60_20_20",
        "aliases": {},
        "walk_forward_platt_fits": [],
        "contrasts": {},
        "status": "evidencia_insuficiente",
        "missing": [],
        "note": (
            "Contrastes sin M0 para calibración/componentes/distribuciones crudas. No sustituyen la confirmación "
            "de un challenger final mezclado con M0; el holdout reservado no se consulta en este bloque."
        ),
    }
    if not has_three_blocks:
        out["missing"].append(
            f"Jornadas elegibles suficientes para separar train/val/holdout (hay {len(days)} jornada(s); "
            "se requieren al menos 3 bloques cronológicos)."
        )
        return out
    train_res = [r for r in resolved if r.get("split") == "train"]
    val_res = [r for r in resolved if r.get("split") == "val"]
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

    population_n = len(val_res)
    out["contrasts"]["served_vs_current_stat"] = _paired_contrast(
        val_res,
        candidate_id="current_stat", reference_id="served",
        value_fn=final_value, space="final_condicional_no_push_sin_m0",
        population_n=population_n, bootstrap_samples=bootstrap_samples, seed=seed, n_bins=n_bins,
    )
    out["contrasts"]["served_vs_platt"] = _paired_contrast(
        val_res,
        candidate_id="platt", reference_id="served",
        value_fn=final_value, space="final_condicional_no_push_calibracion_sin_m0",
        population_n=population_n, bootstrap_samples=bootstrap_samples, seed=seed, n_bins=n_bins,
    )
    for cid in raw_challengers:
        out["contrasts"][f"raw_{cid}_vs_current_stat"] = _paired_contrast(
            val_res,
            candidate_id=cid, reference_id="current_stat",
            value_fn=raw_value, space="componente_estadistico_crudo_sin_mezcla_m0",
            population_n=population_n, bootstrap_samples=bootstrap_samples, seed=seed, n_bins=n_bins,
        )
    any_pairs = any((block.get("paired_n") or 0) > 0 for block in out["contrasts"].values())
    if any_pairs:
        out["status"] = "contrastes_sin_m0_disponibles"
    else:
        out["missing"].append(
            "Filas emparejadas con resultado en validación para contrastes sin M0 (componente estadístico/Platt)."
        )
    return out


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
        "candidate_id": candidate_id,
        "candidate_label": CANDIDATE_LABELS.get(candidate_id) if candidate_id else None,
        "incumbent_retained": incumbent_retained,
        "promotion_eligible": status_code == "candidato_confirmado_evaluacion_reservada_elegible_promocion",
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
) -> Dict[str, Any]:
    # Split chronological blocks over every eligible issued row (including pending).
    days = [r["match_day"] for r in base_rows if r.get("match_day")]
    split_days = _split_days(days)
    has_three_blocks = bool(split_days["train"] and split_days["val"] and split_days["holdout"])
    split_set = {
        name: set(values) for name, values in split_days.items()
    }
    day_to_split = {
        day: name for name, values in split_days.items() for day in values
    }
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
    common_entry: Dict[str, Any] = {
        "market": market,
        "market_label": MARKET_LABELS_ES.get(market, market),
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
        "split_method": "chronological_match_day_blocks_60_20_20",
        "splits": split_summary,
        "time_cuts": {
            "all_days": sorted(set(days)),
            **{name: {"days": list(split_days[name])} for name in ("train", "val", "holdout")},
        },
        "lineage_validation": "structural+hash de snapshots pre-emisión; ver policy.lineage_policy",
        "holdout_state": {
            "consulted": False,
            "reused_archived_result": False,
            "window_key": None,
            "rows_digest": None,
            "consulted_at": None,
            "status": "not_consulted",
        },
        "calibration": {"platt_train_fit": None, "walk_forward_validation": [], "holdout_fit": None},
        "validation": {"candidates": {}},
        "holdout": {"evaluated": False, "selected_candidate": None, "paired": None},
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
    }

    # Structural validity checks before declaring insufficient/invalid.
    if not base_rows:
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
            if funnel.get("m0_unavailable", 0) or funnel.get("one_sided_market_no_fair_price", 0):
                reason_codes.append("mercado_sin_par_over_under_valido_para_M0")
            if funnel.get("unverified_result_r8", 0):
                reason_codes.append("resultados_sin_verificacion_R8_suficiente")
            missing = ["Filas diagnostic/prospective del fingerprint vigente con M0 de dos lados, linaje verificado y (cuando existan) resultados R8 confirmados."]
            if funnel.get("one_sided_market_no_fair_price", 0) or funnel.get("m0_unavailable", 0):
                missing.append(f"Pares Over/Under válidos para M0: {funnel.get('m0_unavailable', 0) + funnel.get('one_sided_market_no_fair_price', 0)} filas quedaron fuera por mercado unilateral/sin M0.")
            what_next = ["Acumular pares Over/Under reales con resultados finales R8 confirmados antes de decidir."]
            summary_text = (
                f"No hay población elegible suficiente para {MARKET_LABELS_ES[market]}: "
                f"{candidate_rows_seen} filas candidatas, 0 con todos los requisitos de mercado, linaje y resultado."
            )
        decision = _empty_decision(
            market, status, reason_codes=reason_codes, missing=missing, what_next=what_next,
            incumbent_retained=True, evidence_summary=summary_text,
        )
        common_entry["decision"] = decision
        common_entry["promotion_proposal"] = {
            "status": "none",
            "eligible": False,
            "note": "No hay propuesta: la decisión conserva el modelo vigente.",
        }
        common_entry["candidates_evaluated"] = []
        common_entry["summary_evidence"] = summary_text
        common_entry["evidence_state"] = {"has_metrics": False}
        return common_entry

    if not has_three_blocks:
        decision = _empty_decision(
            market, "evidencia_insuficiente",
            reason_codes=["no_hay_tres_bloques_cronologicos_de_jornadas"],
            missing=[f"Jornadas elegibles suficientes para separar train/val/holdout (hay {len(set(days))} jornada(s); se requieren al menos 3 bloques)."],
            what_next=["Acumular al menos tres jornadas elegibles con resultados R8 verificados para validación y evaluación reservada."],
            evidence_summary=(
                f"Hay {len(base_rows)} filas elegibles de {MARKET_LABELS_ES[market]} en {len(set(days))} jornada(s), "
                "pero no se pueden formar tres bloques cronológicos; se conserva el modelo vigente."
            ),
        )
        common_entry["decision"] = decision
        common_entry["promotion_proposal"] = {"status": "none", "eligible": False, "note": "Evidencia insuficiente."}
        common_entry["candidates_evaluated"] = []
        common_entry["summary_evidence"] = decision["summary"]
        common_entry["evidence_state"] = {"has_metrics": False}
        return common_entry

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
        common_entry["promotion_proposal"] = {"status": "none", "eligible": False, "note": "Evidencia insuficiente."}
        common_entry["candidates_evaluated"] = []
        common_entry["summary_evidence"] = decision["summary"]
        common_entry["evidence_state"] = {"has_metrics": False}
        return common_entry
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
        common_entry["promotion_proposal"] = {"status": "none", "eligible": False, "note": "Evidencia insuficiente."}
        common_entry["candidates_evaluated"] = []
        common_entry["summary_evidence"] = decision["summary"]
        common_entry["evidence_state"] = {"has_metrics": False}
        return common_entry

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
        brier_mean = diff.get("brier_difference", {}).get("mean")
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
        val_candidate_results[cand] = {
            "candidate": cand,
            "label": CANDIDATE_LABELS.get(cand, cand),
            "paired_n": len(paired),
            "paired_clusters": len({r["match_key"] for r in paired}),
            "coverage_pct": round(len(paired) / len(val_resolved) * 100.0, 2) if val_resolved else 0.0,
            "metrics": cand_met,
            "incumbent_metrics_on_paired": inc_met,
            "paired_differences": diff,
            "selection_eligibility": {
                "eligible_for_holdout": eligible,
                "primary_brier_ci_upper_below_zero": primary_ok,
                "safety_log_loss_ok": safety_ll_ok,
                "safety_ece_ok": safety_ece_ok,
                "reasons": reasons,
            },
        }
    common_entry["validation"]["candidates"] = val_candidate_results
    common_entry["metrics"]["validation"] = val_prob_metrics
    common_entry["metrics"]["validation_projection"] = projection_metrics(
        [r for r in val_resolved]
    )
    common_entry["projection_metrics"] = {
        "train": projection_metrics(train_resolved),
        "val": projection_metrics(val_resolved),
        "holdout": projection_metrics(holdout_resolved),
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
    # Descriptive flat-unit ROI of incumbent on validation paired rows (never selection).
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
        "n_priced": len(priced_roi),
        "flat_unit_roi_pct": round(float(np.mean(priced_roi)) * 100.0, 4) if priced_roi else None,
        "used_for_selection": False,
        "note": "Solo descriptivo sobre cuotas reales registradas al emitir; no demuestra rentabilidad ni participa en la decisión.",
    }

    # Challenger selection from validation only.
    eligible_challengers = [
        c for c in challengers
        if val_candidate_results.get(c, {}).get("selection_eligibility", {}).get("eligible_for_holdout")
    ]
    selected_candidate: Optional[str] = None
    selection_reason: str
    if eligible_challengers:
        def _rank_key(cid: str):
            res = val_candidate_results[cid]
            return (
                res["paired_differences"]["brier_difference"]["mean"],
                res["paired_differences"]["log_loss_difference"]["mean"],
                cid,
            )
        selected_candidate = sorted(eligible_challengers, key=_rank_key)[0]
        selection_reason = "mejor_challenger_elegible_en_validacion"
    else:
        # If no challenger could be paired/measured at all, comparison invalid.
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
            common_entry["promotion_proposal"] = {"status": "none", "eligible": False, "note": "Comparación inválida."}
            common_entry["summary_evidence"] = decision["summary"]
            common_entry["evidence_state"] = {"has_metrics": True}
            return common_entry
        if not any_ci:
            decision = _empty_decision(
                market, "evidencia_insuficiente",
                reason_codes=["incertidumbre_no_calculable_en_validacion"],
                missing=["Al menos 2 partidos emparejados por bloque para estimar incertidumbre bootstrap."],
                what_next=["Acumular resultados R8 de más partidos en validación; no se consulta holdout."],
                evidence_summary=(
                    f"La validación de {MARKET_LABELS_ES[market]} no permite estimar incertidumbre pareada con los datos disponibles."
                ),
            )
            common_entry["decision"] = decision
            common_entry["candidates_evaluated"] = []
            common_entry["promotion_proposal"] = {"status": "none", "eligible": False, "note": "Evidencia insuficiente."}
            common_entry["summary_evidence"] = decision["summary"]
            common_entry["evidence_state"] = {"has_metrics": True}
            return common_entry
        # Valid comparison, no challenger superior -> conservar vigente.
        decision = _empty_decision(
            market, "conservar_modelo_vigente",
            reason_codes=["ningun_candidato_supera_al_vigente_en_validacion"],
            missing=[],
            what_next=[
                "No hay base para cambiar el modelo de este mercado. "
                "Seguir acumulando resultados R8 de nuevas jornadas para futuras evaluaciones.",
            ],
            incumbent_retained=True,
            evidence_summary=(
                f"En {MARKET_LABELS_ES[market]}, ningún candidato disponible superó al vigente en validación "
                f"con la regla preregistrada; se conserva el modelo actual. "
                f"Alternativas comparadas: {', '.join(CANDIDATE_LABELS.get(c, c) for c in challengers)}."
            ),
        )
        decision["validation_candidates_compared"] = list(challengers)
        common_entry["decision"] = decision
        common_entry["candidates_evaluated"] = list(challengers)
        common_entry["promotion_proposal"] = {"status": "none", "eligible": False, "note": "Se conserva el modelo vigente."}
        common_entry["summary_evidence"] = decision["summary"]
        common_entry["evidence_state"] = {"has_metrics": True}
        return common_entry

    # There is a selected challenger from validation. Fit Platt on train+val if selected.
    holdout_fit = None
    if selected_candidate == "platt":
        pre_holdout_rows = [r for r in resolved_rows if r.get("split") in ("train", "val")]
        holdout_fit = fit_platt_calibrator(pre_holdout_rows, selection_split="val") if pre_holdout_rows else {
            "available": False, "reason": "no_pre_holdout_rows", "selection_split": "val", "n_fit": 0,
            "method": "platt_logistic_l2_v1",
        }
        if not holdout_fit.get("available"):
            decision = _empty_decision(
                market, "candidato_superior_validacion_pendiente_confirmacion",
                reason_codes=["calibracion_platt_no_disponible_para_holdout"],
                missing=["Datos suficientes para reajustar Platt solo con train+val antes del holdout."],
                what_next=["Mantener candidato en observación; no se consulta el holdout sin calibración válida."],
                candidate_id=selected_candidate,
                incumbent_retained=True,
                evidence_summary=(
                    f"{CANDIDATE_LABELS[selected_candidate]} fue el mejor en validación para {MARKET_LABELS_ES[market]}, "
                    "pero no pudo calibrarse con datos pre-holdout; queda pendiente de confirmación."
                ),
            )
            common_entry["calibration"]["holdout_fit"] = holdout_fit
            common_entry["decision"] = decision
            common_entry["candidates_evaluated"] = list(challengers)
            common_entry["promotion_proposal"] = _promotion_proposal(decision, market, run_id, served_fp, selected_candidate, dataset_digest)
            common_entry["summary_evidence"] = decision["summary"]
            common_entry["evidence_state"] = {"has_metrics": True, "selected_candidate": selected_candidate}
            return common_entry
        common_entry["calibration"]["holdout_fit"] = holdout_fit
        for r in holdout_resolved:
            r["probs"]["platt"] = apply_platt(holdout_fit, r["p_model"])

    # Add validation differences for selected candidate if not already; all already in val_candidate_results.
    holdout_ready = bool(holdout_resolved) and len({r["match_key"] for r in holdout_resolved}) >= 2
    selected_label = CANDIDATE_LABELS.get(selected_candidate, selected_candidate)
    if not holdout_ready:
        decision = _empty_decision(
            market, "candidato_superior_validacion_pendiente_confirmacion",
            reason_codes=["holdout_sin_resultados_R8_verificados_suficientes"],
            missing=[
                f"Resultados R8 verificados en el bloque reservado (holdout) con al menos 2 partidos; "
                f"actualmente hay {len(holdout_resolved)} filas resueltas en "
                f"{len({r['match_key'] for r in holdout_resolved})} partidos."
            ],
            what_next=[
                "Esperar y verificar resultados R8 del bloque reservado; entonces repetir la evaluación para la confirmación única.",
            ],
            candidate_id=selected_candidate,
            incumbent_retained=True,
            evidence_summary=(
                f"{selected_label} superó al vigente en validación para {MARKET_LABELS_ES[market]}; "
                "el bloque reservado aún no tiene resultados R8 suficientes, así que no se confirma ni se promociona."
            ),
        )
        common_entry["decision"] = decision
        common_entry["candidates_evaluated"] = list(challengers)
        common_entry["promotion_proposal"] = _promotion_proposal(decision, market, run_id, served_fp, selected_candidate, dataset_digest)
        common_entry["summary_evidence"] = decision["summary"]
        common_entry["evidence_state"] = {"has_metrics": True, "selected_candidate": selected_candidate}
        return common_entry

    # Holdout ledger: identical inputs reuse archived consultation; same window with
    # different rows is never treated as intact.
    window_key = _sha256_json({
        "policy_version": POLICY_VERSION,
        "market": market,
        "served_fingerprint": served_fp,
        "split_dates": {
            "train": split_days["train"],
            "val": split_days["val"],
            "holdout": split_days["holdout"],
        },
        "challenger": selected_candidate,
    })
    holdout_rows_digest = _sha256_json([
        {
            "id": r["id"], "result": r["result"], "y": r["y"], "match_key": r["match_key"],
            "line": r["line"], "side": r["side"], "p_model": r["p_model"],
            "projection": r.get("projection"), "std": r.get("std"),
            "odds": r.get("odds"), "p_market": r.get("m0"),
        }
        for r in sorted(holdout_resolved, key=lambda x: str(x["id"]))
    ])
    ledger_path = output_dir / HOLDOUT_LEDGER_FILENAME
    ledger = _load_json_file(ledger_path, default={"schema_version": LEDGER_SCHEMA_VERSION, "consulted": {}})
    if not isinstance(ledger.get("consulted"), dict):
        ledger = {"schema_version": LEDGER_SCHEMA_VERSION, "consulted": {}}
    archived = ledger["consulted"].get(window_key)
    if isinstance(archived, dict):
        if str(archived.get("rows_digest") or "") == holdout_rows_digest:
            # Reuse archived consultation result (deterministic repeat; do not re-consult).
            archived_decision = archived.get("decision") or {}
            status = archived_decision.get("status") or "evidencia_insuficiente"
            reason_codes = list(archived_decision.get("reason_codes") or ["holdout_archived_result_reused"])
            status = str(status)
            decision = _empty_decision(
                market, status,
                reason_codes=reason_codes + ["resultado_holdout_archivado_reutilizado"],
                missing=archived_decision.get("missing") or [],
                what_next=archived_decision.get("what_next") or [],
                candidate_id=selected_candidate,
                incumbent_retained=status != "candidato_confirmado_evaluacion_reservada_elegible_promocion",
                evidence_summary=archived_decision.get("summary") or (
                    f"Se reutiliza la consulta única registrada del holdout para {MARKET_LABELS_ES[market]}."
                ),
            )
            holdout_comparison = archived.get("holdout_comparison")
            holdout_state = {
                "consulted": True,
                "reused_archived_result": True,
                "window_key": window_key,
                "rows_digest": holdout_rows_digest,
                "consulted_at": archived.get("consulted_at"),
                "archived_status": status,
                "status": "archived_consultation_reused",
            }
            common_entry["holdout_state"] = holdout_state
            common_entry["holdout"] = {
                "evaluated": True,
                "selected_candidate": selected_candidate,
                "paired": holdout_comparison,
                "confirmation": archived_decision.get("confirmation"),
                "reused_archived_result": True,
            }
            common_entry["holdout_metrics_consulted_once"] = True
            common_entry["decision"] = decision
            common_entry["candidates_evaluated"] = list(challengers)
            common_entry["promotion_proposal"] = archived_decision.get("promotion_proposal") or _promotion_proposal(
                decision, market, run_id, served_fp, selected_candidate, dataset_digest
            )
            common_entry["summary_evidence"] = decision["summary"]
            common_entry["evidence_state"] = {"has_metrics": True, "selected_candidate": selected_candidate}
            return common_entry
        # Same holdout window already consulted with mutated/different rows: refuse to re-test.
        decision = _empty_decision(
            market, "evidencia_insuficiente",
            reason_codes=["holdout_ventana_ya_consultada_con_datos_distintos"],
            missing=["Un holdout intacto: esta ventana cronológica ya fue consultada antes y sus filas cambiaron."],
            what_next=[
                "No reutilizar esta ventana como holdout limpio; iniciar un experimento/evaluación preregistrada nueva si corresponde.",
            ],
            candidate_id=selected_candidate,
            incumbent_retained=True,
            evidence_summary=(
                f"La ventana de holdout de {MARKET_LABELS_ES[market]} ya fue consultada con datos distintos; "
                "no se vuelve a usar como si estuviera intacta. Se conserva el modelo vigente."
            ),
        )
        common_entry["holdout_state"] = {
            "consulted": False,
            "reused_archived_result": False,
            "window_key": window_key,
            "rows_digest": holdout_rows_digest,
            "consulted_at": archived.get("consulted_at"),
            "status": "already_consulted_with_different_rows",
            "conflict": True,
        }
        common_entry["decision"] = decision
        common_entry["candidates_evaluated"] = list(challengers)
        common_entry["promotion_proposal"] = {"status": "none", "eligible": False, "note": "Holdout contaminado/reutilizado."}
        common_entry["summary_evidence"] = decision["summary"]
        common_entry["evidence_state"] = {"has_metrics": True, "selected_candidate": selected_candidate}
        return common_entry

    # First (and only) consultation of this holdout window for this market/candidate.
    holdout_diff = paired_loss_differences(
        holdout_resolved, candidate_key=selected_candidate, incumbent_key="served",
        bootstrap_samples=bootstrap_samples, seed=seed,
        confidence_levels=(VALIDATION_CONFIDENCE, BOOTSTRAP_HOLDOUT_CONFIDENCE),
    )
    holdout_paired = [
        r for r in holdout_resolved
        if _prob(r["probs"].get(selected_candidate)) is not None and _prob(r["probs"].get("served")) is not None
    ]
    cand_probs = [float(r["probs"][selected_candidate]) for r in holdout_paired]
    inc_probs = [float(r["probs"]["served"]) for r in holdout_paired]
    ys_hold = [float(r["y"]) for r in holdout_paired]
    hold_cand_met = probability_metrics(cand_probs, ys_hold, n_bins=n_bins)
    hold_inc_met = probability_metrics(inc_probs, ys_hold, n_bins=n_bins)
    holdout_metrics = {
        "served": hold_inc_met,
        "selected_candidate": hold_cand_met,
        "selected_candidate_id": selected_candidate,
    }
    common_entry["metrics"]["holdout"] = holdout_metrics
    common_entry["metrics"]["holdout_projection"] = projection_metrics(holdout_resolved)
    common_entry["metrics"]["holdout_incumbent_components"] = {
        "served_vs_m0": paired_loss_differences(
            holdout_resolved, candidate_key="served", incumbent_key="m0",
            bootstrap_samples=bootstrap_samples, seed=seed,
        ),
        "current_stat_vs_m0": paired_loss_differences(
            holdout_resolved, candidate_key="current_stat", incumbent_key="m0",
            bootstrap_samples=bootstrap_samples, seed=seed,
        ),
    }
    adjusted_key = f"{BOOTSTRAP_HOLDOUT_CONFIDENCE:.6f}"
    brier_adj_ci = (holdout_diff.get("brier_difference", {}).get("ci") or {}).get(adjusted_key)
    brier95_ci = (holdout_diff.get("brier_difference", {}).get("ci") or {}).get(f"{VALIDATION_CONFIDENCE:.6f}")
    ll_ci = (holdout_diff.get("log_loss_difference", {}).get("ci") or {}).get(f"{VALIDATION_CONFIDENCE:.6f}")
    ll_mean = holdout_diff.get("log_loss_difference", {}).get("mean")
    brier_mean = holdout_diff.get("brier_difference", {}).get("mean")
    if not holdout_paired or not brier_adj_ci:
        # Holdout has clusters but not paired/available candidate rows -> pending.
        decision = _empty_decision(
            market, "candidato_superior_validacion_pendiente_confirmacion",
            reason_codes=["holdout_sin_filas_emparejadas_suficientes"],
            missing=["Filas emparejadas vigente/candidato con resultados R8 en holdout y >=2 clusters."],
            what_next=["Completar resultados/insumos del bloque reservado; no se confirma todavía."],
            candidate_id=selected_candidate,
            incumbent_retained=True,
            evidence_summary=(
                f"{selected_label} fue superior en validación para {MARKET_LABELS_ES[market]}, pero el holdout "
                "no tiene filas emparejadas suficientes; queda pendiente de confirmación."
            ),
        )
        confirmation = {"confirmed": False, "status": "pending_insufficient_paired_rows", "reasons": ["holdout_paired_insufficient"]}
        holdout_state = {
            "consulted": False,
            "reused_archived_result": False,
            "window_key": window_key,
            "rows_digest": holdout_rows_digest,
            "consulted_at": None,
            "status": "holdout_insufficient_paired_rows",
        }
    else:
        primary_ok = bool(brier_adj_ci[1] < 0)
        safety_ll_ok = bool(ll_mean is not None and ll_mean <= 0 and ll_ci and ll_ci[1] <= 0.01)
        safety_ece_ok = bool(
            hold_cand_met.get("ece") is not None and hold_inc_met.get("ece") is not None
            and hold_cand_met["ece"] <= hold_inc_met["ece"] + 0.01
        )
        confirmed = bool(primary_ok and safety_ll_ok and safety_ece_ok)
        reasons = []
        if not primary_ok:
            reasons.append("brier_holdout_no_supera_ic_ajustado")
        if not safety_ll_ok:
            reasons.append("log_loss_holdout_degrada_seguridad")
        if not safety_ece_ok:
            reasons.append("ece_holdout_degrada_seguridad")
        confirmation = {
            "confirmed": confirmed,
            "status": "confirmed" if confirmed else "rejected",
            "primary_brier_ci_adjusted": brier_adj_ci,
            "primary_brier_ci95": brier95_ci,
            "adjusted_confidence": BOOTSTRAP_HOLDOUT_CONFIDENCE,
            "safety_log_loss_ok": safety_ll_ok,
            "safety_ece_ok": safety_ece_ok,
            "reasons": reasons,
        }
        if confirmed:
            status = "candidato_confirmado_evaluacion_reservada_elegible_promocion"
            decision = _empty_decision(
                market, status,
                reason_codes=["holdout_confirma_brier_ajustado_y_seguridad"],
                missing=[],
                what_next=[
                    "Propuesta registrada localmente. La promoción operativa es un paso separado y explícito: "
                    "no se cambian pesos/modelo servido, no se activa trial y no se rebaselinea automáticamente.",
                ],
                candidate_id=selected_candidate,
                incumbent_retained=False,
                evidence_summary=(
                    f"En {MARKET_LABELS_ES[market]}, {selected_label} superó al vigente en validación y confirmó "
                    f"mejor Brier en el holdout reservado (IC ajustado {BOOTSTRAP_HOLDOUT_CONFIDENCE*100:.3f}% por debajo de 0), "
                    "sin degradar Log Loss ni ECE. Es elegible para promoción separada; el modelo servido no cambia en esta fase."
                ),
            )
            decision["confirmation"] = confirmation
        else:
            status = "conservar_modelo_vigente"
            decision = _empty_decision(
                market, status,
                reason_codes=reasons or ["holdout_no_confirma"],
                missing=[],
                what_next=[
                    "Mantener el modelo vigente; no promover con evidencia contradictoria o insuficiente en holdout.",
                ],
                candidate_id=selected_candidate,
                incumbent_retained=True,
                evidence_summary=(
                    f"En {MARKET_LABELS_ES[market]}, {selected_label} fue superior en validación pero no confirmó "
                    "en el holdout reservado bajo la regla preregistrada; se conserva el modelo vigente."
                ),
            )
            decision["confirmation"] = confirmation
        holdout_state = {
            "consulted": True,
            "reused_archived_result": False,
            "window_key": window_key,
            "rows_digest": holdout_rows_digest,
            "consulted_at": now_iso,
            "status": "consulted_once",
            "confirmation_status": confirmation["status"],
        }
        common_entry["holdout_state"] = holdout_state
        common_entry["holdout"] = {
            "evaluated": True,
            "selected_candidate": selected_candidate,
            "paired": holdout_diff,
            "confirmation": confirmation,
            "reused_archived_result": False,
        }
        common_entry["holdout_metrics_consulted_once"] = True
        common_entry["decision"] = decision
        common_entry["candidates_evaluated"] = list(challengers)
        proposal = _promotion_proposal(decision, market, run_id, served_fp, selected_candidate, dataset_digest)
        decision["promotion_proposal"] = proposal
        common_entry["promotion_proposal"] = proposal
        common_entry["summary_evidence"] = decision["summary"]
        common_entry["evidence_state"] = {"has_metrics": True, "selected_candidate": selected_candidate}
        # Persist ledger consultation immediately for this market (append-only by key).
        ledger["consulted"][window_key] = {
            "consulted_at": now_iso,
            "rows_digest": holdout_rows_digest,
            "decision": {
                "status": status,
                "reason_codes": list(decision["reason_codes"]),
                "missing": list(decision["missing"]),
                "what_next": list(decision["what_next"]),
                "summary": decision["summary"],
                "confirmation": confirmation,
                "promotion_proposal": proposal,
            },
            "holdout_comparison": holdout_diff,
        }
        _write_json_atomic(ledger_path, ledger)
        _upsert_promotion_registry(output_dir, proposal, market=market, created_at=now_iso)
        return common_entry

    # Build pending decision + proposal + persist pending consultation state.
    common_entry["decision"] = decision
    common_entry["holdout_state"] = holdout_state
    proposal = _promotion_proposal(decision, market, run_id, served_fp, selected_candidate, dataset_digest)
    decision["promotion_proposal"] = proposal
    common_entry["promotion_proposal"] = proposal
    common_entry["candidates_evaluated"] = list(challengers)
    common_entry["summary_evidence"] = decision["summary"]
    common_entry["evidence_state"] = {"has_metrics": True, "selected_candidate": selected_candidate}
    if holdout_state.get("consulted"):
        ledger["consulted"][window_key] = {
            "consulted_at": holdout_state.get("consulted_at") or now_iso,
            "rows_digest": holdout_rows_digest,
            "decision": {
                "status": decision["status"],
                "reason_codes": list(decision["reason_codes"]),
                "missing": list(decision["missing"]),
                "what_next": list(decision["what_next"]),
                "summary": decision["summary"],
                "confirmation": confirmation if 'confirmation' in locals() else None,
                "promotion_proposal": proposal,
            },
            "holdout_comparison": holdout_diff if 'holdout_diff' in locals() else None,
        }
        _write_json_atomic(ledger_path, ledger)
    _upsert_promotion_registry(output_dir, proposal, market=market, created_at=now_iso)
    return common_entry


def _promotion_proposal(
    decision: Mapping[str, Any],
    market: str,
    run_id: str,
    served_fp: str,
    candidate_id: Optional[str],
    dataset_digest: str,
) -> Dict[str, Any]:
    status = str(decision.get("status") or "")
    if status == "candidato_superior_validacion_pendiente_confirmacion":
        proposal_status = "pending_confirmation"
    elif status == "candidato_confirmado_evaluacion_reservada_elegible_promocion":
        proposal_status = "ready_for_separate_promotion"
    else:
        return {
            "status": "none",
            "eligible": False,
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
    digest = _sha256_json({
        "policy_version": POLICY_VERSION,
        "served_fingerprint": served_fp,
        "snapshots_count": snap_count,
        "snapshots_max_id": snap_max,
        "decision_rows": id_digest_rows,
    })
    return {
        "snapshots_count": int(snap_count),
        "snapshots_max_id": snap_max,
        "decision_candidate_rows": len(decision_rows),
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
    prior_ledger = _load_json_file(out_dir / HOLDOUT_LEDGER_FILENAME, default={"consulted": {}})
    prior_consulted = prior_ledger.get("consulted") if isinstance(prior_ledger, dict) else {}
    prior_holdout_count = len(prior_consulted) if isinstance(prior_consulted, dict) else 0
    legacy_ledger_path = out_dir / LEGACY_HOLDOUT_LEDGER_FILENAME
    legacy_ledger = _load_json_file(legacy_ledger_path, default=None)
    legacy_consulted = legacy_ledger.get("consulted") if isinstance(legacy_ledger, dict) else {}
    legacy_holdout_count = len(legacy_consulted) if isinstance(legacy_consulted, dict) else 0
    prior_holdout_summary = {
        "schema_version": LEDGER_SCHEMA_VERSION,
        "ledger_filename": HOLDOUT_LEDGER_FILENAME,
        "previous_consulted_windows": prior_holdout_count,
        "policy_version": POLICY_VERSION,
        "legacy_v1_ledger_filename": LEGACY_HOLDOUT_LEDGER_FILENAME,
        "legacy_v1_ledger_present": legacy_ledger_path.exists(),
        "legacy_v1_consulted_windows": legacy_holdout_count,
        "legacy_v1_ledger_preserved": True,
        "note": (
            "Ledger v2 separado: el archivo v1 no se sobrescribe ni se reutiliza como ventana v2. Una ventana v2 "
            "ya consultada con los mismos datos reutiliza el resultado archivado y con datos distintos no se vuelve "
            "a tratar como intacta."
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
        for row in light_rows:
            rid = str(row["id"])
            classification = classify_prediction_row(row, ctx)
            pop = str(classification.get("population") or "unclassified")
            populations_by_id[rid] = pop
            if pop in ("diagnostic", "prospective") and str(row.get("model_fingerprint") or "") == served_fp:
                decision_light.append(row)
                decision_ids.append(rid)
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

    # Deterministic run identity includes policy, served model, evaluation code,
    # dataset digest and bootstrap/seed settings. It is known before evaluating
    # markets because no result-dependent field enters the identity.
    run_seed = {
        "policy_version": POLICY_VERSION,
        "policy_definition_sha256": policy_def_hash,
        "served_fingerprint": served_fp,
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
        )
        entry["non_m0_contrasts"] = _evaluate_non_m0_contrasts(
            market,
            market_eligible[market],
            bootstrap_samples=bootstrap_samples,
            seed=seed,
            n_bins=n_bins,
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
                "candidate_id": decision.get("candidate_id"),
                "candidate_label": decision.get("candidate_label"),
                "incumbent_retained": decision.get("incumbent_retained", True),
                "promotion_eligible": decision.get("promotion_eligible", False),
                "reason_codes": decision.get("reason_codes", []),
                "missing": decision.get("missing", []),
                "what_next": decision.get("what_next", []),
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
    summary = {
        "artifact_schema_version": ARTIFACT_SCHEMA_VERSION,
        "run_id": run_id,
        "generated_at_utc": now_iso,
        "policy_version": POLICY_VERSION,
        "policy_definition_sha256": policy_def_hash,
        "legacy_policy_version": LEGACY_POLICY_VERSION,
        "legacy_policy_definition_sha256": LEGACY_POLICY_DEFINITION_SHA256,
        "served_model_version": config.VERSION,
        "served_model_fingerprint": served_fp,
        "evaluation_code_sha256": eval_sha,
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
        "coverage_definitions": coverage_definitions,
        "coverage_by_market": coverage_by_market,
        "prior_holdout_consultations": prior_holdout_summary,
        "decision_counts": dict(sorted(decision_counts.items())),
        "markets": summary_markets,
        "synthetic_lines_used_in_decision": False,
        "m0_reference_requires_two_way_pair": True,
        "note": "Evaluación read-only: no modifica pesos, modelo servido, active_weights, trial, apuestas ni baseline.",
    }
    artifact = {
        "artifact_schema_version": ARTIFACT_SCHEMA_VERSION,
        "run_id": run_id,
        "generated_at_utc": now_iso,
        "policy": policy,
        "served_model": catalog,
        "identity": {
            "served_model_fingerprint": served_fp,
            "evaluation_code_sha256": eval_sha,
            "policy_version": POLICY_VERSION,
            "policy_definition_sha256": policy_def_hash,
            "source_git_commit": source_git_commit(),
            "dataset_digest": dataset_identity["dataset_digest"],
            "separation_note": (
                "served_model_fingerprint cubre models/collectors/utils/config; evaluation_code_sha256 cubre "
                "tools/market_selection.py y policy_definition_sha256 cubre la política congelada v2 (que declara "
                "supersedes v1 y su hash). La evaluación no modifica los archivos del modelo servido ni sus "
                "exclusiones de fingerprint."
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
        "prior_holdout_consultations": prior_holdout_summary,
        "populations": population_summary,
        "dataset_identity": dataset_identity,
        "time_cuts": {
            "generated_at_utc": now_iso,
            "split_method": "chronological_match_day_blocks_60_20_20",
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
        "holdout_ledger_used": holdout_consulted_any,
        "promotion_ready_markets": promotion_ready,
        "holdout_consulted": holdout_consulted_any,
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
        f"Evaluación de selección por mercado — run_id={artifact.get('run_id')}",
        f"Fecha UTC: {artifact.get('generated_at_utc')}",
        f"Política: {artifact.get('policy', {}).get('policy_version')} (esquema {artifact.get('artifact_schema_version')}, hash definición {str(artifact.get('policy', {}).get('policy_definition_sha256') or '')[:16]}…) · fingerprint vigente: {artifact.get('identity', {}).get('served_model_fingerprint', '')[:16]}…",
        f"Evaluador: {str(artifact.get('identity', {}).get('evaluation_code_sha256') or '')[:16]}… · Dataset: {artifact.get('dataset_identity', {}).get('dataset_digest', '')[:16]}… · filas candidatas: {artifact.get('dataset_identity', {}).get('decision_candidate_rows')}",
        f"Copia evaluada: {source_copy.get('copy_filename', '—')} · tipo={source_copy.get('kind')} · creada={source_copy.get('created_at_utc', '—')} · sha256={source_copy.get('sha256', '—')}",
        "Poblaciones: " + ", ".join(
            f"{pop}={info.get('total_rows', 0)}" for pop, info in (artifact.get("populations") or {}).items()
        ),
        f"Consultas previas de holdout registradas: {(summary.get('prior_holdout_consultations') or {}).get('previous_consulted_windows', 0)}",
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
    parser.add_argument("--bootstrap-samples", type=int, default=DEFAULT_BOOTSTRAP_SAMPLES)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--n-bins", type=int, default=DEFAULT_N_BINS)
    parser.add_argument("--json", action="store_true", help="Imprimir el resumen JSON además del resumen legible.")
    parser.add_argument("--no-write", action="store_true", help="No escribir artefactos/ledger (solo inspección).")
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
