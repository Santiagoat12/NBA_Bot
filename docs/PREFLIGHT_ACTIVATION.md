# Preflight y activación explícita del trial prospectivo

> **Nota de publicación:** las referencias a `docs/evidence/...` de este
> documento son evidencia local de auditoría de staging y no se distribuyen en
> el repositorio. No son necesarias para instalar, ejecutar ni probar la
> aplicación; las rutas operativas públicas son las de `README.md`/`GUIA_4.3.md`.

Este documento describe el flujo operativo implementado en Fases 8 y 9.
Arrancar la API, refrescar cuotas, consultar el dashboard o ejecutar
schedulers **no inicia un experimento**. El único camino de activación
operativa es el comando administrativo explícito después de un preflight
`READY` con proveedores verificados en vivo (`verification_mode=live`).

## Estados

| Estado | Significado | Recomendaciones monetarias |
|---|---|---|
| `not_started` | Aún no existe `trial_run`; no hay ventana ni evidencia prospectiva. | Pausadas: `PAPER_SIGNAL`, stake 0. |
| `open` | Experimento congelado, fingerprint compatible y dentro de la ventana. | Habilitadas según política existente. |
| `closed` | Cierre formal o ventana terminada. | Pausadas. |
| `changed` | Fingerprint actual distinto del congelado. | Pausadas sin cerrar ni reescribir el experimento. |
| `blocked` | Preflight fallido, condición necesaria ausente o estado inválido. | Pausadas; no cuenta como evidencia prospectiva. |

Una fila legacy cerrada con `close_kind='legacy_unidentified'` y archivo
inmutable (`legacy_trial_archive`) conserva `status='closed'` pero el dashboard
la presenta como “Preflight bloqueado; trial no iniciado · legacy archivado”;
no es un experimento moderno, no se evalúa como evidencia prospectiva y no
puede reabrirse sin un rebaseline explícito.

`GET /api/trial`, `GET /api/trial/report` y Observabilidad muestran estos
estados; `not_started` se
presenta como “Aún no iniciado” y no como experimento cerrado, API offline ni
cero resultados evaluables.

## Preflight de solo lectura

```bash
.venv/bin/python \
  tools/trial_preflight.py --db data/nba_quant_v3.sqlite --format markdown
```

- No importa `api.server`, no crea/migra la DB y abre SQLite con `mode=ro` +
  `PRAGMA query_only=ON`.
- Devuelve JSON o Markdown con `verdict` (`READY`/`BLOCKED`), `generated_at`
  UTC, `fingerprint`, `model_version`, `policy`, `db_path`, estado del trial,
  ventana propuesta (`started_at_utc`, `ends_at_utc`, 14 días), checks y
  razones de bloqueo/no verificadas. No incluye tokens ni payloads privados.
- Los checks se separan en `local_infrastructure` (DB/esquema compatible sin
  migrar, estado del trial/archivo legacy, compatibilidad explícita del
  baseline/rebaseline seleccionado —`local.baseline_compatibility`—,
  identidad/política/ventana, reloj/zonas horarias, contrato de linaje,
  umbrales 14/250/14/98 y solo lectura) y `real_providers` (frescura de fuentes
  con estados
  `missing`/`stale`/`error`/`not_submitted`, disponibilidad oficial por evento
  bajo `availability_both_teams_submitted_v1`, embudo M0 de props prepartido de
  dos lados con línea/cuota/proveedor/timestamp anterior a emisión y cobertura,
  y comprobación read-only NBA/ESPN para R8).
- **Disponibilidad R7**: el reporte oficial debe estar fresco (≤ 180 min). Un
  evento solo es elegible si **ambos** equipos tienen celda explícita
  `submitted`; un equipo `not_submitted` o ausente es desconocido (nunca sano)
  y su partido/pick queda excluido con motivo explícito, mientras los partidos
  no afectados se evalúan por separado. La cobertura por eventos/oportunidades
  se informa aparte y no se confunde con el umbral 98 % de resultados
  confirmados. Un reporte posterior a `issued_at` no vuelve elegible una
  predicción.
- **M0 prepartido**: solo props prepartido de eventos con disponibilidad
  elegible, dos lados con cuotas válidas, línea, bookmaker y timestamp de
  captura anterior a emisión e inicio cuentan como evidencia M0; los props live
  se excluyen explícitamente (`live_excluded`). Si todos los props son live el
  motivo es `no_pregame_props` (no “sin props”). El embudo reporta recibidos,
  normalizados, eventos, elegibles, descartes por motivo y cobertura.
