# Guía de uso — NBA Quant Bot 4.3 (experimental)

Esta versión es experimental. No hay evidencia suficiente de que supere a las
casas ni de que produzca ganancias. El bot no envía apuestas, no opera en casas
de apuestas, no cobra premios y no mueve dinero: solo analiza mercados,
mantiene un registro local y verifica resultados con fuentes independientes.

## Puesta en marcha

1. Instala las dependencias con `pip install -r requirements.txt` en un
   virtualenv propio y copia `.env.example` a `.env`.
2. Define un `API_TOKEN` local antes de usar rutas POST o exponer la API fuera
   de `127.0.0.1`. No publiques `.env` ni compartas su contenido.
3. Ejecuta `python run_all.py --api-only` y abre <http://127.0.0.1:8000>.
4. Conecta el token en el dashboard solo si vas a usar funciones privadas como
   el registro de apuestas o el seguimiento. El registro se guarda en la base
   SQLite configurada por `DB_PATH`.

El primer inicio no activa un experimento prospectivo. Reiniciar la API no
extiende ni reinicia la prueba. Para Telegram opcional, define
`TELEGRAM_BOT_TOKEN` y `TELEGRAM_CHAT_ID` válidos y ejecuta `python run_all.py`.
Mantén el equipo encendido y sin suspensión mientras esperas actualizaciones;
los logs locales quedan en `logs/` (excluido del repositorio).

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

- **Probabilidad estimada** es la probabilidad del modelo para la selección;
  **cuota** es el precio decimal; **mercado** es la probabilidad implícita.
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

## Colores y accesibilidad

El tema es oscuro, con Plus Jakarta Sans local y sin emojis usados como icono.
El verde se reserva para hechos favorables confirmados (acierto histórico
confirmado, apuesta ganada, ganancia realizada, fuente operativa/fresca); el
rojo señala fallos confirmados; push/VOID y desconocidos usan neutro con patrón
y texto; advertencias y revisión usan ámbar. Filtros, probabilidad, EV, Alpha y
ranking usan el acento cian/dorado. Cada estado conserva texto, icono o patrón y
etiquetas accesibles además del color.

## Laboratorio de selección por mercado (Fase 19)

Abre **Laboratorio de modelos** para ver, por cada mercado, qué distribución usa
hoy el bot, qué alternativas se compararon, la cobertura de datos (oportunidades
canónicas, M0 válido de dos lados, resultados R8 confirmados, exclusiones,
partidos y jornadas), la evidencia de mejora, la decisión automática y qué falta
para el siguiente paso. Las métricas y la metodología están en detalles
desplegables. El botón **Ejecutar evaluación** requiere el token local y solo
guarda un artefacto local en `data/market_evaluations` (ignorado por Git); no
modifica pesos, modelo servido, `active_weights`, trial, apuestas ni baseline.

La política conservadora `market_selection_policy_v2` separa la comparación
sin requisito M0 (calibración Platt sobre la probabilidad final emitida,
vigente vs componente estadístico y distribuciones crudas vs componente
estadístico, sobre oportunidades elegibles con resultado) de la comparación con
M0 y de la decisión de promoción sobre la intersección con M0 válido de dos
lados. Usa resultados R8 verificados, Brier pareado con bootstrap agrupado por
partido, Log Loss/ECE como seguridad, un único challenger por mercado y una
única consulta al holdout reservado con control de multiplicidad entre
mercados; el ledger v2 es separado del v1. Si no hay resultados suficientes
devuelve **Evidencia insuficiente** y conserva el modelo vigente; no inventa
ganador ni tablas. Las líneas sintéticas `.5` del backtest no participan en la
decisión. La cobertura muestra oportunidades canónicas, con/sin M0 válido,
resolución R8, pendientes, causas, partidos y jornadas.

Consulta [docs/METODOLOGIA_SELECCION.md](docs/METODOLOGIA_SELECCION.md),
[docs/FICHA_MODELO_SERVIDO.md](docs/FICHA_MODELO_SERVIDO.md) y
[docs/REVALUACION_DIAGNOSTICA.md](docs/REVALUACION_DIAGNOSTICA.md) para el
detalle completo, incluido el comando offline de reevaluación.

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

## Verificación

La suite Python requiere la dependencia de desarrollo
(`pip install -r requirements-dev.txt`) y se ejecuta con:

```bash
python -m pytest -o addopts="" -q --no-header
```

Las pruebas JavaScript/E2E se ejecutan con Node.js en Windows y Microsoft Edge
headless (`slate_logic.test.cjs`, `theme_ux.test.cjs`,
`typography_ux.test.cjs`, `pick_schedule.test.cjs`,
`observability_ux.test.cjs`, `market_selection_ui.test.cjs`,
`phase17_ui_e2e.test.cjs`, `phase18_ui_e2e.test.cjs`,
`phase19_ui_e2e.test.cjs` y `layout_e2e.test.cjs`). Usan SQLite temporal,
proveedores simulados y datos de ejemplo; no necesitan credenciales reales ni
registran apuestas ficticias en una base real. Consulta el
[README.md](README.md) para el detalle de comandos, instalación limpia y
documentación adicional.
