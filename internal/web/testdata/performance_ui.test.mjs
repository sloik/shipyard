// Unit tests for internal/web/ui/performance.js (the Performance view).
// Run: node --test internal/web/testdata/ (part of `make script-check`).
// The file lives outside ui/ so it is not embedded into the binary.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import vm from 'node:vm';

const here = dirname(fileURLToPath(import.meta.url));
const source = readFileSync(join(here, '..', 'ui', 'performance.js'), 'utf8');

function load() {
  const window = {};
  vm.runInNewContext(source, { window });
  assert.ok(window.ShipyardPerformance, 'performance.js must define window.ShipyardPerformance');
  return window.ShipyardPerformance;
}

const P = load();
const T = P.__test;

test('loading the script touches no DOM and exposes show/hide/onLive', () => {
  for (const fn of ['show', 'hide', 'onLive']) assert.equal(typeof P[fn], 'function', fn);
});

test('onLive before the view is shown stores the frame without throwing', () => {
  const fresh = load();
  fresh.onLive({ type: 'performance', summary: { health: 'ok' }, active_alerts: [] });
});

test('parseHash reads kiosk, window and theme from the hash query', () => {
  assert.deepEqual({ ...T.parseHash('#performance') }, { kiosk: false, window: '1h', theme: '' });
  assert.deepEqual({ ...T.parseHash('#/performance?kiosk=1') }, { kiosk: true, window: '1h', theme: '' });
  assert.deepEqual({ ...T.parseHash('#/performance?kiosk=1&window=24h&theme=light') },
    { kiosk: true, window: '24h', theme: 'light' });
  assert.deepEqual({ ...T.parseHash('#/performance?window=30d') }, { kiosk: false, window: '30d', theme: '' });
  assert.deepEqual({ ...T.parseHash('#/performance?window=2d&theme=pink&kiosk=0') },
    { kiosk: false, window: '1h', theme: '' }, 'unknown values fall back to defaults');
});

test('sparkPath scales into the box and breaks the line at gaps', () => {
  const d = T.sparkPath([0, 10, null, 5, 10], 40, 10);
  const moves = d.match(/M/g) || [];
  assert.equal(moves.length, 2, `a gap starts a new segment: ${d}`);
  assert.ok(!/NaN|Infinity/.test(d), d);
  const nums = d.match(/-?\d+(\.\d+)?/g).map(Number);
  for (const n of nums) assert.ok(n >= -0.5 && n <= 40.5, `point ${n} outside the box: ${d}`);
  assert.equal(T.sparkPath([null, null], 40, 10), '', 'no data, no path');
  assert.equal(T.sparkPath([], 40, 10), '');
});

test('sparkPath draws an isolated point as a dot, and a flat line mid-height', () => {
  const dot = T.sparkPath([null, 3, null], 40, 10);
  assert.match(dot, /^M[\d.]+ [\d.]+l0\.01 0$/, dot);
  const flat = T.sparkPath([2, 2, 2], 40, 10);
  assert.ok(!/NaN/.test(flat), flat);
});

test('chartSVG draws one line per series with data, labels and no NaN', () => {
  const pts = (vals) => vals.map((v, i) => ({ t: 1000 + i * 60, v }));
  const svg = T.chartSVG({
    title: 'Latency',
    series: [
      { label: 'p50', cls: 'pv-s1', points: pts([1, 2, null, 3]) },
      { label: 'p95', cls: 'pv-s2', points: pts([5, 8, null, 9]) },
      { label: 'p99', cls: 'pv-s3', points: pts([null, null, null, null]) },
    ],
    format: T.fmtMs,
  });
  assert.match(svg, /^<svg[^>]*role="img"/);
  assert.match(svg, /aria-label="Latency[^"]*"/);
  assert.equal((svg.match(/class="pv-line pv-s1"/g) || []).length, 1);
  assert.equal((svg.match(/class="pv-line pv-s2"/g) || []).length, 1);
  assert.equal((svg.match(/class="pv-line pv-s3"/g) || []).length, 0, 'a series without data draws no line');
  assert.ok(svg.includes('9.0 ms') || svg.includes('9 ms'), 'the top gridline shows the maximum');
  assert.ok(!/NaN|undefined|Infinity/.test(svg), svg);
});

