/*
 * Fase 17 real-browser regression (headless Edge via CDP, mock API, no writes):
 * - Tier vs Partido/Horario initial selection, single active state, session persistence.
 * - Shared Hoy/Mañana scope, first render labels/empty action, fetch day=tomorrow.
 * - Version polling skips heavy downloads; visible render skips unchanged DOM; preserves
 *   open <details>, focus and scroll.
 * - Semantic hit sequence colors/text, EV/Tier not green, avatar sizes/fallback/dimension reservation.
 * - Mis apuestas provisional live states (Under wording, stale/conflict/error), timer pause.
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const net = require('node:net');
const os = require('node:os');
const path = require('node:path');
const { spawn } = require('node:child_process');

const ROOT = path.resolve(__dirname, '..');
const STATIC = path.join(ROOT, 'api', 'static');
const EDGE_CANDIDATES = [
  process.env.EDGE_PATH,
  'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
  'C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe',
  'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',
].filter(Boolean);
const BROWSER_PATH = EDGE_CANDIDATES.find((p) => fs.existsSync(p));
if (!BROWSER_PATH) {
  console.error('No Edge/Chrome executable found for phase17_ui_e2e.test.cjs');
  process.exit(1);
}
const MIME = {
  '.html': 'text/html; charset=utf-8', '.css': 'text/css; charset=utf-8',
  '.js': 'application/javascript; charset=utf-8', '.woff2': 'font/woff2',
  '.txt': 'text/plain; charset=utf-8', '.svg': 'image/svg+xml', '.json': 'application/json; charset=utf-8',
};

function freePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.unref();
    srv.on('error', reject);
    srv.listen(0, '127.0.0.1', () => {
      const { port } = srv.address();
      srv.close(() => resolve(port));
    });
  });
}
function jsonResponse(res, status, body) {
  res.writeHead(status, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' });
  res.end(JSON.stringify(body));
}
function createMockServer() {
  const now = new Date().toISOString();
  const oldIso = new Date(Date.now() - 999000).toISOString();
  const trial = {
    state: 'open', status: 'open', closed: false, compatible: true, experiment_id: 'exp-e2e-17',
    started_at: now, ends_at: new Date(Date.now() + 13 * 86400_000).toISOString(), closed_at: null,
    close_reason: null, prediction_count: 0, data_snapshot_id: 1, fingerprint: 'fp-e2e',
    model_fingerprint: 'fp-e2e', day: 1, days: 14, policy: 'trial-2026-12-v1',
    experimental: true, message: 'Prueba experimental: ventaja aún no demostrada',
  };
  const bets = [
    {
      id: 1, created_at: now, match_name: 'LAL @ BOS', bookmaker: 'BetPlay', market: 'Puntos',
      market_code: 'player_points', selection: 'Test Player Más de 20.5 Puntos', player: 'Test Player',
      side: 'over', line: 20.5, odds: 1.90, stake_cop: 500, potential_return_cop: 950, profit_cop: 0,
      status: 'PENDING', match_key: 'LAL_vs_BOS_2026-12-18', tracking_scope: 'local_tracking_v1',
      compatibility_status: 'compatible', compatibility_reason: null, auto_settle: true,
      registered_odds: 1.90, registered_line: 20.5, registered_stake_cop: 500, registered_at: now,
      prediction_id: null, risk_override: true, evidence_review: false,
    },
    {
      id: 2, created_at: now, match_name: 'LAL @ BOS', bookmaker: 'Rushbet', market: 'Asistencias',
      market_code: 'player_assists', selection: 'Under Player Menos de 6.5 Asistencias', player: 'Under Player',
      side: 'under', line: 6.5, odds: 1.88, stake_cop: 300, potential_return_cop: 564, profit_cop: 0,
      status: 'PENDING', match_key: 'LAL_vs_BOS_2026-12-18', tracking_scope: 'local_tracking_v1',
      compatibility_status: 'compatible', compatibility_reason: null, auto_settle: true,
      registered_odds: 1.88, registered_line: 6.5, registered_stake_cop: 300, registered_at: now,
      prediction_id: null, risk_override: true, evidence_review: false,
    },
    {
      id: 3, created_at: now, match_name: 'LAL @ BOS', bookmaker: 'BetPlay', market: 'Alternativo',
      market_code: 'player_alt', selection: 'Test Player Alternativo', player: 'Test Player', side: 'over',
      line: 1.5, odds: 2.5, stake_cop: 100, potential_return_cop: 250, profit_cop: 0, status: 'PENDING',
      match_key: 'LAL_vs_BOS_2026-12-18', tracking_scope: 'local_tracking_v1',
      compatibility_status: 'review', compatibility_reason: 'unsupported_market_for_local_tracking',
      auto_settle: false, registered_odds: 2.5, registered_line: 1.5, registered_stake_cop: 100,
      registered_at: now, prediction_id: null, risk_override: true, evidence_review: false,
    },
    {
      id: 4, created_at: now, match_name: 'MIA @ NYK', bookmaker: 'BetPlay', market: 'Puntos',
      market_code: 'player_points', selection: 'Historical Player Más de 18.5 Puntos', player: 'Historical Player',
      side: 'over', line: 18.5, odds: 1.9, stake_cop: 500, potential_return_cop: 950, profit_cop: 450,
      status: 'WON', match_key: 'NYK_vs_MIA_2026-12-10', tracking_scope: 'legacy_imported',
      compatibility_status: 'unverified', compatibility_reason: null, auto_settle: 0, settled_at: now,
      settlement_source: 'NBA', settlement_note: 'Final NBA verificado; registro local', registered_odds: 1.9,
      registered_line: 18.5, registered_stake_cop: 500, registered_at: now, prediction_id: null,
      risk_override: false, evidence_review: false,
    },
    {
      id: 5, created_at: now, match_name: 'LAL @ BOS', bookmaker: 'Betano', market: 'Rebotes',
      market_code: 'player_rebounds', selection: 'Error Player Más de 10.5 Rebotes', player: 'Error Player',
      side: 'over', line: 10.5, odds: 1.95, stake_cop: 400, potential_return_cop: 780, profit_cop: 0,
      status: 'PENDING', match_key: 'LAL_vs_BOS_2026-12-18', tracking_scope: 'local_tracking_v1',
      compatibility_status: 'compatible', compatibility_reason: null, auto_settle: true,
      registered_odds: 1.95, registered_line: 10.5, registered_stake_cop: 400, registered_at: now,
      prediction_id: null, risk_override: true, evidence_review: false,
    },
  ];
  const livePayload = {
    generated_at: now, enabled: true, provider: 'ESPN_live', provider_label: 'ESPN (provisional)',
    provisional: true, policy: 'live_provisional_separate_from_r8_v1',
    notice: 'Datos live provisionales de ESPN; se separan de la evidencia final R8 y nunca liquidan apuestas.',
    poll_interval_seconds: 15, cache_seconds: 15, stale_after_seconds: 45,
    pregame_window_minutes: 30, backoff_seconds: { base: 15, max: 120 },
    refresh_report: { enabled: true, checked: 1, fetched: 1, skipped: 0, errors: 0, busy: false },
    events: {}, live_snapshot_counts: { provisional_snapshots: 3 },
    bets: [
      {
        bet_id: 1, id: 1, status_key: 'live', status_label: 'En vivo', ledger_status: 'PENDING',
        status_detail: 'Q2 5:12', market_label: 'Puntos', provisional: true,
        live: {
          provider: 'ESPN_live', captured_at: now, age_seconds: 3, stale: false, conflict: false,
          conflict_reason: null, error: null, backoff_until: null, consecutive_failures: 0, phase: 'live',
          state: 'in', period: 2, clock: '05:12', status_detail: 'Q2 5:12', score_display: 'LAL 48 - 55 BOS',
          current_value: 14, line: 20.5, difference_to_line: -6.5, gap_to_line: 6.5,
          provisional_label: 'por debajo de la línea por ahora', stat_label: 'Puntos', issues: [],
          last_update: { provider: 'ESPN_live', captured_at: now, age_seconds: 3, stale: false },
          provisional: true, r8_confirmed: false,
        },
      },
      {
        bet_id: 2, id: 2, status_key: 'halftime', status_label: 'Descanso', ledger_status: 'PENDING',
        status_detail: 'Halftime', market_label: 'Asistencias', provisional: true,
        live: {
          provider: 'ESPN_live', captured_at: now, age_seconds: 4, stale: false, conflict: false,
          conflict_reason: null, error: null, backoff_until: null, consecutive_failures: 0, phase: 'halftime',
          state: 'in', period: 2, clock: '0:00', status_detail: 'Halftime', score_display: 'LAL 48 - 55 BOS',
          current_value: 5, line: 6.5, difference_to_line: -1.5, gap_to_line: 1.5,
          provisional_label: 'por debajo de la línea por ahora', stat_label: 'Asistencias', issues: [],
          last_update: { provider: 'ESPN_live', captured_at: now, age_seconds: 4, stale: false },
          provisional: true, r8_confirmed: false,
        },
      },
      {
        bet_id: 5, id: 5, status_key: 'review', status_label: 'En revisión', ledger_status: 'PENDING',
        status_detail: 'Evidencia o fuentes en conflicto; no se confirma resultado. scoreboard_summary_score_mismatch',
        market_label: 'Rebotes', provisional: true,
        live: {
          provider: 'ESPN_live', captured_at: oldIso, age_seconds: 999, stale: true, conflict: true,
          conflict_reason: 'scoreboard_summary_score_mismatch',
          error: 'Proveedor ESPN live no disponible o respuesta incompleta (TimeoutError)',
          backoff_until: new Date(Date.now() + 30000).toISOString(), consecutive_failures: 2,
          phase: 'final_pending_r8', state: 'post', period: 4, clock: '0:00', status_detail: 'Final',
          score_display: 'LAL 100 - 110 BOS', current_value: null, line: 10.5,
          difference_to_line: null, gap_to_line: null, provisional_label: null, stat_label: 'Rebotes',
          issues: [
            { type: 'conflict', message: 'Conflicto o evidencia en revisión: scoreboard_summary_score_mismatch. No se confirma el resultado ni se elige el estado más favorable.' },
            { type: 'stale', message: 'Dato live desactualizado: última actualización hace 999 s (umbral 45 s).' },
            { type: 'error', message: 'Error al actualizar el proveedor live: Proveedor ESPN no disponible. Se muestra la última actualización disponible; puede estar obsoleta.' },
          ],
          last_update: { provider: 'ESPN_live', captured_at: oldIso, age_seconds: 999, stale: true },
          provisional: true, r8_confirmed: false,
        },
      },
    ],
  };
  const scopeFor = (day) => ({
    requested: day, day, scope_day: day, label: day === 'tomorrow' ? 'Mañana' : 'Hoy',
    scope_label: day === 'tomorrow' ? 'Mañana' : 'Hoy',
    target_date: day === 'tomorrow' ? '2026-12-18' : '2026-12-17',
    start_utc: day === 'tomorrow' ? '2026-12-18T05:00:00+00:00' : '2026-12-17T05:00:00+00:00',
    end_utc: day === 'tomorrow' ? '2026-12-19T05:00:00+00:00' : '2026-12-18T05:00:00+00:00',
    timezone: 'America/Bogota', status: 'scoped', matches_requested: true, action_required: null,
    message: null, snapshot_scope: null,
  });
  const server = http.createServer((req, res) => {
    const url = new URL(req.url, 'http://127.0.0.1');
    const pathname = decodeURIComponent(url.pathname);
    const day = url.searchParams.get('day') || 'today';
    if (pathname === '/health') return jsonResponse(res, 200, { status: 'ok', version: '4.3.0', data_version: 'v-e2e-17', refresh: { running: false, progress: 0, stage: 'idle' } });
    if (pathname.startsWith('/api/')) {
      if (pathname === '/api/trial') return jsonResponse(res, 200, trial);
      if (pathname === '/api/trial/report') return jsonResponse(res, 200, { trial, calibration: { n: 0, match_days: 0 }, bets: { total: 0, pending: 0, settled: 0, profit_cop: 0, roi_pct: null } });
      if (pathname === '/api/settlement') return jsonResponse(res, 200, { enabled: true, poll_seconds: 300, pending_auto: 0, historical_auto_excluded: 0, games: [] });
      if (pathname === '/api/nba/picks') return jsonResponse(res, 200, { summary: {}, tier_a: [], tier_b: [], tier_c: [], parlays: [], paper_parlays: [], updated_at: now, scope: scopeFor(day) });
      if (pathname === '/api/nba/slate') return jsonResponse(res, 200, { games: [], updated_at: now, scope: scopeFor(day), date_range: { distinct_dates: [], is_single_day: false }, props_summary: {}, availability_summary: {} });
      if (pathname === '/api/nba/insights') return jsonResponse(res, 200, { insights: [], events: {}, updated_at: now, scope: scopeFor(day) });
      if (pathname === '/api/nba/props') return jsonResponse(res, 200, { props: [], events: {}, updated_at: now, scope: scopeFor(day) });
      if (pathname === '/api/nba/injuries') return jsonResponse(res, 200, { by_player: {}, by_team: {} });
      if (pathname === '/api/nba/b2b') return jsonResponse(res, 200, { team_b2b_type: {}, team_b2b_by_date: {} });
      if (pathname === '/api/nba/refresh/status') return jsonResponse(res, 200, { running: false, progress: 0, stage: 'idle' });
      if (pathname === '/api/bets/live') return jsonResponse(res, 200, livePayload);
      if (pathname === '/api/bets') return jsonResponse(res, 200, { bets });
      if (pathname === '/api/bankroll') return jsonResponse(res, 200, { current_cop: 28000, in_play_cop: 1200, limits: {}, daily_exposure_cop: 1200, total_profit: 450, won: 1, lost: 0, pending: 3, total_bets: 4, roi_pct: 90, player_exposure: {}, market_exposure: {} });
      if (pathname === '/api/analytics/validation') return jsonResponse(res, 200, { readiness: {}, targets: {}, calibration: {}, clv: {} });
      if (pathname === '/api/exposure') return jsonResponse(res, 200, { limits: { MAX_DAILY_EXPOSURE_PCT: 0.15 } });
      if (pathname === '/api/analytics/model-lab') return jsonResponse(res, 200, {});
      if (pathname === '/api/nba/quote-board') return jsonResponse(res, 200, { rows: [], total: 0, markets: [], reference_events: [] });
      return jsonResponse(res, 200, {});
    }
    let rel = pathname === '/' ? 'index.html' : pathname.replace(/^\/+/, '');
    if (rel.startsWith('static/')) rel = rel.slice('static/'.length);
    const file = path.resolve(STATIC, rel);
    if (!file.startsWith(STATIC) || !fs.existsSync(file) || !fs.statSync(file).isFile()) { res.writeHead(404); res.end('not found'); return; }
    const ext = path.extname(file).toLowerCase();
    res.writeHead(200, { 'Content-Type': MIME[ext] || 'application/octet-stream', 'Cache-Control': 'no-store' });
    fs.createReadStream(file).pipe(res);
  });
  return server;
}
async function waitForEndpoint(url, timeoutMs = 8000) {
  const start = Date.now();
  while (Date.now() - start < timeoutMs) {
    try { const r = await fetch(url); if (r.ok) return await r.json(); } catch (_) {}
    await new Promise((r) => setTimeout(r, 100));
  }
  throw new Error(`timeout waiting for ${url}`);
}
class CDP {
  constructor(wsUrl) {
    this.nextId = 1; this.pending = new Map(); this.ws = new WebSocket(wsUrl);
    this.ready = new Promise((resolve, reject) => { this.ws.addEventListener('open', resolve); this.ws.addEventListener('error', reject); });
    this.ws.addEventListener('message', (ev) => {
      let msg; try { msg = JSON.parse(ev.data); } catch (_) { return; }
      if (msg.id && this.pending.has(msg.id)) {
        const { resolve, reject } = this.pending.get(msg.id); this.pending.delete(msg.id);
        if (msg.error) reject(new Error(msg.error.message || JSON.stringify(msg.error))); else resolve(msg.result);
      }
    });
  }
  async send(method, params = {}) {
    await this.ready;
    const id = this.nextId++;
    return await new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.ws.send(JSON.stringify({ id, method, params }));
    }).catch((err) => { throw new Error(`${method}: ${err.message}`); });
  }
  async eval(script) {
    const r = await this.send('Runtime.evaluate', { expression: `(async()=>{${script}})()`, awaitPromise: true, returnByValue: true });
    if (r.exceptionDetails) throw new Error(r.exceptionDetails.exception?.description || r.exceptionDetails.text || 'evaluation failed');
    return r.result?.value;
  }
  close() { try { this.ws.close(); } catch (_) {} }
}

async function main() {
  const port = await freePort();
  const server = createMockServer();
  await new Promise((resolve) => server.listen(port, '127.0.0.1', resolve));
  const baseUrl = `http://127.0.0.1:${port}`;
  const debugPort = await freePort();
  const profileDir = fs.mkdtempSync(path.join(os.tmpdir(), 'nba-fase17-e2e-'));
  const proc = spawn(BROWSER_PATH, [
    '--headless=new', `--remote-debugging-port=${debugPort}`, `--user-data-dir=${profileDir}`,
    '--no-first-run', '--no-default-browser-check', '--disable-gpu', '--hide-scrollbars',
    '--window-size=1280,1000', 'about:blank',
  ], { stdio: 'ignore' });
  let cdp;
  try {
    await waitForEndpoint(`http://127.0.0.1:${debugPort}/json/version`);
    const targets = await waitForEndpoint(`http://127.0.0.1:${debugPort}/json/list`);
    const page = targets.find((t) => t.type === 'page');
    assert.ok(page && page.webSocketDebuggerUrl, 'headless page target not found');
    cdp = new CDP(page.webSocketDebuggerUrl);
    await cdp.send('Page.enable');
    await cdp.send('Runtime.enable');
    const setViewport = async (width, height) => {
      await cdp.send('Emulation.setDeviceMetricsOverride', { width, height, screenWidth: width, screenHeight: height, deviceScaleFactor: 1, mobile: false });
      await cdp.eval('await new Promise(r=>setTimeout(r,150)); return true;');
    };
    const waitForDashboard = async () => {
      const start = Date.now();
      while (Date.now() - start < 8000) {
        try {
          const ready = await cdp.eval(`return document.readyState === 'complete' && !!document.getElementById('tiers-grid') && typeof renderPickCard === 'function' && typeof renderHitSegments === 'function';`);
          if (ready) return;
        } catch (_) {}
        await new Promise((r) => setTimeout(r, 120));
      }
      throw new Error('dashboard did not finish loading');
    };
    await setViewport(1280, 1000);
    await cdp.send('Page.navigate', { url: baseUrl + '/' });
    await waitForDashboard();
    await cdp.eval('await new Promise(r=>setTimeout(r,700)); return true;');

    // 1. Tier/Partido-Horario initial grouping, single active state, refresh keeps selection.
    const tierTest = await cdp.eval(`
      const sleep = ms => new Promise(r => setTimeout(r, ms));
      const nowMs = Date.now();
      const startIso = new Date(nowMs + 7200000).toISOString();
      const todayKey = PickSchedule.scopeDayKey('today', nowMs);
      const dayForPick = PickSchedule.dayKey(startIso) === todayKey ? 'today' : 'tomorrow';
      const mk = 'OKC_vs_LAL_2026-12-17';
      const base = {
        kind: 'prop', player: 'Shai Gilgeous-Alexander', selection: 'Shai Gilgeous-Alexander Más de 30.5 Puntos',
        match_key: mk, match_name: 'Oklahoma City Thunder @ Los Angeles Lakers', market_code: 'player_points',
        market: 'Puntos', side: 'over', line: 30.5, bookmaker: 'BetPlay', odds: 1.9, start_time: startIso,
        est_prob_pct: 65, market_prob_pct: 52, model_probability: 0.65, market_probability: 0.52,
        stats_prob_pct: 60, alpha_score: 62, units: 0.25, projection: 31.2, ev_pct: 12.4,
        ev_shrunk_pct: 8.1, edge_p05_pct: -2, edge_p95_pct: 19, distribution: 'normal',
        bettable: true, needs_review: false, signal_status: 'BETTABLE', payout: { stake_cop: 500 },
        recent_hits: [1,0,-1,1,0], hits_l15: 3, games_l15: 5, hit_rate_l15_pct: 60,
        wilson_lb_pct: 45, data_snapshot_id: 1, issued_at: new Date().toISOString(),
        prediction_id: 'pred-tier-001', market_style: 'two_way', devig_method: 'power',
      };
      const pickA = { ...base, tier: 'A' };
      const pickB = { ...base, tier: 'B', player: 'Tier B Player', prediction_id: 'pred-tier-002' };
      const pickC = { ...base, tier: 'C', player: 'Tier C Player', prediction_id: 'pred-tier-003' };
      state.analysisDay = dayForPick; state.pickDay = dayForPick;
      state.scopeMismatch = false;
      state.scopeMeta = { status: 'scoped', target_date: PickSchedule.dayKey(startIso), day: dayForPick };
      state.picks = [pickA, pickB, pickC];
      state.pickGroup = 'tier'; state.pickQuality = 'all'; state.pickOperational = 'all'; state.pickSort = 'model';
      sessionStorage.removeItem('nba_pick_group');
      switchTab('picks'); await sleep(80);
      syncPickControls(); renderPicks({ force: true });
      const tierActive = document.querySelector('#pick-group-seg button.active')?.dataset.v;
      const tierAria = document.querySelector('#pick-group-seg button[data-v="tier"]')?.getAttribute('aria-pressed');
      const tierCols = document.querySelectorAll('#tiers-grid .tier-col').length;
      const tierCards = document.querySelectorAll('#tiers-grid .pick-card').length;
      document.querySelector('#pick-group-seg button[data-v="schedule"]').click();
      await sleep(40);
      const schedActive = document.querySelector('#pick-group-seg button.active')?.dataset.v;
      const schedAria = document.querySelector('#pick-group-seg button[data-v="schedule"]')?.getAttribute('aria-pressed');
      const schedSections = document.querySelectorAll('#tiers-grid .day-section').length;
      const schedTierCols = document.querySelectorAll('#tiers-grid .tier-col').length;
      const schedCards = document.querySelectorAll('#tiers-grid .pick-card').length;
      const storedAfterClick = sessionStorage.getItem('nba_pick_group');
      renderAll();
      const afterRenderAll = { group: state.pickGroup, stored: sessionStorage.getItem('nba_pick_group'), active: document.querySelector('#pick-group-seg button.active')?.dataset.v };
      return { dayForPick, tierActive, tierAria, tierCols, tierCards, schedActive, schedAria, schedSections, schedTierCols, schedCards, storedAfterClick, afterRenderAll };
    `);
    assert.equal(tierTest.tierActive, 'tier');
    assert.equal(tierTest.tierAria, 'true');
    assert.equal(tierTest.tierCols, 3);
    assert.equal(tierTest.tierCards, 3);
    assert.equal(tierTest.schedActive, 'schedule');
    assert.equal(tierTest.schedAria, 'true');
    assert.equal(tierTest.schedSections, 1);
    assert.equal(tierTest.schedTierCols, 0);
    assert.equal(tierTest.schedCards, 3);
    assert.equal(tierTest.storedAfterClick, 'schedule');
    assert.deepEqual(tierTest.afterRenderAll, { group: 'schedule', stored: 'schedule', active: 'schedule' });

    // 2. Scope controls, day=tomorrow requests, unmatched scope empty action and counters.
    const scopeTest = await cdp.eval(`
      const sleep = ms => new Promise(r => setTimeout(r, ms));
      window.__fetchLog = [];
      if (!window.__origFetch) window.__origFetch = window.fetch;
      window.fetch = (u, o) => { window.__fetchLog.push(String(u)); return window.__origFetch(u, o); };
      setAnalysisDay('tomorrow');
      for (let i = 0; i < 80 && state.loading; i++) await sleep(40);
      await sleep(120);
      const scopeRequests = window.__fetchLog.filter(u => /\\/api\\/nba\\/(slate|insights|picks|props)/.test(u));
      const activeScopeBtn = document.querySelector('#scope-seg button.active')?.dataset.scope;
      const scopeAria = document.querySelector('#scope-seg button[data-scope="tomorrow"]')?.getAttribute('aria-pressed');
      const dateText = document.getElementById('scope-date-label')?.textContent || '';
      const statusText = document.getElementById('scope-status-text')?.textContent || '';
      const storedDay = sessionStorage.getItem('nba_analysis_day');
      const pickGroupAfterDay = { group: state.pickGroup, stored: sessionStorage.getItem('nba_pick_group'), active: document.querySelector('#pick-group-seg button.active')?.dataset.v };
      // Mismatch UI: explicit action, no mixed dates.
      state.scopeMeta = { status: 'mismatch', target_date: '2026-12-18', snapshot_scope: { target_date: '2026-12-17' }, message: 'El snapshot disponible pertenece a la jornada 2026-12-17; calcula la jornada solicitada (2026-12-18).', action_label: 'Calcular jornada de mañana' };
      state.analysisScope = state.scopeMeta; state.scopeMismatch = true; state.picks = [];
      updateScopeControls(); renderPicks({ force: true });
      const mismatchStatus = document.getElementById('scope-status-text')?.textContent || '';
      const mismatchStatusAmber = document.getElementById('scope-status-text')?.classList.contains('amber');
      const emptyText = document.getElementById('tiers-grid')?.innerText || '';
      const hasCalculateBtn = !![...document.querySelectorAll('#tiers-grid button')].find(b => /Calcular jornada de mañana/.test(b.textContent));
      const scopeMismatchInvalidates = state.scopeMismatch === true;
      // Return to a healthy scoped state without another network round-trip.
      state.scopeMismatch = false; state.scopeMeta = { status: 'scoped', target_date: '2026-12-18' };
      state.analysisScope = state.scopeMeta; updateScopeControls();
      return { scopeRequests, activeScopeBtn, scopeAria, dateText, statusText, storedDay, pickGroupAfterDay, mismatchStatus, mismatchStatusAmber, emptyText, hasCalculateBtn, scopeMismatchInvalidates };
    `);
    assert.equal(scopeTest.activeScopeBtn, 'tomorrow');
    assert.equal(scopeTest.scopeAria, 'true');
    assert.match(scopeTest.dateText, /Jornada: Mañana/);
    assert.equal(scopeTest.storedDay, 'tomorrow');
    assert.deepEqual(scopeTest.pickGroupAfterDay, { group: 'schedule', stored: 'schedule', active: 'schedule' });
    const scopedUrls = scopeTest.scopeRequests.join(' ');
    for (const endpoint of ['slate', 'insights', 'picks', 'props']) {
      assert.ok(scopedUrls.includes(`/api/nba/${endpoint}?`) || scopedUrls.includes(`/api/nba/${endpoint}?`), `missing request ${endpoint}`);
    }
    assert.ok(scopeTest.scopeRequests.some(u => u.includes('/api/nba/slate?day=tomorrow')));
    assert.ok(scopeTest.scopeRequests.some(u => u.includes('/api/nba/insights?min_hit_rate=50&day=tomorrow')));
    assert.ok(scopeTest.scopeRequests.some(u => u.includes('/api/nba/picks?day=tomorrow')));
    assert.ok(scopeTest.scopeRequests.some(u => u.includes('/api/nba/props?day=tomorrow')));
    assert.match(scopeTest.mismatchStatus, /2026-12-17/);
    assert.equal(scopeTest.mismatchStatusAmber, true);
    assert.match(scopeTest.emptyText, /Calcular jornada de mañana/);
    assert.equal(scopeTest.hasCalculateBtn, true);
    assert.equal(scopeTest.scopeMismatchInvalidates, true);

    // 3. Version polling avoids heavy downloads; visible render skips unchanged DOM and preserves state.
    const renderTest = await cdp.eval(`
      const sleep = ms => new Promise(r => setTimeout(r, ms));
      const startIso = new Date(Date.now() + 7200000).toISOString();
      const todayKey = PickSchedule.scopeDayKey('today', Date.now());
      state.analysisDay = PickSchedule.dayKey(startIso) === todayKey ? 'today' : 'tomorrow';
      state.scopeMismatch = false; state.scopeMeta = { status: 'scoped', target_date: PickSchedule.dayKey(startIso) };
      state.picks = [{
        kind: 'prop', tier: 'A', player: 'Shai Gilgeous-Alexander', selection: 'Shai Gilgeous-Alexander Más de 30.5 Puntos',
        match_key: 'OKC_vs_LAL_2026-12-17', match_name: 'Oklahoma City Thunder @ Los Angeles Lakers',
        market_code: 'player_points', market: 'Puntos', side: 'over', line: 30.5, bookmaker: 'BetPlay',
        odds: 1.9, start_time: startIso, est_prob_pct: 65, market_prob_pct: 52, model_probability: 0.65,
        market_probability: 0.52, stats_prob_pct: 60, alpha_score: 62, units: 0.25, projection: 31.2,
        ev_pct: 12.4, ev_shrunk_pct: 8.1, edge_p05_pct: -2, edge_p95_pct: 19, distribution: 'normal',
        bettable: true, needs_review: false, signal_status: 'BETTABLE', payout: { stake_cop: 500 },
        recent_hits: [1,0,1,1,0], hits_l15: 3, games_l15: 5, hit_rate_l15_pct: 60, wilson_lb_pct: 45,
        data_snapshot_id: 1, issued_at: new Date().toISOString(), prediction_id: 'pred-render-1',
        market_style: 'two_way', devig_method: 'power',
      }];
      state.pickGroup = 'schedule'; state.pickQuality = 'all'; state.pickOperational = 'all'; state.pickSort = 'model';
      switchTab('picks'); await sleep(80);
      renderPicks({ force: true });
      const grid = document.getElementById('tiers-grid');
      const firstBefore = grid.firstElementChild;
      const details = grid.querySelector('details.pick-details');
      details.open = true;
      const focusBtn = grid.querySelector('button.btn-detail');
      focusBtn.focus();
      window.scrollTo(0, 180);
      const scrollBefore = window.scrollY;
      renderVisibleTab();
      const skippedSameNode = grid.firstElementChild === firstBefore;
      renderPicks({ force: true });
      const detailsAfter = grid.querySelector('details.pick-details');
      const activeAfter = document.activeElement;
      const focusLabelBefore = focusBtn.getAttribute('aria-label');
      const focusLabelAfter = activeAfter?.getAttribute ? activeAfter.getAttribute('aria-label') : null;
      const focusRestoredInNewGrid = grid.contains(activeAfter) && activeAfter?.classList.contains('btn-detail') && focusLabelAfter === focusLabelBefore;
      const scrollAfter = window.scrollY;
      // checkVersion uses /health data_version and does not redownload dashboard payloads.
      window.__fetchLog = [];
      const slateNodeBefore = document.getElementById('slate-body').firstElementChild;
      await loadAll({ silent: true, checkVersion: true });
      await sleep(120);
      const healthOnly = window.__fetchLog.length === 1 && window.__fetchLog[0].includes('/health');
      const slateSameNode = document.getElementById('slate-body').firstElementChild === slateNodeBefore;
      return {
        skippedSameNode, detailsOpen: !!detailsAfter?.open,
        focusPreserved: focusRestoredInNewGrid,
        scrollBefore, scrollAfter, healthOnly, fetchLog: window.__fetchLog, slateSameNode,
        sv: state.serverDataVersion, loading: state.loading,
      };
    `);
    assert.equal(renderTest.skippedSameNode, true);
    assert.equal(renderTest.detailsOpen, true);
    assert.equal(renderTest.focusPreserved, true);
    assert.ok(Math.abs(renderTest.scrollAfter - renderTest.scrollBefore) <= 2, `scroll not preserved: ${JSON.stringify(renderTest)}`);
    assert.equal(renderTest.healthOnly, true, JSON.stringify(renderTest));
    assert.equal(renderTest.slateSameNode, true);

    // 3b. Incremental pick rendering caps initial DOM and reveals the rest on demand.
    const incremental = await cdp.eval(`
      const sleep = ms => new Promise(r => setTimeout(r, ms));
      const startIso = new Date(Date.now() + 7200000).toISOString();
      const todayKey = PickSchedule.scopeDayKey('today', Date.now());
      state.analysisDay = PickSchedule.dayKey(startIso) === todayKey ? 'today' : 'tomorrow';
      state.pickDay = state.analysisDay;
      state.scopeMismatch = false; state.scopeMeta = { status: 'scoped', target_date: PickSchedule.dayKey(startIso) };
      state.pickGroup = 'tier'; state.pickQuality = 'all'; state.pickOperational = 'all'; state.pickSort = 'model'; state.pickSearch = ''; state.pickRenderLimit = 60;
      const basePick = {
        kind: 'prop', tier: 'A', player: 'Shai Gilgeous-Alexander', selection: 'Shai Gilgeous-Alexander Más de 30.5 Puntos',
        match_key: 'OKC_vs_LAL_2026-12-17', match_name: 'Oklahoma City Thunder @ Los Angeles Lakers',
        market_code: 'player_points', market: 'Puntos', side: 'over', line: 30.5, bookmaker: 'BetPlay',
        odds: 1.9, start_time: startIso, est_prob_pct: 65, market_prob_pct: 52, model_probability: 0.65,
        market_probability: 0.52, stats_prob_pct: 60, alpha_score: 62, units: 0.25, projection: 31.2,
        ev_pct: 12.4, ev_shrunk_pct: 8.1, edge_p05_pct: -2, edge_p95_pct: 19, distribution: 'normal',
        bettable: true, needs_review: false, signal_status: 'BETTABLE', payout: { stake_cop: 500 },
        recent_hits: [1,0,1,1,0], hits_l15: 3, games_l15: 5, hit_rate_l15_pct: 60, wilson_lb_pct: 45,
        data_snapshot_id: 1, issued_at: new Date().toISOString(), market_style: 'two_way', devig_method: 'power',
      };
      state.picks = Array.from({ length: 70 }, (_, i) => ({ ...basePick, player: 'Bulk Player ' + (i + 1), prediction_id: 'pred-bulk-' + i }));
      switchTab('picks'); await sleep(60);
      renderPicks({ force: true });
      const grid = document.getElementById('tiers-grid');
      const firstCards = grid.querySelectorAll('.pick-card').length;
      const moreBtn = [...grid.querySelectorAll('button')].find(b => /Mostrar 10 más/.test(b.textContent));
      const note = grid.innerText;
      const firstNode = grid.querySelector('.pick-card');
      if (moreBtn) moreBtn.click();
      await sleep(60);
      const afterCards = grid.querySelectorAll('.pick-card').length;
      const moreAfter = [...grid.querySelectorAll('button')].some(b => /Mostrar .* más/.test(b.textContent));
      const firstNodeReplaced = grid.querySelector('.pick-card') !== firstNode;
      return { firstCards, hasMoreBtn: !!moreBtn, noteShows60of70: /Mostrando 60 de 70/.test(note), afterCards, moreAfter, firstNodeReplaced };
    `);
    assert.equal(incremental.firstCards, 60);
    assert.equal(incremental.hasMoreBtn, true);
    assert.equal(incremental.noteShows60of70, true);
    assert.equal(incremental.afterCards, 70);
    assert.equal(incremental.moreAfter, false);

    // 4. Semantic hit sequence colors/text, EV/Tier not green, avatar sizes/fallback/attributes.
    const visuals = await cdp.eval(`
      const sleep = ms => new Promise(r => setTimeout(r, ms));
      const wrap = document.createElement('div');
      wrap.id = 'hit-test-wrap';
      wrap.innerHTML = renderHitSegments([1, 0, -1, null, 'x']);
      document.body.appendChild(wrap);
      const hit = wrap.querySelector('.hseg.hit'), miss = wrap.querySelector('.hseg.miss');
      const push = wrap.querySelector('.hseg.push'), unknown = wrap.querySelector('.hseg.unknown');
      const cs = el => getComputedStyle(el);
      const colors = {
        hit: cs(hit).backgroundColor, miss: cs(miss).backgroundColor,
        pushDash: cs(push).borderTopStyle, unknownImage: cs(unknown).backgroundImage,
        summary: wrap.querySelector('.hit-seq-summary')?.textContent || '',
        counts: { hit: wrap.querySelectorAll('.hseg.hit').length, miss: wrap.querySelectorAll('.hseg.miss').length, push: wrap.querySelectorAll('.hseg.push').length, unknown: wrap.querySelectorAll('.hseg.unknown').length },
      };
      const evCheck = { evPositive: evClass(12.5), evNegative: evClass(-1), profitPositive: profitClass(10) };
      const pillWrap = document.createElement('div');
      pillWrap.innerHTML = '<span class="pill a" id="tier-a-probe">A</span><span class="pm-v cyan" id="ev-pos-probe">+1%</span><span class="kpi-val red" id="ev-neg-probe">-1%</span><span class="pm-v green" id="profit-pos-probe">$1</span><span class="kpi-val muted" id="muted-probe">0</span>';
      document.body.appendChild(pillWrap);
      const tierColor = cs(document.getElementById('tier-a-probe')).color;
      const utilityColors = {
        evPos: cs(document.getElementById('ev-pos-probe')).color,
        evNeg: cs(document.getElementById('ev-neg-probe')).color,
        profitPos: cs(document.getElementById('profit-pos-probe')).color,
        muted: cs(document.getElementById('muted-probe')).color,
      };
      const avatarHtml = renderAvatar('Shai Gilgeous-Alexander', 123);
      const avatarWrap = document.createElement('div');
      avatarWrap.innerHTML = avatarHtml;
      document.body.appendChild(avatarWrap);
      const boxDesktop = avatarWrap.querySelector('.avatar-box');
      const rectDesktop = boxDesktop.getBoundingClientRect();
      const fallbackText = boxDesktop.querySelector('.av-fallback')?.textContent;
      const imgEl = boxDesktop.querySelector('img');
      const imgAttrs = imgEl ? { width: imgEl.getAttribute('width'), height: imgEl.getAttribute('height'), loading: imgEl.getAttribute('loading'), decoding: imgEl.getAttribute('decoding') } : null;
      return { colors, evCheck, tierColor, utilityColors, rectDesktop: { w: rectDesktop.width, h: rectDesktop.height }, fallbackText, imgAttrs };
    `);
    assert.deepEqual(visuals.colors.counts, { hit: 1, miss: 1, push: 1, unknown: 2 });
    assert.equal(visuals.colors.hit, 'rgb(114, 183, 154)');
    assert.equal(visuals.colors.miss, 'rgb(224, 112, 112)');
    assert.equal(visuals.colors.pushDash, 'dashed');
    assert.match(visuals.colors.unknownImage, /repeating-linear-gradient/);
    assert.match(visuals.colors.summary, /1 acierto histórico · 1 fallo histórico · 1 push\/void · 2 sin dato/);
    assert.equal(visuals.evCheck.evPositive, 'cyan');
    assert.equal(visuals.evCheck.evNegative, 'red');
    assert.equal(visuals.evCheck.profitPositive, 'green');
    assert.equal(visuals.utilityColors.evPos, 'rgb(111, 183, 217)');
    assert.equal(visuals.utilityColors.evNeg, 'rgb(224, 112, 112)');
    assert.equal(visuals.utilityColors.profitPos, 'rgb(114, 183, 154)');
    assert.equal(visuals.utilityColors.muted, 'rgb(132, 148, 168)');
    assert.notEqual(visuals.tierColor, visuals.colors.hit);
    assert.equal(visuals.rectDesktop.w, 60);
    assert.equal(visuals.rectDesktop.h, 60);
    assert.equal(visuals.fallbackText, 'SG');
    assert.deepEqual(visuals.imgAttrs, { width: '64', height: '64', loading: 'lazy', decoding: 'async' });
    await setViewport(390, 844);
    const mobileAvatar = await cdp.eval(`
      const box = document.querySelector('.avatar-box');
      const r = box.getBoundingClientRect();
      // Fresh URL string (not injected into DOM) avoids network load races;
      // then simulate a remembered image failure so the next render keeps initials only.
      const freshHtml = renderAvatar('Jayson Tatum', 456);
      window.__avatarFailed.add(headshotUrl(456));
      const retryHtml = renderAvatar('Jayson Tatum', 456);
      return { w: r.width, h: r.height, hasImg: freshHtml.includes('<img'), retryHasImg: retryHtml.includes('<img'), retryFallback: retryHtml.includes('JT') };
    `);
    assert.equal(mobileAvatar.w, 50);
    assert.equal(mobileAvatar.h, 50);
    assert.equal(mobileAvatar.hasImg, true);
    assert.equal(mobileAvatar.retryHasImg, false);
    assert.equal(mobileAvatar.retryFallback, true);
    await setViewport(1280, 1000);

    // 5. Mis apuestas live provisional UI + polling timer lifecycle.
    const betsTest = await cdp.eval(`
      const sleep = ms => new Promise(r => setTimeout(r, ms));
      localStorage.setItem('nba_api_token', 'e2e-token');
      state.activeTab = 'bets';
      switchTab('bets');
      for (let i = 0; i < 60 && !ledger.live; i++) await sleep(50);
      await sleep(120);
      const rows = Object.fromEntries([...document.querySelectorAll('#bet-history tr[data-bet-id]')].map(tr => [tr.dataset.betId, tr.innerText]));
      const statuses = Object.fromEntries([...document.querySelectorAll('#bet-history tr[data-bet-id]')].map(tr => [
        tr.dataset.betId, tr.querySelector('.bet-status')?.className + '|' + tr.querySelector('.bet-status')?.textContent
      ]));
      const wonColor = getComputedStyle(document.querySelector('#bet-history tr[data-bet-id="4"] .bet-status')).color;
      const liveStatusText = document.getElementById('bet-live-status')?.textContent || '';
      const timerWhileVisible = !!ledger.liveTimer;
      const liveRequests = (window.__fetchLog || []).filter(u => u.includes('/api/bets/live')).length;
      // Hidden tab stops polling timer; coming back resumes only when visible.
      Object.defineProperty(document, 'hidden', { configurable: true, get: () => true });
      document.dispatchEvent(new Event('visibilitychange'));
      await sleep(30);
      const timerAfterHidden = ledger.liveTimer;
      Object.defineProperty(document, 'hidden', { configurable: true, get: () => false });
      document.dispatchEvent(new Event('visibilitychange'));
      await sleep(150);
      const timerAfterVisible = !!ledger.liveTimer;
      switchTab('slate');
      await sleep(30);
      const timerAfterLeave = ledger.liveTimer;
      return { rowCount: Object.keys(rows).length, rows, statuses, wonColor, liveStatusText, timerWhileVisible, liveRequests, timerAfterHidden, timerAfterVisible, timerAfterLeave };
    `);
    assert.equal(betsTest.rowCount, 5);
    assert.match(betsTest.rows['1'], /En vivo/);
    assert.match(betsTest.rows['1'], /LAL 48 - 55 BOS/);
    assert.match(betsTest.rows['1'], /Puntos: 14/);
    assert.match(betsTest.rows['1'], /Línea registrada 20,5/);
    assert.match(betsTest.rows['1'], /por debajo de la línea por ahora/);
    assert.match(betsTest.rows['1'], /ESPN \(provisional\)/);
    assert.match(betsTest.rows['1'], /congelados al registrar/);
    assert.match(betsTest.rows['2'], /Descanso/);
    assert.match(betsTest.rows['2'], /por debajo de la línea por ahora/);
    assert.doesNotMatch(betsTest.rows['2'], /Ganada/);
    assert.match(betsTest.rows['3'], /En revisión/);
    assert.match(betsTest.rows['3'], /unsupported_market_for_local_tracking/);
    assert.match(betsTest.rows['4'], /Ganada/);
    assert.match(betsTest.statuses['4'], /bet-status--won/);
    assert.equal(betsTest.wonColor, 'rgb(114, 183, 154)');
    assert.match(betsTest.rows['5'], /En revisión/);
    assert.match(betsTest.rows['5'], /Conflicto/);
    assert.match(betsTest.rows['5'], /obsoleto/);
    assert.match(betsTest.rows['5'], /TimeoutError/);
    assert.match(betsTest.rows['5'], /Fallos consecutivos: 2/);
    assert.match(betsTest.liveStatusText, /Seguimiento live provisional/);
    assert.equal(betsTest.timerWhileVisible, true);
    assert.equal(betsTest.timerAfterHidden, null);
    assert.equal(betsTest.timerAfterVisible, true);
    assert.equal(betsTest.timerAfterLeave, null);

    // 6. Session persistence is reflected from the first render after reload.
    await cdp.eval(`sessionStorage.setItem('nba_pick_group','schedule'); sessionStorage.setItem('nba_analysis_day','tomorrow'); localStorage.setItem('nba_api_token','e2e-token'); return true;`);
    await cdp.send('Page.reload');
    await waitForDashboard();
    await cdp.eval('await new Promise(r=>setTimeout(r,700)); return true;');
    const persisted = await cdp.eval(`
      const sleep = ms => new Promise(r => setTimeout(r, ms));
      const initial = { day: state.analysisDay, pickGroup: state.pickGroup, storedDay: sessionStorage.getItem('nba_analysis_day'), storedGroup: sessionStorage.getItem('nba_pick_group') };
      switchTab('picks'); await sleep(80);
      const activeDay = document.querySelector('#scope-seg button.active')?.dataset.scope;
      const activeGroup = document.querySelector('#pick-group-seg button.active')?.dataset.v;
      const groupAria = document.querySelector('#pick-group-seg button[data-v="schedule"]')?.getAttribute('aria-pressed');
      return { initial, activeDay, activeGroup, groupAria, dateText: document.getElementById('scope-date-label')?.textContent || '' };
    `);
    assert.deepEqual(persisted.initial, { day: 'tomorrow', pickGroup: 'schedule', storedDay: 'tomorrow', storedGroup: 'schedule' });
    assert.equal(persisted.activeDay, 'tomorrow');
    assert.equal(persisted.activeGroup, 'schedule');
    assert.equal(persisted.groupAria, 'true');
    assert.match(persisted.dateText, /Jornada: Mañana/);

    console.log('phase17 UI E2E assertions passed:', JSON.stringify({
      tierCards: tierTest.tierCards, scheduleCards: tierTest.schedCards,
      scopeRequests: scopeTest.scopeRequests.length, healthOnly: renderTest.healthOnly,
      detailsOpen: renderTest.detailsOpen, focusPreserved: renderTest.focusPreserved,
      hitColor: visuals.colors.hit, avatarDesktop: visuals.rectDesktop.w, avatarMobile: mobileAvatar.w,
      betRows: betsTest.rowCount, liveTimerHidden: betsTest.timerAfterHidden,
      persistedDay: persisted.initial.day, persistedGroup: persisted.initial.pickGroup,
    }));
  } finally {
    if (cdp) cdp.close();
    try { proc.kill(); } catch (_) {}
    await new Promise((resolve) => server.close(resolve));
    try { fs.rmSync(profileDir, { recursive: true, force: true }); } catch (_) {}
  }
}
main().catch((err) => { console.error(err && err.stack || err); process.exit(1); });
