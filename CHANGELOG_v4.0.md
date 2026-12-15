# CHANGELOG v4.0.0 — Motor Estadistico DARKO/Bayes, Capa Alpha en Unidades, Tracking NBA y Backtest Walk-Forward

Fecha: 2026-12-02
Base: `v3.4.0`

## 1. Desacoplamiento total del Bankroll (Capa Alpha en Unidades)
- **Tiers A / B / C, `alpha_score` (0-100) y `units` (`1.00u = MAX_STAKE_PCT`)** son ahora 100% independientes del tamano del bankroll en COP.
- Un bankroll pequeno (30.000 COP) nunca oculta ni degrada una senal Tier A valida: la capa de ejecucion solo traduce `kelly_pct` a COP sin forzar `MIN_STAKE_COP`.

## 2. Motor Estadistico v4.0 (`models/quant_v4.py`, `models/distributions.py`)
- **Descomposicion Minutos x Tasa (enfoque DARKO):** proyecta por separado los minutos esperados (EWMA vida media 7 juegos, filtrando juegos truncados por lesion `<35%` de mediana) y la tasa por minuto (EWMA vida media 16 juegos + shrinkage empirico Bayes hacia la tasa de temporada).
- **Distribuciones Bayesianas conjugadas:**
  - **Beta-Binomial + Poisson/NB de volumen (`beta_binomial_threes_over_under`)** para triples: separa volumen de `3PA` de eficiencia `3P%` regresionada hacia 36% con prior Beta(36, 64).
  - **Gamma-Poisson Predictiva (`gamma_poisson_over_under`)** para rebotes y asistencias, incorporando incertidumbre de parametro de forma estable en muestras cortas.
- **Metricas de oportunidad / tracking (`collectors/nba_stats.py`):**
  - Extrae `FGA`, `FG3A`, `FTA`, `OREB`, `DREB` directamente de `LeagueGameLog` (0 llamadas extra) con `GAME_LOGS_LAST_N=25`.
  - Consulta opcional `LeagueDashPtStats` (`Potential Assists` y `Rebound Chances`) con fallback silencioso.
  - Perfil defensivo rival por estadistica (`LeagueDashTeamStats Opponent`: `opp_pts`, `opp_reb`, `opp_ast`, `opp_fg3m`, `opp_fg3a`).

## 3. Backtest Walk-Forward & Calibracion (`models/backtest.py` + `GET /api/analytics/backtest`)
- Evaluacion out-of-sample estricta (cero fuga temporal) sobre game logs de `nba_api`, reportando **Brier Score**, **Brier Skill Score**, **Log-Loss**, **MAE** por mercado y **Curva de Calibracion** (5 bins).

## 4. Terminal Web Quant v4.0 (`api/static/index.html`)
- Tarjetas de Picks con **Alpha Score**, **Unidades (`u`)**, **Descomposicion Minutos x Tasa** y volumen subyacente (`3PA`, `Pot. AST`, `Reb Chances`).
- **Panel interactivo de Backtest Walk-Forward + Curva de Calibracion SVG** dentro de **Embudo & Backtest**.
- **Inspector Estadistico** con doble grafico SVG (Ultimos 15 partidos de la estadistica + Ultimos 15 partidos de minutos jugados).
