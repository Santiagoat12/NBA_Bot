# Protocolo preregistrado — próximo experimento prospectivo

> **Nota de publicación:** las referencias a `docs/evidence/...` son evidencia
> local de auditoría no incluida en el repositorio; no son requisito para
> instalar, ejecutar ni probar la aplicación publicada.

Estado: **propuesta no iniciada**. No activa `active_weights`, no cambia pesos,
no modifica el experimento vigente ni la política de recomendaciones. Se
redacta antes de observar resultados y sirve como especificación separada para
un futuro trial. Ninguna conclusión de este documento debe leerse como
evidencia ya obtenida.

Actualización de implementación (Fases 7–14): los prerrequisitos técnicos de
evaluación de experimentos cerrados, referencia temporal del backtest,
confirmación R8 por acuerdo independiente NBA/ESPN con historial de evidencias,
linaje durable pre-inferencia y resultados de observaciones rechazadas están
implementados y cubiertos por pruebas. Fase 8 añade preflight read-only
(`tools/trial_preflight.py`), activación explícita/atómica/idempotente
(`tools/start_prospective_trial.py --activate --preflight ... --reason ...`),
estados explícitos `not_started/open/closed/changed/blocked` y elimina todo
inicio implícito desde API, lifespan, refresh, dashboard o schedulers. Fase 10
actualiza la fuente oficial NBA de resultados a `stats.nba.com` V3, fija la
política preregistrada de disponibilidad `availability_both_teams_submitted_v1`,
define M0 solo con props prepartido y añade cierre/archivo explícito del trial
legacy sin identidad (`legacy_unidentified`) seguido de rebaseline en staging
aislado. Fase 13 endurece la identidad jugador–equipo–partido con evidencia
temporal exacta y rechazos auditables, separa semánticas temporales R8
(`provider_start_time`, `scheduled_start_time`, `actual_start_time`,
`captured_at`, `reschedule_evidence`), y formaliza la deduplicación M0 de
representaciones equivalentes (`over_under` + `threshold_yes_no`) con
denominadores explícitos (filas crudas históricas, ofertas únicas, pares
Over/Under, oportunidades canónicas y elegibles) sin contar duplicados en
observaciones, rechazos ni métricas. Fase 14 añade validación compartida de
compatibilidad de baseline/rebaseline (`baseline_compatibility_v1`) en
preflight y dentro de la transacción de activación, y replay determinista
offline desde snapshots inmutables (`tools/replay_analysis.py`,
`analysis_run_manifest`), con `not_reproducible` explícito para ejecuciones
históricas sin inputs congelados. El protocolo sigue **sin iniciar**: no hay
trial real activado, no se ejecutó `--activate`, no se tocó la instalación
histórica y el trial legacy no se atribuyó al nuevo experimento. En staging
aislado se creó el rebaseline explícito `rebaseline_seed` 1874
(2026-12-17T21:22:56Z) con fingerprint
`4ea88df1f522d7153f8c203cb784747cd3233a91ce1973537ece4fbb07c6a466`, versión
`4.3.0` y política `trial-2026-12-v1`, conservando el snapshot 1846 y sus
artefactos. El preflight real fresco de staging (2026-12-17T21:35:56Z) quedó
`READY` en solo lectura con `local.baseline_compatibility=passed`, sonda R8
live verificada y M0 prepartido verificado; el refresh diagnóstico produjo 70
predicciones nuevas `PAPER_SIGNAL` stake 0 `experiment_id=NULL` y el replay
determinista reconstruyó 70/70 picks y 1.579/1.579 candidatos con 0
diferencias. La activación sigue siendo una decisión explícita y separada; el
trial no se inicia automáticamente y la foto `READY` caduca si envejecen las
fuentes.

