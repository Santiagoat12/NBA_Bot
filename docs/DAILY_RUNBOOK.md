# Runbook diario (sanitizado)

Este runbook es operativo y no se ejecutó durante el cierre B. Sustituye las
rutas entre `<>` por las de tu equipo; no pegues tokens en URLs, logs, capturas
ni documentos. Los comandos PowerShell usan `wsl.exe -d Ubuntu-24.04`; para
lógica compleja guarda los pasos en un `.sh` con finales de línea **LF** y
ejecútalo con `bash` (evita CRLF en scripts WSL).

Variables de ejemplo (PowerShell):

```powershell
$CheckoutWin  = "C:\<ruta>\NBA_Bot_Harness\nba-quant-bot-v4.3.0"
$CheckoutWsl  = "/mnt/c/<ruta>/NBA_Bot_Harness/nba-quant-bot-v4.3.0"
$Python       = "/ruta/al/venv/bin/python"   # venv propio, nunca el de la instalación histórica
$ApiBase      = "http://127.0.0.1:8000"     # usa el host/puerto de tu .env local (p. ej. 8030 en staging)
```

## 1. Refresh antes de la primera hora de inicio

1. Comprueba la hora local de la jornada (`TIMEZONE`, por defecto
   `America/Bogota`) y la hora del primer `start_time` de los eventos; ejecuta
   el refresh **antes** de que empiece el primer partido.
2. Arranca la API local si no está activa (en una terminal dedicada, sin
   exponerla fuera de `127.0.0.1`):

```powershell
wsl.exe -d Ubuntu-24.04 -- bash -lc "cd '$CheckoutWsl' && exec '$Python' run_all.py --api-only"
```

3. Lanza el refresh de la jornada con el token leído localmente sin imprimirlo.
   Para evitar comillas anidadas frágiles, guarda un script `.sh` con finales
   **LF** en tu checkout (por ejemplo `run_refresh_today.sh`):

```bash
#!/usr/bin/env bash
set -euo pipefail
cd "$1"
set -a
. ./.env
set +a
curl -sS -X POST \
  -H "X-API-Token: ${API_TOKEN:?falta API_TOKEN}" \
  "$2/api/nba/refresh?refresh_stats=false&scope_day=today"
unset API_TOKEN
```

   y ejecútalo desde PowerShell (no imprime el token; no uses `echo` ni
   `Write-Host` con valores de `.env`):

```powershell
wsl.exe -d Ubuntu-24.04 -- bash "$CheckoutWsl/run_refresh_today.sh" "$CheckoutWsl" "$ApiBase"
```

4. Consulta el estado hasta que `running=false` (sin token; este GET es
   público local):

```powershell
wsl.exe -d Ubuntu-24.04 -- bash -lc "curl -sS '$ApiBase/api/nba/refresh/status'"
```

No actives trial ni cambies pesos durante el día. El snapshot de picks caduca
según `PICKS_MAX_AGE_MIN` (30 min por defecto); refresca antes de revisar la
jornada o de cerrar una sesión de análisis. Para revisar el estado del trial
(cerrado/no activado) usa `curl -sS "$ApiBase/api/trial"`; no ejecutes
`--activate` ni rebaseline sin el procedimiento explícito de
`docs/PRE_FREEZE_CHECKLIST.md`.

## 2. Recolección de resultados y reevaluación cuando los partidos terminen

Espera a que los partidos hayan finalizado **realmente** y a que exista
evidencia final independiente NBA + ESPN disponible; no asumas una hora de
finalización ni fuerces resultados por tiempo transcurrido. El wrapper
offline existente persiste solo la evidencia/resultados R8 seleccionados de
forma idempotente (no liquida apuestas ni toca trial/modelo), crea una **copia
consistente nueva** con la API de backup de SQLite y metadatos, evalúa la
copia en modo read-only (política v3 exploratoria; holdout no consultado ni
evaluado) y escribe el informe en
`data/market_evaluations/reports/latest.md`.

```powershell
wsl.exe -d Ubuntu-24.04 -- bash -lc "cd '$CheckoutWsl' && '$Python' tools/run_diagnostic_reevaluation.py --db data/nba_quant_v3.sqlite --output-dir data/market_evaluations --population diagnostic --match-days YYYY-MM-DD"
```

