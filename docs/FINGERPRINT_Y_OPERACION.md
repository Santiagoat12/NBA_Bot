# Fingerprint, configuración efectiva y operación

Documento verificado contra `utils/model_identity.py` (sin modificar
`_EXCLUDED`). `model_fingerprint()` cubre los archivos `.py` de primer nivel de
`models/`, `collectors/` y `utils/` (no subdirectorios) **más**
`effective_config_values()`, que incluye las variables mayúsculas de
`config.py` que no estén en `_EXCLUDED`, no empiecen por `_` ni por `ODDS_API_`
y sean de tipo `str`, `int`, `float`, `bool`, `dict` o `list`.
`effective_config_sha256()` resume exactamente esos mismos valores.

## 1. Lista exacta de variables cubiertas por el fingerprint (86)

```text
ADVERSE_SELECTION_DAMPING, ADVERSE_SELECTION_GAP,
ADVERSE_SELECTION_STREAK_GAP, ADVERSE_SELECTION_WARN_GAP,
ALLOW_ONE_SIDED_PROPS, ASSIST_CONVERSION_PRIOR, BETANO_MIN_EVENTS,
BET_ODDS_MAX_DEVIATION, BLOCK_NEEDS_REVIEW_STAKE, BOOTSTRAP_SAMPLES,
BOOTSTRAP_SEED, COMBINED_EMPIRICAL_MAX_WEIGHT, ENABLE_GAME_PICKS,
ENABLE_PARLAYS, ENABLE_TRACKING_STATS, EV_SHRINKAGE_Z,
EWMA_HALFLIFE_MINUTES, EWMA_HALFLIFE_RATE, GAME_LOGS_LAST_N,
INITIAL_BANKROLL_COP, KAMBI_FRESHNESS_SECONDS, KELLY_FRACTIONS, K_EDGE,
LIQUIDITY_STAT_PENALTY, LIVE_BACKOFF_BASE_SECONDS, LIVE_BACKOFF_MAX_SECONDS,
LIVE_CACHE_SECONDS, LIVE_FINAL_REFRESH_SECONDS, LIVE_POLL_SECONDS,
LIVE_PREGAME_WINDOW_MINUTES, LIVE_PROVIDER_TIMEOUT_SECONDS,
LIVE_SCOREBOARD_CACHE_SECONDS, LIVE_STALE_SECONDS, LIVE_TRACKING_ENABLED,
LIVE_TRACKING_SCOPE, LOW_SAMPLE_MAX_STAT_WEIGHT, MARKET_STAT_WEIGHTS,
MAX_DAILY_EXPOSURE_PCT, MAX_INJURY_BUMP, MAX_MARKET_EXPOSURE_PCT,
MAX_PARLAY_ODDS, MAX_PLAYER_EXPOSURE_PCT, MAX_STAKE_PCT,
MAX_STAR_ABSENCE_ADJUSTMENT, MAX_STAT_WEIGHT, MAX_TOTAL_ADJUSTMENT,
MINUTES_VOLATILITY_CV, MIN_GAME_LOGS, MIN_STAKE_COP, MIN_STAT_WEIGHT,
MODEL_POLICY, ONE_SIDED_MARGIN, PAPER_TARGET_CALIBRATION_TOTAL,
PAPER_TARGET_CLV_TOTAL, PAPER_TARGET_TIER_A, PAPER_TARGET_TIER_B,
PAPER_TARGET_TIER_C, PARLAY_CORRELATION_PENALTY, PICKS_MAX_AGE_MIN,
QUOTE_MAX_AGE_MIN, RATE_SHRINK_MINUTES, RETURN_INJURY_GAP_DAYS,
RETURN_INJURY_HARD_GAP_DAYS, STABLE_ROLE_MAX_MINUTES_CV, STABLE_ROLE_MIN_GP,
STABLE_ROLE_STAT_WEIGHT_BONUS, STD_SHRINK_K, THREE_PT_PRIOR_PCT,
THREE_PT_PRIOR_STRENGTH, TIER_A_MAX_ODDS, TIER_A_MIN_EV, TIER_A_MIN_ODDS,
TIER_A_MIN_PROB, TIER_B_MAX_ODDS, TIER_B_MIN_EV, TIER_B_MIN_ODDS,
TIER_B_MIN_PROB, TIER_C_MAX_ODDS, TIER_C_MIN_EV, TIER_C_MIN_ODDS,
TIER_C_MIN_PROB, TIMEZONE, TRIAL_DAYS, VERSION, WEIGHT_MARKET,
WEIGHT_STATS
```

