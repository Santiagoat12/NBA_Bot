/* Shared experimental-state, preflight and trial-legacy presentation contract.
 * Used by Inicio, Jornada, Picks and Observabilidad (browser + Node tests). */
(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.TrialStatusLogic = api;
})(typeof window !== 'undefined' ? window : globalThis, function () {
  function preflightPresentation(input) {
    const p = input && typeof input === 'object' ? input : null;
    if (!p) {
      return {
        state: 'not_run', label: 'Preflight pendiente de verificación', level: 'warning',
        verdict: null, fresh: false, generated_at: null, age_seconds: null,
        max_age_seconds: 900, expires_at: null, report_snapshot_id: null, source: 'none',
        reasons: [], blocking_reasons: [], unverified_reasons: [],
        note: 'No hay un reporte de preflight vigente disponible en la API. No se infiere READY ni BLOCKED a partir del estado del trial.'
      };
    }
    const state = p.state || 'not_run';
    const label = p.label || ({
      not_run: 'Preflight pendiente de verificación',
      ready_valid: 'Preflight READY vigente',
      blocked: 'Preflight BLOCKED',
      expired: 'Verificación de preflight vencida'
    }[state] || 'Preflight pendiente de verificación');
    const level = state === 'ready_valid' ? 'info' : 'warning';
    return {
      state, label, level,
      verdict: p.verdict || null,
      fresh: !!p.fresh,
      generated_at: p.generated_at || null,
      age_seconds: p.age_seconds != null ? Number(p.age_seconds) : null,
      max_age_seconds: p.max_age_seconds != null ? Number(p.max_age_seconds) : 900,
      expires_at: p.expires_at || null,
      report_snapshot_id: p.report_snapshot_id ?? null,
      source: p.source || 'api',
      reasons: Array.isArray(p.reasons) ? p.reasons : [],
      blocking_reasons: Array.isArray(p.blocking_reasons) ? p.blocking_reasons : [],
      unverified_reasons: Array.isArray(p.unverified_reasons) ? p.unverified_reasons : [],
      note: state === 'not_run'
        ? 'No hay un reporte de preflight vigente disponible en la API. No se infiere READY ni BLOCKED a partir del estado del trial.'
        : state === 'ready_valid'
          ? 'Reporte READY dentro de su vigencia. No autoriza por sí solo activar: la activación requiere decisión explícita y revalidación.'
          : state === 'blocked'
            ? 'El reporte vigente indica bloqueo; revisa los motivos antes de cualquier decisión.'
            : 'La última verificación de preflight no está vigente o no tiene timestamp válido; debe repetirse.'
    };
  }

  function legacyTrialPresentation(input, legacyClosed) {
    const l = input && typeof input === 'object' ? input : null;
    if (!l && !legacyClosed) return null;
    const valid = l ? l.valid !== false : true;
    return {
      is_legacy: true,
      valid,
      state: l?.state || (valid ? 'closed_archived' : 'archive_invalid'),
      label: l?.label || (valid
        ? 'Trial histórico cerrado y archivado; sin identidad prospectiva'
        : 'Trial histórico con archivo inválido o incompleto'),
      identity_status: l?.identity_status || 'legacy_unidentified',
      close_kind: l?.close_kind || 'legacy_unidentified',
      closed_at: l?.closed_at || null,
      close_reason: l?.close_reason || null,
      archive_snapshot_id: l?.archive_snapshot_id ?? null,
      archive_snapshot_present: l?.archive_snapshot_present ?? null,
      archive_created_at: l?.archive_created_at || null,
      archive_policy: l?.archive_policy || null,
      archive_label: l?.archive_label || null,
      original_row_sha256: l?.original_row_sha256 || null,
      checks: l?.checks || {},
      issues: Array.isArray(l?.issues) ? l.issues : [],
      included_in_modern_denominator: false
    };
  }

  function experimentPresentation(trial) {
    const t = trial && typeof trial === 'object' ? trial : {};
    const rawState = t.state || (t.status === 'closed' ? 'closed' : (!t.experiment_id ? 'not_started' : (t.compatible === false ? 'changed' : 'open')));
    const aliases = { active: 'open', finished: 'closed' };
    const state = aliases[rawState] || rawState;
    const legacyClosed = t.legacy_closed === true || (state === 'closed' && t.legacy_unidentified === true) || t.experimental_state === 'not_activated' && !!t.legacy_trial;
    const legacyTrial = legacyTrialPresentation(t.legacy_trial, legacyClosed);
    let experimentalState = t.experimental_state || null;
    if (!experimentalState) {
      if (legacyClosed || state === 'not_started') experimentalState = 'not_activated';
      else if (state === 'open') experimentalState = 'open';
      else if (state === 'changed') experimentalState = 'paused_changed';
      else if (state === 'closed') experimentalState = 'closed';
      else if (state === 'blocked') experimentalState = 'paused_blocked';
      else experimentalState = 'not_activated';
    }
    const expLabels = {
      not_activated: 'Aún no activado',
      open: 'Abierto · recomendaciones activas',
      closed: 'Cerrado / finalizado · recomendaciones pausadas',
      paused_changed: 'Pausado por cambio de modelo/configuración',
      paused_blocked: 'Pausado por bloqueo operativo'
    };
    const experimentalLabel = t.experimental_state_label || expLabels[experimentalState] || `Estado experimental desconocido (${experimentalState})`;
    const expLevel = experimentalState === 'open' ? 'info' : 'warning';
    const preflight = preflightPresentation(t.preflight);
    const paused = experimentalState !== 'open' || t.compatible === false || t.paused === true;
    return {
      state,
      experimental_state: experimentalState,
      experimental_label: experimentalLabel,
      label: experimentalLabel,
      level: expLevel,
      status: t.status || null,
      legacy_closed: legacyClosed,
      legacy_trial: legacyTrial,
      legacy_label: legacyTrial ? legacyTrial.label : null,
      preflight,
      preflight_label: preflight.label,
      preflight_required: preflight.state !== 'ready_valid',
      legacy_unidentified: t.legacy_unidentified === true,
      identity_status: t.identity_status || null,
      closed: !legacyClosed && (!!t.closed || t.status === 'closed' || experimentalState === 'closed'),
      paused,
      compatible: t.compatible !== false,
      message: t.message || '',
      blocked_reasons: Array.isArray(t.blocked_reasons) ? t.blocked_reasons : [],
      experiment_id: t.experiment_id || null,
      started_at: t.started_at || null,
      ends_at: t.ends_at || null,
      closed_at: t.closed_at || null,
      close_reason: t.close_reason || null,
      model_fingerprint: t.fingerprint || t.model_fingerprint || null,
      data_snapshot_id: t.data_snapshot_id ?? null,
      prediction_count: t.prediction_count ?? null,
      day: t.day ?? null,
      days: t.days ?? null,
      policy: t.policy || null,
      preflight_report_sha256: t.preflight_report_sha256 || null,
      activation_reason: t.activation_reason || null,
      activated_at: t.activated_at || null
    };
  }

  function fingerprintShort(value) {
    const raw = value == null ? '' : String(value).trim();
    if (!raw) return 'No disponible';
    return raw.length > 16 ? `${raw.slice(0, 12)}…${raw.slice(-8)}` : raw;
  }

  function bannerPresentation(trial) {
    const raw = trial && typeof trial === 'object' ? trial : {};
    const experiment = experimentPresentation(raw);
    const preflight = experiment.preflight;
    const legacy = experiment.legacy_trial;
    const expState = experiment.experimental_state;
    const isDiagnostic = expState === 'not_activated';
    const mainText = isDiagnostic
      ? 'Modo diagnóstico: puedes explorar las señales. La evaluación de 14 días aún no ha comenzado.'
      : (experiment.paused
        ? `Recomendaciones pausadas · ${experiment.experimental_label}`
        : `Evaluación de 14 días en curso · ${experiment.experimental_label}`);
    const legacyText = legacy && legacy.is_legacy
      ? `${legacy.valid ? legacy.label : 'Archivo histórico con error'} · archivo #${legacy.archive_snapshot_id ?? 'No registrado'} · identidad ${legacy.identity_status || 'legacy_unidentified'}`
      : 'Sin trial legacy registrado';
    const preflightReasons = Array.isArray(preflight.reasons) ? preflight.reasons : [];
    const preflightText = `${preflight.label}${preflightReasons.length ? ' (' + preflightReasons.join(', ') + ')' : ''}${preflight.state === 'not_run' ? ' · no se infiere READY ni BLOCKED' : ''}`;
    const baselineRaw = raw.baseline && typeof raw.baseline === 'object' ? raw.baseline : null;
    const currentFp = raw.current_model_fingerprint || (baselineRaw && baselineRaw.current_fingerprint) || raw.model && raw.model.current_fingerprint || null;
    const experimentFp = experiment.model_fingerprint || null;
    const baselineFp = baselineRaw ? (baselineRaw.fingerprint || baselineRaw.model_fingerprint || null) : null;
    const fingerprintText = `Actual: ${fingerprintShort(currentFp)} · Experimento/legacy: ${fingerprintShort(experimentFp)}${currentFp && experimentFp && currentFp === experimentFp ? ' (coincide)' : ' (no coincide)'}${baselineFp && baselineFp !== experimentFp ? ` · Baseline: ${fingerprintShort(baselineFp)}` : ''}`;
    let baselineText = 'Sin resumen de baseline en la API; consulta Observabilidad. No se rebaselinea automáticamente.';
    if (baselineRaw && baselineRaw.available) {
      const mismatch = Array.isArray(baselineRaw.mismatch_reasons) ? baselineRaw.mismatch_reasons : [];
      baselineText = `Snapshot #${baselineRaw.snapshot_id ?? 'No registrado'} (${baselineRaw.kind || 'baseline'}) · ${baselineRaw.compatible ? 'compatible' : 'incompatible'}${mismatch.length ? ': ' + mismatch.join(', ') : ''} · fingerprint ${fingerprintShort(baselineFp)}${baselineRaw.note ? ' · ' + baselineRaw.note : ''}`;
    } else if (baselineRaw && baselineRaw.status === 'error') {
      baselineText = 'No se pudo consultar el baseline en solo lectura.';
    }
    const pauseReasons = [];
    if (isDiagnostic) pauseReasons.push('La evaluación de 14 días aún no ha comenzado');
    else if (expState !== 'open') pauseReasons.push(`Estado experimental: ${experiment.experimental_label}`);
    if (experiment.paused) pauseReasons.push('Recomendaciones pausadas por política');
    if (experiment.compatible === false) pauseReasons.push('Fingerprint/configuración incompatible con el baseline o experimento');
    if (baselineRaw && baselineRaw.available && baselineRaw.compatible === false) {
      const mismatch = Array.isArray(baselineRaw.mismatch_reasons) ? baselineRaw.mismatch_reasons : [];
      pauseReasons.push(`Baseline incompatible${mismatch.length ? ': ' + mismatch.join(', ') : ''}`);
    }
    if (preflight.state === 'blocked' && preflight.reasons.length) pauseReasons.push(...preflight.reasons);
    if (experiment.legacy_closed && legacy && legacy.is_legacy) pauseReasons.push('Trial histórico cerrado y archivado; sin identidad prospectiva');
    const dedupedReasons = pauseReasons.filter((item, idx) => item && pauseReasons.indexOf(item) === idx);
    return {
      experiment,
      preflight,
      legacy,
      isDiagnostic,
      paused: experiment.paused,
      mainText,
      legacyText,
      preflightText,
      fingerprintText,
      baselineText,
      baseline: baselineRaw,
      pauseReasons: dedupedReasons,
      fingerprints: { current: currentFp, experiment: experimentFp, baseline: baselineFp },
    };
  }

  function summaryPresentation(trial) {
    const experiment = experimentPresentation(trial);
    const preflight = experiment.preflight;
    const legacy = experiment.legacy_trial;
    const banner = bannerPresentation(trial);
    const parts = ['Prueba experimental', `Estado experimental: ${experiment.experimental_label}`];
    if (legacy && legacy.is_legacy) {
      parts.push(legacy.valid ? legacy.label : 'Archivo histórico con error');
    }
    let preflightText = preflight.label;
    if (preflight.state === 'blocked' && preflight.reasons.length) {
      preflightText += ` (${preflight.reasons.length} motivos)`;
    }
    parts.push(preflightText);
    if (experiment.experimental_state !== 'open') parts.push('recomendaciones pausadas');
    const currentWindowLabel = experiment.experimental_state === 'not_activated'
      ? `Sin ventana prospectiva moderna · ${preflight.label}`
      : (experiment.ends_at ? `Hasta ${experiment.ends_at}` : 'Sin ventana registrada');
    const dayLabel = ['not_activated', 'open', 'closed'].includes(experiment.experimental_state)
      ? `Día ${experiment.experimental_state === 'not_activated' ? 0 : (experiment.day || 0)} / ${experiment.days || 14}`
      : `— / ${experiment.days || 14}`;
    return {
      experiment,
      preflight,
      legacy,
      parts,
      text: parts.join(' · '),
      mainText: banner.mainText,
      banner,
      paused: experiment.experimental_state !== 'open',
      dayLabel,
      currentWindowLabel
    };
  }

  function dedupeWarnings(warnings) {
    const out = [];
    const seen = new Set();
    for (const item of (Array.isArray(warnings) ? warnings : [])) {
      if (item == null) continue;
      if (typeof item === 'object') {
        const key = `obj|${item.code || ''}|${item.scope || 'pick'}|${item.message || JSON.stringify(item)}`;
        if (seen.has(key)) continue;
        seen.add(key);
        out.push(item);
      } else {
        const text = String(item);
        if (!text || seen.has(`str|${text}`)) continue;
        seen.add(`str|${text}`);
        out.push(text);
      }
    }
    return out;
  }

  function warningsText(warnings) {
    return dedupeWarnings(warnings).map(item => (
      typeof item === 'object' ? String(item.message || item.code || '') : String(item)
    )).filter(Boolean).join(' · ');
  }

  return Object.freeze({
    preflightPresentation,
    legacyTrialPresentation,
    experimentPresentation,
    bannerPresentation,
    summaryPresentation,
    dedupeWarnings,
    warningsText
  });
});
