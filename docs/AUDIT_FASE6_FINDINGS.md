# Hallazgos de auditoría — preparación prospectiva, linaje y variables (Fase 6)

> **Nota de publicación:** este es un informe histórico. Las referencias a
> `docs/evidence/...`, `TESTING.md` o `docs/PROSPECTIVE_READINESS.md` son
> documentos/evidencia locales de auditoría no incluidos en el repositorio
> público; no son necesarios para instalar, ejecutar ni probar la aplicación.

Fecha: 2026-12-16 (UTC). Este documento separa **implementado y verificado con
tests**, **inspeccionado manualmente**, **medido con datos históricos** y
**pendiente por falta de datos/acceso**. No afirma superioridad predictiva ni
rentabilidad.

## 0. Estado de la evidencia disponible

La copia congelada inspeccionada en solo lectura,
`data/backups/baseline-20261216T005559Z.sqlite`, contiene:

- `trial_run`: 0 filas; no hay experimento abierto ni cerrado.
- `predictions`: 0 filas; `prediction_results`: 0 filas; `prediction_games` no
  aplica; `result_games`: 0 filas.
- `snapshots`: 8 filas (`baseline_seed` ×2, `odds_api_account` ×6).
- `bets`: 0 filas.

`data/test_import.sqlite` también contiene 0 predicciones/resultados/observaciones.
Por tanto el veredicto reproducible es **evidencia insuficiente** (informe
local de readiness no incluido en el repositorio): no hay observaciones para
calcular M0/M1/M2 ni resultados confirmados R8.

## 1. Hallazgos clasificados

### P0 — invalida o bloquea la evaluación

1. **Sin datos prospectivos reales en el árbol/copia congelada.** No existe
   experimento abierto/cerrado, ni predicciones, ni resultados confirmados.
   La pregunta central no puede responderse con evidencia; cualquier métrica
   de modelo sobre fixtures es solo prueba de infraestructura.
2. **Evaluación de experimento cerrado excluye toda la ventana.**
   `models/validation.py:55-64` trata `experiment['status'] != 'open'` como
   exclusión total; al cerrar un trial, `db.get_prediction_validation()` y
   `/api/trial/report` devuelven `n=0` para predicciones emitidas dentro de
   `[started_at, ends_at]`. Esto contradice que una predicción de la ventana
   pueda resolverse después y que el cierre fije la población por fechas.
   Evidencia: `models/validation.py:62`, `storage/predictions.py:449-467`,
   `tests/test_phase1_trial.py:187-192` (el test actual fija ese comportamiento).
   El informe nuevo `tools/prospective_report.py` no hereda el defecto: cuenta
   la ventana por fechas/fingerprint aunque el experimento esté cerrado.

### P1 — afecta significativamente la calidad o la validez de conclusiones

3. **Picks rechazados/observacionales no tienen resultado persistido.**
   `prediction_observations` guarda `reject_reason`, probabilidades y snapshot,
   pero no columnas de resultado/valor real; el settlement solo actualiza
   `prediction_results` de `predictions` y apuestas. No se puede medir
   calibración ni sensibilidad de picks rechazados/observacionales; la métrica
   de picks aceptados está sujeta a sesgo de selección no cuantificable.
   Evidencia: `storage/predictions.py:34-42,367-401`,
   `storage/settlement.py:88-100`, `models/validation.py:41-132`.
   El reporte marca esta sensibilidad como no computable.
4. **Linaje de features incompleto en predicciones.** `predictions.data_snapshot_id`
   apunta al snapshot crudo `colombia_raw` guardado antes de reconciliar
   (`api/server.py:180-190,297-300`), pero no referencia los snapshots de
   `player_stats`, `team_metrics`, `player_std`, `injuries` ni `b2b` usados
   por el motor; además `injuries`/`b2b` se guardan después de emitir
   (`api/server.py:306-309`). El snapshot crudo de cuotas sí está ligado y es
   inmutable; la reconstrucción exacta de todas las features de una predicción
   histórica no está garantizada por el esquema actual.
