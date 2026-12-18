# Ficha del modelo servido por mercado (v4.3.0)

Documento derivado del código real del motor servido, no de etiquetas de la UI.
Las citas `archivo::función` corresponden al repositorio publicado; los números
de línea son orientativos y pueden desplazarse con cambios de documentación.
Este documento no cambia el modelo, pesos, trial, baseline ni la instalación
histórica.

Etiquetas de evidencia usadas en el cierre Fase 19:

- **VERIFICADO EN CÓDIGO**: `archivo::función` / líneas inspeccionadas.
- **VERIFICADO EN DATOS**: artefacto, consulta o ejecución identificable.
- **REPORTADO**: informe previo que lo afirma sin nueva comprobación.
- **INFERIDO**: razonamiento con limitaciones declaradas.

## 1. Recorrido común de una predicción de prop

El refresco (`api/server.py::perform_refresh`, ~233-673) adquiere cuotas,
estadísticas, lesiones/disponibilidad, B2B y contexto; anota disponibilidad R7
(`utils/availability_policy.py::annotate_market_availability`); prepara el input
de inferencia (`storage/analysis_inputs.py::prepare_analysis_market_input`,
`utils/prop_pipeline.py::dedupe_prop_offers`); captura snapshots de linaje y
llama `run_full_analysis` (`models/hybrid_engine.py`, ~1799-1942) con:

```python
model_registry = active_model_registry(db)  # utils/model_identity.py:44-46 => None
analysis = run_full_analysis(..., model_registry=model_registry, analysis_time=analysis_time)
analysis = apply_trial_policy(analysis, trial_state)  # solo presentación/estado, no p_model
```

`run_full_analysis` llama `evaluate_player_props` (`models/hybrid_engine.py`,
~776-1564). Cada pick de prop pasa por:

1. **Filtros de entrada / disponibilidad**
   - `storage/analysis_inputs.py::prepare_analysis_market_input` (~15-69) excluye
     ofertas con `duplicate_conflict`, `availability_eligible is False` (R7:
     `availability_both_teams_submitted_v1`: reporte oficial NBA presente,
     fresco <=180 min, ambas franquicias `submitted` y `report_at <= issued_at`;
     `utils/availability_policy.py::assess_event_availability` /
     `assess_pick_availability`) o `identity_eligible is not True`. Los rechazos
     quedan en `input_rejections`/observaciones, no se borran.
   - `evaluate_player_props` (~803-867) rechaza además `schedule_conflict`,
     `is_live`, `duplicate_conflict`, identidad no verificada/contradictoria,
     falta de entrada de jugador (`no_stats_match`), `no_player_stat`, jugador
     `OUT`/`DOUBTFUL`, menos de `config.MIN_GAME_LOGS=5` game logs, ausencia de
     proyección/mercado, `team_mismatch` o `identity_contradictory`.
   - `QUESTIONABLE`/`GTD`/`DAY-TO-DAY` no se rechazan de entrada, pero fuerzan
     revisión (`forced_review`) y advierten sobre minutos/rotación.
   - Mercado unilateral (`ALLOW_ONE_SIDED_PROPS=true` por defecto): se permite
     como observación/pick en revisión (Tier C, `needs_review=True`,
     `devig_method="unpaired_implied_anchor"`, `market_style="one_sided"`,
     `anchor_kind="observational_implied_no_margin"`) y el motor **siempre** lo
     bloquea para stake (`stake=0`, `bettable=false`,
     `signal_status="REVIEW_BLOCKED"`) aunque `BLOCK_NEEDS_REVIEW_STAKE=false`;
     no se tocó el registro manual en `api/server.py`. Su ancla es la
     implícita cruda acotada, sin margen conocido: probabilidad/EV son
     diagnósticos condicionados a un ancla observacional, no probabilidades
     justas; no se aplica `ONE_SIDED_MARGIN * 0.5` (nota de corrección en
     `docs/NOTAS_CORRECCION_FASE19_B.md`). El laboratorio de selección excluye
     estos mercados de M0 y de la mezcla final; los conserva en la población
     elegible sin M0 de la política v3 y reporta los contrastes sin M0 con y
     sin estas filas (`market_style_filter`).
   - `utils/rotation.py::scoped_injuries` (~72-88) usa el reporte del evento si
     está enviado, con fallback sólo si es más reciente que `report_at`.

2. **Minutos esperados**
   - `models/quant_v4.py::project_minutes_and_rate` (~76-239) usa los logs
     recientes del jugador (`collectors/nba_stats.py::fetch_player_baselines`,
     ~368-466; últimos `config.GAME_LOGS_LAST_N`, 25 por defecto en checkout,
     15 en el `.env` de staging que fija el fingerprint `a3d944…`).
   - `_filter_clean_minute_pairs` (~57-73) elimina partidos con minutos
     `< 35%` de la mediana si hay >=6 pares y quedan >=5.
   - Minutos: `ewma_weighted_mean(mins_clean, EWMA_HALFLIFE_MINUTES=7)`
     (`models/quant_v4.py::ewma_weighted_mean`, ~35-54; peso más reciente 1.0,
     decaimiento 0.5^(edad/7)); ancla suave a `min_season` con
     `w_m = n_eff/(n_eff+3)`; recorte `[4, 44]` minutos.
   - Si faltan logs (`len(logs)<5`, longitudes inconsistentes o <4 tras
     filtro) cae a `fallback_proj` = `_recent_projection` (~425-486) y
     `expected_minutes=min_season` con `method="recent_fallback"`.
   - `_recent_projection` combina temporada + L6-L10 + L5 con topes por muestra
     (sin doble conteo); se usa como fallback y para `blend_info`/`_kish_effective_n`.
   - Rotación (`models/rotation.py::build_rotation_context`, ~134-274): sólo
     logs/fechas `< match_day`; redistribuye minutos liberados por bajas
     confirmadas `OUT` a compañeros activos según headroom y afinidad
     posicional; `expected_minutes` ajustado y factor multiplicador final
     `min(1.35, max(0.85, factor))`. `major_change`, `needs_review`,
     `hard_uncertain`, `role_elevation` y `advisory_beneficiary` se propagan a
     avisos, revisión, tope de ajuste y mezcla/varianza.