Actualización Fase 15: la población emitida se clasifica con procedencia
durable y auditable `population_provenance_v1` (`lineage_provenance_sets` /
`lineage_provenance`, append-only), separando `legacy_imported` (29.723
predicciones históricas verificadas por IDs/campos exactos, sin snapshot ni
linaje retroactivos), `diagnostic` (368 predicciones y 7.945 observaciones
nuevas con `experiment_id=NULL` pero provenance verificable), `prospective`
(solo con experimento + fingerprint + ventana) y `unclassified` (crítico).
Esto evita atribuir al nuevo experimento filas diagnósticas antiguas o
históricas y evita tratar `experiment_id=NULL` como legacy. La cobertura de
disponibilidad se reporta separada por eventos (39), registros equipo–partido
(78) y equipos únicos (30), con rango de fechas y oportunidades actuales,
conservando R7 (nunca saludable por ausencia) y sin equipararlo al umbral 98 %
de resultados confirmados. Los conflictos ESPN/reporte oficial se conservan
todos con estados originales/normalizados, IDs, equipo, evento, timestamps,
delta y regla, clasificados en `current_disagreement`, `different_moments`,
`identity_or_normalization` y `source_missing_or_stale`; no se elige el estado
más favorable. El estado de experimento y el preflight se muestran separados
(`Aún no activado`, `Preflight pendiente de verificación`, trial histórico
archivado/excluido del denominador moderno). El cambio de código de Fase 15
cambia el fingerprint de staging a
`4af5cd969823b738427c76a13f1c7e232d119f559116c532f162213937dbcd18`, por lo que
el baseline 1874 (`4ea88df1…c6a466`) queda bloqueado con
`baseline_fingerprint_mismatch` hasta un rebaseline explícito futuro; no se
ejecutó rebaseline ni activación. Evidencia:
`docs/evidence/fase15/verification_report.md`.

## Pregunta e hipótesis

Pregunta principal: ¿el motor congelado M2 tiene menor pérdida probabilística
que el mercado sin margen M0 y que un baseline histórico sencillo M1 sobre las
mismas observaciones prospectivas elegibles?

Hipótesis confirmatoria primaria (H1): en la población emparejada definida
abajo, la diferencia pareada de Brier Score `M2 - M0` es menor que cero
(menor pérdida de M2) con intervalo de confianza agrupado por partido que
excluye cero en el sentido favorable.

Hipótesis secundarias preregistradas:

- H2: `M2 - M0` en Log Loss es menor que cero con el mismo criterio agrupado.
- H3: `M2 - M1` en Brier Score y Log Loss es menor que cero con el mismo
  criterio agrupado.
- H4: la calibración de M2 no empeora materialmente frente a M0
  (`ECE_M2 <= ECE_M0`) y la cobertura de intervalos P05–P95 de M2 no se aleja
  más de 5 puntos porcentuales de su objetivo de 90 % (separando explícitos de
  aproximaciones).

No se prueba rentabilidad ni superioridad de apuestas; cualquier ROI o CLV se
reporta solo como descriptivo y no forma parte de la regla de decisión.

## Población y unidades

1. **Población de emisión**: predicciones de props de jugador aceptadas,
   emitidas dentro de `[started_at, ends_at]` del nuevo `experiment_id`, con
   `model_fingerprint` igual al fingerprint congelado del experimento.
2. **Elegibilidad temporal**: `issued_at` válido y estrictamente anterior a
   `start_time`; snapshots de linaje existentes; sin reconstrucción de M2.
