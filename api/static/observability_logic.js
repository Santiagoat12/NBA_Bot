/* Pure presentation helpers for the observability UI (testable in Node/browser). */
(function (root) {
  const LEVELS = Object.freeze(['info', 'warning', 'error', 'critical']);
  const LEVEL_TEXT = Object.freeze({
    info: 'INFO',
    warning: 'ATENCIÓN',
    error: 'ERROR',
    critical: 'CRÍTICO'
  });
  const AVAILABILITY_TEXT = Object.freeze({
    available: 'Fuente disponible',
    missing: 'Dato faltante',
    failed: 'Error de fuente',
    not_consulted: 'Fuente no consultada',
    stale: 'Dato obsoleto',
    conflict: 'Conflicto entre proveedores',
    partial: 'Datos parciales'
  });
  const SOURCE_LABELS = Object.freeze({
    colombia_raw: 'Cuotas locales',
    injuries: 'Lesiones (ESPN)',
    availability: 'Disponibilidad oficial NBA',
    schedule: 'Calendario y horarios',
    snapshots: 'Snapshots y linaje',
    diagnostics: 'Diagnósticos',
    'data-quality': 'Calidad de datos',
    trial: 'Experimento'
  });
  const SEGMENT_LABELS = Object.freeze({
    accepted: 'Aceptadas',
    resolved: 'Resueltas',
    rejected: 'Rechazadas',
    observational: 'Observacionales',
    pending: 'Pendientes'
  });
  const REJECTION_REASON_LABELS = Object.freeze({
    edge_within_noise: 'Ventaja dentro del ruido',
    needs_review: 'Requiere revisión',
    below_threshold: 'Por debajo del umbral',
    observational: 'Observación sin recomendación',
    no_market: 'Sin mercado disponible'
  });
  const REJECTION_CLASSIFICATION_LABELS = Object.freeze({
    rejected: 'Rechazada',
    observational: 'Observacional',
    accepted: 'Aceptada'
  });
  const MARKET_LABELS = Object.freeze({
    player_points: 'Puntos',
    player_rebounds: 'Rebotes',
    player_assists: 'Asistencias',
    player_threes: 'Triples',
    player_pra: 'PRA',
    player_pr: 'Puntos + Rebotes',
    player_pa: 'Puntos + Asistencias',
    player_ra: 'Rebotes + Asistencias',
    moneyline: 'Ganador',
    spread: 'Hándicap',
    total: 'Total puntos',
    team_total: 'Total del equipo'
  });
  const SIDE_LABELS = Object.freeze({ over: 'Más de', under: 'Menos de' });
  const CODE_LABELS = Object.freeze({
    source_missing: 'Sin datos de cuotas locales',
    source_empty: 'Payload de cuotas vacío',
    source_error: 'Error en todas las casas de cuotas',
    source_partial_error: 'Error parcial en una casa de cuotas',
    source_stale: 'Cuotas locales obsoletas',
    source_incomplete: 'Payload de cuotas incompleto',
    source_duplicate_events: 'Eventos duplicados en cuotas locales',
    raw_record_missing: 'Registro crudo de cuotas ausente',
    raw_payload_integrity_error: 'Integridad del payload crudo comprometida',
    injuries_missing: 'Sin datos de lesiones',
    injuries_error: 'Error de fuente de lesiones',
    injuries_stale: 'Lesiones desactualizadas',
    injuries_incomplete: 'Registros de lesiones incompletos',
    injuries_missing_timestamp: 'Registros de lesiones sin timestamp',
    injuries_source_conflict: 'Conflicto entre ESPN y el reporte oficial',
    injuries_official_unavailable: 'Reporte oficial de disponibilidad no disponible',
    availability_missing: 'Sin reporte oficial de disponibilidad',
    availability_error: 'Error en reporte oficial de disponibilidad',
    availability_stale: 'Reporte oficial de disponibilidad obsoleto',
    availability_incomplete: 'Disponibilidad oficial incompleta',
    availability_player_status_missing: 'Jugadores sin estado en disponibilidad',
    schedule_missing: 'Sin calendario reconciliado',
    schedule_conflict: 'Conflicto de horario detectado',
    schedule_stale: 'Reconciliación de horario obsoleta',
    schedule_unconfirmed: 'Calendario sin confirmación',
    schedule_events_without_time: 'Eventos sin hora de inicio',
    schedule_duplicate_events: 'Eventos duplicados en calendario',
    schedule_provider_error: 'Error del proveedor de calendario',
    snapshots_missing: 'Sin snapshots persistidos',
    snapshots_broken_reference: 'Referencias rotas a snapshots',
    predictions_without_snapshot: 'Predicciones nuevas sin snapshot asociado',
    observations_without_snapshot: 'Observaciones nuevas sin snapshot asociado',
    experiments_without_snapshot: 'Experimentos modernos sin snapshot semilla',
    diagnostic_lineage_incomplete: 'Linaje diagnóstico incompleto',
    prospective_lineage_incomplete: 'Linaje prospectivo incompleto',
    unclassified_provenance: 'Procedencia no clasificada o contradictoria',
    legacy_trial_archive_invalid: 'Archivo del trial histórico inválido o incompleto',
    modern_experiment_fingerprint_mismatch: 'Experimento moderno con fingerprint incompatible',
    diagnostic_observations_reconstruction_limited: 'Observaciones con reconstrucción limitada',
    diagnostic_observation_lineage_incomplete: 'Observaciones nuevas con linaje de ejecución incompleto',
    observation_lineage_metadata_mismatch: 'Metadatos de linaje de observación contradictorios',
    snapshots_seed_binding_error: 'Snapshot semilla mal vinculado',
    snapshots_prune_guard_missing: 'Falta protección de snapshots',
    snapshots_too_old: 'Snapshots demasiado antiguos',
    snapshots_protected_retained: 'Snapshots antiguos protegidos'
  });
  const RECONCILIATION_REASON_LABELS = Object.freeze({
    within_tolerance_use_nba_time: 'Dentro de tolerancia; se usa hora oficial NBA',
    conflict_exceeds_tolerance_preserve_provider_time: 'Conflicto supera la tolerancia; se conserva hora del proveedor',
    stale_cache_preserve_provider_time: 'Caché desactualizada; se conserva hora del proveedor',
    unconfirmed_preserve_provider_time: 'Calendario sin confirmar; se conserva hora del proveedor',
    missing_verification: 'Sin verificación de calendario'
  });
  const PROVIDER_LABELS = Object.freeze({
    provider_event: 'Proveedor de cuotas/evento',
    'NBA ScheduleLeagueV2': 'Calendario oficial NBA'
  });
  const RESOLUTION_TEXT = Object.freeze({
    pending: 'Resultado pendiente',
    WON: 'Resuelta: ganada',
    LOST: 'Resuelta: perdida',
    VOID: 'Resuelta: nula/push',
    EXCLUDED: 'Resuelta: excluida',
    not_evaluated: 'No evaluada (observación/rechazo)'
  });

  function escapeHtml(value) {
    return String(value ?? '').replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function iconMarkup(name, extraClass) {
    const cls = `ui-icon${extraClass ? ` ${extraClass}` : ''}`;
    return `<svg class="${cls}" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"><use href="#i-${escapeHtml(name)}"></use></svg>`;
  }

  function shortId(value) {
    if (value === null || value === undefined || value === '') return '';
    const text = String(value);
    if (text.length <= 22) return text;
    return `${text.slice(0, 12)}…${text.slice(-6)}`;
  }

  function idHtml(value, label) {
    if (value === null || value === undefined || value === '') return 'No registrado';
    const full = String(value);
    const labelText = label || 'identificador';
    return `<span class="mono obs-id-short" title="${escapeHtml(full)}">${escapeHtml(shortId(full))}</span>` +
      `<button type="button" class="obs-copy-btn" onclick="copyObservabilityId(this)" data-copy="${escapeHtml(full)}" aria-label="Copiar ${escapeHtml(labelText)}">Copiar</button>` +
      `<details class="obs-id-details"><summary>Ver ${escapeHtml(labelText)} completo</summary><code>${escapeHtml(full)}</code></details>`;
  }

  function normalizeLevel(level) {
    const value = String(level || '').toLowerCase();
    return LEVELS.includes(value) ? value : 'warning';
  }

  function pluralize(count, singular, plural) {
    const n = Number(count);
    const safe = Number.isFinite(n) ? Math.abs(n) : 0;
    return `${Number.isFinite(n) ? count : 0} ${safe === 1 ? singular : plural}`;
  }

  function pluralAgreement(count, singular, plural) {
    const n = Number(count);
    return (Number.isFinite(n) ? Math.abs(n) : 0) === 1 ? singular : plural;
  }

  function sourceLabel(source) {
    return SOURCE_LABELS[source] || humanizeTechnicalMessage(source || 'Fuente desconocida');
  }

  function codeLabel(code) {
    return CODE_LABELS[code] || humanizeTechnicalMessage(code || 'Incidencia sin código');
  }

  function probabilitySourceLabel(value) {
    if (value === 'model_probability_recorded_at_issue') return 'Probabilidad final registrada al emitir (decisión original)';
    if (value === 'calibrated_probability_recorded_diagnostic') return 'Probabilidad calibrada registrada (solo diagnóstico)';
    return value ? humanizeTechnicalMessage(value) : 'No disponible';
  }

  function providerLabel(value) {
    if (!value) return 'No registrado';
    return PROVIDER_LABELS[value] || humanizeTechnicalMessage(value);
  }

  function reconciliationReasonLabel(value) {
    if (!value) return 'No registrada';
    return RECONCILIATION_REASON_LABELS[value] || humanizeTechnicalMessage(value);
  }

  function segmentLabel(value) {
    return SEGMENT_LABELS[value] || humanizeTechnicalMessage(value || 'Segmento');
  }

  function rejectionReasonLabel(value) {
    if (!value) return 'Sin motivo registrado';
    return REJECTION_REASON_LABELS[value] || humanizeTechnicalMessage(value);
  }

  function rejectionClassificationLabel(value) {
    if (!value) return 'Sin clasificación';
    return REJECTION_CLASSIFICATION_LABELS[value] || humanizeTechnicalMessage(value);
  }

  function snapshotKindLabel(value) {
    if (!value) return 'tipo no registrado';
    return SOURCE_LABELS[value] || humanizeTechnicalMessage(value);
  }

  function marketLabel(value) {
    if (!value) return 'Mercado no registrado';
    return MARKET_LABELS[value] || humanizeTechnicalMessage(value);
  }

  function sideLabel(value) {
    if (!value) return '';
    return SIDE_LABELS[value] || humanizeTechnicalMessage(value);
  }

  function formatAge(ageHours) {
    if (ageHours === null || ageHours === undefined || Number.isNaN(Number(ageHours))) return 'antigüedad no registrada';
    const hours = Math.max(0, Number(ageHours));
    if (hours < 1 / 60) return 'hace menos de 1 min';
    if (hours < 1) return `hace ${Math.round(hours * 60)} min`;
    if (hours < 48) return `hace ${hours.toFixed(1)} h`;
    return `hace ${Math.round(hours / 24)} días`;
  }

  function humanizeTechnicalMessage(message) {
    return String(message ?? '')
      .replace(/Availability\s+not_submitted/gi, 'Disponibilidad sin envío')
      .replace(/Availability\s+missing/gi, 'Disponibilidad con dato faltante')
      .replace(/\bnot_submitted\b/gi, 'sin envío')
      .replace(/\bcolombia_raw\b/g, 'Cuotas locales')
      .replace(/\bschedule\b/gi, 'Calendario y horarios')
      .replace(/\binjuries\b/gi, 'Lesiones')
      .replace(/\bavailability\b/gi, 'Disponibilidad')
      .replace(/\bmissing\b/gi, 'dato faltante')
      .replace(/\bprovider_event\b/g, 'proveedor de cuotas/evento');
  }

  function buildIncidentSummary(badge) {
    const d = badge.details || {};
    const code = badge.code;
    if (code === 'schedule_conflict') {
      const rows = Array.isArray(d.discrepancies) ? d.discrepancies : [];
      const rowDiffs = rows.map(r => Number(r.difference_minutes)).filter(Number.isFinite);
      const rowTols = rows.map(r => Number(r.tolerance_minutes)).filter(Number.isFinite);
      const conflicts = Number(d.conflicts ?? rows.length ?? 0);
      const diff = Number(d.max_difference_minutes ?? (rowDiffs.length ? Math.max(...rowDiffs) : NaN));
      const tolerance = Number(d.tolerance_minutes ?? (rowTols.length ? Math.max(...rowTols) : NaN));
      const diffText = Number.isFinite(diff) && diff > 0 ? `diferencia máx. ${diff.toLocaleString('es-CO', { maximumFractionDigits: 1 })} min` : 'diferencia no disponible';
      const tolText = Number.isFinite(tolerance) && tolerance > 0 ? `tolerancia ${tolerance.toLocaleString('es-CO', { maximumFractionDigits: 1 })} min` : 'tolerancia no disponible';
      return `${pluralize(conflicts, 'partido', 'partidos')} con horario fuera de tolerancia (${diffText}; ${tolText}). Se conserva la hora del proveedor cuando corresponde.`;
    }
    if (code === 'schedule_provider_error') {
      return `${d.errors ?? 0} error(es) del proveedor de calendario; revisa el detalle técnico.`;
    }
    if (code === 'schedule_stale') {
      return 'La reconciliación de horarios está desactualizada o proviene de caché obsoleta.';
    }
    if (code === 'schedule_unconfirmed') {
      return `${pluralize(d.unconfirmed ?? 0, 'partido', 'partidos')} sin confirmación de horario${d.events_without_time ? ` · ${d.events_without_time} sin hora de inicio` : ''}.`;
    }
    if (code === 'availability_incomplete') {
      const recordsTotal = Number(d.team_event_records_total ?? d.team_cells_total ?? d.total_cells ?? 0);
      const notSubmitted = Number(d.team_event_records_not_submitted ?? d.not_submitted_cells ?? 0);
      const noRecord = Number(d.team_event_records_no_record ?? Math.max(0, Number(d.missing_cells ?? 0) - notSubmitted));
      const errorUnits = Number(d.team_event_records_error ?? 0);
      const staleUnits = Number(d.team_event_records_stale ?? 0);
      const eventsTotal = Number(d.events_total ?? d.events_expected ?? 0);
      const dateLabel = d.date_range_label || '';
      const units = [];
      if (notSubmitted > 0) units.push(`${pluralize(notSubmitted, 'registro equipo–partido', 'registros equipo–partido')} sin envío confirmado`);
      if (noRecord > 0) units.push(`${pluralize(noRecord, 'registro equipo–partido', 'registros equipo–partido')} sin registro en el reporte oficial`);
      if (errorUnits > 0) units.push(`${pluralize(errorUnits, 'registro equipo–partido', 'registros equipo–partido')} con error de fuente`);
      if (staleUnits > 0) units.push(`${pluralize(staleUnits, 'registro equipo–partido', 'registros equipo–partido')} con reporte obsoleto`);
      const scope = eventsTotal > 0
        ? ` en ${pluralize(eventsTotal, 'partido', 'partidos')}${dateLabel ? ` del ${dateLabel}` : ''}`
        : '';
      const totalText = recordsTotal > 0 ? ` (${recordsTotal} registros equipo–partido en total)` : '';
      const body = units.length
        ? units.join(' · ')
        : `${pluralize(Number(d.missing_cells ?? 0), 'registro equipo–partido', 'registros equipo–partido')} sin información verificable`;
      return `${body}${scope}${totalText}. La ausencia de reporte se considera desconocida, nunca jugador saludable.`;
    }
    if (code === 'availability_missing') {
      if (d.team_event_records_total != null || d.events_total != null) {
        const recTotal = d.team_event_records_total ?? d.team_cells_total;
        const evTotal = d.events_total ?? d.events_expected;
        const scope = [
          evTotal != null ? `${pluralize(evTotal, 'partido', 'partidos')} en el calendario` : null,
          recTotal != null ? `${pluralize(recTotal, 'registro equipo–partido', 'registros equipo–partido')} esperados` : null
        ].filter(Boolean).join('; ');
        return `Sin reporte oficial fechado${scope ? ` (${scope})` : ''}: la disponibilidad es desconocida, nunca saludable.`;
      }
      const total = d.team_cells_total ?? d.total_cells;
      const n = Number(total);
      const rows = total != null && Number.isFinite(n)
        ? ` (${total} ${n === 1 ? 'equipo esperado' : 'equipos esperados'})`
        : '';
      return `Sin reporte oficial fechado${rows}: la disponibilidad es desconocida, nunca saludable.`;
    }
    if (code === 'availability_error') {
      if (d.team_event_records_total != null || d.events_total != null) {
        const recTotal = Number(d.team_event_records_total ?? d.team_cells_total ?? 0);
        const submitted = Number(d.team_event_records_submitted ?? d.submitted_cells ?? 0);
        const notSubmitted = Number(d.team_event_records_not_submitted ?? d.not_submitted_cells ?? 0);
        const noRecord = Number(d.team_event_records_no_record ?? Math.max(0, Number(d.missing_cells ?? 0) - notSubmitted));
        const errorUnits = Number(d.team_event_records_error ?? 0);
        const staleUnits = Number(d.team_event_records_stale ?? 0);
        const pieces = [`${submitted}/${recTotal} registros equipo–partido enviados`];
        if (notSubmitted > 0) pieces.push(`${notSubmitted} sin envío confirmado`);
        if (noRecord > 0) pieces.push(`${noRecord} sin registro`);
        if (errorUnits > 0) pieces.push(`${errorUnits} con error`);
        if (staleUnits > 0) pieces.push(`${staleUnits} obsoletos`);
        return `El reporte oficial falló o no es utilizable (${pieces.join(', ')}); la disponibilidad es desconocida, nunca saludable.`;
      }
      const total = d.team_cells_total ?? d.total_cells;
      const notSubmitted = Number(d.not_submitted_cells ?? 0);
      const missing = Number(d.missing_cells ?? 0);
      const teamWord = Number(total) === 1 ? 'equipo' : 'equipos';
      const countText = notSubmitted > 0
        ? `${notSubmitted}${total ? ` de ${total}` : ''} ${teamWord} sin envío verificado`
        : (missing > 0 ? `${missing}${total ? ` de ${total}` : ''} ${teamWord} sin información verificable` : 'sin datos verificables');
      return `El reporte oficial falló o no es utilizable (${countText}); la disponibilidad es desconocida, nunca saludable.`;
    }
    if (code === 'availability_stale') {
      const age = Number(d.age_minutes);
      const maxAge = Number(d.max_age_minutes);
      const ageText = Number.isFinite(age) && age > 0 ? `${Math.round(age)} min` : 'antigüedad no disponible';
      const maxText = Number.isFinite(maxAge) && maxAge > 0 ? `${Math.round(maxAge)} min` : 'máximo no disponible';
      return `Reporte oficial obsoleto (${ageText}; máximo ${maxText}): se trata como desconocido, nunca saludable.`;
    }
    if (code === 'availability_player_status_missing') {
      return `${pluralize(d.players_without_status ?? 0, 'jugador', 'jugadores')} sin estado en el reporte oficial.`;
    }
    if (code === 'injuries_source_conflict') {
      const bd = d.conflict_breakdown || {};
      const total = Number(d.conflict_count ?? (d.conflicts || []).length ?? 0);
      if (bd.by_category) {
        const cats = bd.by_category || {};
        return `${pluralize(total, 'discrepancia', 'discrepancias')} ESPN vs reporte oficial: ` +
          `${Number(cats.identity_or_normalization || 0)} de normalización/identidad, ` +
          `${Number(cats.different_moments || 0)} de momentos distintos, ` +
          `${Number(cats.current_disagreement || 0)} vigentes ` +
          `(${Number(bd.current_disagreements_affecting_current_opportunities || 0)} afectan oportunidades actuales; ` +
          `${Number(bd.affects_current_opportunity || 0)} del total en eventos con props actuales), ` +
          `${Number(cats.source_missing_or_stale || 0)} por fuente ausente/obsoleta. ` +
          `Se conserva la incertidumbre; no se elige el estado más favorable.`;
      }
      return `${pluralize(total, 'conflicto', 'conflictos')} de estado entre ESPN y el reporte oficial; se conserva la incertidumbre sin elegir el estado más favorable.`;
    }
    if (code === 'injuries_error') {
      return 'Error de fuente de lesiones: la ausencia de reporte no implica jugador sano.';
    }
    if (code === 'snapshots_too_old') {
      const count = (d.old_unprotected_ids || []).length;
      return `${pluralize(count, 'snapshot', 'snapshots')} ${pluralAgreement(count, 'antiguo', 'antiguos')} sin protección; revisa retención y referencias.`;
    }
    if (code === 'snapshots_protected_retained') {
      const count = (d.old_protected_ids || []).length;
      return `${pluralize(count, 'snapshot', 'snapshots')} ${pluralAgreement(count, 'antiguo', 'antiguos')} ${pluralAgreement(count, 'protegido', 'protegidos')} por referencia o semilla.`;
    }
    if (code === 'predictions_without_snapshot') {
      return `${pluralize(d.predictions_without_snapshot ?? badge.details?.predictions_without_snapshot ?? 0, 'predicción nueva', 'predicciones nuevas')} sin referencia de snapshot. El historial importado se reporta aparte.`;
    }
    if (code === 'observations_without_snapshot') {
      return `${pluralize(d.observations_without_snapshot ?? 0, 'observación nueva', 'observaciones nuevas')} sin referencia de snapshot.`;
    }
    if (code === 'experiments_without_snapshot') {
      return `${pluralize(d.experiments_without_snapshot ?? 0, 'experimento moderno', 'experimentos modernos')} sin snapshot semilla; el trial histórico archivado no entra en este denominador.`;
    }
    if (code === 'diagnostic_lineage_incomplete') {
      return `${pluralize(d.count ?? 0, 'predicción diagnóstica', 'predicciones diagnósticas')} con linaje incompleto.`;
    }
    if (code === 'prospective_lineage_incomplete') {
      return `${pluralize(d.count ?? 0, 'fila prospectiva', 'filas prospectivas')} con linaje incompleto; ${Number(d.excluded_from_evaluation || 0)} excluidas de la evaluación.`;
    }
    if (code === 'unclassified_provenance') {
      return `${Number(d.predictions || 0)} predicciones y ${Number(d.observations || 0)} observaciones con procedencia insuficiente o contradictoria.`;
    }
    if (code === 'legacy_trial_archive_invalid') {
      return `El archivo inmutable del trial histórico falta o no supera la verificación de integridad (${(d.issues || []).slice(0, 3).join(', ') || 'ver detalle'}).`;
    }
    if (code === 'modern_experiment_fingerprint_mismatch') {
      return `${pluralize(d.count ?? 0, 'experimento moderno', 'experimentos modernos')} con fingerprint incompatible.`;
    }
    if (code === 'diagnostic_observations_reconstruction_limited') {
      const preLimited = Number(d.pre_contract_reconstruction_limited ?? d.count ?? 0);
      const preTotal = Number(d.pre_contract_total ?? 0);
      const backfilled = Number(d.pre_contract_backfill_complete ?? 0);
      const postTotal = Number(d.post_contract_total ?? 0);
      const postComplete = Number(d.post_contract_complete ?? 0);
      const postIncomplete = Number(d.post_contract_incomplete ?? 0);
      let text = `${pluralize(preLimited, 'observación anterior', 'observaciones anteriores')} al contrato de linaje con snapshot crudo existente pero sin manifiesto/inputs completos verificables; permanecen como reconstrucción limitada y no se declaran reconstruibles.`;
      if (preTotal > 0) {
        text += ` De ${preTotal} anteriores, ${backfilled} se reconstruyeron exactamente desde su manifiesto y ${preLimited} siguen limitadas.`;
      }
      if (postTotal > 0) {
        text += ` Emitidas después del contrato: ${postTotal} (${postComplete} completas, ${postIncomplete} incompletas).`;
      }
      return text;
    }
    if (code === 'diagnostic_observation_lineage_incomplete') {
      return `${pluralize(d.count ?? 0, 'observación nueva', 'observaciones nuevas')} con linaje de ejecución incompleto; se reporta como fallo nuevo y no se oculta en el volumen histórico.`;
    }
    if (code === 'observation_lineage_metadata_mismatch') {
      return `${pluralize(d.count ?? 0, 'relación de linaje de observación', 'relaciones de linaje de observación')} contradice(n) la fila o el manifiesto; revisa integridad antes de reconstruir.`;
    }
    if (code === 'snapshots_broken_reference') {
      return `${pluralize(d.count ?? (d.broken_references || []).length, 'referencia rota', 'referencias rotas')} a snapshots${d.by_population ? ` (${Object.entries(d.by_population).filter(([, v]) => Number(v) > 0).map(([k, v]) => `${k}: ${v}`).join(', ')})` : ''}.`;
    }
    return humanizeTechnicalMessage(badge.message || codeLabel(code));
  }

  function incidentId(badge) {
    const safe = `${badge.source || 'fuente'}-${badge.code || 'incidencia'}`
      .toLowerCase().replace(/[^a-z0-9_-]+/g, '-');
    return `obs-incident-${safe}`;
  }

  function incidentPresentation(badge, index) {
    const b = normalizeBadge(badge);
    const source = b.source;
    const label = sourceLabel(source);
    const title = codeLabel(b.code);
    const summary = buildIncidentSummary(b);
    return {
      ...b,
      sourceLabel: label,
      title,
      summary,
      technicalSource: source,
      technicalCode: b.code,
      originalMessage: b.message,
      id: incidentId(b),
      index: index || 0
    };
  }

  function dedupeIncidents(badges, context) {
    const map = new Map();
    const sourceReports = context && !Array.isArray(context) ? (context.sources || context) : {};
    (Array.isArray(badges) ? badges : []).forEach((raw, idx) => {
      const b = normalizeBadge(raw, Array.isArray(context) ? undefined : context);
      const sourceReport = sourceReports && typeof sourceReports === 'object' ? sourceReports[b.source] : null;
      const sourceDetails = sourceReport && sourceReport.details && typeof sourceReport.details === 'object' ? sourceReport.details : null;
      if (sourceDetails) {
        b.details = { ...sourceDetails, ...(b.details || {}) };
        if (b.observed_at == null && sourceReport.observed_at) b.observed_at = sourceReport.observed_at;
        if (b.snapshot_id == null && sourceReport.snapshot_id != null) b.snapshot_id = sourceReport.snapshot_id;
      }
      const key = `${b.source}|${b.code}|${b.scope}`;
      if (map.has(key)) {
        const existing = map.get(key);
        existing.occurrences += 1;
        return;
      }
      const incident = incidentPresentation(b, idx);
      incident.occurrences = 1;
      map.set(key, incident);
    });
    const rank = { critical: 0, error: 1, warning: 2, info: 3 };
    return [...map.values()].sort((a, b) => (rank[a.level] ?? 9) - (rank[b.level] ?? 9) || a.sourceLabel.localeCompare(b.sourceLabel) || a.title.localeCompare(b.title));
  }

  function normalizeBadge(badge, context) {
    const ctx = context || {};
    const data = badge && typeof badge === 'object' ? badge : {};
    const level = normalizeLevel(data.level);
    return {
      source: data.source || ctx.source || 'fuente_desconocida',
      code: data.code || 'sin_codigo',
      level,
      levelLabel: LEVEL_TEXT[level],
      message: data.message || 'Diagnóstico sin mensaje (campo ausente)',
      observed_at: data.observed_at || ctx.observed_at || null,
      details: data.details && typeof data.details === 'object' ? data.details : {},
      snapshot_id: data.snapshot_id ?? ctx.snapshot_id ?? null,
      captured_at: data.captured_at ?? ctx.captured_at ?? null,
      age_seconds: data.age_seconds ?? ctx.age_seconds ?? null,
      age_hours: data.age_hours ?? ctx.age_hours ?? null,
      availability_status: data.availability_status ?? ctx.availability_status ?? null,
      experiment_id: data.experiment_id ?? ctx.experiment_id ?? null,
      model_version: data.model_version ?? ctx.model_version ?? null,
      model_fingerprint: data.model_fingerprint ?? ctx.model_fingerprint ?? null,
      scope: data.scope || ctx.scope || 'global'
    };
  }

  function badgeView(badge, context) {
    const b = normalizeBadge(badge, context);
    return {
      ...b,
      text: `${b.levelLabel} · ${b.source} · ${b.message}`,
      ariaLabel: `${b.levelLabel} en ${b.source}: ${b.message}`
    };
  }

  function renderBadgeHtml(badge, context) {
    const b = badgeView(badge, context);
    return `<span class="obs-badge obs-badge--${b.level}" data-level="${b.level}" role="status" aria-label="${escapeHtml(b.ariaLabel)}">` +
      `<span class="obs-badge-level">${escapeHtml(b.levelLabel)}</span>` +
      `<span class="obs-badge-source">${escapeHtml(b.source)}</span>` +
      `<span class="obs-badge-text">${escapeHtml(b.message)}</span>` +
      `</span>`;
  }

  function renderBadges(badges, context) {
    const list = Array.isArray(badges) ? badges : [];
    if (!list.length) return '<p class="obs-muted">Sin alertas de esta fuente.</p>';
    return `<div class="obs-badge-list">${list.map(b => renderBadgeHtml(b, context)).join('')}</div>`;
  }

  function availabilityPresentation(sourceReport, badges) {
    const report = sourceReport && typeof sourceReport === 'object' ? sourceReport : null;
    if (!report) {
      return {
        status: 'not_consulted',
        label: AVAILABILITY_TEXT.not_consulted,
        level: 'warning',
        healthy: false,
        detail: 'La fuente no fue consultada o no hay respuesta disponible.'
      };
    }
    const status = report.availability_status || (
      report.status === 'ok' ? 'available' :
      report.status === 'error' ? 'failed' :
      report.status === 'conflict' ? 'conflict' :
      report.status === 'stale' ? 'stale' :
      report.status === 'missing' ? 'missing' :
      report.status === 'degraded' ? 'partial' : 'missing'
    );
    const level = status === 'available' ? 'info' :
      (status === 'conflict' || status === 'failed') ? 'error' :
      (status === 'stale' || status === 'missing' || status === 'partial' || status === 'not_consulted') ? 'warning' : 'warning';
    const details = report.details && typeof report.details === 'object' ? report.details : {};
    const pieces = [];
    const totalCells = details.team_event_records_total ?? details.team_cells_total ?? details.total_cells;
    const recordsTotal = Number(totalCells);
    if (report.fresh === false) pieces.push('dato obsoleto');
    if (details.team_event_records_total != null || details.team_event_records_submitted != null) {
      const submitted = Number(details.team_event_records_submitted ?? details.submitted_cells ?? 0);
      const notSubmitted = Number(details.team_event_records_not_submitted ?? details.not_submitted_cells ?? 0);
      const noRecord = Number(details.team_event_records_no_record ?? Math.max(0, Number(details.missing_cells || 0) - notSubmitted));
      const errorUnits = Number(details.team_event_records_error ?? 0);
      const staleUnits = Number(details.team_event_records_stale ?? 0);
      const eventsTotal = Number(details.events_total ?? details.events_expected ?? 0);
      const dateLabel = details.date_range_label || (details.date_range && details.date_range.start
        ? `${details.date_range.start}${details.date_range.end && details.date_range.end !== details.date_range.start ? ` → ${details.date_range.end}` : ''}`
        : '');
      pieces.push(`${submitted}/${recordsTotal} registros equipo–partido enviados`);
      if (notSubmitted > 0) pieces.push(`${notSubmitted} sin envío confirmado`);
      if (noRecord > 0) pieces.push(`${noRecord} sin registro`);
      if (errorUnits > 0) pieces.push(`${errorUnits} con error`);
      if (staleUnits > 0) pieces.push(`${staleUnits} obsoletos`);
      if (eventsTotal > 0) pieces.push(`${eventsTotal} partidos${dateLabel ? ` (${dateLabel})` : ''}`);
      if (details.teams_unique_total != null) pieces.push(`${details.teams_unique_total} equipos únicos`);
      if (details.current_opportunity_events_total != null) {
        const oppTotal = Number(details.current_opportunity_events_total || 0);
        const oppEligible = Number(details.current_opportunity_events_eligible || 0);
        const oppRecords = Number(details.current_opportunity_team_event_records_total ?? 0);
        const oppSubmitted = Number(details.current_opportunity_team_event_records_submitted ?? 0);
        pieces.push(`oportunidades actuales: ${oppEligible}/${oppTotal} eventos elegibles${oppRecords ? ` (${oppSubmitted}/${oppRecords} registros equipo–partido)` : ''}`);
      }
    } else {
      const teamCount = Number(totalCells);
      const teamWord = teamCount === 1 ? 'equipo' : 'equipos';
      if (report.missing_rate != null && Number(report.missing_rate) > 0 && status !== 'available') pieces.push(`dato faltante ${(Number(report.missing_rate) * 100).toFixed(1)}%`);
      if (report.error_rate != null && Number(report.error_rate) > 0) pieces.push(`error ${(Number(report.error_rate) * 100).toFixed(1)}%`);
      if (details.not_submitted_cells != null && Number(details.not_submitted_cells) > 0) pieces.push(`sin envío: ${details.not_submitted_cells}${totalCells ? ` de ${totalCells} ${teamWord}` : ''}`);
      if (details.missing_cells != null && Number(details.missing_cells) > 0 && !(Number(details.not_submitted_cells) > 0)) pieces.push(`sin información: ${details.missing_cells}${totalCells ? ` de ${totalCells} ${teamWord}` : ''}`);
    }
    const isInjuryConflictReport = details.source_conflicts != null
      || details.conflict_breakdown != null
      || Array.isArray(details.conflicts);
    const conflictCount = Number(
      details.source_conflicts != null ? details.source_conflicts
        : (Array.isArray(details.conflicts) ? details.conflicts.length : 0)
    );
    if (isInjuryConflictReport && Number.isFinite(conflictCount) && conflictCount > 0) {
      const breakdown = details.conflict_breakdown && typeof details.conflict_breakdown === 'object'
        ? details.conflict_breakdown
        : {};
      const cats = breakdown.by_category || {};
      const parts = [];
      if (cats.identity_or_normalization != null) parts.push(`${Number(cats.identity_or_normalization)} normalización/identidad`);
      if (cats.different_moments != null) parts.push(`${Number(cats.different_moments)} momentos distintos`);
      if (cats.current_disagreement != null) parts.push(`${Number(cats.current_disagreement)} vigentes`);
      if (cats.source_missing_or_stale != null) parts.push(`${Number(cats.source_missing_or_stale)} fuente ausente/obsoleta`);
      pieces.push(`Desacuerdos ESPN/oficial: ${pluralize(conflictCount, 'conflicto', 'conflictos')}${parts.length ? ` (${parts.join(', ')})` : ''}`);
    }
    if (details.conflicts != null && Number(details.conflicts) > 0) {
      const rows = Array.isArray(details.discrepancies) ? details.discrepancies : [];
      const diffs = rows.map(r => Number(r.difference_minutes)).filter(Number.isFinite);
      const tols = rows.map(r => Number(r.tolerance_minutes)).filter(Number.isFinite);
      const maxDiff = Number(details.max_difference_minutes ?? (diffs.length ? Math.max(...diffs) : NaN));
      const tol = Number(details.tolerance_minutes ?? (tols.length ? Math.max(...tols) : NaN));
      const compact = [Number.isFinite(maxDiff) && maxDiff > 0 ? `máx. ${maxDiff.toLocaleString('es-CO', { maximumFractionDigits: 1 })} min` : null,
        Number.isFinite(tol) && tol > 0 ? `tol. ${tol.toLocaleString('es-CO', { maximumFractionDigits: 1 })} min` : null].filter(Boolean).join(' · ');
      pieces.push(`${pluralize(details.conflicts, 'conflicto', 'conflictos')}${compact ? ` (${compact})` : ''}`);
    }
    if (!pieces.length) {
      const reportBadges = Array.isArray(report.badges) ? report.badges : [];
      const incidentText = reportBadges.map(b => {
        if (!b) return '';
        const merged = { ...b, details: { ...details, ...(b.details && typeof b.details === 'object' ? b.details : {}) } };
        return buildIncidentSummary(merged);
      }).filter(Boolean)[0];
      if (incidentText) pieces.push(incidentText);
      else if (status !== 'available') pieces.push(`Estado de la fuente: ${AVAILABILITY_TEXT[status] || status}`);
    }
    return {
      status,
      label: AVAILABILITY_TEXT[status] || AVAILABILITY_TEXT.missing,
      level,
      healthy: status === 'available',
      detail: pieces.join(' · ') || 'Sin incidencias reportadas.'
    };
  }

  function formatMetric(value, segment, options) {
    const seg = segment || {};
    const opts = options || {};
    const n = Number(seg.n_resolved ?? seg.n ?? 0);
    if (value === null || value === undefined || Number.isNaN(Number(value))) {
      if (seg.sample_status === 'pending_results' || seg.metric_status === 'not_computable_pending_results') {
        return 'Pendiente de resultado';
      }
      return 'Sin resultados evaluables';
    }
    const decimals = Number.isFinite(Number(opts.decimals)) ? Number(opts.decimals) : 4;
    const suffix = opts.suffix || '';
    const formatted = `${Number(value).toFixed(decimals)}${suffix}`;
    if (seg.sample_status === 'insufficient_sample' || seg.metric_status === 'diagnostic_only_insufficient_sample') {
      const minimum = opts.minimum ?? seg.min_calibration_sample ?? 250;
      return `${formatted} · diagnóstico preliminar · muestra insuficiente (n=${n}/${minimum})`;
    }
    return `${formatted} · n=${n}`;
  }

  function formatProbability(value) {
    if (value === null || value === undefined || Number.isNaN(Number(value))) return 'No registrada';
    return `${(Number(value) * 100).toFixed(1)}%`;
  }

  function formatTimestamp(value, zone) {
    if (!value) return 'No registrado';
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return 'Timestamp inválido';
    const tz = zone || 'America/Bogota';
    try {
      return `${new Intl.DateTimeFormat('es-CO', {
        timeZone: tz, year: 'numeric', month: 'short', day: '2-digit',
        hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false
      }).format(date)} (${tz})`;
    } catch (_) {
      return `${date.toISOString()} (UTC)`;
    }
  }

  function probabilityRows(pred) {
    const p = pred || {};
    const rows = [
      {
        key: 'raw', label: 'Cruda (modelo/stats)',
        value: formatProbability(p.raw_probability),
        note: 'Registrada antes del ajuste final; no es la decisión final.'
      },
      {
        key: 'decision', label: 'Final registrada',
        value: formatProbability(p.decision_probability),
        note: 'Probabilidad usada en la decisión original registrada.'
      },
      {
        key: 'calibrated', label: 'Calibrada (solo diagnóstico)',
        value: p.calibrated_probability == null ? 'No registrada' : formatProbability(p.calibrated_probability),
        note: 'Diagnóstico retrospectivo/observacional; no usada para decidir el pick.'
      },
      {
        key: 'market', label: 'Mercado',
        value: formatProbability(p.market_probability),
        note: 'Probabilidad de mercado registrada (sin margen cuando aplique).'
      }
    ];
    return rows;
  }

  function resolutionPresentation(status) {
    const text = RESOLUTION_TEXT[status] || 'Estado no registrado';
    const pending = status === 'pending' || !status;
    return {
      status: status || 'pending',
      label: text,
      level: status === 'WON' || status === 'LOST' ? 'info' : pending ? 'warning' : 'info'
    };
  }

  const SharedTrialStatus = (typeof require === 'function'
    ? require('./trial_status_logic.js')
    : root.TrialStatusLogic);
  if (!SharedTrialStatus) throw new Error('TrialStatusLogic no cargado');
  const preflightPresentation = SharedTrialStatus.preflightPresentation;
  const legacyTrialPresentation = SharedTrialStatus.legacyTrialPresentation;
  const experimentPresentation = SharedTrialStatus.experimentPresentation;

  function buildViewModel(input) {
    const data = input || {};
    const trial = data.trial || null;
    const quality = data.quality || null;
    const diagnostics = data.diagnostics || null;
    const qualityError = data.qualityError || null;
    const diagnosticsError = data.diagnosticsError || null;
    const trialError = data.trialError || null;
    const diagnosticsNotConsulted = data.diagnosticsNotConsulted || null;
    const hasAny = !!(trial || quality || diagnostics);
    const issues = [];
    const notConsulted = [];
    if (trialError) issues.push({ source: 'trial', message: trialError, kind: 'error' });
    if (qualityError) issues.push({ source: 'data-quality', message: qualityError, kind: 'error' });
    if (diagnosticsError) issues.push({ source: 'diagnostics', message: diagnosticsError, kind: 'error' });
    if (diagnosticsNotConsulted) notConsulted.push({ source: 'diagnostics', message: diagnosticsNotConsulted, kind: 'not_consulted' });
    const partial = hasAny && issues.length > 0;
    let state;
    if (data.loading && !hasAny) {
      state = { kind: 'loading', label: 'Cargando diagnósticos…', level: 'info', message: 'Consultando estado del experimento, calidad de datos y calibración.' };
    } else if (!hasAny && issues.length) {
      state = { kind: 'error_endpoint', label: 'Error de endpoint', level: 'error', message: 'No se pudieron cargar los diagnósticos. El detalle técnico está disponible abajo y el estado no se considera saludable.' };
    } else if (!hasAny) {
      state = { kind: 'no_data', label: 'Sin datos todavía', level: 'warning', message: 'Aún no hay diagnósticos ni snapshots para mostrar. Esto no equivale a estado saludable.' };
    } else if (partial) {
      state = { kind: 'partial', label: 'Respuesta parcial', level: 'warning', message: 'Algunas fuentes fallaron; se muestra la información disponible y no se asume que lo ausente sea saludable.' };
    } else if (notConsulted.length) {
      state = { kind: 'limited', label: 'Endpoint protegido no consultado', level: 'warning', message: 'Los datos públicos del experimento y de calidad están disponibles. La calibración y la trazabilidad protegidas requieren API token; esto no es un fallo de calidad de datos.' };
    } else {
      state = { kind: 'ready', label: 'Diagnósticos cargados', level: 'info', message: 'Respuesta completa de los endpoints de observabilidad.' };
    }
    const diagnosticsAvailable = !!diagnostics;
    const diagnosticsNotConsultedFlag = !!diagnosticsNotConsulted && !diagnostics;
    const diagnosticsFailedFlag = !!diagnosticsError && !diagnostics;

    const experiment = experimentPresentation(trial || (diagnostics && diagnostics.experiment) || null);
    const qualityReport = quality || (diagnostics && diagnostics.data_quality) || null;
    const historicalImport = (qualityReport && qualityReport.historical_import)
      || (diagnostics && diagnostics.data_quality && diagnostics.data_quality.historical_import)
      || (qualityReport && qualityReport.sources && qualityReport.sources.snapshots && qualityReport.sources.snapshots.historical_import)
      || null;
    const lineageReport = (qualityReport && qualityReport.lineage)
      || (diagnostics && diagnostics.data_quality && diagnostics.data_quality.lineage)
      || (qualityReport && qualityReport.sources && qualityReport.sources.snapshots && qualityReport.sources.snapshots.lineage)
      || null;
    const legacyTrialReport = (qualityReport && qualityReport.legacy_trial)
      || (diagnostics && diagnostics.data_quality && diagnostics.data_quality.legacy_trial)
      || (qualityReport && qualityReport.sources && qualityReport.sources.snapshots && qualityReport.sources.snapshots.legacy_trial)
      || null;
    const qualityAggregatePolicy = (qualityReport && qualityReport.quality_aggregate_policy)
      || (diagnostics && diagnostics.data_quality && diagnostics.data_quality.quality_aggregate_policy)
      || null;
    const calibration = (diagnostics && diagnostics.calibration) || (data.calibration || null);
    const sources = (qualityReport && qualityReport.sources) || {};
    const badges = []
      .concat(Array.isArray(qualityReport && qualityReport.badges) ? qualityReport.badges : [])
      .concat(calibration && Array.isArray(calibration.badges) ? calibration.badges : []);
    const incidents = dedupeIncidents(badges, sources);
    const sourceViews = Object.keys(sources).map(function (name) {
      const report = sources[name] || {};
      const availability = availabilityPresentation(report, report.badges);
      return {
        name,
        label: sourceLabel(name),
        report,
        availability,
        badges: Array.isArray(report.badges) ? report.badges : []
      };
    });
    const scheduleDetails = (sources.schedule && sources.schedule.details) || {};
    const availabilityDetails = (sources.availability && sources.availability.details) || {};
    const flags = {
      scheduleConflict: Number(scheduleDetails.conflicts || 0) > 0 ||
        ['conflict'].includes((sources.schedule && (sources.schedule.availability_status || sources.schedule.status)) || '') ||
        (Array.isArray(scheduleDetails.discrepancies) && scheduleDetails.discrepancies.some(d => d && d.status === 'conflict')),
      availabilityMissing: (sources.availability && ['missing', 'not_consulted'].includes(sources.availability.availability_status || sources.availability.status)) || Number(sources.availability && sources.availability.missing_rate || 0) >= 1,
      availabilityNotSubmitted: Number(availabilityDetails.team_event_records_not_submitted ?? availabilityDetails.not_submitted_cells ?? 0) > 0,
      snapshotBroken: badges.some(b => ['snapshots_broken_reference', 'snapshots_missing', 'predictions_without_snapshot', 'observations_without_snapshot', 'unclassified_provenance', 'legacy_trial_archive_invalid'].includes(b && b.code)),
      staleData: sourceViews.some(s => s.report && (s.report.fresh === false || s.availability.status === 'stale')),
      criticalBadges: badges.filter(b => b && b.level === 'critical')
    };
    const sample = calibration ? {
      n_predictions: calibration.n_predictions ?? 0,
      n_resolved: calibration.n_resolved ?? 0,
      n_pending: calibration.n_pending ?? 0,
      sample_status: calibration.sample_status || (calibration.n_resolved ? 'available' : 'no_resolved_results'),
      metric_status: calibration.metric_status || 'not_computable_no_results',
      min_sample: calibration.min_calibration_sample ?? 250,
      insufficient: calibration.sample_status === 'insufficient_sample' || calibration.metric_status === 'diagnostic_only_insufficient_sample',
      pending_excluded: calibration.pending_excluded_from_metrics !== false,
      period: calibration.evaluated_period || null,
      probability_source: calibration.probability_source || 'model_probability_recorded_at_issue'
    } : null;
    const predictions = (diagnostics && Array.isArray(diagnostics.predictions) ? diagnostics.predictions : (data.predictions || []));
    const observations = (diagnostics && Array.isArray(diagnostics.observations) ? diagnostics.observations : (data.observations || []));
    return {
      state,
      partial,
      limited: state.kind === 'limited',
      issues,
      notConsulted,
      diagnosticsAvailable,
      diagnosticsNotConsulted: diagnosticsNotConsultedFlag,
      diagnosticsFailed: diagnosticsFailedFlag,
      pending: {
        count: sample ? sample.n_pending : 0,
        resolved: sample ? sample.n_resolved : 0,
        minSample: sample ? sample.min_sample : 250,
        insufficient: !!(sample && sample.insufficient)
      },
      experiment,
      model: (diagnostics && diagnostics.model) || null,
      quality: qualityReport,
      historicalImport,
      lineageReport,
      legacyTrialReport,
      qualityAggregatePolicy,
      calibration,
      sample,
      sources: sourceViews,
      badges,
      incidents,
      flags,
      predictions: predictions.map(function (p) {
        const population = p.population || null;
        return {
          ...p,
          populationLabel: population === 'legacy_imported' ? 'Historial importado legacy'
            : population === 'diagnostic' ? 'Diagnóstico (sin experimento)'
            : population === 'prospective' ? 'Prospectivo identificado'
            : population === 'unclassified' ? 'Procedencia no clasificada'
            : null,
          experimentDisplay: p.experiment_id
            ? p.experiment_id
            : (population === 'diagnostic' ? 'Sin experimento (diagnóstico)'
              : population === 'legacy_imported' ? 'Historial importado legacy (sin experimento)'
              : population === 'unclassified' ? 'Procedencia no clasificada'
              : 'No registrado'),
          probabilityRows: probabilityRows(p),
          resolution: resolutionPresentation(p.resolution_status),
          issuedDisplay: formatTimestamp(p.issued_at, 'UTC'),
          snapshotDisplay: p.snapshot_reference_status === 'missing'
            ? 'Sin referencia de snapshot'
            : (p.snapshot_reference_status === 'broken'
              ? `Snapshot #${p.snapshot_id ?? '?'} inexistente`
              : (p.snapshot_present ? `Snapshot #${p.snapshot_id ?? '?'} (${snapshotKindLabel(p.snapshot_kind)})` : (p.snapshot_id ? `Snapshot #${p.snapshot_id} ausente` : 'Snapshot no registrado')))
        };
      }),
      observations: observations.map(function (o) {
        const population = o.population || null;
        return {
          ...o,
          populationLabel: population === 'legacy_imported' ? 'Historial importado legacy'
            : population === 'diagnostic' ? 'Diagnóstico (sin experimento)'
            : population === 'prospective' ? 'Prospectivo identificado'
            : population === 'unclassified' ? 'Procedencia no clasificada'
            : null,
          experimentDisplay: o.experiment_id
            ? o.experiment_id
            : (population === 'diagnostic' ? 'Sin experimento (diagnóstico)'
              : population === 'legacy_imported' ? 'Historial importado legacy (sin experimento)'
              : population === 'unclassified' ? 'Procedencia no clasificada'
              : 'No registrado'),
          probabilityRows: probabilityRows({ raw_probability: o.raw_probability, decision_probability: null, calibrated_probability: o.calibrated_probability, market_probability: o.market_probability }),
          resolution: resolutionPresentation(o.resolution_status),
          issuedDisplay: formatTimestamp(o.issued_at, 'UTC'),
          snapshotDisplay: o.snapshot_reference_status === 'missing'
            ? 'Sin referencia de snapshot'
            : (o.snapshot_reference_status === 'broken'
              ? `Snapshot #${o.snapshot_id ?? '?'} inexistente`
              : (o.snapshot_present ? `Snapshot #${o.snapshot_id ?? '?'} (${snapshotKindLabel(o.snapshot_kind)})` : (o.snapshot_id ? `Snapshot #${o.snapshot_id} ausente` : 'Snapshot no registrado')))
        };
      }),
      loadedAt: data.loadedAt || null
    };
  }

  function renderStateRegion(model) {
    const s = model.state || { kind: 'no_data' };
    const role = ['error_endpoint', 'partial'].includes(s.kind) ? 'alert' : 'status';
    const cls = s.kind === 'error_endpoint' ? 'obs-state obs-state--error' :
      s.kind === 'partial' || s.kind === 'limited' || s.kind === 'no_data' ? 'obs-state obs-state--warning' :
      s.kind === 'loading' ? 'obs-state obs-state--loading' : 'obs-state obs-state--info';
    const details = (model.issues || []).concat(model.notConsulted || []);
    let extra = '';
    if (details.length && !['ready', 'loading'].includes(s.kind)) {
      extra = `<details class="alert-details"><summary>Ver detalle técnico (${details.length})</summary><ul class="obs-issue-list">` +
        details.map(i => `<li><strong>${escapeHtml(sourceLabel(i.source))}:</strong> ${escapeHtml(i.message)}</li>`).join('') +
        `</ul></details>`;
    }
    return `<div class="${cls}" role="${role}" aria-live="polite" data-state="${escapeHtml(s.kind)}">` +
      `<strong class="obs-state-title">${escapeHtml(s.label)}</strong>` +
      `<span class="obs-state-message">${escapeHtml(s.message || '')}</span>${extra}</div>`;
  }

  function renderExperimentCard(model) {
    const e = model.experiment || {};
    const p = e.preflight || preflightPresentation(null);
    const legacy = e.legacy_trial && e.legacy_trial.is_legacy ? e.legacy_trial : null;
    const statusLevel = e.level || 'warning';
    const expState = e.experimental_state || e.state || 'not_activated';
    const expLabel = e.experimental_label || e.label || 'Estado experimental desconocido';
    const notActivated = expState === 'not_activated';
    const mainKv = (notActivated || legacy)
      ? `<div class="obs-kv">
          <div><span class="obs-k">Experiment ID</span><span class="obs-v">${idHtml(e.experiment_id, 'experiment ID')}</span></div>
          <div><span class="obs-k">Ventana prospectiva</span><span class="obs-v">Sin ventana prospectiva moderna</span></div>
          <div><span class="obs-k">Fingerprint del experimento moderno</span><span class="obs-v">${idHtml(e.model_fingerprint, 'fingerprint')}</span></div>
          <div><span class="obs-k">Data snapshot ID</span><span class="obs-v mono">${escapeHtml(e.data_snapshot_id == null ? 'No registrado' : String(e.data_snapshot_id))}</span></div>
        </div>`
      : `<div class="obs-kv">
          <div><span class="obs-k">Experiment ID</span><span class="obs-v">${idHtml(e.experiment_id, 'experiment ID')}</span></div>
          <div><span class="obs-k">Inicio (America/Bogota)</span><span class="obs-v mono" title="${escapeHtml(e.started_at || '')}">${escapeHtml(formatTimestamp(e.started_at, 'America/Bogota'))}</span></div>
          <div><span class="obs-k">Fin de emisión (America/Bogota)</span><span class="obs-v mono" title="${escapeHtml(e.ends_at || '')}">${escapeHtml(formatTimestamp(e.ends_at, 'America/Bogota'))}</span></div>
          <div><span class="obs-k">Cerrado el (UTC)</span><span class="obs-v mono">${escapeHtml(formatTimestamp(e.closed_at, 'UTC'))}</span></div>
          <div><span class="obs-k">Fingerprint del modelo</span><span class="obs-v">${idHtml(e.model_fingerprint, 'fingerprint')}</span></div>
          <div><span class="obs-k">Data snapshot ID</span><span class="obs-v mono">${escapeHtml(e.data_snapshot_id == null ? 'No registrado' : String(e.data_snapshot_id))}</span></div>
        </div>`;
    const preflightReasons = (p.reasons || []).concat(
      (p.state === 'blocked' ? (p.unverified_reasons || []).filter(r => !(p.reasons || []).includes(r)) : [])
    );
    const reasonHtml = preflightReasons.length
      ? `<ul class="obs-reason-list">${preflightReasons.map(r => `<li><code class="obs-tech-code">${escapeHtml(String(r))}</code></li>`).join('')}</ul>`
      : '';
    const preflightMeta = [
      p.generated_at ? `<div><span class="obs-k">Generado (UTC)</span><span class="obs-v mono">${escapeHtml(formatTimestamp(p.generated_at, 'UTC'))}</span></div>` : '',
      p.expires_at ? `<div><span class="obs-k">Vence (UTC)</span><span class="obs-v mono">${escapeHtml(formatTimestamp(p.expires_at, 'UTC'))}</span></div>` : '',
      p.age_seconds != null ? `<div><span class="obs-k">Antigüedad del reporte</span><span class="obs-v mono">${escapeHtml(String(Math.round(Number(p.age_seconds) / 60)))} min (máx. ${escapeHtml(String(Math.round(Number(p.max_age_seconds || 900) / 60)))} min)</span></div>` : '',
      p.report_snapshot_id != null ? `<div><span class="obs-k">Snapshot del reporte</span><span class="obs-v mono">#${escapeHtml(String(p.report_snapshot_id))}</span></div>` : ''
    ].filter(Boolean).join('');
    const legacyBlock = legacy
      ? `<div class="obs-subsection obs-legacy-trial${legacy.valid ? '' : ' obs-legacy-trial--error'}" data-section="legacy-trial">
          <div class="obs-subhead-row"><h3>Trial histórico</h3><span class="obs-badge obs-badge--${legacy.valid ? 'info' : 'critical'}" role="status">${escapeHtml(legacy.valid ? 'Archivo íntegro' : 'Archivo inválido')}</span></div>
          <p class="obs-note${legacy.valid ? '' : ' obs-note--error'}"><strong>${escapeHtml(legacy.label)}</strong></p>
          <div class="obs-kv">
            <div><span class="obs-k">Identidad</span><span class="obs-v mono">${escapeHtml(legacy.identity_status || 'legacy_unidentified')}</span></div>
            <div><span class="obs-k">Cierre</span><span class="obs-v mono">${escapeHtml(legacy.close_kind || 'legacy_unidentified')}</span></div>
            <div><span class="obs-k">Archivo (snapshot)</span><span class="obs-v mono">${legacy.archive_snapshot_id == null ? 'No registrado' : `#${escapeHtml(String(legacy.archive_snapshot_id))}`} · ${legacy.archive_snapshot_present === false ? 'ausente' : 'presente'}</span></div>
            <div><span class="obs-k">Cerrado el (UTC)</span><span class="obs-v mono">${escapeHtml(formatTimestamp(legacy.closed_at, 'UTC'))}</span></div>
            <div><span class="obs-k">SHA-256 fila original</span><span class="obs-v">${idHtml(legacy.original_row_sha256, 'SHA-256')}</span></div>
            <div><span class="obs-k">Política de archivo</span><span class="obs-v mono">${escapeHtml(legacy.archive_policy || 'legacy_unidentified_archive_v1')}</span></div>
          </div>
          ${legacy.close_reason ? `<p class="obs-xs obs-muted">Motivo de cierre: ${escapeHtml(legacy.close_reason)}</p>` : ''}
          ${legacy.issues && legacy.issues.length ? `<div class="obs-alert-inline obs-alert-inline--error"><strong>Errores de archivo:</strong><ul class="obs-reason-list">${legacy.issues.map(x => `<li><code class="obs-tech-code">${escapeHtml(String(x))}</code></li>`).join('')}</ul></div>` : ''}
          <p class="obs-note">Excluido del denominador de experimentos modernos; sin identidad prospectiva. Sus predicciones históricas no pertenecen a un experimento nuevo y no se les asignan snapshots retroactivos.</p>
        </div>`
      : '';
    return `<section class="obs-card" aria-labelledby="obs-experiment-title">
      <div class="obs-card-head"><div><span class="obs-eyebrow">Prueba prospectiva</span><h2 id="obs-experiment-title">Estado del experimento</h2></div>
        <span class="obs-badge obs-badge--${escapeHtml(statusLevel)}" role="status" aria-label="${escapeHtml(expLabel)}">${escapeHtml(expLabel)}</span></div>
      ${mainKv}
      ${notActivated && !legacy ? '<p class="obs-note">Aún no activado: no existe ventana prospectiva moderna ni evidencia atribuible a un experimento. La activación requiere preflight READY vigente y una decisión explícita separada.</p>' : ''}
      ${e.state === 'blocked' ? `<p class="obs-note obs-note--warning">Condición operativa bloqueada${e.blocked_reasons && e.blocked_reasons.length ? ': ' + escapeHtml(e.blocked_reasons.join(' · ')) : ''}. No hay evidencia prospectiva válida.</p>` : ''}
      ${e.compatible === false && expState !== 'open' ? '<p class="obs-note obs-note--warning">Cambió el fingerprint o la configuración del modelo respecto al experimento; las recomendaciones quedan pausadas y no se reanudan sin rebaseline explícito.</p>' : ''}
      ${e.closed && expState === 'closed' ? `<p class="obs-note">Experimento cerrado${e.close_reason ? `: ${escapeHtml(e.close_reason)}` : ''}. Las recomendaciones no se rehabilitan sin un rebaseline explícito.</p>` : ''}
      <div class="obs-subsection" data-section="preflight">
        <div class="obs-subhead-row"><h3>Preflight</h3><span class="obs-badge obs-badge--${escapeHtml(p.level || 'warning')}" role="status">${escapeHtml(p.label)}</span></div>
        ${preflightMeta ? `<div class="obs-kv">${preflightMeta}</div>` : ''}
        <p class="obs-note${p.state === 'blocked' || p.state === 'expired' ? ' obs-note--warning' : ''}">${escapeHtml(p.note || '')}</p>
        ${reasonHtml}
      </div>
      ${legacyBlock}
      ${e.paused ? '<p class="obs-note obs-note--warning">Recomendaciones pausadas por la política existente. Esta vista no modifica la política ni los pesos.</p>' : ''}
    </section>`;
  }

  function renderHistoricalImportSection(model) {
    const h = model.historicalImport || (model.quality && model.quality.historical_import) || null;
    if (!h || !h.present) return '';
    const pred = h.predictions || {};
    const obs = h.observations || {};
    const sets = (h.evidence && Array.isArray(h.evidence.sets)) ? h.evidence.sets : [];
    const setsHtml = sets.length
      ? `<details class="obs-details"><summary>Evidencia verificable de importación (${sets.length} conjunto(s))</summary>
          <ul class="obs-evidence-list">${sets.map(s => `<li><code class="obs-tech-code">${escapeHtml(s.set_id)}</code> · ${escapeHtml(s.population || '')} · ${escapeHtml(s.row_type || '')} · ${escapeHtml(s.policy || '')} · registrado ${escapeHtml(formatTimestamp(s.registered_at, 'UTC'))} · evidencia SHA-256 <code>${escapeHtml(shortId(s.evidence_sha256 || ''))}</code><details class="obs-tech-json"><summary>Ver evidencia</summary><pre>${escapeHtml(JSON.stringify(s.evidence || {}, null, 2))}</pre></details></li>`).join('')}</ul></details>`
      : '';
    return `<section class="obs-card obs-history-card" data-section="historical-import" aria-labelledby="obs-history-title">
      <div class="obs-card-head"><div><span class="obs-eyebrow">Historial importado</span><h2 id="obs-history-title">Historial importado</h2></div>
        <span class="obs-badge obs-badge--info" role="status">Limitación histórica</span></div>
      <p class="obs-note">${escapeHtml((h.limitation && h.limitation.message) || 'Historial importado con evidencia de linaje incompleta; queda fuera del nuevo experimento.')} No es una pérdida nueva de datos ni un fallo de los diagnósticos nuevos.</p>
      <div class="obs-metrics">
        <div class="obs-metric"><span>Predicciones importadas</span><strong>${escapeHtml(String(pred.total ?? 0))}</strong><small>IDs verificados contra la copia histórica</small></div>
        <div class="obs-metric"><span>Sin referencia de snapshot</span><strong>${escapeHtml(String(pred.snapshot_reference_missing ?? 0))}</strong><small>Limitación histórica conservada</small></div>
        <div class="obs-metric"><span>Roles de linaje faltantes</span><strong>${escapeHtml(String(pred.lineage_roles_missing ?? 0))}</strong><small>Esquema histórico sin prediction_lineage</small></div>
        <div class="obs-metric"><span>Linaje completo verificable</span><strong>${escapeHtml(String(pred.complete_verifiable_lineage ?? 0))}</strong><small>No se declara reconstruible sin evidencia</small></div>
        <div class="obs-metric"><span>Observaciones importadas</span><strong>${escapeHtml(String(obs.total ?? 0))}</strong><small>La copia histórica no tenía tabla de observaciones</small></div>
      </div>
      <p class="obs-note">Estas filas quedan fuera de cualquier experimento prospectivo nuevo. No se les asignan snapshots ni linaje retroactivo y sus conteos no alimentan el estado agregado de fallos nuevos.</p>
      ${setsHtml}
    </section>`;
  }

  function _lineageTable(rows, title) {
    const populations = ['legacy_imported', 'diagnostic', 'prospective', 'unclassified'];
    const labels = {
      legacy_imported: 'Historial importado (legacy_imported)',
      diagnostic: 'Diagnóstico nuevo (diagnostic)',
      prospective: 'Prospectivo identificado (prospective)',
      unclassified: 'Sin clasificar (unclassified)'
    };
    const body = populations.map(function (pop) {
      const s = (rows && rows.populations && rows.populations[pop]) || {};
      const replayNotExec = s.replay_not_executed != null ? s.replay_not_executed : s.total ?? 0;
      return `<tr data-population="${pop}"><th scope="row">${escapeHtml(labels[pop])}</th>` +
        `<td>${escapeHtml(String(s.total ?? 0))}</td>` +
        `<td>${escapeHtml(String(s.snapshot_reference_missing ?? 0))}</td>` +
        `<td>${escapeHtml(String(s.snapshot_reference_broken ?? 0))}</td>` +
        `<td>${escapeHtml(String(s.existing_reference_inputs_insufficient ?? 0))}</td>` +
        `<td>${escapeHtml(String(s.lineage_roles_missing ?? 0))}</td>` +
        `<td>${escapeHtml(String(s.snapshot_after_issue ?? 0))}</td>` +
        `<td>${escapeHtml(String(s.fingerprint_or_digest_incompatible ?? 0))}</td>` +
        `<td>${escapeHtml(String(s.complete_verifiable_lineage ?? 0))}</td>` +
        `<td>${escapeHtml(String(s.replay_verifiable ?? 0))} / ${escapeHtml(String(s.replay_not_verifiable ?? 0))} / ${escapeHtml(String(replayNotExec))}</td></tr>`;
    }).join('');
    return `<h3 class="obs-subhead">${escapeHtml(title)}</h3>
      <p class="obs-xs muted scroll-hint">En pantallas estrechas, desliza horizontalmente dentro de la tabla para ver todas las columnas.</p>
      <div class="obs-table-wrap" tabindex="0" role="region" aria-label="Tabla de linaje por población: ${escapeHtml(title)}">
        <table class="obs-table obs-lineage-table" aria-label="Linaje por población ${escapeHtml(title)}">
          <thead><tr><th scope="col">Población</th><th scope="col">Total</th><th scope="col">Sin ref.</th><th scope="col">Ref. inexistente</th><th scope="col">Inputs insuf.</th><th scope="col">Roles faltantes</th><th scope="col">Snapshot posterior</th><th scope="col">Fingerprint/digest incompatible</th><th scope="col">Linaje completo</th><th scope="col">Replay verif. / no verif. / no ejec.</th></tr></thead>
          <tbody>${body}</tbody>
        </table>
      </div>`;
  }

  function renderLineagePopulationSection(model) {
    const l = model.lineageReport || (model.quality && model.quality.lineage) || null;
    if (!l) return '';
    const failures = l.real_failures || {};
    const failureItems = Object.entries(failures).filter(([, v]) => Number(v) > 0)
      .map(([k, v]) => `<li><code class="obs-tech-code">${escapeHtml(k)}</code>: ${escapeHtml(String(v))}</li>`).join('');
    const policy = model.qualityAggregatePolicy || (model.quality && model.quality.quality_aggregate_policy) || null;
    const replay = l.replay || {};
    const legacy = l.historical_import || {};
    const histPred = legacy.predictions || {};
    const histObs = legacy.observations || {};
    const modern = l.modern_experiments || {};
    const obsContract = l.observation_lineage || {};
    const obsTotals = obsContract.totals || {};
    const postIncomplete = Number(obsTotals.post_contract_incomplete ?? 0);
    const predictionRuleText = 'Una predicción es reconstruible solo si existe su referencia primaria, están presentes los 8 roles de linaje, los hashes y el fingerprint son compatibles, los snapshots se capturaron antes de la emisión y el manifiesto de ejecución está completo; el snapshot de datos por sí solo no basta.';
    const observationRuleText = 'Una observación es reconstruible solo si su registro durable de linaje la enlaza a un manifiesto de ejecución completo, al snapshot de picks y al snapshot crudo existentes, a referencias de snapshot protegidas, a un digest de fila coincidente y a un fingerprint compatible. Las observaciones anteriores al contrato sin esa evidencia exacta permanecen como reconstrucción limitada; las emitidas después sin linaje completo son un fallo nuevo crítico.';
    const relationshipVisibleText = 'Cada observación queda enlazada de forma inmutable con su ejecución (inputs, configuración, reloj y fingerprint), con el snapshot de picks donde están la oferta y las filas originales, con las referencias de snapshot protegidas y con el resultado confirmado posterior.';
    const preLimitedCount = Number(obsTotals.pre_contract_reconstruction_limited ?? 0);
    const preTotalCount = Number(obsTotals.pre_contract_total ?? 0);
    const backfilledCount = Number(obsTotals.pre_contract_backfill_complete ?? 0);
    const obsScopeText = `Alcance: ${preTotalCount} observaciones anteriores al contrato (${backfilledCount} reconstruidas exactamente desde su manifiesto y ${preLimitedCount} con evidencia faltante: manifiesto/inputs completos verificables). Implicación: las limitadas no se declaran reconstruibles ni cuentan como fallo nuevo; las nuevas con linaje incompleto sí son un fallo crítico.`;
    const obsContractHtml = obsContract.policy ? `<div class="obs-subsection" data-section="observation-lineage-contract">
      <div class="obs-subhead-row"><h3>Reconstrucción de observaciones</h3>
        <span class="obs-badge obs-badge--${postIncomplete > 0 ? 'critical' : 'info'}" role="status">${escapeHtml(postIncomplete > 0 ? `${postIncomplete} nueva(s) incompleta(s)` : 'Contrato durable activo')}</span></div>
      <div class="obs-metrics">
        <div class="obs-metric"><span>Anteriores al contrato</span><strong>${escapeHtml(String(obsTotals.pre_contract_total ?? 0))}</strong><small>Reconstruidas exactamente desde manifiesto: ${escapeHtml(String(obsTotals.pre_contract_backfill_complete ?? 0))}</small></div>
        <div class="obs-metric"><span>Reconstrucción limitada</span><strong>${escapeHtml(String(obsTotals.pre_contract_reconstruction_limited ?? 0))}</strong><small>Snapshot crudo existente; sin manifiesto/inputs completos</small></div>
        <div class="obs-metric"><span>Emitidas después del contrato</span><strong>${escapeHtml(String(obsTotals.post_contract_total ?? 0))}</strong><small>Completas: ${escapeHtml(String(obsTotals.post_contract_complete ?? 0))} · incompletas: ${escapeHtml(String(obsTotals.post_contract_incomplete ?? 0))}</small></div>
        <div class="obs-metric"><span>Contradicciones de metadatos</span><strong>${escapeHtml(String(obsTotals.observation_lineage_metadata_mismatch ?? 0))}</strong><small>Fila, manifiesto, picks o referencias</small></div>
      </div>
      <p class="obs-xs obs-muted">${escapeHtml(relationshipVisibleText)}</p>
      <p class="obs-xs obs-muted">${escapeHtml(obsScopeText)}</p>
      <details class="obs-details" data-section="observation-lineage-technical"><summary>Detalle técnico del contrato de linaje</summary>
        <dl class="obs-tech-grid">
          <div><dt>Política</dt><dd><code>${escapeHtml(obsContract.policy)}</code></dd></div>
          <div><dt>Política de backfill</dt><dd><code>${escapeHtml(obsContract.backfill_policy || 'no registrada')}</code></dd></div>
          <div><dt>Relación técnica</dt><dd><code>${escapeHtml(obsContract.relationship || '')}</code></dd></div>
          <div><dt>Regla de reconstrucción de predicciones</dt><dd>${escapeHtml(l.reconstruction_rule || '')}</dd></div>
          <div><dt>Regla de reconstrucción de observaciones</dt><dd>${escapeHtml(l.observation_rule || '')}</dd></div>
        </dl>
      </details>
      ${postIncomplete > 0 ? `<p class="obs-alert-inline obs-alert-inline--error">Hay ${escapeHtml(String(postIncomplete))} observación(es) emitidas después del contrato sin linaje de ejecución completo; se contabilizan como fallo nuevo, fuera de la limitación histórica.</p>` : ''}
    </div>` : '';
    return `<section class="obs-card obs-lineage-card" data-section="lineage-populations" aria-labelledby="obs-lineage-title">
      <div class="obs-card-head"><div><span class="obs-eyebrow">Linaje y procedencia</span><h2 id="obs-lineage-title">Conteos por población e integridad</h2></div>
        <span class="obs-badge obs-badge--${Object.values(failures).some(v => Number(v) > 0) ? 'error' : 'info'}" role="status">${Object.values(failures).some(v => Number(v) > 0) ? 'Fallos reales activos' : 'Sin fallos reales activos'}</span></div>
      <p class="obs-note">Una predicción solo es reconstruible con su referencia primaria existente, los 8 roles de linaje, hashes y fingerprint compatibles, snapshots previos a la emisión y manifiesto de ejecución completo; una observación solo lo es si su registro durable de linaje la enlaza con esa ejecución y sus evidencias exactas.</p>
      ${_lineageTable(l.predictions || {}, 'Predicciones')}
      ${_lineageTable(l.observations || {}, 'Observaciones')}
      ${obsContractHtml}
      <div class="obs-kv">
        <div><span class="obs-k">Replay verificable</span><span class="obs-v mono">${escapeHtml(String(replay.verifiable ?? 0))}</span></div>
        <div><span class="obs-k">Replay no verificable</span><span class="obs-v mono">${escapeHtml(String(replay.not_verifiable ?? 0))}</span></div>
        <div><span class="obs-k">Replay no ejecutado</span><span class="obs-v mono">${escapeHtml(String(replay.not_executed ?? 0))}</span></div>
        <div><span class="obs-k">Ejecutados por este reporte</span><span class="obs-v mono">${escapeHtml(String(replay.executed ?? 0))}</span></div>
        <div><span class="obs-k">Historial importado: sin ref.</span><span class="obs-v mono">${escapeHtml(String(histPred.snapshot_reference_missing ?? 0))} / ${escapeHtml(String(histObs.snapshot_reference_missing ?? 0))}</span></div>
        <div><span class="obs-k">Historial importado: linaje completo</span><span class="obs-v mono">${escapeHtml(String(histPred.complete_verifiable_lineage ?? 0))} / ${escapeHtml(String(histObs.complete_verifiable_lineage ?? 0))}</span></div>
        <div><span class="obs-k">Experimentos modernos (denominador)</span><span class="obs-v mono">${escapeHtml(String(modern.total ?? 0))} · sin seed ${escapeHtml(String(modern.missing_seed ?? 0))} · fingerprint incompatible ${escapeHtml(String(modern.fingerprint_incompatible ?? 0))}</span></div>
      </div>
      <p class="obs-xs obs-muted">${escapeHtml(modern.denominator || 'El trial histórico archivado queda excluido del denominador de experimentos modernos.')}</p>
      <p class="obs-xs obs-muted">${escapeHtml(replay.definition || '')}</p>
      ${failureItems ? `<details class="obs-details"><summary>Fallos reales contabilizados (${Object.values(failures).filter(v => Number(v) > 0).length} categorías)</summary><ul class="obs-reason-list">${failureItems}</ul></details>` : '<p class="obs-ok-note">Sin fallos reales en los diagnósticos nuevos, referencias o experimentos modernos.</p>'}
      ${policy ? `<details class="obs-details"><summary>Política de estado agregado y alcance</summary><p class="obs-xs">${escapeHtml(policy.calculation || '')}</p><p class="obs-xs mono">policy=${escapeHtml(policy.policy || '')} · scope=${escapeHtml(policy.scope || 'global')}</p></details>` : ''}
    </section>`;
  }

  function renderIncidentDetail(incident) {
    const details = incident.details || {};
    const discrepancyRows = Array.isArray(details.discrepancies) ? details.discrepancies : [];
    const discrepancyHtml = discrepancyRows.length ? `<div class="obs-incident-subsection"><h4>Partidos afectados</h4><ul class="obs-discrepancy-list">` +
      discrepancyRows.map(d => {
        const diff = Number(d.difference_minutes);
        const tol = Number(d.tolerance_minutes);
        const times = [
          d.provider_start_time ? `Proveedor: ${formatTimestamp(d.provider_start_time, 'UTC')}` : null,
          d.nba_start_time ? `NBA: ${formatTimestamp(d.nba_start_time, 'UTC')}` : null
        ].filter(Boolean).join(' · ');
        const metrics = `${Number.isFinite(diff) ? `${diff.toLocaleString('es-CO', { maximumFractionDigits: 1 })} min de diferencia` : 'diferencia no disponible'}${Number.isFinite(tol) ? ` · tolerancia ${tol.toLocaleString('es-CO', { maximumFractionDigits: 1 })} min` : ''}`;
        const selected = d.provider_selected ? providerLabel(d.provider_selected) : 'No registrado';
        const reason = d.selection_reason ? reconciliationReasonLabel(d.selection_reason) : 'No registrada';
        const rawProvider = d.provider_selected ? `<code class="obs-tech-code">${escapeHtml(d.provider_selected)}</code>` : '';
        const rawReason = d.selection_reason ? `<code class="obs-tech-code">${escapeHtml(d.selection_reason)}</code>` : '';
        return `<li><strong>${escapeHtml(d.match_key || 'Partido sin clave')}</strong> · ${escapeHtml(metrics)} · proveedor usado: ${escapeHtml(selected)} ${rawProvider} · motivo: ${escapeHtml(reason)} ${rawReason}${times ? `<span class="obs-xs obs-muted">${escapeHtml(times)}</span>` : ''}</li>`;
      }).join('') + '</ul></div>' : '';
    const conflictRows = Array.isArray(details.conflicts) && incident.technicalCode === 'injuries_source_conflict'
      ? details.conflicts : [];
    const conflictBreakdown = details.conflict_breakdown || {};
    const conflictHtml = conflictRows.length ? `<div class="obs-incident-subsection obs-conflict-subsection" data-section="injury-conflicts">
      <h4>Conflictos ESPN vs reporte oficial (${conflictRows.length})</h4>
      <p class="obs-xs obs-muted">Se conserva jugador, IDs disponibles, equipo, evento, estado original y normalizado de cada fuente, timestamps y regla. No se elige el estado más favorable. ${escapeHtml(conflictBreakdown.identity_or_normalization_rule || 'La normalización agrupa etiquetas del mismo bloque GAME_TIME_UNCERTAIN sin afirmar equivalencia clínica; equipos distintos o nombres ambiguos se conservan como asociación dudosa.')} Alcance: ${escapeHtml(JSON.stringify(conflictBreakdown.by_category || {}))}.</p>
      <ul class="obs-conflict-list">${conflictRows.map(c => `<li class="obs-conflict-item" data-category="${escapeHtml(c.category || '')}">
        <strong>${escapeHtml(c.player || c.canonical_player || 'Jugador')}</strong> · ${escapeHtml(c.event || 'Sin evento')} · equipo ESPN ${escapeHtml(c.espn_team || 'n/d')} / oficial ${escapeHtml(c.official_team || 'n/d')}
        <div class="obs-conflict-status"><code>${escapeHtml(c.espn_status_original || '')}</code> → <code>${escapeHtml(c.espn_status_normalized || '')}</code> (ESPN, ${escapeHtml(formatTimestamp(c.espn_updated_at, 'UTC'))}) · <code>${escapeHtml(c.official_status_original || '')}</code> → <code>${escapeHtml(c.official_status_normalized || '')}</code> (oficial, ${escapeHtml(formatTimestamp(c.official_updated_at || c.official_report_at, 'UTC'))})</div>
        <div class="obs-xs obs-muted">Categoría: <code>${escapeHtml(c.category || '')}</code> · regla: <code>${escapeHtml(c.rule || '')}</code> · asociación: <code>${escapeHtml(c.association_status || 'n/d')}</code> · Δ fuente→oficial: ${c.time_delta_minutes_espn_to_official != null ? escapeHtml(String(c.time_delta_minutes_espn_to_official)) + ' min' : 'n/d'} · oportunidad actual: ${c.affects_current_opportunity ? 'sí' : 'no'} (${escapeHtml(String(c.props_count_for_event ?? 0))} props en evento) · IDs ESPN ${escapeHtml(String(c.espn_player_id ?? 'n/d'))} / oficial ${escapeHtml(String(c.official_player_id ?? 'n/d'))}</div>
        ${c.rule_description ? `<div class="obs-xs obs-muted">${escapeHtml(c.rule_description)}</div>` : ''}
      </li>`).join('')}</ul>
    </div>` : '';
    const technicalText = [
      `Fuente técnica: ${incident.technicalSource}`,
      `Código: ${incident.technicalCode}`,
      `Nivel: ${incident.level}`,
      `Alcance: ${incident.scope}`,
      `Observado: ${incident.observed_at || 'No registrado'}`,
      `Snapshot ID: ${incident.snapshot_id ?? 'No registrado'}`,
      `Mensaje original: ${incident.originalMessage}`,
      `Ocurrencias: ${incident.occurrences || 1}`,
      `Detalles: ${JSON.stringify(details, null, 2)}`
    ].join('\n');
    return `<details class="obs-incident-details">
      <summary>Detalle técnico y códigos</summary>
      ${discrepancyHtml}
      ${conflictHtml}
      <dl class="obs-tech-grid">
        <div><dt>Fuente técnica</dt><dd><code>${escapeHtml(incident.technicalSource)}</code></dd></div>
        <div><dt>Código</dt><dd><code>${escapeHtml(incident.technicalCode)}</code></dd></div>
        <div><dt>Nivel</dt><dd><code>${escapeHtml(incident.level)}</code></dd></div>
        <div><dt>Observado (UTC)</dt><dd>${escapeHtml(formatTimestamp(incident.observed_at, 'UTC'))}</dd></div>
        <div><dt>Mensaje original</dt><dd>${escapeHtml(incident.originalMessage)}</dd></div>
        ${['availability', 'injuries'].includes(incident.technicalSource) ? '<div><dt>Política R7</dt><dd>La ausencia o el fallo de un reporte de disponibilidad nunca implica jugador saludable; se registra como desconocido.</dd></div>' : ''}
      </dl>
      <details class="obs-tech-json"><summary>Datos técnicos completos</summary><pre>${escapeHtml(JSON.stringify(details, null, 2))}</pre></details>
      <button type="button" class="obs-copy-btn" data-copy="${escapeHtml(technicalText)}" onclick="copyObservabilityId(this)" aria-label="Copiar detalle técnico de ${escapeHtml(incident.title)}">Copiar detalle técnico</button>
    </details>`;
  }

  function renderQualitySection(model) {
    const incidents = model.incidents || dedupeIncidents(model.badges || []);
    const severityRank = { conflict: 0, failed: 1, missing: 2, stale: 3, partial: 4, not_consulted: 5, available: 6 };
    const orderedSources = [...(model.sources || [])].sort((a, b) =>
      (severityRank[a.availability.status] ?? 9) - (severityRank[b.availability.status] ?? 9)
    );
    const incidentAlerts = incidents.length
      ? `<div class="obs-incident-list" aria-label="Incidencias activas">` + incidents.map(function (incident) {
          return `<article class="obs-incident obs-incident--${escapeHtml(incident.level)}" id="${escapeHtml(incident.id)}" data-source="${escapeHtml(incident.technicalSource)}" data-code="${escapeHtml(incident.technicalCode)}">
            <div class="obs-incident-head">
              <span class="obs-badge obs-badge--${escapeHtml(incident.level)}" role="status" aria-label="${escapeHtml(incident.levelLabel)}">${escapeHtml(incident.levelLabel)}</span>
              <h3>${escapeHtml(incident.title)}</h3>
              <span class="obs-incident-source">${escapeHtml(incident.sourceLabel)}</span>
            </div>
            <p class="obs-incident-summary">${escapeHtml(incident.summary)}</p>
            <p class="obs-xs obs-muted">Observado: ${escapeHtml(formatTimestamp(incident.observed_at, 'UTC'))}${incident.snapshot_id != null ? ` · snapshot #${escapeHtml(String(incident.snapshot_id))}` : ''}</p>
            ${renderIncidentDetail(incident)}
          </article>`;
        }).join('') + `</div>`
      : '<p class="obs-ok-note">Sin incidencias activas en las fuentes consultadas.</p>';
    const sourceCards = orderedSources.map(function (s) {
      const a = s.availability;
      const report = s.report || {};
      const sourceIncidents = incidents.filter(i => i.technicalSource === s.name);
      const links = sourceIncidents.length
        ? `<div class="obs-source-links">` + sourceIncidents.map((i, idx) => `<a class="obs-incident-link" href="#${escapeHtml(i.id)}" data-open-detail="${escapeHtml(i.id)}" aria-label="Ver detalle de la incidencia: ${escapeHtml(i.title)}">Ver detalle de la incidencia${sourceIncidents.length > 1 ? ` ${idx + 1}` : ''}</a>`).join('') + `</div>`
        : '<span class="obs-ok-note">Sin incidencias</span>';
      const age = formatAge(report.age_hours);
      const captured = report.captured_at ? `Captura: ${formatTimestamp(report.captured_at, 'UTC')}` : 'Captura no registrada';
      const r7Note = s.name === 'availability' && a.status !== 'available' ? ' Se considera desconocida, nunca saludable.' : '';
      const incidentLine = sourceIncidents.length
        ? `<p class="obs-xs obs-muted">Incidencias activas: ${escapeHtml(sourceIncidents.map(i => i.title).join(' · '))}</p>`
        : '';
      const sourceDetails = report.details && typeof report.details === 'object' ? report.details : {};
      const freshnessText = report.fresh === false ? 'obsoleta' : (report.fresh === true ? 'vigente' : 'no registrada');
      const connectivityText = (a.status === 'failed' || report.status === 'error') ? 'error de fuente'
        : (a.status === 'not_consulted' ? 'no consultada' : (a.status === 'missing' ? 'sin datos' : 'operativa'));
      // Semantic green is reserved for a verified favorable fact: operational
      // connectivity + fresh capture + healthy source without active incidents.
      const operationalFresh = connectivityText === 'operativa' && freshnessText === 'vigente'
        && a.healthy === true && sourceIncidents.length === 0
        && !(Array.isArray(report.badges) && report.badges.length > 0);
      const completenessFacts = [];
      if (s.name === 'availability') {
        completenessFacts.push(`Completitud: ${Number(sourceDetails.team_event_records_submitted ?? sourceDetails.submitted_cells ?? 0)}/${Number(sourceDetails.team_event_records_total ?? sourceDetails.team_cells_total ?? 0)} registros equipo–partido enviados`);
      } else if (s.name === 'injuries') {
        completenessFacts.push(`Completitud: ${Number(sourceDetails.records_count ?? 0)} registros (${Number(sourceDetails.incomplete_records ?? 0)} incompletos)`);
        completenessFacts.push(`Desacuerdos: ${Number(sourceDetails.source_conflicts ?? 0)}`);
      }
      const factsLine = `<p class="obs-xs obs-muted">Conectividad: ${escapeHtml(connectivityText)} · Frescura: ${escapeHtml(freshnessText)}${completenessFacts.length ? ' · ' + escapeHtml(completenessFacts.join(' · ')) : ''}</p>`;
      return `<article class="obs-source" data-source="${escapeHtml(s.name)}">
        <div class="obs-source-head"><h3>${escapeHtml(s.label || sourceLabel(s.name))}</h3>
          <span class="obs-badge obs-badge--${escapeHtml(a.level)}" data-level="${escapeHtml(a.level)}" data-operational-fresh="${operationalFresh ? 'true' : 'false'}" role="status" aria-label="${escapeHtml(a.label + (operationalFresh ? ' (operativa y fresca)' : ''))}">${escapeHtml(a.label)}</span></div>
        <p class="obs-muted">${escapeHtml(a.detail)}${escapeHtml(r7Note)}</p>
        ${factsLine}
        ${incidentLine}
        <p class="obs-xs obs-muted">${escapeHtml(captured)} · ${escapeHtml(age)}</p>
        ${links}
      </article>`;
    }).join('') || '<p class="obs-muted">Sin fuentes de calidad consultadas.</p>';
    return `<section class="obs-card" aria-labelledby="obs-quality-title">
      <div class="obs-card-head"><div><span class="obs-eyebrow">Linaje y calidad</span><h2 id="obs-quality-title">Datos, frescura y fuentes</h2></div>
      <button class="btn" type="button" onclick="loadObservability()" aria-label="Actualizar diagnósticos de calidad">${iconMarkup('refresh')} Actualizar</button></div>
      <h3 class="obs-subhead">Incidencias</h3>
      ${incidentAlerts}
      <h3 class="obs-subhead">Fuentes consultadas</h3>
      <div class="obs-source-grid">${sourceCards}</div>
    </section>`;
  }

  function renderCalibrationSection(model) {
    const c = model.calibration || {};
    const sample = model.sample || {};
    if (model.diagnosticsNotConsulted && !model.diagnosticsAvailable) {
      return `<section class="obs-card" aria-labelledby="obs-cal-title"><div class="obs-card-head"><div><span class="obs-eyebrow">Calibración prospectiva</span><h2 id="obs-cal-title">Calibración y tamaño de muestra</h2></div><span class="obs-badge obs-badge--warning" role="status">No consultado</span></div>
        <p class="obs-note">Calibración protegida no consultada: requiere API token. Esto no es un fallo de calidad de datos ni un resultado cero.</p></section>`;
    }
    if (model.diagnosticsFailed && !model.diagnosticsAvailable) {
      return `<section class="obs-card" aria-labelledby="obs-cal-title"><div class="obs-card-head"><div><span class="obs-eyebrow">Calibración prospectiva</span><h2 id="obs-cal-title">Calibración y tamaño de muestra</h2></div><span class="obs-badge obs-badge--error" role="status">No disponible</span></div>
        <p class="obs-note obs-note--error">Calibración no disponible porque el endpoint de diagnósticos falló. No equivale a métricas cero ni a ausencia de resultados.</p></section>`;
    }
    if (!c || Object.keys(c).length === 0) {
      return `<section class="obs-card" aria-labelledby="obs-cal-title"><div class="obs-card-head"><div><span class="obs-eyebrow">Calibración prospectiva</span><h2 id="obs-cal-title">Calibración y tamaño de muestra</h2></div></div>
        <p class="obs-note">Sin resultados evaluables todavía. Las probabilidades pendientes se excluyen de Brier, LogLoss, ECE y cobertura.</p></section>`;
    }
    const segmentMeta = (seg) => {
      const period = seg.evaluated_period ? `${formatTimestamp(seg.evaluated_period.start, 'UTC')} → ${formatTimestamp(seg.evaluated_period.end, 'UTC')}` : 'Sin período evaluado';
      return `n=${seg.n ?? 0} · resueltas=${seg.n_resolved ?? 0} · ${escapeHtml(period)} · ${escapeHtml(probabilitySourceLabel(seg.probability_source))}`;
    };
    const brier = formatMetric(c.brier_score, c.segments && c.segments.resolved, { minimum: sample.min_sample });
    const logloss = formatMetric(c.log_loss, c.segments && c.segments.resolved, { minimum: sample.min_sample });
    const ece = formatMetric(c.ece, c.segments && c.segments.resolved, { minimum: sample.min_sample });
    const coverageObj = c.interval_coverage_p05_p95 || {};
    const coverage = coverageObj.n ? formatMetric(coverageObj.coverage_pct, { n: coverageObj.n, n_resolved: coverageObj.n, sample_status: sample.sample_status, metric_status: sample.metric_status }, { decimals: 2, suffix: '%', minimum: sample.min_sample }) : 'Sin resultados evaluables';
    const methodLabel = coverageObj.methods ? Object.keys(coverageObj.methods).map(m => m === 'explicit_p05_p95' ? 'intervalo P05-P95 explícito' : 'aproximación projection ± 1.645×std').join(' + ') : 'Sin intervalo';
    const segmentRows = ['accepted', 'resolved', 'rejected', 'observational', 'pending'].map(function (key) {
      const seg = (c.segments || {})[key] || {};
      return { key, seg };
    });
    const insufficient = sample.insufficient || sample.sample_status === 'insufficient_sample';
    const sampleText = sample.sample_status === 'no_predictions' ? 'Sin predicciones registradas' :
      sample.sample_status === 'no_resolved_results' ? 'Sin resultados evaluables' :
      sample.sample_status === 'insufficient_sample' ? `Muestra insuficiente (${sample.n_resolved}/${sample.min_sample} resultados resueltos)` :
      sample.sample_status === 'available' ? `Muestra disponible (${sample.n_resolved} resultados resueltos)` : 'Estado de muestra no disponible';
    const segmentsHtml = segmentRows.map(function (r) {
      const seg = r.seg || {};
      const metricText = (key) => formatMetric(seg[key], seg, { minimum: sample.min_sample });
      const periodText = seg.evaluated_period ? `${formatTimestamp(seg.evaluated_period.start, 'UTC')} → ${formatTimestamp(seg.evaluated_period.end, 'UTC')}` : 'Sin período evaluado';
      return `<tr data-segment="${r.key}"><th scope="row">${escapeHtml(segmentLabel(r.key))}</th><td>${seg.n ?? 0}</td><td>${seg.n_resolved ?? seg.n ?? 0}</td><td>${escapeHtml(metricText('brier_score'))}</td><td>${escapeHtml(metricText('log_loss'))}</td><td>${escapeHtml(metricText('ece'))}</td><td>${escapeHtml(periodText)}</td><td title="${escapeHtml(seg.probability_source || '')}">${escapeHtml(probabilitySourceLabel(seg.probability_source))}</td></tr>`;
    }).join('');
    const basisRows = Object.entries((c.rejections && c.rejections.by_reason) || {}).map(function ([reason, info]) {
      const classification = info.classification ? `${rejectionClassificationLabel(info.classification)} <code class="obs-tech-code">${escapeHtml(info.classification)}</code>` : 'Observacional/rechazo';
      return `<li><strong>${escapeHtml(rejectionReasonLabel(reason))}</strong> <code class="obs-tech-code">${escapeHtml(reason)}</code> · ${info.count ?? 0} · ${escapeHtml(String(info.rate_pct ?? 0))}% (${classification})</li>`;
    }).join('');
    const segmentCodes = segmentRows.map(r => `<li><code class="obs-tech-code">${escapeHtml(r.key)}</code> → ${escapeHtml(segmentLabel(r.key))}</li>`).join('');
    const observationsTotal = Number((c.rejections && c.rejections.observations_total) ?? c.observation_count ?? 0);
    const rejectionDisplay = observationsTotal > 0
      ? `${escapeHtml(String((c.rejections && c.rejections.rejection_rate_pct) ?? 0))}%`
      : 'Sin observaciones registradas';
    return `<section class="obs-card" aria-labelledby="obs-cal-title">
      <div class="obs-card-head"><div><span class="obs-eyebrow">Calibración prospectiva</span><h2 id="obs-cal-title">Calibración y tamaño de muestra</h2></div>
        <span class="obs-badge obs-badge--${insufficient ? 'warning' : (c.has_results ? 'info' : 'warning')}" data-level="${insufficient ? 'warning' : 'info'}" role="status">${escapeHtml(sampleText)}</span></div>
      <p class="obs-note">Solo diagnóstico retrospectivo: no modifica probabilidades productivas, pesos ni la política. Las predicciones pendientes (${escapeHtml(String(sample.n_pending ?? c.n_pending ?? 0))}) quedan excluidas de Brier, LogLoss, ECE y cobertura. No se afirma superioridad frente al mercado ni rentabilidad.</p>
      <div class="obs-metrics">
        <div class="obs-metric"><span>Brier Score</span><strong>${escapeHtml(brier)}</strong></div>
        <div class="obs-metric"><span>LogLoss</span><strong>${escapeHtml(logloss)}</strong></div>
        <div class="obs-metric"><span>ECE (${escapeHtml(String(c.ece_bins ?? 10))} bins)</span><strong>${escapeHtml(ece)}</strong></div>
        <div class="obs-metric"><span>Cobertura P05-P95</span><strong>${escapeHtml(coverage)}</strong><small>${escapeHtml(methodLabel)}</small></div>
      </div>
      <div class="obs-kv"><div><span class="obs-k">Período evaluado (UTC)</span><span class="obs-v mono">${escapeHtml(c.evaluated_period ? `${formatTimestamp(c.evaluated_period.start, 'UTC')} → ${formatTimestamp(c.evaluated_period.end, 'UTC')}` : 'Sin período evaluado')}</span></div>
        <div><span class="obs-k">Fuente de probabilidad</span><span class="obs-v" title="${escapeHtml(c.probability_source || '')}">${escapeHtml(probabilitySourceLabel(c.probability_source))}</span></div>
        <div><span class="obs-k">Observaciones registradas</span><span class="obs-v mono">${escapeHtml(observationsTotal > 0 ? String(observationsTotal) : 'Sin observaciones')}</span></div>
        <div><span class="obs-k">Tasa de rechazo</span><span class="obs-v mono">${rejectionDisplay}</span></div>
        <div><span class="obs-k">Intervalo explícito / aproximado</span><span class="obs-v">${escapeHtml(methodLabel)}</span></div>
        <div><span class="obs-k">Predicciones pendientes excluidas</span><span class="obs-v mono">${escapeHtml(String(sample.n_pending ?? c.n_pending ?? 0))}</span></div>
      </div>
      <p class="obs-xs obs-muted">Método de intervalo: ${escapeHtml(methodLabel)}. ${escapeHtml(coverageObj.definition || '')}</p>
      ${basisRows ? `<details class="obs-details"><summary>Rechazos por motivo</summary><ul>${basisRows}</ul></details>` : ''}
      <p class="obs-xs muted scroll-hint">En pantallas estrechas, desliza horizontalmente dentro de la tabla para ver todas las columnas.</p>
      <div class="obs-table-wrap" tabindex="0" role="region" aria-label="Tabla de segmentos de calibración con desplazamiento horizontal"><table class="obs-table" aria-label="Segmentos de calibración"><caption>Métricas por segmento; n y período visibles por fila</caption>
        <thead><tr><th scope="col">Segmento</th><th scope="col">N</th><th scope="col">Resueltas</th><th scope="col">Brier</th><th scope="col">LogLoss</th><th scope="col">ECE</th><th scope="col">Período (UTC)</th><th scope="col">Fuente probabilidad</th></tr></thead>
        <tbody>${segmentsHtml}</tbody></table></div>
      <details class="obs-tech-json"><summary>Códigos técnicos de segmentos</summary><ul>${segmentCodes}</ul></details>
    </section>`;
  }

  function renderPredictionTable(list, kind) {
    if (!list.length) {
      return `<p class="obs-muted">${kind === 'observations' ? 'Sin observaciones rechazadas/observacionales registradas.' : 'Sin predicciones registradas todavía.'}</p>`;
    }
    return list.slice(0, 100).map(function (p) {
      const probs = p.probabilityRows.map(r => `<div class="obs-prob"><span class="obs-prob-label">${escapeHtml(r.label)}</span><strong class="mono">${escapeHtml(r.value)}</strong><small>${escapeHtml(r.note)}</small></div>`).join('');
      const reasonText = rejectionReasonLabel(p.rejection_reason);
      const reasonClass = rejectionClassificationLabel(p.rejection_classification);
      const reason = p.rejection_reason ? `<div class="obs-reason"><strong>Motivo de rechazo:</strong> ${escapeHtml(reasonText)}${p.rejection_classification ? ` (${escapeHtml(reasonClass)})` : ''}</div>` : '';
      const snapshotStatus = p.snapshot_present ? 'presente' : 'ausente o no registrado';
      const title = p.player || p.player_key || 'Jugador no registrado';
      const techRows = [
        p.scope ? `<div><dt>Ámbito</dt><dd><code>${escapeHtml(p.scope)}</code></dd></div>` : '',
        p.rejection_reason ? `<div><dt>Motivo original</dt><dd><code>${escapeHtml(p.rejection_reason)}</code></dd></div>` : '',
        p.rejection_classification ? `<div><dt>Clasificación original</dt><dd><code>${escapeHtml(p.rejection_classification)}</code></dd></div>` : '',
        p.resolution_status ? `<div><dt>Resolución original</dt><dd><code>${escapeHtml(p.resolution_status)}</code></dd></div>` : '',
        p.observation_lineage_status ? `<div><dt>Linaje de observación</dt><dd><code>${escapeHtml(p.observation_lineage_status)}</code>${p.observation_lineage_policy ? ` · <code>${escapeHtml(p.observation_lineage_policy)}</code>` : ''}${p.observation_manifest_snapshot_id != null ? ` · manifiesto #${escapeHtml(String(p.observation_manifest_snapshot_id))}` : ''}</dd></div>` : '',
        p.snapshot_kind ? `<div><dt>Tipo de snapshot</dt><dd><code>${escapeHtml(p.snapshot_kind)}</code></dd></div>` : '',
        p.market ? `<div><dt>Mercado original</dt><dd><code>${escapeHtml(p.market)}</code></dd></div>` : ''
      ].filter(Boolean).join('');
      return `<details class="obs-prediction" data-scope="${escapeHtml(p.scope || 'prediction')}">
        <summary><span class="obs-pred-summary"><strong>${escapeHtml(title)}</strong> · ${escapeHtml(marketLabel(p.market))} ${escapeHtml(sideLabel(p.side))} ${escapeHtml(p.line ?? '')} <span class="obs-muted">· ${escapeHtml(p.populationLabel || 'Población no clasificada')} · ${escapeHtml(p.resolution ? p.resolution.label : 'Estado no registrado')}${p.rejection_reason ? ` · ${escapeHtml(reasonText)}` : ''}</span></span></summary>
        <div class="obs-pred-body">
          <div class="obs-kv">
            <div><span class="obs-k">Emitida (UTC)</span><span class="obs-v mono" title="${escapeHtml(p.issued_at || '')}">${escapeHtml(p.issuedDisplay || formatTimestamp(p.issued_at, 'UTC'))}</span></div>
            <div><span class="obs-k">Partido</span><span class="obs-v mono">${escapeHtml(p.match_key || 'No registrado')}</span></div>
            <div><span class="obs-k">Línea de mercado</span><span class="obs-v mono">${escapeHtml(p.line == null ? 'No registrada' : String(p.line))}</span></div>
            <div><span class="obs-k">Versión modelo</span><span class="obs-v mono">${escapeHtml(p.model_version || 'No registrada')}</span></div>
            <div><span class="obs-k">Fingerprint</span><span class="obs-v mono">${escapeHtml(p.model_fingerprint || 'No registrado')}</span></div>
            <div><span class="obs-k">Población</span><span class="obs-v">${escapeHtml(p.populationLabel || 'No clasificada')}</span></div>
            <div><span class="obs-k">Experiment ID</span><span class="obs-v mono">${escapeHtml(p.experimentDisplay || p.experiment_id || 'No registrado')}</span></div>
            <div><span class="obs-k">Snapshot de datos</span><span class="obs-v mono">${escapeHtml(p.snapshotDisplay || snapshotStatus)}</span></div>
            <div><span class="obs-k">Estado de resolución</span><span class="obs-v">${escapeHtml(p.resolution ? p.resolution.label : 'No registrado')}</span></div>
          </div>
          <div class="obs-prob-grid" aria-label="Probabilidades registradas">${probs}</div>
          ${reason}
          ${techRows ? `<details class="obs-tech-json"><summary>Detalle técnico</summary><dl class="obs-tech-grid">${techRows}</dl></details>` : ''}
          <p class="obs-xs obs-muted">Los valores mostrados distinguen dato registrado, decisión original y cálculo diagnóstico. Una probabilidad calibrada no se presenta como usada para decidir un pick.</p>
        </div>
      </details>`;
    }).join('');
  }

  function renderPredictionsSection(model) {
    const predictions = model.predictions || [];
    const observations = model.observations || [];
    const pending = predictions.filter(p => p.resolution_status === 'pending').length;
    if (model.diagnosticsNotConsulted && !model.diagnosticsAvailable) {
      return `<section class="obs-card" aria-labelledby="obs-pred-title">
        <div class="obs-card-head"><div><span class="obs-eyebrow">Trazabilidad</span><h2 id="obs-pred-title">Predicciones y observaciones</h2></div>
          <span class="obs-badge obs-badge--warning" role="status">No consultado</span></div>
        <p class="obs-note">Trazabilidad protegida no consultada: requiere API token. Los datos públicos de experimento y calidad siguen disponibles; esto no es un fallo de calidad de datos.</p>
      </section>`;
    }
    if (model.diagnosticsFailed && !model.diagnosticsAvailable) {
      return `<section class="obs-card" aria-labelledby="obs-pred-title">
        <div class="obs-card-head"><div><span class="obs-eyebrow">Trazabilidad</span><h2 id="obs-pred-title">Predicciones y observaciones</h2></div>
          <span class="obs-badge obs-badge--error" role="status">No disponible</span></div>
        <p class="obs-note obs-note--error">Trazabilidad no disponible porque el endpoint de diagnósticos falló; no equivale a cero predicciones. Las fuentes disponibles siguen mostrándose arriba.</p>
      </section>`;
    }
    return `<section class="obs-card" aria-labelledby="obs-pred-title">
      <div class="obs-card-head"><div><span class="obs-eyebrow">Trazabilidad</span><h2 id="obs-pred-title">Predicciones y observaciones</h2></div>
      <span class="obs-badge obs-badge--warning" role="status">${escapeHtml(pluralize(pending, 'pendiente de resultado', 'pendientes de resultado'))}</span></div>
      <p class="obs-note">Cada predicción permite auditar qué se mostró, qué snapshot/fingerprint se usó, qué probabilidades existían y qué resultado llegó después. Los datos ausentes se muestran como no registrados; no se reconstruyen con estado actual.</p>
      <h3>Predicciones aceptadas</h3>
      ${renderPredictionTable(predictions, 'predictions')}
      <h3>Observaciones rechazadas y observacionales</h3>
      ${renderPredictionTable(observations, 'observations')}
    </section>`;
  }

  function renderPendingSection(model) {
    if (model.diagnosticsNotConsulted && !model.diagnosticsAvailable) {
      return `<section class="obs-card" aria-labelledby="obs-pending-title">
        <div class="obs-card-head"><div><span class="obs-eyebrow">Pendientes</span><h2 id="obs-pending-title">Qué falta por resolver</h2></div>
          <span class="obs-badge obs-badge--warning" role="status">No consultado</span></div>
        <p class="obs-note">Pendientes protegidos no consultados: requiere API token; no equivale a cero pendientes.</p>
      </section>`;
    }
    if (model.diagnosticsFailed && !model.diagnosticsAvailable) {
      return `<section class="obs-card" aria-labelledby="obs-pending-title">
        <div class="obs-card-head"><div><span class="obs-eyebrow">Pendientes</span><h2 id="obs-pending-title">Qué falta por resolver</h2></div>
          <span class="obs-badge obs-badge--error" role="status">No disponible</span></div>
        <p class="obs-note obs-note--error">No se puede calcular lo pendiente porque el endpoint de diagnósticos falló; no equivale a cero.</p>
      </section>`;
    }
    const pending = model.pending || { count: 0, resolved: 0, minSample: 250, insufficient: false };
    const pendingPredictions = (model.predictions || []).filter(p => p.resolution_status === 'pending');
    const pendingObs = (model.observations || []).filter(o => o.resolution_status === 'not_evaluated');
    const list = pendingPredictions.map(p => `<li><strong>${escapeHtml(p.player || p.player_key || 'Jugador')}</strong> · ${escapeHtml(p.market || '')} ${escapeHtml(p.line ?? '')} · emitida ${escapeHtml(p.issuedDisplay || formatTimestamp(p.issued_at, 'UTC'))}</li>`).join('');
    const need = Math.max(0, Number(pending.minSample || 250) - Number(pending.resolved || 0));
    return `<section class="obs-card" aria-labelledby="obs-pending-title">
      <div class="obs-card-head"><div><span class="obs-eyebrow">Pendientes</span><h2 id="obs-pending-title">Qué falta por resolver</h2></div>
        <span class="obs-badge obs-badge--${pending.count || pending.insufficient ? 'warning' : 'info'}" role="status">${escapeHtml(pluralize(pending.count || 0, 'pendiente', 'pendientes'))}</span></div>
      <div class="obs-kv">
        <div><span class="obs-k">Predicciones pendientes de resultado</span><span class="obs-v mono">${escapeHtml(String(pending.count || 0))}</span></div>
        <div><span class="obs-k">Resultados resueltos</span><span class="obs-v mono">${escapeHtml(String(pending.resolved || 0))}</span></div>
        <div><span class="obs-k">Faltantes para muestra mínima</span><span class="obs-v mono">${escapeHtml(String(need))} (objetivo ${escapeHtml(String(pending.minSample || 250))})</span></div>
        <div><span class="obs-k">Observaciones no evaluadas</span><span class="obs-v mono">${escapeHtml(String(pendingObs.length))}</span></div>
      </div>
      ${list ? `<details class="obs-details"><summary>Ver predicciones pendientes</summary><ul>${list}</ul></details>` : '<p class="obs-note">No hay predicciones pendientes en la muestra cargada.</p>'}
      ${pending.insufficient ? '<p class="obs-note obs-note--warning">Muestra insuficiente para conclusiones calibradas; las métricas actuales son solo diagnóstico y no modifican probabilidades ni pesos.</p>' : ''}
    </section>`;
  }

  function renderObservabilityHTML(model) {
    const m = model || buildViewModel({});
    const heading = `<div class="obs-heading"><div><span class="obs-eyebrow">Observabilidad</span><h1>Qué sabíamos, qué falta y qué es diagnóstico</h1>
        <p>Estado experimental, calidad de datos, calibración y trazabilidad de cada predicción. Sin conclusiones de rentabilidad.</p></div></div>`;
    const footer = `<p class="obs-footer-note">Zonas horarias indicadas en cada campo (America/Bogota o UTC). Los diagnósticos no cambiarán pesos, recomendaciones ni datos históricos.</p>`;
    if (['loading', 'no_data', 'error_endpoint'].includes(m.state.kind)) {
      return `<div class="obs-shell" data-obs-state="${escapeHtml(m.state.kind)}">${heading}${renderStateRegion(m)}${footer}</div>`;
    }
    return `<div class="obs-shell" data-obs-state="${escapeHtml(m.state.kind)}">
      ${heading}
      ${renderStateRegion(m)}
      ${renderExperimentCard(m)}
      ${renderHistoricalImportSection(m)}
      ${renderQualitySection(m)}
      ${renderLineagePopulationSection(m)}
      ${renderPredictionsSection(m)}
      ${renderCalibrationSection(m)}
      ${renderPendingSection(m)}
      ${footer}
    </div>`;
  }

  function globalAlertsHTML(model) {
    if (!model) return '';
    const m = model;
    if (m.state && m.state.kind === 'loading') return '';
    const alerts = [];
    if (m.state && ['error_endpoint', 'partial'].includes(m.state.kind)) {
      alerts.push(`<div class="alert-banner danger" role="alert"><div><strong>Diagnósticos:</strong> ${escapeHtml(m.state.label)}. El detalle técnico está en Observabilidad.</div><button class="btn" type="button" onclick="switchTab('observability')">Abrir observabilidad</button></div>`);
    }
    if (m.flags && m.flags.scheduleConflict) {
      alerts.push(`<div class="alert-banner danger" role="alert"><div><strong>Conflicto de horario:</strong> revisa el calendario; hay discrepancias entre proveedores.</div><button class="btn" type="button" onclick="switchTab('observability')">Ver detalle</button></div>`);
    }
    // El estado experimental y el preflight se consolidan en el aviso único
    // superior (#trial-notice) con enlace a este panel; no se duplican aquí.
    const critical = (m.badges || []).filter(b => b && b.level === 'critical');
    if (critical.length) {
      alerts.push(`<div class="alert-banner danger" role="alert"><div><strong>Crítico:</strong> ${escapeHtml(critical[0].message || critical[0].code)}${critical.length > 1 ? ` (+${critical.length - 1} más)` : ''}</div><button class="btn" type="button" onclick="switchTab('observability')">Revisar</button></div>`);
    }
    return alerts.join('');
  }

  const api = Object.freeze({
    LEVELS, LEVEL_TEXT, AVAILABILITY_TEXT, RESOLUTION_TEXT,
    SOURCE_LABELS, CODE_LABELS, RECONCILIATION_REASON_LABELS, PROVIDER_LABELS,
    SEGMENT_LABELS, REJECTION_REASON_LABELS, REJECTION_CLASSIFICATION_LABELS,
    escapeHtml, normalizeBadge, badgeView, renderBadgeHtml, renderBadges,
    sourceLabel, codeLabel, probabilitySourceLabel, providerLabel,
    reconciliationReasonLabel, segmentLabel, rejectionReasonLabel,
    rejectionClassificationLabel, snapshotKindLabel, marketLabel, sideLabel,
    pluralize, pluralAgreement,
    formatAge, humanizeTechnicalMessage,
    dedupeIncidents, incidentPresentation, renderIncidentDetail,
    availabilityPresentation, formatMetric, formatProbability, formatTimestamp,
    probabilityRows, resolutionPresentation, preflightPresentation, legacyTrialPresentation,
    experimentPresentation, iconMarkup, shortId, idHtml,
    buildViewModel, renderStateRegion, renderExperimentCard,
    renderHistoricalImportSection, renderLineagePopulationSection,
    renderQualitySection, renderCalibrationSection, renderPredictionsSection,
    renderPendingSection, renderObservabilityHTML, globalAlertsHTML
  });
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.ObservabilityLogic = api;
})(typeof window === 'undefined' ? globalThis : window);
