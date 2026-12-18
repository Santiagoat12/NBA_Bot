# Ejemplos sanitizados de API y estados

Estos ejemplos son **ilustrativos y sanitizados**. No contienen credenciales,
datos personales, identificadores privados ni señales reales. Sustituye
`<tu-token-local>` por un valor de tu `.env` local solo en tu equipo; nunca
publiques ese valor ni lo pegues en URLs, logs o capturas.

## Salud y versión

```bash
curl -sS http://127.0.0.1:8000/health
```

Respuesta de ejemplo (valores recortados entre `<>`):

```json
{
  "status": "ok",
  "version": "4.3.0",
  "ui_version": "4.3.0+ui.<build-id-local>",
  "data_version": "<hash-local>",
  "refresh": {
    "running": false,
    "stage": "idle",
    "last_error": null
  }
}
```

## Estado del trial y baseline (solo lectura)

```bash
curl -sS http://127.0.0.1:8000/api/trial
```

Fragmento de ejemplo en modo diagnóstico no activado:

```json
{
  "state": "closed",
  "experimental_state": "not_activated",
  "experiment_id": null,
  "current_model_fingerprint": "<fingerprint-local>",
  "baseline": {
    "available": true,
    "snapshot_id": "<id-local>",
    "kind": "rebaseline_seed",
    "fingerprint": "<fingerprint-baseline>",
    "current_fingerprint": "<fingerprint-local>",
    "compatible": false,
    "mismatch_reasons": ["baseline_fingerprint_mismatch"],
    "backup_sha256_verified": null,
    "note": "Comprobacion de identidad/fingerprint en solo lectura; no verifica el hash del backup ni autoriza activacion."
  }
}
```

El banner correspondiente en el dashboard muestra exactamente:

> Modo diagnóstico: puedes explorar las señales. La evaluación de 14 días aún no ha comenzado.

El desplegable “Ver detalles de estado” conserva estado legacy, preflight,
fingerprint, baseline y motivos de pausa. Los errores de fuentes o linaje se
muestran como alertas separadas.

## Señal de ejemplo en modo diagnóstico

```bash
curl -sS \
  -H "X-API-Token: <tu-token-local>" \
  "http://127.0.0.1:8000/api/nba/picks?day=today"
```

Campos ilustrativos de un pick (no es una recomendación ni una señal real):

```json
{
  "player": "Jugador de ejemplo",
  "team": "TEA",
  "opponent": "TEB",
  "market_code": "player_points",
  "market_label": "Puntos",
  "side": "over",
  "line": 20.5,
  "odds": 1.85,
  "model_probability": 0.54,
  "market_probability": 0.5405,
  "ev_pct": 0.02,
  "ev_star_pct": 0.011,
  "se_pct": 0.028,
  "alpha_score": 48.0,
  "tier": "B",
  "needs_review": true,
  "bettable": false,
  "signal_status": "PAPER_SIGNAL",
  "units": 0.0,
  "stake_operational_cop": 0,
  "warnings": [
    "Prueba no iniciada, pausada o finalizada",
    "Señal dentro del ruido: EV < k×SE o intervalo bootstrap incluye cero"
  ]
}
```

En la interfaz, este pick se clasificaría probablemente como **Dentro del
ruido** en Calidad de la señal y **Bloqueada** o **Modo diagnóstico** en Estado
operativo, según la política y el contexto. Con el trial sin activar, el stake
operativo permitido es **$0 COP**; un tamaño teórico de simulación, si aparece,
se etiqueta como tal y no habilita apuestas. Las cifras de ejemplo no son una
probabilidad de acierto ni una promesa de ganancia.

## Pruebas locales de ejemplo

```bash
python -m pytest -o addopts="" -q --no-header
node tests/slate_logic.test.cjs
node tests/phase18_ui_e2e.test.cjs
```

Las pruebas E2E de navegador usan un servidor local temporal y datos simulados;
no escriben en la base real ni necesitan credenciales.