3. **Resultado confirmado (R8)**: solo resultados `WON`/`LOST` respaldados por
   `result_games` con `confirmed=1`, `state='confirmed'`, identidad de partido
   y digest válidos, acuerdo entre evidencias finales independientes `NBA` y
   `ESPN` (identidad, marcador y boxscore) conservadas en `result_evidence`, y
   sin contradicciones. Una sola fuente, desacuerdo, resultado no confirmado,
   `VOID`, `EXCLUDED` o pendiente no entra en la métrica binaria principal.
   **Proveedor oficial NBA (actualizado antes de cualquier activación):** la
   evidencia `NBA` se obtiene de la API oficial de estadísticas
   `stats.nba.com` V3 (`BoxScoreSummaryV3` + `BoxScoreTraditionalV3` mediante
   `nba_api`), con `gameStatus=3` y `period>=4` exigidos explícitamente; el
   payload crudo de resumen+boxscore se conserva append-only en
   `result_raw_evidence` (tabla y snapshot inmutables, con SHA-256, proveedor,
   endpoint, `game_id` y timestamp de captura). Se documenta la procedencia
   (API oficial de la NBA vía `stats.nba.com` V3), términos de uso (consulta
   pública de solo lectura con `nba_api`, sin credenciales ni redistribución;
   uso interno de verificación), identidad (`gameId` numérico y `match_key` con
   fecha ET del horario programado), marcador por equipo y boxscore por jugador
   (incluidos DNP explícitos). Los dos endpoints de `stats.nba.com` son una
   sola fuente (`NBA`), no dos fuentes independientes. `ESPN` sigue siendo la
   segunda fuente independiente. El antiguo CDN `cdn.nba.com` devolvió HTTP
   403 en el entorno WSL y queda solo como diagnóstico heredado; no se rebaja
   R8 a una sola fuente ni se confirma por tiempo transcurrido. Cualquier
   ausencia, error, partido aún no final o desacuerdo deja el resultado en
   `pending`/`review` y el preflight R8 en `BLOCKED` si no hay una segunda
   fuente final verificable.

   **Semántica temporal R8 (Fase 13, contrato explícito):** cada evidencia
   normalizada conserva `start_time` original y añade campos separados:
   `provider_start_time` (timestamp publicado por el proveedor),
   `scheduled_start_time` (hora programada; en NBA `gameTimeUTC`, que coincide
   con `gameDateTimeUTC` de la agenda oficial), `actual_start_time` (inicio
   efectivo evidenciado; en ESPN primer `play.wallclock`), `captured_at` y
   `reschedule_evidence` (campos crudos, agenda oficial y detección explícita
   de discrepancia programada). `meta.time` de NBA no se usa como UTC. La
   comparación R8 exige acuerdo en identidad, marcador y boxscore y compara
   conceptos homólogos: programada vs programada debe coincidir exactamente
   (cualquier discrepancia conserva `review`); real vs real debe coincidir
   cuando ambos la evidencian; la hora del proveedor solo se compara como
   programada o como minuto de inicio real cuando la evidencia del primer
   `play.wallclock` demuestra esa semántica (mismo minuto, sin tolerancia
   ampliada). Si NBA informa hora programada y ESPN demuestra hora real, no se
   exige igualdad: se exige orden (`actual_start_time >= scheduled_start_time`),
   coherencia de fecha deportiva ET basada en la programada y explicación
   explícita para retrasos > 24 h; un retraso normal evidenciado se acepta sin
   inventar tolerancia, y si la semántica de la fuente queda sin demostrar se
   conserva `review` (`start_time_semantics_unresolved`). Un `expected_start_time`
   de agenda que discrepa de `gameTimeUTC` queda registrado como evidencia de
   reprogramación y conserva `review`. El cruce de medianoche UTC/ET se
   resuelve por la fecha ET del horario programado, no por la hora real.
4. **M0 (unidades y deduplicación, Fase 13)**: probabilidad de mercado sin
   margen calculada en la emisión con cuotas de ambos lados y timestamp válido;
   se excluyen mercados one-sided o sin evidencia de dos lados. No se imputa
   M0. Solo cuentan props **prepartido** (no live ni iniciados) de eventos con
   disponibilidad elegible; el timestamp de captura debe ser anterior a la
   emisión y al inicio del partido; la probabilidad M0 usa Power devig
   (`remove_vig_two_way`) y se reporta cobertura y motivos de descarte por
   etapa. Unidades explícitas: (a) **fila cruda** = cada fila de props devuelta
   por un proveedor antes de deduplicar; (b) **oferta única** = clave
   proveedor(casa)/evento/jugador/mercado/reglas/línea tras colapsar solo
   representaciones equivalentes conservando referencias a todas las filas
   originales; casas distintas son ofertas independientes; (c) **par
   Over/Under** = oferta única con Over y Under válidos en la misma fila/captura
   (nunca mezcla casas ni filas); (d) **oportunidad canónica** = clave
   evento/jugador verificado/mercado/reglas/línea que agrupa ofertas de una o
   varias casas; (e) **oferta/oportunidad elegible** = prepartido que supera
   identidad exacta, horario y disponibilidad. `over_under` y
   `threshold_yes_no` solo se deduplican si coinciden proveedor, evento,
   jugador, mercado, línea, reglas de resolución/prórroga/push, estado live y
   hora de inicio, y la etiqueta `N+` corresponde a `línea N-0.5`; reglas
   distintas nunca se colapsan. La cobertura principal usa **ofertas únicas**
   como denominador (p. ej. Fase 12: 431/2.604 = 16,55 % y 264/1.302 = 20,28 %
   de oportunidades canónicas con par); el 14,9 % histórico (431/2.892) se
   reporta etiquetado explícitamente como referencia sobre filas crudas y no
   como cobertura principal. Los duplicados equivalentes no se cuentan en
   rechazos, observaciones ni métricas; se informan numerador, denominador y
   etiqueta por unidad y por casa.