test('chartSVG without any data says so', () => {
  const svg = T.chartSVG({ title: 'Calls', series: [{ label: 'calls', cls: 'pv-s1', points: [] }], format: T.fmtRate });
  assert.match(svg, /No data/);
});

test('formatters', () => {
  assert.equal(T.fmtBytes(0), '0 B');
  assert.equal(T.fmtBytes(1536), '1.5 KiB');
  assert.equal(T.fmtBytes(3.5 * 1024 * 1024), '3.5 MiB');
  assert.equal(T.fmtBytes(1024 ** 3), '1.0 GiB');
  assert.equal(T.fmtMs(0.05), '50 µs');
  assert.equal(T.fmtMs(1.234), '1.2 ms');
  assert.equal(T.fmtMs(15), '15 ms');
  assert.equal(T.fmtMs(2500), '2.5 s');
  assert.equal(T.fmtPct(0), '0%');
  assert.equal(T.fmtPct(0.0123), '1.2%');
  assert.equal(T.fmtPct(0.5), '50%');
  assert.equal(T.fmtRate(0.04), '0.04/s');
  assert.equal(T.fmtRate(0.0015), '5.4/h', 'quiet daily rates read per hour, not 0.00/s');
  assert.equal(T.fmtRate(0.00002), '0.07/h');
  assert.equal(T.fmtRate(12.34), '12.3/s');
  assert.equal(T.fmtRate(1234.5), '1235/s');
  assert.equal(T.fmtDuration(59), '59s');
  assert.equal(T.fmtDuration(3600), '1h 0m');
  assert.equal(T.fmtDuration(90061), '1d 1h');
  for (const f of [T.fmtBytes, T.fmtMs, T.fmtPct, T.fmtRate, T.fmtDuration]) {
    assert.equal(f(undefined), '–');
    assert.equal(f(null), '–');
  }
});

test('names from child servers are escaped', () => {
  assert.equal(T.esc('<img src=x onerror=alert(1)>&"\''), '&lt;img src=x onerror=alert(1)&gt;&amp;&quot;&#39;');
  const html = T.toolsTableHTML([{ server: '<b>s</b>', tool: '<script>x</script>', method: 'tools/call',
    calls: 3, errors: 1, error_rate: 1 / 3, p95_ms: 12, max_ms: 20 }], 'none');
  assert.ok(!html.includes('<script>') && !html.includes('<b>'), html);
  assert.ok(html.includes('&lt;script&gt;'), html);
  const strip = T.alertsStripHTML([{ rule_id: 'error_rate', severity: 'warning', state: 'firing',
    description: '<i>bad</i>', value: 0.5, threshold: 0.1, unit: 'ratio' }]);
  assert.ok(!strip.includes('<i>'), strip);
  const hist = T.alertHistoryHTML([{ time: '2026-12-19T10:00:00Z', rule_id: 'x', severity: 'critical',
    to: 'firing', message: '<u>m</u>' }]);
  assert.ok(!hist.includes('<u>'), hist);
});

test('tools table and alert strip have empty states', () => {
  assert.match(T.toolsTableHTML([], 'No calls yet'), /No calls yet/);
  assert.match(T.alertsStripHTML([]), /No active alerts/);
  assert.match(T.alertHistoryHTML([]), /No alerts/);
});

test('a tile takes the tone of its firing alert', () => {
  const firing = (rule, severity) => ({ rule_id: rule, severity, state: 'firing' });
  assert.equal(T.tileTone('latency', [firing('latency_p95', 'warning')]), 'warning');
  assert.equal(T.tileTone('memory', [firing('heap', 'critical')]), 'danger');
  assert.equal(T.tileTone('goroutines', [firing('goroutines', 'critical')]), 'danger');
  assert.equal(T.tileTone('capture', [firing('telemetry_drops', 'warning')]), 'warning');
  assert.equal(T.tileTone('errors', [{ rule_id: 'error_rate', severity: 'warning', state: 'pending' }]), '',
    'a pending alert does not color the tile yet');
  assert.equal(T.tileTone('calls', [firing('latency_p95', 'warning')]), '');
});

