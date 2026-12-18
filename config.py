"""Configuracion central de NBA Quant Bot Colombia.

Version 4.2.4. Todos los valores sensibles se leen desde variables de entorno /
``.env``. El archivo ``.env`` real NUNCA debe subirse al repositorio.
"""

import os
import re
from dotenv import load_dotenv

load_dotenv()

VERSION = "4.3.0"
TRIAL_DAYS = 14
ENABLE_AUTO_SETTLEMENT = os.getenv("ENABLE_AUTO_SETTLEMENT", "false").lower() in {"1", "true", "yes", "on"}
SETTLEMENT_POLL_SECONDS = max(60, int(os.getenv("SETTLEMENT_POLL_SECONDS", "300")))
SETTLEMENT_CONFIRM_SECONDS = 120
SETTLEMENT_MAX_GAMES = 12
ENABLE_PARLAYS = False
MODEL_POLICY = "trial-2026-12-v1"
# Paid reference calls only run on explicit user action.
ODDS_API_BOOKMAKERS = os.getenv("ODDS_API_BOOKMAKERS", "pinnacle,betano_uk,betfair_ex_eu,unibet_uk,fanduel,draftkings")
ODDS_API_DAILY_CREDITS = int(os.getenv("ODDS_API_DAILY_CREDITS", "20"))
ODDS_API_MIN_REMAINING = int(os.getenv("ODDS_API_MIN_REMAINING", "10"))
ODDS_API_CACHE_MIN = int(os.getenv("ODDS_API_CACHE_MIN", "15"))
QUOTE_MAX_AGE_MIN = int(os.getenv("QUOTE_MAX_AGE_MIN", "30"))

TIMEZONE = os.getenv("TIMEZONE", "America/Bogota")

_PLACEHOLDERS = {
    "",
    "tu_token_aqui",
    "tu_chat_id_aqui",
    "changeme",
    "your_token_here",
    "your_chat_id_here",
}


def _clean_env(name: str) -> str:
    value = (os.getenv(name, "") or "").strip()
    return "" if value.lower() in _PLACEHOLDERS else value


def telegram_token_valid(token: str = "") -> bool:
    value = (token or "").strip()
    return bool(re.fullmatch(r"\d{6,}:[A-Za-z0-9_-]{30,}", value))


def telegram_chat_valid(chat_id: str = "") -> bool:
    return bool(re.fullmatch(r"-?\d{3,}", (chat_id or "").strip()))


# ---------------------------------------------------------------------------
# Credenciales / API
# ---------------------------------------------------------------------------
TELEGRAM_BOT_TOKEN = _clean_env("TELEGRAM_BOT_TOKEN")
_chat_raw = _clean_env("TELEGRAM_CHAT_ID")
TELEGRAM_CHAT_ID = _chat_raw if telegram_chat_valid(_chat_raw) else ""
ODDS_API_KEY = _clean_env("ODDS_API_KEY")

# Token obligatorio para escrituras, /api/nba/contrast y endpoints financieros.
API_TOKEN = _clean_env("API_TOKEN")
ALLOWED_HOSTS = [
    h.strip()
    for h in os.getenv("ALLOWED_HOSTS", "127.0.0.1,localhost").split(",")
    if h.strip()
]

API_HOST = os.getenv("API_HOST", "127.0.0.1")
API_PORT = int(os.getenv("API_PORT", "8000"))
API_BASE_URL = os.getenv("API_BASE_URL", f"http://{API_HOST}:{API_PORT}")

# ---------------------------------------------------------------------------
# Persistencia
# ---------------------------------------------------------------------------
DB_PATH = os.getenv("DB_PATH", "data/nba_quant_v3.sqlite")
REFRESH_INTERVAL_MIN = int(os.getenv("REFRESH_INTERVAL_MIN", "20"))
AUTO_REFRESH = os.getenv("AUTO_REFRESH", "false").lower() in {"1", "true", "yes", "on"}
STATS_TTL_HOURS = float(os.getenv("STATS_TTL_HOURS", "6"))
POSITIONS_TTL_DAYS = int(os.getenv("POSITIONS_TTL_DAYS", "30"))
ODDS_HISTORY_DAYS = int(os.getenv("ODDS_HISTORY_DAYS", "30"))
# Retencion temporal de snapshots (dias). Los referenciados por predicciones,
# observaciones o experimentos nunca se podan; tampoco los snapshots inmutables.
SNAPSHOT_RETENTION_DAYS = int(os.getenv("SNAPSHOT_RETENTION_DAYS", "30"))
PICKS_MAX_AGE_MIN = int(os.getenv("PICKS_MAX_AGE_MIN", "30"))
ENABLE_GAME_PICKS = os.getenv("ENABLE_GAME_PICKS", "false").lower() in {"1", "true", "yes", "on"}
ENABLE_CLOSING_SCHEDULER = os.getenv("ENABLE_CLOSING_SCHEDULER", "false").lower() in {"1", "true", "yes", "on"}
CLOSING_LOOKAHEAD_MIN = int(os.getenv("CLOSING_LOOKAHEAD_MIN", "5"))
CLOSING_POLL_SECONDS = int(os.getenv("CLOSING_POLL_SECONDS", "45"))

