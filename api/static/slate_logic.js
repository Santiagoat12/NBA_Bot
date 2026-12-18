/*
 * Pure dashboard logic for Jornada counters, interpreted rules, Spanish
 * formatting and metric explanations. No DOM access: reusable from the
 * browser (window.SlateLogic) and Node tests (module.exports).
 */
(function (root) {
  const MISSING = 'No disponible';
  const MINUS = '\u2212'; // −
  const TIMES = '\u00d7'; // ×
  const DEFAULT_MAX_ODDS = 2.5;
  const DEFAULT_CORRELATION_PENALTY = 0.85;
  // Fixed model assumptions (models/hybrid_engine.py): B2B away 0.945 and
  // B2B home 0.965. They are model assumptions, not detected alerts.
  const DEFAULT_B2B_AWAY_FACTOR = 0.945;
  const DEFAULT_B2B_HOME_FACTOR = 0.965;

  function isMissing(value) {
    if (value === null || value === undefined) return true;
    if (typeof value === 'number') return !Number.isFinite(value);
    if (typeof value === 'string') return value.trim() === '';
    return false;
  }

  function toFiniteNumber(value) {
    if (isMissing(value)) return null;
    if (typeof value === 'boolean') return null;
    const number = Number(value);
    return Number.isFinite(number) ? number : null;
  }

  function formatPlainCount(value) {
    const number = toFiniteNumber(value);
    if (number === null) return MISSING;
    if (Number.isInteger(number)) return String(number);
    return formatDecimal(number, 2);
  }

  function pluralize(count, singular, plural) {
    const number = toFiniteNumber(count);
    const safe = number === null ? 0 : number;
    const word = Math.abs(safe) === 1 ? singular : (plural || singular + 's');
    return `${formatPlainCount(safe)} ${word}`;
  }

  function formatDecimal(value, decimals) {
    const number = toFiniteNumber(value);
    if (number === null) return MISSING;
    const digits = Number.isInteger(decimals) ? Math.max(0, Math.min(6, decimals)) : 2;
    const fixed = Math.abs(number).toFixed(digits);
    const sign = number < 0 ? MINUS : '';
    return sign + fixed.replace('.', ',');
  }

  function formatPercent(value, decimals) {
    const number = toFiniteNumber(value);
    if (number === null) return MISSING;
    return `${formatDecimal(number, decimals === undefined ? 1 : decimals)} %`;
  }

  function formatSignedPercent(value, decimals) {
    const number = toFiniteNumber(value);
    if (number === null) return MISSING;
    const digits = decimals === undefined ? 1 : decimals;
    const sign = number > 0 ? '+' : (number < 0 ? MINUS : '');
    return `${sign}${Math.abs(number).toFixed(digits).replace('.', ',')} %`;
  }

  function formatEvPct(value, decimals) {
    return formatSignedPercent(value, decimals === undefined ? 2 : decimals);
  }

  function formatScore(value, decimals) {
    return formatDecimal(value, decimals === undefined ? 4 : decimals);
  }

  function formatOdds(value) {
    const number = toFiniteNumber(value);
    if (number === null) return MISSING;
    const fixed = Math.abs(number).toFixed(3);
    const trimmed = fixed.endsWith('0') ? fixed.slice(0, -1) : fixed;
    const sign = number < 0 ? MINUS : '';
    return sign + trimmed.replace('.', ',');
  }

  function formatCount(value) {
    const number = toFiniteNumber(value);
    if (number === null) return MISSING;
    const rounded = Math.round(number);
    if (Math.abs(rounded) < 1000) return String(rounded);
    return rounded.toLocaleString('es-CO');
  }

  function formatInterval(low, high, decimals) {
    const lowNumber = toFiniteNumber(low);
    const highNumber = toFiniteNumber(high);
    if (lowNumber === null || highNumber === null) return MISSING;
    const digits = decimals === undefined ? 2 : decimals;
    return `[${formatSignedPercent(lowNumber, digits)}, ${formatSignedPercent(highNumber, digits)}]`;
  }

  function pickStatus(pick) {
    const p = pick && typeof pick === 'object' ? pick : {};
    const raw = !isMissing(p.signal_status) ? String(p.signal_status).trim().toUpperCase() : '';
    if (raw) return raw;
    const stake = toFiniteNumber(p.payout && p.payout.stake_cop);
    if (stake !== null && stake > 0) return 'BETTABLE';
    if (p.needs_review) return 'REVIEW_BLOCKED';
    return 'PAPER_SIGNAL';
  }

  function summarizeTierA(picks) {
    const list = Array.isArray(picks) ? picks : [];
    let total = 0;
    let bettable = 0;
    let paper = 0;
    let review = 0;
    for (const pick of list) {
      if (!pick || String(pick.tier || '').toUpperCase() !== 'A') continue;
      total += 1;
      const status = pickStatus(pick);
      if (status === 'BETTABLE') bettable += 1;
      else if (status === 'PAPER_SIGNAL') paper += 1;
      else if (status === 'REVIEW_BLOCKED') review += 1;
    }
    return { total, bettable, paper, review };
  }

  const DEFAULT_K_EDGE = 2.0;
  const PICK_QUALITY = Object.freeze({
    meets: Object.freeze({
      key: 'meets',
      label: 'Cumplen criterio cuantitativo',
      shortLabel: 'Cumplen criterio',
      description: 'Sin bloqueo de revisión: EV ≥ k×SE, intervalo bootstrap > 0 y contexto/mercado sin bloqueo forzado.',
    }),
    noise: Object.freeze({
      key: 'noise',
      label: 'Dentro del ruido',
      shortLabel: 'Dentro del ruido',
      description: 'Requiere revisión por ruido estadístico: EV < k×SE o intervalo bootstrap incluye 0 (puede sumar avisos de contexto).',
    }),
    review: Object.freeze({
      key: 'review',
      label: 'Requieren revisión',
      shortLabel: 'Requieren revisión',
      description: 'El EV supera k×SE y el intervalo no incluye 0, pero hay un bloqueo de contexto/mercado que exige revisión.',
    }),
  });
  const PICK_OPERATIONAL = Object.freeze({
    enabled: Object.freeze({ key: 'enabled', label: 'Habilitada para recomendación' }),
    diagnostic: Object.freeze({ key: 'diagnostic', label: 'Modo diagnóstico' }),
    blocked: Object.freeze({ key: 'blocked', label: 'Bloqueada para recomendación' }),
  });
  const PICK_SORT_LABELS = Object.freeze({
    model: 'Criterio del modelo (cumplen, luego Alpha)',
    alpha: 'Alpha (mayor primero)',
    ev_star: 'EV* contraído (mayor primero)',
    signal_noise: 'EV/SE (mayor primero)',
    start_time: 'Hora del partido (próximo primero)',
  });
  const PICK_OPERATIONAL_LABELS = Object.freeze({
    all: 'Todas',
    enabled: 'Recomendación habilitada',
    diagnostic: 'Modo diagnóstico',
    blocked: 'Bloqueada',
  });
  const PICK_QUALITY_LABELS = Object.freeze({
    all: 'Todas',
    meets: PICK_QUALITY.meets.shortLabel,
    noise: PICK_QUALITY.noise.shortLabel,
    review: PICK_QUALITY.review.shortLabel,
  });

  function validPickQuality(value) {
    const key = String(value || '').trim();
    return ['all', 'meets', 'noise', 'review'].includes(key) ? key : 'all';
  }

  function validPickOperational(value) {
    const key = String(value || '').trim();
    return ['all', 'enabled', 'diagnostic', 'blocked'].includes(key) ? key : 'all';
  }

  function validPickSort(value) {
    const key = String(value || '').trim();
    return Object.prototype.hasOwnProperty.call(PICK_SORT_LABELS, key) ? key : 'model';
  }

  function kEdgeFrom(value) {
    const raw = value && typeof value === 'object' ? value.kEdge ?? value.k_edge : value;
    const n = toFiniteNumber(raw);
    return n !== null && n > 0 ? n : DEFAULT_K_EDGE;
  }

  function pickHasNeedsReview(pick) {
    const p = pick && typeof pick === 'object' ? pick : {};
    if (typeof p.needs_review === 'boolean') return p.needs_review;
    if (typeof p.alpha_valid === 'boolean') return !p.alpha_valid;
    return pickStatus(p) === 'REVIEW_BLOCKED';
  }

  function pickQuality(pick, options) {
    const p = pick && typeof pick === 'object' ? pick : {};
    const kEdge = kEdgeFrom(options);
    if (!pickHasNeedsReview(p)) return { ...PICK_QUALITY.meets, noisy: false };
    const ev = toFiniteNumber(p.ev_pct);
    const se = toFiniteNumber(p.edge_se_pct);
    const p05 = toFiniteNumber(p.edge_p05_pct);
    const noisy = (ev !== null && se !== null && ev < kEdge * se) || (p05 !== null && p05 <= 0);
    return { ...(noisy ? PICK_QUALITY.noise : PICK_QUALITY.review), noisy };
  }

  function policyAllowsRecommendations(trial) {
    const t = trial && typeof trial === 'object' ? trial : {};
    if (t.paused === true || t.closed === true) return false;
    const exp = !isMissing(t.experimental_state) ? String(t.experimental_state).trim().toLowerCase() : '';
    if (exp) return exp === 'open';
    const raw = String(t.state || t.status || '').trim().toLowerCase();
    return raw === 'open' || raw === 'active';
  }

  function pickBlockedReason(pick, quality, options) {
    const p = pick && typeof pick === 'object' ? pick : {};
    const q = quality || pickQuality(p, options);
    const kEdge = kEdgeFrom(options);
    if (q.key === 'noise') {
      const ev = toFiniteNumber(p.ev_pct);
      const se = toFiniteNumber(p.edge_se_pct);
      const p05 = toFiniteNumber(p.edge_p05_pct);
      const causes = [];
      if (ev !== null && se !== null && ev < kEdge * se) {
        causes.push(`EV ${formatDecimal(ev, 2)} % < ${formatFixed(kEdge, 1)}×SE ${formatDecimal(se, 2)} %`);
      }
      if (p05 !== null && p05 <= 0) causes.push('el intervalo bootstrap incluye 0');
      const causeText = causes.length ? causes.join(' o ') : 'EV dentro del ruido estadístico';
      if (p.rotation_context && p.rotation_context.needs_review) {
        return `Dentro del ruido (${causeText}); además rotación/disponibilidad por revisar.`;
      }
      return `Dentro del ruido: ${causeText}.`;
    }
    if (q.key === 'review') {
      const reasons = [];
      if (p.rotation_context && p.rotation_context.needs_review) reasons.push('rotación/disponibilidad');
      if (p.market_style === 'one_sided') reasons.push('mercado unilateral sin cuota opuesta verificable');
      if (p.return_from_injury) reasons.push('regreso de lesión');
      return `Requiere revisión de contexto/mercado${reasons.length ? ': ' + reasons.join(', ') : ''}.`;
    }
    return 'No cumple el criterio cuantitativo.';
  }

  function formatFixed(value, digits) {
    const n = toFiniteNumber(value);
    if (n === null) return MISSING;
    return n.toFixed(digits).replace('.', ',');
  }

  function pickOperationalStatus(pick, options) {
    const p = pick && typeof pick === 'object' ? pick : {};
    const opts = options && typeof options === 'object' ? options : {};
    const quality = opts.quality || pickQuality(p, opts);
    const trial = opts.trial || opts.trialStatus || null;
    const policyOpen = policyAllowsRecommendations(trial);
    const baseStake = toFiniteNumber(p.payout && p.payout.stake_cop) ?? 0;
    const signal = String(p.signal_status || '').trim().toUpperCase();
    const enabled = policyOpen && quality.key === 'meets' && p.bettable === true && signal === 'BETTABLE' && baseStake > 0;
    if (enabled) {
      return {
        key: 'enabled',
        label: PICK_OPERATIONAL.enabled.label,
        reason: 'Cumple política, revisión y condiciones reales de ejecución.',
        stake_operational_cop: baseStake,
        policy_open: true,
        policy_paused: false,
        quality: quality.key,
      };
    }
    if (quality.key !== 'meets') {
      return {
        key: 'blocked',
        label: PICK_OPERATIONAL.blocked.label,
        reason: pickBlockedReason(p, quality, opts),
        stake_operational_cop: 0,
        policy_open: policyOpen,
        policy_paused: !policyOpen,
        quality: quality.key,
      };
    }
    if (!policyOpen) {
      return {
        key: 'diagnostic',
        label: PICK_OPERATIONAL.diagnostic.label,
        reason: 'La evaluación de 14 días aún no ha comenzado; recomendación pausada por política. Stake operativo 0 COP.',
        stake_operational_cop: 0,
        policy_open: false,
        policy_paused: true,
        quality: quality.key,
      };
    }
    const reasons = [];
    if (p.bettable !== true) reasons.push('bettable=false');
    if (signal !== 'BETTABLE') reasons.push(`signal_status=${signal || 'no registrado'}`);
    if (baseStake <= 0) reasons.push('monto operativo permitido 0 COP (superar un minimo COP no basta)');
    return {
      key: 'blocked',
      label: PICK_OPERATIONAL.blocked.label,
      reason: `No cumple condiciones reales de ejecución: ${reasons.join('; ')}.`,
      stake_operational_cop: 0,
      policy_open: true,
      policy_paused: false,
      quality: quality.key,
    };
  }

  function simulationSizeText(pick) {
    const p = pick && typeof pick === 'object' ? pick : {};
    const units = toFiniteNumber(p.units);
    const kelly = toFiniteNumber(p.kelly_pct);
    if (units === null || units <= 0) return 'Sin tamaño teórico de simulación';
    const pct = kelly !== null && kelly > 0 ? ` · ${formatDecimal(kelly, 2)} % bankroll de referencia` : '';
    return `Tamaño teórico de simulación: ${formatDecimal(units, 2)} u${pct}`;
  }

  function sanitizeDisplayText(value) {
    return String(value == null ? '' : value)
      .replace(/[\u{1F300}-\u{1FAFF}\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200D]/gu, '')
      .replace(/\s+/g, ' ')
      .trim();
  }

  function pickSortNote(sortKey) {
    const key = validPickSort(sortKey);
    if (key === 'model') return 'Orden: primero las que cumplen el criterio cuantitativo, luego dentro del ruido y al final las que requieren revisión; en empate, Alpha y EV* mayores. Es un criterio de revisión; no es probabilidad de acierto ni garantía.';
    if (key === 'alpha') return 'Orden: Alpha de mayor a menor. Alpha es un score heurístico 0–100 de criterios del modelo; no es probabilidad de acierto ni garantía.';
    if (key === 'ev_star') return 'Orden: EV* contraído (EV − 0,50 × SE) de mayor a menor; no es resultado confirmado ni garantía.';
    if (key === 'signal_noise') return 'Orden: relación EV/SE de mayor a menor (fuerza de señal frente al ruido); no es probabilidad de acierto ni garantía.';
    return 'Orden: hora de inicio del partido, próximo primero; empates por Alpha. No es garantía.';
  }

  function countPickDimensions(picks, options) {
    const list = Array.isArray(picks) ? picks : [];
    const opts = options && typeof options === 'object' ? options : {};
    const qualityCounts = { meets: 0, noise: 0, review: 0 };
    const operationalCounts = { enabled: 0, diagnostic: 0, blocked: 0 };
    const tierCounts = { A: 0, B: 0, C: 0 };
    for (const pick of list) {
      const q = pickQuality(pick, opts);
      const op = pickOperationalStatus(pick, { ...opts, quality: q });
      qualityCounts[q.key] += 1;
      operationalCounts[op.key] += 1;
      const tier = String((pick && pick.tier) || '').trim().toUpperCase();
      if (Object.prototype.hasOwnProperty.call(tierCounts, tier)) tierCounts[tier] += 1;
    }
    return {
      total: list.length,
      quality: { all: list.length, ...qualityCounts },
      operational: { all: list.length, ...operationalCounts },
      tiers: tierCounts,
    };
  }

  function tierCountsOf(picks) {
    const out = { A: 0, B: 0, C: 0 };
    for (const pick of (Array.isArray(picks) ? picks : [])) {
      const tier = String((pick && pick.tier) || '').trim().toUpperCase();
      if (Object.prototype.hasOwnProperty.call(out, tier)) out[tier] += 1;
    }
    return out;
  }

  function pickComparator(sortKey) {
    const key = validPickSort(sortKey);
    const rank = q => (q === 'meets' ? 0 : q === 'noise' ? 1 : q === 'review' ? 2 : 3);
    const num = (p, field) => toFiniteNumber(p && p[field]);
    const desc = (a, b, field) => (num(b, field) ?? -1e18) - (num(a, field) ?? -1e18);
    const alphaTie = (a, b) => desc(a, b, 'alpha_score') || desc(a, b, 'ev_shrunk_pct') || desc(a, b, 'ev_pct') || desc(a, b, 'est_prob_pct') || String(a.prediction_id || a.player || '').localeCompare(String(b.prediction_id || b.player || ''));
    return function compare(x, y) {
      const a = x.pick, b = y.pick;
      let diff = 0;
      if (key === 'model') {
        diff = rank(x.quality.key) - rank(y.quality.key);
        if (diff) return diff;
        return alphaTie(a, b) || x.idx - y.idx;
      }
      if (key === 'alpha') {
        return alphaTie(a, b) || x.idx - y.idx;
      }
      if (key === 'ev_star') {
        diff = desc(a, b, 'ev_shrunk_pct');
        if (diff) return diff;
        return alphaTie(a, b) || x.idx - y.idx;
      }
      if (key === 'signal_noise') {
        const za = (num(a, 'ev_pct') ?? 0) > 0 && (num(a, 'edge_se_pct') ?? 0) > 0 ? (num(a, 'ev_pct') ?? 0) / (num(a, 'edge_se_pct') ?? 1) : -1e18;
        const zb = (num(b, 'ev_pct') ?? 0) > 0 && (num(b, 'edge_se_pct') ?? 0) > 0 ? (num(b, 'ev_pct') ?? 0) / (num(b, 'edge_se_pct') ?? 1) : -1e18;
        diff = zb - za;
        if (diff) return diff;
        return alphaTie(a, b) || x.idx - y.idx;
      }
      if (key === 'start_time') {
        const ta = Date.parse(a.start_time || '');
        const tb = Date.parse(b.start_time || '');
        const va = Number.isFinite(ta) ? ta : Number.POSITIVE_INFINITY;
        const vb = Number.isFinite(tb) ? tb : Number.POSITIVE_INFINITY;
        if (va !== vb) return va - vb;
        return alphaTie(a, b) || x.idx - y.idx;
      }
      return x.idx - y.idx;
    };
  }

  function filterAndSortPicks(picks, options) {
    const list = Array.isArray(picks) ? picks : [];
    const opts = options && typeof options === 'object' ? options : {};
    const quality = validPickQuality(opts.quality);
    const operational = validPickOperational(opts.operational);
    const sort = validPickSort(opts.sort);
    const query = String(opts.query || '').trim().toLowerCase();
    const withMeta = list.map((pick, idx) => {
      const q = pickQuality(pick, opts);
      const op = pickOperationalStatus(pick, { ...opts, quality: q });
      return { pick, idx, quality: q, operational: op };
    });
    const counts = countPickDimensions(list, opts);
    const matchesQuery = p => {
      if (!query) return true;
      const hay = [p.selection, p.player, p.match_name, p.bookmaker, p.market, p.market_code, p.team, p.opponent, p.side]
        .filter(Boolean).join(' ').toLowerCase();
      return hay.includes(query);
    };
    const filtered = withMeta.filter(x => {
      if (quality !== 'all' && x.quality.key !== quality) return false;
      if (operational !== 'all' && x.operational.key !== operational) return false;
      if (!matchesQuery(x.pick)) return false;
      return true;
    });
    filtered.sort(pickComparator(sort));
    const visible = filtered.map(x => x.pick);
    return {
      visible,
      total: list.length,
      filteredTotal: visible.length,
      counts,
      tierCounts: tierCountsOf(visible),
      quality,
      operational,
      sort,
      qualityLabel: PICK_QUALITY_LABELS[quality],
      operationalLabel: PICK_OPERATIONAL_LABELS[operational],
      sortLabel: PICK_SORT_LABELS[sort],
      sortNote: pickSortNote(sort),
    };
  }

  function isB2BAlert(value) {
    // Missing, null, undefined, numeric, boolean and the explicit sentinel
    // 'none' are not alerts; only a non-empty string alert (b2b, 3in4, 4in6).
    if (typeof value !== 'string') return false;
    const normalized = value.trim().toLowerCase();
    return normalized !== '' && normalized !== 'none';
  }

  function countB2BAlerts(games) {
    const list = Array.isArray(games) ? games : [];
    let count = 0;
    for (const game of list) {
      if (!game) continue;
      if (isB2BAlert(game.home_b2b)) count += 1;
      if (isB2BAlert(game.away_b2b)) count += 1;
    }
    return count;
  }

  function summarizeParlays(input) {
    const options = input && typeof input === 'object' ? input : {};
    const enabled = options.parlaysEnabled === true;
    const rawEvaluable = Array.isArray(options.parlays) ? options.parlays.length : 0;
    const rawPaper = Array.isArray(options.paperParlays) ? options.paperParlays.length : 0;
    const evaluable = enabled ? rawEvaluable : 0;
    const paper = enabled ? rawPaper : 0;
    const statusText = enabled
      ? 'Combinadas habilitadas en configuración (ENABLE_PARLAYS = true).'
      : 'Combinadas deshabilitadas en configuración (ENABLE_PARLAYS = false): no se generan combinadas reales ni simulaciones en papel.';
    return {
      enabled,
      evaluable,
      paper,
      evaluableLabel: `Combinadas evaluables: ${formatCount(evaluable)}`,
      paperLabel: `Simulaciones en papel: ${formatCount(paper)}`,
      statusLabel: enabled ? 'Combinadas activas' : 'Combinadas desactivadas',
      statusTextVisible: enabled
        ? 'Las combinadas están activas: se muestran por separado las evaluables y las simulaciones en papel.'
        : 'Combinadas desactivadas: no se generan combinadas reales ni simulaciones en papel.',
      evaluableExplanation: 'Señales reales que cumplirían las reglas de combinada.',
      paperExplanation: 'Combinaciones simuladas solo con fines de estudio; no son recomendaciones reales.',
      technicalConfig: enabled ? 'ENABLE_PARLAYS = true' : 'ENABLE_PARLAYS = false',
      statusText,
      mappingNote: 'Combinadas evaluables = state.parlays (señales en evaluación); Simulaciones en papel = state.paperParlays (solo papel; nunca se mezclan).',
      visibleMappingNote: 'Las combinadas evaluables son señales reales en evaluación; las simulaciones en papel son solo estudio y nunca se mezclan.',
    };
  }

  const MONTHS_ES = ['ene', 'feb', 'mar', 'abr', 'may', 'jun', 'jul', 'ago', 'sep', 'oct', 'nov', 'dic'];

  function parseDateOnly(value) {
    const match = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(value || ''));
    if (!match) return null;
    return { year: Number(match[1]), month: Number(match[2]), day: Number(match[3]) };
  }

  function formatDateEs(parts) {
    if (!parts) return MISSING;
    return `${parts.day} ${MONTHS_ES[Math.max(0, Math.min(11, parts.month - 1))]} ${parts.year}`;
  }

  function formatDateSpan(startRaw, endRaw) {
    const start = parseDateOnly(startRaw);
    const end = parseDateOnly(endRaw || startRaw);
    if (!start && !end) return 'Sin fechas disponibles';
    if (!start || !end) return formatDateEs(start || end);
    if (start.year === end.year && start.month === end.month && start.day === end.day) {
      return formatDateEs(start);
    }
    if (start.year === end.year && start.month === end.month) {
      return `${start.day}–${end.day} ${MONTHS_ES[start.month - 1]} ${start.year}`;
    }
    if (start.year === end.year) {
      return `${start.day} ${MONTHS_ES[start.month - 1]} – ${end.day} ${MONTHS_ES[end.month - 1]} ${start.year}`;
    }
    return `${formatDateEs(start)} – ${formatDateEs(end)}`;
  }

  function summarizeSlateRange(games, serverRange) {
    const list = Array.isArray(games) ? games : [];
    let dates = [...new Set(list.map(g => String(g && g.date_co || '').slice(0, 10)).filter(Boolean))].sort();
    if (!dates.length && serverRange && Array.isArray(serverRange.distinct_dates)) {
      dates = [...new Set(serverRange.distinct_dates.filter(Boolean))].sort();
    }
    const start = dates[0] || (serverRange && serverRange.start) || null;
    const end = dates[dates.length - 1] || (serverRange && serverRange.end) || null;
    const single = dates.length === 1 || (!dates.length && serverRange && serverRange.is_single_day === true);
    return {
      days: dates.length,
      dates,
      start,
      end,
      isSingleDay: Boolean(single),
      label: single ? 'Partidos en Jornada' : 'Partidos próximos',
      rangeText: formatDateSpan(start, end),
    };
  }

  function summarizePropsFunnel(summary) {
    const s = summary && typeof summary === 'object' ? summary : null;
    const value = key => s ? toFiniteNumber(s[key]) : null;
    const received = value('received_props');
    const normalized = value('normalized_props');
    const liveExcluded = value('live_excluded');
    const pregameEligible = value('pregame_eligible');
    const pregameCandidates = value('pregame_candidates');
    const validTwoSided = value('valid_two_sided');
    const m0Calculable = value('m0_calculable');
    const hasSummary = s !== null && (received !== null || pregameEligible !== null || normalized !== null);
    const eligibleText = pregameEligible === null
      ? MISSING
      : `${formatCount(pregameEligible)} ${Math.abs(pregameEligible) === 1 ? 'prop prepartido elegible' : 'props prepartido elegibles'}`;
    return {
      hasSummary,
      received,
      normalized,
      liveExcluded,
      pregameCandidates,
      pregameEligible,
      validTwoSided,
      m0Calculable,
      mainValue: eligibleText,
      mainLabel: 'Props prepartido elegibles',
      receivedLabel: `Recibidos: ${formatCount(received)}`,
      liveExcludedLabel: `En vivo excluidos: ${formatCount(liveExcluded)}`,
      pregameEligibleLabel: `Prepartido elegibles: ${formatCount(pregameEligible)}`,
      twoSidedLabel: `Dos lados válidos: ${formatCount(validTwoSided)}`,
      m0Label: `M0 calculable: ${formatCount(m0Calculable)}`,
      note: hasSummary
        ? 'Solo los props prepartido con ambos lados, cuota y timestamp válidos alimentan M0.'
        : 'Sin resumen de props en el snapshot actual.',
    };
  }

  function summarizeAvailabilitySlate(summary, games) {
    const s = summary && typeof summary === 'object' ? summary : {};
    const reportTotal = toFiniteNumber(s.report_events_total);
    const reportEligible = toFiniteNumber(s.report_events_eligible);
    const reportExcluded = toFiniteNumber(s.report_events_excluded);
    const status = String(s.status || s.official_report_status || '');
    if (reportTotal === null || reportEligible === null) {
      return {
        available: false,
        text: 'Disponibilidad oficial: No disponible',
        detail: 'El reporte oficial de disponibilidad aún no está presente o no se pudo verificar.',
      };
    }
    const excludedTeams = s.excluded_teams && typeof s.excluded_teams === 'object'
      ? Object.keys(s.excluded_teams).sort()
      : [];
    const excludedKeys = s.report_excluded_event_keys && typeof s.report_excluded_event_keys === 'object'
      ? Object.keys(s.report_excluded_event_keys).sort()
      : [];
    const teamCounts = s.team_cells || {};
    const submitted = toFiniteNumber(teamCounts.submitted);
    const notSubmitted = toFiniteNumber(teamCounts.not_submitted);
    const hasNewUnits = s.team_event_records_total != null || s.events_total != null;
    if (hasNewUnits) {
      const eventsTotal = toFiniteNumber(s.events_total) ?? reportTotal;
      const eventsEligible = toFiniteNumber(s.events_eligible) ?? reportEligible;
      const recordsTotal = toFiniteNumber(s.team_event_records_total) ?? 0;
      const notSubRecords = toFiniteNumber(s.team_event_records_not_submitted) ?? 0;
      const noRecord = toFiniteNumber(s.team_event_records_no_record) ?? 0;
      const errorRecords = toFiniteNumber(s.team_event_records_error) ?? 0;
      const staleRecords = toFiniteNumber(s.team_event_records_stale) ?? 0;
      const submittedRecords = toFiniteNumber(s.team_event_records_submitted) ?? 0;
      const teamsUnique = toFiniteNumber(s.teams_unique_total);
      const teamsAllSubmitted = toFiniteNumber(s.teams_unique_all_records_submitted);
      const teamsAnyNotSubmitted = toFiniteNumber(s.teams_unique_with_any_not_submitted);
      const dr = s.date_range && typeof s.date_range === 'object' ? s.date_range : {};
      const fmtDate = (iso) => {
        try {
          const d = new Date(`${iso}T12:00:00Z`);
          return new Intl.DateTimeFormat('es-CO', { day: 'numeric', month: 'long', timeZone: 'UTC' }).format(d);
        } catch (_) { return iso; }
      };
      const range = dr.start && dr.end
        ? (dr.start === dr.end ? fmtDate(dr.start) : `${fmtDate(dr.start)} al ${fmtDate(dr.end)}`)
        : '';
      const parts = [];
      parts.push(`${formatCount(eventsEligible)} de ${formatCount(eventsTotal)} partidos con ambos equipos reportados`);
      if (notSubRecords > 0) {
        parts.push(`${formatCount(notSubRecords)} ${Math.abs(notSubRecords) === 1 ? 'registro equipo–partido' : 'registros equipo–partido'} sin envío confirmado${eventsTotal ? ` en ${formatCount(eventsTotal)} partidos` : ''}${range ? ` del ${range}` : ''}`);
      }
      if (noRecord > 0) parts.push(`${formatCount(noRecord)} ${Math.abs(noRecord) === 1 ? 'registro equipo–partido' : 'registros equipo–partido'} sin registro en el reporte oficial`);
      if (errorRecords > 0) parts.push(`${formatCount(errorRecords)} con error de fuente`);
      if (staleRecords > 0) parts.push(`${formatCount(staleRecords)} con dato obsoleto`);
      if (teamsUnique != null) parts.push(`${formatCount(teamsUnique)} equipos únicos`);
      const oppEvents = toFiniteNumber(s.current_opportunity_events_total);
      const oppEligible = toFiniteNumber(s.current_opportunity_events_eligible);
      if (oppEvents != null) parts.push(`oportunidades actuales: ${formatCount(oppEligible ?? 0)}/${formatCount(oppEvents)} eventos elegibles`);
      const detailParts = [
        `Cobertura del calendario: ${formatCount(eventsEligible)}/${formatCount(eventsTotal)} eventos elegibles`,
        `${formatCount(submittedRecords)}/${formatCount(recordsTotal)} registros equipo–partido enviados`,
        `${formatCount(notSubRecords)} sin envío confirmado`,
        `${formatCount(noRecord)} sin registro`,
        teamsUnique != null ? `${formatCount(teamsUnique)} equipos únicos (${formatCount(teamsAllSubmitted ?? 0)} con todos sus registros enviados${teamsAnyNotSubmitted ? `, ${formatCount(teamsAnyNotSubmitted)} con algún registro sin envío` : ''})` : null,
        oppEvents != null ? `oportunidades actuales: ${formatCount(oppEligible ?? 0)}/${formatCount(oppEvents)} eventos elegibles, ${formatCount(s.current_opportunity_team_event_records_submitted ?? 0)}/${formatCount(s.current_opportunity_team_event_records_total ?? 0)} registros enviados, ${formatCount(s.opportunities_eligible ?? 0)} props elegibles` : null,
        'R7: ausencia de reporte nunca equivale a jugador saludable; no es el umbral 98 % de resultados confirmados.'
      ].filter(Boolean);
      const teamsText = excludedTeams.length ? ` · Equipos con envío pendiente: ${excludedTeams.join(', ')}` : '';
      return {
        available: status === 'ok' || eventsEligible > 0,
        reportTotal: eventsTotal,
        reportEligible: eventsEligible,
        reportExcluded,
        excludedTeams,
        excludedKeys,
        text: `Disponibilidad oficial: ${parts.join(' · ')}${teamsText}`,
        detail: detailParts.join(' · '),
        unknownEvents: (Array.isArray(games) ? games : []).filter(g => g && g.availability_eligible === false).map(g => g.match_key),
      };
    }
    const eligibleText = `${formatCount(reportEligible)} de ${formatCount(reportTotal)} partidos con ambos equipos reportados`;
    const excludedText = reportExcluded > 0
      ? `${formatCount(reportExcluded)} ${Math.abs(reportExcluded) === 1 ? 'excluido' : 'excluidos'} por equipo sin reporte (R7)`
      : 'sin partidos excluidos por disponibilidad';
    const teamsText = excludedTeams.length ? ` · Equipos sin reporte: ${excludedTeams.join(', ')}` : '';
    const detail = `Equipos: ${formatCount(submitted)} reportados y ${formatCount(notSubmitted)} sin reporte en el reporte oficial.`;
    return {
      available: status === 'ok' || reportEligible > 0,
      reportTotal,
      reportEligible,
      reportExcluded,
      excludedTeams,
      excludedKeys,
      text: `Disponibilidad oficial: ${eligibleText} · ${excludedText}${teamsText}`,
      detail,
      unknownEvents: (Array.isArray(games) ? games : []).filter(g => g && g.availability_eligible === false).map(g => g.match_key),
    };
  }

  function ruleLabels(rulesInput, assumptionsInput) {
    const rules = rulesInput && typeof rulesInput === 'object' ? rulesInput : {};
    const assumptions = assumptionsInput && typeof assumptionsInput === 'object' ? assumptionsInput : {};
    const maxOddsValue = toFiniteNumber(rules.max_odds !== undefined ? rules.max_odds : rules.maxOdds);
    const correlationValue = toFiniteNumber(
      rules.correlation_penalty !== undefined ? rules.correlation_penalty : rules.correlationPenalty
    );
    const awayFactorValue = toFiniteNumber(
      assumptions.b2b_away_factor !== undefined ? assumptions.b2b_away_factor : assumptions.b2bAwayFactor
    );
    const homeFactorValue = toFiniteNumber(
      assumptions.b2b_home_factor !== undefined ? assumptions.b2b_home_factor : assumptions.b2bHomeFactor
    );
    const maxOdds = maxOddsValue === null ? DEFAULT_MAX_ODDS : maxOddsValue;
    const correlation = correlationValue === null ? DEFAULT_CORRELATION_PENALTY : correlationValue;
    const awayFactor = awayFactorValue === null ? DEFAULT_B2B_AWAY_FACTOR : awayFactorValue;
    const homeFactor = homeFactorValue === null ? DEFAULT_B2B_HOME_FACTOR : homeFactorValue;
    const awayPct = (awayFactor - 1) * 100;
    const homePct = (homeFactor - 1) * 100;
    const maxOddsText = formatDecimal(maxOdds, 2);
    const correlationText = formatDecimal(correlation, 2);
    const awayText = formatSignedPercent(awayPct, 1);
    const homeText = formatSignedPercent(homePct, 1);
    const enabled = rules.enabled === undefined ? false : !!rules.enabled;
    return {
      enabled,
      maxOdds: maxOddsText,
      correlation,
      correlationFactor: `${TIMES}${correlationText}`,
      maxOddsLabel: `Cuota máxima: ${maxOddsText}`,
      correlationLabel: `Factor supuesto de correlación: ${TIMES}${correlationText}`,
      correlationNote: 'Heurístico fijo no validado: reduce la probabilidad conjunta como supuesto conservador.',
      b2bAwayAdjustment: awayText,
      b2bHomeAdjustment: homeText,
      b2bModelLabel: `Ajuste supuesto del modelo: visitante ${awayText} · local ${homeText}`,
      b2bModelNote: 'Supuesto fijo del modelo de fatiga, distinto de las alertas B2B/3in4 detectadas en los datos de la jornada.',
      enabledLabel: enabled ? 'ENABLE_PARLAYS = true' : 'ENABLE_PARLAYS = false',
      enabledNote: enabled
        ? 'Las combinadas evaluables y las simulaciones en papel se generan por separado.'
        : 'No se generan combinadas reales ni simulaciones en papel con ENABLE_PARLAYS = false.',
    };
  }

  function metricAverage(items, field) {
    const list = Array.isArray(items) ? items : [];
    let sum = 0;
    let n = 0;
    let missing = 0;
    for (const item of list) {
      const value = toFiniteNumber(item && item[field]);
      if (value === null) missing += 1;
      else {
        sum += value;
        n += 1;
      }
    }
    return {
      mean: n > 0 ? sum / n : null,
      n,
      missing,
      total: list.length,
    };
  }

  function sampleSizeText(n, singular, plural) {
    const value = toFiniteNumber(n);
    if (value === null) return MISSING;
    return `n = ${pluralize(value, singular, plural)}`;
  }

  function metricExplanation(key, context) {
    const ctx = context && typeof context === 'object' ? context : {};
    const n = toFiniteNumber(ctx.n);
    const hits = toFiniteNumber(ctx.hits !== undefined ? ctx.hits : ctx.hits_l15);
    const games = toFiniteNumber(ctx.games !== undefined ? ctx.games : ctx.games_l15);
    const resolved = toFiniteNumber(ctx.resolved !== undefined ? ctx.resolved : ctx.n_resolved);
    const bootstrap = toFiniteNumber(ctx.bootstrap_samples);
    const common = { key };
    if (key === 'ev_star') {
      return {
        ...common,
        name: 'EV* (valor esperado contraído)',
        shortName: 'EV*',
        unit: 'Porcentaje (%) de EV sobre lo apostado',
        population: 'Picks del modelo incluidos en la muestra visible',
        sample: sampleSizeText(n, 'pick', 'picks'),
        explanation: 'Media del EV bruto contraída con z × SE. No es una probabilidad ni garantiza ganancia; un valor negativo no es ganancia.',
      };
    }
    if (key === 'wilson_lb') {
      let sample = MISSING;
      if (hits !== null && games !== null) sample = `n = ${hits}/${games} juegos que superaron la línea mostrada (histórico)`;
      else if (games !== null) sample = sampleSizeText(games, 'juego', 'juegos');
      return {
        ...common,
        name: 'Wilson LB (límite inferior de Wilson al 90 %)',
        shortName: 'Wilson LB',
        unit: 'Porcentaje (%) histórico sobre la línea mostrada',
        population: 'Juegos recientes L15 en que el jugador superó la línea mostrada (histórico retrospectivo, sin pushes; no son apuestas emitidas ni predicciones resueltas)',
        sample,
        explanation: 'Cota inferior del intervalo de confianza al 90 %. Penaliza muestras cortas y no es la probabilidad del modelo. Es un hit rate retrospectivo contra la línea actual, no un historial de apuestas ganadas ni resultados prospectivos.',
      };
    }
    if (key === 'interval') {
      return {
        ...common,
        name: 'Intervalo bootstrap 90 % (P05–P95)',
        shortName: 'Intervalo 90 %',
        unit: 'Porcentaje (%) de EV',
        population: 'Re-muestreo del margen del pick',
        sample: bootstrap === null ? MISSING : `B = ${pluralize(bootstrap, 'remuestra bootstrap', 'remuestras bootstrap')}`,
        explanation: 'Rango central del 90 % del EV estimado. Si el intervalo incluye 0, el signo del margen es incierto.',
      };
    }
    if (key === 'brier') {
      return {
        ...common,
        name: 'Brier Score',
        shortName: 'Brier',
        unit: 'Puntuación 0–1 (menor = mejor)',
        population: 'Predicciones con resultado confirmado (excluye pendientes)',
        sample: resolved === null ? MISSING : sampleSizeText(resolved, 'resultado resuelto', 'resultados resueltos'),
        explanation: 'Error cuadrático medio entre probabilidad y resultado binario. 0,25 equivale al azar en un evento equilibrado.',
      };
    }
    if (key === 'ece') {
      const bins = toFiniteNumber(ctx.bins);
      const binText = bins === null ? '' : ` en ${pluralize(bins, 'bin', 'bins')} de igual ancho`;
      return {
        ...common,
        name: 'ECE (Expected Calibration Error)',
        shortName: 'ECE',
        unit: 'Diferencia media de probabilidad (0–1; menor = mejor)',
        population: `Predicciones con resultado confirmado agrupadas${binText}`,
        sample: resolved === null ? MISSING : sampleSizeText(resolved, 'resultado resuelto', 'resultados resueltos'),
        explanation: 'Brecha media ponderada entre probabilidad predicha y frecuencia observada. Mide calibración, no acierto ni rentabilidad.',
      };
    }
    if (key === 'log_loss') {
      return {
        ...common,
        name: 'Log-Loss',
        shortName: 'Log-Loss',
        unit: 'Puntuación no negativa (menor = mejor)',
        population: 'Predicciones con resultado confirmado (excluye pendientes)',
        sample: resolved === null ? MISSING : sampleSizeText(resolved, 'resultado resuelto', 'resultados resueltos'),
        explanation: 'Pérdida logarítmica media; castiga con más fuerza las probabilidades seguras que resultan incorrectas.',
      };
    }
    return {
      ...common,
      name: String(key || 'Métrica'),
      shortName: String(key || 'Métrica'),
      unit: 'No disponible',
      population: 'No disponible',
      sample: MISSING,
      explanation: MISSING,
    };
  }

  const api = Object.freeze({
    MISSING,
    MINUS,
    TIMES,
    DEFAULT_MAX_ODDS,
    DEFAULT_CORRELATION_PENALTY,
    DEFAULT_B2B_AWAY_FACTOR,
    DEFAULT_B2B_HOME_FACTOR,
    isMissing,
    toFiniteNumber,
    pluralize,
    formatDecimal,
    formatPercent,
    formatSignedPercent,
    formatEvPct,
    formatScore,
    formatOdds,
    formatCount,
    formatInterval,
    pickStatus,
    summarizeTierA,
    DEFAULT_K_EDGE,
    PICK_QUALITY,
    PICK_OPERATIONAL,
    PICK_SORT_LABELS,
    PICK_QUALITY_LABELS,
    PICK_OPERATIONAL_LABELS,
    validPickQuality,
    validPickOperational,
    validPickSort,
    pickQuality,
    pickOperationalStatus,
    policyAllowsRecommendations,
    pickBlockedReason,
    simulationSizeText,
    sanitizeDisplayText,
    pickSortNote,
    countPickDimensions,
    tierCountsOf,
    filterAndSortPicks,
    isB2BAlert,
    countB2BAlerts,
    summarizeParlays,
    parlaySummary: summarizeParlays,
    summarizeSlateRange,
    summarizePropsFunnel,
    summarizeAvailabilitySlate,
    formatDateSpan,
    ruleLabels,
    metricAverage,
    metricExplanation,
  });
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.SlateLogic = api;
})(typeof window === 'undefined' ? globalThis : window);
