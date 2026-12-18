# Notas de corrección — Fase 19 cierre B (motor y documentación)

Estas notas corrigen descripciones históricas sin reescribir changelogs ni
documentos archivados. No cambian el modelo servido, pesos, `active_weights`,
trial, baseline ni probabilidades servidas.

## 1. Ancla de un solo lado (`models/hybrid_engine.py::evaluate_player_props`)

**Discrepancia documental corregida.** `CHANGELOG_v4.2.3.md` afirma que sin
precio contrario se estimaba `p_mkt` con un margen conservador
(`ONE_SIDED_MARGIN * 0.5`) en lugar de la implícita cruda. El código real
(hasta líneas ~895–918) **nunca aplicó esa corrección**: cuando no hay par
Over/Under, `p_mkt_over`/`p_mkt_under` es la media de la implícita cruda
(`1/cuota`) acotada (`[0.03,0.95]` / `[0.03,0.97]`), `avg_vig` se sobrescribe
con `0.0` y `config.ONE_SIDED_MARGIN=0.07` queda como constante sin efecto
(se usaba sólo como inicializador del fallback `avg_vig` en la rama sin pares,
inmediatamente reemplazado por `0.0`). El comentario engañoso del código se
corrigió y el cálculo **se conserva idéntico**: no se aplica
`ONE_SIDED_MARGIN * 0.5` ni ninguna otra corrección numérica al ancla, porque
sería una hipótesis de precio no demostrada.

**Marca observacional.** El ancla unilateral se identifica explícitamente como
`anchor_kind="observational_implied_no_margin"` (dos lados:
`anchor_kind="power_no_vig_two_way"`) y se conserva la implícita cruda en
`raw_market_implied_probability` / `raw_market_implied_prob_pct`. En un
unilateral, `p_market`, `p_final` y EV son **diagnósticos condicionados a esa
ancla sin margen conocido**, no probabilidades justas ni una ventaja
demostrada.

## 2. Bloqueo unilateral incondicional en el motor

Antes, un pick unilateral marcaba `needs_review=True` y sólo quedaba con stake
cero porque `BLOCK_NEEDS_REVIEW_STAKE=true`; si esa opción se desactivaba,
podía pasar a `BETTABLE` con stake positivo (comportamiento reproducido en la
regresión dorada). Ahora el motor bloquea **siempre** cualquier señal
`market_style="one_sided"`: `stake=0`, `bettable=false`,
`signal_status="REVIEW_BLOCKED"` (con `risk_reason="one_sided_market"`), sin
importar `BLOCK_NEEDS_REVIEW_STAKE` ni el estado abierto del trial. No se tocó
el registro manual del usuario en `api/server.py` (`risk_override` o apuestas
sin predicción vinculada). La probabilidad final, EV y Tier no cambian.

## 3. Contrato versionado `payload_contract_v2`

Se añaden campos nuevos, sin eliminar ni cambiar los antiguos:
`payload_contract_version="payload_contract_v2"`,
`p_stat_over_full_precision`, `p_stat_under_full_precision`,
`p_market_over_full_precision`, `p_market_under_full_precision`,
`w_base_full_precision`, `w_eff_full_precision`,
`push_probability_full_precision`, `projection_full_precision`,
`std_full_precision`, `n_books`, `anchor_kind`,
`raw_market_implied_probability`, `raw_market_implied_prob_pct`, presentes en
el pick y en `candidate_audit` cuando se calculan. Las filas históricas
conservan su contrato previo; no se inventa precisión retrospectiva.

## 4. `volatility_scale` (P2, documentado sin corregir)

`bootstrap_edge` (líneas ~710–720) multiplica `edge_se` por
`max(1.0, volatility_scale)` pero **no** amplía `edge_p05`/`edge_p95`, que
siguen siendo los percentiles empíricos del bootstrap. Es una limitación
conocida; no se corrigió en este bloque.

## 5. Otros hallazgos documentales del motor

- `ADVERSE_SELECTION_STREAK_GAP=0.18` es igual a `ADVERSE_SELECTION_GAP=0.18`,
  por lo que la excepción por racha es inoperante; el docstring menciona 0.24.
- `WEIGHT_MARKET` y `COMBINED_EMPIRICAL_MAX_WEIGHT` no tienen consumidor real.
- La penalización por libros es
  `0.04 * max(0, min(5, n_books) - 1)` (máximo 4 reducciones), no
  `0.04 * min(5, n_books - 1)`.

La ficha actualizada del modelo servido está en
`docs/FICHA_MODELO_SERVIDO.md`.
