const assert = require('node:assert/strict');
const Logic = require('../api/static/slate_logic.js');

// Tier A summary: only Tier A picks count; BETTABLE from Tier B must not leak.
const picks = [
  { tier: 'A', signal_status: 'BETTABLE' },
  { tier: 'B', signal_status: 'BETTABLE' },
  { tier: 'a', signal_status: 'PAPER_SIGNAL' },
  { tier: 'A', signal_status: 'REVIEW_BLOCKED' },
  { tier: 'A', needs_review: false, payout: { stake_cop: 0 } },
  { tier: 'A', needs_review: true, payout: { stake_cop: 500 } },
  { tier: 'C', signal_status: 'PAPER_SIGNAL' },
];
const tierA = Logic.summarizeTierA(picks);
assert.deepEqual(tierA, { total: 5, bettable: 2, paper: 2, review: 1 });
assert.deepEqual(Logic.summarizeTierA(null), { total: 0, bettable: 0, paper: 0, review: 0 });

// B2B alerts ignore missing/null/undefined/'none'/non-strings and count explicit alerts only.
const games = [
  { home_b2b: 'b2b', away_b2b: 'none' },
  { home_b2b: undefined, away_b2b: null },
  { home_b2b: '3in4', away_b2b: 'B2B' },
  { home_b2b: '', away_b2b: false },
  { home_b2b: 'none', away_b2b: 'none' },
  {},
];
assert.equal(Logic.isB2BAlert('b2b'), true);
assert.equal(Logic.isB2BAlert(' 3IN4 '), true);
assert.equal(Logic.isB2BAlert('none'), false);
assert.equal(Logic.isB2BAlert(undefined), false);
assert.equal(Logic.isB2BAlert(null), false);
assert.equal(Logic.isB2BAlert(''), false);
assert.equal(Logic.isB2BAlert(false), false);
assert.equal(Logic.countB2BAlerts(games), 3);
assert.equal(Logic.countB2BAlerts([{ home_b2b: undefined, away_b2b: undefined }]), 0);

// Parlay counters separate state.parlays vs state.paperParlays and respect ENABLE_PARLAYS=false.
const disabled = Logic.summarizeParlays({
  parlays: [{ id: 'real' }],
  paperParlays: [{ id: 'paper-1' }, { id: 'paper-2' }],
  parlaysEnabled: false,
});
assert.equal(disabled.enabled, false);
assert.equal(disabled.evaluable, 0);
assert.equal(disabled.paper, 0);
assert.equal(disabled.evaluableLabel, 'Combinadas evaluables: 0');
assert.equal(disabled.paperLabel, 'Simulaciones en papel: 0');
assert.match(disabled.statusText, /ENABLE_PARLAYS = false/);
assert.match(disabled.mappingNote, /state\.parlays/);
assert.match(disabled.mappingNote, /state\.paperParlays/);
const enabled = Logic.summarizeParlays({
  parlays: [{ id: 'real' }],
  paperParlays: [{ id: 'paper-1' }, { id: 'paper-2' }],
  parlaysEnabled: true,
});
assert.equal(enabled.enabled, true);
assert.equal(enabled.evaluable, 1);
assert.equal(enabled.paper, 2);
assert.equal(enabled.evaluableLabel, 'Combinadas evaluables: 1');
assert.equal(enabled.paperLabel, 'Simulaciones en papel: 2');

// Interpreted rules: Spanish decimal comma, ×, −, ≤-ready values and fixed heuristic notes.
const rules = Logic.ruleLabels({}, {});
assert.equal(rules.maxOddsLabel, 'Cuota máxima: 2,50');
assert.equal(rules.correlationLabel, 'Factor supuesto de correlación: ×0,85');
assert.equal(rules.b2bModelLabel, 'Ajuste supuesto del modelo: visitante −5,5 % · local −3,5 %');
assert.match(rules.correlationNote, /no validado/i);
assert.match(rules.b2bModelNote, /distinto de las alertas/i);
assert.equal(rules.enabledLabel, 'ENABLE_PARLAYS = false');
assert.ok(rules.correlationFactor.startsWith('\u00d7'));
assert.ok(rules.b2bAwayAdjustment.startsWith('\u2212'));
assert.ok(rules.b2bHomeAdjustment.startsWith('\u2212'));
const customRules = Logic.ruleLabels(
  { max_odds: 3.25, correlation_penalty: 0.9, enabled: true },
  { b2b_away_factor: 0.94, b2b_home_factor: 0.96, bootstrap_samples: 500 }
);
assert.equal(customRules.maxOddsLabel, 'Cuota máxima: 3,25');
assert.equal(customRules.correlationLabel, 'Factor supuesto de correlación: ×0,90');
assert.equal(customRules.b2bModelLabel, 'Ajuste supuesto del modelo: visitante −6,0 % · local −4,0 %');
assert.equal(customRules.enabledLabel, 'ENABLE_PARLAYS = true');

