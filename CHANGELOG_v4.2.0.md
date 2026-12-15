# NBA Quant Bot v4.2.0

## Cuotas de las casas
- Se conservan las fuentes directas de BetPlay y Rushbet (Kambi), Betano Colombia (JSON público) y Stake Colombia (HTML público cuando está disponible).
- Cuotas comparadas por partido, mercado, jugador, línea y lado exactos. Se conserva precisión de hasta tres decimales y se elige la observación más reciente por casa.
- Cobertura visible por casa: mercados de partido, props, partidos comparables y estado parcial o no disponible.
- Las líneas parciales o de equipo de Betano se separan de los totales completos. Sus hándicaps de partido siguen disponibles.
- BetPlay y Rushbet comparten Kambi; el panel informa esta dependencia. Las fuentes actuales de Betano y Stake no aportan props.
- Odds API es una referencia internacional separada. Los Betano extranjeros no sustituyen a Betano Colombia.

## Consumo de Odds API
Las consultas pagadas requieren una acción explícita y API_TOKEN. GET y actualización local no consumen créditos de Odds.
- ML, spread y total: hasta 3 créditos.
- Props de un partido: hasta 5 créditos (puntos, rebotes, asistencias, triples y PRA).
- Caché 15 minutos; límite local por defecto 20 créditos diarios y reserva mínima 10.
- Se muestran consumo y saldo; los reintentos inciertos no se repiten automáticamente.
La configuración está en .env. Las claves nunca se envían al navegador ni se incluyen en el ZIP.

## Modelos
- Comparación por ocho mercados de props: modelo actual, Poisson, binomial negativa, normal truncada y empírica discreta.
- Evaluación partido a partido usando solamente el pasado; selección de pesos en jornadas anteriores y evaluación en el 40% posterior.
- Ensamble con 60% de peso mínimo del modelo actual. Solo se adopta si mejora Brier y log-loss, mantiene ECE y supera el intervalo por jornada ajustado por los ocho mercados.
- La distribución de triples respeta la media proyectada después de ajustes.
- Ganador, spread y total de equipos: Elo, ridge ajustado por rivales, Normal y Student-t. Estas proyecciones permanecen en papel.
- La identidad de los pronósticos incorpora los pesos activos, de modo que reentrenamientos no mezclan evidencia prospectiva.
- El laboratorio muestra muestra, fechas, Brier, log-loss, ECE y clasificación. Las líneas sintéticas no permiten afirmar ROI real.

## Registro de apuestas
- Botón Registrar bet desde los picks y el comparador de cuotas.
- Casa, cuota exacta, monto y notas editables; registro idempotente para evitar duplicados al reintentar.
- Registro manual confirmado permite superar la sugerencia y los límites estadísticos. Se conserva el saldo disponible como límite contable y queda guardado el consentimiento manual.
- Una apuesta vinculada no puede cambiar de jugador, mercado, línea o lado del pronóstico original.
- Mis apuestas muestra pendientes, ganadas, perdidas, anuladas, aciertos, ganancia neta y ROI.
- La liquidación WON / LOST / VOID actualiza el saldo en una transacción.
- Este registro privado no envía apuestas a las casas.

## Telegram
Se configura desde el .env local, con acceso limitado al chat del usuario.
Comandos: /start, /picks, /props, /bank, /bets, /ganada ID, /perdida ID y /anulada ID.
Para un registro manual explícito:
`/bet Casa | Selección exacta | Cuota | MontoCOP | Tier | MANUAL`
El /start del usuario permite identificar su chat privado.

## Interfaz
Cuotas & Casas, Laboratorio de modelos, Ganador & Spread y Mis apuestas. Tarjetas compactas con detalles desplegables, precios por casa y botón para copiar ID. Se sustituyen etiquetas de calibración no demostrada por el estado de evaluación.

## Instalación preparada en WSL
La carpeta nueva contiene su entorno virtual, configuración privada y una base independiente. La versión anterior se conserva para respaldo.
```bash
cd ~/proyectos/nba-quant-bot-v4.2.0
source .venv/bin/activate
python run_all.py
```
Si otro proceso ocupa el puerto 8000, detenerlo con Ctrl+C antes del arranque.