3. **Tasa estimada**
   - Para Puntos/Rebotes/Asistencias/combinados base: tasas por minuto
     `valor/minutos` por partido limpio → EWMA con `EWMA_HALFLIFE_RATE=16`;
     shrinkage empírico Bayes hacia la tasa de temporada con
     `w_r = minutos_recientes/(minutos_recientes + RATE_SHRINK_MINUTES=180)`.
     `base_proj = expected_minutes × expected_rate`.
   - **Triples** (`models/quant_v4.py`, ~147-192): si hay `volume_logs.fg3a` y
     `shooting.fg3a_total>=5`, calcula tasa 3PA/min por EWMA 16 + shrinkage 180
     hacia `shooting.fg3a_per_min`; `expected_3pa = expected_minutes × tasa_3pa`;
     `3P%` con prior Beta(36,64) (`THREE_PT_PRIOR_PCT=0.36`,
     `THREE_PT_PRIOR_STRENGTH=100`):
     `shrunk_3p_pct = (36 + made_total)/(100 + att_total)`;
     `proj_vol = expected_3pa × shrunk_3p_pct`;
     `base_proj = 0.70×proj_vol + 0.30×(expected_minutes×expected_rate)`
     (`method="minutes_x_3pa_beta"`); guarda `expected_3pa`, `made_3p`,
     `att_3p`, `var_3pa` en `dist_extra`.
   - **Asistencias** (`models/quant_v4.py`, ~196-213): si
     `tracking.potential_ast > 0`, `raw_conv=clamp(season_stat/pot_ast,
     0.42, 0.75)` (si temporada >0), `conv_rate = 0.55×raw_conv +
     0.45×config.ASSIST_CONVERSION_PRIOR(0.57)` (o 0.57 si no hay base),
     `opp_ast_proj = potential_ast×conv_rate×(expected_minutes/min_season)`,
     `base_proj = 0.75×base + 0.25×opp_ast_proj` (`method="minutes_x_rate"`).
   - **Rebotes** (`models/quant_v4.py`, ~214-230): si
     `tracking.reb_chances > 0`, `reb_pct` (porcentaje 0-1 clamp 0.35-0.80),
     `reb_pct_shrunk = 0.70×reb_pct + 0.30×0.56`,
     `opp_reb_proj = reb_chances×reb_pct_shrunk×(expected_minutes/min_season)`,
     `base_proj = 0.72×base + 0.28×opp_reb_proj`.
   - **Combinados PRA/PR/PA/RA**: misma tasa de la estadística combinada
     (`game_logs` ya contiene la suma de puntos+rebotes+asistencias
     correspondiente, `collectors/nba_stats.py::_load_game_logs`, ~254-262).

4. **Dispersión (std)**
   - `collectors/nba_stats.py::_load_game_logs` construye por jugador
     `minutes_logs`, `game_logs` (8 mercados), `game_dates`, `volume_logs`,
     `shooting` y (si está disponible) `tracking`.
   - `build_player_std_snapshot` (~626-686) calcula para cada mercado:
     `conditional_std` (~559-594) = std muestral (`ddof=1`) de los valores,
     excluyendo partidos con minutos `<35%` de la mediana cuando hay >=6 pares
     (si quedan >=5), escalada suavemente por
     `sqrt(clamp(target_minutes/mean_min, 0.75, 1.35))`; luego shrinkage
     jerárquico en varianza hacia el RMS posicional (`_position_defaults`,
     ~602-623) con `w = n/(n+STD_SHRINK_K=5)`:
     `std = sqrt(w×std_player² + (1-w)×std_pos²)`. Con `n<MIN_GAME_LOGS=5`
     usa fallback sintético `max(SYNTHETIC_STD_FLOORS, mean×SYNTHETIC_STD_RATIOS)`
     (~35-65) y marca `synthetic_fallback`; `max(0.5, ...)`.
   - `get_stat_std` (~689-706) lee el snapshot; si el jugador no estaba, usa
     `conditional_std` directa; si no, fallback sintético. `evaluate_player_props`
     (~1083-1084) multiplica `std × 1.20` si `rotation["major_change"]`.
   - Para Triples se guarda además `var_3pa` en `dist_extra`; la distribución
     Beta-Binomial usa esa varianza para el número de intentos.
   - En todas las familias discretas la varianza usada por el modelo es
     `max(proyección, std²)` (o `std_b` bootstrap en incertidumbre).

