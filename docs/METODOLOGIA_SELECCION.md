# Selección estadística automatizada por mercado (Fase 19)

Esta guía documenta el laboratorio de comparación por mercado, la política de
selección congelada y los límites del procedimiento. No cambia el modelo
servido, los pesos, `active_weights`, el trial ni las apuestas. El laboratorio
evalúa y propone; la promoción operativa es un paso separado, explícito y
versionado.

> **Actualización cierre B — política `market_selection_policy_v3`
> (exploratoria, holdout cerrado en este bloque).** Las secciones 1–5 describen
> el diseño v1/v2 heredado; la sección 8 fija el comportamiento vigente v3,
> congelado antes de cualquier consulta de holdout:
> `policy_definition_sha256=4daec12b58715924ac871e3f3aa9eee7eb8450db4be8e5c160cea88b944b2c6e`.
> v3 no produce “candidato confirmado”, no escribe ledgers v1/v2, no calcula ni
> muestra métricas de desempeño del holdout y deja el protocolo de ventana
> confirmatoria **preparado y BLOQUEADO**. El artefacto v3 registra por separado
> identidad del evaluador, runtime predictivo (fingerprint y hash de
> configuración efectiva) y digest del dataset; añade exclusiones explícitas por
> fingerprint distinto, sensibilidad unilateral en contrastes sin M0 y
> procedencia/conflictos al fusionar `candidate_audit` + pick en
> observaciones.

La ficha del modelo servido (minutos, tasa, dispersión, familias, mezcla,
M0, ajustes deportivos, disponibilidad, push y tope `_stat_weight`) está en
[docs/FICHA_MODELO_SERVIDO.md](FICHA_MODELO_SERVIDO.md). La preparación de
resultados y la reevaluación reproducible están en
[docs/REVALUACION_DIAGNOSTICA.md](REVALUACION_DIAGNOSTICA.md).

## 1. Motor servido, backtest, laboratorio antiguo y evaluador actual

| Componente | Qué mide | Líneas/odds | Mezcla de mercado |
|---|---|---|---|
| Motor servido (`models/hybrid_engine.py`, `quant_v4.py`, `distributions.py`) | `predictions.p_model` final condicional a no-push | Reales registradas al emitir; M0 Power no-vig de dos lados | Sí, log-odds con `w_eff ∈ [0.15, 0.25]` |
| Backtest (`models/backtest.py::run_walk_forward_backtest`) | Distribución/proyección estadística walk-forward sobre game logs | Sintéticas `.5` (`floor(0.5×media+0.5×mediana)+0.5`), sin cuotas | No; sólo diagnóstico histórico |
| Laboratorio antiguo (`models/model_lab.py`, `/api/analytics/model-lab`) | Torneo retrospectivo con snapshots simplificados | Sintéticas `.5` | No; `current` y `normal` coinciden en Puntos; endpoint marcado `deprecated_approximation=True` |
| Evaluador (`tools/market_selection.py`, política v3 exploratoria) | Vigente emitido vs alternativas reconstruidas del payload congelado y vs M0 | Reales congeladas al emitir; sintéticas excluidas | Sí en contraste con M0; contrastes sin M0 separados; holdout sin métricas en cierre B |

- **Probabilidad final servida**: `predictions.p_model` (guardada desde
  `model_probability` en `evaluate_player_props`); la UI muestra `est_prob_pct`
  (un decimal), `stats_prob_pct`, `market_prob_pct` y la calibrada histórica
  sólo como diagnóstico. No existe calibración post-hoc aplicada al servidor.
- **Peso efectivo**: `_stat_weight` aplica `min(0.25, MAX_STAT_WEIGHT, w)` y
  `_adverse_selection_weight` lo reduce hasta `MIN_STAT_WEIGHT=0.15`; el rango
  efectivo por mercado es `[0.15, 0.25]`. `MAX_STAT_WEIGHT=0.52` y
  `STABLE_ROLE_STAT_WEIGHT_BONUS=0.0` no tienen efecto práctico;
  `active_model_registry` devuelve `None` y `active_weights` está desconectado.
  Ver detalle y propuesta documental (no aplicada) en la ficha.
