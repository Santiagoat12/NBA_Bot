# Resultados diagnósticos y reevaluación reproducible (Fase 19)

Este documento cubre la obtención de resultados de predicciones/observaciones
diagnósticas, el análisis de fingerprints diagnósticos anteriores, el comando
offline de reevaluación y el contrato del próximo informe. No autoriza
liquidar apuestas registradas, activar trial, rebaseline ni modificar el modelo
servido.

## 1. Fingerprints diagnósticos anteriores (889 filas)

En la copia consistente de Fase 19 (`data/market_evaluations/copies/...`
creada con la API de backup de SQLite; SHA-256
`74c271e11c5306f60b172e62e1d902464c1a18ae0178382681304a5cb92bcace`,
`integrity_check=ok`) la población `diagnostic` tiene 2.404 filas: 1.515 con el
fingerprint vigente `a3d944867c46289a80323582392b5eaa5d7001cd73b1c8fd20f60baa89ff433c`
y 889 con fingerprints anteriores. Todas las filas diagnósticas, incluidas
las 889, tienen 0 resultados R8 confirmados y provienen de partidos del
2026-12-17/18. Las 889 filas se agrupan así (VERIFICADO EN DATOS: consulta
read-only sobre la copia; `issued_at` UTC; día de partido según `match_key`):

| Fingerprint | Filas | Fecha emisión (UTC) | Días de partido | Manifiesto / config efectiva | Evidencia de cambios | Comparabilidad con el vigente |
|---|---:|---|---|---|---|---|
| `8c506b60a5e2dc5fbe463a3bc60cdaad568cf147581c6378266fe97ade3b27cd` | 73 | 2026-12-17T18:25:38 | 2026-12-17 (73) | Sin `analysis_run_manifest`; snapshot 1855; config efectiva no capturada en manifiesto | Seed de rebaseline 1846; Fase 13 posteriormente modificó `models/hybrid_engine.py`, `collectors/results.py`, `collectors/colombia_scraper.py`, `utils/player_identity.py`, `utils/prop_pipeline.py` (REPORTADO en el informe local de Fase 13; evidencia no distribuida en el repositorio) | **Indeterminada**; no se reincorpora |
| `f4f4ecb758cdeefeef278fe7fb57ef58c04ad8f98b86fe824bb4c28a98ac0b67` | 75 | 2026-12-17T20:33:23 | 2026-12-17 (75) | Sin manifiesto; snapshot 1866; config efectiva no capturada | Fingerprint final de Fase 13 tras cambios de identidad/R8/dedupe (REPORTADO en el informe local de Fase 13; evidencia no distribuida en el repositorio) | **Indeterminada**; no se reincorpora |
| `4ea88df1f522d7153f8c203cb784747cd3233a91ce1973537ece4fbb07c6a466` | 220 | 2026-12-17T21:27:07–22:31:33 | 2026-12-17 (220) | Manifiestos 1883/1891/1900; `config_sha256=34c9778d809fd85b…` | Baseline 1874; Fase 14 cambió `utils/model_identity.py`, `models/hybrid_engine.py`, `models/slate_audit.py` (REPORTADO) | **Indeterminada**; no se reincorpora |
| `4af5cd969823b738427c76a13f1c7e232d119f559116c532f162213937dbcd18` | 23 | 2026-12-18T00:07:31 | 2026-12-17 (23) | Manifiesto 1909; `config_sha256=34c9778d809fd85b…` | Fase 15 cambió `models/calibration_audit.py`, `utils/availability_policy.py` (REPORTADO) | **Indeterminada**; no se reincorpora |
| `cb4123ebc21095ac2ffa591ce39aa3cc7fec0d298922bd7d7fdf15c74b05531b` | 498 | 2026-12-18T00:59:00–02:00:45 | 2026-12-17 (60), 2026-12-18 (438) | Manifiestos 1921/1930/1939/1950; `config_sha256=34c9778d809fd85b…` | Fase 16 cambió `models/calibration_audit.py`, `models/trial_policy.py` y capa de linaje/observaciones (REPORTADO); Fase 17 añadió `utils/analysis_scope.py`, `collectors/live_*`, cambios en `collectors/colombia_scraper.py` y `config.py` (REPORTADO) | **Indeterminada**; no se reincorpora |
| `a3d944867c46289a80323582392b5eaa5d7001cd73b1c8fd20f60baa89ff433c` (vigente) | 1.515 | 2026-12-18T03:14:49–18:05:55 | 2026-12-18 (1.515) | Manifiestos 1959/1968/1977/1989/2000/2009; `config_sha256=e25a2603274c32a9…` igual a staging actual | Fase 17 + Fase 18/19 sin cambios en `models/`, `collectors/`, `utils/`, `config.py` | **Usada** para el análisis del vigente |