5. **Baseline climatológico del backtest usa outcomes de toda la muestra.**
   `models/backtest.py:338-342` calcula `base_p = mean(ys_arr)` incluyendo
   train/val/test para el Brier Skill y Log Loss de referencia. No afecta a la
   generación de predicciones ni a la selección de features, pero infla la
   comparación de skill frente a una climatología estrictamente point-in-time;
   debe reportarse como referencia descriptiva o calcularse por split/fecha.
6. **Variables y multiplicadores fijos sin evidencia prospectiva.** Pesos
   `MARKET_STAT_WEIGHTS` (0.30–0.36), penalizaciones de liquidez, multiplicadores
   B2B local/visitante (0.965/0.945), 3-en-4 (0.975), factor de ritmo, blowout,
   `MAX_INJURY_BUMP` (0.12), pesos de estado de lesión y priors de shrinkage son
   hipótesis/parámetros fijos, no mejoras demostradas. `active_weights` de
   `model_lab` sigue desconectado (`utils/model_identity.py:31-33`,
   `docs/ACTIVE_WEIGHTS_DECISION.md`).
7. **M2 solo cubre props de jugador (`kind == 'prop'`).**
   `storage/predictions.py:275-278` omite mercados de partido (`moneyline`,
   `spread`, `total`) del registro prospectivo; aunque el motor evalúa partidos,
   el trial congelado no tiene trazabilidad M2 para ellos.

### P2 — deuda o limitación documentada

8. **M0 no conserva las cuotas crudas de ambos lados dentro de la predicción.**
   El payload guarda `p_market`, `market_style` y `devig_method`/`market_vig_pct`
   (`models/hybrid_engine.py:1416-1427`), pero no las dos cuotas usadas; el
   reporte exige cuotas explícitas recomputables o evidencia `two_way`/`power`
   + vig, y excluye one-sided/legacy sin evidencia. `odds_history` existe pero
   no está enlazado por ID a cada predicción.
9. **R8: confirmación temporal de un digest estable, no acuerdo entre dos
   proveedores independientes.** `observe_result` acepta NBA y cae a ESPN solo
   si NBA falla; exige mismo `match_key`, `final`, `source` NBA/ESPN y digest
   igual tras `SETTLEMENT_CONFIRM_SECONDS=120`. La identidad se valida por
   `game_id`, equipos, fecha y suma de puntos del boxscore. Es evidencia final
   confirmada y auditable, pero la independencia de fuentes no es doble por
   diseño.
10. **Fingerprint del manifiesto baseline no coincide con el árbol actual.**
    `data/backups/baseline-20261216T005559Z.json` documenta
    `36b4b8f4…`; `model_fingerprint()` actual devuelve `45932cf1…` porque fases
    posteriores modificaron módulos de `models/`. La copia congelada y su
    manifiesto son válidos como artefacto histórico; no existe trial abierto
    en la copia. Cualquier nuevo experimento debe registrar el fingerprint
    actual y no presentarse como el mismo trial.
11. **Backtest retrospectivo no sirve para comparar contra mercado.** Usa
    líneas sintéticas centradas en la media histórica y no cuotas históricas
    (`models/backtest.py:288-291`, `models/model_lab.py:173`); no mide M0, CLV
    ni rentabilidad.
12. **R7 está implementado en calidad/UI y tests, pero la ausencia de fuentes
    sigue siendo un estado desconocido, no una métrica de rendimiento.**
    Availability ausente/parcial no equivale a jugador saludable
    (`models/calibration_audit.py`, `tests/test_phase4_ux_observability.py`);
    en el reporte se verifica el estado de calidad read-only, no se convierte
    en outcome.

## 2. Variables deportivas usadas realmente (clasificación)

