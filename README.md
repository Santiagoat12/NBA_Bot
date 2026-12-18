# NBA Quant Bot 4.3

Aplicación local y experimental para analizar mercados NBA, revisar señales con
incertidumbre explícita, registrar apuestas manuales y verificar resultados con
fuentes independientes. Incluye un protocolo de prueba prospectiva congelada de
14 días para uso futuro; **en el estado actual no hay un experimento prospectivo
activo**.

> **Estado experimental.** Esta versión no demuestra ventaja contra las casas ni
> promete rentabilidad. El registro y la liquidación local son herramientas de
> seguimiento: no envían apuestas, no operan en casas de apuestas, no cobran
> premios y no mueven dinero. Las decisiones y los pagos dependen de la casa y de
> la verificación oficial del operador.

## Estado actual del proyecto

- La aplicación está en versión **4.3.0 experimental**; no se creó un tag de
  release nuevo para esta actualización de documentación y consolidación del
  repositorio.
- El trial de staging usado durante el desarrollo está `closed` /
  `not_activated` (`experiment_id=null`); no se activó, no se ejecutó
  rebaseline y el baseline 1874 permanece incompatible por cambio de
  fingerprint. No hay conclusiones de superioridad predictiva ni de
  rentabilidad.
- El laboratorio de selección por mercado está en la política congelada
  `market_selection_policy_v3` (comparación **exploratoria** de desarrollo):
  la evaluación real de Fase 19 sobre la copia consistente de staging devolvió
  `evidencia_insuficiente` en los 8 mercados (0 resultados R8 confirmados); el
  desempeño del holdout está cerrado en este bloque, no se consultó ni mostró
  ninguna métrica de holdout y el protocolo confirmatorio queda preparado y
  bloqueado. El modelo servido no se modificó en esa evaluación.
- El código, los endpoints y las herramientas de este repositorio se pueden
  instalar y probar desde un clon limpio con SQLite temporal; la base de
  staging, la instalación histórica, `.env` reales, evidencia cruda y registros
  personales no forman parte del repositorio.
- Se documenta un tope efectivo de 0.25 en `_stat_weight` del motor servido
  (ver [docs/FICHA_MODELO_SERVIDO.md](docs/FICHA_MODELO_SERVIDO.md)); queda
  documentado como hallazgo y no se corrigió ni activó en esta actualización.

## Contenido y estructura del repositorio

- `api/`: API FastAPI (`api/server.py`), rutas de investigación/laboratorio
  (`api/research_routes.py`) y dashboard web en `api/static/` (HTML, JS, CSS,
  iconos y fuente local Plus Jakarta Sans con su licencia OFL).
- `models/`: motor estadístico y de validación: proyección por minutos/tasa,
  distribuciones por mercado, ingeniería híbrida de ajustes, rotación, equipos,
  calibración, backtest walk-forward, auditoría y política de trial.
- `collectors/`: adquisición y verificación de cuotas, estadísticas NBA,
  lesiones/disponibilidad, calendario, resultados NBA/ESPN, seguimiento live
  provisional y servicio de resolución de resultados.
- `storage/`: persistencia SQLite transaccional e idempotente, snapshots
  inmutables, linaje de predicciones/observaciones, invalidaciones auditables,
  baseline, trial, seguimiento live local y confirmación R8 con evidencia
  append-only.
- `tools/`: utilidades administrativas y offline: preflight de solo lectura,
  replay determinista, evaluación de selección por mercado, reevaluación
  diagnóstica, congelación de baseline, reporte prospectivo, migraciones y
  sondas de solo lectura.
- `utils/`: identidad del modelo y fingerprint, alcance de jornada, política de
  disponibilidad R7, identidad de jugadores/equipos, deduplicación de ofertas,
  privacidad y utilidades de red.
- `bot/`: cliente opcional de Telegram que consume la API local; no envía
  apuestas.
- `tests/`: pruebas Python, pruebas puras de lógica JavaScript, E2E de
  navegador con Edge headless y fixtures públicos/sintéticos.
- `docs/`: documentación de método, ficha del modelo servido, selección por
  mercado, reevaluación diagnóstica, protocolo, preflight, tipografía,
  ejemplos sanitizados y auditorías históricas.
- `run_all.py`, `requirements.txt`, `requirements-dev.txt`,
  `requirements.lock`, `pytest.ini` y `.env.example`.

No se publican `.env` reales, bases SQLite/WAL/SHM, logs, evidencia cruda de
staging, copias consistentes de evaluación, ledgers privados, respaldos,
exportaciones de conversaciones ni registros personales de apuestas.

## Arquitectura y flujo de datos

1. **Adquisición**: los colectores obtienen cuotas de casas locales y
   referencias opcionales, estadísticas/game logs NBA, lesiones y reporte
   oficial de disponibilidad, calendario y B2B. El refresco acota la jornada
   (`today`/`tomorrow` en `TIMEZONE`) y conserva el payload crudo antes de
   normalizar.
2. **Elegibilidad**: `utils/availability_policy.py` aplica R7
   (`availability_both_teams_submitted_v1`): un equipo sin reporte oficial
   presentado no se considera saludable y el evento se excluye con motivo
   explícito. `storage/analysis_inputs.py` prepara el input exacto de inferencia
   con deduplicación de ofertas e identidad verificada; los rechazos se
   conservan como observaciones auditables.
