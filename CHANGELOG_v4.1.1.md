# NBA Quant Bot v4.1.1 — Correcciones de auditoría

Fecha: 2026-12-02. Base: v4.1.0.

## Cambios

- Probabilidades de combinadas sobre conteos enteros: inclinación exponencial de pesos históricos, sin trasladar resultados a decimales. Las líneas .5 no tienen push. Mezcla de masas incondicionales antes de condicionar a no devolución.
- Vigencia común para Picks, Insights y Jornada; bloqueo de partidos iniciados y de snapshots de otro modelo o configuración. Identidad calculada con código y parámetros no secretos.
- Cartera de sencillas y combinadas con presupuesto compartido y exposición de sus jugadores y mercados. Las alternativas en papel siempre tienen stake cero y no consumen presupuesto. Combinadas con probabilidad de push se omiten hasta contar con un cálculo completo de liquidación por patas.
- Cierres por casa, jugador, lado y línea, actualizados durante la ventana previa al inicio y completados tras reinicios. Separación entre CLV de la misma casa y mejor precio disponible del mercado. Los cierres heredados sin procedencia verificable no desbloquean validación.
- Datos financieros eliminados recursivamente de respuestas públicas. El token permite recibir importes personalizados.
- Registro inmutable de señales publicadas, independiente de la retención de 30 snapshots. Vinculación de apuestas a la predicción original e idempotencia opcional por operation_id.
- Resultados en papel mediante POST /api/predictions/{id}/settle con actual_value entero, o formulario en Validación. Cada tarjeta muestra su ID. Requiere API_TOKEN y partido iniciado. El usuario debe comprobar que el partido terminó; no hay liquidación automática.
- Validación prospectiva del modelo actual: resultados distintos, mínimo 250 y 14 jornadas NBA; Brier y log-loss frente al mercado, ECE, intervalo bootstrap por jornada para la mejora Brier y retorno simulado a una unidad. Se exige mejora Brier con límite inferior positivo, menor log-loss, ECE no peor y retorno simulado positivo. Los mínimos CLV existentes también siguen vigentes, sin contar tickets repetidos del mismo resultado.
- Un backtest con líneas sintéticas nunca desbloquea la validación. Los registros manuales sin predicción vinculada conservan su contabilidad pero no cuentan como evidencia del modelo.
- El indicador favorable describe evidencia inicial y requiere revisión manual; no garantiza rentabilidad ni activa apuestas.
- Rechazo de importes no finitos, arranque que comprueba versión de la API y pruebas actualizadas.

## Actualizar en WSL

El ZIP contiene código y pruebas, sin claves ni datos personales.

```bash
cd ~/proyectos
unzip /mnt/c/Users/santi/Downloads/nba-quant-bot-v4.1.1.zip
cd nba-quant-bot-v4.1.1
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt pytest
python tools/upgrade_from.py ../nba-quant-bot-v4.1.0
pytest -q
```

El preparador usa SQLite backup, conserva el origen y genera una base independiente. Se niega a sobrescribir un destino ya preparado.

En la instalación preparada por Codex ya existen el entorno, .env y la copia de SQLite: no repetir el preparador. Detener v4.1.0 con Ctrl+C antes de usar su mismo puerto:

```bash
cd ~/proyectos/nba-quant-bot-v4.1.1
source .venv/bin/activate
python run_all.py
```

Los snapshots NBA vigentes se reutilizan; las señales heredadas se bloquean y AUTO_REFRESH genera otras con el motor actual. Si AUTO_REFRESH está desactivado, usar Actualizar con API_TOKEN.

Telegram conserva la configuración anterior. Si el token o chat ID no pasan validación, el arranque mantiene solamente la API; se necesitan credenciales válidas del usuario.
