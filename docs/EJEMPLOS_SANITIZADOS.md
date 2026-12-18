# Ejemplos sanitizados de API y estados

Estos ejemplos son **ilustrativos y sanitizados**. No contienen credenciales,
datos personales, identificadores privados ni señales reales. Sustituye
`<tu-token-local>` por un valor de tu `.env` local solo en tu equipo; nunca
publiques ese valor ni lo pegues en URLs, logs o capturas.

## Salud y versión

```bash
curl -sS http://127.0.0.1:8000/health
```

Respuesta de ejemplo (valores recortados entre `<>`):

```json
{
  "status": "ok",
  "version": "4.3.0",
  "ui_version": "4.3.0+ui.<build-id-local>",
  "data_version": "<hash-local>",
  "refresh": {
    "running": false,
    "stage": "idle",
    "last_error": null
  }
}
```

## Estado del trial y baseline (solo lectura)

```bash
curl -sS http://127.0.0.1:8000/api/trial
```

Fragmento de ejemplo en modo diagnóstico no activado:

```json
{
  "state": "closed",
  "experimental_state": "not_activated",
  "experiment_id": null,
  "current_model_fingerprint": "<fingerprint-local>",
  "baseline": {
    "available": true,
    "snapshot_id": "<id-local>",
    "kind": "rebaseline_seed",
    "fingerprint": "<fingerprint-baseline>",
    "current_fingerprint": "<fingerprint-local>",
    "compatible": false,
    "mismatch_reasons": ["baseline_fingerprint_mismatch"],
    "backup_sha256_verified": null,
    "note": "Comprobacion de identidad/fingerprint en solo lectura; no verifica el hash del backup ni autoriza activacion."
  }
}
```

El banner correspondiente en el dashboard muestra exactamente:

> Modo diagnóstico: puedes explorar las señales. La evaluación de 14 días aún no ha comenzado.

El desplegable “Ver detalles de estado” conserva estado legacy, preflight,
fingerprint, baseline y motivos de pausa. Los errores de fuentes o linaje se
muestran como alertas separadas.

## Señal de ejemplo en modo diagnóstico

```bash
curl -sS \
  -H "X-API-Token: <tu-token-local>" \
  "http://127.0.0.1:8000/api/nba/picks?day=today"
```

Campos ilustrativos de un pick (no es una recomendación ni una señal real):

```json
{
  "player": "Jugador de ejemplo",
  "team": "TEA",
  "opponent": "TEB",
  "market_code": "player_points",
  "market_label": "Puntos",
  "side": "over",
  "line": 20.5,
  "odds": 1.85,
  "model_probability": 0.54,
  "market_probability": 0.5405,
  "ev_pct": 0.02,
  "ev_star_pct": 0.011,
  "se_pct": 0.028,
  "alpha_score": 48.0,
  "tier": "B",
  "needs_review": true,
  "bettable": false,
  "signal_status": "PAPER_SIGNAL",
  "units": 0.0,
  "stake_operational_cop": 0,
  "warnings": [
    "Prueba no iniciada, pausada o finalizada",
    "Señal dentro del ruido: EV < k×SE o intervalo bootstrap incluye cero"
  ]
}
```

En la interfaz, este pick se clasificaría probablemente como **Dentro del
ruido** en Calidad de la señal y **Bloqueada** o **Modo diagnóstico** en Estado
operativo, según la política y el contexto. Con el trial sin activar, el stake
operativo permitido es **$0 COP**; un tamaño teórico de simulación, si aparece,
se etiqueta como tal y no habilita apuestas. Las cifras de ejemplo no son una
probabilidad de acierto ni una promesa de ganancia.

## Laboratorio de selección por mercado (ejemplo sanitizado)

```bash
curl -sS http://127.0.0.1:8000/api/analytics/market-selection
```

Fragmento ilustrativo (sin datos reales ni rutas privadas):