- **Diferencia de configuración efectiva verificada en datos**: entre
  `34c977…` (manifiestos de 4ea88/4af5cd/cb412) y `e25a260…` (a3d944 actual)
  sólo cambiaron 11 claves de seguimiento live (`LIVE_BACKOFF_BASE_SECONDS`,
  `LIVE_BACKOFF_MAX_SECONDS`, `LIVE_CACHE_SECONDS`, `LIVE_FINAL_REFRESH_SECONDS`,
  `LIVE_POLL_SECONDS`, `LIVE_PREGAME_WINDOW_MINUTES`,
  `LIVE_PROVIDER_TIMEOUT_SECONDS`, `LIVE_SCOREBOARD_CACHE_SECONDS`,
  `LIVE_STALE_SECONDS`, `LIVE_TRACKING_ENABLED`, `LIVE_TRACKING_SCOPE`); las
  claves de modelo/riesgo/validación coinciden. Sin manifiesto en
  `8c506`/`f4f4`, la configuración efectiva de esos lotes no está capturada de
  forma durable en la DB.
- **Cambios de código y por qué no se declara equivalencia**: los fingerprints
  anteriores corresponden a fases de identidad/R8/linaje/observabilidad y
  alcance; aunque algunos cambios documentados parecen no tocar la fórmula de
  `p_model` (p. ej. auditoría o claves live), otros tocan
  `models/hybrid_engine.py`, `collectors/colombia_scraper.py` o
  `utils/analysis_scope.py` y pueden alterar entradas, elegibilidad o el
  recorrido emitido. Git del repo sólo contiene instantáneas publicadas
  (`3f6cd05`, `9a42bd4`, `99d39ab`), no el código ejecutable de cada
  fingerprint intermedio, y no existe un replay reproducible de esos lotes
  contra el código vigente; por tanto la **comparabilidad predictiva se
  clasifica como indeterminada** y las 889 filas permanecen excluidas del
  análisis del modelo vigente (el evaluador filtra `model_fingerprint ==
  servido`). No se reincorporan ni se usan para decidir.

## 2. Cómo se obtienen y persisten resultados diagnósticos

El flujo existente es server-side (`collectors/results.py`,
`collectors/settlement_service.py`, `storage/settlement.py`):

1. **Consultar proveedores** (`collectors/results.py::fetch_result_evidence`,
   ~588-627): consulta NBA (`stats.nba.com` V3 vía `nba_api`) y ESPN de forma
   independiente; no usa un proveedor como fallback silencioso del otro.
   `_fetch_nba_result`/`_fetch_espn_result` guardan payload crudo antes de
   normalizar en `result_raw_evidence` (append-only) y cachés de calendario/
   resultados en `snapshots` (`settlement_schedule`, `results_espn_<fecha>`,
   `results_nba_unavailable` si falla NBA). Los estados provisionales/parciales
   se rechazan (`gameStatus != 3`, periodo <4, `STATUS_FINAL` incompleto,
   boxscore parcial, jugador ambiguo); el tiempo transcurrido solo nunca
   confirma final.
2. **Guardar resultados y evidencia de pronósticos**
   (`storage/settlement.py::SettlementStore.observe_result`, ~465-604):
   valida identidad/boxscore/timestamps (`_validate_final_game`), inserta
   `result_evidence` append-only (con `payload_sha256`, `identity_json`,
   `payload_json`, timestamps; triggers `no_update`/`no_delete`), mantiene
   `result_games` con estado `pending`/`review`/`confirmed`, y solo confirma
   (`confirmed=1`, `state='confirmed'`) cuando la última evidencia NBA y ESPN
   coincide en identidad, marcador, tiempos y boxscore
   (`compare_final_evidence`). Un proveedor faltante deja `pending` con motivo
   explícito; una discrepancia deja `review` con diferencias; una contradicción
   posterior a la confirmación pasa a `review` sin sobrescribir el payload/digest
   confirmado. `apply_official_result` (~649-726) inserta `prediction_results`
   (`INSERT OR IGNORE`) para todas las predicciones del partido y
   `prediction_observation_results` (`INSERT OR IGNORE`, con `event_key`,
   `reject_reason`, probabilidades, `model_fingerprint`, `actual_value`,
   `result`, `source`, `evidence_digest`, `r8_confirmed=1`) para las
   observaciones del partido. `predictions` y `prediction_observations` no se
   actualizan; sus triggers de inmutabilidad siguen vigentes.
