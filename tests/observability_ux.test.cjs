const assert = require('node:assert/strict');
const Logic = require('../api/static/observability_logic.js');

const now = '2026-12-15T12:00:00+00:00';
const healthyQuality = {
  ok: true,
  overall_status: 'ok',
  observed_at: now,
  badges: [],
  sources: {
    colombia_raw: { status: 'ok', availability_status: 'available', fresh: true, details: {}, badges: [] },
    injuries: { status: 'ok', availability_status: 'available', fresh: true, details: {}, badges: [] },
    availability: { status: 'ok', availability_status: 'available', fresh: true, details: { team_cells_total: 2, submitted_cells: 2 }, badges: [] },
    schedule: { status: 'ok', availability_status: 'available', fresh: true, details: { conflicts: 0, confirmed: 1 }, badges: [] },
    snapshots: { status: 'ok', availability_status: 'available', fresh: true, details: {}, badges: [] }
  }
};
const trialActive = {
  state: 'open', status: 'open', compatible: true, experiment_id: 'exp-1',
  started_at: '2026-12-01T12:00:00+00:00', ends_at: '2026-12-15T12:00:00+00:00',
  closed_at: null, fingerprint: 'fp-active', data_snapshot_id: 8, day: 3, days: 14
};
const calibrationEmpty = {
  generated_at: now, observed_at: now, scope: 'global', n_predictions: 0,
  n_resolved: 0, n_pending: 0, min_calibration_sample: 250,
  sample_status: 'no_predictions', metric_status: 'not_computable_no_predictions',
  has_results: false, pending_excluded_from_metrics: true,
  brier_score: null, log_loss: null, ece: null, evaluated_period: null,
  interval_coverage_p05_p95: { n: 0, coverage: null, methods: {}, definition: '' },
  segments: {
    accepted: { n: 0, n_resolved: 0, brier_score: null, log_loss: null, ece: null, sample_status: 'no_predictions', metric_status: 'not_computable_no_predictions' },
    resolved: { n: 0, n_resolved: 0, brier_score: null, log_loss: null, ece: null, sample_status: 'no_predictions' },
    rejected: { n: 0, n_resolved: 0, brier_score: null, log_loss: null, ece: null, sample_status: 'no_results_evaluable' },
    observational: { n: 0, n_resolved: 0, brier_score: null, log_loss: null, ece: null, sample_status: 'no_results_evaluable' },
    pending: { n: 0, n_resolved: 0, brier_score: null, log_loss: null, ece: null, sample_status: 'pending_results', metric_status: 'not_computable_pending_results' }
  },
  rejections: { observation_count: 0, observations_total: 0, rejection_rate_pct: 0, by_reason: {} }
};
const calibrationInsufficient = {
  ...calibrationEmpty,
  n_predictions: 2, n_resolved: 2, n_pending: 1, sample_status: 'insufficient_sample',
  metric_status: 'diagnostic_only_insufficient_sample', has_results: true,
  brier_score: 0.29, log_loss: 0.78, ece: 0.2,
  evaluated_period: { start: '2026-11-01T10:00:00+00:00', end: '2026-11-01T11:00:00+00:00', timezone: 'UTC' },
  probability_source: 'model_probability_recorded_at_issue',
  interval_coverage_p05_p95: { n: 2, covered: 1, coverage_pct: 50, methods: { explicit_p05_p95: 2 }, definition: 'P05-P95 explícito' },
  segments: {
    accepted: { n: 2, n_resolved: 2, brier_score: 0.29, log_loss: 0.78, ece: 0.2, sample_status: 'insufficient_sample', metric_status: 'diagnostic_only_insufficient_sample', evaluated_period: { start: '2026-11-01T10:00:00+00:00', end: '2026-11-01T11:00:00+00:00' }, probability_source: 'model_probability_recorded_at_issue' },
    resolved: { n: 2, n_resolved: 2, brier_score: 0.29, log_loss: 0.78, ece: 0.2, sample_status: 'insufficient_sample', metric_status: 'diagnostic_only_insufficient_sample', evaluated_period: { start: '2026-11-01T10:00:00+00:00', end: '2026-11-01T11:00:00+00:00' }, probability_source: 'model_probability_recorded_at_issue' },
    rejected: { n: 1, n_resolved: 0, brier_score: null, log_loss: null, ece: null, sample_status: 'no_results_evaluable', probability_source: 'calibrated_probability_recorded_diagnostic' },
    observational: { n: 1, n_resolved: 0, brier_score: null, log_loss: null, ece: null, sample_status: 'no_results_evaluable', probability_source: 'calibrated_probability_recorded_diagnostic' },
    pending: { n: 1, n_resolved: 0, brier_score: null, log_loss: null, ece: null, sample_status: 'pending_results', metric_status: 'not_computable_pending_results' }
  },
  rejections: { observations_total: 2, rejection_rate_pct: 50, by_reason: { edge_within_noise: { count: 1, rate_pct: 50, classification: 'rejected' } } }
};
const diagnostics = {
  generated_at: now, observed_at: now, scope: 'global', experiment: trialActive,
  model: { version: '4.3.0', current_fingerprint: 'fp-active', experiment_fingerprint: 'fp-active', compatible: true },
  experiment_id: 'exp-1', model_version: '4.3.0', model_fingerprint: 'fp-active',
  calibration: calibrationInsufficient,
  data_quality: healthyQuality,
  predictions: [
    {
      id: 'p1', scope: 'prediction', issued_at: '2026-11-01T10:00:00+00:00',
      model_version: '4.3.0', model_fingerprint: 'fp-active', experiment_id: null,
      match_key: 'BOS_vs_LAL_2026-11-01', player: 'Test Player', market: 'player_points',
      side: 'over', line: 20.5, raw_probability: 0.6, decision_probability: 0.65,
      calibrated_probability: 0.58, market_probability: 0.52,
      resolution_status: 'pending', rejection_reason: null,
      snapshot_id: 8, snapshot_present: true, snapshot_kind: 'colombia_raw', captured_at: now
    }
  ],
  observations: [
    {
      id: 'o1', scope: 'player', issued_at: '2026-11-01T10:00:00+00:00',
      player: 'Observation Guy', market: 'player_rebounds', side: 'under', line: 8.5,
      raw_probability: 0.41, calibrated_probability: 0.38, market_probability: 0.45,
      rejection_reason: 'edge_within_noise', rejection_classification: 'rejected',
      resolution_status: 'not_evaluated', model_fingerprint: 'fp-active', snapshot_id: 8,
      snapshot_present: true, snapshot_kind: 'colombia_raw', captured_at: now
    }
  ]
};

