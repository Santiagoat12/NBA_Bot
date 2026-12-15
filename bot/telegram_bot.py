"""Bot de Telegram v4.2.4: cliente HTTP async, validacion de /bet y errores granulares."""

from __future__ import annotations

import asyncio
import functools
import html
import logging
import re
from typing import Any, Dict, Optional
from urllib.parse import quote

import httpx
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes, filters

import config
import uuid

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("bot.telegram")

MARKET_LABELS = {
    "player_points": "Puntos",
    "player_rebounds": "Rebotes",
    "player_assists": "Asistencias",
    "player_threes": "Triples",
    "player_pra": "PRA",
    "player_pr": "P+R",
    "player_pa": "P+A",
    "player_ra": "R+A",
}


def mask_secrets(value: Any) -> str:
    """Enmascara tokens en logs/errores. Nunca devuelve el secreto."""
    text = str(value)
    for secret, replacement in (
        (config.TELEGRAM_BOT_TOKEN, "bot****"),
        (config.API_TOKEN, "api****"),
        (config.ODDS_API_KEY, "odds****"),
    ):
        if secret:
            text = text.replace(secret, replacement)
    # URLs de Telegram: https://api.telegram.org/bot123456:ABC.../...
    text = re.sub(r"(/bot)[^/\s]+", r"\1****", text)
    text = re.sub(r"(bot)([0-9]{5,}:[A-Za-z0-9_-]{10,})", r"\1****", text)
    return text


class _RedactionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            record.msg = mask_secrets(record.getMessage())
            record.args = ()
            if record.exc_info:
                record.exc_text = mask_secrets(
                    logging.Formatter().formatException(record.exc_info)
                )
                record.exc_info = None
            if record.stack_info:
                record.stack_info = mask_secrets(record.stack_info)
        except Exception:
            pass
        return True


def _install_redaction() -> None:
    redaction = _RedactionFilter()
    for handler in logging.getLogger().handlers:
        handler.addFilter(redaction)
    for name in ("httpx", "httpcore", "telegram", "telegram.ext"):
        logging.getLogger(name).addFilter(redaction)
        logging.getLogger(name).setLevel(logging.WARNING)


_install_redaction()


def _fmt_cop(val: float) -> str:
    return f"${int(round(val)):,} COP".replace(",", ".")


def _esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=False)


def _headers() -> Dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if config.API_TOKEN:
        headers["X-API-Token"] = config.API_TOKEN
    return headers


def _format_pick_card(idx: int, p: dict) -> str:
    pay = p["payout"]
    watch = " ⚠️" if p.get("needs_review") else ""
    ev_shrunk = p.get("ev_shrunk_pct")
    ev_extra = f" | EV* {float(ev_shrunk):+.1f}%" if ev_shrunk is not None else ""
    sig_status = p.get("signal_status") or ("BETTABLE" if float(pay.get("stake_cop") or 0) > 0 else "REVIEW_BLOCKED")
    if float(pay.get("stake_cop") or 0) > 0:
        stake_txt = f"   💵 Stake: <b>{_fmt_cop(pay['stake_cop'])}</b> -> Recibes {_fmt_cop(pay['return_cop'])} (+{_fmt_cop(pay['profit_cop'])})"
    elif sig_status == "PAPER_SIGNAL":
        units = p.get("units", 0)
        alpha = p.get("alpha_score", 0)
        k_raw = p.get("kelly_raw_cop", 0)
        stake_txt = f"   💎 <b>SEÑAL ALPHA ({alpha:.0f}/100 · {units:.2f}u)</b> · Ref. bankroll: {_fmt_cop(k_raw)}"
    else:
        stake_txt = "   🛑 Stake: <b>$0 COP (SOLO REVISION — no apostar)</b>"
    lines = [
        f"<b>{idx}. {_esc(p.get('selection'))}</b>{watch}",
        f"   🏟 {_esc(p.get('match_name'))} | 🏦 <b>{_esc(p.get('bookmaker'))}</b>",
        f"   💰 Cuota <b>{float(p.get('odds', 0)):.2f}</b> (x$1.000 ganas +{_fmt_cop(pay['per_1000_profit'])}) | Acierto: <b>{float(p.get('est_prob_pct', 0)):.1f}%</b> (EV <b>{float(p.get('ev_pct', 0)):+.1f}%</b>{ev_extra})",
        stake_txt,
    ]
    if p.get("kind") == "prop":
        lines.append(
            f"   📊 Proy <b>{_esc(p.get('projection'))}</b> (Temp {_esc(p.get('avg_season'))} | L10 {_esc(p.get('avg_l10'))} | L5 {_esc(p.get('avg_l5'))})"
        )
        if p.get("min_summary"):
            lines.append(f"   ⏱ {_esc(p['min_summary'])}")
    b2b_txt = p.get("b2b_summary", "✅ Sin B2B")
    rival_txt = f" · {_esc(p['rival_def'])}" if p.get("rival_def") else ""
    lines.append(f"   🔄 {_esc(b2b_txt)}{rival_txt}")
    if p.get("injuries_summary"):
        lines.append(f"   🏥 {_esc(p['injuries_summary'])}")
    if p.get("warnings"):
        lines.append("   ⚠️ <i>" + " · ".join(_esc(w) for w in p["warnings"]) + "</i>")
    if p.get("player_options_count", 1) > 1:
        lines.append(
            f"   ⚠️ <i>Este jugador tiene {p['player_options_count']} líneas arriba: escoge solo 1 para no duplicar riesgo.</i>"
        )
    return "\n".join(lines)