5. **Distribución y cálculo de probabilidad**
   - `models/distributions.py::over_under_probability` (~324-382) elige la
     familia según `stat_key` y `extra`:
     * `player_points`: `truncated_normal_over_under(mean=proj, std, line)`
       (normal truncada en 0, localización `mu` resuelta por
       `_truncnorm_loc_for_mean` (~79-105) para que `E[X|X>=0]=proj`; en líneas
       enteras >0 corrección de continuidad: `p_over=sf(line+0.5)`,
       `p_under=cdf(line-0.5)`, `p_push=cdf(line+0.5)-cdf(line-0.5)`; en
       medias líneas `sf(line)`/`cdf(line)`, `p_push=0`).
     * `player_rebounds`, `player_assists`: si
       `extra.use_bayesian_gp` (siempre True en el motor servido) usa
       `gamma_poisson_over_under` (~153-184): `n_eff=max(3,n_obs)`,
       `param_var=mean²/(n_eff+10)`,
       `var_pred=max(mean×1.02, variance+0.15×param_var)`, ajusta Binomial
       Negativa por momentos (`r,p`); si `var_pred <= mean×1.02` cae a
       `poisson_over_under` (~108-118). Si `use_bayesian_gp` falso usaría
       `negative_binomial_over_under` (no ocurre en producción).
     * `player_threes`: si `extra.expected_3pa>0.2` y
       `extra.att_3p>=5`, usa `beta_binomial_threes_over_under` (~187-244):
       `expected_3pa` se reescala para preservar la proyección final tras
       ajustes (`projection / ((36+made_3p)/(100+att_3p))`); número de intentos
       `N` ~ Binomial Negativa(`lam_3pa`, `var_3pa`) si es válida, si no
       Poisson (truncado a `n_max = min(35, max(18, ceil(lam+5√max(lam,var))))`);
       aciertos `X|N` ~ BetaBinomial(`N`, `alpha=36+made_3p`,
       `beta=64+att_3p-made_3p`); suma discreta exacta para `p_over/under/push`
       según línea entera/`.5`.
       Si no hay volumen suficiente (`expected_3pa<=0.2` o `att_3p<5`), usa
       Gamma-Poisson (`variance=max(proj,std²)`, `n_obs` de `extra`).
     * `player_pra`, `player_pr`, `player_pa`, `player_ra`: si
       `samples=game_logs[stat_key]` tiene >=3 valores, `_projected_empirical`
       (~289-321) redondea a enteros no negativos, inclina exponencialmente
       los pesos hacia la media objetivo `projection` dentro del soporte
       observado (búsqueda binaria de theta), calcula `p_push` exacto en línea
       entera y suavizado Laplace para over/under; luego, porque
       `extra.stabilize_combined=True`, mezcla con `truncated_normal_over_under`:
       `w_emp=min(0.55, n/30)`,
       `p= w_emp×p_emp_uncond + (1-w_emp)×p_normal_uncond`,
       `p_push= w_emp×p_emp_push + (1-w_emp)×p_normal_push`, familia
       `empirical_hybrid`. Con <3 muestras cae a `truncated_normal_over_under`.
       (El valor `config.COMBINED_EMPIRICAL_MAX_WEIGHT=0.55` existe pero la
       función usa el literal `0.55`; ver tabla de configuración abajo.)
   - `models/distributions.py::_finish` (~47-76) normaliza `p_over/p_under` a
     suma 1, recorta cada uno a `[0.03, 0.97]` y renormaliza; `p_push` se
     recorta a `[0,1]`; devuelve `p_over`, `p_under` condicionales a no-push,
     `p_push`, y referencias incondicionales `p_over_uncond=p_over×(1-p_push)`,
     `p_under_uncond`. Si la suma es degenerada devuelve 0.5/0.5.
   - **Bootstrap de incertidumbre** (`hybrid_engine.py::bootstrap_edge`,
     ~642-721): remuestrea partidos/bloques de samples o usa chi-cuadrado para
     std y normal para media con `n_eff`; no cambia la probabilidad puntual
     `p_final`, sólo calcula `edge_se`, `edge_p05/p95` y `prob_mean` para
     revisión/riesgo. **P2 documentado sin corregir:** `volatility_scale`
     (minutos volátiles) amplía `edge_se` (`std(edges) * max(1, volatility_scale)`)
     pero no `edge_p05`/`edge_p95`, que siguen siendo percentiles empíricos del
     bootstrap; no se modificó en cierre B.

6. **Ajustes deportivos antes de la mezcla**
   - **Rotación/lesiones**: ver punto 1-2; `build_rotation_context` (rival no;
     compañeros sí) aplica `proj *= rotation["multiplier"]` (~985) y actualiza
     `expected_minutes`, `rate_per_min × rate_multiplier`.
   - **Rival/contexto** (`models/hybrid_engine.py::compute_matchup_adjustment`,
     ~550-588): `pace_factor = 1 + 0.45×((pace_opp/LEAGUE_AVG_PACE)-1)×sens`,
     `def_factor = 1 + 0.38×((def_opp/LEAGUE_AVG_DEFRTG)-1)×sens` (sensibilidad
     por posición `POSITION_SENSITIVITY`, ~84-93); `home_factor = 1 ± 0.008`
     (`±0.004` para rebotes); `blowout_factor`: si `|spread|>8` y minutos
     efectivos >=24, `1 - min(0.07, 0.007×(spread_abs-8))` (asistencias/triples
     -0.005 adicional) con piso 0.90; multiplicador final recortado `[0.82,1.20]`.
   - **Perfil defensivo específico** (`models/quant_v4.py::compute_opponent_stat_factor`,
     ~242-306): ratio de concesiones rivales (`opp_pts/reb/ast/fg3m/fg3a` o
     promedio de componentes para combinados) vs promedio liga; amortigua 45%
     de la desviación y recorta `[0.92,1.08]`. Se combina con el ajuste
     general: `proj *= matchup_multiplier × (0.5 + 0.5×opp_stat_factor)`
     (~1002-1011), sólo si `opp_team` está en `team_metrics`.
   - **B2B/fatiga** (~1023-1048): B2B local `×0.965`, B2B visitante `×0.945`;
     `3in4` `×0.975`; `4in6` detectado por fechas `×0.980`; rival en B2B
     `×1.025`.
   - **Regreso de lesión / restricción** (`_detect_return_from_injury`,
     ~307-371): huecos >=7 días (`RETURN_INJURY_GAP_DAYS`) o >10 días
     (`RETURN_INJURY_HARD_GAP_DAYS`), caída de minutos L5/temporada <0.78
     (bloqueo duro <0.75 con `gp_l5>=2` y `min_season>=15`), o estado
     soft (`QUESTIONABLE/GTD/GAME TIME DECISION/DAY-TO-DAY`); marca
     `return_from_injury` (reduce `_stat_weight` a <=0.22; bloquea Overs a
     revisión; Tier A baja a B; Alpha penaliza). No rechaza el pick por sí solo.
   - **Tope de ajuste total** (~1050-1066): `total_adjustment=proj/base_proj`;
     recorta a `[1-MAX_TOTAL_ADJUSTMENT, 1+MAX_TOTAL_ADJUSTMENT]` = `[0.85,1.15]`,
     salvo `rotation["role_elevation"]=="high"` que permite hasta
     `1+MAX_STAR_ABSENCE_ADJUSTMENT=1.22`; si recorta emite warning
     `adjustment_capped`; después recalcula `rate_per_min=proj/expected_minutes`.
   - **Peso estadístico / selección adversa** (`_stat_weight` ~591-610 y
     `_adverse_selection_weight` ~385-422): ver punto 4 y 5.
   - No hay ajuste de probabilidad posterior a `blend_log_odds` por lesión,
     rotación o mercado; sólo EV/Tier/stake/Alpha.