# Seguimiento live local de registros nuevos compatibles (provisional, nunca R8 final).
# El navegador consulta /api/bets/live solo cuando "Mis apuestas" está visible;
# el servidor reutiliza caché/backoff por partido y cesa al cerrar la pestaña,
# apagar WSL o detener la API (no hay scheduler de resultados live).
LIVE_TRACKING_ENABLED = os.getenv("LIVE_TRACKING_ENABLED", "true").lower() in {"1", "true", "yes", "on"}
LIVE_POLL_SECONDS = max(5, int(os.getenv("LIVE_POLL_SECONDS", "15")))
LIVE_CACHE_SECONDS = max(5, int(os.getenv("LIVE_CACHE_SECONDS", "15")))
LIVE_STALE_SECONDS = max(10, int(os.getenv("LIVE_STALE_SECONDS", "45")))
LIVE_SCOREBOARD_CACHE_SECONDS = max(10, int(os.getenv("LIVE_SCOREBOARD_CACHE_SECONDS", "30")))
LIVE_BACKOFF_BASE_SECONDS = max(5, int(os.getenv("LIVE_BACKOFF_BASE_SECONDS", "15")))
LIVE_BACKOFF_MAX_SECONDS = max(30, int(os.getenv("LIVE_BACKOFF_MAX_SECONDS", "120")))
LIVE_PROVIDER_TIMEOUT_SECONDS = max(5, int(os.getenv("LIVE_PROVIDER_TIMEOUT_SECONDS", "12")))
LIVE_PREGAME_WINDOW_MINUTES = max(1, int(os.getenv("LIVE_PREGAME_WINDOW_MINUTES", "30")))
LIVE_FINAL_REFRESH_SECONDS = max(60, int(os.getenv("LIVE_FINAL_REFRESH_SECONDS", "300")))
LIVE_TRACKING_SCOPE = "local_tracking_v1"

# ---------------------------------------------------------------------------
# Bankroll y riesgo (conservador, sin forzar MIN_STAKE_COP)
# ---------------------------------------------------------------------------
INITIAL_BANKROLL_COP = float(os.getenv("INITIAL_BANKROLL_COP", "30000"))
MAX_STAKE_PCT = float(os.getenv("MAX_STAKE_PCT", "0.02"))
MIN_STAKE_COP = int(os.getenv("MIN_STAKE_COP", "500"))
MAX_DAILY_EXPOSURE_PCT = float(os.getenv("MAX_DAILY_EXPOSURE_PCT", "0.06"))
MAX_PLAYER_EXPOSURE_PCT = float(os.getenv("MAX_PLAYER_EXPOSURE_PCT", "0.05"))
MAX_MARKET_EXPOSURE_PCT = float(os.getenv("MAX_MARKET_EXPOSURE_PCT", "0.08"))
MAX_PARLAY_ODDS = float(os.getenv("MAX_PARLAY_ODDS", "2.50"))
PARLAY_CORRELATION_PENALTY = 0.85

# Fracciones de Kelly por Tier.
KELLY_FRACTIONS = {
    "A": float(os.getenv("KELLY_A", "0.10")),
    "B": float(os.getenv("KELLY_B", "0.06")),
    "C": float(os.getenv("KELLY_C", "0.03")),
}

# Bloqueo operativo: picks con needs_review=True reciben stake=0 (solo inspeccion).
BLOCK_NEEDS_REVIEW_STAKE = os.getenv("BLOCK_NEEDS_REVIEW_STAKE", "true").lower() in {"1", "true", "yes", "on"}
# Tolerancia maxima de desviacion entre cuota manual en /bet y cuota del pick.
BET_ODDS_MAX_DEVIATION = float(os.getenv("BET_ODDS_MAX_DEVIATION", "0.15"))

# ---------------------------------------------------------------------------
# Modelo hibrido (hiperparametros estadisticos fijos para evitar p-hacking)
# ---------------------------------------------------------------------------
WEIGHT_MARKET = 0.55
WEIGHT_STATS = 0.45

# Peso base de la estadistica en log-odds (el resto es mercado Power no-vig).
# Calibrar mediante walk-forward cuando exista historial de CLV/resultados.
MARKET_STAT_WEIGHTS = {
    "player_points": 0.36,
    "player_rebounds": 0.35,
    "player_assists": 0.33,
    "player_threes": 0.30,
    "player_pra": 0.35,
    "player_pr": 0.34,
    "player_pa": 0.33,
    "player_ra": 0.32,
}
LIQUIDITY_STAT_PENALTY = 0.04
MIN_STAT_WEIGHT = 0.15
MAX_STAT_WEIGHT = 0.52
LOW_SAMPLE_MAX_STAT_WEIGHT = 0.22
# Bonus de peso estadistico cuando el rol es estable (gp>=15, CV minutos<0.18).
STABLE_ROLE_STAT_WEIGHT_BONUS = 0.0
STABLE_ROLE_MIN_GP = 15
STABLE_ROLE_MAX_MINUTES_CV = 0.18