// Natural Spanish pluralization.
assert.equal(Logic.pluralize(0, 'partido', 'partidos'), '0 partidos');
assert.equal(Logic.pluralize(1, 'partido', 'partidos'), '1 partido');
assert.equal(Logic.pluralize(2, 'partido', 'partidos'), '2 partidos');
assert.equal(Logic.pluralize(1, 'señal papel', 'señales papel'), '1 señal papel');
assert.equal(Logic.pluralize(0, 'señal papel', 'señales papel'), '0 señales papel');
assert.equal(Logic.pluralize(1, 'simulación', 'simulaciones'), '1 simulación');
assert.equal(Logic.pluralize(3, 'simulación', 'simulaciones'), '3 simulaciones');
assert.equal(Logic.pluralize(1, 'equipo en alerta', 'equipos en alerta'), '1 equipo en alerta');
assert.equal(Logic.pluralize(2, 'equipo en alerta', 'equipos en alerta'), '2 equipos en alerta');

// Missing/None is always "No disponible", never zero; zero itself stays numeric.
for (const missing of [null, undefined, '', NaN, Infinity, '   ']) {
  assert.equal(Logic.formatEvPct(missing), 'No disponible');
  assert.equal(Logic.formatPercent(missing), 'No disponible');
  assert.equal(Logic.formatDecimal(missing), 'No disponible');
  assert.equal(Logic.formatScore(missing), 'No disponible');
  assert.equal(Logic.formatOdds(missing), 'No disponible');
  assert.equal(Logic.formatSignedPercent(missing), 'No disponible');
  assert.equal(Logic.formatCount(missing), 'No disponible');
  assert.equal(Logic.formatInterval(missing, 1), 'No disponible');
}
assert.equal(Logic.formatEvPct(0), '0,00 %');
assert.equal(Logic.formatEvPct(-3.2), '−3,20 %');
assert.equal(Logic.formatEvPct(8.1), '+8,10 %');
assert.equal(Logic.formatPercent(65), '65,0 %');
assert.equal(Logic.formatPercent(-4.5, 1), '−4,5 %');
assert.equal(Logic.formatDecimal(2.5, 2), '2,50');
assert.equal(Logic.formatDecimal(-0.5, 2), '−0,50');
assert.equal(Logic.formatOdds(1.9), '1,90');
assert.equal(Logic.formatOdds(1.905), '1,905');
assert.equal(Logic.formatScore(0.2145, 4), '0,2145');
assert.equal(Logic.formatCount(0), '0');
assert.equal(Logic.formatInterval(-2, 19), '[−2,00 %, +19,00 %]');

// Metric averages ignore missing values instead of coercing them to zero.
assert.deepEqual(Logic.metricAverage([{ ev_shrunk_pct: 2 }, { ev_shrunk_pct: null }, { ev_shrunk_pct: 4 }], 'ev_shrunk_pct'), {
  mean: 3, n: 2, missing: 1, total: 3,
});
assert.equal(Logic.metricAverage([{ ev_shrunk_pct: null }], 'ev_shrunk_pct').mean, null);
assert.equal(Logic.metricAverage([], 'ev_shrunk_pct').mean, null);

// Metric explanations include name, unit, population, sample size and interpretation.
const ev = Logic.metricExplanation('ev_star', { n: 2 });
assert.match(ev.name, /EV\*/);
assert.match(ev.unit, /Porcentaje/);
assert.match(ev.population, /Picks/);
assert.equal(ev.sample, 'n = 2 picks');
assert.match(ev.explanation, /No es una probabilidad/);
assert.equal(Logic.metricExplanation('ev_star', {}).sample, 'No disponible');

const wilson = Logic.metricExplanation('wilson_lb', { hits: 10, games: 15 });
assert.match(wilson.name, /Wilson/);
assert.match(wilson.unit, /Porcentaje/);
assert.match(wilson.population, /L15/);
assert.equal(wilson.sample, 'n = 10/15 juegos que superaron la línea mostrada (histórico)');
assert.match(wilson.explanation, /muestras cortas/);
assert.equal(Logic.metricExplanation('wilson_lb', {}).sample, 'No disponible');

