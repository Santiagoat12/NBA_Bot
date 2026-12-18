# Decisión sobre `active_weights` y registro de modelos (Fase 4 / 4.3.0)

Fecha de revisión: 2026-12-15
Alcance: inspección y documentación. **No se promovieron pesos, no se modificó `config.py`,
no se alteró `hybrid_engine.py` y no se implementaron modelos M3–M8.**

## 1. Qué pesos usa hoy producción y dónde se definen

Producción usa exclusivamente los pesos estadísticos fijos definidos en
`config.py` y consumidos por `models/hybrid_engine.py`:

- `config.MARKET_STAT_WEIGHTS` (`config.py:124-133`): peso base de la estadística
  en log-odds por mercado (`player_points`, `player_rebounds`, `player_assists`,
  `player_threes`, `player_pra`, `player_pr`, `player_pa`, `player_ra`).
- `config.WEIGHT_STATS` (`config.py:120`) como respaldo genérico.
- Reglas fijas de acotación/ajuste en `models/hybrid_engine.py`:
  - `_stat_weight(...)` (`models/hybrid_engine.py:570-589`): resta
    `LIQUIDITY_STAT_PENALTY`, aplica `LOW_SAMPLE_MAX_STAT_WEIGHT`,
    `STABLE_ROLE_STAT_WEIGHT_BONUS` (hoy `0.0`) y acota con
    `MIN_STAT_WEIGHT`/`MAX_STAT_WEIGHT`.
  - `_adverse_selection_weight(...)`: atenuación por discrepancia modelo-mercado.
  - Multiplicadores de contexto fijos (B2B, matchup, lesiones/rotación,
    blowout, etc.) documentados como hipótesis no validadas.
- La mezcla final de probabilidad usa `blend_log_odds(p_stat, p_mkt, w_eff)` y
  esa probabilidad final registrada (`p_final`/`p_model`) es la que decide el
  pick y la que se persiste en `predictions`.

## 2. Estado real de `active_weights`: desconectado en producción

Evidencia verificada en el árbol actual:

1. `utils/model_identity.py::active_model_registry(db)` devuelve `None`.
2. `api/server.py` pasa `model_registry=active_model_registry(db)` a
   `run_full_analysis(...)`, por lo que en producción el argumento es `None`.
3. `models/hybrid_engine.py` obtiene
   `market_registry = (model_registry or {}).get("markets", {}).get(stat_key, {})`
   y `active_weights = market_registry.get("active_weights") or {"current": 1.0}`.
4. Solo si `market_registry.get("ensemble_promoted")` es verdadero se añade
   `dist_extra["ensemble_weights"] = active_weights`; con
   `active_model_registry -> None`, `ensemble_promoted` es falso y la distribución
   no usa esos pesos.
5. `models/model_lab.py` sí calcula `proposed_weights`, `active_weights`,
   `ensemble_promoted` y los guarda en el snapshot `model_registry`, pero ese
   snapshot es un torneo retrospectivo diagnóstico y no se cablea a producción.
6. Los endpoints de laboratorio (`api/research_routes.py`) pueden guardar
   `model_registry`, pero no existe consumo productivo del mismo.

Conclusión: `active_weights` está **desconectado** de producción. Cualquier
afirmación de que el laboratorio mejora el modelo productivo es incorrecta
mientras no exista un trial prospectivo propio y un cableado explícito y
auditado.

## 3. Qué evidencia haría falta para promover nuevos pesos

La promoción no puede basarse en el torneo retrospectivo ni en métricas
dentro de muestra. Como mínimo se requeriría:

1. Un experimento prospectivo congelado con `experiment_id`, snapshot semilla,
   fingerprint de modelo/configuración y ventana temporal definida antes de
   observar resultados.
2. Un mínimo de resultados resueltos y jornadas independientes acordado de
   antemano (referencia actual: `PAPER_TARGET_CALIBRATION_TOTAL = 250` y
   `>= 14` jornadas; el gating de `models/validation.py` ya lo exige).
3. Comparación sobre las mismas observaciones contra el modelo congelado
   actual y el mercado, con Brier, LogLoss, ECE, cobertura y bootstrap agrupado
   por jornada (no tratar picks del mismo día/jugador como independientes).
4. Evidencia fuera de muestra de mejora en LogLoss/Brier con intervalo de
   confianza agrupado que excluya cero, sin empeorar calibración (ECE) ni
   cobertura, y con análisis de subgrupos/mercados preespecificado.
5. Un test de regresión numérica/golden y un snapshot de linaje reproducible
   que permitan volver al baseline congelado.

