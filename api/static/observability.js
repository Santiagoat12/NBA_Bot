/* Observability tab: integrates backend diagnostics without changing weights or policy. */
(function () {
  const Logic = window.ObservabilityLogic;
  if (!Logic) return;

  const obsState = {
    loading: false,
    model: null,
    trial: null,
    quality: null,
    diagnostics: null,
    qualityError: null,
    diagnosticsError: null,
    trialError: null,
    diagnosticsNotConsulted: null,
    loadedAt: null
  };

  if (typeof TAB_TITLES !== 'undefined') {
    TAB_TITLES.observability = [
      'Observabilidad · calidad, calibración y trazabilidad',
      'Estado experimental, badges por fuente, calibración diagnóstica y auditoría de predicciones'
    ];
  }

  function ensureUi() {
    if (document.getElementById('tab-observability')) return;
    const nav = document.querySelectorAll('.sb-nav')[1] || document.querySelector('.sb-nav');
    if (nav) {
      const button = document.createElement('button');
      button.className = 'sb-item';
      button.dataset.tab = 'observability';
      button.type = 'button';
      button.innerHTML = '<span class="sb-item-left">' + iconSvg('monitor') + '<span>Observabilidad</span></span><span class="sb-count mono" id="obs-nav-count" aria-hidden="true"></span>';
      button.addEventListener('click', function () { switchTab('observability'); });
      nav.insertBefore(button, nav.children[1] || null);
    }
    const workspace = document.querySelector('.workspace');
    if (workspace) {
      workspace.insertAdjacentHTML('beforeend',
        '<section class="tab-panel" id="tab-observability" aria-label="Observabilidad y calidad de datos">' +
        '<div id="observability-root" aria-live="polite"><div class="obs-shell"><div class="obs-state obs-state--loading" role="status"><strong>Cargando diagnósticos…</strong><span>Consultando fuentes y trazabilidad.</span></div></div></div>' +
        '</section>');
    }
  }

  function unwrapResult(result) {
    if (result && Object.prototype.hasOwnProperty.call(result, '__obsError')) {
      return { value: null, error: result.__obsError };
    }
    if (result && Object.prototype.hasOwnProperty.call(result, 'value')) {
      return { value: result.value, error: null };
    }
    return { value: result, error: null };
  }

  function errorText(err) {
    if (!err) return 'Error desconocido';
    if (err.status === 401) return 'HTTP 401 · API token requerido o inválido';
    const raw = String(err.message || err);
    const match = raw.match(/^HTTP (\d+):\s*([\s\S]*)$/);
    const status = match ? match[1] : (err.status ? String(err.status) : null);
    let body = match ? match[2] : raw;
    let detail = body;
    try {
      const parsed = JSON.parse(body);
      if (parsed && typeof parsed === 'object') {
        detail = parsed.detail || parsed.error || parsed.message || body;
      }
    } catch (_) {}
    if (detail && typeof detail === 'object') detail = JSON.stringify(detail);
    detail = String(detail || '').trim();
    if (status === '503') return `HTTP 503 · servicio de diagnóstico no disponible${detail ? ` — ${detail}` : ''}`;
    if (status === '500') return 'HTTP 500 · error interno del servidor';
    if (status) return `HTTP ${status}${detail ? ` — ${detail}` : ''}`;
    return detail || 'Error de red o conexión';
  }

  async function safeFetch(path) {
    try {
      const value = await fetchJson(path);
      return { value };
    } catch (err) {
      return { __obsError: err };
    }
  }

  async function loadObservability() {
    if (obsState.loading) return;
    obsState.loading = true;
    renderObservability();
    const token = getToken();
    const requests = [
      safeFetch('/api/trial'),
      safeFetch('/api/analytics/data-quality')
    ];
    if (token) requests.push(safeFetch('/api/analytics/diagnostics'));
    let results;
    try {
      results = await Promise.allSettled(requests);
    } catch (err) {
      results = [
        { status: 'rejected', reason: err },
        { status: 'rejected', reason: err },
        { status: 'rejected', reason: err }
      ];
    }
    const valueAt = (idx) => {
      if (!results[idx] || results[idx].status !== 'fulfilled') return { value: null, error: results[idx] && results[idx].reason };
      return unwrapResult(results[idx].value);
    };
    const trialR = valueAt(0);
    const qualityR = valueAt(1);
    const diagR = token ? valueAt(2) : { value: null, error: null };

    obsState.trial = trialR.error ? null : trialR.value;
    obsState.trialError = trialR.error ? errorText(trialR.error) : null;
    obsState.quality = qualityR.error ? null : qualityR.value;
    obsState.qualityError = qualityR.error ? errorText(qualityR.error) : null;
    if (!token) {
      obsState.diagnostics = null;
      obsState.diagnosticsError = null;
      obsState.diagnosticsNotConsulted = 'No consultado: requiere API token para /api/analytics/diagnostics (endpoint protegido)';
    } else if (diagR.error) {
      obsState.diagnostics = null;
      if (diagR.error.status === 401) {
        obsState.diagnosticsError = null;
        obsState.diagnosticsNotConsulted = 'No consultado: API token inválido (HTTP 401; endpoint protegido)';
      } else {
        obsState.diagnosticsError = errorText(diagR.error);
        obsState.diagnosticsNotConsulted = null;
      }
    } else {
      obsState.diagnostics = diagR.value;
      obsState.diagnosticsError = null;
      obsState.diagnosticsNotConsulted = null;
    }
    obsState.loadedAt = new Date().toISOString();
    obsState.loading = false;
    renderObservability();
  }

  function renderObservability() {
    ensureUi();
    const root = document.getElementById('observability-root');
    if (!root) return;
    const model = Logic.buildViewModel({
      loading: obsState.loading,
      trial: obsState.trial,
      quality: obsState.quality,
      diagnostics: obsState.diagnostics,
      qualityError: obsState.qualityError,
      diagnosticsError: obsState.diagnosticsError,
      trialError: obsState.trialError,
      diagnosticsNotConsulted: obsState.diagnosticsNotConsulted,
      loadedAt: obsState.loadedAt
    });
    obsState.model = model;
    root.innerHTML = Logic.renderObservabilityHTML(model);
    root.querySelectorAll('[data-open-detail]').forEach(link => {
      link.addEventListener('click', ev => {
        const target = document.getElementById(link.dataset.openDetail || '');
        if (!target) return;
        ev.preventDefault();
        const details = target.matches('details.obs-incident-details') ? target : target.querySelector('details.obs-incident-details');
        if (details) details.open = true;
        if (typeof target.scrollIntoView === 'function') {
          const reduce = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
          target.scrollIntoView({ behavior: reduce ? 'auto' : 'smooth', block: 'start' });
        }
        const summary = details ? details.querySelector('summary') : null;
        if (summary) summary.focus();
        else {
          if (!target.hasAttribute('tabindex')) target.setAttribute('tabindex', '-1');
          target.focus();
        }
      });
    });
    const count = document.getElementById('obs-nav-count');
    if (count) {
      const problems = (model.badges || []).filter(b => b && ['error', 'critical'].includes(b.level)).length +
        (model.flags && model.flags.scheduleConflict ? 1 : 0);
      count.textContent = problems ? String(problems) : '';
      count.title = problems ? `${problems} ${problems === 1 ? 'problema' : 'problemas'} de observabilidad` : 'Sin alertas críticas';
    }
    try { if (typeof renderGlobalAlerts === 'function') renderGlobalAlerts(); } catch (_) {}
  }

  ensureUi();
  if (typeof switchTab === 'function') {
    const priorSwitchTab = switchTab;
    switchTab = function (tab) {
      priorSwitchTab(tab);
      if (typeof renderGlobalAlerts === 'function') renderGlobalAlerts();
      if (tab === 'observability') loadObservability();
    };
  }
  if (typeof renderGlobalAlerts === 'function') {
    const priorRenderGlobalAlerts = renderGlobalAlerts;
    renderGlobalAlerts = function () {
      priorRenderGlobalAlerts();
      if (!obsState.model) return;
      // En Observabilidad las incidencias ya viven en su sección principal; fuera de ella se resume con enlace.
      if (document.querySelector('#tab-observability.active')) return;
      const host = document.getElementById('global-alerts');
      if (!host) return;
      const extra = Logic.globalAlertsHTML(obsState.model);
      if (extra) host.insertAdjacentHTML('beforeend', extra);
    };
  }
  // Expose the refresh handler and accessible copy action used by rendered buttons.
  window.loadObservability = loadObservability;
  window.copyObservabilityId = async function (button) {
    const value = button && button.dataset ? button.dataset.copy : '';
    if (!value) return;
    const previous = button.textContent;
    try {
      await navigator.clipboard.writeText(value);
      button.textContent = 'Copiado';
    } catch (_) {
      try {
        const area = document.createElement('textarea');
        area.value = value;
        area.setAttribute('readonly', '');
        area.style.position = 'fixed';
        area.style.opacity = '0';
        document.body.appendChild(area);
        area.select();
        document.execCommand('copy');
        area.remove();
        button.textContent = 'Copiado';
      } catch (_) {
        button.textContent = previous;
      }
    }
    window.setTimeout(function () { button.textContent = previous; }, 1800);
  };
  window.__observabilityState = obsState;
  loadObservability();
  if (typeof location !== 'undefined' && location.hash === '#observability' && typeof switchTab === 'function') {
    switchTab('observability');
  }
})();