def _new_client(timeout: int = 40) -> httpx.AsyncClient:
    """Indireccion para poder inyectar MockTransport en tests."""
    return httpx.AsyncClient(timeout=timeout)


async def _request_json(
    method: str,
    path: str,
    payload: Optional[dict] = None,
    timeout: int = 40,
    attempts: int = 3,
) -> Any:
    """Cliente unico de la API local, con reintentos y backoff."""
    url = f"{config.API_BASE_URL.rstrip('/')}{path}"
    last_error = ""
    for attempt in range(max(1, attempts)):
        try:
            async with _new_client(timeout) as client:
                response = await client.request(method, url, json=payload, headers=_headers())
        except (httpx.RequestError, httpx.TimeoutException) as exc:
            if method.upper() == "POST" and attempts <= 1:
                raise RuntimeError(
                    "Estado desconocido: la API pudo haber guardado la apuesta. "
                    "Revisa /bank antes de repetir el POST."
                ) from exc
            last_error = str(exc)
        else:
            if response.status_code < 400:
                try:
                    return response.json()
                except Exception as exc:
                    raise RuntimeError(f"API devolvio JSON invalido: {exc}") from exc
            body = (response.text or "")[:180]
            if response.status_code >= 500:
                last_error = f"HTTP {response.status_code}: {body}"
            else:
                raise RuntimeError(f"API HTTP {response.status_code}: {body}")
        if attempt < attempts - 1:
            await asyncio.sleep(0.6 * (2 ** attempt))
    raise RuntimeError(
        f"API local no disponible en {config.API_BASE_URL}. "
        f"Verifica que `python run_all.py` este corriendo. Detalle: {mask_secrets(last_error)}"
    )


async def _api_get(path: str, timeout: int = 40) -> Any:
    return await _request_json("GET", path, timeout=timeout)


async def _api_post(path: str, payload: Optional[dict] = None, timeout: int = 90) -> Any:
    return await _request_json("POST", path, payload=payload, timeout=timeout, attempts=1)