| Factor | Fuente / timestamp | Transformación y consumo | Riesgo de leakage / doble conteo | Clasificación |
|---|---|---|---|---|
| Minutos, rol y disponibilidad de minutos | `player_stats` de NBA stats (`feat`: `minutes_logs`, `min_season`, `min_l5/l10`), snapshot cacheado/actualizado antes de la emisión en `perform_refresh` | EWMA de minutos con half-life 7 y shrinkage (`quant_v4.project_minutes_and_rate`), volatilidad CV, `rotation` y `hybrid_engine` | En vivo se consulta antes de emitir; linaje no enlaza el snapshot exacto de `player_stats` a la predicción; sin fuga conocida en el camino live | Parámetro fijo/hipótesis; sin evidencia prospectiva |
| Volumen, eficiencia y oportunidades (tiros, triples, asistencias, rebotes) | `player_stats` (`game_logs`, `volume_logs.fg3a`), `shooting`/tracking de NBA stats | EWMA de tasa, shrinkage bayesiano, Beta-Binomial 3PA, mezcla 70/30 volumen-tasa, potenciales asistencias/rebotes (`quant_v4`) | Mismo snapshot no ligado por ID; posibles solapamientos entre tasa histórica y señal de tracking; sin fuga conocida en live | Hipótesis/parámetros fijos no validados prospectivamente |
| Rival, localía, ritmo y eficiencia de equipo | `team_metrics` (off/def rating, pace, métricas de rival), `player_stats` del rival | Factores de rival y multiplicadores fijos en `hybrid_engine.compute_matchup_adjustment` (`team_models`, `quant_v4.compute_opponent_stat_factor`) | Snapshot no enlazado; riesgo de doble conteo ritmo/rival si se combinan varios factores; sin fuga conocida en live | Hipótesis deportiva/parámetro no validado |
| Descanso, back-to-back y fatiga | `b2b` de `fetch_back_to_back_teams` y fechas de calendario | Multiplicadores fijos B2B local/visitante (0.965/0.945), 3-en-4 (0.975); `hybrid_engine` | Snapshot `b2b` guardado después de predecir y no enlazado; sin fuga conocida en live | Hipótesis deportiva/parámetro no validado |
| Lesiones, disponibilidad oficial y redistribución | `injuries` (NBA/ESPN) + `availability` enriquecida; reglas R7 | `rotation.scoped_injuries/build_rotation_context`, `compute_injury_bump` (tope 0.12) y pesos de estado | Snapshot no enlazado; riesgo de doble conteo entre bump de lesión y contexto de rotación; R7 impide tratar ausencia como sano | Hipótesis/regla R7; sin evidencia prospectiva de mejora |
| Four Factors y métricas por posesión | `team_metrics` (pace, off/def rating, métricas de rival) si están disponibles; no hay features explícitas separadas de eFG/TS/TOV/OREB/FTR verificadas en el motor | Uso indirecto en `team_models`/factor de rival; sin coeficiente dedicado validado | Snapshot no enlazado; evitar afirmar cobertura total de Four Factors | Parcial/hipótesis; no evidencia de mejora |
| Ancla de mercado sin margen | Cotizaciones Colombia (varias casas) capturadas en `colombia_raw` y `odds_history`; emitidas antes de la predicción | `remove_vig_two_way` Power promedio entre libros con ambos lados; `p_market` congelado en la predicción; one-sided se marca y no se usa como M0 | Evidencia de dos lados no queda incrustada en el payload; timestamp de emisión sí; no se inventa M0 si falta | Ancla de mercado establecida; no demuestra superioridad del modelo |
| Pesos y multiplicadores del motor | `config.py` (`MARKET_STAT_WEIGHTS`, `WEIGHT_STATS`, constantes), `models/hybrid_engine.py` | Mezcla log-odds `blend_log_odds(p_stat, p_market, w_eff)` y reglas fijas | Fijados a mano; `active_weights`/ensemble de `model_lab` desconectados de producción | Parámetros fijos no validados prospectivamente |

