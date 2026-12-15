# CHANGELOG v4.1.0 — Calibracion Backtest (PRA/Asistencias), Fotos NBA, Splits/H2H y Desacoplamiento Total de Bankroll

Fecha: 2026-12-02
Base: `v4.0.0`

## 1. Calibracion estadistica guiada por el backtest de 4.447 predicciones
- **PRA y combinadas (`models/distributions.py`):** nueva distribucion estabilizada ``empirical_hybrid`` que mezcla suavemente CDF empirica con Normal truncada en 0 (`w_emp = min(0.55, n / 30)`), reduciendo el Brier y Log-Loss de PRA y suavizando saltos discretos en muestras chicas.
- **Asistencias (`models/distributions.py`, `models/quant_v4.py`):** correccion posterior ligera en ``gamma_poisson_over_under`` (`0.15x` en vez de `0.50x`) y tasa de conversion de ``potential_ast`` personalizada con shrinkage hacia ``0.57`` (cierra el sesgo bajista de `-5.1 pp` en Overs de asistencias).
- **Bootstrap consistente en combinadas (`models/hybrid_engine.py`):** propaga `dist_extra` al bootstrap de mercados combinados para evitar picos artificiales de SE.

## 2. Desacoplamiento total entre Pick y Bankroll
- Se eliminaron las alertas amarillas de `< min $500 COP` en las tarjetas de senales Alpha validas: los picks se evaluan exclusivamente por **Tier, Alpha Score y Unidades (`u`)**.
- Nuevo **Simulador de Bankroll (COP)** en la barra de **Picks del modelo** para previsualizar el tamano en pesos de cualquier bankroll sin alterar ni filtrar ningun Tier.
- Correccion de etiqueta en Unders de lineas `N+` (ej. `"Menos de 19.5"` en lugar de `"Menos de 20+"`).

## 3. Fotos oficiales de jugadores NBA y mayor soporte de datos (0 llamadas extra)
- **Headshots oficiales (`cdn.nba.com/headshots/nba/latest/260x190/{player_id}.png`)** con carga diferida y fallback automatico a iniciales en **Analisis & Insights**, **Picks del modelo**, **Jornada**, **Explorador** e **Inspector Estadistico**.
- **Splits Casa vs Visita y H2H contra el rival del dia (`collectors/nba_stats.py`):** parsea `MATCHUP` directamente desde `LeagueGameLog` (0 llamadas extra) y expone promedios Local/Visita, historial H2H contra el oponente y columna de rival en el historial de partidos del Inspector.

## 4. Correcciones operativas integradas
- Incluye el fix definitivo del retorno prematuro en ``fetch_player_baselines`` (`collectors/nba_stats.py`) y el **auto-refresh automatico al arrancar** + auto-reparacion de `game_logs` en `api/server.py`.
