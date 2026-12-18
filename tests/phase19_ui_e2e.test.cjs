/*
 * Fase 19 real-browser regression for the per-market selection lab:
 * - read-only summary per market with decision tones, served model, alternatives,
 *   evidence, date/data and what's next; metrics collapsed inside details.
 * - one GET artifact state (insufficient real-like) then POST/run -> confirmed
 *   mock state exercising validation metrics, components and methodology.
 * - no stale legacy model-lab call, accessible details, mobile 390 no overflow.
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
const BROWSER_PATH = [
  process.env.EDGE_PATH,
  'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
  'C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe',
  'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',
].filter(Boolean).find((p) => fs.existsSync(p));
if (!BROWSER_PATH) { console.error('No Edge/Chrome executable found for phase19_ui_e2e.test.cjs'); process.exit(1); }
const MIME = { '.html': 'text/html; charset=utf-8', '.css': 'text/css; charset=utf-8', '.js': 'application/javascript; charset=utf-8', '.woff2': 'font/woff2', '.txt': 'text/plain; charset=utf-8', '.svg': 'image/svg+xml', '.json': 'application/json; charset=utf-8' };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const EMOJI = /[\u{1F300}-\u{1FAFF}\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200D]/u;

function freePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer(); srv.unref(); srv.on('error', reject);
    srv.listen(0, '127.0.0.1', () => { const { port } = srv.address(); srv.close(() => resolve(port)); });
  });
}
function jsonResponse(res, status, body) {
  res.writeHead(status, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' });
  res.end(JSON.stringify(body));
}
function marketCatalog() {
  const defs = [
    ['player_points', 'Puntos', 'Truncated normal en 0 + mezcla con mercado', 'truncated_normal', 0.36],
    ['player_rebounds', 'Rebotes', 'Gamma-Poisson + mezcla con mercado', 'gamma_poisson', 0.35],
    ['player_assists', 'Asistencias', 'Gamma-Poisson + mezcla con mercado', 'gamma_poisson', 0.33],
    ['player_threes', 'Triples', 'Beta-Binomial 3PA + mezcla con mercado', 'beta_binomial_3pt', 0.30],
    ['player_pra', 'PRA', 'CDF empírica + Normal truncada + mezcla con mercado', 'empirical_hybrid', 0.35],
    ['player_pr', 'Puntos + Rebotes', 'CDF empírica + Normal truncada + mezcla con mercado', 'empirical_hybrid', 0.34],
    ['player_pa', 'Puntos + Asistencias', 'CDF empírica + Normal truncada + mezcla con mercado', 'empirical_hybrid', 0.33],
    ['player_ra', 'Rebotes + Asistencias', 'CDF empírica + Normal truncada + mezcla con mercado', 'empirical_hybrid', 0.32],
  ];
  return {
    model_version: '4.3.0', model_fingerprint: 'fp-e2e-19', model_policy: 'trial-2026-12-v1',
    active_model_registry: 'desconectado (devuelve None); active_weights no se aplican en producción',
    markets: Object.fromEntries(defs.map(([code, label, short, family, weight]) => [code, {
      market: code, label, primary_family: family, distribution_label: short,
      base_market_stat_weight: weight, active_weights_status: 'desconectado: active_model_registry(db) devuelve None',
      effective_weight_note: 'El peso efectivo queda limitado por min(0.25, MAX_STAT_WEIGHT, w); documentado y sin cambios en Fase 19.',
    }])),
  };
}
function buildSummary(mode) {
  const catalog = marketCatalog();
  const codes = Object.keys(catalog.markets);
  const markets = codes.map((code, idx) => {
    const label = catalog.markets[code].label;
    const confirmed = mode === 'done' && idx === 0;
    const status = confirmed ? 'candidato_confirmado_evaluacion_reservada_elegible_promocion' : 'evidencia_insuficiente';
    const aliases = {};
    if (code === 'player_points') aliases.normal = 'identico_al_vigente:truncated_normal';
    if (code === 'player_rebounds' || code === 'player_assists') aliases.gamma_poisson = 'identico_al_vigente:gamma_poisson';
    const candidates = ['poisson', 'negative_binomial', 'normal', 'gamma_poisson', 'platt'];
    const base = {
      market: code, label,
      served_model: {
        label: catalog.markets[code].distribution_label,
        primary_family: catalog.markets[code].primary_family,
        short: catalog.markets[code].short,
        base_market_stat_weight: catalog.markets[code].base_market_stat_weight,
        active_weights_wired: false,
        observed_families: { [catalog.markets[code].primary_family]: 10 },
      },
      decision: confirmed ? {
        status, status_label: 'Candidato confirmado en evaluación reservada; elegible para promoción',
        candidate_id: 'poisson', candidate_label: 'Poisson + mezcla de mercado',
        incumbent_retained: false, promotion_eligible: true,
        reason_codes: ['holdout_confirma_brier_ajustado_y_seguridad'],
        missing: [], what_next: ['Propuesta local registrada; la promoción es un paso separado y explícito.'],
        summary: 'Poisson + mezcla de mercado confirmó mejor Brier en el holdout reservado sin degradar Log Loss ni ECE.',
      } : {
        status, status_label: 'Evidencia insuficiente',
        candidate_id: null, candidate_label: null, incumbent_retained: true, promotion_eligible: false,
        reason_codes: ['no_hay_tres_bloques_cronologicos_de_jornadas'],
        missing: ['Faltan resultados R8 verificados y tres bloques cronológicos para este mercado.'],
        what_next: ['Acumular resultados finales R8 de nuevas jornadas antes de decidir.'],
        summary: 'No hay población elegible suficiente todavía; se conserva el modelo vigente.',
      },
      aliases, candidates_configured: [...candidates, 'm0'],
      candidates_challengers: candidates,
      candidates_evaluated: confirmed ? ['poisson', 'gamma_poisson', 'platt'] : [],
      eligibility: {
        rows_seen_for_market: 1515, base_eligible_rows: confirmed ? 12 : 19, resolved_rows: confirmed ? 12 : 0,
        pending_rows: confirmed ? 0 : 19, push_void_rows: 0, excluded_result_rows: 0,
        funnel: { rows_matching_fingerprint: 1515, m0_unavailable: 1400, timing_valid: 115 },
        incumbent_distribution_families: { [catalog.markets[code].primary_family]: 10 },
      },
      splits: {
        train: { rows: 6, resolved_rows: confirmed ? 6 : 0, resolved_match_clusters: 2, days: ['2026-12-15', '2026-12-16'] },
        val: { rows: 3, resolved_rows: confirmed ? 3 : 0, resolved_match_clusters: 1, days: ['2026-12-17'] },
        holdout: { rows: confirmed ? 3 : 19, resolved_rows: confirmed ? 3 : 0, resolved_match_clusters: confirmed ? 2 : 0, days: ['2026-12-18'] },
      },
      time_cuts: { all_days: ['2026-12-15', '2026-12-16', '2026-12-17', '2026-12-18'] },
      holdout_state: { consulted: confirmed, reused_archived_result: false, window_key: confirmed ? 'wk' : null, status: confirmed ? 'consulted_once' : 'not_consulted' },
      has_metrics: confirmed,
      metrics_available: confirmed,
      validation_candidates: confirmed ? {
        poisson: {
          candidate: 'poisson', label: 'Poisson + mezcla de mercado', paired_n: 3, coverage_pct: 100.0,
          metrics: { n: 3, brier_score: 0.1412, log_loss: 0.4321, ece: 0.052, mean_probability: 0.61, observed_rate: 0.6667 },
          paired_differences: {
            brier_difference: { mean: -0.041, ci: { '0.950000': [-0.052, -0.031] } },
            log_loss_difference: { mean: -0.081, ci: { '0.950000': [-0.10, -0.05] } },
          },
          selection_eligibility: { eligible_for_holdout: true, primary_brier_ci_upper_below_zero: true, safety_log_loss_ok: true, safety_ece_ok: true, reasons: [] },
        },
      } : {},
      metrics: confirmed ? {
        validation: {
          served: { n: 3, metrics: { n: 3, brier_score: 0.19, log_loss: 0.55, ece: 0.04, mean_probability: 0.57, observed_rate: 0.6667, probability_space: 'conditional_on_no_push' } },
          m0: { n: 3, metrics: { n: 3, brier_score: 0.25, log_loss: 0.69, ece: 0.01, mean_probability: 0.50, observed_rate: 0.6667 } },
          current_stat: { n: 3, metrics: { n: 3, brier_score: 0.23, log_loss: 0.64, ece: 0.03, mean_probability: 0.52, observed_rate: 0.6667 } },
        },
      } : {},
      coverage_by_candidate: { base_rows: { served: confirmed ? 12 : 19, poisson: confirmed ? 12 : 19 } },
      projection_metrics: {
        train: { n: 6, mae: 3.1, rmse: 4.0, bias: 0.2, interval_coverage: { coverage_pct: 91.7 } },
        val: { n: 3, mae: 2.9, rmse: 3.8, bias: 0.1, interval_coverage: { coverage_pct: 100.0 } },
        holdout: { n: 3, mae: 3.4, rmse: 4.2, bias: -0.1, interval_coverage: { coverage_pct: 88.9 } },
      },
      market_component: confirmed ? {
        component_metrics_validation: {
          served: { n: 3, brier_score: 0.19, log_loss: 0.55, ece: 0.04, mean_probability: 0.57, observed_rate: 0.6667 },
          current_stat: { n: 3, brier_score: 0.23, log_loss: 0.64, ece: 0.03, mean_probability: 0.52, observed_rate: 0.6667 },
          m0: { n: 3, brier_score: 0.25, log_loss: 0.69, ece: 0.01, mean_probability: 0.50, observed_rate: 0.6667 },
        },
      } : {},
      profitability_descriptive: { computed: false, flat_unit_roi_pct: null },
      calibration: { platt_train_fit: { available: true, a: 0.0, b: 1.1 }, holdout_fit: null },
      promotion_proposal: confirmed
        ? { status: 'ready_for_separate_promotion', eligible: true, proposal_id: 'mp-e2e-19', candidate_id: 'poisson' }
        : { status: 'none', eligible: false },
      synthetic_lines_used_in_decision: false,
      line_source: 'real_market_lines_recorded_at_issue',
    };
    return base;
  });
  return {
    run_id: 'ms-e2e19test000001',
    generated_at_utc: '2026-12-18T19:30:00+00:00',
    policy_version: 'market_selection_policy_v1',
    served_model_fingerprint: 'fp-e2e-19',
    evaluation_code_sha256: 'eval-sha-e2e',
    policy_definition_sha256: 'pol-sha-e2e',
    source_database: {
      db_filename: 'staging.copy.sqlite', read_only: true, is_consistent_copy: true,
      copy_created_at_utc: '2026-12-18T19:45:00+00:00', copy_sha256: 'a'.repeat(64),
    },
    source_copy: {
      kind: 'sqlite3_backup_api_consistent_copy', copy_filename: 'staging.copy.sqlite',
      created_at_utc: '2026-12-18T19:45:00+00:00', sha256: 'a'.repeat(64),
      size_bytes: 4096, integrity_check: 'ok', is_consistent_copy: true,
    },
    prior_holdout_consultations: { previous_consulted_windows: 0, note: 'Ledger local de holdout.' },
    coverage_definitions: {
      canonical_opportunity: 'primera emisión no invalidada por outcome_key',
      units: 'oportunidades canónicas; invalidadas y duplicadas aparte',
      m0_two_way_valid_opportunities: 'subconjunto con M0 de dos lados',
      confirmed_r8_results: 'subconjunto con resultado final R8 confirmado',
      base_eligible_opportunities: 'oportunidades que pasan emisión, M0, linaje y verificación',
    },
    coverage_by_market: Object.fromEntries(codes.map((code, idx) => [code, {
      market: code, label: catalog.markets[code].label,
      raw_rows_matching_served_fingerprint: idx === 0 ? 584 : 100,
      invalidated_rows: 0, duplicate_canonical_excluded_rows: 0,
      canonical_opportunities: (mode === 'done' && idx === 0) ? 12 : 19,
      m0_two_way_valid_opportunities: (mode === 'done' && idx === 0) ? 12 : 19,
      confirmed_r8_results: (mode === 'done' && idx === 0) ? 12 : 0,
      pending_results: (mode === 'done' && idx === 0) ? 0 : 19,
      excluded_opportunities_total: 0,
      base_eligible_matches: (mode === 'done' && idx === 0) ? 4 : 12,
      base_eligible_match_days: 1,
    }])),
    dataset_identity: { decision_candidate_rows: 1515, dataset_digest: 'digest-e2e' },
    decision_counts: mode === 'done' ? { candidato_confirmado_evaluacion_reservada_elegible_promocion: 1, evidencia_insuficiente: 7 } : { evidencia_insuficiente: 8 },
    markets,
    synthetic_lines_used_in_decision: false,
    m0_reference_requires_two_way_pair: true,
  };
}
function createMockServer() {
  const state = { mode: 'initial', calls: [], labCalls: 8, token: null };
  const now = new Date().toISOString();
  const trial = {
    state: 'closed', status: 'closed', closed: true, legacy_closed: true, legacy_unidentified: true,
    experimental_state: 'not_activated', experiment_id: null, paused: true, compatible: false,
    fingerprint: 'a8f6cdaf9b970239619c26dfa9ff7cfddde85d63ab3e42a1fba2b4c4ffc52d86', day: 0, days: 14,
    policy: 'trial-2026-12-v1', state_reasons: ['legacy_unidentified_closed'],
    preflight: { state: 'not_run', label: 'Preflight pendiente de verificación', verdict: null, fresh: false },
    baseline: { available: true, status: 'blocked', snapshot_id: 1874, kind: 'rebaseline_seed', fingerprint: '4ea88df1f522d7153f8c203cb784747cd3233a91ce1973537ece4fbb07c6a466', current_fingerprint: 'a3d944867c46289a80323582392b5eaa5d7001cd73b1c8fd20f60baa89ff433c', compatible: false, mismatch_reasons: ['baseline_fingerprint_mismatch'], note: 'Solo lectura.' },
    legacy_trial: { is_legacy: true, valid: true, state: 'closed_archived', label: 'Trial histórico cerrado y archivado; sin identidad prospectiva', identity_status: 'legacy_unidentified', archive_snapshot_id: 1845 },
  };
  const server = http.createServer((req, res) => {
    const url = new URL(req.url, 'http://127.0.0.1');
    const pathname = decodeURIComponent(url.pathname);
    if (pathname === '/api/analytics/market-selection' && req.method === 'GET') {
      state.calls.push('GET selection');
      const summary = buildSummary(state.mode);
      return jsonResponse(res, 200, {
        job: state.mode === 'done'
          ? { running: false, stage: 'done', message: 'Evaluación terminada; revisa la decisión por mercado y sus detalles.', error: null, run_id: summary.run_id }
          : { running: false, stage: 'idle', message: 'Sin evaluación automática reciente.', error: null },
        policy_version: 'market_selection_policy_v1',
        policy: {
          policy_version: 'market_selection_policy_v1',
          primary_metric: 'Brier pareado condicional a no-push; IC bootstrap agrupado por partido.',
          safety_metrics: ['Log Loss sin degradación', 'ECE sin degradación'],
          dependence: 'Bootstrap agrupado por match_key.',
          multiplicity_control: 'Un challenger por mercado; Bonferroni entre 8 mercados en holdout.',
          sufficiency: 'Sin mínimo fijo como garantía; se exige incertidumbre calculable.',
          degradation_policy: 'Si no confirma o degrada, se conserva el vigente.',
          probability_space: 'conditional_on_no_push', push_policy: 'VOID fuera de Brier/LogLoss.',
          promotion: { requires: ['Ciclo de vida resuelto', 'Revisión explícita del operador'] },
          line_sources: { synthetic_lines_note: 'Las líneas sintéticas .5 no entran en la decisión.' },
        },
        served_models: marketCatalog(),
        summary,
        artifact_available: true,
        artifact_run_id: summary.run_id,
        artifact_matches_current_model: true,
        current_model_fingerprint: 'fp-e2e-19',
      });
    }
    if (pathname === '/api/analytics/market-selection/run' && req.method === 'POST') {
      state.calls.push('POST selection');
      const token = req.headers['x-api-token'] || req.headers.authorization || '';
      if (!String(token).replace(/^Bearer\s+/i, '')) return jsonResponse(res, 401, { detail: 'API token requerido' });
      state.mode = 'done';
      return jsonResponse(res, 202, { accepted: true, job: { running: false, stage: 'done' } });
    }
    if (pathname.startsWith('/api/')) {
      if (pathname === '/health') return jsonResponse(res, 200, { status: 'ok', version: '4.3.0', data_version: 'v-e2e-19', refresh: { running: false, progress: 0, stage: 'idle' } });
      if (pathname === '/api/trial') return jsonResponse(res, 200, trial);
      if (pathname === '/api/nba/picks') return jsonResponse(res, 200, { summary: { events_count: 0, trial }, tier_a: [], tier_b: [], tier_c: [], parlays: [], paper_parlays: [], updated_at: now, stale: false });
      if (pathname === '/api/nba/slate') return jsonResponse(res, 200, { games: [], updated_at: now });
      if (pathname === '/api/nba/insights') return jsonResponse(res, 200, { insights: [], updated_at: now });
      if (pathname === '/api/nba/props') return jsonResponse(res, 200, { props: [], events: {}, updated_at: now });
      if (pathname === '/api/nba/books') return jsonResponse(res, 200, { books: [], odds_api: {}, updated_at: now });
      if (pathname === '/api/nba/quote-board') return jsonResponse(res, 200, { rows: [], total: 0, markets: [], reference_events: [] });
      if (pathname === '/api/bets') return jsonResponse(res, 200, { bets: [] });
      if (pathname === '/api/bankroll') return jsonResponse(res, 200, { current_cop: 30000, in_play_cop: 0, daily_exposure_cop: 0, limits: {} });
      if (pathname === '/api/analytics/validation') return jsonResponse(res, 200, { readiness: {}, targets: {}, calibration: {}, clv: {} });
      if (pathname === '/api/nba/game-projections') return jsonResponse(res, 200, {});
      if (pathname === '/api/nba/slate-audit') return jsonResponse(res, 200, { games: [], candidates: [], total: 0 });
      if (pathname === '/api/nba/opportunities') return jsonResponse(res, 200, { games: [] });
      if (pathname === '/api/nba/injuries') return jsonResponse(res, 200, { by_player: {}, by_team: {} });
      if (pathname === '/api/nba/b2b') return jsonResponse(res, 200, { teams: [] });
      if (pathname === '/api/nba/refresh/status') return jsonResponse(res, 200, { running: false, progress: 0, stage: 'idle' });
      if (pathname === '/api/analytics/model-lab') { state.labCalls += 1; return jsonResponse(res, 200, {}); }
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
  return { server, state };
}
async function waitForEndpoint(url, timeoutMs = 8000) {
  const start = Date.now();
  while (Date.now() - start < timeoutMs) {
    try { const r = await fetch(url); if (r.ok) return await r.json(); } catch (_) {}
    await sleep(100);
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
    return await new Promise((resolve, reject) => { this.pending.set(id, { resolve, reject }); this.ws.send(JSON.stringify({ id, method, params })); });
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
  const { server, state } = createMockServer();
  await new Promise((resolve) => server.listen(port, '127.0.0.1', resolve));
  const baseUrl = `http://127.0.0.1:${port}`;
  const debugPort = await freePort();
  const profileDir = fs.mkdtempSync(path.join(os.tmpdir(), 'nba-fase19-e2e-'));
  const proc = spawn(BROWSER_PATH, ['--headless=new', `--remote-debugging-port=${debugPort}`, `--user-data-dir=${profileDir}`, '--no-first-run', '--no-default-browser-check', '--disable-gpu', '--hide-scrollbars', '--window-size=1280,1000', 'about:blank'], { stdio: 'ignore' });
  let cdp;
  try {
    await waitForEndpoint(`http://127.0.0.1:${debugPort}/json/version`);
    const targets = await waitForEndpoint(`http://127.0.0.1:${debugPort}/json/list`);
    const page = targets.find((t) => t.type === 'page');
    assert.ok(page && page.webSocketDebuggerUrl, 'headless page target not found');
    cdp = new CDP(page.webSocketDebuggerUrl);
    await cdp.send('Page.enable'); await cdp.send('Runtime.enable');
    const setViewport = async (width, height) => {
      await cdp.send('Emulation.setDeviceMetricsOverride', { width, height, screenWidth: width, screenHeight: height, deviceScaleFactor: 1, mobile: false });
      await sleep(160);
    };
    await setViewport(1280, 1000);
    await cdp.send('Page.navigate', { url: baseUrl + '/' });
    const waitReady = async () => {
      const start = Date.now();
      while (Date.now() - start < 12000) {
        try {
          if (await cdp.eval(`return document.readyState==='complete' && typeof switchTab==='function' && typeof loadMarketSelection==='function' && typeof MarketSelectionLogic!=='undefined';`)) return;
        } catch (_) {}
        await sleep(120);
      }
      throw new Error('dashboard did not finish loading');
    };
    await waitReady();
    await cdp.eval(`switchTab('lab'); await new Promise(r=>setTimeout(r,500)); return true;`);
    const waitCards = async (count) => {
      const start = Date.now();
      while (Date.now() - start < 6000) {
        try { if (await cdp.eval(`return document.querySelectorAll('#model-lab-body .market-choice-card').length === ${count};`)) return; } catch (_) {}
        await sleep(120);
      }
      throw new Error('market cards did not render');
    };
    await waitCards(8);
    const initial = await cdp.eval(`
      const cards=[...document.querySelectorAll('#model-lab-body .market-choice-card')];
      const first=cards[0];
      const job=document.getElementById('model-job')?.textContent||'';
      const meta=document.getElementById('lab-run-meta')?.innerText||'';
      const labText=document.getElementById('tab-lab')?.innerText||'';
      return {
        cards:cards.length,
        firstStatus:first?.dataset.status,
        firstPill:first?.querySelector('.decision-pill')?.textContent||'',
        firstPillClass:first?.querySelector('.decision-pill')?.className||'',
        firstText:(first?.innerText||'').replace(/\\s+/g,' '),
        job, meta,
        openDetails:document.querySelectorAll('#model-lab-body details[open]').length,
        methodOpen:!!document.getElementById('lab-method-details')?.open,
        overflow:document.documentElement.scrollWidth>window.innerWidth+1,
        emoji:(labText.match(/[\\u{1F300}-\\u{1FAFF}\\u2600-\\u27BF\\u2B00-\\u2BFF}\\uFE0F\\u200D]/gu)||[]).length,
        forbidden:/mejor modelo/i.test(labText),
        legacyLabCalls:${state.labCalls},
      };
    `);
    assert.equal(initial.cards, 8);
    assert.equal(initial.firstStatus, 'evidencia_insuficiente');
    assert.match(initial.firstPill, /Evidencia insuficiente/);
    assert.match(initial.firstPillClass, /decision-neutral/);
    assert.match(initial.job, /Evaluación local disponible/);
    assert.match(initial.meta, /18 dic 2026, 19:30 UTC/);
    assert.match(initial.meta, /staging\.copy\.sqlite \(copia consistente, solo lectura\)/);
    const coverage = await cdp.eval(`
      const block=document.querySelector('#model-lab-body .lab-coverage');
      const cards=[...document.querySelectorAll('#model-lab-body .market-choice-card')];
      return {
        exists:!!block,
        first:!!(block && cards[0] && (block.compareDocumentPosition(cards[0]) & Node.DOCUMENT_POSITION_FOLLOWING)),
        text:(block?.innerText||'').replace(/\\s+/g,' '),
        rows:block?.querySelectorAll('tbody tr').length||0,
        firstCanonical:block?.querySelector('tbody tr td:nth-child(2)')?.textContent||'',
        tableOverflow:block ? block.querySelector('.table-wrap').scrollWidth > block.querySelector('.table-wrap').clientWidth + 2 : false,
      };
    `);
    assert.equal(coverage.exists, true);
    assert.equal(coverage.first, true, 'coverage table must appear before market cards/metrics');
    assert.equal(coverage.rows, 8);
    assert.match(coverage.text, /Cobertura por mercado antes de interpretar métricas/);
    assert.match(coverage.text, /oportunidades canónicas/);
    assert.match(coverage.text, /M0 dos lados/);
    assert.match(coverage.text, /R8 confirmados/);
    assert.match(coverage.text, /Excluidas/);
    assert.match(coverage.text, /Filas crudas del fingerprint vigente/);
    assert.equal(coverage.firstCanonical, '19');
    assert.match(initial.firstText, /Modelo que usa hoy/);
    assert.match(initial.firstText, /Normal truncada/);
    assert.match(initial.firstText, /Alternativas evaluadas/);
    assert.match(initial.firstText, /Poisson, Binomial negativa, Gamma-Poisson, Calibración Platt y M0/);
    assert.doesNotMatch(initial.firstText, /Normal truncada no se evalúa como candidato separado.*Normal truncada no se evalúa/);
    assert.match(initial.firstText, /Normal truncada no se evalúa como candidato separado/);
    assert.match(initial.firstText, /Sin evidencia de mejora demostrable todavía/);
    assert.match(initial.firstText, /Qué falta para el siguiente paso/);
    assert.match(initial.firstText, /Faltan resultados R8 verificados/);
    assert.equal(initial.openDetails, 0);
    assert.equal(initial.methodOpen, false);
    assert.equal(initial.overflow, false);
    assert.equal(initial.emoji, 0);
    assert.equal(initial.forbidden, false);
    assert.equal(initial.legacyLabCalls, 8);
    // Open metric details; real-like insufficient state must not fabricate tables/metrics.
    const details = await cdp.eval(`
      const first=document.querySelector('#model-lab-body .market-choice-card');
      first.querySelector('details.market-choice-details').open=true;
      await new Promise(r=>setTimeout(r,120));
      return { text:(first.innerText||'').replace(/\\s+/g,' '), tables:first.querySelectorAll('table').length };
    `);
    assert.match(details.text, /Calidad de probabilidad \(validación\)/);
    assert.match(details.text, /Sin resultados R8 verificados suficientes para calcular métricas de candidatos/);
    assert.match(details.text, /Origen de líneas/);
    assert.match(details.text, /líneas sintéticas \.5 no entran en la decisión/i);
    assert.ok(details.tables >= 1, 'projection table present even when insufficient (shows zeros/—)');
    // Run evaluation from the UI with a local token stored in browser storage.
    state.calls.length = 0;
    await cdp.eval(`localStorage.setItem('nba_api_token','e2e-token'); document.getElementById('model-train').click(); return true;`);
    const start = Date.now();
    while (Date.now() - start < 6000) {
      if (await cdp.eval(`const c=document.querySelector('#model-lab-body .market-choice-card'); return c && c.dataset.status==='candidato_confirmado_evaluacion_reservada_elegible_promocion';`)) break;
      await sleep(120);
    }
    assert.ok(state.calls.includes('POST selection'), 'run button must POST /api/analytics/market-selection/run');
    const after = await cdp.eval(`
      const first=document.querySelector('#model-lab-body .market-choice-card');
      const job=document.getElementById('model-job')?.textContent||'';
      const method=document.getElementById('lab-methodology')?.textContent||'';
      const btn=document.getElementById('model-train');
      const d=first.querySelector('details.market-choice-details');
      d.open=true; await new Promise(r=>setTimeout(r,100));
      const text=(first.innerText||'').replace(/\\s+/g,' ');
      return {
        status:first.dataset.status,
        pill:first.querySelector('.decision-pill')?.textContent||'',
        pillClass:first.querySelector('.decision-pill')?.className||'',
        text, job, method,
        methodOpen:!!document.getElementById('lab-method-details')?.open,
        buttonDisabled:btn.disabled, buttonText:btn.textContent,
        hasValidationTable:text.includes('Δ Brier') && text.includes('Poisson + mezcla de mercado') && text.includes('Supera validación; pasa a holdout'),
        hasComponents:text.includes('Componente estadístico del vigente') && text.includes('M0 · mercado sin margen'),
        hasProjection:text.includes('Calidad de la proyección deportiva') && text.includes('Cobertura 90% aprox.'),
        hasSplits:text.includes('Train') && text.includes('Validación') && text.includes('Holdout') && text.includes('2026-12-15'),
        hasPromotion:text.includes('Propuesta local: ready_for_separate_promotion') && text.includes('No cambia pesos ni modelo servido'),
      };
    `);
    assert.equal(after.status, 'candidato_confirmado_evaluacion_reservada_elegible_promocion');
    assert.match(after.pill, /Candidato confirmado/);
    assert.match(after.pillClass, /decision-positive/);
    assert.match(after.text, /Evidencia confirmada favorable/);
    assert.match(after.text, /promoción es un paso separado/);
    assert.match(after.job, /Evaluación terminada/);
    assert.equal(after.methodOpen, false);
    assert.ok(after.method.includes('Cómo decide el sistema'), 'methodology details must be populated');
    assert.match(after.method, /Copia evaluada:/);
    assert.match(after.method, /sqlite3_backup_api_consistent_copy/);
    assert.match(after.method, /Consultas previas de holdout registradas: 0/);
    assert.match(after.method, /Métrica primaria/);
    assert.match(after.method, /Promoción separada/);
    assert.match(after.method, /Modelo servido por mercado/);
    assert.match(after.method, /desconectado/);
    assert.match(after.method, /Reproducir la evaluación/);
    assert.equal(after.buttonDisabled, false);
    assert.equal(after.buttonText, 'Ejecutar evaluación');
    assert.equal(after.hasValidationTable, true);
    assert.equal(after.hasComponents, true);
    assert.equal(after.hasProjection, true);
    assert.equal(after.hasSplits, true);
    assert.equal(after.hasPromotion, true);
    // Mobile 390: no horizontal overflow, cards stack, details remain readable.
    await setViewport(390, 844);
    const mobile = await cdp.eval(`
      const cards=[...document.querySelectorAll('#model-lab-body .market-choice-card')];
      const first=cards[0];
      const grid=first.querySelector('.market-choice-grid');
      return {
        scrollWidth:document.documentElement.scrollWidth, innerWidth:window.innerWidth,
        overflowCards:cards.filter(c=>c.scrollWidth>c.clientWidth+2).length,
        gridCols:getComputedStyle(grid).gridTemplateColumns.split(' ').length,
        emoji:(document.getElementById('tab-lab').innerText.match(/[\\u{1F300}-\\u{1FAFF}\\u2600-\\u27BF\\u2B00-\\u2BFF}\\uFE0F\\u200D]/gu)||[]).length,
      };
    `);
    assert.ok(mobile.scrollWidth <= mobile.innerWidth + 1, `mobile overflow: ${JSON.stringify(mobile)}`);
    assert.equal(mobile.overflowCards, 0);
    assert.equal(mobile.gridCols, 1);
    assert.equal(mobile.emoji, 0);
    await setViewport(1280, 1000);
    console.log('phase19 UI E2E assertions passed:', JSON.stringify({ cards: initial.cards, initialStatus: initial.firstStatus, runCalls: state.calls, afterStatus: after.status, mobileNoOverflow: mobile.overflowCards === 0 }));
  } finally {
    if (cdp) cdp.close();
    try { proc.kill(); } catch (_) {}
    await new Promise((resolve) => server.close(resolve));
    try { fs.rmSync(profileDir, { recursive: true, force: true }); } catch (_) {}
  }
}
main().catch((err) => { console.error(err && err.stack || err); process.exit(1); });