```json
{
  "artifact_available": true,
  "artifact_matches_current_model": true,
  "policy_version": "market_selection_policy_v3",
  "summary": {
    "run_id": "ms-<run-id-local>",
    "generated_at_utc": "2026-12-18T00:00:00+00:00",
    "comparison_label": "exploratorio",
    "policy_version": "market_selection_policy_v3",
    "previous_policy_version": "market_selection_policy_v2",
    "legacy_policy_version": "market_selection_policy_v1",
    "served_model_fingerprint": "<fingerprint-vigente>",
    "effective_config_sha256": "<sha-config-efectiva>",
    "evaluation_code_sha256": "<sha-evaluador>",
    "policy_definition_sha256": "<sha-politica-v3>",
    "confirmatory_protocol": {
      "status": "blocked",
      "operational": false,
      "started": false
    },
    "holdout_consulted": false,
    "holdout_performance_computed": false,
    "source_copy": {
      "kind": "sqlite3_backup_api_consistent_copy",
      "created_at_utc": "2026-12-18T00:00:00+00:00",
      "sha256": "<sha-copia-consistente>",
      "integrity_check": "ok",
      "is_consistent_copy": true
    },
    "coverage_by_market": {
      "player_points": {
        "canonical_opportunities": 0,
        "with_m0_two_way_valid_opportunities": 0,
        "without_m0_two_way_valid_opportunities": 0,
        "m0_two_way_valid_opportunities": 0,
        "confirmed_r8_results": 0,
        "pending_results": 0,
        "excluded_opportunities_total": 0,
        "base_eligible_opportunities": 0,
        "non_m0_eligible_opportunities": 0,
        "base_eligible_matches": 0,
        "base_eligible_match_days": 0,
        "canonical_matches": 0,
        "canonical_match_days": 0,
        "expanded_coverage": {
          "resolution_by_m0": {
            "with_m0": {
              "resuelta_R8_binaria": 0, "resuelta_R8_void": 0,
              "resuelta_R8_excluded": 0, "pendiente": 0,
              "resultado_no_verificado_R8": 0, "excluida_pre_resultado": 0
            },
            "without_m0": {
              "resuelta_R8_binaria": 0, "resuelta_R8_void": 0,
              "resuelta_R8_excluded": 0, "pendiente": 0,
              "resultado_no_verificado_R8": 0, "excluida_pre_resultado": 0
            }
          },
          "reconciles": true
        }
      }
    },
    "prior_holdout_consultations": {
      "ledger_filename": "holdout_ledger_v3.json",
      "previous_consulted_windows": 0,
      "recovered_consumptions": 0,
      "indeterminate_consumptions": 0,
      "legacy_v1_ledger_preserved": true,
      "legacy_v2_ledger_preserved": true
    },
    "decision_counts": { "evidencia_insuficiente": 8 },
    "markets": [
      {
        "market": "player_points",
        "label": "Puntos",
        "served_model": {
          "label": "Normal truncada en 0 (moment-matched)",
          "primary_family": "truncated_normal",
          "active_weights_wired": false
        },
        "non_m0_contrasts": {
          "status": "evidencia_insuficiente",
          "m0_required": false,
          "holdout_consulted": false,
          "contrasts": {}
        },
        "decision": {
          "status": "evidencia_insuficiente",
          "status_label": "Evidencia insuficiente",
          "missing": ["Faltan resultados R8 verificados y bloques cronológicos."],
          "what_next": ["Acumular resultados finales R8 de nuevas jornadas antes de decidir."]
        },
        "aliases": { "normal": "identico_al_vigente:truncated_normal" }
      }
    ]
  }
}
```

La interfaz muestra primero la cobertura por mercado, luego el resumen por
mercado (modelo vigente, alternativas, evidencia, decisión y qué falta) y deja
las métricas/metodología en detalles desplegables. Los artefactos completos se
guardan localmente en `data/market_evaluations/` (ignorados por Git). Una
evaluación con datos reales puede devolver `evidencia_insuficiente` en todos los
mercados; en ese caso se conserva el modelo vigente y no se cambia ningún peso.
El ejemplo usa `market_selection_policy_v3` (exploratoria; holdout cerrado y
protocolo confirmatorio bloqueado en este bloque). Los artefactos v1/v2 previos
conservan su propio hash y no se sobrescriben.

## Pruebas locales de ejemplo

```bash
python -m pytest -o addopts="" -q --no-header
node tests/slate_logic.test.cjs
node tests/market_selection_ui.test.cjs
node tests/phase18_ui_e2e.test.cjs
node tests/phase19_ui_e2e.test.cjs
```

Las pruebas E2E de navegador usan un servidor local temporal y datos simulados;
no escriben en la base real ni necesitan credenciales.