- **M0 vs M2**: en una familia hipotética de pesos libres `w∈[0,1]`, M0 es el
  límite `w=0` y pertenece a la familia. En el modelo servido real `w_eff` está
  restringido a `[0.15, 0.25]`, por lo que M0 no es un resultado alcanzable
  para `p_stat≠p_mkt`; no se asume anidamiento al comparar.

## 2. Identidades separadas y versionado de política

- **Fingerprint del modelo servido**: `utils/model_identity.py::model_fingerprint`
  cubre `models/*.py`, `collectors/*.py`, `utils/*.py` y
  `effective_config_values()` de `config.py`. Fase 19 no tocó esos archivos
  (ver diff `9a42bd4..99d39ab`: 13 archivos, ninguno en esas rutas ni
  `config.py`); el fingerprint de staging sigue `a3d944…`.
- **Identidad del evaluador**: `evaluation_code_sha256` es el SHA-256 de
  `tools/market_selection.py`. La política tiene `policy_version`,
  `policy_definition_sha256` y `policy_lineage` propios. Un cambio de
  laboratorio no altera el modelo servido ni oculta cambios del modelo.
- **Política vigente `market_selection_policy_v3`** (hash de definición se
  guarda en cada artefacto: `4daec12b58715924ac871e3f3aa9eee7eb8450db4be8e5c160cea88b944b2c6e`).
  Sustituye a `market_selection_policy_v2` (`8dbde803…`), que a su vez sustituyó
  a `market_selection_policy_v1` (`c39e706f…`, ambos hashes preservados en el
  código). v3 lee v1/v2 solo en modo lectura para heredar consumos y usa
  `holdout_ledger_v3.json` / `promotion_proposals_v3.json` separados; **no
  sobrescribe** `holdout_ledger.json` ni `holdout_ledger_v2.json` y en este
  bloque no escribe ledger/registro. Los resultados v3 no se presentan como v2/v1.

## 3. Poblaciones, cobertura y separación v1 → v2

### Unidades

- **Oportunidad canónica**: primera emisión no invalidada por `outcome_key`
  estable (partido, jugador, mercado y línea) en población de decisión
  (`diagnostic`/`prospective` con procedencia verificada y fingerprint vigente).
  Los refrescos repetidos se excluyen y reportan como filas duplicadas; no
  inflan la muestra.
- **Filas crudas vs canónicas**: `raw_rows_matching_served_fingerprint`,
  `invalidated_rows` y `duplicate_canonical_excluded_rows` se informan en filas
  crudas para auditoría. Todas las cifras de la tabla de cobertura están en
  oportunidades canónicas.
- **Poblaciones**: `legacy_imported` (29.723 filas en la copia Fase 19,
  versiones 4.1–4.2, sin linaje durable y resultados ESPN de una sola fuente)
  se reporta y excluye de decisiones; `diagnostic`/`prospective` del
  fingerprint vigente son las únicas poblaciones de decisión; `unclassified`
  se excluye.

### Tabla de cobertura obligatoria (antes de métricas)

Por mercado se reportan en las mismas oportunidades canónicas:
oportunidades totales; con M0 Power no-vig de dos lados válido; sin M0 válido;
resolución R8 confirmada WON/LOST; pendientes; otras resueltas R8
(VOID/EXCLUDED); resultados no verificados R8; excluidas pre-resultado; causas
excluyentes de pendiente (`error`, `discrepancia`, `ausencia_evidencia`,
`otra_causa`); estado del evento al corte (`prepartido_al_corte`,
`iniciado_o_posterior_sin_resultado_al_corte`, `estado_desconocido`); partidos
y jornadas distintos. El cruce resolución × M0 se guarda en
`coverage_by_market[market].expanded_coverage` y los totales reconcilian:
`canónicas = con_M0 + sin_M0 = suma de categorías de resolución` y
`pendientes = suma de causas = suma de estados de evento`. Los partidos y
jornadas se cuentan distintos dentro de cada mercado y no se suman entre
mercados.