## 4. Cómo se impediría usar el bloque `test` para seleccionarlos

- `models/validation.py::require_selection_split` rechaza `"test"` con
  `ValueError`; solo admite `train` y `val`.
- `models/model_lab.py::select_ensemble_parameters(...)` usa únicamente
  `training_metrics` del bloque de entrenamiento; el bloque `test` posterior
  al corte solo se usa para evaluación holdout.
- `models/backtest.py` separa cronológicamente `train`/`val`/`test`, declara
  `test_used_for_hyperparameter_selection=False` y su cohorte/features son
  point-in-time (`_strict_history(values, t) == values[:t]`).
- Cualquier promoción futura deberá conservar estas guardas y añadir tests que
  muten el bloque `test` sin alterar `proposed_weights`, parámetros
  seleccionados ni métricas de selección de `train`/`val`.

## 5. Cómo se congelaría la versión durante un experimento

- `utils/model_identity.py::model_fingerprint()` firma `models/`, `collectors/`,
  `utils/` y configuración no secreta relevante; los cambios operativos
  excluidos no alteran la identidad.
- `storage/trial.py::start_trial_once` persiste `fingerprint`/experiment_id y
  snapshot `experiment_seed`; no extiende ni reabre trials.
- `storage/trial.py::trial_status` compara el fingerprint actual con el del
  trial: si difiere, estado `"changed"` y `models/trial_policy.py` pausa
  recomendaciones monetarias (`PAPER_SIGNAL`, stake 0) sin cambiar
  probabilidades.
- `tools/freeze_baseline.py` y `--rebaseline` crean manifiestos, backups
  read-only y snapshots semilla inmutables; un rebaseline exige experimento
  cerrado y motivo explícito.

## 6. Rollback posible

- El baseline congelado (`data/backups/baseline-*.sqlite` + manifiesto
  read-only) y el fingerprint documentado permiten identificar la versión
  previa; no se sobrescribe ni se borra.
- Como los pesos productivos siguen en `config.MARKET_STAT_WEIGHTS` y no se
  cablea `active_weights`, revertir un cambio de configuración/código futuro
  es restaurar el valor/fingerprint y registrar un rebaseline con motivo;
  las predicciones emitidas permanecen inmutables por triggers.
- Un rollback de datos no está permitido: los snapshots históricos y
  predicciones son append-only; solo se añaden nuevos registros.

## 7. Condiciones que impedirían la promoción

- Usar métricas del bloque `test` para elegir pesos/hiperparámetros/modelos.
- Muestra prospectiva insuficiente (< 250 resultados / < 14 jornadas) o
  cobertura < 98%.
- Resultados pendientes mezclados con resueltos o duplicados por jornada.
- Mejora no confirmada frente al modelo actual congelado o al mercado, o
  empeoramiento de ECE/cobertura.
- Cambio de pesos sin nuevo `model_fingerprint`, sin snapshot semilla y sin
  cierre formal del experimento anterior.
- Cambios de peso durante un experimento abierto (el fingerprint cambiaría y
  pausaría recomendaciones, pero no se permite presentarlo como el mismo trial).
- `active_weights` sin evidencia prospectiva o con `ensemble_promoted` no
  verificable; el laboratorio retrospectivo no basta.

## 8. Datos prospectivos que siguen faltando

- Resultados verificados suficientes (250 resultados / 14 jornadas) del modelo
  actual congelado con cobertura ≥ 98%.
- Comparación prospectiva de `active_weights`/ensamble contra el modelo actual
  y contra el mercado sobre las mismas observaciones, con bootstrap agrupado.
- Confirmación de que las líneas/cuotas históricas y la resolución de
  resultados no introducen sesgo de selección.
- Evidencia de subgrupos por mercado y de calibración (ECE/Brier/LogLoss) con
  muestra suficiente; hoy la UI debe mostrar “muestra insuficiente” o “sin
  resultados evaluables”, no conclusiones de rentabilidad.

## Referencias de código

- `config.py:119-133` — pesos productivos.
- `models/hybrid_engine.py:570-589, 1053-1062, 1229-1230, 1395-1396` — uso real
  de pesos/`active_weights`.
- `models/model_lab.py:137-175` — selección retrospectiva, `active_weights` y
  `ensemble_promoted`.
- `utils/model_identity.py:17-37` — fingerprint y `active_model_registry`.
- `storage/trial.py`, `models/trial_policy.py`, `tools/freeze_baseline.py` —
  congelamiento, pausa y rebaseline.
- `models/validation.py`, `models/backtest.py` — split temporal y guardas.