const interval = Logic.metricExplanation('interval', { bootstrap_samples: 300 });
assert.match(interval.name, /Intervalo bootstrap 90 %/);
assert.match(interval.unit, /Porcentaje/);
assert.match(interval.population, /Re-muestreo/);
assert.equal(interval.sample, 'B = 300 remuestras bootstrap');
assert.match(interval.explanation, /incluye 0/);
assert.equal(Logic.metricExplanation('interval', {}).sample, 'No disponible');

const brier = Logic.metricExplanation('brier', { resolved: 0 });
assert.equal(brier.name, 'Brier Score');
assert.match(brier.unit, /0–1/);
assert.match(brier.population, /resultado confirmado/);
assert.equal(brier.sample, 'n = 0 resultados resueltos');
assert.match(brier.explanation, /0,25/);
assert.equal(Logic.metricExplanation('brier', {}).sample, 'No disponible');

const ece = Logic.metricExplanation('ece', { resolved: 250, bins: 5 });
assert.match(ece.name, /Expected Calibration Error/);
assert.match(ece.unit, /0–1/);
assert.match(ece.population, /resultado confirmado/);
assert.match(ece.population, /5 bins/);
assert.equal(ece.sample, 'n = 250 resultados resueltos');
assert.match(ece.explanation, /calibración/i);
assert.equal(Logic.metricExplanation('ece', {}).sample, 'No disponible');

// Natural language for parlays (visible labels vs technical config detail).
assert.equal(disabled.statusLabel, 'Combinadas desactivadas');
assert.equal(disabled.technicalConfig, 'ENABLE_PARLAYS = false');
assert.match(disabled.statusTextVisible, /Combinadas desactivadas/);
assert.doesNotMatch(disabled.statusTextVisible, /ENABLE_PARLAYS|state\./);
assert.match(disabled.visibleMappingNote, /señales reales/);
assert.doesNotMatch(disabled.visibleMappingNote, /state\./);
assert.equal(enabled.statusLabel, 'Combinadas activas');
assert.equal(enabled.technicalConfig, 'ENABLE_PARLAYS = true');

// Slate range label: single day = Jornada; multiple days = próximos + date range.
const oneDay = Logic.summarizeSlateRange([{ date_co: '2026-12-17' }, { date_co: '2026-12-17' }]);
assert.equal(oneDay.label, 'Partidos en Jornada');
assert.equal(oneDay.isSingleDay, true);
assert.equal(oneDay.rangeText, '17 dic 2026');
const multiDay = Logic.summarizeSlateRange([
  { date_co: '2026-12-17' }, { date_co: '2026-12-21' }, { date_co: '2026-12-19' },
]);
assert.equal(multiDay.label, 'Partidos próximos');
assert.equal(multiDay.isSingleDay, false);
assert.equal(multiDay.rangeText, '17–21 dic 2026');
assert.equal(Logic.formatDateSpan('2026-12-31', '2027-01-02'), '31 dic 2026 – 2 ene 2027');

// Props funnel card: says exactly what is zero and separates received/live/pregame eligible.
const propsZero = Logic.summarizePropsFunnel({
  received_props: 1184, normalized_props: 1184, live_excluded: 1184,
  pregame_candidates: 0, pregame_eligible: 0, valid_two_sided: 0, m0_calculable: 0,
});
assert.equal(propsZero.mainValue, '0 props prepartido elegibles');
assert.equal(propsZero.receivedLabel, 'Recibidos: 1.184');
assert.equal(propsZero.liveExcludedLabel, 'En vivo excluidos: 1.184');
assert.equal(propsZero.pregameEligibleLabel, 'Prepartido elegibles: 0');
assert.equal(propsZero.twoSidedLabel, 'Dos lados válidos: 0');
assert.equal(propsZero.m0Label, 'M0 calculable: 0');
const propsOne = Logic.summarizePropsFunnel({ received_props: 3, live_excluded: 1, pregame_eligible: 1, valid_two_sided: 1, m0_calculable: 1 });
assert.equal(propsOne.mainValue, '1 prop prepartido elegible');
const propsMissing = Logic.summarizePropsFunnel(null);
assert.equal(propsMissing.mainValue, 'No disponible');
assert.equal(propsMissing.receivedLabel, 'Recibidos: No disponible');

