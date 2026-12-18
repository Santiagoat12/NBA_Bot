# Selección estadística automatizada por mercado (Fase 19)

Esta guía documenta el laboratorio de comparación por mercado, la política de
selección congelada y los límites del procedimiento. No cambia el modelo
servido, los pesos, `active_weights`, el trial ni las apuestas. El laboratorio
evalúa y propone; la promoción operativa es un paso separado, explícito y
versionado.

## 1. Qué modelo se sirve hoy por mercado

La probabilidad que muestra el bot es `predictions.p_model` registrada al emitir.
Se construye en `models/hybrid_engine.py` como una mezcla en log-odds entre la
distribución estadística del mercado y la probabilidad de mercado Power no-vig,
usando el peso efectivo `payload.stat_weight`:

```
p_final = sigmoid(w_eff * logit(p_stat) + (1 - w_eff) * logit(p_mercado))
EV = (1 - p_push) * (p_final * cuota - 1)
```

Antes de la mezcla, `models/quant_v4.py` descompone `Minutos esperados × tasa
por minuto` (EWMA de minutos con vida media 7 y ancla a temporada; EWMA de tasa
con vida media 16 y shrinkage empírico Bayes; especializaciones 3PA/3P%,
potential_ast y reb_chances), aplica rotación/lesiones, rival/pace/defensa/
localía/blowout y B2B con topes de ajuste, y calcula `std` empírico con
shrinkage. `models/distributions.py` elige la familia de cada mercado:

| Mercado | Familia vigente (`over_under_probability`) | Respaldo si faltan insumos |
|---|---|---|
| Puntos (`player_points`) | Normal truncada en 0 calibrada por momento exacto | misma familia |
| Rebotes (`player_rebounds`) | Gamma-Poisson predictiva bayesiana | Binomial negativa / Poisson |
| Asistencias (`player_assists`) | Gamma-Poisson predictiva bayesiana | Binomial negativa / Poisson |
| Triples (`player_threes`) | Beta-Binomial jerárquica sobre 3PA (3P% con prior Beta(36,64)) | Gamma-Poisson / Poisson si falta volumen 3PA |
| PRA / P+R / P+A / R+A | `empirical_hybrid`: CDF empírica proyectada + Normal truncada (peso empírico <= 55%) | Normal truncada si hay <3 muestras |

- **Calibración aplicada al modelo servido:** ninguna calibración post-hoc. La
  columna histórica `calibrated_probability` es solo diagnóstico y no se usa
  para decidir.
- **`MARKET_STAT_WEIGHTS`:** pesos base estáticos en `config.py` (Puntos 0.36,
  Rebotes 0.35, Asistencias 0.33, Triples 0.30, combinados 0.32–0.35) usados
  por `_stat_weight` para iniciar `w_eff`, antes de penalización por liquidez,
  muestra baja, regreso de lesión y atenuación por selección adversa.
- **Defecto documentado del motor servido (no corregido en Fase 19):**
  `_stat_weight` termina con `min(0.25, MAX_STAT_WEIGHT, w)`. El límite `0.25`
  deja sin efecto práctico los pesos base 0.30–0.36 cuando hay pocas casas y
  también hace inoperante `MAX_STAT_WEIGHT=0.52` (y el bonus de rol estable).
  Se documenta como hallazgo con evidencia de código; una corrección aislada
  requeriría cambiar el fingerprint servido, un trial nuevo/rebaseline
  explícito y evaluación propia. No se activó ni se sincronizó a producción en
  esta fase.
- **`active_weights`:** desconectado. `utils/model_identity.py::active_model_registry`
  devuelve `None`; el motor acepta un `model_registry` opcional que producción
  no recibe. Los snapshots `model_registry` del torneo retrospectivo antiguo no
  influyen en el modelo servido. `ENABLE_GAME_PICKS=false` por defecto: no hay
  picks de partido servidos; esta evaluación cubre los 8 mercados de props.

## 2. Motor, laboratorio y backtest: qué evalúa cada uno

- **Motor de producción (`hybrid_engine.py`)**: genera `p_stat` con la familia
  del mercado, aplica rotación/rival/B2B/topes, mezcla con `p_mercado` y
  guarda `p_model` full precision en `predictions`. Es lo que muestra el bot.