- **R8**: la sonda por defecto es de solo lectura (no escribe snapshots) y usa
  la API oficial de estadísticas `stats.nba.com` V3
  (`BoxScoreSummaryV3`+`BoxScoreTraditionalV3` vía `nba_api`, con
  `gameStatus=3`, `period>=4`, identidad y boxscore) como fuente `NBA`, más
  `ESPN` como fuente independiente; exige acuerdo de identidad, marcador y
  boxscore. El payload crudo de resultados se conserva append-only en
  `result_raw_evidence` cuando el flujo de liquidación lo captura. En pruebas
  se inyecta una sonda de fixture marcada `verification_mode=fixture`; un
  fixture o una sola fuente nunca se presenta como proveedor real disponible.
- El reporte expone además `decisive_provider_check`
  (`id=providers.r8_nba_espn_comparable_final`, `status`,
  `verification_mode`, `live_verified`, `generated_at`, `read_only`, `reason`) y
  en `summary.real_providers` los campos `decisive_check_id`,
  `decisive_check_status`, `decisive_verification_mode` y `live_verified`. La
  activación operativa solo acepta `live_verified=true`.

Ejemplo abreviado del contrato JSON (sin secretos, valores ilustrativos):

```json
{
  "report_version": "1.0",
  "tool": "tools/trial_preflight.py",
  "generated_at": "2026-12-17T01:32:53+00:00",
  "verdict": "BLOCKED",
  "read_only": true,
  "db_path": ".../data/nba_quant_v3.sqlite",
  "db_selected_explicitly": true,
  "database_exists": false,
  "database_unchanged": true,
  "database_sha256": null,
  "fingerprint": "51e0bc1e47a3139e8cb131e62d243dd48bfe226378a7b0d513b260d278d2ea3d",
  "model_version": "4.3.0",
  "policy": "trial-2026-12-v1",
  "trial": {"state": "not_started", "db_status": null, "experiment_id": null,
            "can_activate_new_experiment": false, "reasons": []},
  "decisive_provider_check": {
    "id": "providers.r8_nba_espn_comparable_final", "status": "unverified",
    "verification_mode": "unverified", "live_verified": false, "read_only": true
  },
  "proposed_window": {
    "days": 14,
    "started_at_utc": "2026-12-17T01:32:53+00:00",
    "ends_at_utc": "2026-12-31T01:32:53+00:00",
    "fingerprint": "51e0bc1e47a3139e8cb131e62d243dd48bfe226378a7b0d513b260d278d2ea3d",
    "policy": "trial-2026-12-v1"
  },
  "protocol": {"emission_days": 14, "min_confirmed_results": 250,
               "min_match_days": 14, "min_coverage_pct": 98.0},
  "checks": [
    {"id": "local.database_exists", "category": "local_infrastructure",
     "required": true, "status": "blocked", "reason": "database_missing"},
    {"id": "providers.r8_nba_espn_comparable_final", "category": "real_providers",
     "required": true, "status": "unverified", "reason": "skipped_local_prerequisites_blocked"}
  ],
  "summary": {
    "local_infrastructure": {"ready": false},
    "real_providers": {"ready": false, "verification_mode": "unverified"},
    "local_ready": false,
    "providers_ready": false,
    "blocking_reasons": ["local.database_exists:blocked:database_missing"],
    "unverified_reasons": ["providers.r8_nba_espn_comparable_final:skipped_local_prerequisites_blocked"]
  },
  "blocking_reasons": ["local.database_exists:blocked:database_missing"],
  "unverified_reasons": ["providers.r8_nba_espn_comparable_final:skipped_local_prerequisites_blocked"],
  "secrets_included": false
}
```

## Activación explícita

Comando que se usaría **después** de obtener un preflight `READY` sobre la DB
operativa real (no ejecutado en esta fase):

```bash
.venv/bin/python \
  tools/start_prospective_trial.py \
  --activate \
  --preflight reports/preflight-ready.json \
  --reason "inicio congelado tras preflight READY"
```

- Sin `--activate` el comando falla con código 2 y no escribe nada.
- Antes de escribir valida el reporte original `READY`, su vigencia (900 s por
  defecto), DB seleccionada, fingerprint/versión/política, checks obligatorios
  y el bloque `decisive_provider_check`; después repite el preflight con el
  estado/tiempo actuales para obtener un segundo reporte fresco.
- **Trazabilidad doble (Fase 9)**: la activación operativa exige que la
  comprobación decisiva R8 (`providers.r8_nba_espn_comparable_final`) esté
  `passed` y con `verification_mode=live` tanto en el reporte original del
  operador como en la revalidación fresca. Un reporte `READY` generado con
  fixtures (`verification_mode=fixture`) no autoriza un trial real.