`excluded_pre_resultado` agrupa fallos de timing prepartido, payload congelado,
incumbente, lado/línea, linaje o jornada antes de evaluar el resultado. La causa
de una pendiente es excluyente; `ausencia_evidencia` incluye “sin resultado
registrado ni evidencia R8” y “proveedor faltante”, `discrepancia` incluye
`result_games.state=review` o contradicciones, `error` fallos de consulta y
`otra_causa` el resto documentado en `pending_details_top`.

### Defecto de acoplamiento en v1 y corrección acotada en v2

- **v1** evaluaba M0 antes de verificar linaje/resultado y hacía `continue` si
  faltaba M0. En la copia Fase 19 eso excluyó 359 de 404 oportunidades
  canónicas (127 Puntos, 43 Rebotes, 20 Asistencias, 10 Triples, 47 PRA, 51
  P+R, 50 P+A, 11 R+A) de **todas** las comparaciones, incluidas las que no
  necesitan M0 (calibración Platt de `p_model`, vigente contra componente
  estadístico y distribuciones crudas contra componente estadístico), y también
  evitó verificar su linaje/resultado en el embudo. El artefacto v1 se conserva
  sin reescribir.
- **Qué requiere realmente M0**: (a) la referencia M0 y toda comparación contra
  M0; (b) los challengers de distribución que aspiran a producción, porque se
  definen como la misma mezcla log-odds con M0 usando el `stat_weight`
  congelado y no son construibles sin M0. **No** requieren M0: Platt sobre
  `p_model`, la comparación vigente/componente estadístico y las distribuciones
  crudas en espacio estadístico (sin mezcla).
- **v2** separa dos contrastes, cada uno con la misma población para todos sus
  participantes y pérdidas de cobertura declaradas:
  1. **Sin requisito M0** (`non_m0_contrasts`): oportunidades canónicas del
     fingerprint vigente que pasan prepartido, payload íntegro, incumbente,
     lado/línea, linaje y verificación de resultado (sin exigir M0). Sobre
     validación con resultado R8: `platt - served`, `current_stat - served` y
     `raw_distribution - current_stat` (Poisson/NB/Normal/Gamma-Poisson crudos,
     sin mezcla de mercado, excluyendo alias de la familia vigente). Platt
     exige entradas válidas, `>=20` filas de ajuste con ambas clases y ajuste
     estrictamente anterior a cada día de validación. Este bloque es de
     desarrollo/validación y **no consulta holdout**; no sustituye la
     confirmación de un challenger final.
  2. **Con M0** (base de decisión): intersección con M0 válido de dos lados.
     Incluye `served`, `m0`, `current_stat`, challengers de distribución
     mezclados con M0 y `platt`; la selección de un único challenger y la
     consulta única al holdout siguen esta base. La regla de promoción no se
     relaja en v2: un candidato final mezclado (y el contraste M0) sigue
     exigiendo la intersección con M0 válido. Si en el futuro se desea que
     Platt pueda promoverse usando sólo población sin M0, requiere una política
     y flujo de decisión versionados aparte (no se consultó ningún holdout
     adicional para elegir entre versiones).
- En la copia Fase 19, v2 conserva la cobertura 404 canónicas / 45 con M0 / 359
  sin M0 / 0 R8 confirmados / 1 jornada; la población elegible sin M0 es 404 y
  todas las pendientes son `ausencia_evidencia` en estado `prepartido_al_corte`.
  La decisión sigue siendo `evidencia_insuficiente` en los 8 mercados.

## 4. Candidatos, métricas y espacio de probabilidad

- **Referencias**: `served` = `predictions.p_model` emitido; `m0` = mercado
  Power no-vig de dos lados registrado al emitir; `current_stat` = componente
  estadístico registrado (`stats_prob_pct/100`).
- **Challengers de distribución**: `poisson_over_under(mean=projection)`,
  `negative_binomial_over_under(mean=projection,var=max(proj,std²))`,
  `truncated_normal_over_under(mean=projection,std)`,
  `gamma_poisson_over_under(mean=projection,var=max(proj,std²),n_obs=clamp(std_n/gp_l10,3,35))`.
  Parámetros de `projection`, `std`, `std_n`/`gp_l10`, `line`, `side` salen del
  payload congelado. En el contraste con M0 el challenger se mezcla con M0 y
  `payload.stat_weight` con `blend_log_odds` (si `stat_weight` falta/inválido
  queda fuera de la mezcla final y se reporta cobertura). Se excluyen como
  alias los candidatos de la misma familia que la distribución vigente
  observada y los numéricamente idénticos en validación (tolerancia `1e-12`).