7. **Mezcla con cuotas (fórmula exacta)**
   - **Mercado justo M0**: para cada casa con ambos lados se calcula
     `implied_prob(odds)=1/odds`; `remove_vig_two_way` (~103-124) aplica método
     Power resolviendo `p_a^k + p_b^k = 1` con `brentq` (`k∈[1,50]` si
     overround >1, `[0.05,1]` si <1; si margen ~0 devuelve normalizado);
     `p_mkt_over/under` = promedio arithmetic de las probabilidades no-vig de
     las casas con par; `n_books` = casas únicas. Sin par (unilateral) usa
     implícita cruda acotada `[0.03,0.95]`/`[0.03,0.97]` como ancla
     **observacional sin margen conocido**
     (`anchor_kind="observational_implied_no_margin"`,
     `raw_market_implied_probability` conserva la implícita cruda; dos lados:
     `anchor_kind="power_no_vig_two_way"`), con
     `devig_method="unpaired_implied_anchor"` y `avg_vig=0.0`; no inventa M0 ni
     aplica `ONE_SIDED_MARGIN * 0.5`. `CHANGELOG_v4.2.3.md` afirmaba lo
     contrario y se corrige en `docs/NOTAS_CORRECCION_FASE19_B.md` sin
     reescribir el changelog histórico. `config.ONE_SIDED_MARGIN=0.07` queda sin
     efecto (solo inicializa el fallback `avg_vig` que se sobrescribe con 0.0).
   - **Transformación**: `scan`/`logit(p)` (~127-146) recorta `p` a
     `[1e-6, 1-1e-6]`; `sigmoid(x)`; `blend_log_odds(p_stat, p_market, w_stat)`
     recorta `w_stat` a `[0,1]` y devuelve
     `sigmoid(w×logit(p_stat) + (1-w)×logit(p_market))`.
   - **Peso efectivo**: `w_stat_base = _stat_weight(...)` (rango efectivo
     `[0.15, 0.25]` por el tope `min(0.25, MAX_STAT_WEIGHT=0.52, w)`; ver
     sección 4-5); luego `_adverse_selection_weight` atenúa si
     `|p_stat-p_market| > 0.18` (o >0.24 para Over con racha verificada
     `over_hits_l5>=4` o `streak>=5` y `proj>1.04×line`):
     `w_eff = w_base / (1 + ADVERSE_SELECTION_DAMPING=2.5 × (gap - umbral))`,
     con piso `MIN_STAT_WEIGHT=0.15` y sin superar `w_base`.
   - `p_final = blend_log_odds(p_stat, p_mkt, w_eff)` (~1140) por lado
     (`over` con `p_stat_over/p_mkt_over/best_over`; `under` con sus pares).
   - `EV = (1 - p_push) × (p_final × odds - 1)` (~1141); `p_push` es el de la
     distribución estadística del mercado; no se recalcula por mercado.
   - **Espacio/semántica**: `p_over/p_under` de `_finish` son condicionales a
     no-push; `p_mkt` Power no-vig de dos lados suma 1 y se trata también como
     probabilidad condicional a no-push; por tanto `p_final` es **condicional a
     no-push**, `predictions.p_model` guarda ese valor, y `predictions.p_push`
     se guarda aparte. La UI muestra `est_prob_pct = round(p_final×100,1)`
     (probabilidad final estimada) junto a `stats_prob_pct` (cruda),
     `market_prob_pct` y `calibrated_probability` histórica marcada como
     diagnóstico; el payload de la predicción guarda `model_probability=p_final`
     a precisión completa. `storage/predictions.py::record_predictions` (~578-603)
     toma `pick["model_probability"]` como `predictions.p_model`.
   - **Calibración**: no existe calibración post-hoc aplicada al servidor. La
     columna/campo `calibrated_probability` del `candidate_audit` histórico es
     `round(p_final, 6)` (nombre legado) y en observaciones/UI se marca como
     diagnóstico; no se usa para decidir ni para emitir picks. En el laboratorio
     la única calibración candidata es Platt L2 walk-forward (ver
     `docs/METODOLOGIA_SELECCION.md`), que no está conectada a producción.

8. **Probabilidad final que recibe la interfaz**
   - `evaluate_player_props` guarda en cada pick `model_probability=p_final`
     (float sin redondear para cálculo), `est_prob_pct=round(p_final*100,1)`
     (display), `push_probability=p_push`, `stats_prob_pct`,
     `market_prob_pct`, `market_probability=p_mkt`, `odds`, `line`.
   - `storage/predictions.py::record_predictions` persiste `p_model` (de
     `model_probability`), `p_market`, `p_push`, `odds`, `line`, snapshot de
     `picks` y `payload_json` del pick. La API pública `/api/nba/picks`
     (`api/server.py::_current_picks_payload` / `api_picks`, ~1852/2007)
     entrega el snapshot `picks` (sanitizado); la UI (`api/static/index.html`,
     ~2238, 2279-2282) muestra `est_prob_pct` como **Prob. estimada / Decisión
     final registrada**, `market_prob_pct`, `stats_prob_pct` y
     `calibrated_probability` sólo si existe con nota “solo diagnóstico”.
   - Observabilidad/auditoría lee `predictions.p_model` como
     `model_probability_recorded_at_issue`
     (`models/calibration_audit.py`, ~607-692) y lo etiqueta como probabilidad
     final registrada al emitir.