// Availability coverage strip: partial report excludes only affected events and names only teams without report.
const availPartial = Logic.summarizeAvailabilitySlate({
  status: 'ok', report_events_total: 16, report_events_eligible: 14, report_events_excluded: 2,
  team_cells: { submitted: 30, not_submitted: 2 }, excluded_teams: { DAL: 'availability_team_not_submitted', IND: 'availability_team_not_submitted' },
}, []);
assert.equal(availPartial.available, true);
assert.match(availPartial.text, /14 de 16 partidos con ambos equipos reportados/);
assert.match(availPartial.text, /2 excluidos por equipo sin reporte \(R7\)/);
assert.match(availPartial.text, /Equipos sin reporte: DAL, IND/);
assert.doesNotMatch(availPartial.text, /PHI|POR/);
assert.match(availPartial.detail, /30 reportados y 2 sin reporte/);
const availMissing = Logic.summarizeAvailabilitySlate(null, []);
assert.equal(availMissing.available, false);
assert.equal(availMissing.text, 'Disponibilidad oficial: No disponible');

// Fase 15: denominadores separados (eventos, registros equipo-partido y equipos únicos).
const availPhase15 = Logic.summarizeAvailabilitySlate({
  status: 'ok', events_total: 39, events_eligible: 10, events_excluded: 29,
  report_events_total: 15, report_events_eligible: 10, report_events_excluded: 5,
  team_cells: { submitted: 22, not_submitted: 8 },
  team_event_records_total: 78, team_event_records_submitted: 22,
  team_event_records_not_submitted: 8, team_event_records_no_record: 48,
  team_event_records_error: 0, team_event_records_stale: 0,
  teams_unique_total: 30, teams_unique_all_records_submitted: 0,
  teams_unique_with_any_not_submitted: 8,
  current_opportunity_events_total: 3, current_opportunity_events_eligible: 3,
  current_opportunity_team_event_records_total: 6, current_opportunity_team_event_records_submitted: 6,
  opportunities_eligible: 3064,
  excluded_teams: { SAS: 'availability_team_not_submitted', HOU: 'availability_team_not_submitted' },
  report_excluded_event_keys: { 'CHI_vs_SAS_2026-12-18': 'availability_team_not_submitted:SAS:not_submitted' },
  date_range: { start: '2026-12-17', end: '2026-12-21' }
}, [{ match_key: 'DAL_vs_PHI_2026-12-17', availability_eligible: true }]);
assert.equal(availPhase15.available, true);
assert.equal(availPhase15.reportTotal, 39);
assert.equal(availPhase15.reportEligible, 10);
assert.match(availPhase15.text, /10 de 39 partidos con ambos equipos reportados/);
assert.match(availPhase15.text, /8 registros equipo–partido sin envío confirmado en 39 partidos del 17 de diciembre al 21 de diciembre/);
assert.match(availPhase15.text, /48 registros equipo–partido sin registro en el reporte oficial/);
assert.match(availPhase15.text, /30 equipos únicos/);
assert.match(availPhase15.text, /oportunidades actuales: 3\/3 eventos elegibles/);
assert.match(availPhase15.text, /Equipos con envío pendiente: HOU, SAS/);
assert.doesNotMatch(availPhase15.text, /8 de 78 equipos/);
assert.match(availPhase15.detail, /Cobertura del calendario: 10\/39 eventos elegibles/);
assert.match(availPhase15.detail, /22\/78 registros equipo–partido enviados/);
assert.match(availPhase15.detail, /8 sin envío confirmado/);
assert.match(availPhase15.detail, /48 sin registro/);
assert.match(availPhase15.detail, /30 equipos únicos \(0 con todos sus registros enviados, 8 con algún registro sin envío\)/);
assert.match(availPhase15.detail, /oportunidades actuales: 3\/3 eventos elegibles, 6\/6 registros enviados, 3\.064 props elegibles/);
assert.match(availPhase15.detail, /R7: ausencia de reporte nunca equivale a jugador saludable; no es el umbral 98 % de resultados confirmados/);
assert.equal(availPhase15.excludedTeams.length, 2);
assert.equal(availPhase15.excludedKeys.length, 1);