3. **Inferencia**: `models/hybrid_engine.py` y `models/quant_v4.py` proyectan
   minutos y tasa, aplican rotación/lesiones, rival/pace/defensa/localía,
   blowout, B2B, regreso de lesión y selección adversa; `models/distributions.py`
   calcula `p_stat` por mercado y la mezcla log-odds con el mercado Power
   no-vig usando `w_eff`. La probabilidad final condicional a no-push se guarda
   como `predictions.p_model`; la UI muestra `est_prob_pct` (un decimal), la
   estadística cruda y la de mercado.
4. **Persistencia y linaje**: `storage/predictions.py` guarda en la misma
   operación predicciones, observaciones aceptadas/rechazadas, snapshots
   inmutables, manifiesto de ejecución, referencias de linaje y relaciones de
   oferta/identidad/disponibilidad. `storage/settlement.py` confirma resultados
   R8 solo con acuerdo independiente NBA (`stats.nba.com` V3) y ESPN; la
   evidencia normalizada y cruda es append-only. `storage/trial.py` y
   `storage/baseline.py` gobiernan el trial y la compatibilidad de baseline.
5. **Presentación y seguimiento**: el dashboard y la API exponen picks,
   observabilidad, trial, salud de fuentes y seguimiento local de apuestas
   registradas. El seguimiento live del navegador es provisional; la
   confirmación final y la liquidación local son procesos separados.
6. **Evaluación**: `tools/market_selection.py` evalúa el modelo vigente y
   alternativas sobre oportunidades congeladas; `tools/replay_analysis.py`
   verifica reproducibilidad offline; `tools/trial_preflight.py` audita el
   preflight en solo lectura; `tools/run_diagnostic_reevaluation.py` prepara
   resultados diagnósticos seleccionados, copia consistente, evaluación e
   informe.

Consulte la ficha detallada del modelo y la política enlazadas al final de este
documento para fórmulas, archivos y funciones exactas.

## Requisitos

- **Python 3.11 o posterior** (probado con Python 3.12.3).
- Dependencias Python fijadas en `requirements.txt` (FastAPI, Uvicorn,
  numpy, scipy, pandas vía `nba_api`, curl_cffi, httpx, pydantic,
  python-dotenv, requests, python-telegram-bot, pypdf). Para pruebas:
  `requirements-dev.txt` añade `pytest==9.2.0`.
- **Node.js y Microsoft Edge headless** solo para las pruebas E2E de navegador
  existentes (orientadas a Windows en el entorno de verificación); las pruebas
  puras de lógica JS solo requieren Node.js. La aplicación en sí no requiere
  Node.js ni Edge.
- Acceso a proveedores externos (casas locales, NBA, ESPN, Telegram opcional)
  solo cuando se ejecuta un refresco real o se consultan resultados; las
  pruebas y la instalación limpia usan SQLite temporal y proveedores simulados
  y no necesitan credenciales reales.
- No se requiere la instalación histórica ni la base de staging para instalar,
  ejecutar o probar este repositorio.