- En una única transacción SQLite persiste dos snapshots inmutables y
  distinguibles: `preflight_report_original` (reporte original del operador) y
  `preflight_report` (revalidación fresca que autoriza), además de
  `experiment_seed`. Registra en `trial_run`/`trial_history` ambos SHA-256,
  timestamps, `verification_mode` y snapshot id
  (`preflight_original_*`, `preflight_revalidated_*`), junto con
  `preflight_authorizing_report = "fresh_revalidation"`. Los campos
  `preflight_report_sha256`/`preflight_snapshot_id` apuntan al reporte que
  autoriza la revalidación fresca. Cualquier fallo revierte todo.
- **Ruta explícita solo para pruebas con fixtures**: la API Python
  `activate_from_preflight(..., fixture_test_mode=True, provider_probe=...)`
  acepta `verification_mode=fixture` únicamente bajo `pytest` y con una DB
  temporal fuera de la instalación operativa; exige una sonda inyectada. El CLI
  no expone ningún flag de fixtures. Un trial abierto en modo fixture no puede
  hacer replay como activación operativa.
- **Compatibilidad obligatoria de baseline (Fase 14)**: la validación
  compartida `storage/baseline.py::validate_baseline_compatibility`
  (`baseline_compatibility_v1`) selecciona el snapshot más reciente
  `baseline_seed`/`rebaseline_seed` y exige fingerprint idéntico al efectivo,
  versión y política compatibles, procedencia válida (`kind`, `reason`,
  `previous_fingerprint` en rebaseline), manifiesto y backup verificables con
  SHA-256 e integridad declarada (`integrity_check`/`foreign_key_check`). En un
  trial cerrado exige `rebaseline_seed` posterior al seed previo y al cierre,
  con motivo auditable, y rechaza reutilizarlo si ya fue consumido por un
  `experiment_seed` posterior. La antigüedad de las fuentes de mercado no
  invalida un baseline compatible: identidad congelada y frescura de fuentes
  son comprobaciones separadas. Un fallo produce `BLOCKED` con motivos
  concretos (`baseline_fingerprint_mismatch`, `baseline_version_mismatch`,
  `baseline_policy_mismatch`, `baseline_manifest_mismatch`,
  `baseline_backup_sha256_mismatch`, `baseline_rebaseline_required`, etc.) y
  también bloquea `local.trial_state`. La misma validación se recalcula dentro
  de la transacción de activación antes de mutar la DB, de modo que un reporte
  `READY` anterior no autoriza activar si cambió el código o la configuración.
- Un experimento cerrado exige el flujo `--rebaseline` existente
  (`tools/freeze_baseline.py --rebaseline --reason ...`) que crea un snapshot
  `rebaseline_seed` posterior al semilla; sin él, la activación se rechaza y no
  reabre ni extiende el trial anterior. Si el cierre previo es legacy sin
  identidad (`close_kind='legacy_unidentified'`), el rebaseline conserva el
  archivo inmutable y las predicciones históricas con `experiment_id=NULL`; la
  activación posterior crea una identidad moderna nueva sin insertar un
  `experiment_id` ficticio en `trial_history` ni atribuir las predicciones
  legacy. El cierre se ejecuta con
  `tools/close_legacy_trial.py --db <db> --reason "..." --confirm`.
- Repetir exactamente la misma solicitud (mismo hash de reporte original y
  motivo) devuelve el experimento abierto existente sin duplicar ni extender
  fechas ni sobrescribir los snapshots.
- La primera predicción emitida después de activar recibe el `experiment_id`
  correcto, `issued_at` dentro de la ventana y linaje completo pre-inferencia;
  las predicciones diagnósticas previas permanecen con `experiment_id=NULL`.
- El cierre formal (`close_experiment`) no impide evaluar resultados
  confirmados posteriormente dentro de la ventana.

## Estado actual en este checkout

- `config.DB_PATH` por defecto es `data/nba_quant_v3.sqlite`, ausente; no hay
  `.env` ni `DB_PATH` de entorno.
- Un preflight real sobre esa ruta queda `BLOCKED` (`database_missing`); los
  checks de proveedores reales quedan bloqueados/no verificados. No se creó la
  DB, no se inició ningún trial real y no se tocó el baseline congelado.
- La suite `tests/test_phase8_preflight_activation.py` valida el flujo completo
  con SQLite temporal y fixtures claramente marcados; las pruebas ordinarias no
  conectan servicios externos.

## Verificación real en staging aislado (Fase 9)