5. **Disponibilidad oficial R7 (política preregistrada `availability_both_teams_submitted_v1`)**:
   el reporte oficial NBA de lesiones/disponibilidad debe estar presente,
   parseable y fresco (≤ 180 minutos). Un evento es elegible solo si **ambos**
   equipos tienen celda explícita `submitted`. Un equipo `not_submitted` o
   ausente del reporte tiene estado desconocido (nunca saludable) y su partido
   queda excluido con motivo explícito; los partidos no afectados con ambos
   equipos reportados pueden evaluarse por separado. Un reporte con timestamp
   posterior a `issued_at` no vuelve elegible una predicción. El preflight
   bloquea si el reporte falta/está obsoleto/falla o no hay ningún evento
   completamente reportado, e informa cobertura por equipos/partidos y
   oportunidades elegibles/excluidas. Esta cobertura de disponibilidad **no**
   es el umbral del 98 % de resultados confirmados del experimento.
6. **Legacy sin identidad**: una fila histórica de `trial_run` sin
   `experiment_id` ni snapshot semilla nunca recibe identidad ni metadatos
   ficticios. Se cierra/archiva explícitamente con `close_legacy_trial`
   (`close_kind='legacy_unidentified'`, snapshot inmutable
   `legacy_trial_archive` con fila original y SHA-256) y requiere
   `--rebaseline` explícito antes de un nuevo experimento. Las predicciones
   legacy permanecen `experiment_id=NULL` y fuera de toda evaluación
   prospectiva; el nuevo experimento tiene identidad propia.
7. **M1**: promedio histórico expansivo con suavizado Beta(1,1) de resultados
   previos R8-confirmados del mismo mercado y lado, cuyo `settled_at` sea
   estrictamente anterior a `issued_at` y de otro partido. Sin historia previa
   confirmada, M1 no está disponible y la fila no entra en la comparación
   emparejada.
8. **Población primaria emparejada**: intersección de filas elegibles con M0,
   M1 y M2 disponibles y resultado confirmado. Se reportan cobertura y motivos
   de exclusión por modelo, además de M2 sobre todas las filas confirmadas
   disponibles y las poblaciones separadas de todas las oportunidades, picks
   aceptados y resueltos. Los picks rechazados/observacionales se reportan
   aparte y solo podrán entrar en sensibilidad si el esquema registra sus
   resultados confirmados (requisito previo de implementación).