## 3. Verificado con tests frente a inspeccionado

- **Verificado con tests**: inmutabilidad append-only de `predictions`,
  `prediction_results`, `prediction_observations`, `colombia_raw` y snapshots
  protegidos; retención durable; conservación de `colombia_raw` antes de
  reconciliar; backtest point-in-time e invarianza a datos futuros; guarda de
  selección que rechaza `test` y mutación del bloque `test` sin cambiar pesos
  propuestos; R7 en calidad/UX; R8 en `settle_prediction`/settlement; el nuevo
  reporte read-only y sus pruebas de ventana, R8, linaje, M0/M1/M2 y bootstrap.
- **Inspeccionado manualmente en código**: flujo `perform_refresh` →
  `record_predictions` → `record_predictions` observations → settlement;
  fórmulas y constantes deportivas; límites del backtest; linaje de snapshots;
  desconexión de `active_weights`.
- **Medido con datos históricos**: backtest sintético/golden de la suite, no
  datos de mercado reales; no se usó el bloque `test` para seleccionar.
- **Medido prospectivamente**: nada todavía; 0 predicciones/resultados en la
  copia congelada.
- **Pendiente por falta de datos/acceso**: proveedores reales, 250 resultados
  / 14 jornadas, resultados de picks rechazados, dos proveedores
  independientes para R8, lector de pantalla real.

## 4. Actualización Fase 7 — integridad experimental y linaje

Esta sección actualiza el estado de los hallazgos anteriores tras las
correcciones del bloque de integridad; no cambia las conclusiones de evidencia
prospectiva (siguen siendo insuficientes).

1. **P0 evaluación de experimentos cerrados — corregido.** `evaluate_predictions`
   ya no excluye la ventana cuando el experimento está cerrado; las
   predicciones válidamente emitidas dentro de la ventana siguen contando si se
   resuelven después. Se añadió `predictions.experiment_id` (y en
   observaciones) como vínculo durable al emitir; las predicciones tardías no
   se vinculan y las antiguas sin vínculo no se atribuyen retrospectivamente.
   `/api/trial/report`, la evaluación y el informe de preparación usan la misma
   pertenencia. Como la copia congelada tiene 0 predicciones, no existe cambio
   de métricas históricas en ella.
2. **P0 baseline climatológico del backtest — corregido.** La referencia pasó
   de `mean(ys_arr)` de toda la muestra a climatología expansiva point-in-time
   con fechas estrictamente anteriores (0.5 en la primera fecha). El modelo no
   cambió (`brier_score=0.2441`, `log_loss=0.6821`); los valores golden de
   referencia cambiaron de `baseline_brier=0.2497` a `0.2739`,
   `baseline_log_loss=0.6926` a `0.7421` y `brier_skill_pct=2.23` a `10.85`.
   Ese cambio de Brier Skill es efecto aritmético de la referencia corregida,
   no evidencia de mejora predictiva.
3. **P1 linaje de features — corregido para nuevas predicciones.** Se añadió
   `prediction_lineage` append-only/inmutable y `perform_refresh` captura
   snapshots antes/durante la inferencia para raw del mercado, input
   reconciliado, `player_stats`, `team_metrics`, `player_std`, `injuries`,
   `b2b` y `analysis_context`, con proveedor, transformación, `captured_at`,
   `issued_at`, fingerprint y hash del payload. Los snapshots referenciados no
   se podan. Predicciones antiguas sin esos inputs quedan como linaje parcial o
   sin evidencia suficiente; no se declaran reconstruibles.
4. **P1 resultados de observaciones rechazadas — corregido.** Se añadió
   `prediction_observation_results` append-only con clave estable/event key
   único, motivo, línea, probabilidades cruda/calibrada, timestamp, fingerprint
   y resultado R8; el settlement lo llena sin promover observaciones a picks ni
   alterar predicciones. El informe calcula cobertura y métricas por segmento
   solo con 250 resultados y 14 jornadas; con cero resultados informa cobertura
   0 y sesgo de selección no cuantificable, sin calibración ficticia.
