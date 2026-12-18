# NBA Quant Bot 4.3

Aplicación local y experimental para analizar mercados NBA, revisar señales con
incertidumbre explícita, registrar apuestas manuales y evaluar resultados con una
prueba prospectiva congelada de 14 días.

> **Estado experimental.** Esta versión no demuestra ventaja contra las casas ni
> promete rentabilidad. El registro y la liquidación local son herramientas de
> seguimiento: no envían apuestas, no operan en casas de apuestas, no cobran
> premios y no mueven dinero. Las decisiones y los pagos dependen de la casa y de
> la verificación oficial del operador.

## Contenido del repositorio

- API y dashboard local en FastAPI (`api/`), con tema oscuro, tipografía local
  Plus Jakarta Sans y estados accesibles que no dependen solo del color.
- Motor estadístico y de validación (`models/`), con distribución por mercado,
  bootstrap del margen, contracción por error estándar, tiers y auditoría de
  calibración.
- Recolección de cuotas y resultados (`collectors/`), disponibilidad por evento
  (R7) y confirmación final independiente con acuerdo NBA/ESPN (R8).
- Persistencia SQLite transaccional e idempotente (`storage/`) con snapshots
  inmutables, linaje, baseline congelado y archivo del trial legacy.
- Herramientas administrativas de solo lectura o ejecución explícita (`tools/`):
  preflight, replay offline, congelación de baseline, reporte prospectivo y
  migraciones de linaje.
- Pruebas Python, pruebas puras de lógica JavaScript y E2E de navegador con Edge
  headless (`tests/`).
- Documentación de método, protocolo, preflight y tipografía (`docs/`).
- `.env.example` con nombres y valores de ejemplo **sin credenciales reales**.

No se publican en este repositorio `.env` reales, bases SQLite, logs, evidencia
cruda de staging, exportaciones de conversaciones ni registros personales de
apuestas. Esos artefactos son locales y están excluidos por `.gitignore`.

## Instalación local