- Ruta: `<ruta-de-staging>`.
  Código actual copiado excluyendo tests, datos, SQLite, cachés, backups y
  `.env`; DB creada con API `sqlite3.backup` desde la DB histórica en
  solo lectura, `integrity_check=ok`, tamaño 1,850,179,584 bytes y 316 snapshots
  antes de migrar.
- `.env` exclusivo de staging (modo 600), `DB_PATH` solo a la copia staging,
  `API_HOST=127.0.0.1`, puerto libre 8030, `AUTO_REFRESH=false`,
  `ENABLE_AUTO_SETTLEMENT=false`, `ENABLE_CLOSING_SCHEDULER=false`, Telegram
  vacío, `API_TOKEN`/`ODDS_API_KEY` copiados sin imprimirlos.
- La DB histórica (`sha256 d9d1b14e…51c86b`) y su `.env`
  (`sha256 868d3985…b2826`) permanecieron sin cambios antes y después de la
  copia, migración y preflight.
- Migración aditiva aplicada dos veces sobre la copia: `integrity_check=ok`,
  `foreign_key_check=[]`, misma firma de esquema/recuentos tras la segunda
  aplicación. La fila legacy de `trial_run` conserva `experiment_id=NULL`,
  `data_snapshot_id=NULL`, fingerprint histórico `a8f6cdaf…` y se clasifica
  `blocked` (`missing_experiment_id`, `missing_experiment_seed_snapshot_id`);
  no se inventó metadata ni se cerró/reabrió.
- Sondas reales limitadas y auditables (sin secretos; JSON en
  `docs/evidence/fase9/staging_provider_probes.json`): calendario NBA API
  1297 juegos, 30 equipos en stats NBA, lesiones ESPN 101 jugadores, reporte
  oficial de disponibilidad con 30 celdas `submitted` y 2 `not_submitted`,
  resultado final ESPN normalizado, cuotas/props locales 11 eventos/1583 props
  (82 de dos lados en la sonda). `cdn.nba.com` respondió HTTP 403 desde este
  entorno, por lo que la fuente NBA de resultados y R8 quedaron no verificados
  (fallo de proveedor, no de credenciales; `ODDS_API_KEY` no se usó para no
  consumir créditos).
- Refresco manual explícito en staging: `ok=True`, snapshots nuevos
  `colombia_raw` crudo (tabla `colombia_raw` + snapshot 1834, SHA-256
  verificado), `nba_schedule`, `player_stats`, `team_metrics`, `player_std`,
  `colombia_input`, `injuries`, `b2b`, `analysis_context`, `picks`; sin
  `experiment_seed`/`preflight_report`, sin activar trial. El snapshot `picks`
  quedó con 0 picks porque los 592 props únicos capturados eran live
  (`live_props_skipped=1184`, motivo 100 % `live`), por lo que no se emitieron
  recomendaciones ni predicciones nuevas; las 29,723 predicciones históricas
  permanecen `experiment_id=NULL` sin linaje retroactivo.
- Preflight real (solo lectura; `docs/evidence/fase9/preflight_staging_real.json`):
  `BLOCKED`, `database_unchanged=true`, hash del reporte
  `634a19ff…6da10e` canónico. Bloqueos: `local.trial_state`
  (`experiment_already_open` sobre fila legacy), `providers.inference_sources_fresh`
  (`availability:not_submitted`), `providers.m0_two_sided_market_evidence`
  (`market_one_sided_only`, cobertura 0 % en el snapshot normalizado) y
  `providers.r8_nba_espn_comparable_final` (`unverified`,
  `verification_mode=live`, `live_verified=false`, `HTTP 403` CDN NBA). **No se
  ejecutó `--activate`**.
- Evidencia visual y auditorías: `docs/evidence/fase9/` (capturas Jornada
  antes/después, staging real y reportes JSON). El fingerprint del checkout sin
  `.env` en Fase 9 era `51e0bc1e…2ea3d`; con el `.env` histórico de staging
  (`GAME_LOGS_LAST_N=15` frente al valor por defecto 25) era `63922577…211d`.

## Verificación real en staging aislado (Fase 10)