- **Laboratorio antiguo (`models/model_lab.py`, endpoint `/api/analytics/model-lab`)**:
  queda marcado como aproximación histórica. Evaluaba `p_over` de una
  distribución sobre snapshots simplificados y **líneas sintéticas .5**, sin
  odds reales, sin mezcla de mercado, sin rotación/rival/B2B ni selección
  adversa. No evaluaba la probabilidad final emitida. Además, para Puntos su
  candidato `current` llamaba a `over_under_probability`, que devuelve
  exactamente `truncated_normal_over_under`: `Minutos × tasa / actual` y
  `Normal truncada` eran la misma función, no dos candidatos independientes.
  La nueva interfaz del laboratorio ya no presenta esa tabla duplicada.
- **Backtest (`models/backtest.py`)**: walk-forward point-in-time sobre game
  logs cacheados con líneas sintéticas `.5`; sirve para diagnóstico de
  proyección/distribución, no prueba superioridad frente al mercado ni
  rentabilidad.
- **Evaluador de Fase 19 (`tools/market_selection.py`)**: compara sobre
  oportunidades canónicas emitidas y congeladas, con líneas y cuotas reales
  registradas al emitir, resultados R8 verificados, M0 de dos lados y linaje
  de snapshots. Sus candidatos de distribución se reconstruyen solo desde el
  payload de emisión (`projection`, `std`, línea, `stat_weight`, M0); nunca
  usan snapshots posteriores ni cuotas actuales. `platt` es la única
  calibración candidata y solo se ajusta si hay datos suficientes antes del
  holdout.

## 3. Identidades separadas

- **Fingerprint del modelo servido:** `utils/model_identity.py::model_fingerprint`
  cubre `models/`, `collectors/`, `utils/` y configuración efectiva de
  `config.py` (sin secretos). Fase 19 no modifica esos paquetes ni sus
  exclusiones; el fingerprint servido de staging no cambió (`a3d944…`).
- **Identidad del evaluador:** `evaluation_code_sha256` es el SHA-256 de
  `tools/market_selection.py`, fuera de los paquetes cubiertos por el
  fingerprint del modelo. La política tiene `policy_version` y
  `policy_definition_sha256` propios; cualquier cambio de evaluación no altera
  el modelo servido ni oculta cambios del modelo.
- Los artefactos separan además `dataset_digest`, copia consistente evaluada
  (hash/fecha/integridad) y estado del ledger de holdout.

## 4. Poblaciones, unidades y cobertura

El evaluador abre la base en solo lectura (`mode=ro`, `PRAGMA query_only=ON`).
Para la ejecución real se debe evaluar una copia consistente creada con la API
de backup de SQLite (`sqlite3.Connection.backup`), nunca asumir que el hash de
la base activa permanece constante mientras la API/refresh escriben.

- **Poblaciones:** `legacy_imported` se reporta aparte y se excluye de las
  decisiones (modelos 4.1–4.2, sin linaje durable y resultados históricos ESPN
  de una sola fuente). `diagnostic` y `prospective` con fingerprint igual al
  vigente y procedencia verificada son las únicas poblaciones de decisión;
  `diagnostic` no se denomina prospective. `unclassified` se excluye.
- **Oportunidad canónica:** primera emisión no invalidada por `outcome_key`
  estable (evento, jugador, mercado y línea) en la población de decisión. Las
  representaciones repetidas de refrescos se excluyen y se reportan aparte;
  no inflan la muestra. Todas las cifras de cobertura se expresan en
  oportunidades canónicas salvo los contadores crudos de invalidadas y
  duplicadas.
- **Cobertura obligatoria antes de métricas:** por mercado se informan
  oportunidades canónicas, M0 válido de dos lados, resultados R8 confirmados,
  pendientes, excluidas, partidos y jornadas. La cobertura aparece primero en
  la API, en la interfaz y en la salida de consola.
- **Elegibilidad:** emisión prepartido (`issued_at < start_time`), payload
  congelado íntegro (hash coincide con el ID), mercado de dos lados con M0
  Power no-vig registrado al emitir, linaje completo a snapshots pre-emisión
  (roles requeridos, captura <= emisión, fingerprint, hash) y resultado:
  - `WON`/`LOST` solo cuentan con evidencia R8 verificada de dos fuentes
    independientes (`result_games` confirmado con digest válido, evidencias
    `NBA` y `ESPN` coincidentes en `result_evidence`, `result_source` de la
    fila coherente con el payload canónico).
  - `VOID` (push) y `EXCLUDED` verificados se reportan, no entran en
    Brier/Log Loss binario.
  - Resultados pendientes o no verificados se reportan como tales y no se
    imputan; filas invalidadas se excluyen de forma auditable.