// Fase 18: calidad de senal, estado operativo, stake y ordenamiento separados.
const trialClosed = { state: 'closed', experimental_state: 'not_activated', paused: true, closed: true };
const trialOpen = { state: 'open', experimental_state: 'open', paused: false, closed: false };
const pMeets = {
  tier: 'A', player: 'Kobe Sanders', needs_review: false, alpha_valid: true, alpha_score: 58.6,
  ev_pct: 8.46, edge_se_pct: 2.76, edge_p05_pct: 5.1, edge_shrunk_pct: 7.08, ev_shrunk_pct: 7.08,
  units: 0.47, kelly_pct: 0.94, bettable: false, signal_status: 'PAPER_SIGNAL', payout: { stake_cop: 0 },
  start_time: '2026-12-18T23:00:00Z', match_name: 'LAC @ MIA', selection: 'Kobe Sanders Menos de 12.5 P+R',
};
const pNoise = {
  tier: 'B', player: 'Caris LeVert', needs_review: true, alpha_valid: false, alpha_score: 60.7,
  ev_pct: 13.2, edge_se_pct: 7.22, edge_p05_pct: 2.1, ev_shrunk_pct: 9.59, units: 0, kelly_pct: 0,
  bettable: false, signal_status: 'PAPER_SIGNAL', payout: { stake_cop: 0 }, rotation_context: { needs_review: true },
  start_time: '2026-12-19T01:00:00Z', match_name: 'PHX @ MIL', selection: 'Caris LeVert Menos de 6.5 PTS',
};
const pReview = {
  tier: 'C', player: 'Review Player', needs_review: true, alpha_valid: false, alpha_score: 45,
  ev_pct: 8.85, edge_se_pct: 2.89, edge_p05_pct: 4.33, ev_shrunk_pct: 6.0, units: 0, kelly_pct: 0,
  bettable: false, signal_status: 'PAPER_SIGNAL', payout: { stake_cop: 0 }, market_style: 'one_sided',
  rotation_context: { needs_review: true }, start_time: '2026-12-18T23:30:00Z', match_name: 'CHA @ OKC',
  selection: 'Review Player Más de 19.5 PRA',
};
const qualityPicks = [pNoise, pReview, pMeets];
assert.equal(Logic.pickQuality(pMeets, { kEdge: 2 }).key, 'meets');
assert.equal(Logic.pickQuality(pNoise, { kEdge: 2 }).key, 'noise');
assert.equal(Logic.pickQuality(pReview, { kEdge: 2 }).key, 'review');
assert.match(Logic.pickBlockedReason(pNoise, Logic.pickQuality(pNoise, { kEdge: 2 }), { kEdge: 2 }), /Dentro del ruido/);
assert.match(Logic.pickBlockedReason(pReview, Logic.pickQuality(pReview, { kEdge: 2 }), { kEdge: 2 }), /Requiere revisión/);
assert.equal(Logic.policyAllowsRecommendations(trialClosed), false);
assert.equal(Logic.policyAllowsRecommendations(trialOpen), true);
const closedMeets = Logic.pickOperationalStatus(pMeets, { trial: trialClosed, kEdge: 2 });
assert.equal(closedMeets.key, 'diagnostic');
assert.equal(closedMeets.stake_operational_cop, 0);
assert.match(closedMeets.reason, /evaluación de 14 días aún no ha comenzado/);
const closedNoise = Logic.pickOperationalStatus(pNoise, { trial: trialClosed, kEdge: 2 });
assert.equal(closedNoise.key, 'blocked');
assert.equal(closedNoise.stake_operational_cop, 0);
const openEnabledPick = { ...pMeets, bettable: true, signal_status: 'BETTABLE', payout: { stake_cop: 500 } };
assert.deepEqual(
  { key: Logic.pickOperationalStatus(openEnabledPick, { trial: trialOpen, kEdge: 2 }).key, stake: Logic.pickOperationalStatus(openEnabledPick, { trial: trialOpen, kEdge: 2 }).stake_operational_cop },
  { key: 'enabled', stake: 500 }
);
assert.equal(Logic.pickOperationalStatus({ ...openEnabledPick, signal_status: 'PAPER_SIGNAL' }, { trial: trialOpen, kEdge: 2 }).key, 'blocked');
assert.equal(Logic.pickOperationalStatus({ ...openEnabledPick, needs_review: true, ev_pct: 1, edge_se_pct: 9, edge_p05_pct: -1 }, { trial: trialOpen, kEdge: 2 }).stake_operational_cop, 0);
assert.equal(Logic.pickOperationalStatus(openEnabledPick, { trial: trialClosed, kEdge: 2 }).key, 'diagnostic');
assert.equal(Logic.pickOperationalStatus({ ...pMeets, bettable: true, signal_status: 'BETTABLE', payout: { stake_cop: 0 } }, { trial: trialOpen, kEdge: 2 }).key, 'blocked');
assert.equal(Logic.simulationSizeText(pMeets), 'Tamaño teórico de simulación: 0,47 u · 0,94 % bankroll de referencia');
assert.equal(Logic.simulationSizeText(pNoise), 'Sin tamaño teórico de simulación');

