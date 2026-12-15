# Verificación de v4.1.1

Fecha: 2026-12-02, America/Bogota.

- 198 pruebas aprobadas en el entorno virtual independiente de v4.1.1.
- pip check: sin dependencias incompatibles.
- Python: sintaxis válida de los módulos. JavaScript: script del dashboard compilado con Node, sin errores de sintaxis.
- Arranque real con run_all.py --api-only en 127.0.0.1:18011: dashboard, Picks, Jornada e Insights devolvieron HTTP 200; cierre SIGTERM terminó con código 0.
- La API anterior siguió respondiendo como v4.1.0 en el puerto 8000.
- Migración mediante SQLite backup a una base independiente. Los snapshots de v4.0/v4.1 se bloquean por identidad hasta recalcularlos. No se editó la base de la instalación anterior.
- Integración sin red con una copia temporal de los snapshots del usuario: refresh correcto en 40.56 segundos; 30 predicciones inmutables guardadas; integrity_check = ok. Esas predicciones de prueba no se copiaron a la base preparada.
- Backtest diagnóstico sobre 4.447 predicciones: Brier 0.2452; baseline 0.2492; mejora relativa 1.61%; log-loss 0.6833. Usa líneas sintéticas y no demuestra rentabilidad ni desbloquea la validación prospectiva.
- Una advertencia de deprecación de FastAPI/Starlette TestClient sobre httpx; no produjo fallos. No se cambió el cliente HTTP en esta corrección.

El paquete excluye .env, bases SQLite, entornos virtuales, logs, caches y archivos temporales de pruebas. Telegram requiere credenciales válidas del usuario. La liquidación en papel es manual y debe cargarse una vez finalizado el partido.