test('compareHTML puts a labelled verdict on every tool, problems as status badges', () => {
  const res = {
    baseline_days: 7, baseline_from: '2026-12-10T00:00:00Z', baseline_to: '2026-12-16T23:59:59Z',
    process: { current: { calls: 120, p95_ms: 30 }, baseline: { calls: 900, p95_ms: 20 },
      peak_heap_bytes: 8 << 20, baseline_peak_heap_bytes: 6 << 20, peak_goroutines: 40, baseline_peak_goroutines: 35 },
    tools: [
      { server: 'alpha', tool: '<b>x</b>', verdict: 'slower', p95_change: 1.5,
        current: { calls: 50, p95_ms: 75, error_rate: 0 }, baseline: { calls: 300, p95_ms: 30, error_rate: 0 } },
      { server: 'beta', tool: 'y', verdict: 'steady', p95_change: 0,
        current: { calls: 50, p95_ms: 10, error_rate: 0 }, baseline: { calls: 300, p95_ms: 10, error_rate: 0 } },
      { server: 'beta', tool: 'z', verdict: 'not_enough_data', p95_change: 0,
        current: { calls: 1, p95_ms: 10, error_rate: 0 }, baseline: { calls: 0, p95_ms: 0, error_rate: 0 } }
    ]
  };
  const html = T.compareHTML(res);
  assert.match(html, /badge-warning[^>]*>[^<]*Slower/);
  assert.match(html, /\+150%/);
  assert.match(html, /Steady/);
  assert.match(html, /Not enough data/);
  assert.ok(!html.includes('<b>x</b>'), 'tool names are escaped');
  assert.match(html, /previous 7 days/);
  assert.match(html, />50 \/ 43</, 'calls: last 24 h against the average day (300 / 7)');
  assert.match(T.compareHTML({ tools: [], process: {}, baseline_days: 7 }), /No tool calls/);
  assert.equal(T.compareHTML(null), '');
});

test('compareHTML shows a missing baseline as missing, not as zero', () => {
  const html = T.compareHTML({
    baseline_days: 7,
    process: { current: { calls: 5, p95_ms: 12 }, baseline: { calls: 0, p95_ms: 0 }, peak_heap_bytes: 1 << 20,
      baseline_peak_heap_bytes: 0, peak_goroutines: 20, baseline_peak_goroutines: 0, baseline_days_with_activity: 0 },
    tools: [{ server: 'a', tool: 't', verdict: 'not_enough_data', current: { calls: 5, p95_ms: 12, error_rate: 0 },
      baseline: { calls: 0, p95_ms: 0, error_rate: 0 } }]
  });
  assert.ok(!/was 0/.test(html), 'no "was 0 ms" for days without data');
  assert.match(html, /No data from the previous 7 days yet/);
  assert.match(html, /<td class="num">—<\/td>/, 'p95 and errors before show a dash');
});

test('daily charts label their axis and tooltip with dates, not clock times', () => {
  const day = Date.UTC(2026, 11, 12) / 1000;
  const points = [0, 1, 2, 3, 4, 5, 6].map((i) => ({ t: day + i * 86400, v: i }));
  const svg = T.chartSVG({ title: 'Calls', series: [{ label: 'calls', cls: 'pv-s1', points }], step: 86400 });
  assert.match(svg, />Dec 12</);
  assert.match(svg, />Dec 18</);
  assert.ok(!/>\d\d:\d\d</.test(svg), 'no HH:MM labels on a daily chart');
  assert.equal(T.timeLabel(day + 6 * 86400, 86400, true), 'Dec 18');
  assert.match(T.timeLabel(day + 3600, 60, false), /^\d\d:\d\d$/);
});