## 2. Tabla por mercado (recorrido y diferencias)

| Mercado (`stat_key`) | Proyección base | Distribución servida (`over_under_probability`) | Respaldo / notas |
|---|---|---|---|
| Puntos (`player_points`) | Minutos×tasa (EWMA 7/16 + shrinkage 180 + rotación + matchup + B2B + tope) | Normal truncada en 0, moment-matched, continuidad en línea entera | Misma familia si faltan inputs; sin especialización tracking |
| Rebotes (`player_rebounds`) | Minutos×tasa; mezcla 72/28 con `reb_chances×reb_pct_shrunk` | Gamma-Poisson bayesiana (`use_bayesian_gp=True`) | Si NB no válida → Poisson; sin tracking usa sólo minutos×tasa |
| Asistencias (`player_assists`) | Minutos×tasa; mezcla 75/25 con `potential_ast×conv_rate` | Gamma-Poisson bayesiana | Si NB no válida → Poisson; sin tracking usa sólo minutos×tasa |
| Triples (`player_threes`) | 70% `expected_3pa×shrunk_3p_pct` + 30% minutos×tasa | Beta-Binomial jerárquica sobre intentos 3PA (volumen NB/Poisson, 3P% Beta(36,64)) | Si `expected_3pa<=0.2` o `att_3p<5` → Gamma-Poisson; ambos usan `p_push` discreto |
| PRA/P+R/P+A/R+A | Minutos×tasa de la estadística combinada | `empirical_hybrid`: CDF empírica inclinada + Normal truncada (peso empírico <= 0.55) | <3 muestras → Normal truncada; `game_logs` del combinado ya suma componentes |

La proyección, `std`, `distribution`, `stat_weight`, `expected_minutes`,
`rate_per_min`, `push_probability`, etc. quedan en el payload congelado del
pick; el evaluador Fase 19 reconstruye alternativas sólo desde ese payload.

## 3. Producción, backtest, laboratorio antiguo y evaluador Fase 19

| Componente | Qué evalúa / cómo | Líneas / odds | Mezcla mercado | Uso actual |
|---|---|---|---|---|
| **Motor servido** (`models/hybrid_engine.py`, `models/quant_v4.py`, `models/distributions.py`) | Probabilidad final `predictions.p_model` por pick emitido | Líneas reales registradas al emitir; `p_market` Power no-vig | Sí, log-odds con `w_eff` acotado | Servido en API/UI y producción |
| **Backtest** (`models/backtest.py::run_walk_forward_backtest`) | Walk-forward point-in-time sobre `player_stats` cacheados; evalúa `p_over` de la distribución estadística con `project_minutes_and_rate` | **Líneas sintéticas** `floor(0.5×media+0.5×mediana)+0.5` (`.5` para evitar push), sin cuotas reales | **No** | Diagnóstico histórico de proyección/distribución; no prueba superioridad vs mercado, no ROI, no decisión Fase 19 |
| **Laboratorio antiguo** (`models/model_lab.py`, endpoint `/api/analytics/model-lab`) | Torneo retrospectivo sobre snapshots simplificados/game logs; `train_registry`; candidatos `current/poisson/negative_binomial/normal/empirical` | **Líneas sintéticas .5**; sin cuotas reales | **No**; sólo `p_over` de una distribución | Deprecado (`deprecated_approximation=True` en `api/research_routes.py::lab`, ~150-164); `current` en Puntos coincide con `normal` vía `over_under_probability` |
| **Evaluador Fase 19** (`tools/market_selection.py`, v3 exploratoria) | Compara `predictions.p_model` emitido vs candidatos reconstruidos en payload congelado y vs M0 sobre oportunidades canónicas con linaje/R8 en desarrollo (train/validación) | Líneas/cuotas reales al emitir; excluye sintéticas | Sí en contraste con M0 y `stat_weight` registrado; contrastes sin M0 separados con/sin unilaterales; holdout sin métricas en cierre B | Laboratorio API `/api/analytics/market-selection`; sólo compara/explora, no confirma ni cambia producción |

### Configuración declarada vs consumida vs desconectada

