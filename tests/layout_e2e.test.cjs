/*
 * Real-browser E2E layout regression using headless Edge via CDP.
 * Serves the actual api/static files with a small mock API (no providers/DB writes)
 * and checks: local font loading, Observability/pick/table layout, 390px mobile
 * navigation, and CSS viewports equivalent to 125% and 200% zoom of 1280px.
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
  console.error('No Edge/Chrome executable found for layout_e2e.test.cjs');
  process.exit(1);
}

const MIME = {
  '.html': 'text/html; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.js': 'application/javascript; charset=utf-8',
  '.woff2': 'font/woff2',
  '.txt': 'text/plain; charset=utf-8',
  '.svg': 'image/svg+xml',
  '.json': 'application/json; charset=utf-8',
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
  const raw = JSON.stringify(body);
  res.writeHead(status, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' });
  res.end(raw);
}

function createMockServer() {
  const now = new Date().toISOString();
  const later = new Date(Date.now() + 3600_000).toISOString();
  const end = new Date(Date.now() + 13 * 86400_000).toISOString();
  const trial = {
    state: 'open', status: 'open', closed: false, compatible: true,
    experiment_id: 'exp-e2e-001', started_at: now, ends_at: end,
    closed_at: null, close_reason: null, prediction_count: 0,
    data_snapshot_id: 1, fingerprint: 'fp-e2e', model_fingerprint: 'fp-e2e',
    day: 1, days: 14, policy: 'trial-2026-12-v1', experimental: true,
    message: 'Prueba experimental: ventaja aún no demostrada',
  };
  const quality = {
    ok: true, overall_status: 'ok', observed_at: now, badges: [],
    sources: {
      colombia_raw: { status: 'ok', availability_status: 'available', fresh: true, details: {}, badges: [] },
      injuries: { status: 'ok', availability_status: 'available', fresh: true, details: {}, badges: [] },
      availability: { status: 'ok', availability_status: 'available', fresh: true, details: { team_cells_total: 2, submitted_cells: 2 }, badges: [] },
      schedule: { status: 'ok', availability_status: 'available', fresh: true, details: { conflicts: 0, confirmed: 1 }, badges: [] },
      snapshots: { status: 'ok', availability_status: 'available', fresh: true, details: {}, badges: [] },
    },
  };
  const diagnostics = {
    generated_at: now, observed_at: now, scope: 'global', experiment: trial,
    model: { version: '4.3.0', current_fingerprint: 'fp-e2e', experiment_fingerprint: 'fp-e2e', compatible: true },
    experiment_id: 'exp-e2e-001', model_version: '4.3.0', model_fingerprint: 'fp-e2e',
    calibration: {
      generated_at: now, observed_at: now, scope: 'global', n_predictions: 0, n_resolved: 0,
      n_pending: 0, min_calibration_sample: 250, sample_status: 'no_predictions',
      metric_status: 'not_computable_no_predictions', has_results: false,
      pending_excluded_from_metrics: true, brier_score: null, log_loss: null, ece: null,
      evaluated_period: null, segments: {},
      rejections: { observation_count: 0, observations_total: 0, rejection_rate_pct: 0, by_reason: {} },
    },
    data_quality: quality, predictions: [], observations: [],
  };
  const server = http.createServer((req, res) => {
    const url = new URL(req.url, 'http://127.0.0.1');
    const pathname = decodeURIComponent(url.pathname);
    if (pathname.startsWith('/api/')) {
      if (pathname === '/health') return jsonResponse(res, 200, { status: 'ok', version: '4.3.0', refresh: { running: false, progress: 0, stage: 'idle' } });
      if (pathname === '/api/trial') return jsonResponse(res, 200, trial);
      if (pathname === '/api/analytics/data-quality') return jsonResponse(res, 200, quality);
      if (pathname === '/api/analytics/diagnostics') return jsonResponse(res, 401, { detail: 'API token requerido' });
      if (pathname === '/api/nba/picks') return jsonResponse(res, 200, { summary: {}, tier_a: [], tier_b: [], tier_c: [], parlays: [], updated_at: now });
      if (pathname === '/api/nba/slate') return jsonResponse(res, 200, { games: [], updated_at: now });
      if (pathname === '/api/nba/insights') return jsonResponse(res, 200, { insights: [], updated_at: now });
      if (pathname === '/api/nba/props') return jsonResponse(res, 200, { props: [], events: {}, updated_at: now });
      if (pathname === '/api/nba/books') return jsonResponse(res, 200, { books: [], odds_api: {}, updated_at: now });
      if (pathname === '/api/nba/quote-board') return jsonResponse(res, 200, { rows: [], total: 0, markets: [], reference_events: [] });
      if (pathname === '/api/bets') return jsonResponse(res, 200, { bets: [] });
      if (pathname === '/api/bankroll') return jsonResponse(res, 200, { current_cop: 30000, in_play_cop: 0, daily_exposure_cop: 0, limits: {} });
      if (pathname === '/api/analytics/validation') return jsonResponse(res, 200, { readiness: {}, targets: {}, calibration: {}, clv: {} });
      if (pathname === '/api/analytics/model-lab') return jsonResponse(res, 200, {});
      if (pathname === '/api/nba/game-projections') return jsonResponse(res, 200, {});
      if (pathname === '/api/nba/slate-audit') return jsonResponse(res, 200, { games: [], candidates: [], total: 0 });
      if (pathname === '/api/nba/opportunities') return jsonResponse(res, 200, { games: [] });
      if (pathname === '/api/nba/injuries') return jsonResponse(res, 200, { by_player: {}, by_team: {} });
      if (pathname === '/api/nba/b2b') return jsonResponse(res, 200, { teams: [] });
      return jsonResponse(res, 200, {});
    }
    let rel = pathname === '/' ? 'index.html' : pathname.replace(/^\/+/, '');
    if (rel.startsWith('static/')) rel = rel.slice('static/'.length);
    const file = path.resolve(STATIC, rel);
    if (!file.startsWith(STATIC) || !fs.existsSync(file) || !fs.statSync(file).isFile()) {
      res.writeHead(404); res.end('not found'); return;
    }
    const ext = path.extname(file).toLowerCase();
    res.writeHead(200, { 'Content-Type': MIME[ext] || 'application/octet-stream', 'Cache-Control': 'no-store' });
    fs.createReadStream(file).pipe(res);
  });
  return server;
}

async function waitForEndpoint(url, timeoutMs = 8000) {
  const start = Date.now();
  while (Date.now() - start < timeoutMs) {
    try {
      const r = await fetch(url);
      if (r.ok) return await r.json();
    } catch (_) {}
    await new Promise((r) => setTimeout(r, 100));
  }
  throw new Error(`timeout waiting for ${url}`);
}

class CDP {
  constructor(wsUrl) {
    this.nextId = 1;
    this.pending = new Map();
    this.ws = new WebSocket(wsUrl);
    this.ready = new Promise((resolve, reject) => {
      this.ws.addEventListener('open', resolve);
      this.ws.addEventListener('error', reject);
    });
    this.ws.addEventListener('message', (ev) => {
      let msg;
      try { msg = JSON.parse(ev.data); } catch (_) { return; }
      if (msg.id && this.pending.has(msg.id)) {
        const { resolve, reject } = this.pending.get(msg.id);
        this.pending.delete(msg.id);
        if (msg.error) reject(new Error(msg.error.message || JSON.stringify(msg.error)));
        else resolve(msg.result);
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
    const r = await this.send('Runtime.evaluate', {
      expression: `(async()=>{${script}})()`,
      awaitPromise: true,
      returnByValue: true,
    });
    if (r.exceptionDetails) {
      throw new Error(r.exceptionDetails.exception?.description || r.exceptionDetails.text || 'evaluation failed');
    }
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
  const profileDir = fs.mkdtempSync(path.join(os.tmpdir(), 'nba-layout-e2e-'));
  const proc = spawn(BROWSER_PATH, [
    '--headless=new', `--remote-debugging-port=${debugPort}`, `--user-data-dir=${profileDir}`,
    '--no-first-run', '--no-default-browser-check', '--disable-gpu', '--hide-scrollbars',
    '--window-size=1280,900', 'about:blank',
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
    const setViewport = async (width, height, scale = 1) => {
      await cdp.send('Emulation.setDeviceMetricsOverride', {
        width, height, screenWidth: width, screenHeight: height,
        deviceScaleFactor: scale, mobile: false,
      });
      await cdp.eval('await new Promise(r=>setTimeout(r,180)); return true;');
    };
    const waitForDashboard = async () => {
      const start = Date.now();
      while (Date.now() - start < 8000) {
        try {
          const ready = await cdp.eval(`return document.readyState === 'complete' && !!document.getElementById('tiers-grid') && typeof renderPickCard === 'function';`);
          if (ready) return;
        } catch (_) {}
        await new Promise((r) => setTimeout(r, 120));
      }
      throw new Error('dashboard did not finish loading');
    };

    await setViewport(1280, 900, 1);
    await cdp.send('Page.navigate', { url: baseUrl + '/' });
    await waitForDashboard();
    await cdp.eval('await new Promise(r=>setTimeout(r,900)); return true;');

    const font = await cdp.eval(`
      await document.fonts.ready;
      const resources = performance.getEntriesByType('resource').map(e => e.name);
      const fontResources = resources.filter(n => /\\.woff2(\\?|$)/i.test(n));
      return {
        loaded: document.fonts.check('16px "Plus Jakarta Sans"'),
        bodyFont: getComputedStyle(document.body).fontFamily,
        bodySize: parseFloat(getComputedStyle(document.body).fontSize),
        fontResources,
        remoteFontResources: resources.filter(n => /fonts\\.(googleapis|gstatic)\\.com/i.test(n)),
        wordmarkLines: (() => { const e = document.querySelector('.sb-brand h1'); return e ? e.getClientRects().length : 0; })(),
        brandOverflow: (() => { const e = document.querySelector('.sb-brand'); return e ? e.scrollWidth > e.clientWidth + 1 : false; })(),
      };
    `);
    assert.equal(font.loaded, true, 'local Plus Jakarta Sans did not load in browser');
    assert.match(font.bodyFont, /Plus Jakarta Sans/);
    assert.ok(font.bodySize >= 14.5, `body font size too small: ${font.bodySize}`);
    assert.equal(font.remoteFontResources.length, 0, 'remote font resource requested');
    assert.ok(font.fontResources.some((u) => u.includes('/static/fonts/plus-jakarta-sans-latin.woff2')), 'local font resource missing');
    assert.equal(font.wordmarkLines, 1, 'brand wordmark wraps at desktop');
    assert.equal(font.brandOverflow, false, 'brand overflows sidebar');

    // Inject representative long-name pick card and dense table row using the app's real renderers.
    const injected = await cdp.eval(`
      const sleep = ms => new Promise(r => setTimeout(r, ms));
      const nowIso = new Date().toISOString();
      const startIso = new Date(Date.now() + 7200000).toISOString();
      const pick = {
        kind: 'prop', tier: 'A', player: 'Shai Gilgeous-Alexander', selection: 'Shai Gilgeous-Alexander',
        match_key: 'OKC_vs_LAL_2026-12-16', match_name: 'Oklahoma City Thunder @ Los Angeles Lakers',
        market_code: 'player_points', market: 'Puntos', side: 'over', line: 30.5,
        bookmaker: 'BetPlay', odds: 1.9, start_time: startIso,
        est_prob_pct: 65, market_prob_pct: 52, model_probability: 0.65, market_probability: 0.52,
        stats_prob_pct: 60, alpha_score: 62, units: 0.25, projection: 31.2, ev_pct: 12.4,
        ev_shrunk_pct: 8.1, edge_p05_pct: -2, edge_p95_pct: 19, distribution: 'normal',
        bettable: true, needs_review: false, signal_status: 'BETTABLE', payout: { stake_cop: 500 },
        recent_hits: [1,0,1,1,1,0,1,1,1,0,1,1,1,0,1], hits_l15: 10, games_l15: 15,
        hit_rate_l15_pct: 66.7, wilson_lb_pct: 55.2, data_snapshot_id: 1, issued_at: nowIso,
        prediction_id: 'pred-e2e-001', market_style: 'two_way', devig_method: 'power', market_vig_pct: 4.5,
      };
      switchTab('picks'); await sleep(120);
      const grid = document.getElementById('tiers-grid');
      grid.innerHTML = '<div class="tiers-grid"><div class="tier-col"><div class="tier-head"><h3>Tier A</h3><span class="pill a mono">1</span></div>' + renderPickCard(pick, 0) + '</div></div>';
      const row = {
        key: 'e2e-row', match_key: 'OKC_vs_LAL_2026-12-16', match: 'Oklahoma City Thunder @ Los Angeles Lakers',
        isLive: false, player: 'Shai Gilgeous-Alexander', player_id: null, market: 'player_points',
        lineLabel: '30.5', bestOver: { odds: 1.91, book: 'BetPlay' }, bestUnder: { odds: 1.95, book: 'Rushbet' },
        consOver: 0.49, consUnder: 0.51, evOver: 0.042, evUnder: -0.031, bookCount: 4, pick: null,
      };
      state.rows = [row, { ...row, key: 'e2e-row-2', player: 'LeBron James', lineLabel: '24.5', evOver: -0.012, evUnder: 0.021 }];
      state.filtered = state.rows;
      state.page = 1; state.pageSize = 50; state.favorites = new Set();
      renderTable();
      return { cards: document.querySelectorAll('#tab-picks .pick-card').length, rows: document.querySelectorAll('#rows-body tr[data-key]').length };
    `);
    assert.equal(injected.cards, 1);
    assert.equal(injected.rows, 2);

    // Representative Jornada + Picks data: the 2nd game has missing B2B values
    // (must not count as alerts), Tier B has a BETTABLE pick (must not inflate
    // Tier A apostables), and parlay config is explicitly disabled.
    const slateState = await cdp.eval(`
      const sleep = ms => new Promise(r => setTimeout(r, ms));
      const nowIso = new Date().toISOString();
      const startIso = new Date(Date.now() + 7200000).toISOString();
      const pick = {
        kind: 'prop', tier: 'A', player: 'Shai Gilgeous-Alexander', selection: 'Shai Gilgeous-Alexander — Más de 30.5 Puntos',
        match_key: 'OKC_vs_LAL_2026-12-16', match_name: 'Oklahoma City Thunder @ Los Angeles Lakers',
        market_code: 'player_points', market: 'Puntos', side: 'over', line: 30.5,
        bookmaker: 'BetPlay', odds: 1.9, start_time: startIso,
        est_prob_pct: 65, market_prob_pct: 52, model_probability: 0.65, market_probability: 0.52,
        stats_prob_pct: 60, alpha_score: 62, units: 0.25, projection: 31.2, ev_pct: 12.4,
        ev_shrunk_pct: 8.1, edge_p05_pct: -2, edge_p95_pct: 19, distribution: 'normal',
        bettable: true, needs_review: false, signal_status: 'BETTABLE', payout: { stake_cop: 500 },
        recent_hits: [1,0,1,1,1,0,1,1,1,0,1,1,1,0,1], hits_l15: 10, games_l15: 15,
        hit_rate_l15_pct: 66.7, wilson_lb_pct: 55.2, data_snapshot_id: 1, issued_at: nowIso,
        prediction_id: 'pred-e2e-001', market_style: 'two_way', devig_method: 'power', market_vig_pct: 4.5,
      };
      const tierB = { ...pick, tier: 'B', player: 'Tier B Player', prediction_id: 'pred-e2e-b', signal_status: 'BETTABLE', payout: { stake_cop: 500 } };
      const paperA = { ...pick, player: 'Paper Player', prediction_id: 'pred-e2e-paper', signal_status: 'PAPER_SIGNAL', bettable: false, payout: { stake_cop: 0 } };
      state.picks = [pick, tierB, paperA];
      state.parlays = [];
      state.paperParlays = [];
      state.parlaysEnabled = false;
      state.parlayRules = { enabled: false, max_odds: 2.5, correlation_penalty: 0.85 };
      state.modelAssumptions = { b2b_away_factor: 0.945, b2b_home_factor: 0.965, bootstrap_samples: 300 };
      state.propsSummary = { received_props: 3, normalized_props: 3, live_excluded: 1, pregame_candidates: 2, availability_eligible_pregame: 1, pregame_eligible: 1, valid_two_sided: 1, m0_calculable: 1 };
      state.availabilitySummary = { policy: 'availability_both_teams_submitted_v1', status: 'ok', report_events_total: 2, report_events_eligible: 1, report_events_excluded: 1, team_cells: { submitted: 3, not_submitted: 1 }, excluded_teams: { DAL: 'availability_team_not_submitted' }, report_excluded_event_keys: { DAL_vs_PHI_2026_12_16: 'availability_team_not_submitted:DAL:not_submitted' } };
      state.slateDateRange = { start: '2026-12-16', end: '2026-12-16', distinct_dates: ['2026-12-16'], is_single_day: true };
      state.summary = { version: '4.3.0', model_fingerprint: 'fp-e2e' };
      state.slate = [
        { match_key: 'OKC_vs_LAL_2026-12-16', match_name: 'Lakers @ Thunder', home_abbr: 'OKC', away_abbr: 'LAL',
          home_team: 'Oklahoma City Thunder', away_team: 'Los Angeles Lakers', start_time: startIso,
          date_co: '2026-12-16', day_label: 'Hoy', time_co: '7:00 PM', is_live: false,
          home_b2b: 'b2b', away_b2b: 'none', books: ['BetPlay'], props_count: 3,
          props_live_count: 1, props_pregame_count: 2,
          availability_status: 'submitted', availability_eligible: true, availability_reason: null,
          availability_teams: { OKC: { status: 'submitted' }, LAL: { status: 'submitted' } },
          tier_a_count: 1, tier_b_count: 1, tier_c_count: 0, home_spread: -2.5, total_line: 220.5,
          picks: [pick], top_insights: [] },
        { match_key: 'MIA_vs_NYK_2026-12-16', match_name: 'Heat @ Knicks', home_abbr: 'NYK', away_abbr: 'MIA',
          home_team: 'New York Knicks', away_team: 'Miami Heat', start_time: startIso,
          date_co: '2026-12-16', day_label: 'Hoy', time_co: '8:00 PM', is_live: false,
          home_b2b: undefined, away_b2b: null, books: ['BetPlay'], props_count: 2,
          props_live_count: 0, props_pregame_count: 2,
          availability_status: 'unknown', availability_eligible: false,
          availability_reason: 'availability_team_not_submitted:DAL:not_submitted',
          availability_teams: { NYK: { status: 'submitted' }, MIA: { status: 'not_submitted' } },
          tier_a_count: 0, tier_b_count: 0, tier_c_count: 0, home_spread: null, total_line: null,
          picks: [], top_insights: [] },
      ];
      state.hasSnapshot = true;
      state.validation = {
        calibration: { n: 0, resolved: 0, unresolved: 0, match_days: 0, reason: 'Sin resultados prospectivos', brier_model: null, brier_market: null, log_loss_model: null, log_loss_market: null, ece_model: null, ece_market: null },
        clv: { n: 0 }, readiness: {}, targets: { clv_total: 150, calibration_total: 250 },
      };
      state.bankroll = { current_cop: 30000, in_play_cop: 0, daily_exposure_cop: 0 };
      state.exposure = { limits: { MAX_DAILY_EXPOSURE_PCT: 0.15 } };
      state.financialAuthError = false;
      localStorage.setItem('nba_api_token', 'e2e-token');
      renderSlate();
      renderKpis();
      renderPicks();
      renderValidation();
      await sleep(80);
      const kpiText = (document.getElementById('slate-kpis')?.innerText || '').replace(/\\s+/g, ' ').trim();
      const rulesText = (document.getElementById('slate-rules-body')?.textContent || '').replace(/\\s+/g, ' ').trim();
      const metricHelpText = (document.getElementById('slate-metrics-help')?.textContent || '').replace(/\\s+/g, ' ').trim();
      const availabilityText = (document.getElementById('slate-availability')?.innerText || '').replace(/\\s+/g, ' ').trim();
      const visibleSlateText = [
        document.getElementById('slate-kpis')?.innerText,
        document.getElementById('slate-availability')?.innerText,
        document.getElementById('slate-meta')?.innerText,
        document.querySelector('#slate-rules-card > summary')?.innerText,
        ...[...document.querySelectorAll('#slate-body .game-card')].map(el => el.innerText),
      ].join(' ').replace(/\\s+/g, ' ').trim();
      const rulesCard = document.getElementById('slate-rules-card');
      const validationText = (document.getElementById('validation-root')?.innerText || '').replace(/\\s+/g, ' ').trim();
      return {
        kpiText, rulesText, metricHelpText, availabilityText, validationText,
        rulesTag: rulesCard?.tagName, rulesOpen: rulesCard?.open,
        visibleHasInternalNames: /ENABLE_PARLAYS|state\\.parlays|state\\.paperParlays/.test(visibleSlateText),
      };
    `);
    assert.match(slateState.kpiText, /Partidos en Jornada/);
    assert.match(slateState.kpiText, /1 apostable · 1 señal papel/);
    assert.match(slateState.kpiText, /Combinadas evaluables: 0/);
    assert.match(slateState.kpiText, /Simulaciones en papel: 0/);
    assert.match(slateState.kpiText, /Combinadas desactivadas/);
    assert.match(slateState.kpiText, /Cuota máxima: 2,50 · Factor supuesto de correlación: ×0,85/);
    assert.match(slateState.kpiText, /1 prop prepartido elegible/);
    assert.match(slateState.kpiText, /Recibidos: 3 · En vivo excluidos: 1/);
    assert.doesNotMatch(slateState.kpiText, /ENABLE_PARLAYS|state\\.parlays|state\\.paperParlays/);
    assert.doesNotMatch(slateState.kpiText, /Ajuste supuesto del modelo/);
    assert.equal(slateState.rulesTag, 'DETAILS');
    assert.equal(slateState.rulesOpen, false);
    assert.equal(slateState.visibleHasInternalNames, false);
    assert.match(slateState.availabilityText, /Disponibilidad oficial: 1 de 2 partidos con ambos equipos reportados/);
    assert.match(slateState.availabilityText, /Equipos sin reporte: DAL/);
    assert.match(slateState.rulesText, /Combinadas desactivadas/);
    assert.match(slateState.rulesText, /ENABLE_PARLAYS = false/);
    assert.match(slateState.rulesText, /Cuota máxima: 2,50/);
    assert.match(slateState.rulesText, /Factor supuesto de correlación: ×0,85/);
    assert.match(slateState.rulesText, /no validado/);
    assert.match(slateState.rulesText, /Ajuste supuesto del modelo: visitante −5,5 % · local −3,5 %/);
    assert.match(slateState.metricHelpText, /EV\* \(valor esperado contraído\)/);
    assert.match(slateState.metricHelpText, /Wilson LB \(límite inferior de Wilson al 90 %\)/);
    assert.match(slateState.metricHelpText, /Intervalo bootstrap 90 %/);
    assert.match(slateState.metricHelpText, /Población:/);
    assert.match(slateState.metricHelpText, /Muestra:/);
    assert.match(slateState.validationText, /No disponible/);
    assert.match(slateState.validationText, /Brier Score/);
    assert.match(slateState.validationText, /ECE \(Expected Calibration Error\)/);

    const measureView = async (tab) => {
      return await cdp.eval(`
        switchTab(${JSON.stringify(tab)});
        await new Promise(r=>setTimeout(r,${tab === 'observability' ? 350 : 180}));
        document.body.scrollTop = 0; document.documentElement.scrollTop = 0;
        const doc = document.documentElement;
        const root = document.querySelector('.tab-panel.active');
        const cards = [...root.querySelectorAll('.card, .pick-card, .obs-card, .obs-source, .metric-help, .rule-item, .metric-help-item, .parlay-group')];
        const overflowingCards = cards.filter(el => {
          const r = el.getBoundingClientRect();
          return r.width > 0 && (r.right > innerWidth + 1.5 || r.left < -1.5 || el.scrollWidth > el.clientWidth + 2 && getComputedStyle(el).overflowX === 'visible');
        }).slice(0, 3).map(el => ({ cls: (el.className || '').toString().slice(0, 40), right: Math.round(el.getBoundingClientRect().right), sw: el.scrollWidth, cw: el.clientWidth }));
        const activeTableWrap = root.querySelector('.table-wrap');
        return {
          tab: ${JSON.stringify(tab)},
          innerWidth,
          scrollWidth: doc.scrollWidth,
          overflow: doc.scrollWidth > innerWidth + 1,
          cards: cards.length,
          overflowingCards,
          tableLocalScroll: activeTableWrap ? {
            clientWidth: activeTableWrap.clientWidth, scrollWidth: activeTableWrap.scrollWidth,
            overflowX: getComputedStyle(activeTableWrap).overflowX,
            role: activeTableWrap.getAttribute('role'), tabindex: activeTableWrap.getAttribute('tabindex'),
          } : null,
          h1Size: root.querySelector('h1') ? parseFloat(getComputedStyle(root.querySelector('h1')).fontSize) : null,
          tdSize: root.querySelector('td') ? parseFloat(getComputedStyle(root.querySelector('td')).fontSize) : null,
          btnSize: root.querySelector('.btn') ? parseFloat(getComputedStyle(root.querySelector('.btn')).fontSize) : null,
          bodyFont: getComputedStyle(document.body).fontFamily,
        };
      `);
    };

    const viewports = [
      { name: 'desktop-1280', width: 1280, height: 900, scale: 1, zoom: '100%' },
      { name: 'zoom-125-equivalent', width: 1024, height: 800, scale: 1.25, zoom: '125% of 1280' },
      { name: 'zoom-200-equivalent', width: 640, height: 700, scale: 2, zoom: '200% of 1280' },
      { name: 'mobile-390', width: 390, height: 844, scale: 1, zoom: '100% mobile' },
    ];
    const results = {};
    for (const vp of viewports) {
      await setViewport(vp.width, vp.height, vp.scale);
      results[vp.name] = {};
      for (const tab of ['observability', 'picks', 'slate', 'validation', 'lines']) {
        const m = await measureView(tab);
        assert.equal(m.overflow, false, `${vp.name}/${tab} has global horizontal overflow: ${JSON.stringify(m)}`);
        assert.equal(m.overflowingCards.length, 0, `${vp.name}/${tab} has overflowing cards: ${JSON.stringify(m.overflowingCards)}`);
        assert.match(m.bodyFont, /Plus Jakarta Sans/);
        if (tab === 'slate') {
          assert.ok(m.cards >= 4, `${vp.name}/slate should render rules, metric help and game cards`);
        }
        if (tab === 'lines') {
          assert.ok(m.tableLocalScroll, `${vp.name}/lines missing table wrap`);
          assert.equal(m.tableLocalScroll.overflowX, 'auto');
          assert.equal(m.tableLocalScroll.role, 'region');
          assert.equal(m.tableLocalScroll.tabindex, '0');
          assert.ok(m.tdSize >= 13.0, `${vp.name}/lines td font too small: ${m.tdSize}`);
        }
        results[vp.name][tab] = m;
      }
      // Mobile menu toggle visibility/state per viewport.
      const nav = await cdp.eval(`
        const toggle = document.getElementById('mobile-nav-toggle');
        const nav = document.querySelector('.sb-navigation');
        const before = { toggleDisplay: getComputedStyle(toggle).display, navDisplay: getComputedStyle(nav).display };
        if (innerWidth <= 900) {
          toggle.click(); await new Promise(r=>setTimeout(r,80));
          const open = { expanded: toggle.getAttribute('aria-expanded'), navDisplay: getComputedStyle(nav).display };
          toggle.click(); await new Promise(r=>setTimeout(r,80));
          return { before, open, closed: toggle.getAttribute('aria-expanded') };
        }
        return { before, open: null, closed: null };
      `);
      if (vp.width <= 900) {
        assert.notEqual(nav.before.toggleDisplay, 'none');
        assert.equal(nav.before.navDisplay, 'none');
        assert.equal(nav.open.expanded, 'true');
        assert.equal(nav.open.navDisplay, 'block');
        assert.equal(nav.closed, 'false');
      } else {
        assert.equal(nav.before.toggleDisplay, 'none');
      }
      results[vp.name].nav = nav;
    }
    console.log('layout E2E assertions passed:', JSON.stringify(Object.fromEntries(
      Object.entries(results).map(([k, v]) => [k, {
        observability: { overflow: v.observability.overflow, h1: v.observability.h1Size },
        picks: { overflow: v.picks.overflow, cards: v.picks.cards },
        slate: { overflow: v.slate.overflow, cards: v.slate.cards },
        validation: { overflow: v.validation.overflow, cards: v.validation.cards },
        lines: { overflow: v.lines.overflow, localScroll: v.lines.tableLocalScroll },
        nav: v.nav.before.toggleDisplay,
      }])
    )));
  } finally {
    if (cdp) cdp.close();
    try { proc.kill(); } catch (_) {}
    await new Promise((resolve) => server.close(resolve));
    try { fs.rmSync(profileDir, { recursive: true, force: true }); } catch (_) {}
  }
}

main().catch((err) => {
  console.error(err && err.stack || err);
  process.exit(1);
});