9. **Identidad jugador–equipo–partido (Fase 13, `player_team_identity_exact_v1`)**:
   una fila de prop solo puede ser evaluable si el nombre canónico normalizado
   coincide **exactamente** (sin fuzzy como única prueba) con una entrada única
   del roster `player_stats`, cuya afiliación de equipo sea uno de los dos
   equipos del mismo evento (`match_key`, fecha ET y equipos coherentes) y cuya
   evidencia temporal sea válida para la fecha deportiva: snapshot capturado
   antes de la emisión y del inicio del evento, dentro de la fecha ET del
   evento y, si existe `team_history`, con rango vigente para la fecha. Un
   jugador ausente/ambiguo, de otro equipo, con equipo/ID declarado
   contradictorio, con snapshot posterior o con fecha de evento incoherente es
   rechazado con motivo explícito (`contradictory`/`unknown`), sin trasladar
   props entre partidos y sin producir predicción evaluable; el rechazo, su
   motivo, payload, referencias a filas originales y linaje se conservan. Las
   filas diagnósticas existentes pueden invalidarse de forma auditable y
   separada en la tabla append-only `prediction_invalidations` (sin borrar ni
   reescribir `predictions`/`prediction_observations`), quedando excluidas de
   informes y consumidores de métricas.

## Ventana temporal y corte

- Inicio: fecha UTC preregistrada tras congelar código, configuración,
  fingerprint y snapshot semilla.
- Ventana de emisión: **14 días** (`TRIAL_DAYS` vigente), con `started_at` y
  `ends_at` fijos e inmutables; una predicción emitida fuera de la ventana se
  excluye del experimento.
- Corte de resolución/evaluación: primer instante posterior a `ends_at + 24 h`
  en el que al menos el **98 %** de las predicciones maduradas (inicio ≤
  corte − 6 h o con resultado registrado) tenga resultado final confirmado
  R8 o exclusión oficial, con máximo de **7 días** posteriores a `ends_at`.
  Si al máximo no se alcanza el 98 %, el veredicto es evidencia insuficiente;
  no se extiende la ventana de emisión para maquillar cobertura.
- Corte de evaluación congelado: una sola evaluación confirmatoria. No se
  miran métricas primarias ni se re-ejecuta el bootstrap antes del corte.

## Métricas y regla de decisión

- Métricas por modelo en la población emparejada: Brier Score, Log Loss, ECE
  con 10 bins de igual ancho (`0.00–0.10` … `0.90–1.00`), Brier Skill Score
  frente a M0 y frente a la climatología emparejada, reliability bins,
  sharpness (`mean |p-0.5|`, desviación estándar) y cobertura de intervalos.
- Diferencias pareadas: media de `loss_modelo_a - loss_modelo_b` para Brier y
  Log Loss, con bootstrap de **10 000** remuestreos agrupado por `match_key`
  (unidad justificada: props del mismo partido comparten entorno, ritmo,
  lesiones y resultado). Semilla preregistrada `430`.
- Subgrupos predefinidos: los 8 mercados de props de jugador, lado
  `over`/`under` y tier `A/B/C`; se reportan todos, sin seleccionar los
  favorables. Cada subgrupo se marca insuficiente si no alcanza 250 resultados
  confirmados y 14 jornadas.
- Prueba de decisión confirmatoria (dos comparaciones primarias M2−M0 y
  M2−M1): para controlar multiplicidad se exige que el intervalo bootstrap al
  **97.5 %** (dos colas; Bonferroni para 2 comparaciones) tenga límite superior
  `< 0` en Brier y Log Loss frente a M0 y frente a M1, además de:
  - ≥ 250 resultados confirmados R8 y ≥ 14 jornadas independientes;
  - cobertura de resultados ≥ 98 %;
  - `ECE_M2 <= ECE_M0` (diferencia no positiva);
  - cobertura P05–P95 de M2 dentro de `[85 %, 95 %]` si hay al menos 250
    intervalos evaluables (explícitos y aproximaciones reportados por separado);
  - sin evidencia de fuga temporal, linaje roto o cambios de fingerprint
    durante el experimento.
- Si se cumple todo: veredicto **“evidencia prospectiva inicial favorable
  frente a M0 y M1 para el modelo congelado”**. No autoriza por sí solo un
  challenger ni dinero real; para cualquier M3–M8 se exigirá un protocolo
  nuevo, preregistrado y separado, con su propio `experiment_id`.
- Si falla cualquier criterio: veredicto **“modelo congelado no supera a M0/M1
  o evidencia insuficiente”**; se mantiene el baseline congelado sin promoción
  y se documentan los motivos por mercado/subgrupo.