5. **R8 — política endurecida y verificable.** Las nuevas confirmaciones exigen
   acuerdo entre evidencias finales independientes NBA y ESPN sobre identidad,
   marcador y boxscore, con historial append-only `result_evidence` (fuente,
   `game_id`, timestamps, SHA-256, identidad y payload). Proveedor ausente deja
   `pending` con motivo; desacuerdo deja `review`; una contradicción posterior a
   la confirmación pasa a `review` sin sobrescribir el payload/digest
   confirmado. Las filas legacy ya confirmadas se conservan visibles sin
   reescritura retroactiva.
6. **Base operativa — alcance exacto.** `config.DB_PATH` por defecto es
   `data/nba_quant_v3.sqlite`, no hay `.env` ni `DB_PATH` de entorno y ese
   archivo no existe en este checkout. Las copias examinadas en solo lectura
   (`data/test_import.sqlite` y la copia congelada) tienen **0 filas en las
   tablas de predicciones/resultados/observaciones/trial** y hash sin cambios;
   esto no se extrapola a una instalación externa.
7. **Fingerprint — cambio documentado.** El árbol actual al cierre de Fase 8
   devuelve
   `51e0bc1e47a3139e8cb131e62d243dd48bfe226378a7b0d513b260d278d2ea3d`
   (distinto del manifiesto baseline `36b4b8f4…` y de los bloques previos
   `45932cf1…`/`4641f479…` por los cambios en `models/` y `collectors/`). No
   existe trial abierto en la copia congelada; no se cerró ni reinició ningún
   experimento automáticamente y se respeta la política de pausa ante cambio de
   fingerprint. El protocolo `NEXT_EXPERIMENT_PROTOCOL.md` sigue sin iniciar.

## 5. Actualización Fase 8 — preflight y activación explícita

- **Sin inicio implícito**: se eliminaron `db.start_trial_once()` de `lifespan`
  y `perform_refresh`; arrancar la API, refrescar o consultar el dashboard ya no
  crea `trial_run` ni snapshot `experiment_seed`. `perform_refresh` antes de
  activar produce solo análisis diagnóstico con `experiment_id=NULL`, stake 0 y
  `PAPER_SIGNAL`; `get_prediction_validation()` informa `not_started` con `n=0`.
- **Estados explícitos**: `not_started`, `open`, `closed`, `changed`, `blocked`
  en `trial_status`, API, informe prospectivo, Observabilidad y `trial.js`.
  `not_started` muestra “Aún no iniciado” y no se confunde con cerrado/offline/
  cero resultados; la política de pausa aplica stake 0 también antes de activar.
- **Preflight read-only**: `tools/trial_preflight.py` no importa `api.server`,
  no crea DB y usa SQLite `mode=ro` + `PRAGMA query_only=ON`. Separa checks
  `local_infrastructure` de `real_providers`, informa ventana/identidad
  propuesta, fingerprint, política, DB examinada, checks y motivos; verifica
  DB/esquema sin migrar, estado del trial/rebaseline, protocolo 14/250/14/98,
  reloj, linaje pre-inferencia, frescura de fuentes (`missing/stale/error/
  not_submitted`), M0 de dos lados con timestamp anterior a emisión y cobertura,
  y R8 con sonda read-only NBA/ESPN. Un fixture o una sola fuente no se presenta
  como proveedor real verificado.