- **Calibración candidata**: sólo Platt L2
  `p_cal = sigmoid(a + b·logit(p_model))`, `PLATT_L2=0.05`, `a∈[-2,2]`,
  `b∈[0.2,2]`, `CALIBRATION_MIN_FIT_ROWS=20`, ambas clases; en validación se
  ajusta walk-forward con train + días de validación estrictamente anteriores;
  antes de holdout se reajusta sólo con train+val. Si no está disponible se
  reporta el motivo; no se ajusta con holdout. El mínimo de filas es un
  guardarraíl de estabilidad, no una garantía de calidad.
- **Métricas**: Brier (`mean((p-y)²)`), Log Loss (clip `1e-6`), ECE con 10 bins
  de igual ancho (`0.00–0.10 … 0.90–1.00`, último inclusivo),
  `ECE = Σ(n_b/n)·|prob_media_bin - tasa_observada_bin|`, tabla de calibración
  y sharpness (desviación media de 0.5 y std de probabilidad); métricas de
  proyección MAE/RMSE/sesgo y cobertura aproximada `proyección ±1.645·std`
  (intervalo normal etiquetado como aproximación, no intervalo oficial);
  comparación separada de componentes; ROI plano sólo descriptivo del vigente
  con cuotas reales y nunca usado para seleccionar. No se usa ROI ni hit rate
  en la regla de decisión.
- **Espacio de probabilidad**: `conditional_on_no_push`; `WON=1`, `LOST=0`;
  `VOID`/push y `EXCLUDED` fuera de Brier/LogLoss; se reporta tasa de push.
  `p_uncond = p_cond×(1-p_push)` se etiqueta como referencia; no se mezclan
  definiciones.
- **Líneas sintéticas**: excluidas de toda decisión y de los contrastes v2; se
  usan sólo en diagnóstico histórico (backtest/model_lab antiguo) y no
  demuestran superioridad frente al mercado ni rentabilidad.

## 5. Política `market_selection_policy_v2` realmente implementada

1. **Métrica primaria**: diferencia pareada de Brier `candidato − referencia`
   (negativo favorece al candidato) en probabilidad condicional a no-push,
   sobre filas WON/LOST R8 verificadas y emparejadas. En validación se exige
   IC bootstrap 95% superior `< 0`. En holdout se exige IC bootstrap al
   **99.375%** (`1 - 0.05/8`, Bonferroni entre 8 mercados) completamente por
   debajo de 0.
2. **Métricas de seguridad**: Log Loss pareado con media `<= 0` e IC 95%
   superior `<= +0.01`; ECE del candidato `<=` ECE de la referencia `+ 0.01`
   en la misma población emparejada; cobertura e intersección reportadas.
   Sin ROI ni hit rate en la regla.
3. **Población de cada comparación**: contraste sin M0 sobre oportunidades
   elegibles con resultado (sin exigir M0) y contraste con M0 sobre la
   intersección con M0 válido; cada contraste empareja a sus participantes en
   exactamente las mismas filas y declara `paired_n`, `coverage_pct` y pérdida.
   La decisión de promoción usa la base con M0 válido (regla conservadora).
4. **Bloques temporales**: días de partido únicos ordenados; split 60/20/20
   (`n<3` no forma bloques): `n_train = min(n-2, max(1, int(n×0.60)))`,
   `n_val = min(n-n_train-1, max(1, int(n×0.20)))`, resto holdout. Las filas
   pendientes también definen los días/bloques; las métricas usan sólo filas
   R8 resueltas. Tres bloques son necesarios pero **no suficientes**.