- Prohibido: usar el bloque `test` para elegir features, pesos,
  hiperparámetros, segmentos o reglas; cambiar `active_weights` desde este
  protocolo; declarar rentabilidad o superioridad sin esta evaluación.

## Prerrequisitos antes de iniciar

Estado tras Fases 8–14 (el trial sigue sin iniciar y sin activar; en staging
aislado se cerró/archivó el trial legacy sin identidad y se creó un nuevo
rebaseline explícito con el código/configuración Fase 14, sin tocar la
instalación histórica ni pesos, `active_weights` o la política de
recomendaciones; no se ejecutó `--activate`):

1. **Implementado y probado**: evaluación correcta de experimentos cerrados,
   referencia temporal point-in-time del backtest, linaje durable
   pre-inferencia y resultados de observaciones rechazadas bajo R8.
2. **Implementado y probado el mecanismo; pendiente la ejecución real**:
   `tools/trial_preflight.py` genera un reporte read-only `READY`/`BLOCKED` y
   `tools/start_prospective_trial.py --activate --preflight <reporte> --reason
   "..."` crea atómicamente `experiment_id`, ventana de 14 días, fingerprint,
   política, snapshot `experiment_seed`, snapshot `preflight_report_original`
   (reporte original del operador) y snapshot `preflight_report` (revalidación
   fresca que autoriza), con ambos SHA-256/timestamps/verification_mode y
   `preflight_authorizing_report="fresh_revalidation"`. La activación operativa
   exige `verification_mode=live` y `passed` en la comprobación decisiva R8 de
   ambos reportes; un `READY` de fixtures no autoriza el trial real y la ruta
   fixture queda restringida a `pytest` con DB temporal. Desde Fase 14 la
   activación también recalcula el fingerprint efectivo y reejecuta
   `validate_baseline_compatibility` dentro de la transacción: exige un
   `rebaseline_seed` explícito con fingerprint/versión/política actuales,
   manifiesto y backup SHA-256 verificables, posterior al cierre/seed previo,
   con motivo y `previous_fingerprint`, no consumido por otro
   `experiment_seed`; un reporte `READY` anterior no basta si cambia el código
   o la configuración cubierta. Un baseline compatible no se invalida por
   antigüedad de cuotas (la frescura de fuentes es un check separado). En
   staging el `rebaseline_seed` 1874 congela el fingerprint
   `4ea88df1f522d7153f8c203cb784747cd3233a91ce1973537ece4fbb07c6a466`
   (versión `4.3.0`, política `trial-2026-12-v1`, backup
   `data/backups/rebaseline-20261217T212256Z.sqlite` SHA-256
   `db91ab64…ab636d`, manifiesto SHA-256 `ae3f4f69…5eb0fe7`, integridad SQLite
   `ok`), conservando el snapshot 1846 y sus artefactos. El preflight real
   fresco de staging `2026-12-17T21:35:56Z` quedó **`READY`** en solo lectura
   (`database_unchanged=true`, `local.baseline_compatibility=passed`), con R8
   live `passed` sobre `LAL_vs_MIN_2026-12-16` (NBA programada 02:30Z, ESPN
   real 02:47:38Z evidenciada por primer `wallclock`; `agree=true`) y M0
   prepartido verificado (2.628 ofertas únicas, 436 pares Over/Under,
   2.628/2.628 ofertas con identidad exacta verificada, 4 eventos elegibles).
   No se ejecutó `--activate` ni se inició ningún trial real; cualquier
   activación futura exige decisión explícita, preflight fresco y baseline
   compatible (sin rebaseline automático).
3. **Implementado y probado**: M0 queda auditable desde la evidencia de
   emisión de props **prepartido** de eventos con disponibilidad elegible
   (cuotas explícitas de ambos lados o `two_way`/Power/vig con timestamp
   válido anterior a emisión e inicio; las filas live, one-sided o sin
   evidencia se excluyen con motivo explícito y los live se reportan como
   `live_excluded`) y R8 exige acuerdo independiente NBA (`stats.nba.com` V3)
   /ESPN con historial de evidencias y payload crudo append-only
   (`result_raw_evidence`), sin inferencia por tiempo transcurrido.
