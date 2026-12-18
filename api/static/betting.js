/* Private local bet ledger and provisional live follow-up. This never submits bets or moves money. */
const ledger = {
  draft: null, bank: null, rows: [], busy: false, settling: null,
  live: null, liveById: {}, liveTimer: null, liveLoading: false, liveError: null,
  lastLiveIdsKey: null, lastLiveFetchAt: null,
};
TAB_TITLES.bets = ['Mis apuestas', 'Registro privado · seguimiento live provisional, cierre local R8 y evolución del bank'];
document.querySelector('.workspace').insertAdjacentHTML('beforeend', `
<section class="tab-panel" id="tab-bets">
 <div class="research-heading"><div><span class="eyebrow">TU REGISTRO PRIVADO</span><h2>Mis apuestas</h2><p>Guarda las apuestas que realizas en cada casa y sigue su estado. El seguimiento live es provisional y nunca liquida por sí solo; el cierre automático local solo actúa con evidencia final R8 verificada (NBA + ESPN) sobre registros nuevos compatibles. No envía apuestas ni mueve dinero.</p></div><button class="btn" onclick="openBankEditor()">Ajustar saldo disponible</button></div>
 <div id="bet-kpis" class="kpi-grid"></div>
 <div class="research-toolbar"><select id="bet-filter" onchange="loadBetLedger()" aria-label="Filtrar apuestas"><option value="">Todas</option><option value="PENDING">Pendientes</option><option value="WON">Ganadas</option><option value="LOST">Perdidas</option><option value="VOID">Anuladas</option></select><button class="btn" onclick="loadBetLedger()">Actualizar historial</button><span class="xs muted">Últimos 200 registros · importes COP</span></div>
 <p class="xs muted" id="bet-live-status" role="status" aria-live="polite">Seguimiento live: se consulta solo con esta pestaña visible; se detiene si ocultas la pestaña, cierras el navegador, apagas WSL o detienes la API.</p>
 <p class="xs muted scroll-hint">En pantallas estrechas, desliza horizontalmente dentro de la tabla para ver todas las columnas.</p>
 <div class="card"><div class="table-wrap" tabindex="0" role="region" aria-label="Tabla de apuestas con desplazamiento horizontal"><table><thead><tr><th>Fecha / ID</th><th>Apuesta</th><th>Casa · Cuota · Monto</th><th>Estado</th><th>Seguimiento live provisional</th><th>Ganancia</th><th>Actualización</th><th>Liquidación</th></tr></thead><tbody id="bet-history"><tr><td colspan="8" class="empty">Añade tu API_TOKEN para consultar tus apuestas.</td></tr></tbody></table></div></div>
</section>
`);
const ledgerNav = document.createElement('button');
ledgerNav.className = 'sb-item';
ledgerNav.dataset.tab = 'bets';
ledgerNav.type = 'button';
ledgerNav.innerHTML = '<span class="sb-item-left">' + iconSvg('ticket') + '<span>Mis apuestas</span></span><span class="sb-count mono" id="pending-bets-count">0</span>';
ledgerNav.addEventListener('click', () => switchTab('bets'));
document.querySelectorAll('.sb-nav')[1].append(ledgerNav);
document.body.insertAdjacentHTML('beforeend', `
<div class="ledger-backdrop" id="bet-modal" role="dialog" aria-modal="true" aria-labelledby="bet-modal-title" hidden>
 <form class="ledger-modal" id="bet-form">
 <div class="ledger-modal-head"><div><span class="eyebrow">REGISTRO PRIVADO</span><h2 id="bet-modal-title">Registrar bet</h2></div><button type="button" class="btn" onclick="closeBetModal()" aria-label="Cerrar registro">${iconSvg('close')}</button></div>
 <p class="ledger-selection" id="bet-selection"></p><p class="xs muted" id="bet-match"></p>
 <div class="ledger-fields"><label>Casa<select id="bet-house" onchange="changeBetHouse()"></select></label><label>Cuota que tomaste<input id="bet-odds" type="number" min="1.001" step=".001" required oninput="updateBetPreview()"></label><label>Monto apostado (COP)<input id="bet-stake" type="number" min="1" step="1" required oninput="updateBetPreview()"></label><label>Notas opcionales<input id="bet-notes" maxlength="1000" placeholder="Ej. apuesta realizada desde el móvil"></label></div>
 <div class="ledger-summary" id="bet-preview"></div>
 <label class="ledger-ack"><input id="bet-override" type="checkbox" onchange="updateBetPreview()"><span>Confirmo el registro manual con el monto, casa y cuota que elegí, aun cuando difieran de la recomendación o los límites sugeridos.</span></label>
 <p class="xs muted">Este botón registra tu apuesta en el historial. La apuesta en la casa la realizas tú. La cuota, línea y monto que registras quedan congelados como términos de seguimiento.</p>
 <p id="bet-form-error" class="ledger-error" role="alert"></p>
 <div class="ledger-modal-actions"><button type="button" class="btn" onclick="closeBetModal()">Cancelar</button><button type="submit" class="btn primary" id="bet-save">Guardar apuesta</button></div>
 </form>
</div>
<div class="ledger-backdrop" id="settle-modal" role="dialog" aria-modal="true" aria-labelledby="settle-title" hidden>
 <form class="ledger-modal compact" id="settle-form"><div class="ledger-modal-head"><h2 id="settle-title">Liquidar apuesta</h2><button type="button" class="btn" onclick="closeSettleModal()" aria-label="Cerrar liquidación">${iconSvg('close')}</button></div><p id="settle-selection" class="ledger-selection"></p><label>Resultado final<select id="settle-result"><option value="WON">Ganada</option><option value="LOST">Perdida</option><option value="VOID">Anulada / devolución</option></select></label><p class="xs muted">Confirma el resultado de la casa y la estadística final antes de guardarlo. La casa confirma el pago; este registro local no confirma cobros.</p><p id="settle-error" class="ledger-error" role="alert"></p><div class="ledger-modal-actions"><button type="button" class="btn" onclick="closeSettleModal()">Cancelar</button><button type="submit" class="btn primary">Confirmar resultado</button></div></form>
</div>
<div class="ledger-backdrop" id="bank-modal" role="dialog" aria-modal="true" aria-labelledby="bank-title" hidden>
 <form class="ledger-modal compact" id="bank-form"><h2 id="bank-title">Saldo disponible</h2><p class="xs muted">Dinero libre del bank, sin incluir los montos de apuestas pendientes.</p><label>Saldo disponible COP<input id="bank-amount" type="number" min="0" step="1" required></label><p id="bank-error" class="ledger-error"></p><div class="ledger-modal-actions"><button type="button" class="btn" onclick="closeBankModal()">Cancelar</button><button type="submit" class="btn primary">Guardar saldo</button></div></form>
</div>
`);
const ledgerSwitch = switchTab;
switchTab = function (tab) {
  ledgerSwitch(tab);
  if (tab === 'bets') {
    loadBetLedger();
  } else {
    clearLiveTimer();
  }
};
function moneyCO(v) { return '$' + Number(v || 0).toLocaleString('es-CO', { maximumFractionDigits: 0 }); }
function betDisplay(p) {
  const s = p.side === 'over' ? 'Más de' : p.side === 'under' ? 'Menos de' : p.selection || '';
  return (p.player ? p.player + ' · ' : '') + s + ' ' + (p.line ?? '') + ' ' + (MARKET_ES[p.market_code] || p.market || p.market_code || '');
}
function prepareBet(p, quotes) {
  ledger.draft = { p, quotes, operation_id: typeof crypto.randomUUID === 'function' ? crypto.randomUUID() : 'bet-' + Date.now() + '-' + Math.random().toString(16).slice(2) };
  document.getElementById('bet-selection').textContent = p.selection_display || betDisplay(p);
  document.getElementById('bet-match').textContent = p.match_name || 'NBA';
  document.getElementById('bet-house').innerHTML = ['BetPlay', 'Rushbet', 'Betano', 'Stake'].map(b => '<option value="' + b + '">' + b + (quotes[b] ? ' · ' + fmtOdds(quotes[b]) : ' · sin cuota capturada') + '</option>').join('');
  document.getElementById('bet-house').value = p.bookmaker || Object.keys(quotes)[0] || 'BetPlay';
  document.getElementById('bet-odds').value = quotes[document.getElementById('bet-house').value] || p.odds || '';
  document.getElementById('bet-stake').value = Number(p.payout?.stake_cop || 0) > 0 ? p.payout.stake_cop : 500;
  document.getElementById('bet-notes').value = '';
  document.getElementById('bet-override').checked = false;
  document.getElementById('bet-form-error').textContent = '';
  openLedgerModal('bet-modal', 'bet-house');
  updateBetPreview();
}
async function openBetFromPick(index) {
  if (!getToken()) { openTokenModal(); return; }
  const p = state.picks[index];
  if (!p) return;
  try {
    ledger.bank = await fetchJson('/api/bankroll');
    const quotes = {};
    const row = state.rows.find(r => r.match_key === p.match_key && r.market === p.market_code && Number(r.line) === Number(p.line) && normPlayer(r) === normPlayer(p));
    for (const q of row?.entries || []) {
      const price = q[p.side === 'under' ? 'under_odds' : 'over_odds'];
      if (price) quotes[q.bookmaker] = Number(price);
    }
    if (!quotes[p.bookmaker]) quotes[p.bookmaker] = Number(p.odds);
    prepareBet(p, quotes);
  } catch (err) { toast('No se pudo abrir el registro: ' + err.message, 'error'); }
}
async function openQuoteBet(index) {
  if (!getToken()) { openTokenModal(); return; }
  const r = research.boardRows?.[index];
  if (!r) return;
  try {
    ledger.bank = await fetchJson('/api/bankroll');
    const matched = state.picks.find(p => p.match_key === r.match_key && p.market_code === r.market && Number(p.line) === Number(r.line) && p.side === r.side && normPlayer(p) === normPlayer(r));
    const p = matched ? { ...matched } : { match_key: r.match_key, match_name: r.match_name, market_code: r.market, market: MARKET_ES[r.market] || r.market, selection: r.selection, player: r.player, side: r.side || null, line: r.line, bookmaker: r.best_book, odds: r.best_odds, tier: 'B', payout: { stake_cop: 0 }, bettable: false };
    p.selection_display = betDisplay(p);
    const quotes = Object.fromEntries(Object.entries(r.books).filter(([, v]) => v).map(([b, v]) => [b, v.odds]));
    prepareBet(p, quotes);
  } catch (err) { toast('No se pudo abrir: ' + err.message, 'error'); }
}
function changeBetHouse() {
  const v = ledger.draft?.quotes[document.getElementById('bet-house').value];
  document.getElementById('bet-odds').value = v || '';
  updateBetPreview();
}
const ledgerModalFocus = {};
function openLedgerModal(id, focusId) {
  const modal = document.getElementById(id);
  if (!modal) return;
  if (modal.hidden) ledgerModalFocus[id] = document.activeElement;
  modal.hidden = false;
  setTimeout(() => { const t = (focusId && document.getElementById(focusId)) || modal.querySelector('input,select,button'); if (t) t.focus(); }, 30);
}
function hideLedgerModal(id) {
  const modal = document.getElementById(id);
  if (!modal || modal.hidden) return;
  modal.hidden = true;
  const target = ledgerModalFocus[id];
  delete ledgerModalFocus[id];
  if (target && typeof target.focus === 'function') target.focus();
}
function closeBetModal() { hideLedgerModal('bet-modal'); }
function closeBankModal() { hideLedgerModal('bank-modal'); }
function updateBetPreview() {
  if (!ledger.draft) return;
  const p = ledger.draft.p, b = ledger.bank || {}, stake = Number(document.getElementById('bet-stake').value), odds = Number(document.getElementById('bet-odds').value), house = document.getElementById('bet-house').value;
  const equity = Number(b.current_cop || 0) + Number(b.in_play_cop || 0), issues = [];
  const suggested = Number(p.payout?.stake_cop || 0);
  if (stake > suggested && p.prediction_id) issues.push('Monto superior a la sugerencia de ' + moneyCO(suggested));
  if (p.prediction_id && (!p.bettable || p.needs_review)) issues.push('El modelo no lo habilita como ejecutable automático');
  if (p.prediction_id && house !== p.bookmaker) issues.push('Casa diferente a la elegida por el modelo');
  if (stake > equity * Number(b.limits?.max_stake_pct || .02)) issues.push('Supera el porcentaje sugerido por apuesta');
  if (Number(b.daily_exposure_cop || 0) + stake > equity * Number(b.limits?.max_daily_exposure_pct || .15)) issues.push('Supera la exposición diaria sugerida');
  if (!ledger.draft.quotes[house]) issues.push('Sin cuota capturada para esta casa y contrato');
  if (p.odds && Math.abs(odds - p.odds) / p.odds > .15) issues.push('Cuota diferente a la recomendada; revisa la línea');
  const playerKey = normPlayer(p), marketKey = p.market_code || p.market;
  if (playerKey && Number((b.player_exposure || {})[playerKey] || 0) + stake > equity * Number(b.limits?.max_player_exposure_pct ?? .05)) issues.push('Supera la exposición sugerida por jugador');
  if (Number((b.market_exposure || {})[marketKey] || 0) + stake > equity * Number(b.limits?.max_market_exposure_pct ?? .08)) issues.push('Supera la exposición sugerida por mercado');
  const hard = !Number.isFinite(stake) || stake <= 0 || !Number.isFinite(odds) || odds <= 1 || stake > Number(b.current_cop || 0);
  document.getElementById('bet-preview').innerHTML = '<div><span>Disponible</span><b>' + moneyCO(b.current_cop) + '</b></div><div><span>Retorno si gana</span><b>' + moneyCO(stake * odds) + '</b></div><div><span>Ganancia si gana</span><b>' + moneyCO(stake * (odds - 1)) + '</b></div>' + (issues.length ? '<p class="ledger-risk">' + issues.map(esc).join(' · ') + '</p>' : '') + (stake > Number(b.current_cop || 0) ? '<p class="ledger-risk">El monto supera el saldo disponible. Ajusta el saldo real antes de registrarlo.</p>' : '');
  document.getElementById('bet-save').disabled = hard || (issues.length > 0 && !document.getElementById('bet-override').checked) || ledger.busy;
}
document.getElementById('bet-form').addEventListener('submit', async e => {
  e.preventDefault();
  if (!ledger.draft || ledger.busy) return;
  const p = ledger.draft.p;
  ledger.busy = true;
  updateBetPreview();
  const payload = {
    match_name: p.match_name || 'NBA', bookmaker: document.getElementById('bet-house').value,
    market: p.market || p.market_code, market_code: p.market_code, selection: p.selection_display || betDisplay(p),
    player: p.player || null, side: p.side || null, line: p.line ?? null,
    odds: Number(document.getElementById('bet-odds').value), stake_cop: Number(document.getElementById('bet-stake').value), tier: p.tier || 'B',
    match_key: p.match_key, prediction_id: p.prediction_id || null, operation_id: ledger.draft.operation_id,
    risk_override: document.getElementById('bet-override').checked, user_notes: document.getElementById('bet-notes').value,
    auto_settle: document.getElementById('bet-auto')?.checked || false,
  };
  try {
    const res = await fetchJson('/api/bets', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
    closeBetModal();
    let msg = 'Apuesta registrada en tu historial con cuota y línea congeladas.';
    if (res?.compatibility_status && res.compatibility_status !== 'compatible') {
      msg += ' Seguimiento local en revisión: ' + (res.compatibility_reason || 'identidad o reglas no verificadas') + '.';
    } else if (!res?.auto_settle) {
      msg += ' Seguimiento provisional activo; cierre automático local no activado.';
    } else {
      msg += ' Cierre automático local activado solo para resultado final R8 verificado.';
    }
    toast(msg);
    await Promise.all([loadBetLedger(), loadFinancials()]);
  } catch (err) {
    document.getElementById('bet-form-error').textContent = err.message;
  } finally {
    ledger.busy = false;
    updateBetPreview();
  }
});

const BET_STATUS_LABELS = {
  scheduled: 'Programado', live: 'En vivo', halftime: 'Descanso',
  final_pending: 'Final pendiente de confirmar', won: 'Ganada', lost: 'Perdida',
  void: 'Nula', review: 'En revisión',
};
function clearLiveTimer() {
  if (ledger.liveTimer) { clearTimeout(ledger.liveTimer); ledger.liveTimer = null; }
}
function scheduleLiveNext() {
  clearLiveTimer();
  if (state.activeTab !== 'bets' || document.hidden || !getToken()) return;
  const seconds = Math.max(5, Number(ledger.live?.poll_interval_seconds || 15));
  ledger.liveTimer = setTimeout(() => {
    ledger.liveTimer = null;
    if (state.activeTab === 'bets' && !document.hidden) loadLiveBets();
  }, seconds * 1000);
}
function activeLiveFit(b) {
  return b && b.status === 'PENDING' && (b.tracking_scope || '') === 'local_tracking_v1' && (b.compatibility_status || '') === 'compatible';
}
function liveStatusFor(b) {
  const l = ledger.liveById[Number(b.id)];
  if (b.status === 'PENDING') {
    if (l) {
      const key = l.status_key || 'review';
      return { key, label: l.status_label || BET_STATUS_LABELS[key] || 'En revisión', detail: l.status_detail || '' };
    }
    if (activeLiveFit(b)) {
      return { key: 'scheduled', label: 'Programado', detail: 'Esperando primera actualización live; se consulta al acercarse el inicio del partido.' };
    }
    const scope = b.tracking_scope || 'legacy_imported';
    const reason = b.compatibility_reason || (scope === 'legacy_imported' ? 'registro histórico/importado fuera del seguimiento live y del cierre automático' : 'compatibilidad local no verificada');
    return { key: 'review', label: 'En revisión', detail: 'Seguimiento local no activo: ' + reason + '. Liquidación manual disponible.' };
  }
  const rawLabel = { WON: 'Ganada', LOST: 'Perdida', VOID: 'Nula' }[b.status] || b.status;
  if (b.evidence_review) {
    return { key: 'review', label: 'En revisión', detail: 'Registro local ' + rawLabel + '; evidencia posterior en revisión (' + (b.evidence_review_reason || 'fuentes no coinciden') + '). No se reabona automáticamente; requiere flujo auditable.' };
  }
  const key = { WON: 'won', LOST: 'lost', VOID: 'void' }[b.status] || 'review';
  const source = b.settlement_source ? ' · fuente ' + b.settlement_source : '';
  return { key, label: rawLabel, detail: (b.settlement_note || (b.status === 'PENDING' ? '' : 'Resultado local confirmado')) + source };
}
function fmtLiveValue(v) {
  if (v === null || v === undefined || v === '') return '—';
  const n = Number(v);
  if (!Number.isFinite(n)) return esc(v);
  return Number.isInteger(n) ? String(n) : n.toFixed(1).replace('.', ',');
}
function fmtSigned(v) {
  const n = Number(v);
  if (!Number.isFinite(n)) return '—';
  const txt = Number.isInteger(n) ? String(Math.abs(n)) : Math.abs(n).toFixed(1).replace('.', ',');
  return (n > 0 ? '+' : n < 0 ? '-' : '') + txt;
}
function renderLiveCell(b) {
  const l = ledger.liveById[Number(b.id)];
  if (!l) return '<span class="xs muted">Sin seguimiento live para este registro.</span>';
  const lv = l.live || {};
  const parts = [];
  if (lv.score_display) parts.push(`<b class="mono">${esc(lv.score_display)}</b>`);
  if (lv.period || lv.clock || lv.status_detail) {
    const per = lv.period ? 'Q' + esc(lv.period) : '';
    const clk = lv.clock ? esc(lv.clock) : '';
    const detail = lv.status_detail ? esc(lv.status_detail) : '';
    parts.push(`<span class="bet-meta">${[detail, [per, clk].filter(Boolean).join(' · ')].filter(Boolean).join(' · ')}</span>`);
  }
  const label = lv.stat_label || l.market_label || b.market || 'Estadística';
  const lineTxt = lv.line == null ? '—' : fmtLiveValue(lv.line);
  const curTxt = lv.current_value == null ? 'Sin dato actual' : fmtLiveValue(lv.current_value);
  const diffTxt = lv.difference_to_line == null ? '' : ' · Diferencia ' + fmtSigned(lv.difference_to_line);
  parts.push(`<span class="bet-live-stat">${esc(label)}: ${esc(curTxt)} · Línea registrada ${esc(lineTxt)}${esc(diffTxt)}</span>`);
  if (lv.provisional_label) parts.push(`<span class="bet-live-label">${esc(lv.provisional_label)}</span>`);
  const issues = Array.isArray(lv.issues) ? lv.issues : [];
  for (const issue of issues) {
    const cls = issue.type === 'error' ? 'bet-live-error' : 'bet-live-alert';
    parts.push(`<span class="bet-live-issue ${cls}">${esc(issue.message)}</span>`);
  }
  if (lv.polling_note) parts.push(`<span class="bet-meta">${esc(lv.polling_note)}</span>`);
  parts.push('<span class="bet-meta">Provisional; no es resultado final R8 ni liquidación. Sin probabilidad live.</span>');
  return parts.join('');
}
function renderUpdateCell(b) {
  const l = ledger.liveById[Number(b.id)];
  if (!l) return '<span class="xs muted">—</span>';
  const lv = l.live || {};
  const parts = [];
  const providerLabel = ledger.live?.provider_label || 'ESPN (provisional)';
  if (lv.captured_at) {
    const age = lv.age_seconds == null ? '' : ' · hace ' + esc(lv.age_seconds) + ' s';
    const stale = lv.stale ? ' <span class="bet-live-alert">· obsoleto</span>' : '';
    parts.push(`<span class="bet-meta">${esc(providerLabel)}${stale}</span>`);
    parts.push(`<span class="bet-meta mono">${esc(fmtDate(lv.captured_at))}${age}</span>`);
  } else {
    parts.push('<span class="bet-meta">Sin actualización live aún.</span>');
  }
  if (lv.error) parts.push(`<span class="bet-live-issue bet-live-error">${esc(lv.error)}</span>`);
  const backoff = lv.backoff_until ? ' · reintento ' + fmtDate(lv.backoff_until) : '';
  if (lv.consecutive_failures) parts.push(`<span class="bet-meta">Fallos consecutivos: ${esc(lv.consecutive_failures)}${esc(backoff)}</span>`);
  if (lv.conflict && lv.conflict_reason) parts.push(`<span class="bet-live-issue bet-live-alert">Conflicto: ${esc(lv.conflict_reason)}</span>`);
  return parts.join('');
}
function renderBetRow(b) {
  const st = liveStatusFor(b);
  const l = ledger.liveById[Number(b.id)];
  const liveRaw = l?.ledger_status || b.status;
  const registeredOdds = b.registered_odds ?? b.odds;
  const registeredStake = b.registered_stake_cop ?? b.stake_cop;
  const registeredLine = b.registered_line ?? b.line;
  const profitCls = b.evidence_review ? 'amber' : (b.profit_cop > 0 && b.status === 'WON' ? 'green' : b.profit_cop < 0 ? 'red' : 'muted');
  const scopeNote = (b.tracking_scope || 'legacy_imported') === 'local_tracking_v1'
    ? (b.compatibility_status === 'compatible' ? 'Registro local nuevo · seguimiento compatible' : 'Registro local en revisión: ' + (b.compatibility_reason || 'compatibilidad no verificada'))
    : 'Registro histórico/importado · fuera del cierre automático';
  const fit = activeLiveFit(b);
  const actionParts = [];
  if (b.status === 'PENDING') {
    actionParts.push(`<button class="btn" onclick="openSettleModal(${Number(b.id)})">Liquidar manual</button>`);
    if ((b.tracking_scope || 'legacy_imported') === 'local_tracking_v1' && b.compatibility_status === 'compatible') {
      actionParts.push(`<button class="btn" onclick="toggleBetAutomation(${Number(b.id)}, ${b.auto_settle ? 'false' : 'true'})">${b.auto_settle ? 'Pausar cierre auto' : 'Activar cierre auto'}</button>`);
      actionParts.push(`<span class="bet-meta">${b.auto_settle ? 'Cierre auto local activo (solo R8 verificado).' : 'Cierre auto local inactivo; liquidación manual.'}</span>`);
    } else {
      actionParts.push(`<span class="bet-meta">${b.compatibility_status === 'compatible' ? 'Histórico fuera de cierre automático.' : 'No elegible para cierre automático.'}</span>`);
    }
  } else {
    actionParts.push(`<span class="xs muted">${esc(fmtDate(b.settled_at))}</span>`);
    if (b.settlement_source) actionParts.push(`<span class="bet-meta">Fuente: ${esc(b.settlement_source)}</span>`);
  }
  const selectionLine = registeredLine == null ? '' : ' · Línea ' + fmtLiveValue(registeredLine);
  const sideTxt = b.side === 'over' ? 'Más de' : b.side === 'under' ? 'Menos de' : '';
  const frozenNote = b.status === 'PENDING'
    ? '<span class="bet-frozen-note">Cuota, línea y monto congelados al registrar.</span>'
    : '';
  return `<tr data-bet-id="${Number(b.id)}">
    <td class="mono">#${Number(b.id)}<small class="bet-meta">${esc(fmtDate(b.created_at))}</small></td>
    <td><b>${esc(b.selection)}</b><small class="bet-meta">${esc(b.match_name)}</small><small class="bet-meta">${esc((b.player || '') + (b.player && sideTxt ? ' · ' : '') + (sideTxt ? sideTxt + ' ' : '') + (registeredLine ?? ''))}${esc(selectionLine && b.player ? '' : selectionLine)}</small><small class="bet-meta">${esc(b.risk_override ? 'Registro manual confirmado' : b.prediction_id ? 'Vinculada al pronóstico' : 'Registro manual sin pronóstico')}</small>${frozenNote}</td>
    <td><span>${esc(b.bookmaker)}</span><small class="bet-meta mono">Cuota ${fmtOdds(registeredOdds)} · ${moneyCO(registeredStake)}</small></td>
    <td><span class="bet-status bet-status--${esc(st.key)}">${esc(st.label)}</span><small class="bet-meta">${esc(st.detail)}</small><span class="bet-compat-note">${esc(scopeNote)}</span></td>
    <td class="bet-live-cell">${renderLiveCell(b)}</td>
    <td class="mono ${profitCls}">${moneyCO(b.profit_cop)}<small class="bet-meta">${esc(b.status === 'PENDING' ? (liveRaw === 'PENDING' ? 'Pendiente' : liveRaw) : (b.evidence_review ? 'En revisión' : (b.settlement_source || 'Local')))}</small></td>
    <td>${renderUpdateCell(b)}</td>
    <td><div class="bet-actions">${actionParts.join('')}</div></td>
  </tr>`;
}
function renderLedgerKpis() {
  const bank = ledger.bank || {};
  const won = Number(bank.won || 0), lost = Number(bank.lost || 0), rate = won + lost ? won / (won + lost) * 100 : 0;
  document.getElementById('pending-bets-count').textContent = String(bank.pending || 0);
  document.getElementById('bet-kpis').innerHTML = [
    ['Saldo disponible', moneyCO(bank.current_cop), 'Pendiente: ' + moneyCO(bank.in_play_cop)],
    ['Aciertos', rate.toFixed(1) + '%', won + ' ganadas · ' + lost + ' perdidas'],
    ['Ganancia neta', moneyCO(bank.total_profit), 'ROI ' + Number(bank.roi_pct || 0).toFixed(2) + '%'],
    ['Registradas', String(bank.total_bets || 0), String(bank.pending || 0) + ' pendientes'],
  ].map(([label, value, sub]) => '<div class="kpi-card"><span class="kpi-label">' + label + '</span><span class="kpi-val mono">' + value + '</span><span class="kpi-sub">' + sub + '</span></div>').join('');
}
function renderLedgerRows() {
  const rows = ledger.rows || [];
  document.getElementById('bet-history').innerHTML = rows.map(renderBetRow).join('') || '<tr><td colspan="8" class="empty">Todavía no hay apuestas con este filtro. Usa Registrar bet en un pick o una cuota.</td></tr>';
  const statusEl = document.getElementById('bet-live-status');
  if (statusEl) {
    const poll = Number(ledger.live?.poll_interval_seconds || 15);
    const liveCount = (ledger.live?.bets || []).length;
    const last = ledger.live?.generated_at ? ' · última consulta ' + fmtDate(ledger.live.generated_at) : '';
    const err = ledger.liveError ? ' · error de consulta: ' + ledger.liveError : '';
    statusEl.textContent = 'Seguimiento live provisional (ESPN) cada ' + poll + ' s solo con esta pestaña visible · registros activos seguidos: ' + liveCount + last + err + '. No liquida ni envía apuestas.';
  }
}
async function loadLiveBets() {
  if (state.activeTab !== 'bets' || document.hidden || !getToken()) { clearLiveTimer(); return; }
  if (ledger.liveLoading) return;
  ledger.liveLoading = true;
  try {
    const data = await fetchJson('/api/bets/live');
    if (data) {
      ledger.live = data;
      ledger.liveError = null;
      ledger.lastLiveFetchAt = Date.now();
      ledger.liveById = Object.fromEntries((data.bets || []).map(x => [Number(x.bet_id ?? x.id), x]));
      const liveIds = new Set((data.bets || []).map(x => Number(x.bet_id ?? x.id)));
      const expectedIds = new Set((ledger.rows || []).filter(activeLiveFit).map(r => Number(r.id)));
      const idsKey = [...liveIds].sort((a, b) => a - b).join(',');
      const expectedKey = [...expectedIds].sort((a, b) => a - b).join(',');
      const payloadChangedLedger = (data.bets || []).some(x => x.ledger_status && x.ledger_status !== 'PENDING');
      const needsReload = ledger.lastLiveIdsKey !== null && (idsKey !== ledger.lastLiveIdsKey || idsKey !== expectedKey || payloadChangedLedger);
      ledger.lastLiveIdsKey = idsKey;
      if (needsReload) {
        await loadBetLedger({ skipLive: true });
      } else {
        renderLedgerRows();
      }
    }
  } catch (err) {
    ledger.liveError = err.status === 401 ? 'token inválido (401)' : (err.message || 'consulta no disponible');
    renderLedgerRows();
  } finally {
    ledger.liveLoading = false;
    scheduleLiveNext();
  }
}
async function loadBetLedger(options = {}) {
  const skipLive = !!(options && options.skipLive);
  if (!getToken()) {
    clearLiveTimer();
    document.getElementById('bet-history').innerHTML = '<tr><td colspan="8" class="empty">Añade tu API_TOKEN para ver el historial privado.</td></tr>';
    return;
  }
  try {
    const filter = document.getElementById('bet-filter').value;
    const [bank, data] = await Promise.all([fetchJson('/api/bankroll'), fetchJson('/api/bets?limit=200&status=' + encodeURIComponent(filter))]);
    ledger.bank = bank;
    ledger.rows = data.bets || [];
    ledger.lastLiveIdsKey = null;
    renderLedgerKpis();
    renderLedgerRows();
    if (!skipLive && state.activeTab === 'bets' && !document.hidden) loadLiveBets();
  } catch (err) {
    document.getElementById('bet-history').innerHTML = '<tr><td colspan="8" class="empty">' + esc(err.message) + '</td></tr>';
  }
}
async function toggleBetAutomation(id, enabled) {
  try {
    await fetchJson('/api/bets/' + id + '/automation', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled: !!enabled }),
    });
    toast(enabled ? 'Cierre automático local activado para resultado final R8.' : 'Cierre automático local pausado.');
    await loadBetLedger({ skipLive: true });
  } catch (err) { toast(err.message, 'error'); }
}
function openSettleModal(id) {
  const b = ledger.rows.find(x => Number(x.id) === Number(id));
  if (!b) return;
  ledger.settling = Number(id);
  document.getElementById('settle-selection').textContent = '#' + id + ' · ' + b.selection + ' · ' + moneyCO(b.stake_cop);
  document.getElementById('settle-error').textContent = '';
  openLedgerModal('settle-modal', 'settle-result');
}
function closeSettleModal() { hideLedgerModal('settle-modal'); }
document.getElementById('settle-form').addEventListener('submit', async e => {
  e.preventDefault();
  const button = e.target.querySelector('[type=submit]');
  button.disabled = true;
  try {
    await fetchJson('/api/bets/' + ledger.settling + '/settle', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ result: document.getElementById('settle-result').value }),
    });
    closeSettleModal();
    toast('Resultado guardado.');
    await Promise.all([loadBetLedger(), loadFinancials()]);
  } catch (err) { document.getElementById('settle-error').textContent = err.message; }
  finally { button.disabled = false; }
});
async function openBankEditor() {
  if (!getToken()) { openTokenModal(); return; }
  try {
    const b = await fetchJson('/api/bankroll');
    document.getElementById('bank-amount').value = b.current_cop;
    document.getElementById('bank-error').textContent = '';
    openLedgerModal('bank-modal', 'bank-amount');
  } catch (err) { toast(err.message, 'error'); }
}
document.getElementById('bank-form').addEventListener('submit', async e => {
  e.preventDefault();
  try {
    await fetchJson('/api/bankroll', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ current_cop: Number(document.getElementById('bank-amount').value) }) });
    closeBankModal();
    await Promise.all([loadBetLedger(), loadFinancials()]);
    toast('Saldo disponible actualizado.');
  } catch (err) { document.getElementById('bank-error').textContent = err.message; }
});
document.addEventListener('keydown', e => {
  if (e.key === 'Escape') { closeBetModal(); closeSettleModal(); closeBankModal(); }
  if (e.key === 'Tab') {
    const open = ['bet-modal', 'settle-modal', 'bank-modal'].map(id => document.getElementById(id)).find(m => m && !m.hidden);
    if (open && typeof trapFocus === 'function') trapFocus(e, open.querySelector('.ledger-modal'));
  }
});
document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    clearLiveTimer();
  } else if (state.activeTab === 'bets' && getToken()) {
    loadLiveBets();
  }
});
