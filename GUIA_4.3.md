# Guía de uso — NBA Quant Bot 4.3 (experimental)

Esta versión es experimental. No hay evidencia suficiente de que supere a las
casas ni de que produzca ganancias. El bot no envía apuestas, no opera en casas
de apuestas, no cobra premios y no mueve dinero: solo analiza mercados,
mantiene un registro local y verifica resultados con fuentes independientes.

**Estado actual:** el trial de staging usado durante el desarrollo quedó
`closed` / `not_activated` (`experiment_id=null`), el baseline 1874 sigue
incompatible por cambio de fingerprint y no hay un experimento prospectivo
activo. El laboratorio de selección por mercado usa la política congelada v2;
en la copia consistente de Fase 19 los 8 mercados devolvieron
`evidencia_insuficiente` (0 resultados R8 confirmados) y no se consultó holdout.

## Puesta en marcha

1. Crea un virtualenv propio e instala las dependencias:
   `python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt`.
   Para ejecutar pruebas añade `pip install -r requirements-dev.txt`.
2. Copia `.env.example` a `.env` (`cp .env.example .env`) y edítalo solo en tu
   máquina. El ejemplo usa valores seguros de exploración local
   (`AUTO_REFRESH=false`, `ENABLE_AUTO_SETTLEMENT=false`,
   `ENABLE_CLOSING_SCHEDULER=false`) y secretos vacíos/placeholder.
3. Define un `API_TOKEN` local antes de usar rutas POST o exponer la API fuera
   de `127.0.0.1`. No publiques `.env` ni compartas su contenido. Para Telegram
   opcional define `TELEGRAM_BOT_TOKEN` y `TELEGRAM_CHAT_ID` válidos.
4. Ejecuta `python run_all.py --api-only` y abre <http://127.0.0.1:8000>. Sin
   token de Telegram, `python run_all.py` también inicia solo la API.
5. El primer inicio crea la SQLite local en `DB_PATH` (por defecto
   `data/nba_quant_v3.sqlite`); no activa un experimento prospectivo.
   Reiniciar la API no extiende ni reinicia la prueba. Los logs locales quedan
   en `logs/` (excluido del repositorio).

Para una instalación o prueba aislada usa un directorio temporal con
`DB_PATH` propio y no copies `.env`, bases SQLite ni respaldos de otro entorno.
No hay archivos privados necesarios para instalar, ejecutar o probar el
proyecto; las pruebas que validan una copia privada del baseline se omiten
explícitamente si esa copia no existe.

## Uso y estados de las señales

1. Revisa **Inicio de la prueba**, **Jornada (Horario)**, **Análisis / Insights**
   y **Picks del modelo**.
2. En Picks, combina los filtros de **Calidad de la señal** (`Todas`, `Cumplen
   criterio`, `Dentro del ruido`, `Requieren revisión`), **Estado operativo**
   (`Modo diagnóstico`, `Recomendación habilitada`, `Bloqueada`), **Agrupación**
   (`Tier` o `Partido y horario`) y **Ordenamiento** explícito. El contador
   indica “Mostrando X de Y señales de la jornada”; “Mostrar más” pagina sobre
   la población filtrada y los filtros se conservan al refrescar.
3. Comprueba manualmente cuota, mercado, disponibilidad y reglas de la casa. Un
   pick en **Modo diagnóstico** no es una recomendación operativa: con el trial
   sin activar, el stake operativo permitido es **$0 COP** y el tamaño teórico de
   simulación es solo una cantidad de estudio.
4. Si registras una apuesta que ya realizaste, guarda la cuota realmente tomada.
   El **cierre automático** solo está disponible para registros nuevos
   compatibles (`local_tracking_v1`, `auto_settle=1`) y actualiza el saldo local;
   los registros históricos importados quedan fuera de la liquidación automática.
5. Revisa los casos pendientes o ambiguos antes de considerar definitivo el
   saldo. Un registro local no sustituye la confirmación oficial de la casa.

## Cómo interpretar las métricas

- **Probabilidad estimada** es la probabilidad del modelo para la selección
  (condicional a no-push); **cuota** es el precio decimal; **mercado** es la
  probabilidad implícita.