## Instalación limpia

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
# Solo para ejecutar la suite de pruebas:
pip install -r requirements-dev.txt
cp .env.example .env
```

Edita `.env` únicamente en tu máquina; nunca lo publiques. `.env.example`
contiene únicamente placeholders/vacíos para secretos y valores seguros de
ejemplo para una exploración local diagnóstico (`AUTO_REFRESH=false`,
`ENABLE_AUTO_SETTLEMENT=false`, `ENABLE_CLOSING_SCHEDULER=false`). Define tu
propio `API_TOKEN` antes de usar rutas POST o exponer la API fuera de
`127.0.0.1`.

Para una instalación o prueba aislada, usa un entorno virtual propio y un
directorio temporal para `DB_PATH`/datos. No copies `.env`, bases SQLite ni
respaldos de otro entorno. No hay ningún archivo privado necesario para
instalar, arrancar la API o ejecutar las pruebas públicas; las pruebas que
usan una copia privada del baseline se omiten explícitamente cuando esa copia
no existe (ver “Verificación y pruebas”).

## Configuración mediante variables de entorno

`config.py` lee `.env` y variables de entorno; `.env.example` es la referencia
saneada de nombres y valores de ejemplo. Las variables secretas son
`API_TOKEN`, `ODDS_API_KEY`, `TELEGRAM_BOT_TOKEN` y `TELEGRAM_CHAT_ID`; nunca
se imprimen ni se guardan en logs/capturas/repositorio.

- **Acceso/API**: `API_TOKEN` (obligatorio para rutas privadas/POST),
  `ALLOWED_HOSTS`, `API_HOST`, `API_PORT`, `API_BASE_URL`.
- **Persistencia**: `DB_PATH` (SQLite local; por defecto
  `data/nba_quant_v3.sqlite`), `STATS_TTL_HOURS`, `POSITIONS_TTL_DAYS`,
  `ODDS_HISTORY_DAYS`, `SNAPSHOT_RETENTION_DAYS`, `PICKS_MAX_AGE_MIN`.
- **Schedulers/operación**: `AUTO_REFRESH`, `REFRESH_INTERVAL_MIN`,
  `ENABLE_AUTO_SETTLEMENT`, `SETTLEMENT_POLL_SECONDS`,
  `ENABLE_CLOSING_SCHEDULER`, `CLOSING_LOOKAHEAD_MIN`,
  `CLOSING_POLL_SECONDS`, `ENABLE_GAME_PICKS`, `ENABLE_TRACKING_STATS`,
  `TIMEZONE`. Tanto `.env.example` como los valores por defecto del código si
  faltan variables son `false` para `AUTO_REFRESH`,
  `ENABLE_AUTO_SETTLEMENT` y `ENABLE_CLOSING_SCHEDULER` (cambio de defaults en
  commit separado): arrancar sin `.env` ya no inicia refresco periódico,
  consulta periódica de resultados ni captura de líneas de cierre. Para
  habilitarlos hay que definirlos explícitamente en `true`; estas tres
  variables están excluidas del fingerprint, por lo que el cambio de defaults
  no altera la identidad del modelo, y los `.env` existentes con valores
  explícitos conservan su comportamiento.
- **Riesgo/registro local**: `INITIAL_BANKROLL_COP`, `MAX_STAKE_PCT`,
  `MIN_STAKE_COP`, `MAX_DAILY_EXPOSURE_PCT`, `MAX_PLAYER_EXPOSURE_PCT`,
  `MAX_MARKET_EXPOSURE_PCT`, `MAX_PARLAY_ODDS`, `KELLY_A/B/C`,
  `BLOCK_NEEDS_REVIEW_STAKE`, `BET_ODDS_MAX_DEVIATION`.
- **Seguimiento live provisional**: `LIVE_TRACKING_ENABLED`,
  `LIVE_POLL_SECONDS`, `LIVE_CACHE_SECONDS`, `LIVE_STALE_SECONDS`,
  `LIVE_SCOREBOARD_CACHE_SECONDS`, `LIVE_BACKOFF_BASE_SECONDS`,
  `LIVE_BACKOFF_MAX_SECONDS`, `LIVE_PROVIDER_TIMEOUT_SECONDS`,
  `LIVE_PREGAME_WINDOW_MINUTES`, `LIVE_FINAL_REFRESH_SECONDS`.
- **Modelo/estadística**: `BOOTSTRAP_SAMPLES`, `BOOTSTRAP_SEED`,
  `MIN_GAME_LOGS`, `GAME_LOGS_LAST_N`; los hiperparámetros estadísticos
  principales (`K_EDGE`, `EV_SHRINKAGE_Z`, `STD_SHRINK_K`,
  `MARKET_STAT_WEIGHTS`, topes de ajuste, etc.) son constantes fijas de
  `config.py` para evitar ajuste manual/p-hacking. Modificar código o
  configuración efectiva cambia el fingerprint del modelo y puede invalidar el
  baseline; no se rebaselinea automáticamente.
- **Scrapers/Odds API**: `SCRAPER_*`, `KAMBI_*`, `ALLOW_ONE_SIDED_PROPS`,
  `BETANO_MIN_EVENTS`, `DEBUG_HTML_DIR`, `ODDS_API_*`,
  `QUOTE_MAX_AGE_MIN`.
- **Telegram opcional**: `TELEGRAM_BOT_TOKEN` y `TELEGRAM_CHAT_ID` válidos;
  sin ambos, `run_all.py` inicia solo la API.

## Arranque local

```bash
python run_all.py --api-only
```

Abre <http://127.0.0.1:8000>. El primer inicio crea/inicializa la base SQLite en
`DB_PATH` y el estado local de la prueba; reiniciar la API no activa ni reinicia
un experimento. Para Telegram opcional, configura token/chat válidos y ejecuta
`python run_all.py` sin `--api-only`; el bot es un cliente de la API local.

Logs locales en `logs/` (ignorados por Git). La API se detiene con `Ctrl+C`.
En modo diagnóstico se recomienda mantener los schedulers en `false` y revisar
la salud de fuentes en el dashboard; un snapshot público caduca según
`PICKS_MAX_AGE_MIN` (30 minutos por defecto) y se muestra como obsoleto hasta
actualizar.

## Cómo leer las señales

El dashboard separa cuatro dimensiones de filtro que no deben confundirse:

1. **Calidad de la señal**: `Todas`, `Cumplen criterio`, `Dentro del ruido` y
   `Requieren revisión`.
   - `Cumplen criterio`: el modelo no marcó revisión (`needs_review=false`).
   - `Dentro del ruido`: hay revisión porque `EV < k×SE` o el intervalo bootstrap
     del margen incluye cero (`edge_p05 <= 0`).
   - `Requieren revisión`: hay bloqueo de contexto, mercado o disponibilidad,
     aunque el margen supere el ruido.
2. **Estado operativo**: `Modo diagnóstico`, `Recomendación habilitada` y
   `Bloqueada` (con motivo). Solo hay recomendación habilitada cuando la política
   está abierta, la calidad cumple, el pick es `bettable`, el estado es
   `BETTABLE` y el stake operativo es mayor que cero. Con el trial sin activar o
   pausado, el **stake operativo permitido es $0 COP** y todas las señales quedan
   en modo diagnóstico o bloqueadas por política; no se presentan como
   ejecutables.
3. **Agrupación**: por `Tier` o por `Partido y horario`.
4. **Ordenamiento explícito**: criterio del modelo, Alpha, EV*, relación
   señal/ruido o hora de inicio. El orden es una ayuda de lectura, no una
   garantía ni una probabilidad de acierto.

Los controles muestran contadores del tipo “Mostrando X de Y señales de la
jornada”, los conteos por Tier corresponden a la población filtrada y “Mostrar
más” pagina sobre la población filtrada. Los filtros, la agrupación y el orden
se conservan al refrescar o recargar.

### Definiciones clave

- **Probabilidad estimada**: probabilidad del modelo para la selección,
  condicional a no-push, antes de la cuota. **Cuota** es el precio decimal de la
  casa. **Mercado** es la probabilidad implícita del precio.
- **EV (valor esperado)**: `EV = (1 - p_push) * (p_final * cuota - 1)`,
  expresado como porcentaje sobre lo apostado. **EV*** es el EV contraído por
  incertidumbre: `max(0, EV - 0.50 * SE)`. No es una ganancia garantizada.
- **SE**: error estándar bootstrap del margen (por defecto B = 300
  remuestreos). El modelo marca revisión cuando EV < k×SE (k configurado,
  2,0 por defecto), cuando el intervalo P05–P95 incluye cero o cuando existe un
  bloqueo forzado de contexto/mercado.
- **Alpha (score)**: puntuación heurística de 0 a 100 que combina EV/SE, EV*,
  cota inferior de Wilson, confluencia, selección adversa, regreso de lesión y
  variabilidad de minutos. No es una probabilidad de acierto ni una garantía.
- **Tier A/B/C**: umbrales de configuración de probabilidad, rango de cuota y
  EV mínimo. Un Tier alto no implica seguridad ni recomendación operativa.
- **Tamaño teórico de simulación**: tamaño de Kelly fraccional con haircut de
  incertidumbre, en unidades y porcentaje de bankroll de referencia. Es una
  cantidad de estudio; el simulador COP solo convierte ese tamaño teórico y no
  habilita apuestas ni cambia la política.
- **Acierto histórico**: en los últimos partidos mostrados, el jugador superó la
  línea mostrada. Es un hit rate retrospectivo frente a la línea actual; no es
  una predicción emitida, no es un historial prospectivo de apuestas emitidas y
  no incluye apuestas ganadas del registro. El resumen textual y `aria-label`
  acompañan a los colores.
- **Verde, rojo, neutro y ámbar**: verde solo para hechos favorables
  confirmados (acierto histórico confirmado, ganada, ganancia realizada, fuente
  operativa/fresca); rojo para fallos confirmados; push/VOID y desconocidos en
  neutro con patrón o texto; advertencias y revisión en ámbar. Filtros,
  probabilidad, EV, Alpha y ranking usan el acento cian/dorado, no el verde de
  resultado.

Las definiciones completas y las advertencias están en la ayuda desplegable del
dashboard, [GUIA_4.3.md](GUIA_4.3.md) y
[docs/EJEMPLOS_SANITIZADOS.md](docs/EJEMPLOS_SANITIZADOS.md).

### Banner de estado y modo diagnóstico

Cuando el trial no está activado, el banner principal muestra exactamente:

> Modo diagnóstico: puedes explorar las señales. La evaluación de 14 días aún no ha comenzado.

El panel desplegable “Ver detalles de estado” conserva el estado legacy, el
preflight, el fingerprint, el baseline (incluida la incompatibilidad por
`baseline_fingerprint_mismatch`) y los motivos de pausa. Los errores de fuentes
o linaje se muestran por separado en alertas propias, no se ocultan dentro del
banner ni se convierten en texto tranquilizador.

## Modelo servido frente a laboratorios

- **Modelo servido**: `models/hybrid_engine.py` + `models/quant_v4.py` +
  `models/distributions.py` producen la probabilidad final condicional a
  no-push que se guarda como `predictions.p_model` al emitir. No existe
  calibración post-hoc aplicada en producción; `calibrated_probability` es un
  campo histórico/diagnóstico. La ficha completa (minutos, tasa, dispersión,
  familias, fórmula log-odds con M0, ajustes deportivos, disponibilidad R7,
  push, interfaz y tope `_stat_weight=0.25`) está en
  [docs/FICHA_MODELO_SERVIDO.md](docs/FICHA_MODELO_SERVIDO.md).
- **Backtest (`models/backtest.py`)**: walk-forward point-in-time sobre game
  logs cacheados con líneas sintéticas `.5`, sin cuotas reales ni mezcla de
  mercado; sirve para diagnóstico histórico de proyección/distribución, no
  prueba superioridad frente al mercado ni rentabilidad.
- **Laboratorio antiguo (`models/model_lab.py`, `/api/analytics/model-lab`)**:
  marcado `deprecated_approximation=true`; evaluaba `p_over` sobre snapshots
  simplificados y líneas sintéticas `.5`, sin mezcla ni ajustes de partido. En
  Puntos su candidato `current` coincidía con `normal` al usar la misma función
  truncada; la UI nueva ya no lo presenta como el modelo servido.
- **Laboratorio Fase 19 (`tools/market_selection.py`, política v3 exploratoria)**:
  evalúa `predictions.p_model` emitido, alternativas reconstruidas solo desde
  payload congelado y M0 sobre oportunidades canónicas con líneas/cuotas reales,
  linaje pre-emisión y resultados R8 verificados, solo sobre desarrollo
  (train/validación). No calcula ni muestra desempeño del holdout en este
  bloque, no confirma candidatos, no usa líneas sintéticas en decisiones ni
  cambia pesos, modelo servido, `active_weights`, trial o baseline. Ver detalle
  y límites en [docs/METODOLOGIA_SELECCION.md](docs/METODOLOGIA_SELECCION.md).

## Selección estadística automatizada por mercado (Fase 19)

El **Laboratorio de modelos** compara por mercado el modelo vigente con
alternativas sencillas (Poisson, Binomial negativa, Normal truncada,
Gamma-Poisson, calibración Platt cuando hay datos suficientes y la referencia
de mercado M0 de dos lados) sobre oportunidades canónicas emitidas con
líneas/cuotas reales, linaje pre-emisión y resultados R8 verificados. No exige
que el usuario elija distribución o pesos.

- La política vigente `market_selection_policy_v3` (sustituye a v2 y v1, cuyos
  hashes/artefactos se conservan) es **exploratoria de desarrollo** y está
  congelada antes de cualquier consulta del holdout. Separa dos contrastes con
  la misma población para todos sus participantes: (a) sin requisito M0 sobre
  oportunidades canónicas elegibles con resultado (calibración Platt sobre
  `p_model`, vigente vs componente estadístico y distribuciones crudas vs
  componente estadístico) y (b) con M0 sobre la intersección con M0 válido de
  dos lados (referencia M0 y challengers de distribución mezclados con
  `stat_weight` congelado). Usa una única partición cronológica compartida
  60/20/20 entre mercados y poblaciones, Brier pareado como métrica primaria con
  bootstrap agrupado por partido, Log Loss/ECE como seguridad y un único
  challenger por mercado. Los contrastes sin M0 se reportan con todas las filas
  y excluyendo unilaterales (`market_style=one_sided`). El holdout está cerrado
  en este bloque: no se calcula ni muestra ninguna métrica de desempeño del
  holdout (ni `projection_metrics`), no se consulta ni escribe ledger y no se
  produce confirmación; el protocolo de ventana confirmatoria queda preparado y
  BLOQUEADO hasta una simulación de suficiencia, rebaseline y activación
  explícitos. Los consumos v1/v2 se recuperan en solo lectura o se marcan
  indeterminados (y bloquean); si no hay resultados R8 suficientes se responde
  `evidencia_insuficiente` y se conserva el modelo vigente.
- Las decisiones posibles por mercado son: conservar el vigente, candidato
  superior en validación **exploratorio** (sin confirmación ni promoción),
  evidencia insuficiente o comparación inválida por calidad/linaje. No se crea
  propuesta de promoción en este bloque. Toda comparación se etiqueta
  `exploratorio`; el laboratorio evalúa `predictions` ya emitidas (señales
  seleccionadas), no el funnel completo de observaciones.
- El evaluador abre la base en solo lectura y la API crea una copia consistente
  con la API de backup de SQLite (con `copy_metadata`) antes de evaluar; nunca
  evalúa la DB operativa viva. El artefacto registra por separado identidad del
  evaluador, identidad del runtime predictivo (fingerprint y hash de
  configuración efectiva) y digest del dataset; `--runtime-root` permite
  evaluar emisiones antiguas con la configuración/modelos que las produjeron.
  Las filas de otro fingerprint se reportan como excluidas por fingerprint (con
  conteo y fingerprint de origen), no como ausencia de datos. La evaluación no
  modifica `models/`, `collectors/`, `utils/` ni `config.py` y no altera
  exclusiones de fingerprint.
- En la copia consistente de Fase 19 (staging, 2026-12-18) la cobertura fue:
  1.515 filas crudas del fingerprint vigente, 404 oportunidades canónicas,
  45 con M0 válido de dos lados, 359 sin M0 válido, 0 resultados R8
  confirmados, 404 pendientes (45 con M0), 1 jornada y los 12 partidos
  distintos del día; los 8 mercados devolvieron `evidencia_insuficiente` y no
  se consultó holdout. v3 conserva la decisión y añade la tabla cruzada
  resolución×M0, los contrastes sin M0 separados y la sensibilidad unilateral.
  Se documenta como hallazgo de motor servido (sin corregirlo en esta
  actualización) que `_stat_weight` aplica un tope efectivo de 0.25 que deja sin
  efecto práctico parte de `MARKET_STAT_WEIGHTS`/`MAX_STAT_WEIGHT`; cualquier
  corrección aislada requerirá fingerprint, trial y evaluación propios.
- El wrapper `tools/run_diagnostic_reevaluation.py` resuelve solo la población
  diagnóstica seleccionada, persiste resultados/evidencia seleccionados de
  forma idempotente (sin liquidar apuestas ni tocar trial/modelo), crea una
  copia consistente nueva, evalúa sobre ella y genera tabla de cobertura e
  informe. Su contrato y el informe de la próxima reevaluación están en
  [docs/REVALUACION_DIAGNOSTICA.md](docs/REVALUACION_DIAGNOSTICA.md).

### Comandos públicos de evaluación y reevaluación

Desde la raíz de un clon con su `.env` local configurado:

```bash
# Evaluador read-only sobre una copia consistente existente.
# Escribe solo artefactos locales (runs/latest); v3 no escribe ledger/propuestas.
# --no-write permite inspección sin escribir nada. --runtime-root es opcional
# al arrancar para evaluar emisiones de otro runtime/fingerprint verificado.
python tools/market_selection.py \
  --db data/mi_copia_consistente.sqlite \
  --output-dir data/market_evaluations \
  --copy-metadata data/mi_copia_consistente.metadata.json \
  --bootstrap-samples 1000 --seed 430