3. **Liquidar apuestas registradas**: dentro del mismo `apply_official_result`
   solo se liquidan apuestas `PENDING` con `auto_settle=1`,
   `tracking_scope=local_tracking_v1` y `compatibility_status=compatible`; las
   históricas `legacy_imported`/`unverified` quedan fuera. `settle_bet` es
   idempotente y audita en `settlement_audit`.

Preguntas de alcance actual (VERIFICADO EN CÓDIGO):

- **¿Funciona sin apuesta registrada?** Sí. `result_candidates` (~617-637)
  selecciona partidos con predicciones sin `prediction_results` cuyo
  `start_time` está entre `now-30 días` y `now-90 minutos` (además de apuestas
  `auto_settle=1` compatibles); no exige apuesta. `apply_official_result`
  resuelve predicciones y observaciones aunque `bets` esté vacío. Matiz: la
  lista de candidatos se ancla en predicciones; si un partido solo tuviera
  observaciones sin predicción ni apuesta elegible, `run_settlement` no lo
  incluiría por sí solo.
- **¿Depende de navegador abierto?** No para la resolución final. El flujo de
  resultados es server-side; el navegador sólo consume `/api/bets/live` para
  seguimiento provisional y no confirma R8 ni liquida. El endpoint manual
  `POST /api/settlement/check` (protegido por token, ~1191-1194) devuelve 202
  y ejecuta `run_settlement` como tarea en background del servidor; no requiere
  navegador abierto, pero sí que el proceso API permanezca activo hasta
  terminar.
- **¿Depende del cierre automático de apuestas?** No para resolver
  predicciones/observaciones. `run_settlement` se invoca por endpoint o por
  scheduler (`_settlement_scheduler`, sólo si `ENABLE_AUTO_SETTLEMENT=true`);
  en staging `ENABLE_AUTO_SETTLEMENT=false`, `AUTO_REFRESH=false` y
  `ENABLE_CLOSING_SCHEDULER=false`, por lo que no hay scheduler y se requiere
  endpoint/comando manual. El cierre automático sólo decide qué apuestas
  `auto_settle=1` compatibles se liquidan; no controla la resolución de
  pronósticos.
- **¿Exige comando manual o endpoint?** En staging sin scheduler sí: el
  endpoint con token `POST /api/settlement/check` o un comando offline que use
  la lógica existente. No existe un CLI de liquidación separado en tools/ antes
  de esta fase.
- **¿Conserva evidencia e identidad R8?** Sí: `result_raw_evidence` (crudo),
  `result_evidence` (normalizado append-only, fuente/digest/timestamps),
  `result_games` (payload canónico/digest/sources_json/confirmación) y las
  claves de identidad NBA/ESPN; el evaluador reverifica `result_games` y ambas
  evidencias independientes con sus digests. `result_evidence_no_update/delete`
  y `result_raw_evidence_no_update/delete` impiden reescribir.
- **¿Maneja discrepancias y provisionales?** Un solo proveedor → `pending` con
  motivo “falta evidencia independiente”; desacuerdo NBA/ESPN → `review` sin
  confirmar; finales especiales/parciales/provisionales se rechazan; una
  contradicción posterior a confirmación deja `review` y conserva el resultado
  confirmado sin reabonar automáticamente.
- **¿Excluye invalidaciones?** El evaluador de selección, calibración y
  reportes excluyen `prediction_invalidations` vía
  `storage.invalidation.invalidated_ids`; el wrapper de reevaluación excluye
  explícitamente filas invalidadas de su selección. Matiz: el
  `apply_official_result` existente no filtra invalidaciones al insertar
  `prediction_results` (sí quedan excluidas aguas abajo en análisis), por lo que
  no se debe interpretar la mera existencia de una fila en
  `prediction_results` como elegibilidad analítica.

**Separación de responsabilidades**: este bloque prepara (a) consultar
proveedores y (b) guardar resultados/evidencia de pronósticos; **no autoriza
(c) liquidar apuestas**. El wrapper nuevo evita llamar a
`apply_official_result`/`settle_bet` y persiste resultados de pronósticos
seleccionados sin tocar `bets`, `settlement_audit` ni `bankroll_state`.

## 3. Comando único de reevaluación

`tools/run_diagnostic_reevaluation.py` (offline, fuera del fingerprint)
encadena:

