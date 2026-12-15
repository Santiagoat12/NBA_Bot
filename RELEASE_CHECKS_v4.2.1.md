# Verificación v4.2.1

- 235 pruebas aprobadas; incluye 16 regresiones nuevas de rotación, disponibilidad, presupuesto de minutos, filtro temporal, claves canónicas, revisión de Under y cobertura sin recorte global.
- Una advertencia de deprecación del cliente de pruebas FastAPI/Starlette, sin fallos.
- Lectura real de PDF oficial de nueve páginas y reporte actualizado, con estados por equipo y partido. Brown, James y Embiid se reconocen como OUT en DEN–PHI.
- Refresco real correcto: 18 partidos del calendario sin duplicados; todos visibles aunque no tengan props. Se mantienen separados candidatos observados, descartados y picks calificados.
- Laboratorio recalculado bajo la identidad del código final. Las familias por mercado no se promocionan usando el resultado de las apuestas del usuario.
- Caso previo de SGA: captura de 30+ a 1,63; L5 34,4 y racha de nueve sobre 29,5. Diagnóstico con datos previos; no se reporta como rentabilidad de un backtest.
- Navegador: vista de 18 partidos, búsqueda Kyrie con 16 candidatos, motivos y forma reciente, sin errores JavaScript. Registro y liquidación heredados de v4.2.0 comprobados en base temporal.
- Instalación independiente y respaldo de la base anterior. Credenciales solo en .env privado; ZIP sin credenciales, datos, logs ni entornos virtuales.

Los escenarios de rotación usan ajustes limitados y muestras de ausencias históricas; requieren validación prospectiva. La titularidad no se da por confirmada a partir del reporte de lesiones. No se generan picks por obligación ni se envían apuestas a las casas.

## Corrección de fechas en Picks
Las tarjetas muestran fecha y hora de Colombia. El filtro predeterminado es Hoy; otras fechas y Todos los próximos se seleccionan explícitamente. KPIs y combinadas respetan ese filtro. Se revisa el reloj cada 15 segundos para retirar picks iniciados. Once comprobaciones JavaScript cubren medianoche de Colombia, inicio exacto, partidos live/finalizados y fechas inválidas. Navegador verificado: Hoy sin picks y Gafford visible el 4 de diciembre a las 21:30 al seleccionar próximos. Cambio aplicado sin reiniciar el proceso que ejecuta el usuario.