# Reevaluación diagnóstica local: puede escribir resultados/evidencia de la
# población diagnóstica seleccionada en la SQLite indicada y artefactos locales.
# No liquida apuestas, no activa trial/schedulers, no modifica el modelo servido.
python tools/run_diagnostic_reevaluation.py \
  --db data/nba_quant_v3.sqlite \
  --output-dir data/market_evaluations \
  --population diagnostic \
  --match-days YYYY-MM-DD
```

Opciones útiles del wrapper: `--match-days` acepta una lista separada por comas
u omitirse para todas las jornadas en la ventana de 30 días; `--runtime-root
/ruta/a/un/runtime` es opcional y solo se usa si ejecutas el wrapper del
checkout contra otro directorio de runtime aislado con su propio `.env`/código
servido. Los informes quedan en `data/market_evaluations/reports/latest.md` y
los artefactos completos son locales e ignorados por Git. Consulta
[docs/METODOLOGIA_SELECCION.md](docs/METODOLOGIA_SELECCION.md) y
[docs/REVALUACION_DIAGNOSTICA.md](docs/REVALUACION_DIAGNOSTICA.md) para
definiciones, artefactos, escrituras autorizadas y límites.

## Prueba prospectiva, baseline y límites

- **No activación implícita.** Arrancar la API, refrescar cuotas, abrir el
  dashboard o ejecutar schedulers no inicia un experimento. La activación exige
  un comando administrativo explícito después de un preflight `READY` con
  proveedores verificados en vivo y baseline compatible. El trial de staging
  usado durante el desarrollo quedó `closed` / `not_activated`, con
  `experiment_id=null`; no hay experimento activo ni se rebaselineó el baseline
  congelado.
- **Fingerprint y baseline.** El fingerprint cubre `models/`, `collectors/`,
  `utils/` y variables efectivas de `config.py`. Cambiar el código o la
  configuración puede dejar el baseline incompatible; no se rebaselinea
  automáticamente para “hacer pasar” un preflight.
- **R7 disponibilidad.** Un equipo sin reporte oficial no se considera
  saludable: su partido queda excluido con motivo explícito
  (`availability_both_teams_submitted_v1`).
- **R8 resultado final.** Solo se confirma un final con acuerdo independiente
  NBA (`stats.nba.com` V3) y ESPN en identidad, horario, marcador y boxscore. Un
  proveedor faltante deja pendiente; un desacuerdo queda en revisión. Nunca se
  confirma por tiempo transcurrido. DNP/lesión no es VOID automático; mercados o
  combinadas ambiguas quedan en revisión.
- **Cierre local acotado.** El cierre automático solo aplica a registros nuevos
  `local_tracking_v1`, compatibles y con `auto_settle=1`. Los registros
  históricos importados quedan fuera de la liquidación masiva. Repetir una
  consulta no duplica evidencias ni abonos. La casa determina el pago real.
- **Muestra insuficiente.** Catorce días pueden ser una muestra demasiado
  pequeña para medir ventaja. El backtest histórico no equivale a resultados
  ejecutables: las cuotas cambian, puede faltar liquidez y el precio registrado
  puede no estar disponible. Las reglas de cada casa para ausencias,
  anulaciones y mercados especiales prevalecen sobre este registro.
- **Datos caducados o fuentes caídas.** Si el snapshot supera la edad máxima
  configurada (`PICKS_MAX_AGE_MIN`, 30 minutos por defecto), los picks públicos
  quedan ocultos y se muestra la alerta de snapshot caducado; los errores de
  fuente o linaje se muestran como diagnósticos separados. Un fallo de proveedor
  no se rellena con señales fabricadas.
- **Defecto conocido documentado:** el cap efectivo `0.25` de `_stat_weight`
  limita pesos base/`MAX_STAT_WEIGHT`; no se corrigió en esta actualización.
  Los 889 registros diagnósticos de fingerprints anteriores tienen
  comparabilidad indeterminada y no se reincorporan al análisis del vigente.

## Seguimiento live provisional frente a resultados finales

- **Live provisional (navegador):** `/api/bets/live` consulta ESPN de forma
  provisional solo mientras la pestaña “Mis apuestas” está visible y
  `document.hidden` es falso; el frontend usa polling con `setTimeout`
  recursivo, caché/backoff en servidor y muestra estados como “En vivo”,
  “Descanso” o “Final pendiente de confirmar”. Al ocultar/cambiar pestaña se
  limpia el temporizador; no hay scheduler live de navegador. Estos datos
  **no confirman R8, no liquidan apuestas y no se mezclan** con
  `result_games`/`result_evidence`.
- **Resultado final R8 (servidor):** `collectors/results.py` y
  `storage/settlement.py` consultan NBA V3 y ESPN de forma independiente; solo
  confirman cuando ambos acuerdan identidad, horario, marcador y boxscore. Un
  proveedor faltante deja `pending`; una discrepancia deja `review`; una
  contradicción posterior a la confirmación pasa a `review` sin sobrescribir
  el payload/digest confirmado.
- **Quién dispara la resolución:** en local, el endpoint protegido
  `POST /api/settlement/check` ejecuta la consulta en background del servidor
  (no requiere navegador abierto, pero sí API activa) o el wrapper offline de
  reevaluación puede resolver únicamente la población seleccionada; los
  schedulers `ENABLE_AUTO_SETTLEMENT`/`ENABLE_CLOSING_SCHEDULER` están en
  `false` en `.env.example` y no son necesarios para una instalación limpia.
- **Liquidación de apuestas:** es un paso separado del mismo flujo de
  resultados y solo afecta registros locales nuevos compatibles con
  `auto_settle=1`; los históricos importados quedan fuera. El wrapper de
  reevaluación no liquida apuestas ni toca `bets`/`bankroll_state`.

## Datos privados, licencias y atribución

- **Fuera de Git:** `.env` (solo se publica `.env.example` con placeholders),
  `data/` (SQLite, backups, cachés), `test_tmp/`, logs, evidencia cruda,
  copias consistentes de evaluación, ledgers/registros privados, respaldos y
  configuración personal de herramientas. `.gitignore` excluye `.env`, `data/`,
  logs, SQLite, cachés y artefactos temporales; la evidencia, copias y ledgers
  privados se mantienen fuera del índice y no se stagean, y `.gitignore` no se
  usa para ocultar código o recursos necesarios.
- **Evidencia local:** los informes históricos pueden citar rutas
  `docs/evidence/...` de auditorías locales de staging; esa carpeta no forma
  parte del repositorio público y no es necesaria para instalar, ejecutar ni
  probar la aplicación. Los ejemplos públicos usan marcadores sanitizados en
  [docs/EJEMPLOS_SANITIZADOS.md](docs/EJEMPLOS_SANITIZADOS.md).
- **Datos de prueba:** las pruebas usan SQLite temporal y proveedores
  simulados; los fixtures incluidos son ejemplos públicos o sintéticos sin
  credenciales ni historial personal. Nunca pegues tokens reales en URLs,
  logs, capturas o evidencia.
- **Licencia del código:** el código propio se publica con fines de revisión y
  experimentación, sin una licencia de código abierto explícita ni garantía de
  idoneidad para apuestas reales; si necesitas reutilizarlo, contacta al
  titular del repositorio. No se añadió una licencia nueva en esta
  actualización. Las dependencias Python se rigen por sus propias licencias.
- **Fuente local:** Plus Jakarta Sans se distribuye bajo SIL Open Font License
  1.1; el texto completo está en
  [api/static/fonts/PlusJakartaSans-OFL.txt](api/static/fonts/PlusJakartaSans-OFL.txt).
  No se cargan fuentes desde CDN.

## Verificación y pruebas

`requirements.txt` contiene las dependencias de ejecución; para ejecutar las
pruebas instala también `requirements-dev.txt` (que añade `pytest==9.2.0`).

Comandos ejecutados en el entorno de desarrollo (Python 3.12.3, WSL Ubuntu
24.04; Windows con Node.js y Microsoft Edge headless para E2E):

```bash
# Suite Python completa (499 pruebas en el entorno de desarrollo; 1 warning
# esperado de dependencia Starlette/httpx). En un clon limpio sin la copia
# privada del baseline, las 4 pruebas que la requieren se omiten explícitamente.
python -m pytest -o addopts="" -q --no-header

