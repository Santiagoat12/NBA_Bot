/* Fase 19: pure UI presentation assertions for the per-market selection lab. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const Logic = require('../api/static/market_selection_logic.js');

const EMOJI = /[\u{1F300}-\u{1FAFF}\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200D]/u;

const sampleMarket = (status, extra = {}) => ({
  market: 'player_points',
  label: 'Puntos',
  served_model: {
    label: 'Normal truncada en 0 (moment-matched, corrección de continuidad en líneas enteras)',
    primary_family: 'truncated_normal',
    short: 'Normal truncada + mezcla con mercado',
    base_market_stat_weight: 0.36,
    active_weights_wired: false,
  },
  decision: {
    status,
    status_label: Logic.statusMeta(status).label,
    candidate_id: status === 'candidato_confirmado_evaluacion_reservada_elegible_promocion' ? 'poisson' : null,
    summary: 'Resumen de prueba de la decisión.',
    missing: status === 'evidencia_insuficiente' ? ['Faltan resultados R8 verificados.'] : [],
    what_next: ['Mantener el modelo vigente y seguir acumulando resultados.'],
  },
  aliases: { normal: 'identico_al_vigente:truncated_normal' },
  candidates_challengers: ['poisson', 'normal', 'gamma_poisson', 'platt'],
  candidates_evaluated: status === 'evidencia_insuficiente' ? [] : ['poisson', 'gamma_poisson', 'platt'],
  eligibility: {
    rows_seen_for_market: 1515, base_eligible_rows: 19, resolved_rows: 0, pending_rows: 19,
    push_void_rows: 0, excluded_result_rows: 0,
  },
  splits: {
    train: { rows: 0, resolved_rows: 0, resolved_match_clusters: 0, days: [] },
    val: { rows: 0, resolved_rows: 0, resolved_match_clusters: 0, days: [] },
    holdout: { rows: 19, resolved_rows: 0, resolved_match_clusters: 0, days: ['2026-12-18'] },
  },
  time_cuts: { all_days: ['2026-12-18'] },
  holdout_state: { consulted: false, reused_archived_result: false },
  has_metrics: status !== 'evidencia_insuficiente',
  validation_candidates: status === 'evidencia_insuficiente' ? {} : {
    poisson: {
      label: 'Poisson + mezcla de mercado', paired_n: 8, coverage_pct: 100,
      metrics: { brier_score: 0.16, log_loss: 0.50, ece: 0.03 },
      paired_differences: { brier_difference: { mean: -0.04, ci: { '0.950000': [-0.06, -0.01] } }, log_loss_difference: { mean: -0.02 } },
      selection_eligibility: { eligible_for_holdout: true, reasons: [] },
    },
  },
  metrics: {},
  market_component: {
    component_metrics_validation: {
      served: { n: 8, brier_score: 0.20, log_loss: 0.60, ece: 0.02, mean_probability: 0.55, observed_rate: 0.5 },
      current_stat: { n: 8, brier_score: 0.24, log_loss: 0.65, ece: 0.05, mean_probability: 0.50, observed_rate: 0.5 },
      m0: { n: 8, brier_score: 0.25, log_loss: 0.69, ece: 0.01, mean_probability: 0.51, observed_rate: 0.5 },
    },
  },
  projection_metrics: { train: { n: 24, mae: 3.2, rmse: 4.1, bias: 0.1, interval_coverage: { coverage_pct: 91.5 } } },
  calibration: { platt_train_fit: { available: true, a: 0, b: 1 } },
  promotion_proposal: { status: 'none', eligible: false },
  line_source: 'real_market_lines_recorded_at_issue',
  synthetic_lines_used_in_decision: false,
  ...extra,
});

const servedModels = {
  markets: Object.fromEntries(['player_points', 'player_rebounds', 'player_assists', 'player_threes', 'player_pra', 'player_pr', 'player_pa', 'player_ra'].map(code => [code, {
    label: { player_points: 'Puntos', player_rebounds: 'Rebotes', player_assists: 'Asistencias', player_threes: 'Triples', player_pra: 'PRA', player_pr: 'Puntos + Rebotes', player_pa: 'Puntos + Asistencias', player_ra: 'Rebotes + Asistencias' }[code],
    distribution_label: 'Distribución de prueba',
    primary_family: code === 'player_points' ? 'truncated_normal' : code === 'player_rebounds' || code === 'player_assists' ? 'gamma_poisson' : code === 'player_threes' ? 'beta_binomial_3pt' : 'empirical_hybrid',
    base_market_stat_weight: 0.35,
    active_weights_status: 'desconectado: active_model_registry(db) devuelve None',
    effective_weight_note: 'nota de peso efectivo',
  }])),
};

const resolvedApi = {
  job: { running: false, stage: 'done', message: 'Evaluación terminada.', error: null },
  policy_version: 'market_selection_policy_v1',
  artifact_available: true,
  artifact_matches_current_model: true,
  policy: {
    policy_version: 'market_selection_policy_v1',
    primary_metric: 'Brier pareado (candidato - vigente) condicional a no-push.',
    safety_metrics: ['Log Loss sin degradación', 'ECE sin degradación'],
    dependence: 'Bootstrap agrupado por partido.',
    multiplicity_control: 'Un challenger por mercado y Bonferroni entre 8 mercados en holdout.',
    sufficiency: 'Sin mínimo fijo como garantía; se exige incertidumbre calculable.',
    degradation_policy: 'Ante contradicción se conserva el vigente.',
    probability_space: 'conditional_on_no_push',
    push_policy: 'VOID excluido de Brier/LogLoss.',
    promotion: { requires: ['Ciclo de vida resuelto', 'Revisión explícita'] },
    line_sources: { synthetic_lines_note: 'Las líneas sintéticas .5 no entran en la decisión.' },
  },
  served_models: servedModels,
  summary: {
    run_id: 'ms-test000000000000',
    generated_at_utc: '2026-12-18T19:30:00+00:00',
    policy_version: 'market_selection_policy_v1',
    served_model_fingerprint: 'abc123',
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
    coverage_by_market: Object.fromEntries(
      ['player_points', 'player_rebounds', 'player_assists', 'player_threes', 'player_pra', 'player_pr', 'player_pa', 'player_ra'].map((code, idx) => [code, {
        market: code, label: { player_points: 'Puntos', player_rebounds: 'Rebotes', player_assists: 'Asistencias', player_threes: 'Triples', player_pra: 'PRA', player_pr: 'Puntos + Rebotes', player_pa: 'Puntos + Asistencias', player_ra: 'Rebotes + Asistencias' }[code],
        raw_rows_matching_served_fingerprint: idx === 0 ? 584 : 100,
        invalidated_rows: 0, duplicate_canonical_excluded_rows: idx === 0 ? 2 : 0,
        canonical_opportunities: idx === 0 ? 19 : 10,
        m0_two_way_valid_opportunities: idx === 0 ? 19 : 8,
        confirmed_r8_results: 0, pending_results: idx === 0 ? 19 : 8,
        excluded_opportunities_total: idx === 0 ? 0 : 2,
        base_eligible_matches: idx === 0 ? 12 : 5,
        base_eligible_match_days: 1,
      }])),
    dataset_identity: { decision_candidate_rows: 1515, dataset_digest: 'dig' },
    synthetic_lines_used_in_decision: false,
    markets: [
      sampleMarket('evidencia_insuficiente'),
      sampleMarket('conservar_modelo_vigente'),
      sampleMarket('candidato_superior_validacion_pendiente_confirmacion'),
      sampleMarket('candidato_confirmado_evaluacion_reservada_elegible_promocion'),
      sampleMarket('comparacion_invalida_calidad_linaje'),
    ],
  },
};

// 1. No artifact -> useful empty state built from served catalog, not a broken error.
const emptyVm = Logic.buildViewModel({ job: {}, served_models: servedModels, summary: null, artifact_available: false });
assert.equal(emptyVm.markets.length, 8);
assert.equal(emptyVm.markets[0].status, 'sin_evaluacion_ejecutada');
assert.equal(emptyVm.markets[0].tone, 'neutral');
assert.match(emptyVm.markets[0].decisionText, /Sin evaluación ejecutada todavía/);
assert.match(Logic.renderLabHtml(emptyVm), /Ejecuta la evaluación/);

// 2. Artifact summary -> status tones, explicit copy per market and no duplicated alias.
const vm = Logic.buildViewModel(resolvedApi);
assert.equal(vm.hasArtifact, true);
assert.equal(vm.matchesCurrent, true);
assert.match(vm.metaLine, /18 dic 2026, 19:30 UTC/);
assert.match(vm.metaLine, /staging\.copy\.sqlite \(copia consistente, solo lectura\)/);
assert.equal(vm.coverageRows.length, 8);
assert.equal(vm.coverageRows[0].canonical_opportunities, 19);
assert.match(vm.sourceCopy.sha256, /^a{64}$/);
assert.equal(vm.priorHoldoutConsultations.previous_consulted_windows, 0);
assert.equal(vm.markets[0].tone, 'neutral');
assert.equal(vm.markets[1].tone, 'cyan');
assert.equal(vm.markets[2].tone, 'amber');
assert.equal(vm.markets[3].tone, 'positive');
assert.equal(vm.markets[4].tone, 'red');
assert.match(vm.markets[0].evidenceText, /Sin evidencia de mejora demostrable todavía/);
assert.match(vm.markets[0].alternativesText, /Poisson, Gamma-Poisson, Calibración Platt/);
assert.doesNotMatch(vm.markets[0].alternativesText, /Normal truncada/);
assert.match(vm.markets[0].aliasText, /Normal truncada no se evalúa como candidato separado/);
assert.match(vm.markets[3].evidenceText, /Evidencia confirmada favorable/);
assert.match(vm.markets[3].plainDecision, /promoción separada/);
assert.match(vm.methodologyDetails.primary, /Brier pareado/);
assert.match(vm.lineSourceText, /líneas sintéticas \.5 quedan fuera de la decisión/);

// 3. Rendered cards: required first-level sections, accessible details, no forbidden certainty language/emoji.
const html = Logic.renderLabHtml(vm);
assert.match(html, /Cobertura por mercado antes de interpretar métricas/);
assert.ok(html.indexOf('Cobertura por mercado antes de interpretar métricas') < html.indexOf('Modelo que usa hoy'));
assert.match(html, /Oport\. canónicas/);
assert.match(html, /M0 dos lados/);
assert.match(html, /R8 confirmados/);
assert.match(html, /Excluidas/);
assert.match(html, /Filas crudas del fingerprint vigente/);
assert.match(html, /Modelo que usa hoy/);
assert.match(html, /Alternativas evaluadas/);
assert.match(html, /Evidencia de mejora/);
assert.match(html, /Decisión del sistema/);
assert.match(html, /Qué falta para el siguiente paso/);
assert.match(html, /<details class="tech-details market-choice-details">/);
assert.match(html, /decision-neutral/);
assert.match(html, /decision-cyan/);
assert.match(html, /decision-amber/);
assert.match(html, /decision-positive/);
assert.match(html, /decision-red/);
assert.match(html, /<table>/);
assert.match(html, /Δ Brier/);
assert.match(html, /Interpretación|Lectura/);
assert.match(html, /líneas y cuotas reales registradas al emitir/);
assert.doesNotMatch(html, /mejor modelo/i);
assert.doesNotMatch(html, EMOJI);
assert.doesNotMatch(html, /<script/i);

// 4. Stale evaluation from another model version is flagged, not silently presented as current.
const staleVm = Logic.buildViewModel({ ...resolvedApi, artifact_matches_current_model: false });
assert.equal(staleVm.matchesCurrent, false);

// 5. Source files stay local-asset/theme friendly and research.js exposes the new flow.
const research = fs.readFileSync(path.join(__dirname, '..', 'api', 'static', 'research.js'), 'utf8');
assert.match(research, /loadMarketSelection\(\)/);
assert.match(research, /runMarketSelection\(\)/);
assert.match(research, /\/api\/analytics\/market-selection/);
assert.doesNotMatch(research, /\/api\/analytics\/model-lab\/train/);
const index = fs.readFileSync(path.join(__dirname, '..', 'api', 'static', 'index.html'), 'utf8');
assert.ok(index.indexOf('/static/market_selection_logic.js') < index.indexOf('/static/research.js'));
assert.match(index, /market_selection_logic\.js\?v=4\.3\.0/);

console.log('market selection UI logic assertions passed');
