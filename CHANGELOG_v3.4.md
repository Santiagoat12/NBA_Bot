# CHANGELOG v3.4.0 — Fix Tier A Silencioso, Teoria de Juegos, Guardas NBA y Jornada Cronologica

Fecha: 2026-12-02
Base: `v3.3.1`

## 1. Hallazgo critico resuelto: por que Tier A salia en 0 con bankroll de 30.000 COP
- En v3.3.1, cualquier pick estadisticamente valido (``needs_review=False``, ``EV >= K_EDGE * SE``) cuyo Kelly fraccional sobre 30.000 COP quedaba por debajo de ``MIN_STAKE_COP=500`` (ej. $280-$440 COP) era descartado con ``continue``, mientras que los picks ruidosos (``needs_review=True``) si pasaban con ``$0 COP``.
- En v3.4.0, sin relajar ningun umbral ni forzar $500 COP, cada pick tiene estado explicito:
  - ``BETTABLE`` (``stake_cop >= 500``)
  - ``PAPER_SIGNAL`` (``EV >= K_EDGE * SE``, ``needs_review=False``, ``stake_cop=0``, muestra ``kelly_raw_cop`` y ``min_bankroll_for_min_stake_cop``)
  - ``REVIEW_BLOCKED`` (``needs_review=True``, ``stake_cop=0``)

## 2. Guardas contra falsos positivos (NBA + Teoria de Juegos)
- **Regreso de lesion / restriccion de minutos (`_detect_return_from_injury`):** analiza huecos >= 7 dias en ``game_dates``, caidas bruscas de minutos (``min_l5 / min_season < 0.78``) y estados ``QUESTIONABLE/GTD/DAY-TO-DAY``; reduce ``w_stat`` y bloquea Overs en revision cuando hay alto riesgo de minutos restringidos.
- **Volatilidad de minutos (`_minutes_volatility_cv`):** si ``CV > 25%``, escala la incertidumbre del bootstrap.
- **Seleccion Adversa Glosten-Milgrom (`_adverse_selection_weight`):** si ``|p_stat - p_mkt| > 18 pp``, atenua dinamicamente ``w_stat`` para protegerse de informacion privada del mercado y advierte si ``gap >= 22 pp``.
- **Confluencia Cross-Book (`DOUBLE_CONFLUENCE`):** destaca picks donde el modelo estadistico y la ventaja de cuota contra el consenso entre casas coinciden.
- **Fatiga NBA realista:** diferencia B2B visitante (0.945) vs B2B local (0.965), 3-en-4 (0.975), 4-en-6 (0.980) y alerta de garbage time en Unders de suplentes (<24 min) con spread > 8.
- **Combinadas Tier A limpias:** genera ``parlays`` reales y ``paper_parlays`` en modo papel excluyendo piernas ``needs_review``, ``return_from_injury`` o ``adverse_selection_risk``.

## 3. Jornada ordenada cronologicamente
- Nuevo endpoint ``GET /api/nba/slate`` y pestana **Jornada (Horario)** en el dashboard, ordenando todos los partidos por fecha y hora local Colombia (`America/Bogota`) con spread, total, B2B, casas, props y picks por partido.
- Nuevo toggle **Por Tier / Por Partido y Horario** dentro de **Picks del Modelo**.