5. **Dependencia y remuestreo**: bootstrap de diferencias pareadas
   remuestreando partidos completos (`match_key`) con reemplazo; `DEFAULT_SEED=430`,
   `DEFAULT_BOOTSTRAP_SAMPLES=1000` (mínimo efectivo 50; el número y semilla
   usados se registran en el artefacto); percentiles lineales. Se agrupa por
   partido porque las props del mismo partido comparten ritmo, lesiones,
   rotación, resultado y cuotas; el bootstrap no remuestrea jornadas completas,
   por lo que la correlación serial entre jornadas (back-to-back, forma,
   misma temporada) puede hacer los IC algo estrechos: los bloques cronológicos
   y la validación walk-forward de Platt mitigan fuga temporal, no eliminan esa
   dependencia residual; se reportan partidos, jornadas y jugadores distintos.
6. **Selección y multiplicidad**: se evalúan los challengers disponibles en
   validación; se elige **un solo** challenger por mercado (el de menor Brier
   medio pareado entre los elegibles, desempate por Log Loss medio y luego id)
   que cumpla Brier IC95% `< 0` y seguridad LogLoss/ECE. Sólo ese candidato
   pasa a holdout. Entre los 8 mercados se aplica Bonferroni
   `alpha_familia=0.05`, `alpha_mercado=0.00625`, IC de Brier al 99.375%. La
   selección entre candidatos dentro de un mercado usa IC95% sin ajuste de
   multiplicidad entre candidatos (parte de la política preregistrada); esto se
   documenta como limitación de potencia/control, no como garantía.
7. **Suficiencia y mercados sin datos**: no hay mínimo universal de filas como
   garantía. Se exige población canónica con payload/linaje; para decisión con
   M0: intersección con M0 de dos lados, tres bloques, resultados R8 en train,
   validación con `>=2` clusters de partido, y holdout sólo se consulta con
   resultados R8 y `>=2` clusters emparejados; Platt además `>=20` filas y
   ambas clases en ajuste previo. Si falta población, resultados, clusters o
   IC, la salida es `evidencia_insuficiente` y se conserva el vigente; si todas
   las filas fallan linaje/integridad, `comparacion_invalida_calidad_linaje`.
   Un mercado sin datos no se imputa ni se promociona; se reporta su cobertura.
8. **Regla de decisión**: `conservar_modelo_vigente` si no hay challenger
   elegible o si holdout no confirma Brier ajustado/seguridad;
   `candidato_superior_validacion_pendiente_confirmacion` si hay elegido pero
   holdout aún no tiene resultados suficientes o Platt no se pudo reajustar;
   `candidato_confirmado_evaluacion_reservada_elegible_promocion` sólo si
   holdout cumple Brier IC ajustado `<0` y seguridad LogLoss/ECE; en holdout
   `VOID`/pendientes no se imputan. Ante contradicción o degradación se conserva
   el vigente.
9. **Registro de holdout**: ledger local v2 separado
   (`holdout_ledger_v2.json`), esquema `market_selection_holdout_ledger_v2`.
   La ventana se identifica por hash de política, mercado, fingerprint
   vigente, días train/val/holdout y challenger; el `rows_digest` incluye
   ids/resultados/línea/lado/p_model/proyección/std/odds/p_market. Repetir la
   misma ventana con los mismos datos reutiliza el resultado archivado
   (`reused_archived_result=True`) sin reconsultar; la misma ventana con filas
   distintas se rechaza como holdout contaminado (`holdout_ventana_ya_consultada_con_datos_distintos`)
   y no se confirma. El ledger v1 existente se conserva intacto y no se
   reutiliza como ventana v2; se reporta su presencia/conteo.
10. **Promoción separada**: un confirmado sólo crea una propuesta local
    (`promotion_proposals_v2.json`) con `run_id`, política, fingerprint y
    dataset digest; `automatic_promotion=false`, `changes_served_model=false`,
    `changes_active_weights=false`, `changes_trial=false`. No modifica pesos,
    modelo servido, `active_weights`, trial, apuestas ni baseline.

### Diseño, datos de desarrollo y congelamiento