Notas: `KELLY_A`, `KELLY_B` y `KELLY_C` se leen en `config.py` para construir
el diccionario `KELLY_FRACTIONS`, que es la clave cubierta; `LIVE_*`,
`PICKS_MAX_AGE_MIN`, `QUOTE_MAX_AGE_MIN`, `TIMEZONE`, `GAME_LOGS_LAST_N`,
`BOOTSTRAP_*`, `INITIAL_BANKROLL_COP`, `MAX_STAKE_PCT`, `MIN_STAKE_COP`,
`ENABLE_GAME_PICKS`, `ENABLE_TRACKING_STATS`, `BLOCK_NEEDS_REVIEW_STAKE`,
`ALLOW_ONE_SIDED_PROPS` y los parámetros estadísticos/de riesgo sí entran.

## 2. Lista exacta de nombres excluidos por `_EXCLUDED` (31)

```text
ALLOWED_HOSTS, API_BASE_URL, API_HOST, API_PORT, API_TOKEN, AUTO_REFRESH,
CLOSING_LOOKAHEAD_MIN, CLOSING_POLL_SECONDS, DB_PATH, DEBUG_HTML_DIR,
ENABLE_AUTO_SETTLEMENT, ENABLE_CLOSING_SCHEDULER, KAMBI_DEBUG_SAMPLE,
KAMBI_DETAIL_WORKERS, KAMBI_MAX_PROP_EVENTS, ODDS_API_KEY, ODDS_HISTORY_DAYS,
POSITIONS_TTL_DAYS, REFRESH_INTERVAL_MIN, SCRAPER_BACKOFF_BASE,
SCRAPER_BURST, SCRAPER_MAX_RETRIES, SCRAPER_REQUESTS_PER_SECOND,
SCRAPER_TIMEOUT, SETTLEMENT_CONFIRM_SECONDS, SETTLEMENT_MAX_GAMES,
SETTLEMENT_POLL_SECONDS, SNAPSHOT_RETENTION_DAYS, STATS_TTL_HOURS,
TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
```

Además, `effective_config_values()` excluye por prefijo explícito cualquier
nombre `ODDS_API_*`; con la configuración actual esto excluye
`ODDS_API_BOOKMAKERS`, `ODDS_API_CACHE_MIN`, `ODDS_API_DAILY_CREDITS` y
`ODDS_API_MIN_REMAINING`. Los schedulers y variables operativas
(`AUTO_REFRESH`, `REFRESH_INTERVAL_MIN`, `ENABLE_AUTO_SETTLEMENT`,
`SETTLEMENT_*`, `ENABLE_CLOSING_SCHEDULER`, `CLOSING_*`) están excluidos del
fingerprint y del hash de configuración efectiva; cambiarlos no debe cambiar el
fingerprint (por eso el cambio de defaults operativos de la Parte IV se
verifica contra el hash).

## 3. Advertencia operativa

Cambiar cualquier valor cubierto por el fingerprint durante un experimento
prospectivo cambia `model_fingerprint()` (aunque la fórmula de `p_final` no
cambie), deja el baseline incompatible y pone las recomendaciones en pausa
(`state=changed` / `baseline_fingerprint_mismatch`) sin cerrar ni reescribir el
experimento. No se rebaselinea automáticamente. Si se evalúan emisiones
antiguas, debe usarse `--runtime-root`/`NBA_RUNTIME_ROOT` apuntando al runtime
verificado que las produjo, para que el fingerprint y el hash de configuración
efectiva sean los de origen y no los del checkout nuevo; las filas de otro
fingerprint se reportan como excluidas por fingerprint, nunca como ausencia de
datos.

Los defaults operativos de `AUTO_REFRESH`, `ENABLE_AUTO_SETTLEMENT` y
`ENABLE_CLOSING_SCHEDULER` son `false` tras la Parte IV (commit separado); esta
lista de variables cubiertas/excluidas no cambia y el fingerprint permanece
igual tras ese commit.