## 5. Candidatos y métricas

- **Referencias:** `served` = probabilidad final emitida `predictions.p_model`;
  `m0` = mercado sin margen Power de dos lados registrado al emitir;
  `current_stat` = componente estadístico del vigente pre-mezcla.
- **Challengers de distribución:** Poisson, Binomial negativa, Normal truncada
  y Gamma-Poisson, cada uno con parámetros explícitos derivados del payload
  congelado y mezcla log-odds con M0 usando el `stat_weight` registrado. Se
  excluyen como alias los candidatos idénticos al vigente (por ejemplo,
  Normal truncada en Puntos, Gamma-Poisson en Rebotes/Asistencias) o
  numéricamente idénticos en validación; nunca se presentan dos nombres del
  mismo cálculo como candidatos independientes.
- **Calibración candidata:** Platt L2 (`p_cal = sigmoid(a + b*logit(p_model))`)
  ajustada solo con datos pre-holdout; en validación se usa ajuste walk-forward
  con días estrictamente anteriores y se reajusta solo con train+val antes del
  holdout. Si no hay filas/clases suficientes no está disponible; el guardarraíl
  de filas mínimas no es una garantía de calidad.
- **Espacio de probabilidad:** condicional a no-push (`WON=1`, `LOST=0`; `VOID`
  fuera de Brier/LogLoss). Las probabilidades condicionales y la referencia
  incondicional `p_cond*(1-p_push)` se etiquetan; no se mezclan definiciones.
- **Métricas:** Brier, Log Loss, ECE con 10 bins de igual ancho
  (`0.00–0.10 … 0.90–1.00`, último inclusivo), tabla de calibración y
  sharpness; métricas de proyección (MAE/RMSE/sesgo/cubierta aproximada del
  intervalo 90% calculado como proyección ±1.645·std congelado, etiquetado
  como aproximación y no como intervalo almacenado del modelo); comparación
  separada de componentes (estadístico vigente, M0 y final) para no atribuir
  al modelo una mejora procedente del mercado; ROI plano solo descriptivo del
  vigente cuando hay cuotas reales, nunca usado para seleccionar.
- **Líneas sintéticas:** quedan fuera de la decisión. Se usan únicamente en
  diagnóstico histórico de distribución (backtest/model_lab antiguo), donde
  no demuestran superioridad de mercado ni rentabilidad.

## 6. Política de selección congelada (`market_selection_policy_v1`)

Definida antes de observar el holdout; su hash se guarda en cada artefacto.

1. **Bloques cronológicos:** días de partido únicos ordenados, split
   60/20/20 (`train` / `val` / `holdout`). El holdout es de una sola consulta
   por mercado/candidato/ventana; el ledger local registra consultas previas y
   reutiliza el resultado archivado para entradas idénticas. Si la misma
   ventana se intenta reconsultar con filas distintas, no se trata como
   intacta y no se confirma.
2. **Métrica primaria:** diferencia pareada de Brier `candidato - vigente`
   (negativo favorece al candidato) sobre probabilidades condicionales a
   no-push, en filas emparejadas WON/LOST R8 verificadas.
3. **Seguridad:** Log Loss pareado con punto <= 0 e IC 95% superior <= +0.01;
   ECE del candidato <= ECE del vigente + 0.01 en la misma población
   emparejada. Cobertura e intersección se reportan; no se selecciona por ROI
   ni hit rate.
4. **Incertidumbre y dependencia:** bootstrap de diferencias pareadas
   remuestreando partidos completos (`match_key`), semilla 430 y número de
   remuestreos registrado en el artefacto (1000 por defecto). Las métricas
   reportan partidos, jornadas y jugadores independientes.
5. **Selección y multiplicidad:** se elige un solo challenger por mercado en
   validación (el mejor elegible que cumple Brier IC95% < 0 y seguridad). Solo
   ese candidato pasa al holdout. Entre los 8 mercados se aplica Bonferroni:
   `alpha_familia=0.05`, `alpha_mercado=0.00625`, IC de Brier en holdout al
   99.375%.