// 1. Badge visible with level, source, text and required accessibility label.
const badge = Logic.renderBadgeHtml({
  source: 'availability', code: 'availability_error', level: 'critical',
  message: 'Reporte oficial no disponible', observed_at: now, details: { x: 1 }
});
assert.match(badge, /CRÍTICO/);
assert.match(badge, /availability/);
assert.match(badge, /Reporte oficial no disponible/);
assert.match(badge, /role="status"/);
assert.match(badge, /aria-label="CRÍTICO en availability/);
assert.match(badge, /data-level="critical"/);
assert.equal(Logic.badgeView({ source: 'x', code: 'y', level: 'warning', message: 'z', observed_at: now, details: {} }).levelLabel, 'ATENCIÓN');

// 2. Loading state is explicit, not an empty healthy page.
const loading = Logic.buildViewModel({ loading: true });
assert.equal(loading.state.kind, 'loading');
const loadingHtml = Logic.renderObservabilityHTML(loading);
assert.match(loadingHtml, /Cargando diagnósticos/);
assert.match(loadingHtml, /role="status"/);
assert.doesNotMatch(loadingHtml, /Diagnósticos cargados/);

// 3. No data state is explicit and not healthy.
const noData = Logic.buildViewModel({});
assert.equal(noData.state.kind, 'no_data');
const noDataHtml = Logic.renderObservabilityHTML(noData);
assert.match(noDataHtml, /Sin datos todavía/);
assert.match(noDataHtml, /Esto no equivale a estado saludable/);

// 4. Endpoint error is not represented as "all good" or empty alerts.
const apiError = Logic.buildViewModel({ qualityError: 'HTTP 503 · servicio de diagnóstico no disponible — diagnostico simulado', diagnosticsError: 'HTTP 503 · servicio de diagnóstico no disponible — diagnostico simulado' });
assert.equal(apiError.state.kind, 'error_endpoint');
const errorHtml = Logic.renderObservabilityHTML(apiError);
assert.match(errorHtml, /Error de endpoint/);
assert.match(errorHtml, /role="alert"/);
assert.match(errorHtml, /Ver detalle técnico/);
assert.match(errorHtml, /HTTP 503/);
assert.match(errorHtml, /<details class="alert-details">/);
assert.doesNotMatch(errorHtml, /Sin alertas de esta fuente/);
assert.doesNotMatch(errorHtml, /"ok":false/);

// 5. Protected endpoint without token is "limited", not a quality failure.
const limited = Logic.buildViewModel({ trial: trialActive, quality: healthyQuality, diagnosticsNotConsulted: 'No consultado: requiere API token para /api/analytics/diagnostics (endpoint protegido)' });
assert.equal(limited.state.kind, 'limited');
const limitedHtml = Logic.renderObservabilityHTML(limited);
assert.match(limitedHtml, /Endpoint protegido no consultado/);
assert.match(limitedHtml, /no es un fallo de calidad de datos/i);
assert.match(limitedHtml, /Trazabilidad protegida no consultada/);
assert.match(limitedHtml, /Calibración protegida no consultada/);
assert.match(limitedHtml, /Datos, frescura y fuentes/);
assert.equal(Logic.globalAlertsHTML(limited), '');

// 5b. Partial response retains available data when another endpoint actually fails.
const partial = Logic.buildViewModel({ trial: trialActive, quality: healthyQuality, diagnosticsError: 'HTTP 503 · servicio de diagnóstico no disponible — diagnostico simulado' });
assert.equal(partial.state.kind, 'partial');
const partialHtml = Logic.renderObservabilityHTML(partial);
assert.match(partialHtml, /Respuesta parcial/);
assert.match(partialHtml, /HTTP 503/);
assert.match(partialHtml, /Datos, frescura y fuentes/);
assert.match(partialHtml, /Endpoint protegido no consultado|Error de endpoint|Respuesta parcial/);

// 6. Schedule conflict is visible with difference/tolerance/provider/reason.
const conflictQuality = {
  ...healthyQuality,
  overall_status: 'conflict',
  sources: {
    ...healthyQuality.sources,
    schedule: {
      status: 'conflict', availability_status: 'conflict', fresh: true,
      details: { conflicts: 1, discrepancies: [{ match_key: 'BOS_vs_LAL_2026-12-15', status: 'conflict', difference_minutes: 45, tolerance_minutes: 20, provider_selected: 'provider_event', selection_reason: 'conflict_exceeds_tolerance_preserve_provider_time' }] },
      badges: [{ source: 'schedule', code: 'schedule_conflict', level: 'error', message: '1 partido con conflicto', observed_at: now, details: {} }]
    }
  },
  badges: [{ source: 'schedule', code: 'schedule_conflict', level: 'error', message: '1 partido con conflicto', observed_at: now, details: {} }]
};
const conflictModel = Logic.buildViewModel({ trial: trialActive, quality: conflictQuality, diagnostics: { ...diagnostics, data_quality: conflictQuality } });
assert.equal(conflictModel.flags.scheduleConflict, true);
const conflictHtml = Logic.renderObservabilityHTML(conflictModel);
assert.match(conflictHtml, /Conflicto de horario detectado/);
assert.match(conflictHtml, /45 min/);
assert.match(conflictHtml, /tolerancia 20 min/);
assert.match(conflictHtml, /provider_event/);
assert.match(conflictHtml, /conflict_exceeds_tolerance_preserve_provider_time/);

// 7. Fingerprint changed / experiment paused state (separated from preflight).
const changedTrial = { ...trialActive, state: 'changed', compatible: false, closed: false };
const changedModel = Logic.buildViewModel({ trial: changedTrial, quality: healthyQuality, diagnostics });
assert.equal(changedModel.experiment.paused, true);
assert.equal(changedModel.experiment.experimental_state, 'paused_changed');
const changedHtml = Logic.renderObservabilityHTML(changedModel);
assert.match(changedHtml, /Cambió el fingerprint/);
assert.match(changedHtml, /Pausado por cambio de modelo\/configuración/);
assert.match(changedHtml, /Preflight pendiente de verificación/);
assert.match(changedHtml, /recomendaciones pausadas/i);
assert.match(changedHtml, /exp-1/);
assert.match(changedHtml, /\(America\/Bogota\)/);
assert.match(changedHtml, /\(UTC\)/);
// El aviso de experimento/preflight se consolida en #trial-notice; no se
// duplica como banner global. Los críticos independientes sí se muestran.
assert.doesNotMatch(Logic.globalAlertsHTML(changedModel), /Experimento:|Preflight bloqueado/i);
assert.doesNotMatch(Logic.globalAlertsHTML(apiError), /diagnostico simulado/);
assert.match(Logic.globalAlertsHTML(apiError), /Error de endpoint/);

// 8. Closed experiment shows closed_at and close_reason.
const closedTrial = { ...trialActive, state: 'closed', status: 'closed', closed: true, closed_at: '2026-12-15T12:00:00+00:00', close_reason: 'ventana completada' };
const closedHtml = Logic.renderObservabilityHTML(Logic.buildViewModel({ trial: closedTrial, quality: healthyQuality, diagnostics }));
assert.match(closedHtml, /Cerrado \/ finalizado/);
assert.match(closedHtml, /ventana completada/);

// 8b. Not started and blocked are distinct from closed/offline/no-results;
// experimental state and preflight state are shown separately and not inferred.
const notStartedTrial = { state: 'not_started', state_label: 'Aún no iniciado', status: null, compatible: true, experiment_id: null, started_at: null, ends_at: null, closed_at: null, closed: false, paused: true, message: 'Aún no iniciado: la ventana prospectiva requiere activación explícita' };
const notStartedModel = Logic.buildViewModel({ trial: notStartedTrial, quality: healthyQuality, diagnostics: { ...diagnostics, experiment: notStartedTrial, calibration: calibrationEmpty } });
assert.equal(notStartedModel.experiment.state, 'not_started');
assert.equal(notStartedModel.experiment.experimental_state, 'not_activated');
assert.equal(notStartedModel.experiment.paused, true);
const notStartedHtml = Logic.renderObservabilityHTML(notStartedModel);
assert.match(notStartedHtml, /Aún no activado/);
assert.match(notStartedHtml, /sin ventana prospectiva/i);
assert.match(notStartedHtml, /preflight READY vigente y una decisión explícita/i);
assert.match(notStartedHtml, /Preflight pendiente de verificación/);
assert.doesNotMatch(Logic.globalAlertsHTML(notStartedModel), /Aún no iniciado|Experimento:|Preflight bloqueado/);
assert.doesNotMatch(notStartedHtml, /Cerrado \/ finalizado/);
const blockedTrial = { ...trialActive, state: 'blocked', blocked: true, paused: true, blocked_reasons: ['closed_experiment_requires_rebaseline'] };
const blockedModel = Logic.buildViewModel({ trial: blockedTrial, quality: healthyQuality, diagnostics });
assert.equal(blockedModel.experiment.state, 'blocked');
assert.equal(blockedModel.experiment.experimental_state, 'paused_blocked');
assert.equal(blockedModel.experiment.paused, true);
const blockedHtml = Logic.renderObservabilityHTML(blockedModel);
assert.match(blockedHtml, /Pausado por bloqueo operativo/);
assert.match(blockedHtml, /Condición operativa bloqueada/);
assert.match(blockedHtml, /closed_experiment_requires_rebaseline/);
assert.match(blockedHtml, /Preflight pendiente de verificación/);
assert.doesNotMatch(blockedHtml, /Preflight bloqueado/);
assert.doesNotMatch(Logic.globalAlertsHTML(blockedModel), /Preflight bloqueado|Experimento:/);

// 9. Insufficient sample and no-results are not rendered as zero.
const insufficientHtml = Logic.renderObservabilityHTML(Logic.buildViewModel({ trial: trialActive, quality: healthyQuality, diagnostics }));
assert.match(insufficientHtml, /Muestra insuficiente/);
assert.match(insufficientHtml, /0\.2900 · diagnóstico preliminar · muestra insuficiente/);
assert.match(insufficientHtml, /Sin resultados evaluables/);
assert.match(insufficientHtml, /Pendiente de resultado/);
assert.match(insufficientHtml, /pendientes \(1\) quedan excluidas/);
assert.doesNotMatch(insufficientHtml, /rentabilidad garantizada|ventaja demostrada|listo para dinero real/i);
const noResultsHtml = Logic.renderObservabilityHTML(Logic.buildViewModel({ trial: trialActive, quality: healthyQuality, diagnostics: { ...diagnostics, calibration: calibrationEmpty } }));
assert.match(noResultsHtml, /Sin resultados evaluables/);
assert.doesNotMatch(noResultsHtml, />0\.0000</);

// 10. Raw, calibrated, decision and market probabilities remain distinct.
const pred = diagnostics.predictions[0];
const rows = Logic.probabilityRows(pred);
assert.equal(rows.length, 4);
assert.match(rows[0].label, /Cruda/);
assert.match(rows[1].label, /Final registrada/);
assert.match(rows[2].label, /Calibrada \(solo diagnóstico\)/);
assert.match(rows[2].note, /no usada para decidir/);
assert.match(rows[3].label, /Mercado/);
assert.equal(rows[0].value, '60.0%');
assert.equal(rows[1].value, '65.0%');
assert.equal(rows[2].value, '58.0%');
assert.equal(rows[3].value, '52.0%');
assert.equal(Logic.formatProbability(null), 'No registrada');
const predHtml = Logic.renderPredictionsSection(Logic.buildViewModel({ trial: trialActive, quality: healthyQuality, diagnostics }));
assert.match(predHtml, /Cruda \(modelo\/stats\)/);
assert.match(predHtml, /Calibrada \(solo diagnóstico\)/);
assert.match(predHtml, /no usada para decidir el pick/i);
assert.match(predHtml, /Resultado pendiente/);
assert.match(predHtml, /Snapshot #8/);

// 11. Rejection reason and observation classification are visible.
assert.match(predHtml, /Motivo de rechazo:/);
assert.match(predHtml, /edge_within_noise/);
assert.match(predHtml, /observacional|rejected/);
assert.match(Logic.renderObservabilityHTML(Logic.buildViewModel({ trial: trialActive, quality: healthyQuality, diagnostics })), /Observaciones rechazadas y observacionales/);

// 12. Availability missing/not_submitted under R7 are explicit warnings.
const r7Quality = {
  ...healthyQuality,
  ok: false,
  overall_status: 'error',
  sources: {
    ...healthyQuality.sources,
    availability: {
      status: 'error', availability_status: 'missing', fresh: false, missing_rate: 1,
      error_rate: 1, details: { not_submitted_cells: 2, missing_cells: 2, team_cells_total: 2, not_submitted_rate: 1 },
      badges: [{ source: 'availability', code: 'availability_error', level: 'error', message: 'Reporte oficial no disponible', observed_at: now, details: {} }]
    }
  },
  badges: [{ source: 'availability', code: 'availability_error', level: 'error', message: 'Reporte oficial no disponible', observed_at: now, details: {} }]
};
const r7Model = Logic.buildViewModel({ trial: trialActive, quality: r7Quality, diagnostics: { ...diagnostics, data_quality: r7Quality } });
assert.equal(r7Model.flags.availabilityMissing, true);
assert.equal(r7Model.flags.availabilityNotSubmitted, true);
const r7Html = Logic.renderObservabilityHTML(r7Model);
assert.match(r7Html, /Error en reporte oficial de disponibilidad/);
assert.match(r7Html, /2 de 2 equipos sin envío verificado/);
assert.match(r7Html, /desconocida, nunca saludable/i);
assert.match(r7Html, /Disponibilidad oficial NBA/);
assert.match(r7Html, /Dato faltante/);
assert.match(r7Html, /Se considera desconocida, nunca saludable/);
assert.match(r7Html, /Política R7/);
assert.doesNotMatch(visibleText(r7Html), /\bR7\b|Availability missing|Availability not_submitted|\(s\)/);
assert.doesNotMatch(r7Html, /Availability missing|Availability not_submitted/);
assert.match(r7Html, /<code>availability<\/code>/);
assert.match(r7Html, /<code>availability_error<\/code>/);
assert.match(r7Html, /&quot;not_submitted_cells&quot;: 2/);

// 13. Accessibility basics: status/alert roles, details/summary, aria-label, focusable controls.
assert.match(insufficientHtml, /<details class="obs-prediction"/);
assert.match(insufficientHtml, /<summary>/);
assert.match(insufficientHtml, /aria-label="Segmentos de calibración"/);
assert.match(insufficientHtml, /type="button" onclick="loadObservability\(\)" aria-label="Actualizar diagnósticos de calidad"/);
assert.match(Logic.renderStateRegion(partial), /role="alert"/);
assert.match(Logic.renderStateRegion(limited), /role="status"/);
assert.match(Logic.renderStateRegion(loading), /role="status"/);
assert.doesNotMatch(insufficientHtml, /class="green"/);
assert.match(insufficientHtml, /Qué falta por resolver/);
assert.match(Logic.renderExperimentCard(Logic.buildViewModel({ trial: { ...trialActive, fingerprint: 'abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789' }, quality: healthyQuality })), /title="abcdef0123456789/);
assert.match(Logic.renderExperimentCard(Logic.buildViewModel({ trial: { ...trialActive, fingerprint: 'abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789' }, quality: healthyQuality })), /Ver fingerprint completo/);

function stripDetails(html) {
  const tokens = String(html).split(/(<\/?details\b[^>]*>)/i);
  let depth = 0;
  let out = '';
  for (const token of tokens) {
    if (/^<details\b/i.test(token)) { depth += 1; continue; }
    if (/^<\/details\b/i.test(token)) { depth = Math.max(0, depth - 1); continue; }
    if (depth === 0) out += token;
  }
  return out;
}
function visibleText(html) {
  return stripDetails(html).replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim();
}

// 14. Incidents are deduplicated per source+code+scope, not repeated as alert/badge/card copies.
const dupBadges = [
  { source: 'schedule', code: 'schedule_conflict', level: 'error', message: '1 partido con conflicto', observed_at: now, details: {}, scope: 'global' },
  { source: 'schedule', code: 'schedule_conflict', level: 'error', message: '1 partido con conflicto', observed_at: now, details: {}, scope: 'global' },
  { source: 'schedule', code: 'schedule_conflict', level: 'error', message: '1 partido con conflicto', observed_at: now, details: {}, scope: 'snapshot-1' }
];
const dupDeduped = Logic.dedupeIncidents(dupBadges, conflictQuality.sources);
assert.equal(dupDeduped.length, 2, 'same incident with different scope is kept separately');
assert.equal(dupDeduped.find(i => i.scope === 'global').occurrences, 2);
assert.equal(dupDeduped.find(i => i.scope === 'global').details.conflicts, 1, 'details from source report are merged into the incident');
const conflictQualityHtml = Logic.renderQualitySection(conflictModel);
const incidentArticles = conflictQualityHtml.match(/<article class="obs-incident /g) || [];
assert.equal(incidentArticles.length, 1, 'schedule conflict renders once as the main incident alert');
const sourceCardHtml = conflictQualityHtml.slice(conflictQualityHtml.indexOf('Fuentes consultadas'));
assert.match(sourceCardHtml, /<h3>Calendario y horarios<\/h3>/);
assert.match(sourceCardHtml, /1 conflicto \(máx\. 45 min · tol\. 20 min\)/);
assert.doesNotMatch(visibleText(conflictQualityHtml), /\(s\)/);
assert.match(sourceCardHtml, /Ver detalle de la incidencia/);
const conflictVisible = visibleText(conflictQualityHtml);
assert.doesNotMatch(conflictVisible, /schedule_conflict|provider_event|conflict_exceeds_tolerance_preserve_provider_time|\bschedule\b/);
assert.match(conflictVisible, /Conflicto de horario detectado/);
assert.match(conflictVisible, /Calendario y horarios/);
assert.match(conflictQualityHtml, /<summary>Detalle técnico y códigos<\/summary>/);
assert.match(conflictQualityHtml, /<code[^>]*>schedule<\/code>/);
assert.match(conflictQualityHtml, /<code[^>]*>schedule_conflict<\/code>/);
assert.match(conflictQualityHtml, /<code[^>]*>provider_event<\/code>/);
assert.match(conflictQualityHtml, /<code[^>]*>conflict_exceeds_tolerance_preserve_provider_time<\/code>/);
assert.match(conflictQualityHtml, /Proveedor de cuotas\/evento/);
assert.match(conflictQualityHtml, /Conflicto supera la tolerancia; se conserva hora del proveedor/);
assert.match(conflictQualityHtml, /\(UTC\)/);

// 15. Visible labels are human-readable; technical codes stay available for audit/copy.
const labelsHtml = Logic.renderObservabilityHTML(Logic.buildViewModel({ trial: trialActive, quality: conflictQuality, diagnostics }));
assert.match(labelsHtml, /Calendario y horarios/);
assert.match(labelsHtml, /Cuotas locales/);
assert.match(labelsHtml, /<th scope="row">Aceptadas<\/th>/);
assert.match(labelsHtml, /<th scope="row">Rechazadas<\/th>/);
assert.match(labelsHtml, /<th scope="row">Observacionales<\/th>/);
assert.match(labelsHtml, /<th scope="row">Pendientes<\/th>/);
assert.match(labelsHtml, /Snapshot #8 \(Cuotas locales\)/);
assert.match(labelsHtml, /Ventaja dentro del ruido/);
assert.match(labelsHtml, /Códigos técnicos de segmentos/);
assert.match(labelsHtml, /<code[^>]*>accepted<\/code> → Aceptadas/);
assert.match(labelsHtml, /<summary>Detalle técnico<\/summary>/);
const labelsVisible = visibleText(labelsHtml);
assert.doesNotMatch(labelsVisible, /\bnot_submitted\b|\bcolombia_raw\b|\bschedule\b|\bprovider_event\b|conflict_exceeds_tolerance_preserve_provider_time|\bedge_within_noise\b|\bobservational\b|\bplayer_points\b|\bplayer_rebounds\b/);
assert.match(labelsHtml, /Puntos Más de 20\.5/);
assert.doesNotMatch(labelsHtml, /<h3>schedule<\/h3>/);
assert.match(labelsHtml, /<code[^>]*>colombia_raw<\/code>/, 'raw snapshot kind code is preserved in technical detail');
assert.match(labelsHtml, /<code[^>]*>edge_within_noise<\/code>/, 'raw rejection reason code is preserved in technical detail');
assert.match(labelsHtml, /<code[^>]*>player_points<\/code>/, 'raw market code is preserved in technical detail');
assert.equal(Logic.sourceLabel('colombia_raw'), 'Cuotas locales');
assert.equal(Logic.segmentLabel('observational'), 'Observacionales');
assert.equal(Logic.rejectionReasonLabel('edge_within_noise'), 'Ventaja dentro del ruido');
assert.equal(Logic.marketLabel('player_points'), 'Puntos');
assert.equal(Logic.sideLabel('under'), 'Menos de');
assert.equal(Logic.reconciliationReasonLabel('within_tolerance_use_nba_time'), 'Dentro de tolerancia; se usa hora oficial NBA');
assert.equal(Logic.snapshotKindLabel('colombia_raw'), 'Cuotas locales');

// 16. Availability states are distinct and never healthy when data is absent/partial/stale/error.
const availabilityCases = {
  available: ['Fuente disponible', 'info'],
  missing: ['Dato faltante', 'warning'],
  failed: ['Error de fuente', 'error'],
  not_consulted: ['Fuente no consultada', 'warning'],
  stale: ['Dato obsoleto', 'warning'],
  conflict: ['Conflicto entre proveedores', 'error'],
  partial: ['Datos parciales', 'warning']
};
for (const [status, [label, level]] of Object.entries(availabilityCases)) {
  const parsed = Logic.availabilityPresentation({ status: status === 'failed' ? 'error' : status, availability_status: status, fresh: status !== 'stale', details: {} });
  assert.equal(parsed.label, label, `availability label for ${status}`);
  assert.equal(parsed.level, level, `availability level for ${status}`);
  assert.equal(parsed.healthy, status === 'available', `healthy only when available (${status})`);
}
const notSubmittedQuality = {
  ...healthyQuality,
  ok: false,
  overall_status: 'degraded',
  sources: {
    ...healthyQuality.sources,
    availability: {
      status: 'degraded', availability_status: 'partial', fresh: true, missing_rate: 0.5,
      details: { team_cells_total: 2, submitted_cells: 1, not_submitted_cells: 1, not_submitted_rate: 0.5 },
      badges: [{ source: 'availability', code: 'availability_incomplete', level: 'warning', message: 'Availability not_submitted parcial', observed_at: now, details: {} }]
    }
  },
  badges: [{ source: 'availability', code: 'availability_incomplete', level: 'warning', message: 'Availability not_submitted parcial', observed_at: now, details: {} }]
};
const partialAvailModel = Logic.buildViewModel({ trial: trialActive, quality: notSubmittedQuality });
const partialAvailHtml = Logic.renderObservabilityHTML(partialAvailModel);
assert.equal(partialAvailModel.flags.availabilityNotSubmitted, true);
assert.match(partialAvailHtml, /Datos parciales/);
assert.match(partialAvailHtml, /1 registro equipo–partido sin envío confirmado \(2 registros equipo–partido en total\)/);
assert.match(partialAvailHtml, /desconocida, nunca saludable/i);
assert.match(partialAvailHtml, /sin envío: 1 de 2 equipos/);
assert.match(partialAvailHtml, /Se considera desconocida, nunca saludable/);
assert.doesNotMatch(visibleText(partialAvailHtml), /not_submitted|Availability parcial|\(s\)|\bR7\b/);
assert.match(partialAvailHtml, /<code[^>]*>availability_incomplete<\/code>/);
assert.match(partialAvailHtml, /&quot;not_submitted_cells&quot;: 1/);
const notConsultedAvailHtml = Logic.renderObservabilityHTML(Logic.buildViewModel({
  trial: trialActive,
  quality: {
    ...healthyQuality,
    sources: {
      ...healthyQuality.sources,
      availability: { status: 'missing', availability_status: 'not_consulted', fresh: false, details: { team_cells_total: 2 }, badges: [] }
    }
  }
}));
const notConsultedCard = (notConsultedAvailHtml.match(/<article class="obs-source" data-source="availability">[\s\S]*?<\/article>/) || [''])[0];
assert.match(notConsultedCard, /Fuente no consultada/);
assert.doesNotMatch(notConsultedCard, /Fuente disponible/);
assert.match(notConsultedCard, /Se considera desconocida, nunca saludable/);
assert.equal(Logic.pluralize(1, 'partido', 'partidos'), '1 partido');
assert.equal(Logic.pluralize(2, 'partido', 'partidos'), '2 partidos');
assert.equal(Logic.pluralize(0, 'pendiente', 'pendientes'), '0 pendientes');
assert.doesNotMatch(visibleText(partialAvailHtml), /\(s\)/);
assert.doesNotMatch(visibleText(r7Html), /\(s\)/);

// 17. Fase 15: estado experimental, preflight (4 estados), trial legacy y archivo.
const readyPreflight = Logic.preflightPresentation({
  state: 'ready_valid', label: 'Preflight READY vigente', fresh: true,
  generated_at: now, age_seconds: 30, max_age_seconds: 900, report_snapshot_id: 9,
  verdict: 'READY', reasons: []
});
assert.equal(readyPreflight.state, 'ready_valid');
assert.equal(readyPreflight.label, 'Preflight READY vigente');
const pendingPreflight = Logic.preflightPresentation(null);
assert.equal(pendingPreflight.state, 'not_run');
assert.equal(pendingPreflight.label, 'Preflight pendiente de verificación');
const expiredPreflight = Logic.preflightPresentation({ state: 'expired', label: 'Verificación de preflight vencida', verdict: 'READY', reasons: ['preflight_report_expired'] });
assert.equal(expiredPreflight.state, 'expired');
assert.match(expiredPreflight.label, /vencida/i);
const blockedPreflight = Logic.preflightPresentation({
  state: 'blocked', label: 'Preflight BLOCKED', verdict: 'BLOCKED', fresh: true,
  generated_at: now, age_seconds: 20, max_age_seconds: 900, report_snapshot_id: 12,
  reasons: ['local.baseline_compatibility:blocked:baseline_fingerprint_mismatch'],
  blocking_reasons: ['local.baseline_compatibility:blocked:baseline_fingerprint_mismatch'], unverified_reasons: []
});
assert.equal(blockedPreflight.state, 'blocked');
assert.equal(blockedPreflight.label, 'Preflight BLOCKED');

const legacyValidTrial = {
  state: 'closed', status: 'closed', legacy_closed: true, legacy_unidentified: true,
  experimental_state: 'not_activated', experimental_state_label: 'Aún no activado',
  preflight: { state: 'not_run', label: 'Preflight pendiente de verificación', fresh: false, reasons: [] },
  experiment_id: null, started_at: '2026-12-14T20:00:00+00:00', ends_at: '2026-12-28T20:00:00+00:00',
  closed_at: '2026-12-17T04:00:00+00:00', close_reason: 'cierre legacy auditado',
  fingerprint: 'legacy-fp', data_snapshot_id: null, day: 4, days: 14, paused: true, compatible: false,
  legacy_trial: {
    is_legacy: true, valid: true, state: 'closed_archived',
    label: 'Trial histórico cerrado y archivado; sin identidad prospectiva',
    identity_status: 'legacy_unidentified', close_kind: 'legacy_unidentified',
    closed_at: '2026-12-17T04:00:00+00:00', close_reason: 'cierre legacy auditado',
    archive_snapshot_id: 1845, archive_snapshot_present: true,
    archive_policy: 'legacy_unidentified_archive_v1',
    original_row_sha256: 'a'.repeat(64), issues: []
  }
};
const legacyValidModel = Logic.buildViewModel({ trial: legacyValidTrial, quality: healthyQuality });
const legacyValidHtml = Logic.renderObservabilityHTML(legacyValidModel);
assert.match(legacyValidHtml, /Trial histórico cerrado y archivado; sin identidad prospectiva/);
assert.match(legacyValidHtml, /Archivo íntegro/);
assert.match(legacyValidHtml, /Excluido del denominador de experimentos modernos/);
assert.match(legacyValidHtml, /Preflight pendiente de verificación/);
assert.match(legacyValidHtml, /Aún no activado/);
assert.match(legacyValidHtml, /#1845/);
assert.equal(legacyValidModel.experiment.legacy_trial.included_in_modern_denominator, false);

const legacyBrokenTrial = {
  ...legacyValidTrial,
  state: 'blocked', experimental_state: 'paused_blocked',
  experimental_state_label: 'Pausado por bloqueo operativo',
  legacy_trial: {
    ...legacyValidTrial.legacy_trial, valid: false, state: 'archive_invalid',
    label: 'Trial histórico con archivo inválido o incompleto', archive_snapshot_present: false,
    issues: ['legacy_archive_snapshot_missing', 'legacy_archive_table_row_missing']
  }
};
const legacyBrokenModel = Logic.buildViewModel({ trial: legacyBrokenTrial, quality: healthyQuality });
const legacyBrokenHtml = Logic.renderObservabilityHTML(legacyBrokenModel);
assert.match(legacyBrokenHtml, /Trial histórico con archivo inválido o incompleto/);
assert.match(legacyBrokenHtml, /Archivo inválido/);
assert.match(legacyBrokenHtml, /legacy_archive_snapshot_missing/);
assert.match(legacyBrokenHtml, /legacy_archive_table_row_missing/);
assert.match(legacyBrokenHtml, /Errores de archivo/);

const blockedPreflightTrial = {
  ...trialActive,
  preflight: {
    state: 'blocked', label: 'Preflight BLOCKED', verdict: 'BLOCKED', fresh: true,
    generated_at: '2026-12-15T11:55:00+00:00', age_seconds: 300, max_age_seconds: 900,
    report_snapshot_id: 12, expires_at: '2026-12-15T12:10:00+00:00',
    reasons: ['local.baseline_compatibility:blocked:baseline_fingerprint_mismatch'],
    blocking_reasons: ['local.baseline_compatibility:blocked:baseline_fingerprint_mismatch'],
    unverified_reasons: ['providers.live_check_unverified']
  }
};
const blockedPreflightModel = Logic.buildViewModel({ trial: blockedPreflightTrial, quality: healthyQuality, diagnostics });
const blockedPreflightHtml = Logic.renderObservabilityHTML(blockedPreflightModel);
assert.match(blockedPreflightHtml, /Preflight BLOCKED/);
assert.match(blockedPreflightHtml, /baseline_fingerprint_mismatch/);
assert.match(blockedPreflightHtml, /providers\.live_check_unverified/);
assert.match(blockedPreflightHtml, /#12/);
assert.match(blockedPreflightHtml, /Vence \(UTC\)/);

// 18. Fase 15: historial importado y conteos de linaje por población.
const phase15Quality = {
  ...healthyQuality,
  ok: false,
  overall_status: 'degraded',
  historical_import: {
    label: 'Historial importado', population: 'legacy_imported', present: true,
    limitation: { message: 'Historial importado con evidencia de linaje incompleta.' },
    evidence: { sets: [{ set_id: 'legacy_import_historical_copy_v1', population: 'legacy_imported', row_type: 'prediction', policy: 'population_provenance_v1', registered_at: now, evidence_sha256: 'b'.repeat(64), evidence: { origin: 'verified_historical_copy_import', source_prediction_count: 29723 } }] },
    predictions: { total: 29723, snapshot_reference_missing: 29723, lineage_roles_missing: 29723, complete_verifiable_lineage: 0 },
    observations: { total: 0, snapshot_reference_missing: 0, lineage_roles_missing: 0, complete_verifiable_lineage: 0 }
  },
  lineage: {
    reconstruction_rule: 'Regla de reconstrucción verificable.',
    observation_rule: 'Regla de observaciones.',
    predictions: { populations: {
      legacy_imported: { total: 29723, snapshot_reference_missing: 29723, snapshot_reference_broken: 0, existing_reference_inputs_insufficient: 0, lineage_roles_missing: 29723, snapshot_after_issue: 0, fingerprint_or_digest_incompatible: 0, complete_verifiable_lineage: 0, replay_verifiable: 0, replay_not_verifiable: 29723, replay_not_executed: 29723 },
      diagnostic: { total: 368, snapshot_reference_missing: 0, snapshot_reference_broken: 0, existing_reference_inputs_insufficient: 368, lineage_roles_missing: 0, snapshot_after_issue: 0, fingerprint_or_digest_incompatible: 0, complete_verifiable_lineage: 368, replay_verifiable: 0, replay_not_verifiable: 368, replay_not_executed: 368 },
      prospective: { total: 0, snapshot_reference_missing: 0, snapshot_reference_broken: 0, existing_reference_inputs_insufficient: 0, lineage_roles_missing: 0, snapshot_after_issue: 0, fingerprint_or_digest_incompatible: 0, complete_verifiable_lineage: 0, replay_verifiable: 0, replay_not_verifiable: 0, replay_not_executed: 0 },
      unclassified: { total: 0, snapshot_reference_missing: 0, snapshot_reference_broken: 0, existing_reference_inputs_insufficient: 0, lineage_roles_missing: 0, snapshot_after_issue: 0, fingerprint_or_digest_incompatible: 0, complete_verifiable_lineage: 0, replay_verifiable: 0, replay_not_verifiable: 0, replay_not_executed: 0 }
    } },
    observations: { populations: {
      legacy_imported: { total: 0, snapshot_reference_missing: 0, snapshot_reference_broken: 0, existing_reference_inputs_insufficient: 0, lineage_roles_missing: 0, snapshot_after_issue: 0, fingerprint_or_digest_incompatible: 0, complete_verifiable_lineage: 0, replay_verifiable: 0, replay_not_verifiable: 0, replay_not_executed: 0 },
      diagnostic: { total: 7945, snapshot_reference_missing: 0, snapshot_reference_broken: 0, existing_reference_inputs_insufficient: 7945, lineage_roles_missing: 7945, snapshot_after_issue: 0, fingerprint_or_digest_incompatible: 0, complete_verifiable_lineage: 0, replay_verifiable: 0, replay_not_verifiable: 7945, replay_not_executed: 7945 },
      prospective: { total: 0, snapshot_reference_missing: 0, snapshot_reference_broken: 0, existing_reference_inputs_insufficient: 0, lineage_roles_missing: 0, snapshot_after_issue: 0, fingerprint_or_digest_incompatible: 0, complete_verifiable_lineage: 0, replay_verifiable: 0, replay_not_verifiable: 0, replay_not_executed: 0 },
      unclassified: { total: 0, snapshot_reference_missing: 0, snapshot_reference_broken: 0, existing_reference_inputs_insufficient: 0, lineage_roles_missing: 0, snapshot_after_issue: 0, fingerprint_or_digest_incompatible: 0, complete_verifiable_lineage: 0, replay_verifiable: 0, replay_not_verifiable: 0, replay_not_executed: 0 }
    } },
    replay: { verifiable: 0, not_verifiable: 38036, not_executed: 38036, executed: 0, definition: 'Definición replay.' },
    historical_import: {
      predictions: { snapshot_reference_missing: 29723, complete_verifiable_lineage: 0 },
      observations: { snapshot_reference_missing: 0, complete_verifiable_lineage: 0 }
    },
    modern_experiments: { total: 0, missing_seed: 0, fingerprint_incompatible: 0, denominator: 'modern experiments only (legacy archived row excluded)' },
    real_failures: { legacy_archive_errors: 0, broken_snapshot_references: 0 }
  },
  quality_aggregate_policy: { policy: 'global_real_failures_excluding_valid_historical_limitations', scope: 'global', calculation: 'Política agregada.' }
};
const phase15Model = Logic.buildViewModel({ trial: legacyValidTrial, quality: phase15Quality });
const phase15Html = Logic.renderObservabilityHTML(phase15Model);
assert.match(phase15Html, /Historial importado/);
assert.match(phase15Html, /Limitación histórica/);
assert.match(phase15Html, /Predicciones importadas<\/span><strong>29723<\/strong>/);
assert.match(phase15Html, /29723<\/strong><small>Limitación histórica conservada/);
assert.match(phase15Html, /legacy_import_historical_copy_v1/);
assert.match(phase15Html, /Linaje por población/);
assert.match(phase15Html, /data-population="legacy_imported"/);
assert.match(phase15Html, /data-population="diagnostic"/);
assert.match(phase15Html, /data-population="prospective"/);
assert.match(phase15Html, /data-population="unclassified"/);
assert.match(phase15Html, /Experimentos modernos \(denominador\)/);
assert.match(phase15Html, /modern experiments only \(legacy archived row excluded\)/);
assert.match(phase15Html, /Sin fallos reales en los diagnósticos nuevos/);
assert.match(phase15Html, /role="region" aria-label="Tabla de linaje por población/);
assert.doesNotMatch(Logic.globalAlertsHTML(phase15Model), /Historial importado|29723/);

// 19. Fase 15: conflictos ESPN/oficial con detalle completo y sin duplicar banners.
const conflictQualityV2 = {
  ...healthyQuality,
  overall_status: 'degraded',
  sources: {
    ...healthyQuality.sources,
    injuries: {
      status: 'degraded', availability_status: 'partial', fresh: true, observed_at: now,
      details: {
        conflict_count: 2,
        conflict_breakdown: {
          total: 2, by_category: { current_disagreement: 1, different_moments: 1, identity_or_normalization: 0, source_missing_or_stale: 0 },
          current_disagreements_affecting_current_opportunities: 1, affects_current_opportunity: 2,
          policy: 'injury_conflict_preservation_v1',
          resolution_policy: 'No se elige el estado mas favorable; se conserva la incertidumbre y el alcance por evento.'
        },
        conflicts: [
          {
            player: 'Current Guy', canonical_player: 'Current Guy', espn_player_id: 'espn-1', official_player_id: 'nba-1',
            espn_team: 'BOS', official_team: 'BOS', event: 'BOS_vs_LAL_2026-12-17',
            espn_status_original: 'DAY-TO-DAY', espn_status_normalized: 'DAY_TO_DAY',
            official_status_original: 'OUT', official_status_normalized: 'OUT',
            espn_updated_at: '2026-12-17T21:30:00+00:00', official_updated_at: '2026-12-17T21:45:00+00:00',
            official_report_at: '2026-12-17T21:45:00+00:00',
            time_delta_minutes_espn_to_official: 15,
            category: 'current_disagreement', rule: 'current_disagreement_affects_current_opportunity',
            affects_current_opportunity: true, props_count_for_event: 12, unresolved: true
          },
          {
            player: 'Old Star', canonical_player: 'Old Star', espn_player_id: null, official_player_id: 'nba-2',
            espn_team: 'LAL', official_team: 'LAL', event: 'LAL_vs_MIN_2026-12-18',
            espn_status_original: 'OUT', espn_status_normalized: 'OUT',
            official_status_original: 'QUESTIONABLE', official_status_normalized: 'QUESTIONABLE',
            espn_updated_at: '2026-12-17T18:00:00+00:00', official_updated_at: '2026-12-17T21:45:00+00:00',
            official_report_at: '2026-12-17T21:45:00+00:00',
            time_delta_minutes_espn_to_official: 225,
            category: 'different_moments', rule: 'source_observation_older_than_official_report',
            affects_current_opportunity: false, props_count_for_event: 0, unresolved: true
          }
        ]
      },
      badges: [{
        source: 'injuries', code: 'injuries_source_conflict', level: 'warning', observed_at: now, message: '2 discrepancias',
        details: {
          conflict_count: 2,
          conflict_breakdown: {
            total: 2, by_category: { current_disagreement: 1, different_moments: 1, identity_or_normalization: 0, source_missing_or_stale: 0 },
            current_disagreements_affecting_current_opportunities: 1, affects_current_opportunity: 2
          }
        }
      }]
    }
  },
  badges: [{
    source: 'injuries', code: 'injuries_source_conflict', level: 'warning', observed_at: now, message: '2 discrepancias',
    details: {
      conflict_count: 2,
      conflict_breakdown: {
        total: 2, by_category: { current_disagreement: 1, different_moments: 1, identity_or_normalization: 0, source_missing_or_stale: 0 },
        current_disagreements_affecting_current_opportunities: 1, affects_current_opportunity: 2
      }
    }
  }]
};
const conflictModelV2 = Logic.buildViewModel({ trial: trialActive, quality: conflictQualityV2 });
const conflictHtmlV2 = Logic.renderQualitySection(conflictModelV2);
assert.match(conflictHtmlV2, /2 discrepancias ESPN vs reporte oficial/);
assert.match(conflictHtmlV2, /0 de normalización\/identidad, 1 de momentos distintos, 1 vigentes \(1 afectan oportunidades actuales; 2 del total en eventos con props actuales\)/);
assert.match(conflictHtmlV2, /no se elige el estado más favorable/i);
assert.match(conflictHtmlV2, /Conflictos ESPN vs reporte oficial \(2\)/);
assert.match(conflictHtmlV2, /Current Guy/);
assert.match(conflictHtmlV2, /<code>DAY-TO-DAY<\/code> → <code>DAY_TO_DAY<\/code>/);
assert.match(conflictHtmlV2, /<code>OUT<\/code> → <code>OUT<\/code>/);
assert.match(conflictHtmlV2, /categoría: <code>current_disagreement<\/code>/i);
assert.match(conflictHtmlV2, /regla: <code>current_disagreement_affects_current_opportunity<\/code>/i);
assert.match(conflictHtmlV2, /Δ fuente→oficial: 15 min/);
assert.match(conflictHtmlV2, /oportunidad actual: sí \(12 props en evento\)/);
assert.match(conflictHtmlV2, /IDs ESPN espn-1 \/ oficial nba-1/);
assert.match(conflictHtmlV2, /Old Star/);
assert.match(conflictHtmlV2, /different_moments/);
assert.match(conflictHtmlV2, /Δ fuente→oficial: 225 min/);
assert.match(conflictHtmlV2, /IDs ESPN n\/d \/ oficial nba-2/);

// 20. Fase 15: denominadores de availability y banners independientes.
const availabilityV2 = {
  status: 'degraded', availability_status: 'partial', fresh: true, missing_rate: 0.6, captured_at: now,
  details: {
    team_event_records_total: 78, team_event_records_submitted: 22,
    team_event_records_not_submitted: 8, team_event_records_no_record: 48,
    team_event_records_error: 0, team_event_records_stale: 0,
    events_total: 39, events_eligible: 10, teams_unique_total: 30,
    teams_unique_all_records_submitted: 0, teams_unique_with_any_not_submitted: 8,
    current_opportunity_events_total: 3, current_opportunity_events_eligible: 3,
    current_opportunity_team_event_records_total: 6, current_opportunity_team_event_records_submitted: 6,
    date_range_label: '17 al 21 de diciembre'
  },
  badges: []
};
const availabilityV2Presentation = Logic.availabilityPresentation(availabilityV2, []);
assert.match(availabilityV2Presentation.detail, /22\/78 registros equipo–partido enviados/);
assert.match(availabilityV2Presentation.detail, /8 sin envío confirmado/);
assert.match(availabilityV2Presentation.detail, /48 sin registro/);
assert.match(availabilityV2Presentation.detail, /39 partidos \(17 al 21 de diciembre\)/);
assert.match(availabilityV2Presentation.detail, /30 equipos únicos/);
assert.match(availabilityV2Presentation.detail, /oportunidades actuales: 3\/3 eventos elegibles \(6\/6 registros equipo–partido\)/);
const cr = { source: 'snapshots', code: 'snapshots_broken_reference', level: 'critical', message: '2 referencia(s) rota(s) a snapshots', observed_at: now, details: { count: 2, by_population: { diagnostic: 2 } } };
const independentQuality = {
  ...healthyQuality, overall_status: 'error',
  badges: [cr,
    { source: 'snapshots', code: 'diagnostic_observations_reconstruction_limited', level: 'warning', message: 'aviso', observed_at: now, details: { count: 1 } }],
  sources: { ...healthyQuality.sources, snapshots: { ...healthyQuality.sources.snapshots, status: 'error', badges: [cr] } }
};
const independentModel = Logic.buildViewModel({ trial: changedTrial, quality: independentQuality });
const independentAlerts = Logic.globalAlertsHTML(independentModel);
assert.match(independentAlerts, /Crítico:/);
assert.match(independentAlerts, /referencia\(s\) rota\(s\)/);
assert.match(independentAlerts, /Revisar/);
assert.doesNotMatch(independentAlerts, /Experimento:|Preflight/);
assert.match(Logic.renderObservabilityHTML(independentModel), /Referencias rotas a snapshots/);

// 21. Fase 16: reconstrucción limitada legible, contrato de observaciones y fallo nuevo visible.
const TrialStatus = require('../api/static/trial_status_logic.js');
const sharedSummary = TrialStatus.summaryPresentation({
  state: 'closed', status: 'closed', legacy_closed: true, legacy_unidentified: true,
  experimental_state: 'not_activated', experimental_state_label: 'Aún no activado',
  preflight: { state: 'blocked', label: 'Preflight BLOCKED', reasons: ['baseline_fingerprint_mismatch'] },
  legacy_trial: { is_legacy: true, valid: true, label: 'Trial histórico cerrado y archivado; sin identidad prospectiva' },
  closed_at: '2026-12-17T04:29:38+00:00', started_at: '2026-12-14T20:32:27+00:00'
});
assert.equal(sharedSummary.experiment.experimental_state, 'not_activated');
assert.equal(sharedSummary.paused, true);
assert.equal(sharedSummary.dayLabel, 'Día 0 / 14');
assert.match(sharedSummary.text, /Estado experimental: Aún no activado/);
assert.match(sharedSummary.text, /Trial histórico cerrado y archivado; sin identidad prospectiva/);
assert.match(sharedSummary.text, /Preflight BLOCKED \(1 motivos\)/);
assert.match(sharedSummary.currentWindowLabel, /Sin ventana prospectiva moderna · Preflight BLOCKED/);
assert.deepEqual(TrialStatus.dedupeWarnings(['x', 'x', { code: 'a', scope: 'm', message: 'x' }, { code: 'a', scope: 'm', message: 'x' }]).length, 2);

const obsContractQuality = {
  ...healthyQuality,
  sources: { ...healthyQuality.sources },
  lineage: {
    reconstruction_rule: 'Regla de reconstrucción.',
    observation_rule: 'Regla de observaciones.',
    observation_lineage: {
      policy: 'observation_lineage_v1',
      relationship: 'observación → manifiesto → picks → resultado confirmado',
      totals: {
        pre_contract_total: 9603, pre_contract_backfill_complete: 6476,
        pre_contract_reconstruction_limited: 3127, post_contract_total: 1700,
        post_contract_complete: 1700, post_contract_incomplete: 0,
        observation_lineage_metadata_mismatch: 0
      }
    },
    predictions: { populations: {} },
    observations: { populations: {} },
    replay: { verifiable: 1700, not_verifiable: 9603, not_executed: 11303, executed: 0 },
    historical_import: { predictions: {}, observations: {} },
    modern_experiments: { total: 0, missing_seed: 0, fingerprint_incompatible: 0 },
    real_failures: { post_contract_observation_lineage_incomplete: 0 }
  }
};
const limitedObsBadge = {
  source: 'snapshots', code: 'diagnostic_observations_reconstruction_limited', level: 'warning',
  message: 'mensaje', observed_at: now,
  details: {
    count: 3127, pre_contract_total: 9603, pre_contract_backfill_complete: 6476,
    pre_contract_reconstruction_limited: 3127, post_contract_total: 1700,
    post_contract_complete: 1700, post_contract_incomplete: 0
  }
};
const limitedObsModel = Logic.buildViewModel({
  trial: legacyValidTrial,
  quality: { ...obsContractQuality, badges: [limitedObsBadge] }
});
const limitedObsHtml = Logic.renderObservabilityHTML(limitedObsModel);
assert.match(limitedObsHtml, /Observaciones con reconstrucción limitada/);
assert.match(visibleText(limitedObsHtml), /3127 observaciones anteriores al contrato de linaje con snapshot crudo existente pero sin manifiesto\/inputs completos verificables/);
assert.match(visibleText(limitedObsHtml), /De 9603 anteriores, 6476 se reconstruyeron exactamente desde su manifiesto y 3127 siguen limitadas/);
assert.match(visibleText(limitedObsHtml), /Emitidas después del contrato: 1700 \(1700 completas, 0 incompletas\)/);
assert.doesNotMatch(visibleText(limitedObsHtml), /diagnostic_observations_reconstruction_limited/);
assert.match(limitedObsHtml, /<code[^>]*>diagnostic_observations_reconstruction_limited<\/code>/);
assert.match(limitedObsHtml, /Reconstrucción de observaciones/);
assert.match(limitedObsHtml, /Anteriores al contrato/);
assert.match(limitedObsHtml, /Reconstrucción limitada/);
assert.match(limitedObsHtml, /Emitidas después del contrato/);
assert.match(limitedObsHtml, /Completas: 1700 · incompletas: 0/);
assert.match(limitedObsHtml, /Contradicciones de metadatos/);
// Fase 16: lenguaje accesible; códigos técnicos solo dentro de detalles técnicos.
assert.match(visibleText(limitedObsHtml), /Contrato durable activo/);
assert.doesNotMatch(visibleText(limitedObsHtml), /observation_lineage_v1|observation_lineage\.|analysis_run_manifest/);
assert.match(limitedObsHtml, /<details[^>]*data-section="observation-lineage-technical"[\s\S]*<code>observation_lineage_v1<\/code>/);
assert.match(visibleText(limitedObsHtml), /Cada observación queda enlazada de forma inmutable con su ejecución/);
assert.match(visibleText(limitedObsHtml), /Alcance: 9603 observaciones anteriores al contrato \(6476 reconstruidas exactamente desde su manifiesto y 3127 con evidencia faltante: manifiesto\/inputs completos verificables\)/);

const incompleteObsBadge = {
  source: 'snapshots', code: 'diagnostic_observation_lineage_incomplete', level: 'critical',
  message: '3 observaciones nuevas incompletas', observed_at: now,
  details: { count: 3, post_contract_total: 1700, post_contract_complete: 1697, post_contract_incomplete: 3 }
};
const incompleteObsModel = Logic.buildViewModel({
  trial: legacyValidTrial,
  quality: {
    ...obsContractQuality,
    overall_status: 'error',
    badges: [incompleteObsBadge],
    sources: { ...healthyQuality.sources, snapshots: { ...healthyQuality.sources.snapshots, status: 'error', badges: [incompleteObsBadge] } },
    lineage: {
      ...obsContractQuality.lineage,
      observation_lineage: { ...obsContractQuality.lineage.observation_lineage, totals: { ...obsContractQuality.lineage.observation_lineage.totals, post_contract_incomplete: 3 } },
      real_failures: { post_contract_observation_lineage_incomplete: 3 }
    }
  }
});
const incompleteObsHtml = Logic.renderObservabilityHTML(incompleteObsModel);
assert.match(incompleteObsHtml, /Observaciones nuevas con linaje de ejecución incompleto/);
assert.match(visibleText(incompleteObsHtml), /3 observaciones nuevas con linaje de ejecución incompleto; se reporta como fallo nuevo y no se oculta en el volumen histórico/);
assert.match(incompleteObsHtml, /Hay 3 observación\(es\) emitidas después del contrato sin linaje de ejecución completo/);
assert.doesNotMatch(visibleText(incompleteObsHtml), /diagnostic_observation_lineage_incomplete/);

// 22. Fase 16: tarjetas de fuente coherentes con conflictos, frescura y completitud.
const sourceQuality = {
  ...obsContractQuality,
  overall_status: 'degraded',
  sources: {
    ...healthyQuality.sources,
    colombia_raw: {
      status: 'stale', availability_status: 'stale', fresh: false, captured_at: now,
      details: {}, badges: [{ source: 'colombia_raw', code: 'source_stale', level: 'warning', message: 'Snapshot de cuotas locales desactualizado', observed_at: now, details: {} }]
    },
    snapshots: {
      status: 'ok', availability_status: 'available', fresh: true, captured_at: now,
      details: {},
      badges: [{
        source: 'snapshots', code: 'diagnostic_observations_reconstruction_limited', level: 'warning',
        message: '3127 observacion(es) anteriores al contrato observation_lineage_v1 conservan snapshot crudo',
        observed_at: now,
        details: {
          count: 3127, pre_contract_total: 9603, pre_contract_backfill_complete: 6476,
          pre_contract_reconstruction_limited: 3127, post_contract_total: 4225,
          post_contract_complete: 4225, post_contract_incomplete: 0
        }
      }]
    },
    injuries: {
      status: 'degraded', availability_status: 'partial', fresh: true, captured_at: now,
      details: {
        source_conflicts: 23, records_count: 108, incomplete_records: 0,
        conflict_breakdown: {
          total: 23,
          by_category: { identity_or_normalization: 19, different_moments: 4, current_disagreement: 0, source_missing_or_stale: 0 },
          affects_current_opportunity: 0
        }
      },
      badges: [{
        source: 'injuries', code: 'injuries_source_conflict', level: 'warning', message: '23 conflictos', observed_at: now,
        details: {
          conflict_count: 23,
          conflicts: [],
          conflict_breakdown: {
            total: 23,
            by_category: { identity_or_normalization: 19, different_moments: 4, current_disagreement: 0, source_missing_or_stale: 0 },
            current_disagreements_affecting_current_opportunities: 0, affects_current_opportunity: 0
          }
        }
      }]
    }
  },
  badges: [
    { source: 'colombia_raw', code: 'source_stale', level: 'warning', message: 'Snapshot de cuotas locales desactualizado', observed_at: now, details: {} },
    {
      source: 'injuries', code: 'injuries_source_conflict', level: 'warning', message: '23 conflictos', observed_at: now,
      details: {
        conflict_count: 23, conflicts: [],
        conflict_breakdown: {
          total: 23,
          by_category: { identity_or_normalization: 19, different_moments: 4, current_disagreement: 0, source_missing_or_stale: 0 },
          current_disagreements_affecting_current_opportunities: 0, affects_current_opportunity: 0
        }
      }
    }
  ]
};
const sourceModel = Logic.buildViewModel({ trial: legacyValidTrial, quality: sourceQuality });
const sourceHtml = Logic.renderQualitySection(sourceModel);
const injuriesCard = (sourceHtml.match(/<article class="obs-source" data-source="injuries">[\s\S]*?<\/article>/) || [''])[0];
assert.match(injuriesCard, /Desacuerdos ESPN\/oficial: 23 conflictos \(19 normalización\/identidad, 4 momentos distintos, 0 vigentes, 0 fuente ausente\/obsoleta\)/);
assert.match(injuriesCard, /Conectividad: operativa · Frescura: vigente/);
assert.match(injuriesCard, /Completitud: 108 registros \(0 incompletos\) · Desacuerdos: 23/);
assert.match(injuriesCard, /Incidencias activas: Conflicto entre ESPN y el reporte oficial/);
assert.doesNotMatch(injuriesCard, /Sin incidencias reportadas/);
const staleCard = (sourceHtml.match(/<article class="obs-source" data-source="colombia_raw">[\s\S]*?<\/article>/) || [''])[0];
assert.match(staleCard, /Dato obsoleto/);
assert.match(staleCard, /Frescura: obsoleta/);
assert.doesNotMatch(staleCard, /Sin incidencias reportadas/);
const snapshotsCard = (sourceHtml.match(/<article class="obs-source" data-source="snapshots">[\s\S]*?<\/article>/) || [''])[0];
assert.match(snapshotsCard, /3127 observaciones anteriores al contrato de linaje con snapshot crudo existente pero sin manifiesto\/inputs completos verificables/);
assert.match(snapshotsCard, /Emitidas después del contrato: 4225 \(4225 completas, 0 incompletas\)/);
assert.doesNotMatch(visibleText(snapshotsCard), /observation_lineage_v1|observacion\(es\)/);

const availErrorBadge = {
  source: 'availability', code: 'availability_error', level: 'error', message: 'error', observed_at: now,
  details: {
    events_total: 39, team_event_records_total: 78, team_event_records_submitted: 22,
    team_event_records_not_submitted: 8, team_event_records_no_record: 48,
    team_event_records_error: 0, team_event_records_stale: 0
  }
};
const availErrorModel = Logic.buildViewModel({
  trial: legacyValidTrial,
  quality: {
    ...sourceQuality, overall_status: 'error',
    badges: [availErrorBadge],
    sources: { ...sourceQuality.sources, availability: { status: 'error', availability_status: 'failed', fresh: true, details: availErrorBadge.details, badges: [availErrorBadge] } }
  }
});
const availErrorVisible = visibleText(Logic.renderQualitySection(availErrorModel));
assert.match(availErrorVisible, /22\/78 registros equipo–partido enviados, 8 sin envío confirmado, 48 sin registro/);
assert.doesNotMatch(availErrorVisible, /\d+ de \d+ equipos/);

// 23. Fase 16: avisos de picks deduplicados por código y alcance en presentación.
const dedupedPickWarnings = TrialStatus.dedupeWarnings([
  'Prueba no iniciada, pausada o finalizada',
  'Prueba no iniciada, pausada o finalizada',
  { code: 'trial_not_active', scope: 'BOS_vs_LAL_2026-12-18', message: 'Prueba no iniciada, pausada o finalizada' },
  { code: 'trial_not_active', scope: 'BOS_vs_LAL_2026-12-18', message: 'Prueba no iniciada, pausada o finalizada' }
]);
assert.equal(dedupedPickWarnings.length, 2);
assert.equal(TrialStatus.warningsText(['Aviso A', 'Aviso A', 'Aviso B']), 'Aviso A · Aviso B');

console.log('observability UX assertions passed');