- Sustituye `YYYY-MM-DD` por la jornada real (o una lista separada por comas;
  omitir `--match-days` usa la ventana de 30 días).
- Si la reevaluación debe usar la identidad/configuración de otro runtime
  verificado (por ejemplo emisiones antiguas), añade
  `--runtime-root /ruta/al/runtime` al comando, ejecutando desde la raíz del
  runtime que produjo las emisiones (su `.env`/config/configuración efectiva).
- Revisa primero la tabla de cobertura del informe (oportunidades canónicas,
  con/sin M0, R8 confirmados, pendientes, causas, partidos y jornadas) antes de
  cualquier métrica. Si no hay resultados confirmados suficientes la salida es
  `evidencia_insuficiente`; no se fabrican métricas ni se consulta el holdout.
- No ejecutes el wrapper en paralelo con un refresh de la misma base; espera a
  que el refresh termine para obtener una copia consistente.

Para lógica compleja (por ejemplo un script que elija jornada y valide
existencia de archivos), crea un archivo `run_eval.sh` con finales LF:

```bash
#!/usr/bin/env bash
set -euo pipefail
cd "$1"
"$2" tools/run_diagnostic_reevaluation.py \
  --db data/nba_quant_v3.sqlite \
  --output-dir data/market_evaluations \
  --population diagnostic --match-days "$3"
```

y ejecútalo desde PowerShell con
`wsl.exe -d Ubuntu-24.04 -- bash "$CheckoutWsl/run_eval.sh" "$CheckoutWsl" "$Python" YYYY-MM-DD`.

## 3. Alternativa con schedulers existentes (sin activarlos aquí)

Los schedulers son tareas de la API (`api/server.py::lifespan`). En
`.env.example` y en los defaults actuales quedan **desactivados** (`false`);
este documento no los activa ni modifica ningún `.env`. Si en el futuro un
operador decide activarlos explícitamente, sus efectos son:

- **`AUTO_REFRESH=true`**: refresco inicial al arrancar si el snapshot de picks
  falta/caduca o faltan game logs, y luego refresco periódico cada
  `REFRESH_INTERVAL_MIN` minutos (reducido a <=300 s si un partido empieza en
  los próximos 90 min), acotado a la jornada activa. Escribe snapshots de
  entradas (`colombia_raw`, `colombia_input`, `player_stats`, `team_metrics`,
  `player_std`, `injuries`, `b2b`, `analysis_context`, `nba_schedule` si
  aplica), `picks`/`analysis_run_manifest`, y filas append-only de
  `predictions`, `prediction_observations`, `prediction_lineage` y
  `lineage_provenance`. Implica carga de red/CPU/scrapers y escritura continua
  en la SQLite; puede hacer que las pruebas de snapshot caduquen o cambien el
  contenido mientras trabajas.
- **`ENABLE_AUTO_SETTLEMENT=true`**: ejecuta `run_settlement` en bucle cada
  `SETTLEMENT_POLL_SECONDS`. Consulta proveedores para candidatos a resultado,
  escribe `result_evidence`/`result_raw_evidence` (append-only),
  `result_games`, `prediction_results`, `prediction_observation_results` y el
  snapshot `settlement_run`; si un partido tiene final R8 confirmado por
  acuerdo independiente NBA+ESPN, puede **liquidar apuestas registradas
  compatibles** `tracking_scope=local_tracking_v1`, `compatibility_status=compatible`,
  `auto_settle=1` y `PENDING` (actualizando `bets`, `settlement_audit` y
  `bankroll_state`/saldo local). Los registros históricos `legacy_imported` /
  no compatibles quedan fuera de la liquidación automática; repetir la consulta
  es idempotente y no duplica abonos. DNP/lesión y contratos ambiguos quedan en
  revisión; nunca liquida por tiempo transcurrido ni envía apuestas/mueve
  dinero real.
- **`ENABLE_CLOSING_SCHEDULER=true`**: captura cuotas de cierre por casa en la
  ventana `CLOSING_LOOKAHEAD_MIN` minutos antes del inicio, cada
  `CLOSING_POLL_SECONDS`; escribe la tabla `closing_lines` (upsert por
  contrato/hora de captura) y realiza consultas a scrapers. No liquida apuestas
  ni envía recomendaciones.

No actives ningún scheduler como parte de este cierre. En staging los tres
deben permanecer en `false` y el trial/baseline no se tocan.