Requiere Python 3.11 o posterior (probado con Python 3.12.3).

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
# Para ejecutar la suite de pruebas, instala también la dependencia de desarrollo:
pip install -r requirements-dev.txt
cp .env.example .env
```

Edita `.env` solo en tu máquina. No lo subas al repositorio ni compartas su
contenido. El archivo de ejemplo usa valores vacíos o de relleno para
`API_TOKEN`, `ODDS_API_KEY` y las variables de Telegram; debes definir tu propio
`API_TOKEN` antes de usar rutas POST o exponer la API fuera de `127.0.0.1`.

Arranque local solo API:

```bash
python run_all.py --api-only
```

Abre <http://127.0.0.1:8000>. El primer inicio crea el estado local de la prueba
y lo conserva al reiniciar; no activa un experimento prospectivo por sí solo.
Para Telegram, añade `TELEGRAM_BOT_TOKEN` y `TELEGRAM_CHAT_ID` válidos y ejecuta
`python run_all.py`.

La base SQLite se crea en `DB_PATH` (por defecto `data/nba_quant_v3.sqlite`).
Para una prueba aislada, usa un directorio temporal y un `DB_PATH` propio. La
API se detiene con `Ctrl+C`.

### Configuración y seguridad

- `config.py` lee `.env` del directorio de trabajo. Las variables secretas son
  `API_TOKEN`, `ODDS_API_KEY`, `TELEGRAM_BOT_TOKEN` y `TELEGRAM_CHAT_ID`.
- Las rutas privadas exigen `X-API-Token` o `Authorization: Bearer`; sin token
  responden `401`. No publiques la API en una interfaz pública sin token.
- En modo diagnóstico conviene `AUTO_REFRESH=false`,
  `ENABLE_AUTO_SETTLEMENT=false` y `ENABLE_CLOSING_SCHEDULER=false`; el
  refresco y el cierre automático no envían apuestas.
- `ALLOWED_HOSTS` limita los hosts aceptados por `TrustedHostMiddleware`.
- `TIMEZONE` define la jornada local usada por el alcance de análisis (por
  ejemplo `America/Bogota`).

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
jornada”, los conteos por Tier corresponden a la población filtrada (o se
identifican como totales) y “Mostrar más” pagina sobre la población filtrada.
Los filtros, la agrupación y el orden se conservan al refrescar o recargar.

### Definiciones clave

- **Probabilidad estimada**: probabilidad del modelo para la selección, antes
  de la cuota. **Cuota** es el precio decimal de la casa. **Mercado** es la
  probabilidad implícita del precio.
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
dashboard y en [GUIA_4.3.md](GUIA_4.3.md) y
[docs/EJEMPLOS_SANITIZADOS.md](docs/EJEMPLOS_SANITIZADOS.md).

### Banner de estado y modo diagnóstico

Cuando el trial no está activado, el banner principal muestra exactamente:

> Modo diagnóstico: puedes explorar las señales. La evaluación de 14 días aún no ha comenzado.

El panel desplegable “Ver detalles de estado” conserva el estado legacy, el
preflight, el fingerprint, el baseline (incluida la incompatibilidad por
`baseline_fingerprint_mismatch`) y los motivos de pausa. Los errores de fuentes
o linaje se muestran por separado en alertas propias, no se ocultan dentro del
banner ni se convierten en texto tranquilizador.

## Selección estadística automatizada por mercado (Fase 19)

El **Laboratorio de modelos** compara automáticamente, por cada mercado, el
modelo vigente con alternativas sencillas (Poisson, Binomial negativa, Normal
truncada, Gamma-Poisson, calibración Platt cuando hay datos suficientes y la
referencia de mercado M0 de dos lados) sobre oportunidades canónicas emitidas
con líneas/cuotas reales, linaje pre-emisión y resultados R8 verificados. No
usa líneas sintéticas para decidir ni exige que el usuario elija distribución
o pesos.

- La probabilidad vigente evaluada es `predictions.p_model` registrada al
  emitir. El laboratorio antiguo basado en `model_lab` queda como aproximación
  histórica (evaluaba `p_over` con líneas sintéticas `.5`, sin mezcla de
  mercado) y la interfaz ya no lo presenta como si fuera el modelo servido.
- La política vigente `market_selection_policy_v2` (sustituye a v1, cuyo
  artefacto y hash se conservan) separa dos contrastes con la misma población
  para todos sus participantes: (a) sin requisito M0 sobre oportunidades
  canónicas elegibles con resultado (calibración Platt sobre `p_model`,
  vigente vs componente estadístico y distribuciones crudas vs componente
  estadístico) y (b) con M0 sobre la intersección con M0 válido de dos lados
  (referencia M0 y challengers de distribución mezclados con `stat_weight`
  congelado). Es conservadora y está congelada antes del holdout: split
  cronológico train/validación/holdout, Brier pareado como métrica primaria con
  bootstrap agrupado por partido, Log Loss/ECE como seguridad, un único
  challenger por mercado y Bonferroni entre los 8 mercados en el holdout. El
  holdout se consulta una vez y queda registrado en un ledger v2 separado
  (`holdout_ledger_v2.json`; el ledger v1 no se sobrescribe); si no hay
  resultados R8 suficientes se responde `evidencia_insuficiente` y se conserva
  el modelo vigente.
- Las decisiones posibles por mercado son: conservar el vigente, candidato
  superior en validación pendiente de confirmación, candidato confirmado en
  evaluación reservada elegible para promoción, evidencia insuficiente o
  comparación inválida por calidad/linaje. Una confirmación solo registra una
  propuesta local separada: no cambia pesos, modelo servido, `active_weights`,
  trial, apuestas ni baseline.
- El evaluador abre la base en solo lectura y la ejecución real debe hacerse
  sobre una copia consistente creada con la API de backup de SQLite. El
  fingerprint del modelo servido y el SHA del evaluador se registran por
  separado; la evaluación no modifica `models/`, `collectors/`, `utils/` ni
  `config.py` y no altera exclusiones de fingerprint.
- En la copia consistente de Fase 19 (staging, 2026-12-18) la cobertura fue:
  1.515 filas crudas del fingerprint vigente, 404 oportunidades canónicas,
  45 con M0 válido de dos lados, 359 sin M0 válido, 0 resultados R8
  confirmados, 404 pendientes (45 con M0), 1 jornada y los 12 partidos
  distintos del día; los 8 mercados devolvieron `evidencia_insuficiente` y no
  se consultó holdout. v2 conserva la misma decisión y añade la tabla cruzada
  resolución×M0 y los contrastes sin M0 separados. Se documenta como hallazgo
  de motor servido (sin corregirlo en esta fase) que `_stat_weight` aplica un
  tope efectivo de 0.25 que deja sin efecto práctico parte de
  `MARKET_STAT_WEIGHTS`/`MAX_STAT_WEIGHT`; cualquier corrección aislada
  requerirá fingerprint, trial y evaluación propios.
- La ficha del modelo servido y la preparación de resultados/reevaluación están
  en [docs/FICHA_MODELO_SERVIDO.md](docs/FICHA_MODELO_SERVIDO.md) y
  [docs/REVALUACION_DIAGNOSTICA.md](docs/REVALUACION_DIAGNOSTICA.md): el
  wrapper `tools/run_diagnostic_reevaluation.py` resuelve sólo la población
  diagnóstica seleccionada, crea una copia consistente nueva, evalúa sobre
  ella y genera cobertura+informe, sin liquidar apuestas ni activar trial.

Metodología completa, definiciones, parámetros, artefactos y límites:
[docs/METODOLOGIA_SELECCION.md](docs/METODOLOGIA_SELECCION.md). Comando local
(escribiendo solo artefactos locales ignorados por Git):

```bash
python tools/market_selection.py --db data/nba_quant_v3.sqlite --output-dir data/market_evaluations
python tools/run_diagnostic_reevaluation.py --db data/nba_quant_v3.sqlite --output-dir data/market_evaluations --population diagnostic --match-days YYYY-MM-DD
```

## Prueba prospectiva, baseline y límites

- **No activación implícita.** Arrancar la API, refrescar cuotas, abrir el
  dashboard o ejecutar schedulers no inicia un experimento. La activación exige
  un comando administrativo explícito después de un preflight `READY` con
  proveedores verificados en vivo y baseline compatible. El trial de staging
  usado durante el desarrollo quedó `closed` / `not_activated`, con
  `experiment_id=null`; no se rebaselineó el baseline congelado.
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

## Verificación y pruebas

`requirements.txt` contiene las dependencias de ejecución; para ejecutar las
pruebas instala también `requirements-dev.txt` (que añade `pytest==9.2.0`).

Comandos ejecutados en el entorno de desarrollo (Python 3.12.3, WSL Ubuntu
24.04; Windows con Node.js y Microsoft Edge headless para E2E):

```bash
# Suite Python completa (499 pruebas en el entorno de desarrollo; 1 warning
# esperado de dependencia Starlette/httpx). En un clon limpio sin la copia
# privada del baseline, las 4 pruebas que la requieren se omiten automáticamente.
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
levantan un servidor local temporal con datos simulados. La verificación de
esta entrega se realizó además contra una instalación de staging aislada en
`http://127.0.0.1:8030/`, sin activar el trial ni tocar la instalación histórica
protegida. Para una instalación limpia, crea un virtualenv nuevo, instala
`requirements.txt` (y `requirements-dev.txt` si vas a ejecutar las pruebas) y usa
un `DB_PATH`, `HOME` y `TMPDIR` temporales; la instalación limpia se verificó
desde un archivo del commit publicado con un virtualenv nuevo y sin `.env`,
bases SQLite ni evidencia del entorno de desarrollo.