1. **Selección explícita**: sólo población `diagnostic` con fingerprint
   vigente, `match_days` indicados (por defecto se filtra por jornada; opción
   vacía = todas las jornadas en ventana), `start_time` en
   `[now - max_age_days, now - min_post_start_minutes]`, sin invalidaciones y
   con resultados aún no presentes; nunca incluye `legacy_imported`,
   `prospective` no diagnostic ni otros fingerprints. Ancla los partidos en
   predicciones diagnósticas seleccionadas y añade sus observaciones
   diagnósticas con el mismo `match_key` y fingerprint vigente.
2. **Persistencia idempotente**: consulta proveedores sólo para los
   `match_key` seleccionados; guarda evidencia/resultados con el esquema
   existente (`observe_result`, `INSERT OR IGNORE`); si ya está todo confirmado
   y persistido para la selección, es un **no-op estricto** (no consulta
   proveedores ni escribe en la DB). No liquida ni modifica apuestas.
3. **Copia consistente nueva**: `sqlite3.Connection.backup` desde la DB de
   origen abierta en solo lectura, verificando `PRAGMA integrity_check`,
   `journal_mode`, `page_count`, tamaño y SHA-256; escribe metadato junto a la
   copia (`kind=sqlite3_backup_api_consistent_copy`, `sqlite_backup_api=true`,
   fechas UTC, hash, integridad).
4. **Evaluación**: ejecuta `tools/market_selection.py` (v3 exploratoria actual)
   en modo read-only sobre la copia con `copy_metadata`, escribiendo artefactos
   locales en `output_dir/runs/` y `latest.json`. La evaluación v3 es
   exploratoria de desarrollo: no consulta ni calcula desempeño del holdout, no
   produce confirmación y deja el protocolo confirmatorio bloqueado.
5. **Informe**: genera `output_dir/reports/<run_id>.md` y `latest.md` con el
   contrato de la sección 5 y tabla de cobertura antes de métricas/decisiones.

### Escrituras autorizadas en staging

Cuando hay población seleccionada y no es no-op, el wrapper sólo puede
escribir en la SQLite de staging:

- `result_raw_evidence` (payloads crudos append-only de proveedores para los
  `match_key` seleccionados, si la consulta real usa los helpers de
  `collectors/results.py`).
- `result_evidence` (evidencia normalizada append-only de los `match_key`
  seleccionados).
- `result_games` (estado/confirmación/motivo de los `match_key` seleccionados).
- `prediction_results` (sólo IDs de predicciones diagnósticas seleccionadas del
  fingerprint vigente; `INSERT OR IGNORE`).
- `prediction_observation_results` (sólo IDs de observaciones diagnósticas
  seleccionadas del fingerprint vigente; `INSERT OR IGNORE`).
- `snapshots` únicamente de cachés de resultados de proveedores escritos por
  los helpers existentes (`settlement_schedule`, `results_espn_<fecha>`,
  `results_nba_unavailable`), nunca snapshots de inferencia/picks/trial.
- Archivos locales en `output_dir`: copias `copies/*.sqlite` + metadatos,
  artefactos `runs/*.json`, `latest.json`, `reports/*.md`. En cierre B/v3 no se
  crean ledger ni registro de propuestas; los ledgers v1/v2 existentes sólo se
  leen para heredar consumos. Todo es local/ignorado por Git.

No escribe `predictions`, `prediction_observations`, `prediction_lineage`,
`lineage_provenance`, `bets`, `settlement_audit`, `bankroll_state`,
`trial_run`, `trial_history`, no toca `result_*` de partidos no seleccionados,
no abre la base histórica, no lee/imprime secretos y no usa
`apply_official_result`/`settle_bet`. No activa trial/schedulers, no hace
rebaseline, no dispara refresh de inferencia ni consulta el holdout para elegir
versiones.

### Invocación pública reproducible

El wrapper es una herramienta Python del propio repositorio y no depende de
archivos privados ni de evidencia local. Desde la raíz del checkout, con tu
`.env` local o variables de entorno ya configuradas:

```bash
python tools/run_diagnostic_reevaluation.py \
  --db data/nba_quant_v3.sqlite \
  --output-dir data/market_evaluations \
  --population diagnostic \
  --match-days 2026-12-18
```

- `--db` es la SQLite local de trabajo (se abre para leer la población
  seleccionada y, si hay partidos elegibles sin resultado completo, escribir
  únicamente los resultados/evidencia seleccionados descritos arriba).
- `--output-dir` es un directorio local ignorado por Git donde se guardan
  copias consistentes, artefactos e informes (`reports/latest.md`).
- `--population diagnostic` es la única población permitida; `--match-days`
  acepta una lista separada por comas (`2026-12-18,2026-12-19`) y puede omitirse
  (o dejarse vacío) para usar todas las jornadas dentro de la ventana temporal
  de 30 días.