- **Cierre/archivo legacy y rebaseline (solo staging)**: se probó primero en
  una copia desechable de la DB staging (mismos resultados) y después se
  ejecutó `tools/close_legacy_trial.py --confirm` y `tools/freeze_baseline.py
  --rebaseline --reason` sobre
  `<ruta-de-staging>`.
  - `trial_run` legacy cerrado con `status='closed'`,
    `close_kind='legacy_unidentified'`, `closed_at=2026-12-17T04:29:38Z`,
    `close_reason` auditable, `legacy_archive_snapshot_id=1845`,
    `experiment_id=NULL`, `data_snapshot_id=NULL`; snapshot y tabla
    `legacy_trial_archive` contienen la fila original verbatim con SHA-256
    `69d03f08…05975f`; `trial_history=0` y `experiment_seed=0`.
  - Rebaseline explícito: snapshot `rebaseline_seed` `1846`, fingerprint
    anterior `a8f6cdaf…c52d86` (legacy), fingerprint nuevo
    `8c506b60a5e2dc5fbe463a3bc60cdaad568cf147581c6378266fe97ade3b27cd`
    (staging con `.env`; checkout sin `.env`:
    `8c4b37c0fb2ffbc92210d0cd5b982240996a1d75e4d1dd29509ebbb39b763446`),
    backup read-only `data/backups/rebaseline-20261217T042949Z.sqlite`
    (`sha256 d77b1e05…8f86c0`), `integrity_check=ok`,
    `foreign_key_check=[]`. Las 29.723 predicciones históricas permanecen con
    `experiment_id=NULL` (6.588 con fingerprint legacy) y sin linaje
    retroactivo; no se activó el trial.
- **Sonda acotada de props prepartido (2026-12-17T04:11Z / 23:11 ET del
  16-dic)**: un único `fetch_all_colombia(include_props=True)` capturó 3
  eventos y 248 props, todos live y one-sided (`under_odds=null`), 0 props
  prepartido; errores de proveedor registrados: Stake HTTP 403 y Betano HTTP
  404. Crudo y resumen en `docs/evidence/fase10/props_probe_raw.json` y
  `props_probe_summary.json`. Mejor ventana de repetición: mañana del día de
  juego ET (aprox. 14:00–17:00 UTC) o cerca del tip-off, cuando Kambi publica
  props prepartido; no se fuerza M0 con props live.
- **Refresh diagnóstico manual** (`2026-12-17T04:30Z`, schedulers y Telegram
  desactivados, sin `--activate`): `ok=True`; 52 eventos, 192 props
  recibidos/normalizados, `live_excluded=192`, `pregame_candidates=0`,
  `valid_two_sided=0`, `m0_calculable=0`; snapshot `picks` con 0 picks y 0
  predicciones nuevas (29.723 sin cambios); snapshots nuevos
  `colombia_raw`×2 (crudo + reconciliado), `colombia_input`, `injuries`,
  `b2b`, `picks` (ids hasta 1854), sin `experiment_seed` ni
  `preflight_report`. Disponibilidad real: política
  `availability_both_teams_submitted_v1`, `status=ok`, 16 eventos en el
  reporte oficial, 14 elegibles, 2 excluidos con motivo explícito
  (`DAL_vs_PHI_2026-12-17`: DAL `not_submitted`;
  `IND_vs_POR_2026-12-17`: IND `not_submitted`), 30 celdas `submitted` y 2
  `not_submitted`, reporte oficial fresco (04:15Z).
- **Preflight real final** (`2026-12-17T04:32:29Z`, solo lectura, sin
  `--activate`; `docs/evidence/fase10/preflight_staging_real.json`):
  **`BLOCKED`**, `database_unchanged=true`, hash de archivo igual antes/después
  (`657fe6fe…974c0`), `local_infrastructure.ready=true`,
  `real_providers.passed=2`, `blocked=1`, `unverified=0`. Único bloqueo:
  `providers.m0_two_sided_market_evidence:blocked:no_pregame_props`.
  - `local.trial_state` `passed`: legacy cerrado/archivado, rebaseline 1846
    presente, `can_activate_new_experiment=true`.
  - `providers.r8_nba_espn_comparable_final` `passed` en vivo:
    `CHI_vs_UTA_2026-12-16`, NBA `stats.nba.com` `game_id 0022600375`,
    ESPN `401910124`, marcador 131–96, 27 jugadores, `agree=true`,
    `raw_payload_sha256 4c1ae205…cef5c6f`; `cdn.nba.com` ya no se usa.
  - `providers.inference_sources_fresh` `passed`: `colombia_raw`,
    `player_stats`, `team_metrics`, `player_std`, `injuries`, `availability` y
    `b2b` en `ok`; cobertura de disponibilidad 14/16 (no es el umbral 98 %).
  - `providers.m0_two_sided_market_evidence` `blocked`:
    `no_pregame_props`, 192 contratos totales, 192 live excluidos, 0
    prepartido, 0 dos lados.