4. **Implementado y probado con fixtures y DB temporal**: preflight read-only,
   activación atómica con doble reporte original/revalidación, gate live y
   rechazo operativo de fixtures, primer pronóstico vinculado con linaje
   completo, idempotencia, rollback, cierre/archivo legacy, rebaseline y
   estados `not_started/open/closed/changed/blocked`; ver
   `tests/test_phase6_prospective_readiness.py`,
   `tests/test_phase7_integrity_lineage.py`,
   `tests/test_phase8_preflight_activation.py` (15 pruebas),
   `tests/test_phase10_blockers.py` (9 pruebas),
   `tests/test_phase11_probe.py`,
   `tests/test_phase13_identity_temporal_m0.py` (identidad exacta temporal,
   R8 semántico, M0/dedupe, rechazos trazables e invalidación auditable) y
   `tests/test_phase14_baseline_replay.py` (8 pruebas: baseline compatible y no
   invalidado por antigüedad, mismatch de fingerprint/versión/política/config,
   snapshot/manifiesto/backup inválidos, rebaseline insuficiente/reutilizado,
   cambio dentro de la transacción de activación, replay exacto/detección de
   divergencia, `not_reproducible` por inputs faltantes/ fingerprint distinto y
   sanitización de respuestas públicas). La verificación real fresca de Fase 14
   en staging aislado ejecutó rebaseline explícito, sonda acotada
   `2026-12-17T21:24Z` (2.920 filas crudas, 2.626 ofertas únicas, 436 pares,
   `PREGAME_M0_CANDIDATES_FOUND`), refresh manual diagnóstico con 70
   predicciones nuevas `PAPER_SIGNAL` stake 0 `experiment_id=NULL`, 1.579
   observaciones nuevas y linaje completo; replay offline
   `reproducible` (70/70 picks, 1.579/1.579 candidatos, 0 diferencias) y
   replay histórico Fase 13 `not_reproducible` con faltantes exactos;
   preflight real `READY` en solo lectura; no se ejecutó `--activate`. Las
   pruebas ordinarias no conectan proveedores reales.
5. **Implementado y probado en Fase 16 (linaje durable de observaciones y replay con observaciones)**: cada observación aceptada o rechazada emitida desde `observation_lineage_v1` se vincula en la misma transacción con su ejecución (`analysis_run_manifest` común con inputs/configuración/reloj/fingerprint), el snapshot `picks` (oferta, filas originales, identidad/availability y motivo de rechazo), referencias de snapshot protegidas (`analysis_run_snapshot_refs`) y, cuando exista, el resultado confirmado posterior (`prediction_observation_results`); los snapshots referenciados son inmutables y no se podan. El replay offline reconstruye y compara aceptados (`predictions`) y rechazados/observacionales (`prediction_observations`) con su relación de linaje; la ejecución real de staging posterior al arreglo (manifiesto 1930 / picks 1929) fue `reproducible` con 0 diferencias y 2.106/2.106 observaciones coincidentes y enlazadas. Observaciones anteriores al contrato sin manifiesto/inputs exactos permanecen como `reconstruction_limited` (3.127 en staging; 6.476 sí se reconstruyeron exactamente mediante backfill aditivo sin modificar filas), y nunca se declaran reconstruibles. Las observaciones nuevas con linaje incompleto son un fallo crítico fuera del volumen histórico. El fingerprint de staging cambió a `cb4123ebc21095ac2ffa591ce39aa3cc7fec0d298922bd7d7fdf15c74b05531b` por los cambios en modelos/contrato; el baseline 1874 conserva `4ea88df1…c6a466`, por lo que el preflight read-only de Fase 16 queda `BLOCKED` por `baseline_fingerprint_mismatch` sin rebaseline ni activación. No se modificaron pesos, `active_weights`, umbrales, stake ni `experiment_id=NULL`; ningún resultado demuestra rentabilidad ni superioridad. Evidencia: `docs/evidence/fase16/verification_report.md`.