| Parámetro | Declarado | Consumido realmente | Estado / efecto |
|---|---|---|---|
| `active_weights` / `model_registry` | `model_lab` genera `active_weights` en snapshots `model_registry` | `utils/model_identity.py::active_model_registry` devuelve `None`; `api/server.py::perform_refresh` pasa `None`; `models/hybrid_engine.py` usa `{"current":1.0}` si no hay registro y sólo activa `ensemble_weights` si `market_registry.ensemble_promoted` | **Desconectado** de producción; `active_weights` no afecta `p_model` |
| `MARKET_STAT_WEIGHTS` | `config.py` base 0.36/0.35/0.33/0.30/0.35/0.34/0.33/0.32 | `hybrid_engine._stat_weight` base por mercado; luego resta liquidez y aplica `min(0.25, …)` | Consumido, pero recortado por 0.25 (defecto documentado) |
| `WEIGHT_STATS` | 0.45 | Sólo fallback `MARKET_STAT_WEIGHTS.get(stat_key, WEIGHT_STATS)` | No usado si el mercado está en el mapa |
| `WEIGHT_MARKET` | 0.55 | Sin referencias en el código (grep) | **Desconectado/declarativo** |
| `MAX_STAT_WEIGHT` | 0.52 | Consumido dentro de `_stat_weight` y `elif` bonos, pero luego `min(0.25, MAX_STAT_WEIGHT, w)` | Inoperante en la práctica frente a 0.25 |
| `STABLE_ROLE_STAT_WEIGHT_BONUS` | 0.0 | Sumado en `_stat_weight` si rol estable; con 0.0 no aporta; el tope 0.25 también limitaría | Consumido pero nulo |
| `LOW_SAMPLE_MAX_STAT_WEIGHT` | 0.22 | `_stat_weight` si `is_low_sample` o `return_from_injury` (antes del 0.25) | Efectivo (<=0.22) |
| `LIQUIDITY_STAT_PENALTY` | 0.04 | `_stat_weight`: resta `LIQUIDITY_STAT_PENALTY * max(0, min(5, n_books) - 1)` = `0.04 * max(0, min(5, n_books) - 1)` (máximo 4 reducciones: n_books=6+ resta 0.16) | Efectivo |
| `MIN_STAT_WEIGHT` | 0.15 | `_stat_weight` piso y `_adverse_selection_weight` piso | Efectivo (rango final `[0.15, 0.25]`) |
| `ADVERSE_SELECTION_GAP` / `STREAK_GAP` / `WARN_GAP` / `DAMPING` | 0.18 / 0.18 / 0.22 / 2.5 | `_adverse_selection_weight` | `ADVERSE_SELECTION_GAP=0.18` efectivo; `ADVERSE_SELECTION_STREAK_GAP=0.18` es **igual** al umbral general, por lo que la excepción por racha es **inoperante** (nunca cambia el umbral). El docstring de `_adverse_selection_weight` menciona 0.24, valor que no coincide con la configuración ni con el código; no se modificó el docstring/código en cierre B, se documenta la discrepancia. |
| `MAX_TOTAL_ADJUSTMENT` / `MAX_STAR_ABSENCE_ADJUSTMENT` | 0.15 / 0.22 | Tope de proyección total (`role_elevation=="high"` permite 1.22) | Efectivo |
| `COMBINED_EMPIRICAL_MAX_WEIGHT` | 0.55 | `models/distributions.py` usa literal `min(0.55, arr.size/30.0)`; no lee la constante de `config` | **Sin consumidor** (declarado no consumido; coincide numéricamente por casualidad) |
| `USE_BAYESIAN_GP` (implícito `dist_extra["use_bayesian_gp"]`) | Siempre `True` en `project_minutes_and_rate` | `over_under_probability` para Rebotes/Asistencias/Triples fallback | Efectivo; `negative_binomial_over_under` queda como rama si se pasa `False` fuera de producción |

## 4. Fórmula de mezcla, pesos efectivos y relación con M0

Para un lado con probabilidad estadística condicional `p_stat ∈ (0,1)`
(después de `_finish`), probabilidad de mercado no-vig Power `p_mkt ∈ (0,1)` y
peso `w_eff`:

```text
logit_ε(p) = ln(clip(p, ε, 1-ε) / (1 - clip(p, ε, 1-ε))),  ε = 1e-6
p_final = σ( w_eff · logit_ε(p_stat) + (1 - w_eff) · logit_ε(p_mkt) )
σ(x) = 1 / (1 + exp(-x))
EV = (1 - p_push) · (p_final · odds - 1)
```

No hay otro clipping de `p_final` aparte del implícito en `sigmoid` (rango
abierto `(0,1)`); no hay ajuste posterior de `p_final`. `p_push` se calcula en
la distribución estadística (para líneas enteras; en medias líneas suele ser
0) y sólo entra en EV y en `push_probability`; `p_final` permanece condicional
a no-push.

**Peso efectivo permitido**

- `_stat_weight` (`models/hybrid_engine.py:591-610`):
  `base = MARKET_STAT_WEIGHTS[stat_key]` (0.30–0.36; fallback `WEIGHT_STATS=0.45`),
  `w = base - 0.04 * max(0, min(5, n_books) - 1)` (penalización por libros con
  **máximo 4 reducciones**, `n_books>=6` resta 0.16; la fórmula escrita previa
  `0.04·min(5, n_books-1)` era incorrecta); si muestra baja o regreso de
  lesión `w = min(w, 0.22)`; si rol estable `w = min(0.52, w + 0.0)` (bonus
  actual 0); retorno `max(0.15, min(0.25, 0.52, w))`.
- `_adverse_selection_weight`: si `gap=|p_stat-p_mkt| > umbral` (0.18), `w_eff =
  max(0.15, min(w_base, w_base/(1+2.5·(gap-umbral))))`. Para `side=="over"` con
  racha `over_hits_l5>=4` o `streak>=5` y `proj>1.04×line` el código intenta usar
  `ADVERSE_SELECTION_STREAK_GAP`, pero esa constante vale **0.18 igual que
  `ADVERSE_SELECTION_GAP`**, de modo que la excepción por racha es
  **inoperante**; el docstring menciona 0.24, discrepancia documentada sin
  cambiar el comportamiento. `adverse_selection_risk` se marca si
  `gap>=ADVERSE_SELECTION_WARN_GAP=0.22`.
- Por tanto, para los mercados de props, `w_eff ∈ [0.15, 0.25]` (el valor
  concreto depende de libros, muestra/lesión y brecha). Rangos por mercado
  antes de selección adversa (`_stat_weight`; con libros 1..6):

