"""Identity of code and non-secret configuration used to produce forecasts."""
import hashlib
import json
from pathlib import Path
import config

_EXCLUDED = {"API_TOKEN", "API_HOST", "API_PORT", "API_BASE_URL", "ALLOWED_HOSTS",
             "ENABLE_AUTO_SETTLEMENT", "SETTLEMENT_POLL_SECONDS", "SETTLEMENT_CONFIRM_SECONDS", "SETTLEMENT_MAX_GAMES",
             "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "ODDS_API_KEY", "DB_PATH",
             "DEBUG_HTML_DIR", "AUTO_REFRESH", "REFRESH_INTERVAL_MIN",
             "ENABLE_CLOSING_SCHEDULER", "CLOSING_LOOKAHEAD_MIN", "CLOSING_POLL_SECONDS",
             "STATS_TTL_HOURS", "POSITIONS_TTL_DAYS", "ODDS_HISTORY_DAYS",
             "SCRAPER_REQUESTS_PER_SECOND", "SCRAPER_BURST", "SCRAPER_MAX_RETRIES",
             "SCRAPER_BACKOFF_BASE", "SCRAPER_TIMEOUT", "KAMBI_DETAIL_WORKERS",
             "KAMBI_MAX_PROP_EVENTS", "KAMBI_DEBUG_SAMPLE"}

def model_fingerprint():
    root = Path(__file__).resolve().parents[1]
    digest = hashlib.sha256()
    for folder in ("models", "collectors", "utils"):
        for p in sorted((root / folder).glob("*.py")):
            digest.update(str(p.relative_to(root)).encode())
            digest.update(p.read_bytes())
    values = {k: v for k, v in vars(config).items()
              if k.isupper() and not k.startswith("_") and not k.startswith("ODDS_API_") and k not in _EXCLUDED
              and isinstance(v, (str, int, float, bool, dict, list))}
    digest.update(json.dumps(values, sort_keys=True, default=str).encode())
    return digest.hexdigest()


def active_model_registry(db):
    # Frozen prospective trial: the retrospective tournament remains diagnostic.
    return None


def current_model_fingerprint(db):
    return model_fingerprint()
