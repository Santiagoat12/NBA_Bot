const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const root = path.resolve(__dirname, '..', 'api', 'static');
const read = (name) => fs.readFileSync(path.join(root, name), 'utf8');

const theme = read('theme.css');
const index = read('index.html');
const logic = read('observability_logic.js');
const script = read('observability.js');
const trialCss = read('trial.css');

// Dark theme tokens are centralized and applied after component stylesheets.
for (const token of ['--bg:', '--nav:', '--header:', '--surface:', '--focus:', '--accent:', '--info:', '--warning:', '--error:', '--critical:', '--chart-1:', '--font-display:', '--font-mono:']) {
  assert.ok(theme.includes(token), `missing token ${token}`);
}
for (const selector of ['.sidebar', '.top-strip', '.card', '.trial-panel', '.obs-card', '.pick-card', '.quote-table', '.modal, .ledger-modal', '.audit-game']) {
  assert.ok(theme.includes(selector), `theme missing selector ${selector}`);
}
assert.ok(index.indexOf('href="/static/trial.css') < index.indexOf('href="/static/theme.css'));
assert.ok(index.indexOf('href="/static/observability.css') < index.indexOf('href="/static/theme.css'));
assert.ok(index.indexOf('/static/icons.js') < index.indexOf('/static/research.js'));
assert.ok(index.includes('href="/static/theme.css?v=4.4.0"'));
assert.ok(!trialCss.includes('#f3f5f7'));

// No emoji characters in UI files; local SVG icon sprite replaces them.
const emoji = /[\u{1F300}-\u{1FAFF}\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200D]/u;
for (const name of ['index.html', 'observability_logic.js', 'observability.js', 'trial.js', 'research.js', 'rotation.js', 'betting.js', 'observability.css', 'theme.css']) {
  const text = read(name);
  assert.equal(emoji.test(text), false, `emoji found in ${name}`);
}
const icons = read('icons.js');
assert.ok(icons.includes('<symbol id="i-'));
assert.ok(icons.includes('aria-hidden="true"'));
assert.ok(icons.includes('focusable="false"'));
assert.ok(index.includes('class="ui-icon"'));
assert.ok(logic.includes('function iconMarkup('));
assert.ok(script.includes("iconSvg('monitor')"));

// Error UX: concise main message + expandable technical detail + clean error parsing.
assert.ok(logic.includes("kind: 'limited'"));
assert.ok(logic.includes('Endpoint protegido no consultado'));
assert.ok(logic.includes('no es un fallo de calidad de datos'));
assert.ok(logic.includes('Ver detalle técnico'));
assert.ok(logic.includes('El detalle técnico está en Observabilidad'));
assert.ok(!logic.includes('Detalle: ${escapeHtml(issueSummary)}'));
assert.ok(script.includes('HTTP 503 · servicio de diagnóstico no disponible'));
assert.ok(script.includes('HTTP 500 · error interno del servidor'));
assert.ok(script.includes('JSON.parse(body)'));
assert.ok(script.includes("detail = parsed.detail || parsed.error || parsed.message || body"));

// Protected endpoints do not drive the API offline indicator; health does.
assert.ok(index.includes("fetchJson('/health')"));
assert.ok(index.includes("const apiOk = healthR.status === 'fulfilled' && !!healthR.value && healthR.value.status === 'ok';"));
assert.ok(!index.includes("picksR.status === 'fulfilled' && propsR.status === 'fulfilled'"));
assert.ok(index.includes('API OK · sin snapshot'));

// Responsive safety: global overflow guarded, local table scroll and mobile nav.
assert.ok(theme.includes('overflow-x: hidden'));
assert.ok(theme.includes('.table-wrap, .quote-table-wrap, .obs-table-wrap { overflow: auto;'));
assert.ok(theme.includes('@media (max-width: 900px)'));
assert.ok(theme.includes('@media (max-width: 560px)'));
assert.ok(theme.includes('.sb-nav { flex-direction: row; flex-wrap: wrap;'));
assert.ok(read('observability.css').includes('overflow-x: auto'));

console.log('theme and icon UX assertions passed');
