"""Compatibility entry point for explicit contrast requests."""
import requests
import config
from collectors.odds_reference import OddsReferenceClient
from models.quote_board import build_quote_board


def fetch_odds_api_contrast(colombia_markets):
    if not config.ODDS_API_KEY:
        return {"ok":False,"error":"ODDS_API_KEY no configurada","comparisons":[]}
    from storage.db import Database
    db=Database(config.DB_PATH)
    result=OddsReferenceClient(db).refresh()
    if not result["ok"]:
        return {**result,"comparisons":[]}
    ref=(db.get_latest_snapshot("odds_reference") or {}).get("data") or {}
    rows=build_quote_board({"markets":colombia_markets},ref)
    return {**result,"comparisons":rows,"credits_remaining":result["quota"].get("remaining")}
