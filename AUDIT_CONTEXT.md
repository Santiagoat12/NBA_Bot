# Contexto de auditoría — v4.2.4 en desarrollo

## Qué revisar

Aplicación local de análisis NBA con API FastAPI, dashboard, SQLite y cliente Telegram. El registro de apuestas es manual; el software no coloca apuestas en casas. Esta rama recoge el estado completo de trabajo, incluyendo cambios todavía pendientes de verificación visual final. No se afirma rentabilidad ni precisión prospectiva demostrada.

## Cambios recientes

- v4.2.4: las bajas triviales de banca (<18 min individuales o <12 min totales) ya no fuerzan revisión. Se detectan núcleo/estrellas OUT, titulares en banca en el último partido y se redistribuyen minutos/uso con afinidad posicional dentro del presupuesto de 240 min. El Over de un secundario beneficiado por bajas confirmadas clasifica con aviso explícito de ausentes; el Under del mismo contexto sigue bloqueado. Tope de ajuste ampliado a +22% solo con `role_elevation="high"`. Detalle en CHANGELOG_v4.2.4.md.
- v4.2.3: los props unilaterales con racha y proyección verificadas dejan de degradarse en bloque; la tolerancia de horarios sube a 20 minutos y un caché oficial `stale` de menos de 24 horas que coincide con ESPN queda como advertencia. Las closing lines se filtran fila a fila por hora de captura, `api_slate` conserva spread/total de respaldo por partido, y la migración `tools/upgrade_runtime.py` trabaja con origen de solo lectura, esquemas intersectados, deduplicación de snapshots y limpieza WAL antes del reemplazo atómico.
- Horarios: reconciliación del calendario oficial NBA con ESPN y eventos de cuotas; claves canónicas por equipos y fecha ET. Conflictos de horario impiden sugerencias. Filtros excluyen eventos iniciados/finalizados y la UI usa fecha completa y hora de Colombia.
- Disponibilidad: informe oficial NBA por partido, ESPN como respaldo, diferenciación entre informe no entregado y jugador sano. Ajustes acotados de minutos/uso cuando faltan compañeros, con revisión obligatoria si la rotación es incierta.
- Factores externos: descanso, back-to-back, carga de calendario, cambio de sede y cancha neutral como contexto factual. No se añadió un coeficiente de viaje sin validar.
- Cobertura: tablero por partido, hasta seis observaciones diversas por juego, variedad de jugadores y mercados; no se relajan filtros para fabricar picks. Equipos sin props conservan calendario y proyecciones en papel.
- Cuotas: adaptadores de BetPlay, Rushbet, Stake y Betano; comparación por contrato exacto, referencia internacional The Odds API con caché y presupuesto. Falta de cuota no equivale a confirmación; una referencia internacional no confirma disponibilidad en Colombia.
- Props unilaterales: observación/revisión, sin inventar precio del lado opuesto ni margen; stake sugerido cero.
- Operación: protección de puerto ocupado y migración única con respaldo del historial/saldo local. Auditar atomicidad, compatibilidad de esquema e idempotencia de tools/upgrade_runtime.py.

## Datos observados durante la comprobación local

Captura del 3 de diciembre de 2026: 18 partidos futuros, siete con props, 3.186 candidatos evaluados, 177 observaciones en revisión y cero picks que cumplieran todos los filtros. Son cantidades de una captura, no garantías de cobertura futura ni recomendaciones validadas. Se consumieron ocho créditos de Odds API en la comprobación. No se publican los datos de esa captura.

## Pruebas y puntos pendientes

Ejecutar `python -m pytest`; la suite incluye pruebas de horarios, calendario NBA, rotaciones, candidatos, cuotas, API, registro financiero y migración. Prueba de fechas UI: `node tests/pick_schedule.test.cjs` si Node está disponible. El resultado final de pytest se registra en AUDIT_TEST_RESULT.txt.

Pendiente: revisión visual final del dashboard de v4.2.4 y validación prospectiva en producción. Auditar especialmente fugas temporales, calibración por mercado, correlaciones entre apuestas, fuentes desactualizadas y fechas ET/UTC/Colombia, cambios de sede/posposición, identificadores de jugadores, líneas alternativas y liquidación con push. Las pruebas con fixtures no garantizan que un proveedor conserve su contrato real.

## Navegación del código

- collectors/schedule_consensus.py, collectors/injuries_b2b.py, collectors/availability.py: fuentes y contexto.
- models/hybrid_engine.py, quant_v4.py, rotation.py, distributions.py: inferencia y guardas.
- models/model_lab.py, backtest.py, validation.py, team_models.py: evaluación temporal y modelos.
- models/opportunities.py, slate_audit.py, quote_board.py: cobertura y contratos.
- api/server.py, research_routes.py, api/static/: endpoints y dashboard.
- storage/, tools/upgrade_runtime.py, run_all.py: persistencia y operación.

## Configuración y privacidad

Usar únicamente `.env.example` como plantilla; cada auditor debe aportar sus credenciales propias si hace llamadas reales. Mantener `.env`, datos y logs fuera de Git. Para análisis estático y pytest no es necesario acceder al entorno privado original. Algunas llamadas de red pueden consumir créditos; no activar consultas pagadas como parte de una auditoría automática sin acordar un presupuesto.
