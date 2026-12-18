"""Fase UX visual: tema oscuro, iconos, error UX, responsive y API protegida."""
from pathlib import Path
import re

from fastapi.testclient import TestClient

import config
from storage.db import Database

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "api" / "static"
EMOJI_RE = re.compile("[\U0001F300-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200D]")


def test_dark_theme_tokens_cover_all_main_views_and_replace_light_overrides():
    theme = (STATIC / "theme.css").read_text(encoding="utf-8")
    required_tokens = [
        "--bg:", "--nav:", "--header:", "--surface:", "--surface-2:", "--surface-3:",
        "--border:", "--border-strong:", "--text:", "--text-soft:", "--muted:",
        "--focus:", "--accent:", "--info:", "--warning:", "--error:", "--critical:",
        "--chart-1:", "--font-display:", "--font-sans:", "--font-mono:",
        "--space-4:", "--radius:", "--shadow:",
    ]
    for token in required_tokens:
        assert token in theme, token
    for selector in (
        ".sidebar", ".top-strip", ".card", ".kpi-card", ".pick-card", ".trial-panel",
        ".obs-card", ".table-wrap", ".quote-table",
        ".modal, .ledger-modal", ".audit-game", ".research-heading", ".alert-banner",
        ":focus-visible", "@media (max-width: 900px)", "@media (max-width: 560px)",
        "prefers-reduced-motion",
    ):
        assert selector in theme, selector
    observability_css = (STATIC / "observability.css").read_text(encoding="utf-8")
    assert ".obs-badge--critical" in observability_css
    assert "var(--critical)" in observability_css
    index = (STATIC / "index.html").read_text(encoding="utf-8")
    assert index.index('href="/static/trial.css') < index.index('href="/static/theme.css')
    assert index.index('href="/static/observability.css') < index.index('href="/static/theme.css')
    assert "/static/icons.js" in index
    assert index.index("/static/icons.js") < index.index("/static/research.js")
    assert ":root {" not in index.split("</style>")[0]
    trial_css = (STATIC / "trial.css").read_text(encoding="utf-8")
    for light_value in ("#f3f5f7", "#f5f7fa", "#172b42", "#ffffffed"):
        assert light_value not in trial_css


def test_navigation_titles_buttons_and_states_have_no_emojis_and_use_local_svg_icons():
    files = [
        "index.html", "observability_logic.js", "observability.js", "trial.js",
        "research.js", "rotation.js", "betting.js", "observability.css", "theme.css",
    ]
    for filename in files:
        text = (STATIC / filename).read_text(encoding="utf-8")
        found = EMOJI_RE.findall(text)
        assert not found, f"{filename} contiene emojis: {found[:5]}"
    icons = (STATIC / "icons.js").read_text(encoding="utf-8")
    assert "<symbol id=\"i-" in icons
    assert "aria-hidden=\"true\"" in icons
    assert "focusable=\"false\"" in icons
    index = (STATIC / "index.html").read_text(encoding="utf-8")
    assert index.count('class="ui-icon"') >= 6
    assert 'aria-label="Cerrar detalle"' in index
    observability_js = (STATIC / "observability.js").read_text(encoding="utf-8")
    assert "<span>Observabilidad</span>" in observability_js
    assert "iconSvg('monitor')" in observability_js
    for filename in ("research.js", "rotation.js", "betting.js", "trial.js", "observability.js"):
        text = (STATIC / filename).read_text(encoding="utf-8")
        assert "iconSvg(" in text, filename


def test_error_ux_is_concise_expandable_and_distinguishes_token_limit():
    logic = (STATIC / "observability_logic.js").read_text(encoding="utf-8")
    script = (STATIC / "observability.js").read_text(encoding="utf-8")
    assert "kind: 'limited'" in logic
    assert "Endpoint protegido no consultado" in logic
    assert "no es un fallo de calidad de datos" in logic
    assert "Ver detalle técnico" in logic
    assert "alert-details" in logic
    assert "El detalle técnico está en Observabilidad" in logic
    # El parser de error extrae detail legible y no muestra JSON crudo en el mensaje principal.
    assert "HTTP 503 · servicio de diagnóstico no disponible" in script
    assert "HTTP 500 · error interno del servidor" in script
    assert "JSON.parse(body)" in script
    assert "No consultado: requiere API token" in script
    assert "No consultado: API token inválido" in script
    # La UI no guarda el token en HTML ni en URLs; usa el flujo localStorage existente.
    index = (STATIC / "index.html").read_text(encoding="utf-8")
    assert "nba_api_token" in index
    assert "tokenHeaders()" in index


def test_api_offline_indicator_uses_health_not_protected_or_missing_data(monkeypatch, tmp_path):
    from api import server

    index = (STATIC / "index.html").read_text(encoding="utf-8")
    assert "fetchJson('/health')" in index
    assert "const apiOk = healthR.status === 'fulfilled' && !!healthR.value && healthR.value.status === 'ok';" in index
    assert "picksR.status === 'fulfilled' && propsR.status === 'fulfilled'" not in index
    assert "API OK · sin snapshot" in index
    assert "API offline" in index

    db = Database(str(tmp_path / "token-view.sqlite"))
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(config, "ENABLE_CLOSING_SCHEDULER", False)
    monkeypatch.setattr(config, "AUTO_REFRESH", False)
    monkeypatch.setattr(config, "ENABLE_AUTO_SETTLEMENT", False)
    with TestClient(server.app, headers={"Host": "127.0.0.1"}, raise_server_exceptions=False) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/health").json()["status"] == "ok"
        assert client.get("/api/analytics/data-quality").status_code == 200
        diagnostics = client.get("/api/analytics/diagnostics")
        assert diagnostics.status_code == 401


def test_responsive_css_prevents_global_overflow_and_keeps_tables_local():
    theme = (STATIC / "theme.css").read_text(encoding="utf-8")
    assert "overflow-x: hidden" in theme
    assert "minmax(0, 1fr)" in theme
    assert ".shell { grid-template-columns: minmax(0, 1fr); }" in theme
    assert ".table-wrap, .quote-table-wrap, .obs-table-wrap { overflow: auto;" in theme
    assert ".obs-table-wrap { overflow-x: auto;" in (STATIC / "observability.css").read_text(encoding="utf-8")
    assert "@media (max-width: 900px)" in theme
    assert "@media (max-width: 560px)" in theme
    assert ".sb-nav { flex-direction: row; flex-wrap: wrap" in theme
    assert ".obs-table { min-width: 720px; }" in theme
    assert "font-family: var(--font-mono)" in theme
    assert "font-variant-numeric: tabular-nums" in theme