# Incertidumbre del edge y contraccion contra winner's curse.
BOOTSTRAP_SAMPLES = int(os.getenv("BOOTSTRAP_SAMPLES", "300"))
BOOTSTRAP_SEED = int(os.getenv("BOOTSTRAP_SEED", "42"))
K_EDGE = 2.0
EV_SHRINKAGE_Z = 0.50

# Shrinkage jerarquico de varianza por posicion (en espacio sigma^2).
STD_SHRINK_K = 5
MIN_GAME_LOGS = int(os.getenv("MIN_GAME_LOGS", "5"))
GAME_LOGS_LAST_N = int(os.getenv("GAME_LOGS_LAST_N", "25"))
MAX_INJURY_BUMP = 0.12
MAX_TOTAL_ADJUSTMENT = 0.15
# Tope ampliado solo cuando el rol del jugador se eleva por bajas de estrellas.
MAX_STAR_ABSENCE_ADJUSTMENT = 0.22
ONE_SIDED_MARGIN = 0.07
# Guardas estadisticas y de teoria de juegos contra falsos positivos (fijas).
ADVERSE_SELECTION_GAP = 0.18
# Un Over con racha verificada y proyeccion por encima de la linea tolera mas
# discrepancia antes de atenuar w_stat (evita aplastar rachas reales).
ADVERSE_SELECTION_STREAK_GAP = 0.18
ADVERSE_SELECTION_WARN_GAP = 0.22
ADVERSE_SELECTION_DAMPING = 2.5
RETURN_INJURY_GAP_DAYS = 7
RETURN_INJURY_HARD_GAP_DAYS = 10
MINUTES_VOLATILITY_CV = 0.25
# Motor estadistico v4.0 (DARKO EWMA, Minutos x Tasa, Bayes conjugado, Tracking)
EWMA_HALFLIFE_MINUTES = 7.0
EWMA_HALFLIFE_RATE = 16.0
RATE_SHRINK_MINUTES = 180.0
THREE_PT_PRIOR_PCT = 0.36
THREE_PT_PRIOR_STRENGTH = 100.0
# Calibracion v4.1 (guiada por backtest walk-forward)
ASSIST_CONVERSION_PRIOR = 0.57
COMBINED_EMPIRICAL_MAX_WEIGHT = 0.55

ENABLE_TRACKING_STATS = os.getenv("ENABLE_TRACKING_STATS", "true").lower() in {"1", "true", "yes", "on"}



# ---------------------------------------------------------------------------
# Scrapers
# ---------------------------------------------------------------------------
SCRAPER_REQUESTS_PER_SECOND = float(os.getenv("SCRAPER_REQUESTS_PER_SECOND", "4.0"))
SCRAPER_BURST = int(os.getenv("SCRAPER_BURST", "8"))
SCRAPER_MAX_RETRIES = int(os.getenv("SCRAPER_MAX_RETRIES", "3"))
SCRAPER_BACKOFF_BASE = float(os.getenv("SCRAPER_BACKOFF_BASE", "0.6"))
SCRAPER_TIMEOUT = float(os.getenv("SCRAPER_TIMEOUT", "15"))
KAMBI_DETAIL_WORKERS = int(os.getenv("KAMBI_DETAIL_WORKERS", "3"))
KAMBI_MAX_PROP_EVENTS = int(os.getenv("KAMBI_MAX_PROP_EVENTS", "50"))
KAMBI_FRESHNESS_SECONDS = int(os.getenv("KAMBI_FRESHNESS_SECONDS", "0"))
KAMBI_DEBUG_SAMPLE = os.getenv("KAMBI_DEBUG_SAMPLE", "true").lower() in {"1", "true", "yes", "on"}
ALLOW_ONE_SIDED_PROPS = os.getenv("ALLOW_ONE_SIDED_PROPS", "true").lower() in {"1", "true", "yes", "on"}
BETANO_MIN_EVENTS = int(os.getenv("BETANO_MIN_EVENTS", "1"))
DEBUG_HTML_DIR = os.getenv("DEBUG_HTML_DIR", "data/debug")

# ---------------------------------------------------------------------------
# Umbrales de Tiers para sencillas (intactos, nunca relajados)
# ---------------------------------------------------------------------------
TIER_A_MIN_PROB = 0.58
TIER_A_MIN_ODDS = 1.40
TIER_A_MAX_ODDS = 1.92
TIER_A_MIN_EV = 0.015

TIER_B_MIN_PROB = 0.50
TIER_B_MIN_ODDS = 1.75
TIER_B_MAX_ODDS = 2.35
TIER_B_MIN_EV = 0.025

TIER_C_MIN_PROB = 0.36
TIER_C_MIN_ODDS = 2.10
TIER_C_MAX_ODDS = 3.80
TIER_C_MIN_EV = 0.030

# ---------------------------------------------------------------------------
# Metas de validacion en modo papel antes de apostar dinero real
# ---------------------------------------------------------------------------
PAPER_TARGET_CLV_TOTAL = 150
PAPER_TARGET_CALIBRATION_TOTAL = 250
PAPER_TARGET_TIER_A = 100
PAPER_TARGET_TIER_B = 100
PAPER_TARGET_TIER_C = 150