- **Activación explícita/atómica**: `tools/start_prospective_trial.py --activate
  --preflight <reporte> --reason "..."` revalida vigencia (900 s por defecto),
  fingerprint, política, DB y checks sensibles al tiempo; exige el flujo
  `--rebaseline` para cerrar/reemplazar; crea atómicamente `experiment_id`,
  ventana de 14 días, `experiment_seed`, snapshot `preflight_report` con hash y
  metadatos de motivo/timestamp; repetición idéntica es idempotente sin
  duplicar/extender; fallo intermedio revierte todo. Probado solo con SQLite
  temporal y fixtures: **ningún trial real fue iniciado**.
- **Base operativa y proveedores reales**: `config.DB_PATH` por defecto
  (`data/nba_quant_v3.sqlite`) sigue ausente en este checkout; no hay `.env` ni
  `DB_PATH` de entorno. Un preflight real en este entorno queda `BLOCKED` por
  DB operativa ausente/no seleccionada y proveedores reales sin verificar; las
  pruebas con sondas de fixture están marcadas `verification_mode=fixture`.

## 6. Actualización Fase 9 - trazabilidad doble, staging real y dashboard

- **Trazabilidad de activación corregida**: la Fase 8 conservaba un solo
  snapshot `preflight_report` aunque revalidaba; la Fase 9 persiste dos
  snapshots inmutables y distinguibles (`preflight_report_original` y
  `preflight_report` de revalidación fresca), con SHA-256, timestamp,
  `verification_mode`, checks y referencia exacta
  `preflight_authorizing_report="fresh_revalidation"`. La activación operativa
  exige `passed` + `verification_mode=live` en la comprobación decisiva R8 de
  ambos reportes; un `READY` de fixtures se rechaza sin escribir. La ruta
  fixture (`fixture_test_mode=True`) queda restringida a `pytest` y DB temporal
  con sonda inyectada; el CLI no la expone. Nuevas pruebas en
  `tests/test_phase8_preflight_activation.py` (15 en total).
- **Dashboard**: se corrigieron el subconteo de Tier A apostables (antes
  contaba `BETTABLE` de todos los tiers), `b2bCount` (antes contaba
  `undefined`/`null` como alerta), la mezcla `state.parlays`/`state.paperParlays`
  (ahora “Combinadas evaluables” y “Simulaciones en papel” separadas, con
  `ENABLE_PARLAYS=false` explícito) y los operadores abreviados sin interpretar
  (`Cuota máxima: 2,50`, `Factor supuesto de correlación: ×0,85` con nota de
  heurístico fijo no validado, `Ajuste supuesto del modelo: visitante −5,5 % ·
  local −3,5 %` separado de alertas detectadas). Se añadió un módulo puro
  `api/static/slate_logic.js` con pluralización española, formato de ausentes
  como `No disponible` (nunca cero), explicaciones visibles/accesibles con
  nombre/unidad/población/muestra para EV*, Wilson LB, intervalo bootstrap 90 %,
  Brier, Log-loss y ECE, y `parlays_enabled`/`parlay_rules`/`model_assumptions`
  en `/api/nba/picks`. Pruebas: `tests/slate_logic.test.cjs`,
  `tests/test_phase9_dashboard_logic.py` y `tests/layout_e2e.test.cjs`
  (Jornada/Validación en 1280, 125 %/200 % y 390 px sin overflow global).
- **Staging real aislado (sin activar)**: instalación nueva en
  `<ruta-de-staging>`;
  DB copiada con `sqlite3.backup` (`integrity_check=ok`, 1,850,179,584 bytes,
  316 snapshots) y migrada dos veces de forma idempotente solo en la copia. La
  fila legacy de `trial_run` quedó `blocked`
  (`missing_experiment_id`, `missing_experiment_seed_snapshot_id`) sin inventar
  metadata; el histórico de 29,723 predicciones permanece
  `experiment_id=NULL` sin linaje retroactivo. La DB y `.env` históricos
  conservaron sus SHA-256. En el `.env` de staging (modo 600) se fijaron
  `API_HOST=127.0.0.1`, puerto 8030, Telegram vacío, `AUTO_REFRESH=false`,
  `ENABLE_AUTO_SETTLEMENT=false`, `ENABLE_CLOSING_SCHEDULER=false` y
  `DB_PATH` solo a la copia.