La política v1 se escribió antes de cualquier consulta al holdout; en la
evaluación real de Fase 19 no había resultados R8 confirmados (0 de 45
oportunidades con M0) y el holdout nunca se consultó. El diseño conoce la
cobertura de staging y los requisitos del harness (múltiples mercados, necesidad
de decisión por mercado, riesgo de multiplicidad y dependencia por partido),
pero **no se usaron métricas de desempeño de resultados para elegir umbrales ni
candidatos**. La política v2 se creó en el cierre documental posterior, tras
auditar el acoplamiento de M0 de v1; en ese momento seguían existiendo 0
resultados R8 y 0 consultas de holdout, por lo que no hay datos de confirmación
usados para diseñar v2. v2 queda registrada antes de que existan resultados
futuros; cualquier cambio posterior de política exigirá nueva versión/hash y no
podrá presentar resultados previos como confirmación independiente.

**¿Responde la política a decisiones por mercado?** Sí: cada mercado tiene su
propia población emparejada, splits, candidatos, calibración, IC, holdout,
decisión y propuesta; no se impone un ganador global ni una métrica agregada
entre mercados. El único control entre mercados es Bonferroni sobre los 8
contrastes de holdout, que es conservador (si algunos mercados no llegan a
holdout, el nivel efectivo es aún más estricto, sacrificando potencia pero no
validez). Cada mercado sin datos conserva su modelo vigente.

## 6. Artefactos, comando e interfaz

```bash
# Evaluación read-only sobre una copia consistente (recomendado):
python tools/market_selection.py \
  --db data/market_evaluations/copies/consistent_copy.sqlite \
  --output-dir data/market_evaluations \
  --copy-metadata data/market_evaluations/copies/consistent_copy.metadata.json \
  --bootstrap-samples 1000 --seed 430
# Emisiones de otro fingerprint: usar el runtime-root verificado que las produjo
# (al arrancar el proceso; debe tener config.py/models/utils completos):
python tools/market_selection.py --runtime-root /ruta/al/runtime \
  --db /ruta/a/copia.sqlite --output-dir /ruta/a/salida
```

`--no-write` inspecciona sin escribir artefactos, ledger ni registro. `--json`
añade el resumen JSON. Cada corrida con `persist=True` escribe
`runs/<run_id>.json` y `latest.json` (locales, ignorados por Git) con `run_id`,
fecha UTC, esquema v3, versión/hash de política, etiqueta `exploratorio`,
identidades separadas (evaluador, runtime predictivo con fingerprint + SHA de
configuración efectiva, dataset digest), copia consistente
(tipo/fecha/hash/integridad), exclusiones por fingerprint distinto, poblaciones,
cobertura por mercado con cruce resolución×M0, partición cronológica compartida,
candidatos y parámetros, contrastes sin M0 con y sin unilaterales,
métricas/incertidumbre **solo de desarrollo**, decisión y motivos, protocolo
confirmatorio bloqueado y recuperación de consumos v1/v2/v3. En este bloque no
se crean ledgers ni registros de propuestas; los ledgers v1/v2 existentes no se
tocan.

La interfaz **Laboratorio de modelos** lee el último artefacto v3 vía
`GET /api/analytics/market-selection` y permite ejecutar la evaluación local con
token (`POST /api/analytics/market-selection/run`): el trabajo crea primero una
copia consistente con la API de backup de SQLite (con `copy_metadata`) y evalúa
esa copia, nunca la DB operativa viva. Sólo escribe copia/artefactos locales; no
modifica la base. Muestra primero la cobertura por mercado, luego el resumen por
mercado y deja métricas/metodología en detalles desplegables.

## 7. Límites y contrato del próximo informe

- La evaluación real de Fase 19 sobre la copia consistente de staging
  (`estado 2026-12-18`) tiene 1.515 filas candidatas, 404 oportunidades
  canónicas, 45 con M0 válido, 359 sin M0, 0 resultados R8 confirmados, 45
  pendientes con M0 (404 pendientes en total), 1 jornada y ninguna consulta de
  holdout. Los 8 mercados quedan `evidencia_insuficiente`; no se afirma
  superioridad ni rentabilidad.
- Las métricas de validación (incluidos los contrastes sin M0) no son
  confirmación; la confirmación requiere resultados R8 verificados en holdout y
  el procedimiento de una sola consulta. La dependencia entre jornadas y la
  multiplicidad entre candidatos dentro de mercado son limitaciones
  declaradas.
