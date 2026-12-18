/* Fase 19: pure presentation model for automated per-market model selection.
   No decision logic lives here; it only turns the read-only API summary into
   short, explicit Spanish copy for the lab UI. Attention: no emojis. */
(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  root.MarketSelectionLogic = api;
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';

  const STATUS_META = {
    conservar_modelo_vigente: {
      label: 'Conservar modelo vigente', tone: 'cyan',
      plain: 'Se conserva el modelo actual; no hay evidencia suficiente para cambiarlo.',
    },
    candidato_superior_validacion_pendiente_confirmacion: {
      label: 'Candidato superior en validación; pendiente de confirmación', tone: 'amber',
      plain: 'Un candidato superó al vigente en validación, pero el bloque reservado aún no confirma. No se promociona.',
    },
    candidato_confirmado_evaluacion_reservada_elegible_promocion: {
      label: 'Candidato confirmado en evaluación reservada; elegible para promoción', tone: 'positive',
      plain: 'El candidato confirmó en el bloque reservado y queda elegible para una promoción separada. El modelo servido no cambia aquí.',
    },
    evidencia_insuficiente: {
      label: 'Evidencia insuficiente', tone: 'neutral',
      plain: 'No hay resultados R8 verificados suficientes para decidir con este procedimiento; se conserva el modelo vigente.',
    },
    comparacion_invalida_calidad_linaje: {
      label: 'Comparación inválida por calidad o linaje', tone: 'red',
      plain: 'La comparación no es válida por calidad o linaje de los datos; se conserva el modelo vigente.',
    },
    sin_evaluacion_ejecutada: {
      label: 'Sin evaluación ejecutada todavía', tone: 'neutral',
      plain: 'Aún no hay evaluación guardada. Ejecuta la evaluación para comparar el modelo vigente sobre datos reales y resultados R8 verificados.',
    },
  };

  const CANDIDATE_ES = {
    served: 'Modelo vigente',
    m0: 'M0 · mercado sin margen (referencia)',
    current_stat: 'Componente estadístico del vigente',
    poisson: 'Poisson + mezcla de mercado',
    negative_binomial: 'Binomial negativa + mezcla de mercado',
    normal: 'Normal truncada + mezcla de mercado',
    gamma_poisson: 'Gamma-Poisson + mezcla de mercado',
    platt: 'Calibración Platt de la probabilidad final',
    m0_reference: 'M0 · mercado sin margen (referencia)',
  };

  const DIST_NAMES = {
    poisson: 'Poisson',
    negative_binomial: 'Binomial negativa',
    normal: 'Normal truncada',
    gamma_poisson: 'Gamma-Poisson',
    platt: 'Calibración Platt',
  };

  function esc(v) {
    return String(v == null ? '' : v)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  function statusMeta(code) {
    return STATUS_META[code] || {
      label: 'Estado desconocido', tone: 'neutral',
      plain: 'La evaluación no devolvió un estado reconocible; se conserva el modelo vigente.',
    };
  }

  function formatUtc(iso) {
    if (!iso) return 'Sin fecha';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso);
    const months = ['ene', 'feb', 'mar', 'abr', 'may', 'jun', 'jul', 'ago', 'sep', 'oct', 'nov', 'dic'];
    const pad = n => String(n).padStart(2, '0');
    return `${d.getUTCDate()} ${months[d.getUTCMonth()]} ${d.getUTCFullYear()}, ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())} UTC`;
  }

  function fmt(value, digits = 4) {
    if (value == null || !Number.isFinite(Number(value))) return '—';
    return Number(value).toFixed(digits);
  }

  function fmtPct(value, digits = 1) {
    if (value == null || !Number.isFinite(Number(value))) return '—';
    return `${Number(value).toFixed(digits)} %`;
  }

  function candidateLabel(id) {
    return CANDIDATE_ES[id] || String(id || 'Candidato');
  }

  function alternativesFor(marketSummary, catalogMarket) {
    const challengers = Array.isArray(marketSummary?.candidates_challengers)
      ? marketSummary.candidates_challengers
      : (Array.isArray(marketSummary?.candidates_evaluated) ? marketSummary.candidates_evaluated : []);
    const aliases = marketSummary?.aliases || {};
    const alternatives = [];
    for (const id of challengers) {
      if (Object.prototype.hasOwnProperty.call(aliases, id)) continue;
      alternatives.push(DIST_NAMES[id] || candidateLabel(id));
    }
    const aliasNotes = Object.entries(aliases).filter(([, reason]) => !!reason).map(([id, reason]) => {
      const nice = DIST_NAMES[id] || id;
      if (String(reason).indexOf('identico_al_vigente') === 0) {
        return `${nice} no se evalúa como candidato separado porque es la misma distribución del modelo vigente en este mercado.`;
      }
      return `${nice}: ${reason}.`;
    });
    return {
      list: alternatives,
      text: alternatives.length ? alternatives.join(', ') + ' y M0 como referencia' : 'Sin alternativas disponibles todavía',
      aliasNotes,
      aliasText: aliasNotes.join(' '),
    };
  }

  function marketsFromCatalog(servedModels, summary) {
    const catalogMarkets = (servedModels && servedModels.markets) || {};
    if (summary && Array.isArray(summary.markets) && summary.markets.length) return summary.markets;
    return Object.keys(catalogMarkets).map(code => ({
      market: code,
      label: catalogMarkets[code].label,
      served_model: {
        label: catalogMarkets[code].distribution_label,
        primary_family: catalogMarkets[code].primary_family,
        short: catalogMarkets[code].distribution_label,
      },
      decision: {
        status: 'sin_evaluacion_ejecutada',
        status_label: 'Sin evaluación ejecutada todavía',
        summary: 'Aún no hay una evaluación automática guardada. Ejecuta la evaluación para comparar el modelo vigente con alternativas sobre datos reales y resultados R8 verificados.',
        missing: ['Ejecutar la evaluación de selección por mercado.'],
        what_next: ['Pulsa Ejecutar evaluación; el resultado se guardará localmente sin cambiar pesos ni trial.'],
      },
      candidates_challengers: ['poisson', 'negative_binomial', 'normal', 'gamma_poisson', 'platt'],
      aliases: catalogMarkets[code].primary_family === 'truncated_normal'
        ? { normal: 'identico_al_vigente:truncated_normal' }
        : (catalogMarkets[code].primary_family === 'gamma_poisson' ? { gamma_poisson: 'identico_al_vigente:gamma_poisson' } : {}),
      eligibility: {},
      has_metrics: false,
    }));
  }

  function evidenceSentence(m, status) {
    const elig = m.eligibility || {};
    const dec = m.decision || {};
    if (status === 'evidencia_insuficiente') {
      const rows = elig.base_eligible_rows || 0;
      const pending = elig.pending_rows || 0;
      const resolved = elig.resolved_rows || 0;
      const days = Array.isArray(m.time_cuts?.all_days) ? m.time_cuts.all_days.length : 0;
      const parts = [];
      if ((elig.rows_seen_for_market || 0) > rows) {
        parts.push(`${elig.rows_seen_for_market} filas del modelo vigente revisadas; ${rows} cumplen mercado de dos lados, linaje y emisión prepartido`);
      } else {
        parts.push(`${rows} filas elegibles en ${days} jornada(s)`);
      }
      parts.push(`${resolved} con resultado R8 verificado y ${pending} pendientes`);
      if (m.aliases && Object.keys(m.aliases).length) {
        parts.push('las familias idénticas al vigente no se cuentan dos veces');
      }
      return `Sin evidencia de mejora demostrable todavía: ${parts.join('; ')}.`;
    }
    if (status === 'comparacion_invalida_calidad_linaje') {
      return 'No hay evidencia utilizable: la comparación es inválida por linaje o integridad de los datos congelados.';
    }
    if (status === 'conservar_modelo_vigente') {
      const compared = (m.candidates_evaluated || []).map(candidateLabel).join(', ') || 'las alternativas configuradas';
      return `Comparación válida en validación frente a ${compared}; ninguna alternativa superó al vigente con la regla preregistrada. No hay evidencia de mejora.`;
    }
    if (status === 'candidato_superior_validacion_pendiente_confirmacion') {
      return `Hay evidencia inicial de mejora en validación para ${candidateLabel(dec.candidate_id)}; el holdout reservado aún no confirma, por lo que no se promociona.`;
    }
    if (status === 'candidato_confirmado_evaluacion_reservada_elegible_promocion') {
      return `Evidencia confirmada favorable en el holdout reservado para ${candidateLabel(dec.candidate_id)}: mejor Brier ajustado sin degradar Log Loss ni ECE. La promoción es un paso separado; no implica rentabilidad garantizada.`;
    }
    return dec.summary || statusMeta(status).plain;
  }

  function missingText(m, status) {
    const dec = m.decision || {};
    const missing = Array.isArray(dec.missing) ? dec.missing.filter(Boolean) : [];
    const whatNext = Array.isArray(dec.what_next) ? dec.what_next.filter(Boolean) : [];
    if (status === 'candidato_confirmado_evaluacion_reservada_elegible_promocion') {
      return (whatNext[0] || 'Revisión explícita del operador y ciclo de experimento separado antes de cualquier promoción.');
    }
    if (missing.length) return missing.join(' ');
    if (whatNext.length) return whatNext[0];
    return 'No falta nada para esta decisión; el siguiente cambio de modelo requiere un flujo de promoción separado.';
  }

  function validationRows(m) {
    const candidates = m.validation_candidates || (m.eligibility && m.eligibility.validation_candidates) || {};
    const rows = [];
    for (const [id, block] of Object.entries(candidates)) {
      const met = block.metrics || {};
      const diff = block.paired_differences || {};
      const brier = diff.brier_difference || {};
      const ll = diff.log_loss_difference || {};
      const ci = brier.ci || {};
      const ci95 = ci['0.950000'] || ci['0.95'] || (Object.values(ci)[0] || null);
      const eligBlock = block.selection_eligibility || {};
      rows.push({
        id,
        label: block.label || candidateLabel(id),
        paired_n: block.paired_n || 0,
        coverage_pct: block.coverage_pct,
        brier: met.brier_score,
        log_loss: met.log_loss,
        ece: met.ece,
        brier_diff: brier.mean,
        brier_ci: ci95,
        log_loss_diff: ll.mean,
        eligible: !!eligBlock.eligible_for_holdout,
        reasons: eligBlock.reasons || [],
      });
    }
    return rows;
  }

  function componentRows(m) {
    const comp = m.market_component || {};
    const blocks = comp.component_metrics_validation || {};
    const out = [];
    for (const key of ['served', 'current_stat', 'm0']) {
      const met = blocks[key];
      if (!met) continue;
      out.push({
        key,
        label: CANDIDATE_ES[key] || key,
        n: met.n, brier: met.brier_score, log_loss: met.log_loss, ece: met.ece,
        mean_probability: met.mean_probability, observed_rate: met.observed_rate,
      });
    }
    return out;
  }

  function buildViewModel(data) {
    const job = data?.job || {};
    const summary = data?.summary || null;
    const servedModels = data?.served_models || {};
    const policy = data?.policy || {};
    const hasArtifact = !!(data?.artifact_available && summary);
    const matchesCurrent = data?.artifact_matches_current_model !== false;
    const marketList = marketsFromCatalog(servedModels, summary);
    const markets = marketList.map(m => {
      const dec = m.decision || {};
      const status = dec.status || 'evidencia_insuficiente';
      const meta = statusMeta(status);
      const alternatives = alternativesFor(m, servedModels.markets?.[m.market]);
      const elig = m.eligibility || {};
      return {
        market: m.market,
        label: m.label || m.market,
        status,
        statusLabel: meta.label,
        tone: meta.tone,
        servedToday: m.served_model?.label || servedModels.markets?.[m.market]?.distribution_label || 'Modelo vigente',
        servedShort: m.served_model?.short || m.served_model?.label || '',
        alternativesText: alternatives.text,
        aliasText: alternatives.aliasText,
        evidenceText: evidenceSentence(m, status),
        decisionText: dec.summary ? `${meta.label}: ${dec.summary}` : `${meta.label}. ${meta.plain}`,
        plainDecision: meta.plain,
        whatNextText: missingText(m, status),
        candidateLabel: dec.candidate_id ? candidateLabel(dec.candidate_id) : null,
        eligibility: elig,
        splits: m.splits || {},
        holdoutState: m.holdout_state || {},
        hasMetrics: !!(m.has_metrics || Object.keys(m.validation_candidates || {}).length),
        validationRows: validationRows(m),
        componentRows: componentRows(m),
        projectionMetrics: m.projection_metrics || {},
        calibration: m.calibration || {},
        promotion: m.promotion_proposal || dec.promotion_proposal || { status: 'none', eligible: false },
        lineSource: m.line_source || 'real_market_lines_recorded_at_issue',
        syntheticUsed: !!m.synthetic_lines_used_in_decision,
        raw: m,
      };
    });
    const coverageRows = [];
    if (summary && summary.coverage_by_market) {
      const preferred = marketList.map(m => m.market).concat(Object.keys(summary.coverage_by_market));
      const seen = new Set();
      for (const code of preferred) {
        if (seen.has(code)) continue;
        seen.add(code);
        const c = summary.coverage_by_market[code];
        if (!c) continue;
        coverageRows.push({
          market: code,
          label: c.label || code,
          canonical_opportunities: c.canonical_opportunities ?? 0,
          m0_two_way_valid_opportunities: c.m0_two_way_valid_opportunities ?? 0,
          confirmed_r8_results: c.confirmed_r8_results ?? 0,
          pending_results: c.pending_results ?? 0,
          excluded_opportunities_total: c.excluded_opportunities_total ?? 0,
          base_eligible_matches: c.base_eligible_matches ?? 0,
          base_eligible_match_days: c.base_eligible_match_days ?? 0,
          raw_rows_matching_served_fingerprint: c.raw_rows_matching_served_fingerprint ?? 0,
          invalidated_rows: c.invalidated_rows ?? 0,
          duplicate_canonical_excluded_rows: c.duplicate_canonical_excluded_rows ?? 0,
          m0_excluded_one_sided_or_unavailable: c.m0_excluded_one_sided_or_unavailable ?? 0,
          unverified_results_excluded: c.unverified_results_excluded ?? 0,
          lineage_excluded_opportunities: c.lineage_excluded_opportunities ?? 0,
          raw: c,
        });
      }
    }
    const sourceDb = summary?.source_database || {};
    const copyLabel = sourceDb.is_consistent_copy ? 'copia consistente, solo lectura' : 'solo lectura';
    let metaLine = 'Sin evaluación ejecutada todavía.';
    if (hasArtifact) {
      const di = summary.dataset_identity || {};
      metaLine = `Evaluación: ${formatUtc(summary.generated_at_utc)} · Datos: ${(sourceDb.db_filename || 'base local')} (${copyLabel}) · ${di.decision_candidate_rows != null ? di.decision_candidate_rows : '—'} filas candidatas · Política ${summary.policy_version || policy.policy_version || '—'}`;
    } else if (job.running) {
      metaLine = 'Evaluación en curso; los resultados aparecerán al terminar.';
    }
    return {
      hasArtifact,
      matchesCurrent,
      job,
      metaLine,
      runId: summary?.run_id || data?.artifact_run_id || null,
      policyVersion: summary?.policy_version || data?.policy_version || policy?.policy_version || null,
      policyDefinitionSha: summary?.policy_definition_sha256 || null,
      servedFingerprint: summary?.served_model_fingerprint || null,
      datasetDigest: summary?.dataset_identity?.dataset_digest || null,
      coverageRows,
      coverageDefinitions: summary?.coverage_definitions || null,
      priorHoldoutConsultations: summary?.prior_holdout_consultations || null,
      sourceCopy: summary?.source_copy || null,
      markets,
      syntheticLinesUsed: !!(summary && summary.synthetic_lines_used_in_decision),
      lineSourceText: 'Criterio de decisión solo con líneas y cuotas reales registradas al emitir; las líneas sintéticas .5 quedan fuera de la decisión.',
      methodologyDetails: {
        primary: policy.primary_metric || '',
        safety: policy.safety_metrics || [],
        dependence: policy.dependence || '',
        multiplicity: policy.multiplicity_control || '',
        sufficiency: policy.sufficiency || '',
        degradation: policy.degradation_policy || '',
        probabilitySpace: policy.probability_space || 'conditional_on_no_push',
        pushPolicy: policy.push_policy || '',
        promotion: policy.promotion?.requires || [],
        lineSources: policy.line_sources?.synthetic_lines_note || '',
      },
      servedCatalog: servedModels,
      rawSummary: summary,
    };
  }

  function renderProjectionBlock(pm) {
    const train = pm.train || {};
    const val = pm.val || {};
    const hold = pm.holdout || {};
    const row = (name, x) => `<tr><td>${esc(name)}</td><td class="mono">${x.n ?? 0}</td><td class="mono">${fmt(x.mae, 2)}</td><td class="mono">${fmt(x.rmse, 2)}</td><td class="mono">${fmt(x.bias, 2)}</td><td class="mono">${x.interval_coverage?.coverage_pct != null ? fmtPct(x.interval_coverage.coverage_pct) : '—'}</td></tr>`;
    return `<p class="xs muted">Calidad de la proyección deportiva (compartida por las distribuciones; mide error de la proyección, no acierto de apuestas). Intervalo P05–P95 aproximado con proyección ± 1,645·std congelado; no es un intervalo almacenado del modelo.</p>
      <div class="table-wrap" tabindex="0" role="region" aria-label="Métricas de proyección por bloque"><table><thead><tr><th>Bloque</th><th>n</th><th>MAE</th><th>RMSE</th><th>Sesgo</th><th>Cobertura 90% aprox.</th></tr></thead><tbody>
      ${row('Train', train)}${row('Validación', val)}${row('Holdout', hold)}
      </tbody></table></div>`;
  }

  function renderValidationTable(rows) {
    if (!rows || !rows.length) return '<p class="xs muted">Sin resultados R8 verificados suficientes para calcular métricas de candidatos. No hay evidencia de mejora que reportar.</p>';
    const body = rows.map(r => {
      const ci = Array.isArray(r.brier_ci) ? `[${fmt(r.brier_ci[0])}, ${fmt(r.brier_ci[1])}]` : '—';
      const state = r.eligible ? 'Supera validación; pasa a holdout' : 'No supera validación';
      return `<tr><td><b>${esc(r.label)}</b></td><td class="mono">${r.paired_n}${r.coverage_pct != null ? ` (${fmtPct(r.coverage_pct)})` : ''}</td><td class="mono">${fmt(r.brier)}</td><td class="mono">${fmt(r.log_loss)}</td><td class="mono">${fmt(r.ece)}</td><td class="mono">${fmt(r.brier_diff)}</td><td class="mono">${esc(ci)}</td><td>${esc(state)}</td></tr>`;
    }).join('');
    return `<p class="xs muted">Métricas de validación sobre probabilidades condicionales a no-push (WON=1, LOST=0; VOID excluido de Brier/LogLoss). Δ Brier = candidato − vigente; negativo favorece al candidato; IC 95% bootstrap agrupado por partido. El holdout no se usa para seleccionar.</p>
      <div class="table-wrap" tabindex="0" role="region" aria-label="Comparación de candidatos en validación"><table><thead><tr><th>Candidato</th><th>n emparejado</th><th>Brier</th><th>Log Loss</th><th>ECE</th><th>Δ Brier</th><th>IC 95% Δ Brier</th><th>Lectura</th></tr></thead><tbody>${body}</tbody></table></div>`;
  }

  function renderComponentTable(rows) {
    if (!rows || !rows.length) return '';
    const body = rows.map(r => `<tr><td>${esc(r.label)}</td><td class="mono">${r.n ?? 0}</td><td class="mono">${fmt(r.brier)}</td><td class="mono">${fmt(r.log_loss)}</td><td class="mono">${fmt(r.ece)}</td><td class="mono">${fmt(r.mean_probability)}</td><td class="mono">${fmt(r.observed_rate)}</td></tr>`).join('');
    return `<p class="xs muted">Separación de componentes: componente estadístico del vigente vs mercado sin margen M0 vs probabilidad final. Sirve para no atribuir al modelo deportivo una mejora que procede del propio mercado.</p>
      <div class="table-wrap" tabindex="0" role="region" aria-label="Comparación de componentes de probabilidad"><table><thead><tr><th>Componente</th><th>n</th><th>Brier</th><th>Log Loss</th><th>ECE</th><th>Prob. media</th><th>Tasa observada</th></tr></thead><tbody>${body}</tbody></table></div>`;
  }

  function renderMarketCard(vm) {
    const m = vm;
    const rows = vm.validationRows.map(r => `<tr><td><b>${esc(r.label)}</b></td><td class="mono">${r.paired_n}${r.coverage_pct != null ? ` (${fmtPct(r.coverage_pct)})` : ''}</td><td class="mono">${fmt(r.brier)}</td><td class="mono">${fmt(r.log_loss)}</td><td class="mono">${fmt(r.ece)}</td><td class="mono">${fmt(r.brier_diff)}</td><td class="mono">${Array.isArray(r.brier_ci) ? `[${fmt(r.brier_ci[0])}, ${fmt(r.brier_ci[1])}]` : '—'}</td><td>${r.eligible ? 'Supera validación; pasa a holdout' : 'No supera validación'}</td></tr>`).join('');
    const validationTable = vm.validationRows.length
      ? `<p class="xs muted">Métricas de validación con probabilidad condicional a no-push (WON=1, LOST=0; VOID excluido de Brier/LogLoss). Δ Brier = candidato − vigente; negativo favorece al candidato; IC 95% bootstrap agrupado por partido. El holdout no se usa para seleccionar.</p>
         <div class="table-wrap" tabindex="0" role="region" aria-label="Comparación de candidatos en validación"><table><thead><tr><th>Candidato</th><th>n emparejado</th><th>Brier</th><th>Log Loss</th><th>ECE</th><th>Δ Brier</th><th>IC 95% Δ Brier</th><th>Lectura</th></tr></thead><tbody>${rows}</tbody></table></div>`
      : '<p class="xs muted">Sin resultados R8 verificados suficientes para calcular métricas de candidatos. No hay una tabla inventada ni evidencia de mejora.</p>';
    const components = vm.componentRows.length
      ? `<p class="xs muted">Componentes: modelo estadístico del vigente vs mercado sin margen M0 vs probabilidad final (misma población de validación). Así se distingue el aporte del modelo del aporte del precio de mercado.</p>
         <div class="table-wrap" tabindex="0" role="region" aria-label="Comparación de componentes de probabilidad"><table><thead><tr><th>Componente</th><th>n</th><th>Brier</th><th>Log Loss</th><th>ECE</th><th>Prob. media</th><th>Tasa observada</th></tr></thead><tbody>${vm.componentRows.map(r => `<tr><td>${esc(r.label)}</td><td class="mono">${r.n ?? 0}</td><td class="mono">${fmt(r.brier)}</td><td class="mono">${fmt(r.log_loss)}</td><td class="mono">${fmt(r.ece)}</td><td class="mono">${fmt(r.mean_probability)}</td><td class="mono">${fmt(r.observed_rate)}</td></tr>`).join('')}</tbody></table></div>`
      : '';
    const split = vm.splits || {};
    const splitText = ['train', 'val', 'holdout'].map(k => {
      const s = split[k] || {};
      const days = Array.isArray(s.days) && s.days.length ? `${s.days[0]} → ${s.days[s.days.length - 1]}` : 'sin fechas';
      return `<li><b>${k === 'train' ? 'Train' : k === 'val' ? 'Validación' : 'Holdout'}</b>: ${s.rows ?? 0} filas, ${s.resolved_rows ?? 0} resueltas R8, ${s.resolved_match_clusters ?? 0} partidos · ${esc(days)}</li>`;
    }).join('');
    const elig = vm.eligibility || {};
    const hold = vm.holdoutState || {};
    const aliasLine = vm.aliasText ? `<p class="xs muted">${esc(vm.aliasText)}</p>` : '';
    const promotionNote = vm.promotion && vm.promotion.status !== 'none'
      ? `<p class="xs muted">Propuesta local: ${esc(vm.promotion.status)} · ${esc(vm.promotion.proposal_id || '')}. No cambia pesos ni modelo servido.</p>` : '';
    return `<article class="market-choice-card" data-market="${esc(vm.market)}" data-status="${esc(vm.status)}">
      <div class="market-choice-head">
        <div>
          <h3>${esc(vm.label)}</h3>
          <p class="market-served-today"><span class="market-kicker">Modelo que usa hoy</span> ${esc(vm.servedToday)}</p>
        </div>
        <span class="pill decision-pill decision-${esc(vm.tone)}" data-decision-status="${esc(vm.status)}">${esc(vm.statusLabel)}</span>
      </div>
      <div class="market-choice-grid">
        <div class="market-choice-row"><span class="market-kicker">Alternativas evaluadas</span><span>${esc(vm.alternativesText)}</span></div>
        <div class="market-choice-row"><span class="market-kicker">Evidencia de mejora</span><span>${esc(vm.evidenceText)}</span></div>
        <div class="market-choice-row"><span class="market-kicker">Decisión del sistema</span><span>${esc(vm.decisionText)}</span></div>
        <div class="market-choice-row"><span class="market-kicker">Qué falta para el siguiente paso</span><span>${esc(vm.whatNextText)}</span></div>
      </div>
      ${aliasLine}
      ${promotionNote}
      <details class="tech-details market-choice-details">
        <summary>Ver métricas, candidatos y metodología de ${esc(vm.label)}</summary>
        <div class="market-choice-details-body">
          <p class="xs muted">Cobertura del mercado: oportunidades canónicas ${vm.raw?.coverage?.canonical_opportunities ?? '—'} · M0 de dos lados ${vm.raw?.coverage?.m0_two_way_valid_opportunities ?? '—'} · R8 confirmados ${vm.raw?.coverage?.confirmed_r8_results ?? '—'} · pendientes ${vm.raw?.coverage?.pending_results ?? '—'} · excluidas ${vm.raw?.coverage?.excluded_opportunities_total ?? '—'} · partidos ${vm.raw?.coverage?.base_eligible_matches ?? '—'} · jornadas ${vm.raw?.coverage?.base_eligible_match_days ?? '—'}.</p>
          <p class="xs muted">Filas revisadas: ${elig.rows_seen_for_market ?? 0} · elegibles con M0 de dos lados/linaje/emisión: ${elig.base_eligible_rows ?? 0} · resueltas R8: ${elig.resolved_rows ?? 0} · pendientes: ${elig.pending_rows ?? 0} · push/VOID: ${elig.push_void_rows ?? 0} · holdout consultado: ${hold.consulted ? 'sí' : 'no'}${hold.reused_archived_result ? ' (resultado archivado reutilizado)' : ''}.</p>
          <ul class="xs muted">${splitText}</ul>
          <h4>Calidad de probabilidad (validación)</h4>
          ${validationTable}
          <h4>Componentes frente al mercado</h4>
          ${components || '<p class="xs muted">Sin componentes calculables sin resultados emparejados.</p>'}
          <h4>Calidad de la proyección deportiva</h4>
          ${renderProjectionBlock(vm.projectionMetrics || {})}
          <p class="xs muted"><b>Origen de líneas:</b> ${esc(vm.lineSource === 'real_market_lines_recorded_at_issue' ? 'líneas y cuotas reales registradas al emitir; las líneas sintéticas .5 no entran en la decisión.' : vm.lineSource)}</p>
          <p class="xs muted"><b>Política:</b> Brier pareado primario, Log Loss/ECE como seguridad, IC bootstrap agrupado por partido y Bonferroni entre mercados en holdout. Probabilidad condicional a no-push; push/VOID fuera de Brier/LogLoss. Sin ROI ni hit rate en la decisión.</p>
        </div>
      </details>
    </article>`;
  }

  function renderCoverageBlock(vm) {
    const rows = vm.coverageRows || [];
    if (!rows.length) return '';
    const body = rows.map(r => `<tr data-coverage-market="${esc(r.market)}">
      <td><b>${esc(r.label)}</b></td>
      <td class="mono">${r.canonical_opportunities}</td>
      <td class="mono">${r.m0_two_way_valid_opportunities}</td>
      <td class="mono">${r.confirmed_r8_results}</td>
      <td class="mono">${r.pending_results}</td>
      <td class="mono">${r.excluded_opportunities_total}</td>
      <td class="mono">${r.base_eligible_matches}</td>
      <td class="mono">${r.base_eligible_match_days}</td>
    </tr>`).join('');
    const rawRows = rows.reduce((acc, r) => acc + (r.raw_rows_matching_served_fingerprint || 0), 0);
    const inval = rows.reduce((acc, r) => acc + (r.invalidated_rows || 0), 0);
    const dups = rows.reduce((acc, r) => acc + (r.duplicate_canonical_excluded_rows || 0), 0);
    return `<section class="lab-coverage card" aria-label="Cobertura por mercado">
      <div class="lab-coverage-head">
        <h3>Cobertura por mercado antes de interpretar métricas</h3>
        <p>Unidades: oportunidades canónicas (primera emisión no invalidada por clave <code>outcome_key</code>; los refrescos repetidos no cuentan). M0 de dos lados, resultados R8 confirmados, pendientes y excluidas son subconjuntos en las mismas unidades; partidos y jornadas son los del bloque elegible con M0 y linaje.</p>
      </div>
      <p class="xs muted scroll-hint">En pantallas estrechas, desliza horizontalmente dentro de la tabla para ver todas las columnas.</p>
      <div class="table-wrap" tabindex="0" role="region" aria-label="Tabla de cobertura por mercado">
        <table class="lab-coverage-table">
          <thead><tr><th>Mercado</th><th>Oport. canónicas</th><th>M0 dos lados</th><th>R8 confirmados</th><th>Pendientes</th><th>Excluidas</th><th>Partidos</th><th>Jornadas</th></tr></thead>
          <tbody>${body}</tbody>
        </table>
      </div>
      <p class="xs muted">Filas crudas del fingerprint vigente: ${rawRows} · invalidadas: ${inval} · duplicados canónicos excluidos: ${dups}. Las exclusiones por motivo (unilateral/sin M0, linaje, payload, resultado no verificado, etc.) están en el detalle de cada mercado y en el artefacto local.</p>
    </section>`;
  }

  function renderLabHtml(viewModel) {
    const vm = viewModel;
    if (!vm.markets.length) return '<div class="card empty">No hay mercados disponibles en la evaluación.</div>';
    return renderCoverageBlock(vm) + vm.markets.map(renderMarketCard).join('');
  }

  return {
    STATUS_META,
    CANDIDATE_ES,
    statusMeta,
    formatUtc,
    fmt,
    fmtPct,
    esc,
    buildViewModel,
    renderCoverageBlock,
    renderMarketCard,
    renderLabHtml,
    validationRows,
  };
});