- **EV** es el valor esperado por unidad apostada:
  `EV = (1 - p_push) × (p_final × cuota - 1)`. **EV\*** resta al EV
  `0.50 × SE` y lo limita a cero; no es una ganancia garantizada.
- **SE** es el error estándar bootstrap del margen. “Dentro del ruido” indica
  `EV < k×SE` o `P05 ≤ 0`; “Requieren revisión” indica bloqueos de contexto,
  mercado o disponibilidad.
- **Alpha** es un score heurístico de 0 a 100 (no una probabilidad de acierto).
  **Tier A/B/C** agrupa umbrales de probabilidad, cuota y EV; un Tier alto no es
  prueba de seguridad ni recomendación operativa.
- **Acierto histórico** significa que el jugador superó la línea mostrada en
  los últimos partidos de la muestra. No es una predicción emitida ni un
  historial prospectivo de apuestas. Las definiciones largas están en la ayuda
  desplegable del dashboard.

## Modelo servido frente a laboratorios

- **Modelo servido:** `predictions.p_model` es la probabilidad final
  condicional a no-push registrada al emitir, construida por
  `models/hybrid_engine.py`, `models/quant_v4.py` y `models/distributions.py` con
  líneas/cuotas reales y mezcla log-odds con el mercado Power no-vig. No hay
  calibración post-hoc aplicada en producción. La ficha completa está en
  [docs/FICHA_MODELO_SERVIDO.md](docs/FICHA_MODELO_SERVIDO.md).
- **Backtest y laboratorio antiguo:** `models/backtest.py` y
  `models/model_lab.py` usan líneas sintéticas `.5` y no mezclan mercado; son
  diagnóstico histórico de proyección/distribución, no prueba de superioridad
  frente al mercado ni ROI. El endpoint antiguo `/api/analytics/model-lab` queda
  marcado `deprecated_approximation=true`.
- **Laboratorio de selección por mercado (Fase 19):** `tools/market_selection.py`
  evalúa el modelo vigente y alternativas solo desde payload congelado, líneas
  reales, linaje pre-emisión y resultados R8 verificados. No cambia pesos,
  modelo servido, `active_weights`, trial ni baseline.

## Laboratorio de selección por mercado (Fase 19)

Abre **Laboratorio de modelos** para ver, por cada mercado, qué distribución usa
hoy el bot, qué alternativas se compararon, la cobertura de datos (oportunidades
canónicas, M0 válido de dos lados, resultados R8 confirmados, exclusiones,
partidos y jornadas), la evidencia de mejora, la decisión automática y qué falta
para el siguiente paso. Las métricas y la metodología están en detalles
desplegables. El botón **Ejecutar evaluación** requiere el token local y solo
guarda un artefacto local en `data/market_evaluations` (ignorado por Git); no
modifica pesos, modelo servido, `active_weights`, trial, apuestas ni baseline.

La política congelada `market_selection_policy_v3` es **exploratoria de
desarrollo** y separa la comparación sin requisito M0 (calibración Platt sobre
la probabilidad final emitida, vigente vs componente estadístico y
distribuciones crudas vs componente estadístico, sobre oportunidades elegibles
con resultado) de la comparación con M0 sobre la intersección con M0 válido de
dos lados. Usa una partición cronológica compartida, resultados R8 verificados,
Brier pareado con bootstrap agrupado por partido, Log Loss/ECE como seguridad y
un único challenger por mercado; reporta contrastes sin M0 con y sin filas
unilaterales. El desempeño del holdout está cerrado en este bloque (no se
calcula ni muestra ninguna métrica de holdout, no se consulta ni se escribe
ledger) y no se produce confirmación ni propuesta: el protocolo confirmatorio
queda preparado y bloqueado hasta una simulación de suficiencia, rebaseline y
activación explícitos. Si no hay resultados suficientes devuelve **Evidencia
insuficiente** y conserva el modelo vigente; no inventa ganador ni tablas. Las
líneas sintéticas `.5` del backtest no participan en la decisión. La cobertura
muestra oportunidades canónicas, con/sin M0 válido, resolución R8, pendientes,
causas, partidos y jornadas.