| Mercado | Base | n_books=1 | 2 | 3 | 4 | 5 | 6 | Muestra baja/regreso lesión (n=1 / n=6) | Rango final con selección adversa |
|---|---:|---:|---:|---:|---:|---:|---:|---|---|
| Puntos | 0.36 | 0.25 | 0.25 | 0.25 | 0.24 | 0.20 | 0.20 | 0.22 / 0.20 | [0.15, 0.25] |
| Rebotes | 0.35 | 0.25 | 0.25 | 0.25 | 0.23 | 0.19 | 0.19 | 0.22 / 0.19 | [0.15, 0.25] |
| Asistencias | 0.33 | 0.25 | 0.25 | 0.25 | 0.21 | 0.17 | 0.17 | 0.22 / 0.17 | [0.15, 0.25] |
| Triples | 0.30 | 0.25 | 0.25 | 0.22 | 0.18 | 0.15 | 0.15 | 0.22 / 0.15 | [0.15, 0.25] |
| PRA | 0.35 | 0.25 | 0.25 | 0.25 | 0.23 | 0.19 | 0.19 | 0.22 / 0.19 | [0.15, 0.25] |
| P+R | 0.34 | 0.25 | 0.25 | 0.25 | 0.22 | 0.18 | 0.18 | 0.22 / 0.18 | [0.15, 0.25] |
| P+A | 0.33 | 0.25 | 0.25 | 0.25 | 0.21 | 0.17 | 0.17 | 0.22 / 0.17 | [0.15, 0.25] |
| R+A | 0.32 | 0.25 | 0.25 | 0.24 | 0.20 | 0.16 | 0.16 | 0.22 / 0.16 | [0.15, 0.25] |

(VERIFICADO EN CÓDIGO con ejecución de `_stat_weight` sobre `config` de
staging/checkout; staging fija `GAME_LOGS_LAST_N` distinto pero no cambia
estos pesos base.)

**¿M0 pertenece a la familia de M2?** Depende de qué se llame familia:

- **Familia hipotética de pesos libres**: para `p_stat` fijo y
  `w ∈ [0,1]`, `g(w)=σ(w·logit(p_stat)+(1-w)·logit(p_mkt))`. En `w=0`,
  `g(0)=p_mkt` (M0), y `g` es monótona en `w` si `p_stat≠p_mkt`; M0 es el
  **punto frontera anidado** de esa familia libre (con el `clip` ε, `g(0)` es
  exactamente `p_mkt` si `p_mkt∈(ε,1-ε)`). En ese sentido matemático M0
  pertenece a la familia de mezclas log-odds de dos componentes.
- **Modelo M2 realmente servido (peso fijo con restricciones)**: el servidor
  no optimiza `w` libre; usa `p_stat` del motor congelado y
  `w_eff ∈ [0.15, 0.25]`. Para `p_stat≠p_mkt`, `w_eff≥0.15` implica
  `p_final = g(w_eff) ≠ g(0) = M0` (por monotonicidad estricta de `g`). M0
  **no** es un resultado alcanzable por el modelo servido bajo sus parámetros
  permitidos; sólo coincide numéricamente si `p_stat=p_mkt` o si se permitiera
  `w=0` (no permitido). Por eso el evaluador compara `served` contra `m0`
  emparejado y no asume que M2 contenga a M0.

Ejemplo numérico (VERIFICADO EN CÓDIGO, `blend_log_odds`): con
`p_stat=0.70`, `p_mkt=0.50`, `w=0` da `0.5` (M0); `w=0.15` da `0.531731`;
`w=0.20` da `0.542264`; `w=0.25` da `0.552759`.

**Semántica condicional**: `p_final`, `p_stat`, `p_mkt` y las métricas del
evaluador son condicionales a no-push (`PROBABILITY_SPACE`); `EV` es
incondicional en el sentido de que multiplica por `(1-p_push)` pero usa
`p_final` condicional. No se debe comparar una probabilidad condicional con una
incondicional sin etiquetar la transformación `p_uncond=p_cond×(1-p_push)`.

## 5. Tope `min(0.25, MAX_STAT_WEIGHT, w)` en `_stat_weight`

- **Cuándo apareció**: `git log -S "min(0.25" -- models/hybrid_engine.py`
  devuelve sólo el commit inicial publicado `3f6cd05` (2026-12-14); `git blame`
  líneas 591-610 atribuye todo el bloque a `3f6cd05`. No hay historial Git
  anterior en este repositorio para fechar una introducción previa. El commit
  inicial ya incluye la línea; el código de la instalación histórica no se
  modificó ni se auditó en esta fase.
- **Motivación documentada**: no hay comentario dentro de `_stat_weight` que
  explique el `0.25`; `CHANGELOG_v4.2.3.md` describe un bonus de rol estable
  `+0.10` con tope `MAX_STAT_WEIGHT=0.52`, pero en el código actual
  `STABLE_ROLE_STAT_WEIGHT_BONUS=0.0` y el retorno final aplica `0.25`.
  `tests/test_v423.py::test_stat_weight_rewards_stable_role_and_caps_at_052`
  (nombre que menciona 0.52) afirma en realidad `base==0.25`, `stable==0.25`
  y con base monkeypatcheada `0.45` devuelve `0.25`, por lo que el test
  consagra el tope 0.25. No existe evidencia de intención (comentario, commit,
  issue) que explique el 0.25. **Intención no determinada.**
- **Valores de configuración limitados**: `MARKET_STAT_WEIGHTS` 0.30–0.36
  (todos >0.25 en el primer libro), `MAX_STAT_WEIGHT=0.52` (inoperante),
  `STABLE_ROLE_STAT_WEIGHT_BONUS=0.0` (además nulo), la rama `elif` de rol
  estable y cualquier bonificación futura quedan sin efecto práctico mientras
  el tope 0.25 permanezca; `LOW_SAMPLE_MAX_STAT_WEIGHT=0.22` y
  `MIN_STAT_WEIGHT=0.15` sí se aplican.