- **Proveedores reales y refresco diagnóstico**: sondas limitadas en vivo
  registraron calendario NBA API (1297 juegos), stats NBA (30 equipos),
  lesiones ESPN (101 jugadores), disponibilidad oficial (30 celdas submitted, 2
  not_submitted), resultado final ESPN normalizado y cuotas/props locales (11
  eventos, 1583 props, 82 de dos lados en la sonda). `cdn.nba.com` devolvió
  HTTP 403 desde el entorno, por lo que resultados NBA/R8 quedaron no
  verificados; no se consumieron créditos de Odds API. El refresco manual
  (`ok=True`) verificó captura cruda antes de normalizar (tabla
  `colombia_raw` y snapshot crudo 1834 con SHA-256 coincidente; snapshot
  normalizado 1843 después) y no creó snapshots de activación/preflight. Los
  592 props únicos eran live, por lo que el snapshot `picks` quedó con 0 picks
  nuevos y sin recomendaciones monetarias. Preflight real: `BLOCKED`
  (`database_unchanged=true`) por `local.trial_state` (legacy abierto),
  `availability:not_submitted`, M0 `market_one_sided_only` y R8
  `unverified`/`live`/`live_verified=false`. No se ejecutó `--activate`. Las
  auditorías y capturas eran evidencia local de staging (no incluida en el
  repositorio) y el detalle operativo público está en
  `docs/PREFLIGHT_ACTIVATION.md`.
- **Fingerprint**: sin cambios en `models/`, `collectors/`, `utils/` ni
  defaults de `config.py`; checkout sin `.env`:
  `51e0bc1e47a3139e8cb131e62d243dd48bfe226378a7b0d513b260d278d2ea3d`; staging
  con `.env` histórico (`GAME_LOGS_LAST_N=15`): `63922577…211d`.

## 7. Actualización Fase 10 - bloqueos del preflight y Jornada

- **Legacy sin identidad (resuelto en staging, no en la instalación
  histórica)**: la fila histórica de `trial_run` no tiene `experiment_id` ni
  snapshot semilla; no se le inventó identidad. Se añadió
  `tools/close_legacy_trial.py` y archivo inmutable
  (`legacy_trial_archive` tabla + snapshot) que preserva la fila original con
  SHA-256, motivo y timestamp; `start_trial_once` y la evaluación prospectiva
  rechazan el legado y sus 29.723 predicciones permanecen con
  `experiment_id=NULL` (6.588 con fingerprint legacy) sin atribuirse al nuevo
  experimento. Tras probarlo en copia desechable, se aplicó cierre +
  `freeze_baseline --rebaseline --reason` solo en staging: snapshot
  `legacy_trial_archive` 1845, `rebaseline_seed` 1846, backup read-only,
  `integrity_check=ok`, `trial_history=0`, `experiment_seed=0`; **no se
  activó el trial**.
- **R8 segunda fuente oficial (resuelto)**: `cdn.nba.com` devolvía HTTP 403
  (fallo de proveedor/entorno, no de credenciales). Se cambió la fuente `NBA`
  a la API oficial `stats.nba.com` V3 (`BoxScoreSummaryV3` +
  `BoxScoreTraditionalV3` vía `nba_api`), exigiendo `gameStatus=3`,
  `period>=4`, identidad (`gameId` + `match_key` ET), marcador y boxscore; el
  payload crudo se conserva append-only en `result_raw_evidence` antes de
  normalizar. ESPN sigue como segunda fuente independiente; ausencia/error/no
  final → `pending`, desacuerdo → `review`, nunca confirmación por tiempo.
  Verificación real en staging: sonda live `passed` con
  `CHI_vs_UTA_2026-12-16` (NBA `0022600375`, ESPN `401910124`, 131–96, 27
  jugadores, `agree=true`, `raw_payload_sha256 4c1ae205…cef5c6f`).