### Comandos públicos de evaluación y reevaluación

Desde la raíz de un clon con su `.env` local:

```bash
# Evaluación read-only sobre una copia consistente existente.
python tools/market_selection.py \
  --db data/mi_copia_consistente.sqlite \
  --output-dir data/market_evaluations \
  --copy-metadata data/mi_copia_consistente.metadata.json \
  --bootstrap-samples 1000 --seed 430

# Reevaluación local de la población diagnóstica seleccionada:
# guarda resultados/evidencia seleccionados (idempotente), crea copia
# consistente nueva, evalúa sobre ella y genera informe. No liquida apuestas,
# no activa trial/schedulers ni modifica el modelo servido.
python tools/run_diagnostic_reevaluation.py \
  --db data/nba_quant_v3.sqlite \
  --output-dir data/market_evaluations \
  --population diagnostic \
  --match-days YYYY-MM-DD
```

`--match-days` puede omitirse (ventana de 30 días) o recibir una lista separada
por comas; `--runtime-root /ruta/a/un/runtime` es opcional si ejecutas el
wrapper del checkout contra otro runtime aislado con su propio `.env`/código
servido. Los informes quedan en `data/market_evaluations/reports/latest.md`.
Consulta [docs/METODOLOGIA_SELECCION.md](docs/METODOLOGIA_SELECCION.md),
[docs/FICHA_MODELO_SERVIDO.md](docs/FICHA_MODELO_SERVIDO.md) y
[docs/REVALUACION_DIAGNOSTICA.md](docs/REVALUACION_DIAGNOSTICA.md) para el
detalle completo, incluidas escrituras autorizadas y límites.

## Seguimiento live provisional frente a resultados finales

- **Live provisional (navegador):** `/api/bets/live` consulta ESPN de forma
  provisional solo mientras “Mis apuestas” está visible y la pestaña no está
  oculta. El polling usa `setTimeout` recursivo, caché/backoff en servidor y
  estados “En vivo”, “Descanso” o “Final pendiente de confirmar”; nunca confirma
  R8, nunca liquida y no se mezcla con `result_games`/`result_evidence`.
- **Resultado final R8 (servidor):** solo se confirma con acuerdo independiente
  NBA (`stats.nba.com` V3) y ESPN en identidad, horario, marcador y boxscore.
  Un proveedor faltante queda `pending`; un desacuerdo `review`; una
  contradicción posterior a confirmación queda en `review` sin sobrescribir la
  evidencia confirmada. Nunca se confirma por tiempo transcurrido. DNP/lesión no
  es VOID automático; mercados o combinadas ambiguas quedan en revisión.
- **Disparo local:** `POST /api/settlement/check` protegido por token ejecuta la
  consulta en background del servidor; no requiere navegador abierto, pero sí
  API activa. Los schedulers `ENABLE_AUTO_SETTLEMENT`/`ENABLE_CLOSING_SCHEDULER`
  están en `false` en `.env.example`; actívalos solo de forma explícita.
- **Liquidación local:** solo aplica a registros nuevos `local_tracking_v1`
  compatibles con `auto_settle=1`; los históricos importados quedan fuera. El
  wrapper `run_diagnostic_reevaluation.py` no liquida apuestas ni toca
  `bets`/`bankroll_state`.

## Colores y accesibilidad

El tema es oscuro, con Plus Jakarta Sans local y sin emojis usados como icono.
El verde se reserva para hechos favorables confirmados (acierto histórico
confirmado, apuesta ganada, ganancia realizada, fuente operativa/fresca); el
rojo señala fallos confirmados; push/VOID y desconocidos usan neutro con patrón
y texto; advertencias y revisión usan ámbar. Filtros, probabilidad, EV, Alpha y
ranking usan el acento cian/dorado. Cada estado conserva texto, icono o patrón y
etiquetas accesibles además del color.

## Trial, preflight y baseline

