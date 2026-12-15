# v4.2.1 — Disponibilidad, rotación y jornada completa

- Se incorpora el reporte oficial NBA por partido, con fecha, fuente y estado de presentación. No reportado no significa sano; no se confunde suplente con OUT. Una actualización ESPN posterior al reporte oficial se conserva.
- Se corrige la exclusión de compañeros OUT en el motor de contexto. Las ausencias ya presentes en los últimos partidos no vuelven a sumar el mismo ajuste.
- Los escenarios estiman minutos adicionales dentro de un presupuesto de equipo, uso y partidos históricos con las ausencias relevantes. Son ajustes conservadores, no efectos causales entrenados ni garantía de rentabilidad. Las rotaciones inciertas quedan en revisión y con stake sugerido cero.
- El calendario se completa con ESPN y comparte las mismas claves ordenadas que las casas y el reporte NBA. Se muestran partidos sin props, ya iniciados, sin valor suficiente y con candidatos en revisión.
- Se elimina el recorte global de 15/15/10 por tier. Todos los picks que califican permanecen disponibles; el orden predeterminado es por partido y horario. No se fuerza una apuesta en cada partido.
- Partidos & candidatos ofrece filtros por jugador, motivo, cuota, probabilidad, forma L5 y racha. También se conserva la decisión de candidatos descartados.
- 30+ significa más de 29,5. Una cuota unilateral no permite calcular el margen real: queda como referencia implícita sin quitar un margen inventado y en revisión.
- El refresco automático baja a cinco minutos cuando hay un partido que comienza dentro de 90 minutos.
- Telegram /picks resume todos los partidos; /candidatos SGA permite consultar evaluados y descartados.

## Caso aportado por el usuario
En el snapshot previo a DEN–PHI estaban Brown, James y Embiid OUT. El motor anterior no redistribuía su oportunidad; la nueva prueba detecta un cambio de rotación importante en Maxey, Edgecombe y Bona y bloquea la ejecución confiada de un Under en ese contexto.
La captura previa de SGA contenía 30+ a 1,63, L5 34,4 y nueve juegos consecutivos sobre 29,5. La cuota de la captura y la tomada por el usuario pueden diferir en hora y precio. Este diagnóstico no reconstruye una rentabilidad con información posterior al partido.

Fuente oficial: https://www.nba.com/players/injury-report

## Corrección de fechas en Picks
Las tarjetas muestran fecha y hora de Colombia. El filtro predeterminado es Hoy; otras fechas y Todos los próximos se seleccionan explícitamente. KPIs y combinadas respetan ese filtro. Se revisa el reloj cada 15 segundos para retirar picks iniciados. Once comprobaciones JavaScript cubren medianoche de Colombia, inicio exacto, partidos live/finalizados y fechas inválidas. Navegador verificado: Hoy sin picks y Gafford visible el 4 de diciembre a las 21:30 al seleccionar próximos. Cambio aplicado sin reiniciar el proceso que ejecuta el usuario.