6. **Suficiencia:** no hay un mínimo universal de filas como garantía. Se
   requieren población canónica con M0/linaje, tres bloques cronológicos,
   resultados R8 en train y validación, y al menos 2 clusters de partido para
   calcular incertidumbre; si falta esto, la respuesta es evidencia
   insuficiente. El holdout solo se consulta cuando tiene resultados R8 y
   >=2 clusters.
7. **Salidas por mercado:** `conservar_modelo_vigente`,
   `candidato_superior_validacion_pendiente_confirmacion`,
   `candidato_confirmado_evaluacion_reservada_elegible_promocion`,
   `evidencia_insuficiente` o `comparacion_invalida_calidad_linaje`. Ante
   evidencia insuficiente, contradicción o degradación se conserva el
   vigente y se explican los motivos y lo que falta.
8. **Promoción separada:** un estado confirmado solo crea una propuesta local
   (`promotion_proposals.json`) con `run_id`, política, fingerprint y dataset
   digest. No modifica pesos, modelo servido, `active_weights`, trial, apuestas
   ni baseline. Cualquier promoción posterior exige flujo explícito,
   versionado, compatibilidad con el ciclo de vida del experimento (ningún
   experimento abierto cambia de modelo en silencio) y nueva evaluación.

## 7. Comando reproducible y artefactos

Evaluación real sobre una copia consistente (recomendado):

```bash
python tools/market_selection.py \
  --db data/nba_quant_v3.sqlite \
  --output-dir data/market_evaluations \
  --copy-metadata data/market_evaluations/copy.metadata.json \
  --bootstrap-samples 1000 --seed 430
```

`--json` imprime además el resumen JSON. El directorio de salida es local y
queda fuera de Git (por defecto bajo `data/market_evaluations`). Cada ejecución
escribe `runs/<run_id>.json` y `latest.json` con: `run_id`, fecha UTC,
versión/hash de política, fingerprint del modelo servido, SHA del evaluador,
copia consistente (tipo/fecha/hash/integridad), identidad/digest del dataset,
poblaciones y filtros, cobertura por mercado, cortes temporales, candidatos y
parámetros, semillas, métricas/incertidumbre/exclusiones, decisión/motivos,
estado de consulta del holdout y consultas previas. Los artefactos pueden
contener agregados privados: permanecen locales y no se publican en Git.

La interfaz **Laboratorio de modelos** lee el último artefacto mediante
`GET /api/analytics/market-selection` y permite ejecutar la evaluación con un
token local (`POST /api/analytics/market-selection/run`, solo escribe el
artefacto local; no toca la base). Muestra primero la cobertura por mercado y
luego, por mercado, qué modelo usa hoy, alternativas, evidencia de mejora,
decisión, fecha/datos y qué falta; métricas y metodología quedan en detalles
desplegables.

## 8. Resultado real de Fase 19 y límites

La evaluación real se ejecutó el 2026-12-18 sobre una **copia consistente**
de staging creada con la API de backup de SQLite (integridad `ok`, SHA-256 y
fecha registrados en el artefacto local), sin activar nada. Cobertura real
antes de métricas (unidades: oportunidades canónicas; filas duplicadas de
refrescos excluidas):

- 1.515 filas crudas de población `diagnostic` con el fingerprint vigente
  (`legacy_imported=29.723` se reporta aparte y no se usa para decidir);
  404 oportunidades canónicas tras excluir 1.111 representaciones duplicadas;
- 45 oportunidades con M0 de dos lados y linaje completo (Puntos 18,
  Rebotes 1, Asistencias 3, Triples 1, PRA 5, P+R 8, P+A 6, R+A 3), todas
  pendientes; **0 resultados R8 confirmados**;
- 359 oportunidades canónicas excluidas (en esta corrida, todas por mercado
  unilateral/sin M0; el detalle por motivo está en el artefacto), 1 sola
  jornada elegible (2026-12-18) y ningún holdout consultado.

Por ello los 8 mercados devolvieron `evidencia_insuficiente`, se conserva el
modelo vigente y no se creó ninguna propuesta de promoción. No hay conclusion
de superioridad ni de rentabilidad. Para poder decidir harán falta resultados
finales R8 verificados de oportunidades con M0 de dos lados en al menos tres
bloques cronológicos (train/validación/holdout), con linaje pre-emisión; el
mismo comando puede repetirse sobre una copia consistente nueva cuando existan.
