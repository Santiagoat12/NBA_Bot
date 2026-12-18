const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const root = path.resolve(__dirname, '..', 'api', 'static');
const read = (name) => fs.readFileSync(path.join(root, name), 'utf8');
const theme = read('theme.css');
const index = read('index.html');

// Local WOFF2 font, license, @font-face and fallback stack; no remote font calls.
const fontPath = path.join(root, 'fonts', 'plus-jakarta-sans-latin.woff2');
const licensePath = path.join(root, 'fonts', 'PlusJakartaSans-OFL.txt');
assert.ok(fs.existsSync(fontPath), 'local Plus Jakarta Sans WOFF2 is missing');
assert.ok(fs.statSync(fontPath).size > 15000, 'font file looks empty/truncated');
assert.ok(fs.existsSync(licensePath), 'OFL license file is missing');
const fontHeader = fs.readFileSync(fontPath).subarray(0, 4).toString('ascii');
assert.equal(fontHeader, 'wOF2', 'font file must be WOFF2');
const license = fs.readFileSync(licensePath, 'utf8');
assert.match(license, /SIL Open Font License, Version 1\.1/i);
assert.match(license, /Plus Jakarta Sans Project Authors/i);

assert.match(theme, /@font-face\s*\{[^}]*font-family:\s*"Plus Jakarta Sans";/s);
assert.match(theme, /src:\s*url\("\/static\/fonts\/plus-jakarta-sans-latin\.woff2"\)\s*format\("woff2"\)/);
assert.match(theme, /font-display:\s*swap/);
assert.match(theme, /--font-sans:\s*"Plus Jakarta Sans",\s*"Segoe UI Variable Text"/);
assert.match(theme, /--font-display:\s*"Plus Jakarta Sans",\s*"Segoe UI Variable Display"/);
assert.match(theme, /--font-mono:\s*"Cascadia Mono"/);
// Technical selectors keep the mono stack; KPI/card values stay in the product family.
assert.match(theme, /\.mono,\s*code,\s*pre,[^{]*\{[^}]*font-family:\s*var\(--font-mono\)/s);
assert.match(theme, /\.kpi-val,\s*\.pm-v,[^{]*\{[^}]*font-family:\s*var\(--font-display\)/s);
assert.doesNotMatch(theme, /\.obs-source h3\s*\{[^}]*font-family:\s*var\(--font-mono\)/s);

for (const name of ['index.html', 'theme.css', 'trial.css', 'research.css', 'betting.css', 'rotation.css', 'observability.css']) {
  const text = read(name);
  assert.doesNotMatch(text, /fonts\.googleapis\.com|fonts\.gstatic\.com|use\.typekit|cdn\.jsdelivr.*font/i, `remote font reference in ${name}`);
  assert.doesNotMatch(text, /@import\s+url\(["']?https?:/i, `remote @import in ${name}`);
}
assert.doesNotMatch(index, /"Inter"/, 'obsolete Inter fallback should be removed from index.html');
assert.match(index, /--font-sans|font-family:\s*var\(--font-sans\)|"Plus Jakarta Sans"/);

console.log('typography local-assets assertions passed');
