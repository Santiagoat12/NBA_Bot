# CHANGELOG v3.3.0 — Auditoria Estadistica Profunda, Seguridad y UI Quant

Fecha: 2026-12-02
Base: `v3.2.3` (`refactor/v3.2-complete`)

## Correcciones Criticas y Altas

1. **H-01 (Critico) — Bootstrap en Under:** `bootstrap_edge` ahora recibe `side="over"|"under"` y selecciona `dist["p_over"]` o `dist["p_under"]`. Se agrego incertidumbre conjunta en media y dispersion (Normal + Chi-cuadrado) y remuestreo con reemplazo para mercados combinados.
2. **H-02 (Critico) — Colision de Closing Lines:** `build_closing_line_rows` incluye `normalize_name(player)` en la clave de `best_props` para preservar el cierre de cada jugador cuando comparten linea.
3. **H-03 (Alto) — EV con Push y bloqueo de `needs_review`:** El EV descuenta `(1 - p_push)` en lineas enteras. Con `BLOCK_NEEDS_REVIEW_STAKE=true`, cualquier pick en revision recibe `stake_cop=0` (`bettable=False`) y no consume cupo de riesgo.
4. **H-04 (Alto) — Ceros en L5/L10 y minutos:** `_recent_projection` verifica `is not None` en vez de `or` para respetar promedios reales de `0.0`, y aplica el factor de rol de minutos unicamente al ancla de temporada.
5. **H-05 (Alto) — Prioridad de riesgo:** `evaluate_player_props` evalua y ordena todos los candidatos por `(bettable, tier, -ev_shrunk, -ev)` antes de consumir `risk_context`. `build_safe_parlays` respeta `risk_context` y excluye picks `needs_review`.
6. **H-06 (Alto) — Registro seguro en Telegram `/bet`:** `_find_pick` exige coincidencia unica; `/bet` valida desviacion de cuota (`BET_ODDS_MAX_DEVIATION=0.15`) y bloquea picks `needs_review`.

## Mejoras Estadisticas

- **Normal truncada calibrada por momento exacto (`_truncnorm_loc_for_mean`):** resuelve `E[X | X >= 0] == proyeccion` con Brent root-finding y agrega correccion de continuidad en lineas enteras de puntos.
- **CDF empirica con desplazamiento aditivo acotado en 0:** evita inflar la varianza cuadraticamente al ajustar combinadas.
- **Power Devigging (`remove_vig_two_way`):** resuelve `p_a^k + p_b^k = 1` para reducir el sesgo favorite-longshot en cuotas asimetricas.
- **Contraccion de EV (`EV_SHRINKAGE_Z=0.50`) y Kelly ajustado por incertidumbre (Baker-McHale).**
- **Varianza empirica limpia (`conditional_std`):** elimina la regresion OLS redundante (H-09), filtra outliers de partidos truncados por lesion (`<35%` de mediana de minutos) y realiza shrinkage jerarquico en espacio de varianza (`sigma^2`).
- **Blowout solo a titulares (`>=24 min`):** evita penalizar suplentes que ganan minutos en partidos resueltos.
- **Hiperparametros estadisticos fijos en `config.py`:** evita p-hacking manual desde `.env`.

## Seguridad, Persistencia y UI

- **H-07:** `_closing_scheduler` usa `_capture_due_closing_once`, solo marca `captured` si `saved > 0` y restaura `captured` desde SQLite (`get_captured_closing_keys`) al iniciar.
- **H-08:** `GET /api/bankroll`, `/api/bets`, `/api/clv`, `/api/clv/{id}`, `/api/exposure` y `/api/analytics/validation` protegidos con `verify_token`.
- **H-10:** `get_player_positions` aplica TTL de 30 dias (`POSITIONS_TTL_DAYS`).
- **H-11/H-12/H-13:** README y `.env.example` alineados; rediseño integral de `api/static/index.html` con 4 pestanas, inspector estadistico SVG (game logs, cascada de proyeccion, intervalo bootstrap), banner prominente de `stale`/bloqueo, modal de `API_TOKEN` y escape HTML completo.