- **Jornada staging real**: capturas `docs/evidence/fase10/staging_jornada_1280.png`
  y `staging_jornada_390.png` y salida DOM `staging_ui_probe.json`: banner
  “Preflight bloqueado; trial no iniciado”, “Partidos próximos 39 ·
  17–21 dic 2026”, “0 props prepartido elegibles” con “Recibidos: 192 · En
  vivo excluidos: 192” y “Dos lados válidos: 0 · M0 calculable: 0”,
  “Combinadas desactivadas” visible, `ENABLE_PARLAYS = false` solo dentro de
  `<details>` colapsado, disponibilidad “14 de 16 partidos con ambos equipos
  reportados · 2 excluidos por equipo sin reporte (R7) · Equipos sin reporte:
  DAL, IND”, sin nombres internos visibles ni overflow global a 1280/390.
- **Integridad de la fuente histórica**: sin cambios; DB
  `d9d1b14e5d77ac6c1dcf2c4de60e3b01924a48cd3e3bb639bd07f2e46951c86b` y `.env`
  `868d3985260f7713e7c97d89f18eddce3d86e6cd67825694442a5384ae7b2826`
  verificados antes y después (`docs/evidence/fase10/historical_source_integrity.json`).

## Verificación real en staging aislado (Fase 14)

- **Guarda previa al rebaseline**: con el código Fase 14 sincronizado en
  staging, el preflight de guarda (`2026-12-17T21:21Z`,
  `docs/evidence/fase14/preflight_prerebaseline_guard_20261217T212155Z.json`)
  quedó **`BLOCKED`** con `baseline_fingerprint_mismatch` en
  `local.baseline_compatibility` y `local.trial_state`, porque el
  `rebaseline_seed` 1846 conserva `8c506b60…3b27cd` y el staging actual exigía
  `4ea88df1…c6a466`; `database_unchanged=true`. Esto demuestra la guarda que
  faltaba en Fase 13.
- **Nuevo rebaseline explícito solo en staging**
  (`rebaseline_result_20261217T212251Z.json`): snapshot `rebaseline_seed` 1874
  (`2026-12-17T21:22:56Z`), fingerprint anterior
  `8c506b60a5e2dc5fbe463a3bc60cdaad568cf147581c6378266fe97ade3b27cd`, actual
  `4ea88df1f522d7153f8c203cb784747cd3233a91ce1973537ece4fbb07c6a466`,
  versión `4.3.0`, política `trial-2026-12-v1`, motivo
  `Fase 14: compatibilidad obligatoria de baseline y replay determinista`.
  Backup read-only `data/backups/rebaseline-20261217T212256Z.sqlite`
  (`sha256 db91ab64…ab636d`, 1.85 GB, `integrity_check=ok`,
  `foreign_key_check=[]`); manifiesto
  `rebaseline-20261217T212256Z.json` (`sha256 ae3f4f69…5eb0fe7`). El snapshot
  1846 y sus artefactos se conservaron. El rebaseline no creó experimento:
  `experiment_seed=0`, `preflight_report_*=0`, `trial_history=0`,
  `trial_run` sigue `closed`/`legacy_unidentified` con `experiment_id=NULL` y
  `activated_at=NULL`.
- **Sonda/refresh diagnósticos y replay**: sonda fresca
  `2026-12-17T21:24Z` (`PREGAME_M0_CANDIDATES_FOUND`: 2.920 filas →
  2.626 ofertas únicas, 294 duplicados equivalentes, 436 pares, identidad
  2.626/2.626 verificada; DB sin cambios); refresh manual diagnóstico vía
  `POST /api/nba/refresh` con token existente (`ok=true`, 70 predicciones
  nuevas `PAPER_SIGNAL` stake 0 `experiment_id=NULL`, identidad 70/70
  verificada, 1.579 observaciones nuevas, linaje completo de 8 roles; snapshot
  `picks` 1890 y manifiesto `analysis_run_manifest` 1891); replay offline del
  manifiesto 1891 y por `picks_snapshot_id=1890`:
  **`reproducible`**, 70/70 picks, 1.579/1.579 candidatos, 0 diferencias,
  `max_abs_numeric_diff=0.0`, DB sin cambios. El replay del snapshot `picks`
  1873 de Fase 13 devolvió **`not_reproducible`** con faltantes exactos
  (`analysis_run_manifest_snapshot`,
  `analysis_time_not_captured_in_analysis_context_snapshot`,
  `trial_state_not_captured_in_analysis_context_snapshot`,
  `manifest_snapshot_missing`); la causa 72–75 se documenta en
  `replay_divergence_evidence_20261217T213311Z.json`.