const allCounts = Logic.countPickDimensions(qualityPicks, { trial: trialClosed, kEdge: 2 });
assert.deepEqual(allCounts, {
  total: 3,
  quality: { all: 3, meets: 1, noise: 1, review: 1 },
  operational: { all: 3, enabled: 0, diagnostic: 1, blocked: 2 },
  tiers: { A: 1, B: 1, C: 1 },
});
for (const [quality, expected] of [['meets', ['Kobe Sanders']], ['noise', ['Caris LeVert']], ['review', ['Review Player']]]) {
  const r = Logic.filterAndSortPicks(qualityPicks, { quality, operational: 'all', sort: 'model', trial: trialClosed, kEdge: 2 });
  assert.deepEqual(r.visible.map(p => p.player), expected);
  assert.deepEqual(r.tierCounts, { A: expected[0] === 'Kobe Sanders' ? 1 : 0, B: expected[0] === 'Caris LeVert' ? 1 : 0, C: expected[0] === 'Review Player' ? 1 : 0 });
}
const combined = Logic.filterAndSortPicks(qualityPicks, { quality: 'all', operational: 'blocked', sort: 'model', trial: trialClosed, kEdge: 2 });
assert.deepEqual(combined.visible.map(p => p.player), ['Caris LeVert', 'Review Player']);
assert.equal(Logic.filterAndSortPicks(qualityPicks, { quality: 'noise', operational: 'diagnostic', sort: 'model', trial: trialClosed, kEdge: 2 }).filteredTotal, 0);
assert.deepEqual(Logic.filterAndSortPicks(qualityPicks, { quality: 'all', operational: 'all', query: 'okc', sort: 'model', trial: trialClosed, kEdge: 2 }).visible.map(p => p.player), ['Review Player']);
assert.deepEqual(Logic.filterAndSortPicks(qualityPicks, { quality: 'all', operational: 'all', sort: 'model', trial: trialClosed, kEdge: 2 }).visible.map(p => p.player), ['Kobe Sanders', 'Caris LeVert', 'Review Player']);
assert.deepEqual(Logic.filterAndSortPicks(qualityPicks, { quality: 'all', operational: 'all', sort: 'alpha', trial: trialClosed, kEdge: 2 }).visible.map(p => p.player), ['Caris LeVert', 'Kobe Sanders', 'Review Player']);
assert.deepEqual(Logic.filterAndSortPicks(qualityPicks, { quality: 'all', operational: 'all', sort: 'ev_star', trial: trialClosed, kEdge: 2 }).visible.map(p => p.player), ['Caris LeVert', 'Kobe Sanders', 'Review Player']);
assert.deepEqual(Logic.filterAndSortPicks(qualityPicks, { quality: 'all', operational: 'all', sort: 'start_time', trial: trialClosed, kEdge: 2 }).visible.map(p => p.player), ['Kobe Sanders', 'Review Player', 'Caris LeVert']);
assert.deepEqual(Logic.filterAndSortPicks(qualityPicks, { quality: 'noise', operational: 'blocked', sort: 'alpha', trial: trialClosed, kEdge: 2 }).visible.map(p => p.player), ['Caris LeVert']);
for (const sortKey of ['model', 'alpha', 'ev_star', 'signal_noise', 'start_time']) {
  const note = Logic.pickSortNote(sortKey);
  assert.match(note, /no es probabilidad|no es resultado|no es garantía|No es garantía/i);
}
const filteredResult = Logic.filterAndSortPicks(qualityPicks, { quality: 'all', operational: 'all', sort: 'alpha', trial: trialClosed, kEdge: 2 });
assert.equal(filteredResult.sortLabel, 'Alpha (mayor primero)');
assert.equal(filteredResult.qualityLabel, 'Todas');
assert.equal(filteredResult.operationalLabel, 'Todas');
assert.equal(Logic.sanitizeDisplayText('✅ Descansado (sin B2B)'), 'Descansado (sin B2B)');
assert.equal(Logic.sanitizeDisplayText('⚠️ Equipo en B2B'), 'Equipo en B2B');
assert.equal(Logic.sanitizeDisplayText('Promedio 📈(en alza)'), 'Promedio (en alza)');

console.log('slate logic assertions passed');
