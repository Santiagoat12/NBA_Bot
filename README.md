# NBA Quant Bot 4.3

Bot local para analizar mercados NBA, registrar apuestas manuales y evaluar resultados con una prueba prospectiva congelada de 14 días.

> **Estado:** experimental. Esta versión no demuestra una ventaja contra las casas ni promete rentabilidad. El registro y la liquidación automática son herramientas de seguimiento; no realizan apuestas ni cobran premios.

## Qué incluye

- Dashboard local en FastAPI con señales, cuotas, registro y evaluación.
- Modelo congelado durante 14 días para evitar reajustes después de conocer resultados.
- Validación temporal que separa pronósticos anteriores de resultados posteriores.
- Liquidación automática opcional para apuestas simples de partido completo, incluida prórroga.
- Verificación con NBA y respaldo ESPN; exige dos comprobaciones finales coincidentes.
- Estados explícitos para pendientes, ausencias, resultados ambiguos y correcciones.
- Registro SQLite transaccional e idempotente para evitar dobles liquidaciones.
- Protección de rutas privadas mediante `X-API-Token` o `Authorization: Bearer`.
- Telegram opcional; sin credenciales se inicia solo la API.

## Limitaciones conocidas

La fuente pública del calendario NBA puede responder `403` según la red. ESPN se usa como respaldo, pero ningún resultado se acepta cuando no se puede confirmar identidad, estado final y marcador. Las reglas de cada casa para ausencias, anulaciones y mercados especiales prevalecen sobre este registro.

La muestra de dos semanas puede ser demasiado pequeña para medir una ventaja real. El backtest histórico tampoco equivale a resultados ejecutables: las cuotas cambian, puede faltar liquidez y el precio registrado puede no estar disponible.

## Instalación local

Requiere Python 3.11 o posterior.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Configura `.env` solo en tu máquina. No lo subas al repositorio.

```bash
python -m pytest
python run_all.py --api-only
```

Abre <http://127.0.0.1:8000>. El primer inicio crea el período de prueba y lo conserva al reiniciar. La API se detiene con `Ctrl+C`.

Para Telegram, añade `TELEGRAM_BOT_TOKEN` y `TELEGRAM_CHAT_ID` válidos al `.env` y ejecuta `python run_all.py`.

## Flujo recomendado

1. Revisa **Inicio de la prueba** y las señales disponibles.
2. Comprueba manualmente cuota, mercado y reglas de la casa.
3. Registra la apuesta con la cuota que realmente tomaste.
4. Activa **cierre automático** solo en apuestas compatibles. Las apuestas migradas empiezan en modo manual.
5. Revisa los casos pendientes o ambiguos antes de considerar definitivo el saldo del registro.

El cierre automático actualiza el historial local. No pulsa botones en una casa, no mueve dinero y no sustituye la confirmación oficial del operador.

## Seguridad y datos

El repositorio contiene código, documentación, pruebas y `.env.example`. Credenciales, bases SQLite, logs, exportaciones y el historial personal quedan fuera mediante `.gitignore`. Cambia `API_TOKEN` antes de exponer la API fuera de `127.0.0.1`.

## Verificación

La versión auditada tiene 314 pruebas automatizadas aprobadas, incluidas liquidación, congelación, idempotencia, autenticación y respaldo ESPN. Consulta [AUDIT_CONTEXT.md](AUDIT_CONTEXT.md) y [GUIA_4.3.md](GUIA_4.3.md).

## Licencia

El proyecto es experimental y privado mientras se evalúa. Añade una licencia antes de redistribuirlo públicamente.