- **Disponibilidad con `not_submitted` (resuelto por política R7
  preregistrada)**: `utils/availability_policy.py` fija
  `availability_both_teams_submitted_v1`: reporte oficial fresco ≤180 min;
  solo eventos con ambos equipos `submitted` son elegibles; un equipo
  `not_submitted`/ausente queda desconocido (nunca sano) y su partido/pick se
  excluye con motivo explícito; los partidos no afectados se evalúan por
  separado; un reporte posterior a `issued_at` no vuelve elegible un pick. Se
  informa cobertura por evento/oportunidad (16 eventos, 14 elegibles, 2
  excluidos DAL/IND, 30 celdas `submitted`, 2 `not_submitted`), separada del
  umbral 98 % de resultados confirmados. Refresh y API excluyen los props no
  elegibles del análisis preservando el crudo.
- **M0 sin props prepartido (bloqueo real restante)**: se distingue props live
  de prepartido (`utils/prop_pipeline.py`); los live se excluyen con
  `live_excluded` y si todos son live el motivo es `no_pregame_props`. Sonda
  acotada 2026-12-17T04:11Z: 3 eventos, 248 props todos live/one-sided, 0
  prepartido (Stake 403, Betano 404 registrados). Refresh diagnóstico 04:30Z:
  52 eventos, 192 props todos live, 0 prepartido, 0 picks nuevos, 0
  predicciones nuevas; no hay predicciones diagnóstico nuevas que atribuir,
  pero el flujo garantiza `experiment_id=NULL`, `PAPER_SIGNAL`, stake 0 y
  linaje completo cuando existan. Preflight real final 04:32Z: **`BLOCKED`**
  con único motivo `providers.m0_two_sided_market_evidence:blocked:no_pregame_props`
  (`database_unchanged=true`). Mejor ventana de repetición: mañana del día de
  juego ET (~14:00–17:00 UTC) o cerca del tip-off. No se ejecutó `--activate`.
- **Jornada y accesibilidad**: etiquetas naturales sin nombres internos,
  “Combinadas desactivadas” visible y `ENABLE_PARLAYS = false` solo en detalle
  técnico colapsado, “Combinadas evaluables”/“Simulaciones en papel”
  explicadas, tarjeta “Player Props Capturados” con funnel y “0 props
  prepartido elegibles”, “Partidos en Jornada” solo con un día y “Partidos
  próximos” + rango con varios, B2B/3in4 como fatiga detectada y ajuste fijo
  −5,5 %/−3,5 % solo como supuesto en panel expandible, operadores `×0,85`,
  `≤2,50`, EV*, Wilson LB, Brier, ECE y `No disponible` conservados. Staging
  real: banner “Preflight bloqueado; trial no iniciado”, “Partidos próximos 39
  · 17–21 dic 2026”, disponibilidad 14/16 con DAL/IND, sin overflow a
  1280/390; capturas y `staging_ui_probe.json` eran evidencia local de
  staging (no incluida en el repositorio).
- **Fingerprint y verificación**: tras los cambios de `models/validation.py`,
  `collectors/results.py`, `utils/availability_policy.py` y
  `utils/prop_pipeline.py`, el fingerprint de staging con `.env` histórico es
  `8c506b60a5e2dc5fbe463a3bc60cdaad568cf147581c6378266fe97ade3b27cd`
  (checkout sin `.env`: `8c4b37c0…763446`), congelado en `rebaseline_seed`
  1846. Suite: **418 passed, 1 warning**; tests Node/Edge aprobados. Fuente
  histórica intacta (SHA-256 de DB y `.env` sin cambios). Staging continúa sin
  activar y sin validación prospectiva real; M3–M8 no implementados; no hay
  afirmación de rentabilidad ni superioridad.