- El informe de la próxima reevaluación debe mostrar, **antes de cualquier
  métrica**, la identidad de la copia consistente, el corte temporal y la
  población, la tabla de cobertura del punto 8 (con/sin M0, resolución, causas,
  partidos y jornadas), resultados nuevos/ya existentes/no resueltos, motivos
  de exclusión, partidos/jornadas y estado del holdout; después, métricas
  permitidas por la política, incertidumbre, decisión por mercado,
  limitaciones y cambios respecto de la evaluación anterior. Si no hay
  condiciones para evaluar, debe decirlo sin fabricar métricas ni ganadores.
  El contrato se implementa en `tools/run_diagnostic_reevaluation.py`
  (`docs/REVALUACION_DIAGNOSTICA.md`).

## 8. Cierre B — política v3 exploratoria, holdout cerrado y protocolo bloqueado

1. **Alcance exploratorio.** Toda comparación se etiqueta `exploratorio`
   (`comparison_label`/`evidence_scope`) y usa solo desarrollo: ajustes con
   train y métricas en validación. El desempeño del holdout está cerrado en este
   bloque: no se calculan ni muestran Brier, LogLoss, ECE, calibración,
   `projection_metrics`, pérdidas pareadas ni gráficos del holdout
   (`holdout_state.consulted=false`, `metrics` sin clave `holdout`,
   `projection_metrics.holdout` = `{"status":"withheld","metrics_computed":false}`).
   El guard central `_holdout_performance_guard()` es falso.
2. **Sin confirmación ni propuestas.** `CONFIRMATORY_EVALUATION_ENABLED` y
   `CONFIRMATORY_SUFFICIENCY_SIMULATION_AVAILABLE` son falsos: el estado máximo
   es `candidato_superior_validacion_exploratorio` (sin promoción,
   `promotion_eligible=false`, `incumbent_retained=true`), o
   `conservar_modelo_vigente`/`evidencia_insuficiente`/comparación inválida.
   No se escribe ledger v3, no se crea propuesta y `promotion_ready_markets=[]`.
   Antes de habilitar confirmación debe aprobarse una simulación de suficiencia
   que evalúe: estructura real de clusters por partido y dependencia entre props
   del mismo partido; cobertura empírica de intervalos bootstrap e IC de Brier;
   error tipo I por tamaño de efecto bajo la regla preregistrada (incluyendo
   multiplicidad); y sensibilidad por jornada. Con 2–10 partidos el bootstrap por
   partido tiene muy pocas composiciones posibles y no constituye inferencia
   confirmatoria. Punto de integración preparado:
   `CONFIRMATORY_SUFFICIENCY_SIMULATION_AVAILABLE`.
3. **Partición compartida.** Una sola asignación cronológica 60/20/20 de
   jornadas se calcula sobre la unión de días canónicos y se aplica igual a
   todos los mercados y a las poblaciones con y sin M0; `non_m0_contrasts` ya no
   recalcula splits con sus propios días.
4. **Contrato de ventana confirmatoria (preparado y BLOQUEADO).** Una ventana
   futura debe tener fechas de inicio/fin inmutables, una sola consulta, sin
   crecimiento al llegar datos nuevos, y clave de consumo independiente de
   candidato, predictor y política (hash de fechas+alcance). El protocolo se
   entrega `status=blocked`, `operational=false`, `started=false`,
   `window_frozen=false` con motivos explícitos: simulación de suficiencia no
   disponible, rebaseline explícito no realizado, activación explícita del trial
   no realizada y evaluación confirmatoria deshabilitada en cierre B.
5. **Consumos heredados v1/v2.** Se leen `holdout_ledger.json`,
   `holdout_ledger_v2.json`, `holdout_ledger_v3.json` y artefactos
   `latest.json`/`runs/*.json` en solo lectura. Si la clave hash y un artefacto
   permiten reconstruir fechas/alcance, el consumo se marca reconstruido; si no
   es posible (clave hash sin manifiesto/fechas o artefacto consultado sin
   fechas), queda **indeterminado** y bloquea la reutilización confirmatoria de
   la población potencialmente afectada. Nunca se interpreta un historial
   incompleto como cero consultas. Un consumo reconstruido con fechas solapadas
   impide que la ventana sea confirmatoria; cambiar de política/candidato/
   predictor o añadir días no limpia el consumo. Los archivos v1/v2 no se
   modifican.