- **Preflight real final**: `2026-12-17T21:35:56Z`
  (`preflight_final_postrebaseline_20261217T213554Z.json`) **`READY`**,
  `database_unchanged=true` (hash antes/después
  `cb5b162667287fe8dc4c37db3a6795ffce016c5c8ca402662b8c45b207d46e11`),
  fingerprint `4ea88df1…c6a466`, `local.baseline_compatibility=passed` contra
  el snapshot 1874, R8 live `passed` (`LAL_vs_MIN_2026-12-16`, `agree=true`,
  NBA programada 02:30Z vs ESPN real 02:47:38Z), M0 `passed` (436 pares,
  2.628 ofertas, identidad 2.628/2.628), fuentes frescas, `trial.state=closed`,
  `experiment_id=null`, `can_activate_new_experiment=true`. La foto `READY`
  es temporal; cualquier activación futura requiere repetir preflight fresco y
  decisión explícita.
- **Smoke local HTTP/navegador (solo staging, sin activar)**: API en
  `127.0.0.1:8030`, `AUTO_REFRESH=false`, `ENABLE_AUTO_SETTLEMENT=false`,
  `ENABLE_CLOSING_SCHEDULER=false`, Telegram vacío, sin schedulers. HTTP smoke
  final 40/40 (`health`, `/` con UI actual, `/api/trial` legacy cerrado,
  `/api/nba/slate`, `/api/nba/picks`, `/api/analytics/data-quality`,
  diagnósticos protegidos con token y 401 sin token, refresh manual,
  predicciones nuevas `PAPER_SIGNAL`/stake 0/`experiment_id=NULL`, sin
  `Test Player`, sin rutas privadas ni secretos en respuestas públicas).
  Navegador: Jornada (39 partidos reales, 2.628 props, 36 partidos sin props
  con estado explícito), Cuotas (4 casas), Picks (70 tarjetas, 0.00 u, stake
  bloqueado) y Observabilidad (endpoint protegido no consultado sin token,
  legacy archivado, recomendaciones pausadas), sin errores de consola. El
  servidor de prueba se detuvo limpiamente (PID 581, puerto 8030 libre). No se
  ejecutó `--activate`; la histórica permaneció intacta.

## Verificación real en staging aislado (Fase 15)

- **Preflight final read-only posterior al bloque de linaje/observabilidad**
  (`docs/evidence/fase15/preflight_postcambio_final_20261217T234345Z.json`,
  generado `2026-12-17T23:43:56Z`): **`BLOCKED`**, `database_unchanged=true`
  (SHA-256 antes/después `b03293df…a43f072`), fingerprint staging
  `4af5cd969823b738427c76a13f1c7e232d119f559116c532f162213937dbcd18`. Motivos:
  `local.trial_state:blocked:baseline_fingerprint_mismatch`,
  `local.baseline_compatibility:blocked:baseline_fingerprint_mismatch`
  (baseline 1874 conserva `4ea88df1…c6a466`) y
  `providers.inference_sources_fresh:blocked:sources_not_ready:colombia_raw:stale`.
  Checks passed: `database_exists`, `database_schema`,
  `identity_policy_window`, `protocol_preregistration`, `clock_timezones`,
  `lineage_contract`, `providers.m0_two_sided_market_evidence`,
  `providers.r8_nba_espn_comparable_final` (live verificado) y
  `database_read_only_unchanged`; 0 unverified. No se ejecutó rebaseline ni
  activación; el preflight `READY` de Fase 14 (`4ea88df1…`) queda como
  antecedente histórico y ya no es válido para el código actual.
- **Separación visual y de API**: `/api/trial` devuelve
  `experimental_state=not_activated` (“Aún no activado”),
  `legacy_trial.valid=true` con etiqueta “Trial histórico cerrado y archivado;
  sin identidad prospectiva” (archivo snapshot 1845, 13/13 checks) excluido del
  denominador moderno, y `preflight.state=not_run` (“Preflight pendiente de
  verificación”); la UI consolida el aviso `#trial-notice` sin duplicar
  “Preflight bloqueado” y mantiene críticos independientes. La captura después
  muestra el aviso real `SNAPSHOT CADUCADO` por la antigüedad del snapshot de
  cuotas, no oculto.