async def _wait_refresh(max_wait: int = 90) -> Optional[Dict[str, Any]]:
    for _ in range(max(1, max_wait // 3)):
        await asyncio.sleep(3)
        try:
            state = await _api_get("/api/nba/refresh/status", timeout=10)
        except Exception:
            continue
        if not state.get("running") and (state.get("last_summary") or state.get("last_error")):
            return state
    return None


def _funnel_text(summary: Dict[str, Any]) -> str:
    funnel = (summary or {}).get("funnel") or {}
    stages = funnel.get("stages") or []
    if not stages:
        return "Sin datos de embudo. Ejecuta /refresh."
    lines = [
        "*Embudo de props*",
        f"Entradas: {funnel.get('raw_entries', 0)} | Lineas unicas: {funnel.get('unique_lines', 0)}",
        "",
    ]
    reason_map = {r.get("reason"): r.get("count") for r in (funnel.get("reasons") or [])}
    if not funnel.get("unique_lines"):
        live = int(funnel.get("live_props_skipped") or 0)
        if live:
            lines.append(f"Se capturaron {live} props, pero todos son live; el motor no apuesta props en vivo. Espera pre-match.")
        else:
            lines.append("No se capturaron player props en el snapshot. No es un filtro: revisa disponibilidad de Kambi (detail) o ejecuta /refresh mas cerca del partido.")
        return "\n".join(lines)
    if int(funnel.get("live_props_skipped") or 0) and reason_map.get("live"):
        lines.append("")
        lines.append(f"_Hay {funnel.get('live_props_skipped')} props live; el motor no apuesta props en vivo._")
    for stage in stages:
        pct = float(stage.get("pct_of_captured") or 0)
        bars = max(1, round(pct / 5)) if stage.get("count") else 0
        lines.append(f"{stage.get('label', stage.get('key'))}: {stage.get('count', 0)}  `{'#' * bars}` {pct:.0f}%")
    top = funnel.get("top_reason")
    if top:
        lines.append("")
        lines.append(f"Motivo mas frecuente: *{top.get('reason')}* ({top.get('count')} lineas)")
    unmatched = funnel.get("unmatched_players") or []
    if unmatched:
        lines.append(f"Jugadores sin match: {len(unmatched)} (ver /summary en dashboard)")
    risk = next((s for s in stages if s.get("key") == "risk"), {})
    if risk.get("count") == 0 and (reason_map.get("kelly_below_min") or reason_map.get("exposure_limit")):
        lines.append("")
        if reason_map.get("exposure_limit"):
            lines.append("_El modelo encontro edge, pero la exposicion disponible ya no permite stake._")
        else:
            lines.append(
                "_El modelo encontro edge y Tier, pero Kelly fraccional no alcanza "
                f"MIN_STAKE_COP={config.MIN_STAKE_COP}. No se relajan umbrales._"
            )
    return "\n".join(lines)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = (
        "*NBA Quant Bot Colombia v4.2.4* (API Propia · 0 creditos)\n\n"
        "*Comandos principales:*\n"
        "/refresh — Dispara el refresh de la API y avisa al terminar\n"
        "/refresh stats — Recarga completa de promedios NBA (`nba_api`)\n"
        "/picks — Resumen de todos los partidos\n"
        "/candidatos <jugador> — Evaluados y descartados, incluida su forma reciente\n"
        "/props <jugador> — Lineas y cuotas de un jugador\n"
        "/summary — Embudo: por que hay o no hay picks\n"
        "/tiera — 🟢 Sencillas Mayor prioridad del modelo\n"
        "/tierb — 🟡 Sencillas Valor Estandar\n"
        "/tierc — 🟠 Opcionales / Por si acaso (cuota alta, stake minimo)\n"
        "/parlays — Combinadas en papel (max cuota 2.50, solo Tier A)\n"
        "/contraste — Contrasta cuotas CO vs Pinnacle/Sharp (hasta 3 créditos; caché y presupuesto diario)\n"
        "/b2b — Equipos en Back-to-Back hoy\n"
        "/lesiones [EQUIPO] — Reporte de lesiones (ej: `/lesiones PHI`)\n"
        "/bank — Estado de tu bankroll y ROI\n"
        "/bet — Registrar apuesta en historial local\n"
        "/bets — Historial de apuestas y resultados\n"
        "/ganada ID · /perdida ID · /anulada ID — Registrar resultado\n"
        "/settle — Liquidar apuesta (`WON`, `LOST`, `VOID`)"
    )
    await update.message.reply_text(msg, parse_mode="Markdown")


async def cmd_refresh(update: Update, context: ContextTypes.DEFAULT_TYPE):
    full = bool(context.args and context.args[0].lower() == "stats")
    await update.message.reply_text("Solicitando refresh a la API local (4 casas + lesiones + B2B)...")
    try:
        res = await _api_post(f"/api/nba/refresh?refresh_stats={'true' if full else 'false'}", timeout=20)
        if not res.get("ok"):
            await update.message.reply_text(f"⚠️ {res.get('message') or res.get('error') or 'No se pudo iniciar'}")
            return
        state = await _wait_refresh()
        if not state:
            await update.message.reply_text("Refresco lanzado en background. Consulta /picks en unos segundos.")
            return
        if state.get("last_error"):
            await update.message.reply_text(f"Error al refrescar: {state['last_error']}")
            return
        s = state.get("last_summary") or {}
        books = " | ".join(f"{k}: {v}" for k, v in s.get("book_counts", {}).items())
        b2b = ", ".join(s.get("b2b_teams", [])) or "Ninguno"
        text = (
            "*Actualizacion completada (v4.2.4)*\n"
            f"Partidos: {s.get('events_count', 0)}\n"
            f"Datos capturados: {books}\n"
            f"Back-to-Back hoy: *{b2b}*\n\n"
            f"🟢 Tier A (Mayor prioridad): *{s.get('tier_a_count', 0)}*\n"
            f"🟡 Tier B (Valor estandar): *{s.get('tier_b_count', 0)}*\n"
            f"🟠 Tier C (Por si acaso): *{s.get('tier_c_count', 0)}*\n"
            f"🎯 Combinadas en papel: *{s.get('parlays_count', 0)}*\n"
            f"🔎 Picks a revisar (edge dentro del ruido): *{s.get('needs_review_count', 0)}*\n\n"
            "Usa /tiera, /tierb, /tierc, /picks o /contraste."
        )
        if s.get("blocked_reason"):
            text = f"⚠️ Refresh bloqueado: {s['blocked_reason']}\n\n" + text
        await update.message.reply_text(text, parse_mode="Markdown")
    except Exception as exc:
        await update.message.reply_text(f"Error al refrescar: {mask_secrets(exc)}")


async def cmd_contraste(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Contrastando cuotas de Colombia contra Pinnacle / Sharp books...")
    try:
        await _api_post("/api/nba/contrast/refresh", {})
        res = await _api_get("/api/nba/contrast", timeout=45)
        if not res.get("ok"):
            await update.message.reply_text(f"⚠️ {res.get('error', 'No disponible')}")
            return
        comps = res.get("comparisons", [])
        if not comps:
            await update.message.reply_text(
                f"Sin discrepancias claras >= +1.5% frente a Pinnacle/Sharp ahora mismo.\n"
                f"Créditos restantes Odds API: {res.get('credits_remaining', '?')}"
            )
            return
        lines = [
            "<b>⚖️ CONTRASTE COLOMBIA vs SHARP (Odds API)</b>",
            f"<i>Créditos restantes: {_esc(res.get('credits_remaining', '?'))}</i>\n",
        ]
        for i, c in enumerate(comps[:10], 1):
            lines.append(
                f"<b>{i}. {_esc(c['selection'])}</b> ({_esc(c['match_name'])})\n"
                f"   🇨🇴 <b>{_esc(c['co_book'])}</b>: <b>{c['co_odds']:.2f}</b> vs 🌍 {_esc(c['ref_source'])}: {c['ref_odds']:.2f}\n"
                f"   Ventaja cuota: <b>+{c['diff_pct']}%</b> | EV vs Sharp: <b>+{c['ev_vs_sharp_pct']}%</b>"
            )
        await update.message.reply_text("\n\n".join(lines), parse_mode="HTML")
    except Exception as exc:
        await update.message.reply_text(f"Error en contraste: {mask_secrets(exc)}")


async def _send_tier(update: Update, tier_key: str, title: str, subtitle: str, limit: int = 8):
    try:
        data = await _api_get("/api/nba/picks")
        picks = data.get(tier_key, [])[:limit]
        if not picks:
            msg = f"{title}\nNo hay selecciones activas en este nivel ahora mismo."
            if data.get("stale"):
                msg += f"\n⚠️ {data.get('stale_reason')}"
            await update.message.reply_text(msg)
            return
        header = (
            f"<b>{_esc(title)}</b>\n"
            f"<i>{_esc(subtitle)}</i>\n"
            + (f"<i>⚠️ {_esc(data.get('stale_reason'))}</i>\n" if data.get("stale") else "")
            + f"<i>Regla: si un mismo jugador aparece varias veces, escoge solo 1 línea.</i>\n\n"
        )
        chunks = []
        current = header
        for i, p in enumerate(picks, 1):
            card = _format_pick_card(i, p)
            if len(current) + len(card) + 2 > 3800:
                chunks.append(current)
                current = card
            else:
                current = f"{current}{card}\n\n" if current == header else f"{current}\n\n{card}"
        if current.strip():
            chunks.append(current)
        for ch in chunks:
            await update.message.reply_text(ch, parse_mode="HTML")
    except Exception as exc:
        await update.message.reply_text(f"Error consultando API local: {mask_secrets(exc)}")


async def cmd_tiera(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _send_tier(
        update,
        "tier_a",
        "🟢 TIER A — SENCILLAS MAYOR PRIORIDAD",
        "Mayor % de acierto estimado y cuotas limpias. Revisa la alerta de edge.",
        limit=8,
    )


async def cmd_tierb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _send_tier(
        update,
        "tier_b",
        "🟡 TIER B — SENCILLAS DE VALOR ESTANDAR",
        "Buen balance cuota/probabilidad con EV positivo.",
        limit=8,
    )


async def cmd_tierc(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _send_tier(
        update,
        "tier_c",
        "🟠 TIER C — OPCIONALES (POR SI ACASO)",
        "Probabilidad mas baja pero cuota atractiva. Stake Kelly reducido.",
        limit=6,
    )


async def cmd_picks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        data=await _api_get("/api/nba/picks")
        audit=await _api_get("/api/nba/slate-audit?limit=1")
        picks=sum((data.get(t,[]) for t in ("tier_a","tier_b","tier_c")),[])
        games=audit.get("games",[])
        labels={"started":"iniciado/terminado", "no_props":"sin props publicados", "no_edge":"sin valor suficiente", "review":"rotación/valor por revisar", "qualified":"con señales válidas"}
        if not games:
            await update.message.reply_text("Diagnóstico pendiente de actualización. Usa /refresh y luego /picks.")
            return
        for game in games:
            rows=[p for p in picks if p.get("match_key")==game["match_key"] and not p.get("needs_review")]
            lines=["<b>"+_esc(game["match_name"])+"</b>",_esc(labels.get(game["state"],game["state"]))]
            lines.append(str(game["projected_lines"])+" líneas evaluadas · "+str(game["review_picks"])+" en revisión")
            for p in rows[:2]:
                lines.append("• "+_esc(p["selection"])+" @ "+str(p["odds"])+" · prob. "+str(p["est_prob_pct"])+"%")
            if len(rows)>2:lines.append(str(len(rows)-2)+" señales adicionales en el panel por partido.")
            await update.message.reply_text("\n".join(lines),parse_mode="HTML")
    except Exception as exc:await update.message.reply_text(mask_secrets(exc))


async def cmd_candidates(update: Update, context: ContextTypes.DEFAULT_TYPE):
    name=" ".join(context.args).strip()
    if not name:
        await update.message.reply_text("Uso: /candidatos SGA o /candidatos Tyrese Maxey")
        return
    try:
        data=await _api_get("/api/nba/slate-audit?limit=20&player="+quote(name))
        rows=data.get("candidates",[])
        if not rows:
            await update.message.reply_text("Sin candidatos actuales para ese jugador. Revisa el calendario y las cuotas publicadas.")
            return
        lines=["<b>Candidatos observados: "+_esc(name)+"</b>"]
        for r in rows:
            form=r.get("recent_form") or {}
            lines.append("• "+_esc(r["player"])+" · "+_esc(MARKET_LABELS.get(r["market"],r["market"]))+" "+("Más" if r["side"]=="over" else "Menos")+" "+str(r["line"])+" @ "+str(r["odds"])+" · "+_esc(r["reason"])+" · L5 "+str(form.get("l5","—")))
        text="\n".join(lines)
        for i in range(0,len(text),3800):await update.message.reply_text(text[i:i+3800],parse_mode="HTML" if len(text)<=3800 else None)
    except Exception as exc:await update.message.reply_text(mask_secrets(exc))


async def cmd_props(update: Update, context: ContextTypes.DEFAULT_TYPE):
    player = " ".join(context.args).strip()
    if not player:
        await update.message.reply_text("Uso: `/props LeBron James`", parse_mode="Markdown")
        return
    try:
        data = await _api_get(f"/api/nba/props?player={quote(player)}")
        props = data.get("props") or []
        if not props:
            await update.message.reply_text(f"Sin lineas para *{player}* en el snapshot actual.", parse_mode="Markdown")
            return
        grouped: Dict[tuple, Dict[str, Any]] = {}
        for prop in props:
            key = (prop.get("match_name"), prop.get("player"), prop.get("market"), prop.get("line"))
            item = grouped.setdefault(
                key,
                {
                    "match": prop.get("match_name"),
                    "player": prop.get("player"),
                    "market": prop.get("market"),
                    "line": prop.get("line"),
                    "over": None,
                    "under": None,
                },
            )
            for side, field in (("over", "over_odds"), ("under", "under_odds")):
                odds = prop.get(field)
                if odds and (item[side] is None or odds > item[side]["odds"]):
                    item[side] = {"odds": float(odds), "book": prop.get("bookmaker")}
        lines = [f"<b>Lineas de {_esc(player)}</b>", ""]
        for item in list(grouped.values())[:12]:
            label = MARKET_LABELS.get(item["market"], item["market"])
            over = f"Mas {item['over']['odds']:.2f} ({_esc(item['over']['book'])})" if item["over"] else "—"
            under = f"Menos {item['under']['odds']:.2f} ({_esc(item['under']['book'])})" if item["under"] else "—"
            lines.append(f"• <b>{_esc(item.get('line_label') or item['line'])} {_esc(label)}</b> — {over} / {under}")
        lines.append("")
        lines.append(f"<i>Snapshot: {_esc(data.get('updated_at', '?'))}</i>")
        await update.message.reply_text("\n".join(lines), parse_mode="HTML")
    except Exception as exc:
        await update.message.reply_text(f"⚠️ {_esc(mask_secrets(exc))}", parse_mode="HTML")


async def cmd_summary(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        data = await _api_get("/api/nba/picks")
        summary = data.get("summary") or {}
        lines = [_funnel_text(summary)]
        if data.get("stale"):
            lines.insert(0, f"⚠️ {data.get('stale_reason')}")
        lines.append("")
        lines.append(
            f"Tiers: A={summary.get('tier_a_count', 0)} · B={summary.get('tier_b_count', 0)} · "
            f"C={summary.get('tier_c_count', 0)}"
        )
        lines.append(f"Actualizado: {data.get('updated_at', '?')}")
        await update.message.reply_text("\n".join(lines), parse_mode="Markdown")
    except Exception as exc:
        await update.message.reply_text(f"⚠️ {mask_secrets(exc)}")


async def cmd_parlays(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        data = await _api_get("/api/nba/picks")
        parlays = data.get("parlays", [])
        is_paper = False
        if not parlays and data.get("paper_parlays"):
            parlays = data.get("paper_parlays", [])
            is_paper = True
        if not parlays:
            await update.message.reply_text("No hay combinadas en papel <= 2.50 disponibles en la misma casa.")
            return
        header_p = (
            "<b>📋 COMBINADAS MODO PAPEL (Tier A limpias · Kelly &lt; mínimo)</b>\n"
            if is_paper
            else "<b>🎯 COMBINADAS SEGURAS (Solo piernas Tier A · Max 2.50)</b>\n"
        )
        blocks = [header_p]
        for idx, par in enumerate(parlays, 1):
            pay = par["payout"]
            legs_txt = "\n".join(f"   • {_esc(l['selection'])} @ {l['odds']:.2f}" for l in par["legs"])
            blocks.append(
                f"<b>{idx}. {_esc(par['bookmaker'])} — Cuota total {par['odds']:.2f}</b>\n"
                f"{legs_txt}\n"
                f"   Acierto est.: <b>{par['est_prob_pct']:.1f}%</b> | EV: <b>{par['ev_pct']:+.1f}%</b>\n"
                f"   Stake: {_fmt_cop(pay['stake_cop'])} -> Recibes {_fmt_cop(pay['return_cop'])} (+{_fmt_cop(pay['profit_cop'])})"
            )
        await update.message.reply_text("\n\n".join(blocks), parse_mode="HTML")
    except Exception as exc:
        await update.message.reply_text(f"Error: {mask_secrets(exc)}")


async def cmd_b2b(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        data = await _api_get("/api/nba/b2b")
        b2b = data.get("b2b_teams", [])
        three = data.get("three_in_four_teams", [])
        txt = (
            f"*Calendario Back-to-Back ({data.get('date_et', '')})*\n\n"
            f"Jugaron ayer y vuelven hoy:\n"
            f"*{', '.join(b2b) if b2b else 'Ninguno hoy'}*\n\n"
            f"3 partidos en 4 dias: *{', '.join(three) if three else 'Ninguno'}*\n\n"
            "_El modelo penaliza eficiencia y minutos en B2B y 3-in-4._"
        )
        await update.message.reply_text(txt, parse_mode="Markdown")
    except Exception as exc:
        await update.message.reply_text(f"Error: {mask_secrets(exc)}")


async def cmd_lesiones(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        if context.args:
            team = context.args[0].upper()
            data = await _api_get(f"/api/nba/injuries?team={team}")
            injs = data.get("injuries", [])
            if not injs:
                await update.message.reply_text(f"Sin lesiones reportadas para {team}.")
                return
            lines = [f"<b>Lesiones {_esc(team)}:</b>"]
            for x in injs[:12]:
                lines.append(f"• {_esc(x['player'])} — <b>{_esc(x['status'])}</b> ({_esc(x.get('detail', '')[:70])})")
            await update.message.reply_text("\n".join(lines), parse_mode="HTML")
        else:
            data = await _api_get("/api/nba/injuries")
            by_team = data.get("by_team", {})
            lines = ["<b>Resumen de bajas (OUT) hoy:</b>"]
            for tm, lst in sorted(by_team.items()):
                outs = [x["player"] for x in lst if str(x.get("status", "")).upper() == "OUT"]
                if outs:
                    lines.append(f"• <b>{_esc(tm)}</b>: {_esc(', '.join(outs[:4]))}")
            lines.append("\nUsa <code>/lesiones PHI</code> para ver detalle de un equipo.")
            await update.message.reply_text("\n".join(lines[:35]), parse_mode="HTML")
    except Exception as exc:
        await update.message.reply_text(f"Error: {mask_secrets(exc)}")


async def cmd_bank(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        b = await _api_get("/api/bankroll")
        txt = (
            "*Estado del Bankroll*\n"
            f"Inicial: {_fmt_cop(b['initial_cop'])}\n"
            f"Disponible actual: *{_fmt_cop(b['current_cop'])}*\n"
            f"En juego (pendiente): {_fmt_cop(b['in_play_cop'])}\n"
            f"Exposicion diaria: {_fmt_cop(b.get('daily_exposure_cop', 0))}\n"
            f"Ganadas / Perdidas / Pend.: {b['won']} / {b['lost']} / {b['pending']}\n"
            f"Ganancia neta: *{_fmt_cop(b['total_profit'])}* | ROI: *{b['roi_pct']}%*"
        )
        await update.message.reply_text(txt, parse_mode="Markdown")
    except Exception as exc:
        await update.message.reply_text(f"Error: {mask_secrets(exc)}")


def _find_pick(picks: Any, selection: str) -> Optional[dict]:
    """Busca pick de forma estricta: exacta primero; parcial solo si es unica (H-06)."""
    target = (selection or "").strip().casefold()
    if not target:
        return None
    valid = [p for p in (picks or []) if isinstance(p, dict)]
    exact = [p for p in valid if str(p.get("selection") or "").strip().casefold() == target]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        return None
    partial = [
        p for p in valid
        if target in str(p.get("selection") or "").strip().casefold()
    ]
    if len(partial) == 1:
        return partial[0]
    return None


def _pick_side(pick: dict) -> str:
    text = str(pick.get("selection") or "")
    if "Más de" in text or "Mas de" in text:
        return "over"
    if "Menos de" in text:
        return "under"
    return ""


async def cmd_bet(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw = " ".join(context.args)
    parts = [p.strip() for p in raw.split("|")]
    if len(parts) < 4:
        await update.message.reply_text(
            "Uso:\n<code>/bet Casa | Seleccion | Cuota | StakeCOP | Tier</code>\n"
            "Ejemplo:\n<code>/bet Rushbet | Brice Sensabaugh +1.5 Triples | 1.64 | 600 | A</code>",
            parse_mode="HTML",
        )
        return
    manual = len(parts) >= 6 and parts[5].strip().upper() == "MANUAL"
    try:
        book, sel, odds, stake = parts[0], parts[1], float(parts[2]), float(parts[3])
        book = {"betplay":"BetPlay","rushbet":"Rushbet","betano":"Betano","stake":"Stake"}.get(book.casefold(),book)
        tier = parts[4].upper() if len(parts) >= 5 else "B"
    except ValueError:
        await update.message.reply_text("Cuota y stake deben ser numericos. Ej: <code>1.64 | 600</code>", parse_mode="HTML")
        return
    if odds <= 1.0:
        await update.message.reply_text("La cuota debe ser mayor a 1.00.")
        return
    if stake <= 0:
        await update.message.reply_text("El stake debe ser mayor a 0.")
        return
    if tier not in ("A", "B", "C"):
        await update.message.reply_text("Tier debe ser A, B o C.")
        return
    try:
        bank = await _api_get("/api/bankroll")
        equity = max(0.0, float(bank["current_cop"])) + max(0.0, float(bank.get("in_play_cop") or 0.0))
        max_stake = equity * config.MAX_STAKE_PCT
        if not manual and stake > max_stake + 1e-6:
            await update.message.reply_text(
                f"Stake rechazado: {_fmt_cop(stake)} supera MAX_STAKE_PCT={config.MAX_STAKE_PCT:.0%} "
                f"del equity {_fmt_cop(equity)} (max {_fmt_cop(max_stake)})."
            )
            return
        if stake > float(bank["current_cop"]):
            await update.message.reply_text("Stake rechazado: bankroll insuficiente.")
            return

        picks_data = await _api_get("/api/nba/picks")
        all_picks = (
            (picks_data.get("tier_a") or [])
            + (picks_data.get("tier_b") or [])
            + (picks_data.get("tier_c") or [])
        )
        pick = _find_pick(all_picks, sel)
        if not pick:
            await update.message.reply_text(
                "No encontre una coincidencia unica en el snapshot actual (puede ser inexistente o ambigua). "
                "Usa /picks o /tiera y copia la seleccion exacta."
            )
            return
        if not manual and book and book.casefold() != str(pick.get("bookmaker") or "").casefold():
            await update.message.reply_text("La casa debe coincidir con la del pick: " + str(pick.get("bookmaker")))
            return
        ref_odds = float(pick.get("odds") or 0.0)
        if ref_odds > 1.0:
            dev = abs(odds - ref_odds) / ref_odds
            if not manual and dev > config.BET_ODDS_MAX_DEVIATION:
                await update.message.reply_text(
                    f"Cuota rechazada: {odds:.2f} difiere {dev * 100:.1f}% de la cuota del pick "
                    f"({ref_odds:.2f}; max permitido {config.BET_ODDS_MAX_DEVIATION * 100:.0f}%). "
                    "Verifica que no haya error de digitacion."
                )
                return
        if not manual and (pick.get("needs_review") or pick.get("bettable") is False):
            await update.message.reply_text(
                "Pick rechazado: esta marcado needs_review (stake sugerido $0 COP porque el edge cae dentro del ruido). "
                "No se recomienda registrarlo."
            )
            return
        payload = {
            "match_name": pick.get("match_name") or "NBA",
            "bookmaker": book if manual else pick.get("bookmaker") or book or "?",
            "market": pick.get("market") or "Pick",
            "selection": pick.get("selection") or sel,
            "odds": odds,
            "stake_cop": stake,
            "tier": pick.get("tier") or tier,
            "prediction_id": pick.get("prediction_id"),
            "risk_override": manual,
            "user_notes": "Registro manual confirmado desde Telegram" if manual else "",
            "operation_id": "telegram:" + str(getattr(update, "update_id", None) or uuid.uuid4()),
            "match_key": pick.get("match_key"),
            "market_code": pick.get("market_code"),
            "player": pick.get("player"),
            "side": pick.get("side") or _pick_side(pick),
            "line": pick.get("line"),
        }
        res = await _api_post("/api/bets", payload)
        await update.message.reply_text(
            f"Apuesta #{res['bet_id']} registrada ({book} · {sel} @ {odds:.2f} · {_fmt_cop(stake)}).\n"
            f"Bank disponible: {_fmt_cop(res['bankroll']['current_cop'])}"
        )
    except Exception as exc:
        await update.message.reply_text(f"Error registrando apuesta: {_esc(mask_secrets(exc))}", parse_mode="HTML")


async def cmd_bets(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        data = await _api_get("/api/bets?limit=12")
        rows = data.get("bets") or []
        if not rows:
            await update.message.reply_text("Todavia no hay apuestas registradas. Usa Registrar bet en el dashboard.")
            return
        names = {"WON":"Ganada","LOST":"Perdida","VOID":"Anulada","PENDING":"Pendiente"}
        lines = ["<b>Mis apuestas</b>"]
        for row in rows:
            lines.append(f"#{row['id']} · {_esc(row['selection'])} · {_esc(row['bookmaker'])} "
                         f"@ {row['odds']:.3f} · {_fmt_cop(row['stake_cop'])} · {names.get(row['status'],row['status'])}")
        lines.append("\nLiquidar: /ganada ID · /perdida ID · /anulada ID")
        await update.message.reply_text("\n".join(lines), parse_mode="HTML")
    except Exception as exc:
        await update.message.reply_text("No se pudo consultar el historial: " + mask_secrets(type(exc).__name__))


async def cmd_won(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.args = context.args[:1] + ["WON"]
    await cmd_settle(update, context)


async def cmd_lost(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.args = context.args[:1] + ["LOST"]
    await cmd_settle(update, context)


async def cmd_void(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.args = context.args[:1] + ["VOID"]
    await cmd_settle(update, context)


async def cmd_settle(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if len(context.args) < 2:
        await update.message.reply_text("Uso: <code>/settle ID WON|LOST|VOID</code> (ej: <code>/settle 1 WON</code>)", parse_mode="HTML")
        return
    try:
        bet_id = int(context.args[0])
        result = context.args[1].upper()
        res = await _api_post(f"/api/bets/{bet_id}/settle", {"result": result})
        bet = res["bet"]
        await update.message.reply_text(
            f"Apuesta #{bet_id} liquidada como {result}.\n"
            f"Ganancia/Perdida: {_fmt_cop(bet['profit_cop'])}\n"
            f"Bank disponible: {_fmt_cop(res['bankroll']['current_cop'])}"
        )
    except Exception as exc:
        await update.message.reply_text(f"Error liquidando: {_esc(mask_secrets(exc))}", parse_mode="HTML")


def _authorized_chat(update: Update) -> bool:
    chat = getattr(update, "effective_chat", None)
    return bool(chat and str(chat.id) == str(config.TELEGRAM_CHAT_ID))


def _guard(handler):
    @functools.wraps(handler)
    async def wrapped(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not _authorized_chat(update):
            return None
        return await handler(update, context)

    return wrapped


def build_application(token: str, chat_id: str):
    if not config.telegram_token_valid(token):
        raise RuntimeError("TELEGRAM_BOT_TOKEN invalido o placeholder")
    if not config.telegram_chat_valid(chat_id):
        raise RuntimeError("TELEGRAM_CHAT_ID invalido")
    app = Application.builder().token(token).build()
    chat_filter = filters.Chat(chat_id=int(chat_id))
    handlers = [
        ("start", cmd_start),
        ("refresh", cmd_refresh),
        ("contraste", cmd_contraste),
        ("picks", cmd_picks),
        ("candidatos", cmd_candidates),
        ("props", cmd_props),
        ("summary", cmd_summary),
        ("tiera", cmd_tiera),
        ("tierb", cmd_tierb),
        ("tierc", cmd_tierc),
        ("parlays", cmd_parlays),
        ("b2b", cmd_b2b),
        ("lesiones", cmd_lesiones),
        ("bank", cmd_bank),
        ("bet", cmd_bet),
        ("settle", cmd_settle),
        ("bets", cmd_bets),
        ("ganada", cmd_won),
        ("perdida", cmd_lost),
        ("anulada", cmd_void),
    ]
    for command, handler in handlers:
        app.add_handler(CommandHandler(command, _guard(handler), filters=chat_filter))
    return app


def main() -> int:
    if not config.telegram_token_valid(config.TELEGRAM_BOT_TOKEN):
        logger.error("TELEGRAM_BOT_TOKEN ausente, placeholder o invalido; el bot no inicia.")
        return 1
    if not config.telegram_chat_valid(config.TELEGRAM_CHAT_ID):
        logger.error("TELEGRAM_CHAT_ID ausente o invalido; el bot no inicia.")
        return 1
    app = build_application(config.TELEGRAM_BOT_TOKEN, config.TELEGRAM_CHAT_ID)
    logger.info("Bot de Telegram v4.2.4 iniciado como cliente de %s", config.API_BASE_URL)
    app.run_polling()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