6. **Control de alfa entre ventanas disjuntas.** Plan preregistrado:
   Bonferroni entre 8 mercados y como máximo
   `MAX_CONFIRMATORY_WINDOWS=2` ventanas disjuntas planificadas
   (`alpha_por_mercado_y_ventana = 0.05/(8×2) = 0.003125`, IC bootstrap de dos
   colas al 99.6875%). Cada ventana consume su cupo; consumos heredados o
   ventanas previas cuentan contra el presupuesto; no se reasigna alfa ni se
   permite optional stopping.
7. **Identidad completa del resultado archivado.** `archived_result_identity`
   incluye política/hash, evaluador/hash, fingerprint servido, hash de
   configuración efectiva, mercado, candidato, parámetros ajustados (p. ej.
   coeficientes Platt), digests de filas train/validación/holdout, semilla,
   número de remuestreos y definición de bins; cambiar cualquier componente
   invalida la reutilización sin permitir reconsumir los mismos datos como
   nuevos. El artefacto separa identidad del evaluador, del runtime predictivo
   (fingerprint + hash de configuración efectiva) y digest del dataset.
8. **Emisiones de otro fingerprint / runtime-root.** `--runtime-root` (o
   `NBA_RUNTIME_ROOT`) debe apuntar a una raíz verificada con `config.py`,
   `models/` y `utils/`; se inserta antes en `sys.path` para que fingerprint y
   configuración efectiva provengan del runtime que produjo las emisiones. Las
   filas `diagnostic`/`prospective` de otro fingerprint se reportan en
   `fingerprint_exclusions` (global y por mercado, con conteo y fingerprint de
   origen) y no se tratan como ausencia de datos.
9. **Unilaterales en contraste sin M0.** Cada contraste sin M0 se calcula dos
   veces: todas las filas de validación (`market_style_filter=all`) y excluyendo
   `market_style=one_sided` (`excluding_one_sided`). El ancla unilateral es la
   implícita cruda acotada sin margen conocido (observacional), por lo que su
   sesgo puede dominar la comparación servido/componente; la diferencia entre
   ambos bloques se documenta como sensibilidad exploratoria.
10. **Población objetivo y propuesta de observaciones.** El selector evalúa
    `predictions` ya emitidas (señales seleccionadas/aceptadas), no el funnel
    completo de `prediction_observations`. Responde una pregunta condicional al
    embudo (¿una alternativa mejora Brier/LogLoss/calibración entre señales ya
    emitidas?) e introduce sesgo de selección al truncar por
    tiers/needs_review/elegibilidad; no mide la calidad del enrutamiento. Queda
    propuesta (no implementada) incorporar observaciones con linaje: enlazar
    con `observation_lineage_v1`, deduplicar ambas tablas por clave estable,
    aplicar la misma validación temporal/partición compartida y comparar de
    forma pareada aceptadas vs rechazadas reportando el sesgo.
11. **Contrato de observaciones (`storage/predictions.py::build_observations`).**
    Si `candidate_audit` y un pick describen la misma oportunidad, se fusionan
    en lugar de descartar uno: unión de campos disponibles, `field_sources` /
    `field_sources_all` con la procedencia canónica, y `field_conflicts` con
    ambos valores + criterio explícito de prioridad
    (`pick > candidate_audit > input_rejections`) cuando discrepan. No se
    inventan campos ausentes. `inference_stage` y `probability_status`
    distinguen rechazos previos a inferencia
    (`legitimately_absent_pre_inference`, pueden carecer legítimamente de
    probabilidades) de observaciones calculadas incompletas
    (`computed_incomplete`, post-inferencia con probabilidades faltantes); las
    columnas y campos previos se conservan (compatible hacia atrás).
12. **Reevaluación real v3.** Sobre una copia consistente nueva de staging
    (solo lectura, sin recolectar resultados ni consultar holdout), la
    evaluación v3 con runtime-root de staging debe reportar cobertura y
    `evidencia_insuficiente` si siguen sin existir resultados R8 confirmados
    para las emisiones del fingerprint vigente; no se fabrican métricas.