Nota sobre el warning conocido: la suite emite un `StarletteDeprecationWarning`
al importar `fastapi/testclient.py` porque Starlette intenta `import httpx2` y,
si no está instalado, cae a `httpx` desde `starlette/testclient.py`. Es un aviso
de deprecación del cliente síncrono de pruebas; no afecta a la API en ejecución
ni al modelo, se deja visible y no se silencia. Las pruebas que validan una
copia local privada del baseline (`data/backups/baseline-20261216T005559Z.sqlite`,
no incluida en el repositorio) se omiten automáticamente cuando esa copia no
existe, como ocurre en un clon limpio.

La suite de pruebas y la documentación describen el comportamiento esperado,
pero no constituyen una garantía de disponibilidad de proveedores externos ni
de resultados económicos.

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
- [AUDIT_CONTEXT.md](AUDIT_CONTEXT.md) y [RESEARCH_MODELS_v4.2.md](RESEARCH_MODELS_v4.2.md):
  contexto histórico de auditoría e investigación.

## Licencia y activos de terceros

El código propio se publica con fines de revisión y experimentación, sin una
licencia de código abierto explícita ni garantía de idoneidad para apuestas
reales; si necesitas reutilizarlo, contacta al titular del repositorio. Las
dependencias Python se rigen por sus propias licencias (consulta
`requirements.txt` y los metadatos de cada paquete). La fuente local Plus Jakarta
Sans se distribuye bajo la SIL Open Font License 1.1; el texto completo está en
[api/static/fonts/PlusJakartaSans-OFL.txt](api/static/fonts/PlusJakartaSans-OFL.txt).
Los fixtures de pruebas incluidos son ejemplos públicos o sintéticos usados solo
para validar el código; no contienen credenciales ni historial personal.