- `--runtime-root /ruta/a/un/runtime` es opcional: úsalo solo si ejecutas el
  wrapper del checkout contra otro directorio de runtime aislado que tenga su
  propio `.env` y código servido (por ejemplo, una instalación local separada
  con su propia configuración efectiva). Si ejecutas el repositorio clonado
  normal desde su raíz, no lo necesitas.
- Opciones de reproducibilidad/ajuste: `--min-post-start-minutes` (90 por
  defecto), `--max-age-days` (30), `--bootstrap-samples` (1000), `--seed` (430)
  y `--now` (timestamp UTC solo para pruebas reproducibles).

El comando **no se ejecutó** durante el cierre documental de Fase 19: sus
funciones, idempotencia, copia, evaluación e informe se probaron sobre SQLite
temporal y datos sintéticos. No imprime secretos, no usa la base histórica, no
consulta el holdout para elegir versiones y no liquida apuestas.

### Estado actual y condición para ejecutarlo

- Reloj verificado: `2026-12-18T20:32Z` (UTC). En la copia Fase 19 y en la DB
  activa de staging, las 404 oportunidades canónicas del fingerprint vigente
  tienen `start_time` entre `2026-12-19T00:00:00Z` y
  `2026-12-19T01:00:00Z`; al corte están **prepartido** (no han iniciado), 0
  resultados R8/predicciones resueltas y 12 partidos distintos. No hay finales
  nuevos que reportar y no se ejecutó recolección/escritura de resultados.
- Condición para repetir el comando: esperar a que los partidos del
  `2026-12-18` (hora ET) hayan **finalizado realmente** y exista evidencia final
  independiente NBA+ESPN disponible; no se inventa una hora exacta de
  finalización. El propio comando no selecciona partidos hasta que
  `start_time <= now - min_post_start_minutes` (90 min por defecto) y aun así
  devolverá resultados sólo si ambos proveedores confirman acuerdo R8; los
  pendientes se reportan como tales. Para jornadas posteriores, ajustar
  `--match-days` u omitirlo para usar la ventana de 30 días.

## 4. Contrato del próximo informe

`render_report` en `tools/run_diagnostic_reevaluation.py` garantiza este orden:

**Antes de cualquier métrica**

1. Identidad de la copia consistente (tipo, archivo, fecha UTC, SHA-256,
   tamaño, integridad, journal_mode, fingerprint servido, SHA evaluador y
   política).
2. Corte temporal y población (timestamp de evaluación, ventana de selección,
   filtro de jornadas, población diagnostic/fingerprint vigente, poblaciones
   clasificadas, dataset digest).
3. Tabla de cobertura por mercado del punto 8: oportunidades canónicas, con M0,
   sin M0, R8 WON/LOST, pendientes, VOID/EXCLUDED, no verificadas, excluidas
   pre-resultado (pares con/sin M0), y tabla de pendientes por causa y estado
   de evento; unidades y reconciliación declaradas.
4. Resultados nuevos, ya existentes y no resueltos (predicciones,
   observaciones, partidos confirmados por evidencia existente/nueva, errores,
   sin evidencia, evidencia añadida).
5. Motivos de exclusión (pre-resultado, invalidadas, duplicados, base M0 y
   población sin M0).
6. Partidos y jornadas distintos por mercado, con M0 y sin M0.
7. Estado del holdout (ledger v3 no escrito en este bloque; consumos
   heredados v1/v2/v3 reconstruidos o indeterminados, v1/v2 preservados;
   protocolo confirmatorio v3 bloqueado/no operativo y estado por mercado).

**Después de la cobertura**

8. Métricas permitidas por la política e incertidumbre (solo desarrollo:
   validación y contrastes sin M0; el holdout no se consulta ni evalúa en
   desempeño; si no hay condiciones se declara explícitamente “sin métricas ni
   ganadores”).
9. Decisión por mercado (estado, candidato, vigente retenido, elegibilidad de
   promoción, motivos y qué falta).
10. Limitaciones declaradas (validación no es confirmación, M0 para promoción,
    dependencia entre jornadas, líneas sintéticas excluidas, pendientes no
    imputados).
11. Cambios respecto de la evaluación anterior (run, política, fecha y estados/
    candidatos por mercado; o “sin evaluación previa”).

Si no hay resultados o condiciones, el informe lo dice y no fabrica métricas,
intervalos ni ganadores; la decisión permanece `evidencia_insuficiente` y se
conserva el modelo vigente.