- **Procedencia y calidad**: backfill aditivo/idempotente en staging con 4 sets
  y 38.036 filas (29.723 legacy + 368 diagnósticas + 7.945 observaciones
  diagnósticas; 0 sin clasificar); `snapshots.status=ok`, 0 fallos reales y sin
  críticos legacy; 368/368 diagnósticas con linaje completo verificable; 220
  manifiestos completos no verificables por `current_fingerprint_mismatch` y
  148 lotes previos sin manifiesto (`analysis_run_manifest_missing`); 7.945
  observaciones con limitación de esquema como warning. Disponibilidad real:
  39 eventos, 78 registros equipo–partido (22 submitted, 8 not_submitted, 48
  no_record), 30 equipos únicos, 3/3 eventos con oportunidades actuales
  elegibles, R7 conservado; 25 conflictos ESPN/oficial preservados (16
  identidad/normalización, 9 momentos distintos, 0 vigentes, 0 fuente
  ausente/obsoleta; 8 en eventos con props actuales), sin elegir el estado más
  favorable. Evidencia completa: `docs/evidence/fase15/verification_report.md`.

## Verificación real en staging aislado (Fase 16)

- **Preflight final read-only posterior al bloque de entrega de UI y linaje de
  observaciones** (`docs/evidence/fase16/preflight_final_20261218T013215Z.json`,
  generado `2026-12-18T01:32:32Z`): **`BLOCKED`**,
  `database_unchanged=true` (SHA-256 antes/después
  `1c96d715d77bc30679a300197c517629e3ceb352738d7d0904dcf9112224a58f`),
  fingerprint staging `cb4123ebc21095ac2ffa591ce39aa3cc7fec0d298922bd7d7fdf15c74b05531b`
  (producto `4.3.0`, política `trial-2026-12-v1`). Motivos:
  `local.trial_state:blocked:baseline_fingerprint_mismatch` y
  `local.baseline_compatibility:blocked:baseline_fingerprint_mismatch`; el
  baseline 1874 conserva `4ea88df1f522d7153f8c203cb784747cd3233a91ce1973537ece4fbb07c6a466`
  y no se rebaselineó. El cambio de fingerprint proviene de los archivos de
  modelo/contrato modificados en Fase 16 (no de pesos ni umbrales; tampoco se
  tocó `active_weights`).
- Checks passed: `database_exists`, `database_schema`,
  `identity_policy_window`, `protocol_preregistration`, `clock_timezones`,
  `lineage_contract`, `providers.inference_sources_fresh` (evidencia fresca del
  refresh diagnóstico `01:10:56Z`), `providers.m0_two_sided_market_evidence`,
  `providers.r8_nba_espn_comparable_final` (live) y
  `database_read_only_unchanged`; 0 unverified, 2 blocked.
- **Estado de la API/trial**: `experimental_state=not_activated` ("Aún no
  activado"), trial legacy cerrado/archivado sin identidad prospectiva,
  `preflight.state=not_run` ("Preflight pendiente de verificación") porque el
  informe read-only no se persistió como snapshot de autorización; la UI no
  infiere READY ni BLOCKED. `experiment_id` sigue `NULL`; las 30.317
  predicciones y 13.828 observaciones tienen `experiment_id=NULL`; los 101 picks
  del refresh diagnóstico fueron `PAPER_SIGNAL` con stake 0 (y el endpoint
  público los marca `stale` tras `PICKS_MAX_AGE_MIN=30` min sin refresh). No se
  ejecutó `--activate`, no se apostó y no se afirmó rentabilidad.
- **Linaje de observaciones y replay**: backfill aditivo real en staging enlazó
  6.476 observaciones (4 manifiestos `1883/1891/1900/1909`) y dejó 3.127 como
  `reconstruction_limited` (fingerprints `8c506b60…` y `f4f4ecb7…`), con 0
  actualizaciones en predicciones/observaciones/snapshots. El refresh
  diagnóstico post-contrato `01:09:39Z→01:10:56Z` generó el manifiesto 1930 /
  picks 1929 (101 predicciones, 2.106 observaciones, todas enlazadas con
  `observation_lineage_v1`) y su replay offline read-only fue `reproducible`:
  0 diferencias en candidatos, picks, rechazos, embudo, resumen, props_funnel,
  predicciones DB y observaciones; 2.106/2.106 observaciones coincidentes,
  `lineage_ok=true`, `lineage_linked=2106`, `max_abs_numeric_diff=0.0`.
- **UI/caché**: build servido `4.3.0+ui.f0832916284a590d`; `/` sin caché y con
  todas las URLs de estáticos versionadas a `?v=f0832916284a590d`; estáticos
  versionados `immutable`, URLs sin versión o con `?v=` viejo `no-cache`.
  Evidencia detallada y capturas 1280/390 públicas y protegidas con token en
  `docs/evidence/fase16/verification_report.md` (sin token en URL, logs ni
  capturas; escaneo de 45 archivos de texto con 0 coincidencias).