# Pruebas puras/UI/E2E JavaScript (cada archivo debe salir con código 0)
node tests/slate_logic.test.cjs
node tests/theme_ux.test.cjs
node tests/typography_ux.test.cjs
node tests/pick_schedule.test.cjs
node tests/observability_ux.test.cjs
node tests/phase17_ui_e2e.test.cjs
node tests/phase18_ui_e2e.test.cjs
node tests/phase19_ui_e2e.test.cjs
node tests/market_selection_ui.test.cjs
node tests/layout_e2e.test.cjs
```

Las pruebas usan SQLite temporal y proveedores simulados; no registran apuestas
ficticias en una base real, no liquidan históricos y no necesitan credenciales
reales. Las pruebas E2E de navegador requieren Microsoft Edge en Windows y
levantan un servidor local temporal con datos simulados; las pruebas puras de
lógica JS requieren solo Node.js. Para una instalación limpia, crea un
virtualenv nuevo, instala `requirements.txt`/`requirements-dev.txt` y usa
`DB_PATH`, `HOME` y `TMPDIR` temporales; el archivo publicado no incluye `.env`,
SQLite ni evidencia del entorno de desarrollo.

Nota sobre el warning conocido: la suite emite un `StarletteDeprecationWarning`
al importar `fastapi/testclient.py` porque Starlette intenta `import httpx2` y,
si no está instalado, cae a `httpx` desde `starlette/testclient.py`. Es un aviso
de deprecación del cliente síncrono de pruebas; no afecta a la API en ejecución
ni al modelo, se deja visible y no se silencia. Las pruebas que validan una
copia local privada del baseline (`data/backups/baseline-20261216T005559Z.sqlite`,
no incluida en el repositorio) se omiten automáticamente y de forma explícita
cuando esa copia no existe, como ocurre en un clon limpio.

La suite de pruebas y la documentación describen el comportamiento esperado,
pero no constituyen una garantía de disponibilidad de proveedores externos ni
de resultados económicos.

## Estado de las últimas fases completadas

El checkout integra el trabajo acumulado de Fases 1–19 sobre la base
experimental 4.3.0, sin afirmar que exista un experimento prospectivo activo:

- **Fases 1–12 (base):** esquema SQLite/snapshots inmutables, trial y baseline,
  validación/backtest, calibración, identidad/linaje, preflight, auditoría de
  dashboard y cierre del trial legacy sin identidad.
- **Fase 13:** identidad jugador–equipo–partido con evidencia temporal exacta,
  semántica temporal R8, M0/deduplicación de ofertas e invalidaciones
  auditables.
- **Fase 14:** compatibilidad de baseline/rebaseline y replay determinista
  offline desde snapshots congelados.
- **Fase 15:** procedencia durable de poblaciones (`population_provenance_v1`),
  observabilidad, disponibilidad R7 por evento y preservación de conflictos.
- **Fase 16:** linaje durable de observaciones y replay conjunto de
  aceptados/rechazados; los lotes históricos sin manifiesto quedan
  `reconstruction_limited`.
- **Fase 17:** alcance de jornada `today`/`tomorrow` (`America/Bogota`) y
  seguimiento live provisional acotado por pestaña visible, separado de R8.
- **Fase 18:** filtros de calidad/estado/agrupación/orden en Picks, banner
  diagnóstico y seguimiento local con lenguaje y colores semánticos.
- **Fase 19:** selección estadística automatizada por mercado (política v2 con
  contrastes con/sin M0, cobertura cruzada, ledger v2 separado), ficha del
  modelo servido, guía de reevaluación y wrapper offline resultados → copia
  consistente → evaluación → informe. Resultado real de Fase 19: 404
  oportunidades canónicas, 45 con M0, 0 resultados R8, 1 jornada y
  `evidencia_insuficiente` en los 8 mercados; sin holdout consultado.

Las propuestas futuras (por ejemplo, el próximo experimento prospectivo) están
en [docs/NEXT_EXPERIMENT_PROTOCOL.md](docs/NEXT_EXPERIMENT_PROTOCOL.md) y no se
presentan como funcionalidades activas.

## Documentación adicional

- [GUIA_4.3.md](GUIA_4.3.md): guía de uso, estados, límites y verificación.
- [docs/EJEMPLOS_SANITIZADOS.md](docs/EJEMPLOS_SANITIZADOS.md): ejemplos de
  respuestas y comandos con marcadores seguros (sin tokens ni datos privados).
- [docs/METODOLOGIA_SELECCION.md](docs/METODOLOGIA_SELECCION.md): selección
  automática por mercado, política v2, artefactos y límites.
- [docs/FICHA_MODELO_SERVIDO.md](docs/FICHA_MODELO_SERVIDO.md): ficha del
  modelo servido por mercado, fórmula de mezcla, M0, pesos y tope `_stat_weight`.
- [docs/REVALUACION_DIAGNOSTICA.md](docs/REVALUACION_DIAGNOSTICA.md):
  resultados diagnósticos, fingerprints anteriores, wrapper de reevaluación y
  contrato del informe.
- [docs/TYPOGRAPHY.md](docs/TYPOGRAPHY.md): decisión tipográfica y activos
  locales.
- [docs/ACTIVE_WEIGHTS_DECISION.md](docs/ACTIVE_WEIGHTS_DECISION.md):
  inspección de pesos y modelos sin promoción automática.
- [docs/NEXT_EXPERIMENT_PROTOCOL.md](docs/NEXT_EXPERIMENT_PROTOCOL.md):
  protocolo preregistrado para un próximo experimento no iniciado.
- [docs/PREFLIGHT_ACTIVATION.md](docs/PREFLIGHT_ACTIVATION.md): contrato de
  preflight de solo lectura y activación explícita.
- [docs/AUDIT_FASE6_FINDINGS.md](docs/AUDIT_FASE6_FINDINGS.md): hallazgos de
  auditoría sobre preparación prospectiva, linaje y variables.
- [docs/NOTAS_CORRECCION_FASE19_B.md](docs/NOTAS_CORRECCION_FASE19_B.md):
  correcciones documentales del motor/ancla unilateral y `payload_contract_v2`.
- [docs/FINGERPRINT_Y_OPERACION.md](docs/FINGERPRINT_Y_OPERACION.md): listas
  exactas de variables cubiertas/excluidas por el fingerprint y advertencia
  operativa.
- [docs/DAILY_RUNBOOK.md](docs/DAILY_RUNBOOK.md): runbook diario sanitizado
  (refresh, recolección/reevaluación con copia consistente y schedulers).
- [docs/PRE_FREEZE_CHECKLIST.md](docs/PRE_FREEZE_CHECKLIST.md): checklist
  previo al congelamiento/rebaseline/activación (no ejecutado aquí).
- [AUDIT_CONTEXT.md](AUDIT_CONTEXT.md) y [RESEARCH_MODELS_v4.2.md](RESEARCH_MODELS_v4.2.md):
  contexto histórico de auditoría e investigación.