- El banner principal muestra, cuando el trial no está activado: “Modo
  diagnóstico: puedes explorar las señales. La evaluación de 14 días aún no ha
  comenzado.”. El desplegable “Ver detalles de estado” conserva estado legacy,
  preflight, fingerprint, baseline y motivos de pausa; los errores de fuentes o
  linaje se muestran aparte.
- La activación de un experimento requiere decisión explícita y un preflight
  `READY` con proveedores verificados en vivo y baseline compatible. No se
  activa por arrancar la API, refrescar o abrir el dashboard.
- Un cambio de código o configuración puede dejar el baseline incompatible
  (`baseline_fingerprint_mismatch`). No se rebaselinea automáticamente.

## Límites conocidos

- La verificación final R8 exige acuerdo independiente entre NBA
  (`stats.nba.com` V3) y ESPN en identidad, horario, marcador y boxscore. Un
  proveedor faltante queda pendiente; un desacuerdo queda en revisión; nunca se
  confirma por tiempo transcurrido. Las reglas de cada casa para ausencias,
  anulaciones y mercados especiales prevalecen.
- R7 (`availability_both_teams_submitted_v1`): un equipo sin reporte oficial no
  se considera saludable y su partido se excluye con motivo explícito.
- DNP/lesión no es VOID automático; mercados o combinadas ambiguas quedan en
  revisión. Repetir una consulta no duplica evidencias ni abonos.
- Cuotas de un solo lado no habilitan una recomendación monetaria ni inventan un
  margen de la casa. Las combinadas permanecen desactivadas por defecto.
- Dos semanas pueden ser insuficientes para demostrar ventaja. El backtest
  histórico no equivale a ganancias realizables: las cuotas cambian, puede
  faltar liquidez y el precio registrado puede no estar disponible.
- Si el snapshot supera `PICKS_MAX_AGE_MIN` (30 minutos por defecto), los picks
  públicos quedan ocultos hasta actualizar; es comportamiento de seguridad de
  datos, no un fallo silencioso. Los errores de proveedor se muestran como
  diagnósticos separados y no se rellenan con señales fabricadas.
- El motor servido mantiene el tope efectivo `min(0.25, MAX_STAT_WEIGHT, w)` en
  `_stat_weight` (documentado, no corregido en esta actualización); los 889
  registros diagnósticos de fingerprints anteriores tienen comparabilidad
  indeterminada y no se reincorporan al análisis del vigente.

## Datos privados y licencias

No publiques `.env`, SQLite/WAL/SHM, logs, evidencia cruda, copias consistentes,
ledgers privados, respaldos ni registros personales de apuestas. Este
repositorio solo incluye `.env.example` con placeholders y fixtures
públicos/sintéticos. El código propio no tiene una licencia de código abierto
explícita; las dependencias conservan sus licencias y la fuente local Plus
Jakarta Sans se distribuye bajo SIL Open Font License 1.1 (texto en
[api/static/fonts/PlusJakartaSans-OFL.txt](api/static/fonts/PlusJakartaSans-OFL.txt)).
Consulta [README.md](README.md) para la política de datos privados y licencias.

## Verificación

La suite Python requiere la dependencia de desarrollo
(`pip install -r requirements-dev.txt`) y se ejecuta con:

```bash
python -m pytest -o addopts="" -q --no-header
```

En el entorno de desarrollo son 499 pruebas (1 warning conocido de
Starlette/httpx); en un clon limpio sin la copia privada del baseline, las 4
pruebas que la requieren se omiten explícitamente. Las pruebas
JavaScript/E2E se ejecutan con Node.js en Windows y Microsoft Edge headless
(`slate_logic.test.cjs`, `theme_ux.test.cjs`, `typography_ux.test.cjs`,
`pick_schedule.test.cjs`, `observability_ux.test.cjs`,
`market_selection_ui.test.cjs`, `phase17_ui_e2e.test.cjs`,
`phase18_ui_e2e.test.cjs`, `phase19_ui_e2e.test.cjs` y
`layout_e2e.test.cjs`). Usan SQLite temporal, proveedores simulados y datos de
ejemplo; no necesitan credenciales reales ni registran apuestas ficticias en
una base real. Consulta el [README.md](README.md) para instalación limpia,
estructura, comandos públicos y documentación adicional.