- **Efecto sobre probabilidades y comparación con M0**: el peso deportivo
  efectivo nunca supera 0.25 (antes de selección adversa; después puede bajar
  hasta 0.15). Por tanto `p_final` está siempre entre 75% y 85% (en log-odds)
  de M0 y como máximo 15–25% del componente estadístico; la distancia
  log-odds a M0 está acotada por `w_eff·|logit(p_stat)-logit(M0)|`. Esto limita
  la capacidad del modelo de separarse de M0, hace a M2 más conservador frente
  al mercado y puede hacer más difícil superar a M0 en Brier/LogLoss cuando la
  señal estadística es buena; a la vez reduce el riesgo de discrepancias
  extremas. No se modificó el tope ni se preparó cambio en el árbol servido;
  cualquier corrección aislada queda como propuesta documental (requeriría
  revisar `MAX_STAT_WEIGHT`/bonus, nuevo fingerprint, trial/evaluación y
  baseline explícitos).

## 6. Diferencias de identidad y alcance de Fase 19

- `utils/model_identity.py::model_fingerprint` recorre `models/*.py`,
  `collectors/*.py`, `utils/*.py` (sólo archivos `.py` de primer nivel, no
  subdirectorios) y `effective_config_values()` (variables mayúsculas de
  `config.py` no excluidas por `_EXCLUDED`, excluyendo además cualquier nombre
  con prefijo `ODDS_API_`). La lista completa y exacta de variables cubiertas
  (86) y excluidas (31 de `_EXCLUDED` + 4 `ODDS_API_*`) está en
  [docs/FINGERPRINT_Y_OPERACION.md](FINGERPRINT_Y_OPERACION.md); cambiar
  cualquier valor cubierto durante un experimento cambia el fingerprint y
  pausa recomendaciones (`state=changed`) sin cerrar ni reescribir el trial.
- El diff `9a42bd4..99d39ab` (Fase 19 publicada) contiene 13 archivos:
  `GUIA_4.3.md`, `README.md`, `api/research_routes.py`,
  `api/static/index.html`, `api/static/market_selection_logic.js` (nuevo),
  `api/static/research.js`, `api/static/theme.css`,
  `docs/EJEMPLOS_SANITIZADOS.md`, `docs/METODOLOGIA_SELECCION.md` (nuevo),
  `tests/market_selection_ui.test.cjs` (nuevo),
  `tests/phase19_ui_e2e.test.cjs` (nuevo),
  `tests/test_phase19_market_selection.py` (nuevo),
  `tools/market_selection.py` (nuevo). Ninguno está en `models/`,
  `collectors/`, `utils/` ni `config.py`; el fingerprint servido de staging no
  cambió (`a3d944…`). El evaluador usa `evaluation_code_sha256` (SHA de
  `tools/market_selection.py`), `policy_definition_sha256` y
  `dataset_digest` propios, sin alterar exclusiones del fingerprint del modelo.
- Los cambios del evaluador (v3 exploratoria en cierre B, wrapper offline,
  pruebas y docs) se mantienen fuera de las carpetas cubiertas por
  `model_fingerprint`. En cierre B, Parte II sí modifica únicamente
  `models/hybrid_engine.py` (comentario de ancla unilateral, marca
  observacional, bloqueo unilateral incondicional y campos nuevos
  `payload_contract_v2`), por lo que el fingerprint de bytes de `models/`
  cambia (`18e5b61d…` → `fa23b05f…` en checkout) sin alterar `p_final`, EV,
  Tier, pesos, `_EXCLUDED` ni `config.py`; no se hizo rebaseline ni se
  sincronizó staging. Ver `docs/NOTAS_CORRECCION_FASE19_B.md`.

## 7. Disponibilidad, push y ajustes posteriores

- **Disponibilidad R7**: política `availability_both_teams_submitted_v1`
  (`utils/availability_policy.py`): el reporte oficial debe existir, ser
  parseable, fresco (`<=180 min`), `report_at <= issued_at`; ambos equipos
  `submitted`; ausencia/`not_submitted` deja el evento `unknown` y excluye sus
  props (nunca “sano”). La UI/API reporta unidades separadas (eventos,
  registros equipo-partido, equipos únicos, ofertas/oportunidades). Además las
  reglas de identidad/conflicto de horario y lesiones del jugador descritas en
  la sección 1 excluyen o fuerzan revisión.
- **Push**: las distribuciones calculan `p_push` en líneas enteras (Poisson,
  NB, GP, BetaBinomial y Normal truncada con continuidad; empírica híbrida con
  masa exacta en línea entera); `VOID`/push queda fuera de Brier/LogLoss del
  evaluador; `EV` usa `(1-p_push)`; la interfaz/payload exhibe
  `push_probability`/`push_prob_pct`; no se confunde con `EXCLUDED`.
- **Ajustes posteriores a la mezcla**: sólo `EV`, `Tier`
  (`classify_tier`), `needs_review`/bloqueo, `kelly_uncertainty_haircut`,
  `compute_alpha_score` y stake; no existe recalibración ni reemplazo de
  `p_final` antes de guardar `predictions.p_model` y snapshot `picks`.
- **Contrato de payload v2 (cierre B)**: se añaden campos nuevos sin cambiar
  los antiguos: `payload_contract_version="payload_contract_v2"`,
  `p_stat_over_full_precision`, `p_stat_under_full_precision`,
  `p_market_over_full_precision`, `p_market_under_full_precision`,
  `w_base_full_precision`, `w_eff_full_precision`,
  `push_probability_full_precision`, `projection_full_precision`,
  `std_full_precision`, `n_books`, `anchor_kind`,
  `raw_market_implied_probability` y `raw_market_implied_prob_pct`, en pick y
  `candidate_audit` cuando se calculan. Las filas históricas conservan su
  contrato; no se inventa precisión retrospectiva. La regresión dorada
  confirma que `p_final`, EV y Tier no cambian en dos lados ni en un lado, y
  que el único cambio intencional es el bloqueo unilateral incondicional
  (`stake=0`, no `BETTABLE`) cuando `BLOCK_NEEDS_REVIEW_STAKE=false`; si ese
  bloqueo evita consumir exposición acumulada, el stake de señales posteriores
  del mismo ciclo puede subir como efecto esperado de riesgo, nunca por cambio
  de probabilidades.
