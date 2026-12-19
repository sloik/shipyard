/* Performance view (#/performance, kiosk mode #/performance?kiosk=1).
 * ADR-006. It reads /api/performance/* and the once-a-second "performance"
 * WebSocket frame that the main script hands to onLive. Charts are hand-drawn
 * SVG; series colors are the first three categorical slots of the dataviz
 * palette, validated on both themes' surfaces (see ds.css, .pv-s1..3).
 *
 * Loading this file touches no DOM: index.html calls show() and hide() from
 * navigateRoute, and the unit tests (internal/web/testdata) load it in a bare
 * context.
 */
(function (root) {
  'use strict';

  // Refresh interval per window. 7d, 30d and 90d have one point per UTC day.
  var WINDOWS = { '15m': 5000, '1h': 15000, '24h': 60000, '7d': 300000, '30d': 300000, '90d': 300000 };
  var COMPARE_MS = 60000; // the comparison changes slowly
  var DEFAULT_WINDOW = '1h'; // 15m covers only the current run; 1h and 24h survive restarts
  var STALE_MS = 5000;       // no live frame for this long: say updates are paused
  var SUMMARY_POLL_MS = 2000; // poll the summary while live frames are missing

  // ---- formatting -----------------------------------------------------------

  function isNum(v) { return typeof v === 'number' && isFinite(v); }
  var DASH = '–';

  function fmtBytes(n) {
    if (!isNum(n)) return DASH;
    if (n < 1024) return Math.round(n) + ' B';
    var units = ['KiB', 'MiB', 'GiB', 'TiB'];
    var v = n, i = -1;
    do { v /= 1024; i++; } while (v >= 1024 && i < units.length - 1);
    return v.toFixed(1) + ' ' + units[i];
  }

  function fmtMs(ms) {
    if (!isNum(ms)) return DASH;
    if (ms === 0) return '0 ms';
    if (ms < 1) return Math.round(ms * 1000) + ' µs';
    if (ms < 10) return ms.toFixed(1) + ' ms';
    if (ms < 1000) return Math.round(ms) + ' ms';
    return (ms / 1000).toFixed(1) + ' s';
  }

  function fmtPct(r) {
    if (!isNum(r)) return DASH;
    if (r === 0) return '0%';
    var p = r * 100;
    return (p < 10 ? p.toFixed(1) : String(Math.round(p))) + '%';
  }

  function fmtRate(n) {
    if (!isNum(n)) return DASH;
    if (n === 0) return '0/s';
    if (n < 0.01) { // quiet daily rates: per hour reads better than 0.00/s
      var h = n * 3600;
      return (h < 1 ? h.toFixed(2) : h.toFixed(1)) + '/h';
    }
    if (n < 1) return n.toFixed(2) + '/s';
    if (n < 100) return n.toFixed(1) + '/s';
    return Math.round(n) + '/s';
  }

  function fmtCount(n) {
    if (!isNum(n)) return DASH;
    return String(Math.round(n));
  }

  function fmtDuration(sec) {
    if (!isNum(sec)) return DASH;
    sec = Math.floor(sec);
    if (sec < 60) return sec + 's';
    var d = Math.floor(sec / 86400), h = Math.floor(sec % 86400 / 3600), m = Math.floor(sec % 3600 / 60);
    if (d > 0) return d + 'd ' + h + 'h';
    if (h > 0) return h + 'h ' + m + 'm';
    return m + 'm ' + (sec % 60) + 's';
  }

  function fmtUnit(v, unit) {
    if (unit === 'ms') return fmtMs(v);
    if (unit === 'ratio') return fmtPct(v);
    if (unit === 'bytes') return fmtBytes(v);
    return fmtCount(v);
  }

  function pad2(n) { return (n < 10 ? '0' : '') + n; }
  function clock(t, withSeconds) { // t: Date
    return pad2(t.getHours()) + ':' + pad2(t.getMinutes()) + (withSeconds ? ':' + pad2(t.getSeconds()) : '');
  }

  var ESC = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
  // timeLabel names a point: a UTC date for daily steps (day slots are UTC
  // days), otherwise the local clock time.
  var MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  function timeLabel(t, step, withSeconds) {
    var d = new Date(t * 1000);
    if (step >= 86400) return MONTHS[d.getUTCMonth()] + ' ' + d.getUTCDate();
    return clock(d, withSeconds);
  }

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) { return ESC[c]; });
  }

  // ---- the hash -------------------------------------------------------------

  // parseHash reads #/performance?kiosk=1&window=24h&theme=light.
  function parseHash(hash) {
    var out = { kiosk: false, window: DEFAULT_WINDOW, theme: '' };
    var q = String(hash || '').split('?')[1] || '';
    q.split('&').forEach(function (pair) {
      if (!pair) return;
      var kv = pair.split('=');
      var k = decodeURIComponent(kv[0]), v = decodeURIComponent(kv[1] || '');
      if (k === 'kiosk') out.kiosk = v === '1' || v === 'true';
      if (k === 'window' && Object.prototype.hasOwnProperty.call(WINDOWS, v)) out.window = v;
      if (k === 'theme' && (v === 'dark' || v === 'light')) out.theme = v;
    });
    return out;
  }

  // ---- SVG ------------------------------------------------------------------

  function r1(v) { return Math.round(v * 10) / 10; }

  // linePath turns (x, y|null) pairs into a path with a new segment after
  // each gap. A point with no neighbour becomes a dot (round line cap).
  function linePath(xy) {
    var d = '', seg = 0;
    function close() { if (seg === 1) d += 'l0.01 0'; seg = 0; }
    for (var i = 0; i < xy.length; i++) {
      var p = xy[i];
      if (p[1] === null) { close(); continue; }
      d += (seg === 0 ? 'M' : 'L') + r1(p[0]) + ' ' + r1(p[1]);
      seg++;
    }
    close();
    return d;
  }

  // sparkPath scales values (null = no data) into a w × h box.
  function sparkPath(values, w, h) {
    var n = values.length, lo = Infinity, hi = -Infinity;
    for (var i = 0; i < n; i++) {
      if (isNum(values[i])) { lo = Math.min(lo, values[i]); hi = Math.max(hi, values[i]); }
    }
    if (lo === Infinity) return '';
    var pad = 1.5;
    var xy = values.map(function (v, i) {
      var x = n === 1 ? w / 2 : i * (w / (n - 1));
      if (!isNum(v)) return [x, null];
      var y = hi === lo ? h / 2 : (h - pad) - (v - lo) / (hi - lo) * (h - 2 * pad);
      return [x, y];
    });
    return linePath(xy);
  }

  var CHART_W = 600, CHART_H = 180;
  var M = { l: 64, r: 10, t: 10, b: 22 };

  // chartGeometry returns the time range, the y maximum and the plot box.
  function chartGeometry(series) {
    var t0 = Infinity, t1 = -Infinity, maxV = 0, any = false;
    series.forEach(function (s) {
      (s.points || []).forEach(function (p) {
        t0 = Math.min(t0, p.t); t1 = Math.max(t1, p.t);
        if (isNum(p.v)) { any = true; maxV = Math.max(maxV, p.v); }
      });
    });
    return { t0: t0, t1: t1, maxV: maxV > 0 ? maxV : 1, any: any,
      x0: M.l, x1: CHART_W - M.r, y0: M.t, y1: CHART_H - M.b };
  }

  function xOf(g, t) { return g.t1 === g.t0 ? (g.x0 + g.x1) / 2 : g.x0 + (t - g.t0) / (g.t1 - g.t0) * (g.x1 - g.x0); }
  function yOf(g, v) { return g.y1 - v / g.maxV * (g.y1 - g.y0); }

  function lastValue(points) {
    for (var i = (points || []).length - 1; i >= 0; i--) if (isNum(points[i].v)) return points[i].v;
    return null;
  }

  // chartSVG draws a line chart: one y axis from zero, recessive grid, 2px
  // lines that break at gaps, start and end times.
  function chartSVG(opts) {
    var series = opts.series || [], format = opts.format || fmtCount;
    var g = chartGeometry(series);
    var label = esc(opts.title) + ': ' + series.map(function (s) {
      var v = lastValue(s.points);
      return esc(s.label) + ' ' + (v === null ? 'no data' : esc(format(v)));
    }).join(', ');
    var svg = '<svg class="pv-chart-svg" viewBox="0 0 ' + CHART_W + ' ' + CHART_H + '" preserveAspectRatio="none" role="img" aria-label="' + label + '">';
    if (!g.any) {
      return svg + '<text class="pv-axis-label" x="' + CHART_W / 2 + '" y="' + CHART_H / 2 + '" text-anchor="middle">No data in this window yet</text></svg>';
    }
    [1, 0.5, 0].forEach(function (f) {
      var y = r1(yOf(g, g.maxV * f));
      svg += '<line class="pv-grid' + (f === 0 ? ' pv-baseline' : '') + '" x1="' + g.x0 + '" x2="' + g.x1 + '" y1="' + y + '" y2="' + y + '"/>';
      svg += '<text class="pv-axis-label" x="' + (g.x0 - 6) + '" y="' + (y + 3) + '" text-anchor="end">' + esc(format(g.maxV * f)) + '</text>';
    });
    if (isFinite(g.t0)) {
      svg += '<text class="pv-axis-label" x="' + g.x0 + '" y="' + (CHART_H - 6) + '" text-anchor="start">' + esc(timeLabel(g.t0, opts.step)) + '</text>';
      svg += '<text class="pv-axis-label" x="' + g.x1 + '" y="' + (CHART_H - 6) + '" text-anchor="end">' + esc(timeLabel(g.t1, opts.step)) + '</text>';
    }
    series.forEach(function (s) {
      var d = linePath((s.points || []).map(function (p) {
        return [xOf(g, p.t), isNum(p.v) ? yOf(g, p.v) : null];
      }));
      if (d) svg += '<path class="pv-line ' + esc(s.cls) + '" d="' + d + '"/>';
    });
    svg += '<line class="pv-crosshair" x1="0" x2="0" y1="' + g.y0 + '" y2="' + g.y1 + '" visibility="hidden"/>';
    return svg + '</svg>';
  }

  // nearestIndex returns the index of the point closest to time t.
  function nearestIndex(points, t) {
    var best = -1, dist = Infinity;
    for (var i = 0; i < points.length; i++) {
      var dd = Math.abs(points[i].t - t);
      if (dd < dist) { dist = dd; best = i; }
    }
    return best;
  }

  function legendHTML(chart) {
    return chart.series.map(function (s) {
      var v = lastValue(s.points);
      return '<span class="pv-legend-item"><span class="pv-swatch ' + esc(s.cls) + '"></span>' + esc(s.label) +
        ' <strong>' + esc(v === null ? DASH : chart.format(v)) + '</strong></span>';
    }).join('');
  }

  // ---- tables and alerts ----------------------------------------------------

  function toolsTableHTML(rows, emptyText) {
    if (!rows || rows.length === 0) return '<div class="pv-empty">' + esc(emptyText) + '</div>';
    var html = '<table class="pv-table"><thead><tr><th>Tool</th><th>Calls</th><th>Errors</th><th>p95</th><th>Max</th></tr></thead><tbody>';
    rows.forEach(function (r) {
      html += '<tr><td class="pv-tool"><span class="pv-muted">' + esc(r.server) + '</span> ' + esc(r.tool || r.method) + '</td>' +
        '<td>' + esc(fmtCount(r.calls)) + '</td>' +
        '<td>' + esc(fmtCount(r.errors)) + ' <span class="pv-muted">(' + esc(fmtPct(r.error_rate)) + ')</span></td>' +
        '<td>' + esc(fmtMs(r.p95_ms)) + '</td><td>' + esc(fmtMs(r.max_ms)) + '</td></tr>';
    });
    return html + '</tbody></table>';
  }

  // compareHTML renders the last 24 h against the previous whole days
  // (GET /api/performance/compare). Verdicts carry a text label, never colour
  // alone; status colours mark only the problems.
  var VERDICTS = {
    more_errors: ['badge-error', 'More errors'], slower: ['badge-warning', 'Slower'],
    faster: ['badge-success', 'Faster'], fewer_errors: ['badge-success', 'Fewer errors'],
    steady: ['badge-neutral', 'Steady'], not_enough_data: ['badge-neutral', 'Not enough data']
  };
  function signedPct(r) {
    if (!isNum(r) || r === 0) return '';
    return (r > 0 ? '+' : '−') + Math.round(Math.abs(r) * 100) + '%';
  }
  function compareHTML(res) {
    if (!res) return '';
    var days = res.baseline_days || 7;
    var p = res.process || {}, cur = p.current || {}, base = p.baseline || {};
    var hasBase = !!(base.calls || p.baseline_days_with_activity);
    function was(text) { return hasBase ? ' (was ' + esc(text) + ')' : ''; }
    var out = '<p class="pv-muted pv-compare-note">Last 24 hours vs the daily average of the previous ' + days +
      ' days. Shipyard: p95 ' + esc(fmtMs(cur.p95_ms)) + was(fmtMs(base.p95_ms)) + ', peak heap ' +
      esc(fmtBytes(p.peak_heap_bytes)) + was(fmtBytes(p.baseline_peak_heap_bytes)) + ', peak goroutines ' +
      esc(fmtCount(p.peak_goroutines)) + was(fmtCount(p.baseline_peak_goroutines)) + '.' +
      (hasBase ? '' : ' No data from the previous ' + days + ' days yet: daily history builds up from now.') + '</p>';
    var tools = res.tools || [];
    if (!tools.length) return out + '<p class="pv-empty">No tool calls in the last 24 hours or the days before</p>';
    out += '<table class="pv-table"><thead><tr><th>Change</th><th>Tool</th><th class="num">p95 now</th>' +
      '<th class="num">p95 before</th><th class="num">Errors now</th><th class="num">Errors before</th>' +
      '<th class="num" title="Last 24 hours / average day before">Calls 24 h / day before</th></tr></thead><tbody>';
    tools.forEach(function (t) {
      var v = VERDICTS[t.verdict] || ['badge-neutral', t.verdict];
      var c = t.current || {}, b = t.baseline || {};
      var before = function (text) { return b.calls ? esc(text) : '—'; };
      var change = t.verdict === 'slower' || t.verdict === 'faster' ? ' ' + signedPct(t.p95_change) : '';
      out += '<tr><td><span class="badge ' + v[0] + '">' + esc(v[1] + change) + '</span></td>' +
        '<td><span class="pv-muted">' + esc(t.server) + '</span> ' + esc(t.tool || t.method) + '</td>' +
        '<td class="num">' + esc(fmtMs(c.p95_ms)) + '</td><td class="num">' + before(fmtMs(b.p95_ms)) + '</td>' +
        '<td class="num">' + esc(fmtPct(c.error_rate)) + '</td><td class="num">' + before(fmtPct(b.error_rate)) + '</td>' +
        '<td class="num">' + esc(fmtCount(c.calls)) + ' / ' + (b.calls ? esc(fmtCount(Math.round(b.calls / days))) : '—') + '</td></tr>';
    });
    return out + '</tbody></table>';
  }

  function severityClass(sev) { return sev === 'critical' ? 'danger' : 'warning'; }

  function alertsStripHTML(active) {
    if (!active || active.length === 0) {
      return '<span class="pv-alert pv-alert-ok"><span class="pv-dot"></span>No active alerts</span>';
    }
    return active.map(function (a) {
      var state = a.state === 'firing' ? 'Firing' : 'Pending';
      return '<span class="pv-alert pv-alert-' + severityClass(a.severity) + (a.state === 'firing' ? '' : ' pv-alert-pending') + '">' +
        '<span class="pv-dot"></span><strong>' + state + '</strong> ' + esc(a.description || a.rule_id) +
        ': ' + esc(fmtUnit(a.value, a.unit)) + ' <span class="pv-muted">(limit ' + esc(fmtUnit(a.threshold, a.unit)) + ')</span></span>';
    }).join('');
  }

  function alertHistoryHTML(recent) {
    if (!recent || recent.length === 0) return '<div class="pv-empty">No alerts in this run or the saved history</div>';
    return '<ul class="pv-history">' + recent.map(function (h) {
      var t = new Date(h.time);
      var when = isNaN(t.getTime()) ? '' : clock(t, true);
      var badge = h.to === 'firing' ? 'badge-' + (h.severity === 'critical' ? 'error' : 'warning') : 'badge-success';
      return '<li><span class="pv-muted">' + esc(when) + '</span> <span class="badge ' + badge + '">' + esc(h.to) + '</span> ' + esc(h.message) + '</li>';
    }).join('') + '</ul>';
  }

  var TILE_RULES = {
    memory: ['heap'], goroutines: ['goroutines'], latency: ['latency_p95'],
    errors: ['error_rate'], capture: ['capture_drops', 'telemetry_drops'], calls: []
  };

  // tileTone colors a tile by its firing alert: critical → danger, else warning.
  function tileTone(tile, active) {
    var rules = TILE_RULES[tile] || [], tone = '';
    (active || []).forEach(function (a) {
      if (a.state !== 'firing' || rules.indexOf(a.rule_id) === -1) return;
      if (a.severity === 'critical') tone = 'danger';
      else if (!tone) tone = 'warning';
    });
    return tone;
  }

  // ---- the view -------------------------------------------------------------

  var TILES = [
    { id: 'memory', label: 'Memory', metric: 'mem_total_bytes',
      value: function (s) { return fmtBytes(s.mem_total_bytes); },
      sub: function (s) { return 'heap ' + fmtBytes(s.heap_bytes); } },
    { id: 'goroutines', label: 'Goroutines', metric: 'goroutines',
      value: function (s) { return fmtCount(s.goroutines); },
      sub: function (s) { return 'GC pause p99 ' + fmtMs(s.gc_pause_p99_ms); } },
    { id: 'calls', label: 'Calls / s', metric: 'calls_per_s',
      value: function (s) { return fmtRate(s.calls_per_second); },
      sub: function (s) { return fmtCount(s.calls_1m) + ' calls in the last minute'; } },
    { id: 'latency', label: 'p95 latency', metric: 'latency_p95_ms',
      value: function (s) { return fmtMs(s.p95_ms); },
      sub: function (s) { return 'p50 ' + fmtMs(s.p50_ms) + ' · p99 ' + fmtMs(s.p99_ms); } },
    { id: 'errors', label: 'Error rate', metric: 'error_rate',
      value: function (s) { return fmtPct(s.error_rate); },
      sub: function (s) { return fmtCount(s.errors_1m) + ' errors in the last minute'; } },
    { id: 'capture', label: 'Capture queue', metric: 'capture_queue_depth',
      value: function (s) { return fmtCount(s.capture_queue_depth); },
      sub: function (s) { return fmtCount(s.capture_drops_total) + ' dropped · telemetry ' + fmtCount(s.telemetry_drops_total); } }
  ];

  var CHARTS = [
    { id: 'latency', title: 'Tool-call latency', format: fmtMs, series: [
      { metric: 'latency_p50_ms', label: 'p50', cls: 'pv-s1' },
      { metric: 'latency_p95_ms', label: 'p95', cls: 'pv-s2' },
      { metric: 'latency_p99_ms', label: 'p99', cls: 'pv-s3' }] },
    { id: 'traffic', title: 'Calls and errors per second', format: fmtRate, series: [
      { metric: 'calls_per_s', label: 'calls', cls: 'pv-s1' },
      { metric: 'errors_per_s', label: 'errors', cls: 'pv-s2' }] },
    { id: 'memory', title: 'Memory', format: fmtBytes, series: [
      { metric: 'mem_total_bytes', label: 'Go memory', cls: 'pv-s1' },
      { metric: 'heap_bytes', label: 'heap', cls: 'pv-s2' }] }
  ];

  function metricsToFetch() {
    var seen = {}, out = [];
    TILES.forEach(function (t) { if (!seen[t.metric]) { seen[t.metric] = 1; out.push(t.metric); } });
    CHARTS.forEach(function (c) {
      c.series.forEach(function (s) { if (!seen[s.metric]) { seen[s.metric] = 1; out.push(s.metric); } });
    });
    return out;
  }

  var state = {
    active: false, bound: false, kiosk: false, window: DEFAULT_WINDOW,
    summary: null, alerts: [], liveAt: 0, summaryAt: 0, summaryInFlight: false,
    series: {}, slow: [], erroring: [], recent: [],
    timer: null, nextRefresh: 0, inFlight: false, loadError: '',
    savedTheme: null, keyHandler: null
  };

  function doc() { return root.document; }
  function el(id) { return doc().getElementById(id); }

  function getJSON(url) {
    return root.fetch(url, { cache: 'no-store' }).then(function (resp) {
      if (!resp.ok) throw new Error(url + ': HTTP ' + resp.status);
      return resp.json();
    });
  }

  function buildSkeleton() {
    var tiles = el('pv-tiles');
    if (tiles && !tiles.firstChild) {
      tiles.innerHTML = TILES.map(function (t) {
        return '<div class="pv-tile" data-tile="' + t.id + '">' +
          '<div class="pv-tile-label">' + esc(t.label) + '</div>' +
          '<div class="pv-tile-value">' + DASH + '</div>' +
          '<div class="pv-tile-sub"></div>' +
          '<svg class="pv-spark" viewBox="0 0 120 28" preserveAspectRatio="none" aria-hidden="true"><path class="pv-line pv-s1" d=""/></svg>' +
          '</div>';
      }).join('');
    }
    var charts = el('pv-charts');
    if (charts && !charts.firstChild) {
      charts.innerHTML = CHARTS.map(function (c) {
        return '<section class="pv-chart" data-chart="' + c.id + '">' +
          '<header class="pv-chart-head"><span class="pv-panel-title">' + esc(c.title) + '</span><span class="pv-legend"></span></header>' +
          '<div class="pv-chart-body"></div><div class="pv-tooltip" hidden></div></section>';
      }).join('');
      Array.prototype.forEach.call(charts.querySelectorAll('.pv-chart'), bindHover);
    }
  }

  function chartData(c) {
    var first = state.series[c.series[0].metric];
    return { title: c.title, format: c.format, step: first ? first.step_seconds : 0, series: c.series.map(function (s) {
      var res = state.series[s.metric];
      return { label: s.label, cls: s.cls, points: res ? res.points : [] };
    }) };
  }

  // bindHover shows a crosshair and the values at the nearest point.
  function bindHover(section) {
    var body = section.querySelector('.pv-chart-body');
    var tip = section.querySelector('.pv-tooltip');
    var chart = CHARTS.filter(function (c) { return c.id === section.getAttribute('data-chart'); })[0];
    body.addEventListener('mousemove', function (e) {
      var data = chartData(chart), g = chartGeometry(data.series);
      var svg = body.querySelector('svg'), line = svg && svg.querySelector('.pv-crosshair');
      if (!g.any || !line) return;
      var rect = svg.getBoundingClientRect();
      var x = (e.clientX - rect.left) / rect.width * CHART_W;
      var t = g.t0 + Math.min(Math.max((x - g.x0) / (g.x1 - g.x0), 0), 1) * (g.t1 - g.t0);
      var pts = data.series[0].points, i = nearestIndex(pts, t);
      if (i < 0) return;
      var px = xOf(g, pts[i].t);
      line.setAttribute('x1', px); line.setAttribute('x2', px); line.setAttribute('visibility', 'visible');
      var rows = data.series.map(function (s) {
        var p = s.points[i];
        return '<div><span class="pv-swatch ' + esc(s.cls) + '"></span>' + esc(s.label) + ' <strong>' +
          esc(p && isNum(p.v) ? chart.format(p.v) : 'no data') + '</strong></div>';
      }).join('');
      var partial = data.step >= 86400 && i === pts.length - 1 ? ' (so far)' : '';
      tip.innerHTML = '<div class="pv-muted">' + esc(timeLabel(pts[i].t, data.step, true) + partial) + '</div>' + rows;
      tip.hidden = false;
      var left = px / CHART_W * rect.width;
      tip.style.left = Math.min(left + 12, rect.width - tip.offsetWidth - 4) + 'px';
    });
    body.addEventListener('mouseleave', function () {
      var line = body.querySelector('.pv-crosshair');
      if (line) line.setAttribute('visibility', 'hidden');
      tip.hidden = true;
    });
  }

  function renderLive() {
    var s = state.summary;
    var health = el('pv-health');
    if (s && health) {
      var map = { ok: ['badge-success', 'Healthy'], degraded: ['badge-warning', 'Degraded'], critical: ['badge-error', 'Critical'] };
      var h = map[s.health] || ['badge-neutral', s.health || 'Unknown'];
      health.className = 'badge ' + h[0];
      health.textContent = h[1];
      el('pv-uptime').textContent = 'up ' + fmtDuration(s.uptime_seconds) + ' · ' + fmtCount(s.ws_clients) + ' live clients';
    }
    var tiles = el('pv-tiles');
    if (s && tiles) {
      TILES.forEach(function (t) {
        var node = tiles.querySelector('[data-tile="' + t.id + '"]');
        if (!node) return;
        node.querySelector('.pv-tile-value').textContent = t.value(s);
        node.querySelector('.pv-tile-sub').textContent = t.sub(s);
        var tone = tileTone(t.id, state.alerts);
        node.classList.toggle('pv-tone-warning', tone === 'warning');
        node.classList.toggle('pv-tone-danger', tone === 'danger');
      });
    }
    var strip = el('pv-alerts');
    if (strip) strip.innerHTML = alertsStripHTML(state.alerts);
    renderUpdated();
  }

  function renderUpdated() {
    var node = el('pv-updated');
    if (!node) return;
    var last = Math.max(state.liveAt, state.summaryAt);
    var stale = !last || Date.now() - last > STALE_MS;
    if (state.loadError) {
      node.textContent = 'Could not load data: ' + state.loadError;
    } else if (!last) {
      node.textContent = 'Loading…';
    } else if (stale && Date.now() - state.liveAt > STALE_MS) {
      node.textContent = 'Live updates paused · last data ' + clock(new Date(last), true);
    } else {
      node.textContent = 'Live';
    }
    node.classList.toggle('pv-stale', !!state.loadError || (stale && !!last));
  }

  function renderTrends() {
    var tiles = el('pv-tiles');
    if (tiles) {
      TILES.forEach(function (t) {
        var path = tiles.querySelector('[data-tile="' + t.id + '"] .pv-spark path');
        var res = state.series[t.metric];
        if (path) path.setAttribute('d', res ? sparkPath(res.points.map(function (p) { return p.v; }), 120, 28) : '');
      });
    }
    var charts = el('pv-charts');
    if (charts) {
      CHARTS.forEach(function (c) {
        var section = charts.querySelector('[data-chart="' + c.id + '"]');
        if (!section) return;
        var data = chartData(c);
        section.querySelector('.pv-chart-body').innerHTML = chartSVG(data);
        section.querySelector('.pv-legend').innerHTML = legendHTML(data);
      });
    }
    var slow = el('pv-slow-tools');
    if (slow) slow.innerHTML = toolsTableHTML(state.slow, 'No tool calls in this window');
    var errs = el('pv-error-tools');
    if (errs) errs.innerHTML = toolsTableHTML(state.erroring.filter(function (r) { return r.errors > 0; }), 'No errors in this window');
    var hist = el('pv-alert-history');
    if (hist) hist.innerHTML = alertHistoryHTML(state.recent);
    var cmp = el('pv-compare');
    if (cmp && state.compare) cmp.innerHTML = compareHTML(state.compare);
  }

  function fetchCompare() {
    if (state.compareInFlight) return;
    state.compareInFlight = true;
    getJSON('/api/performance/compare?limit=12').then(function (body) {
      state.compare = body;
      if (state.active) renderTrends();
    }).catch(function () { /* shown by the next refresh's error, if any */ }).then(function () {
      state.compareInFlight = false;
      state.nextCompare = Date.now() + COMPARE_MS;
    });
  }

  function renderWindowButtons() {
    var box = el('pv-window');
    if (!box) return;
    Array.prototype.forEach.call(box.querySelectorAll('button[data-window]'), function (b) {
      var on = b.getAttribute('data-window') === state.window;
      b.classList.toggle('seg-active', on);
      b.classList.toggle('seg-inactive', !on);
      b.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
  }

  function fetchSummary() {
    if (state.summaryInFlight) return;
    state.summaryInFlight = true;
    getJSON('/api/performance/summary').then(function (body) {
      state.summary = body.summary;
      state.alerts = body.active_alerts || [];
      state.summaryAt = Date.now();
      state.loadError = '';
      if (state.active) renderLive();
    }).catch(function (err) {
      state.loadError = err.message;
      if (state.active) renderUpdated();
    }).then(function () { state.summaryInFlight = false; });
  }

  // refresh loads the trends for the current window. One refresh at a time.
  function refresh() {
    if (state.inFlight) return;
    state.inFlight = true;
    var win = state.window;
    var w = encodeURIComponent(win);
    var metrics = metricsToFetch();
    var requests = metrics.map(function (m) {
      return getJSON('/api/performance/series?metric=' + encodeURIComponent(m) + '&window=' + w);
    });
    requests.push(getJSON('/api/performance/tools?window=' + w + '&sort=p95&limit=8'));
    requests.push(getJSON('/api/performance/tools?window=' + w + '&sort=errors&limit=8'));
    requests.push(getJSON('/api/performance/alerts?limit=12'));
    Promise.all(requests).then(function (res) {
      if (win !== state.window) return; // the window changed meanwhile
      metrics.forEach(function (m, i) { state.series[m] = res[i]; });
      state.slow = res[metrics.length].tools || [];
      state.erroring = res[metrics.length + 1].tools || [];
      state.recent = res[metrics.length + 2].recent || [];
      state.loadError = '';
      if (state.active) renderTrends();
    }).catch(function (err) {
      state.loadError = err.message;
    }).then(function () {
      state.inFlight = false;
      state.nextRefresh = Date.now() + WINDOWS[state.window];
      if (state.active) renderUpdated();
    });
  }

  // tick runs once a second while the view is shown and the page visible.
  function tick() {
    if (!state.active) return;
    renderUpdated();
    if (doc().hidden) return;
    var now = Date.now();
    if (now - state.liveAt > SUMMARY_POLL_MS && now - state.summaryAt > SUMMARY_POLL_MS) fetchSummary();
    if (now >= state.nextRefresh) refresh();
    if (now >= (state.nextCompare || 0)) fetchCompare();
  }

  function setWindow(win) {
    if (!Object.prototype.hasOwnProperty.call(WINDOWS, win) || win === state.window) return;
    state.window = win;
    state.series = {};
    renderWindowButtons();
    renderTrends();
    state.nextRefresh = 0;
    if (state.kiosk && root.history && root.history.replaceState) {
      root.history.replaceState(null, '', '#/performance?kiosk=1&window=' + win);
    }
    refresh();
  }

  function fullscreenSupported() {
    var d = doc().documentElement;
    return !!(d && d.requestFullscreen && doc().fullscreenEnabled !== false);
  }

  function bindControls() {
    if (state.bound) return;
    state.bound = true;
    var box = el('pv-window');
    if (box) box.addEventListener('click', function (e) {
      var b = e.target.closest('button[data-window]');
      if (b) setWindow(b.getAttribute('data-window'));
    });
    var kiosk = el('pv-kiosk-btn');
    if (kiosk) kiosk.addEventListener('click', function () {
      root.location.hash = '#/performance?kiosk=1&window=' + state.window;
    });
    var exit = el('pv-exit-kiosk');
    if (exit) exit.addEventListener('click', exitKiosk);
    var fs = el('pv-fullscreen');
    if (fs) fs.addEventListener('click', function () {
      if (doc().fullscreenElement) doc().exitFullscreen();
      else if (fullscreenSupported()) doc().documentElement.requestFullscreen().catch(function () {});
    });
  }

  function exitKiosk() {
    if (doc().fullscreenElement && doc().exitFullscreen) doc().exitFullscreen().catch(function () {});
    root.location.hash = '#performance';
  }

  function applyKiosk(opts) {
    var body = doc().body, html = doc().documentElement;
    state.kiosk = opts.kiosk;
    body.classList.toggle('pv-kiosk', opts.kiosk);
    var fs = el('pv-fullscreen');
    if (fs) fs.hidden = !(opts.kiosk && fullscreenSupported());
    if (opts.kiosk && opts.theme) {
      if (state.savedTheme === null) state.savedTheme = html.getAttribute('data-theme') || '';
      html.setAttribute('data-theme', opts.theme);
    } else {
      restoreTheme();
    }
    if (opts.kiosk && !state.keyHandler) {
      state.keyHandler = function (e) { if (e.key === 'Escape' && !doc().fullscreenElement) exitKiosk(); };
      doc().addEventListener('keydown', state.keyHandler);
    } else if (!opts.kiosk) {
      removeKeyHandler();
    }
  }

  function restoreTheme() {
    if (state.savedTheme === null) return;
    var html = doc().documentElement;
    if (state.savedTheme) html.setAttribute('data-theme', state.savedTheme);
    else html.removeAttribute('data-theme');
    state.savedTheme = null;
  }

  function removeKeyHandler() {
    if (state.keyHandler) doc().removeEventListener('keydown', state.keyHandler);
    state.keyHandler = null;
  }

  // ---- public API -------------------------------------------------------------

  // show opens the view (or applies a new hash to it): #/performance?kiosk=1&window=24h&theme=light.
  function show(hash) {
    var opts = parseHash(hash);
    var wasActive = state.active;
    state.active = true;
    buildSkeleton();
    bindControls();
    applyKiosk(opts);
    if (opts.window !== state.window) { state.window = opts.window; state.series = {}; }
    renderWindowButtons();
    renderLive();
    renderTrends();
    if (!wasActive) {
      state.nextRefresh = 0;
      tick();
      state.timer = root.setInterval(tick, 1000);
    } else {
      state.nextRefresh = 0;
      tick();
    }
  }

  // hide stops the timers and leaves kiosk mode.
  function hide() {
    if (!state.active) return;
    state.active = false;
    if (state.timer) root.clearInterval(state.timer);
    state.timer = null;
    doc().body.classList.remove('pv-kiosk');
    restoreTheme();
    removeKeyHandler();
  }

  // onLive takes the once-a-second WebSocket frame.
  function onLive(frame) {
    if (!frame || !frame.summary) return;
    state.summary = frame.summary;
    state.alerts = frame.active_alerts || [];
    state.liveAt = Date.now();
    state.loadError = '';
    if (state.active) renderLive();
  }

  root.ShipyardPerformance = {
    show: show,
    hide: hide,
    onLive: onLive,
    __test: {
      parseHash: parseHash, sparkPath: sparkPath, chartSVG: chartSVG, nearestIndex: nearestIndex,
      fmtBytes: fmtBytes, fmtMs: fmtMs, fmtPct: fmtPct, fmtRate: fmtRate, fmtDuration: fmtDuration,
      esc: esc, toolsTableHTML: toolsTableHTML, alertsStripHTML: alertsStripHTML,
      alertHistoryHTML: alertHistoryHTML, tileTone: tileTone, metricsToFetch: metricsToFetch,
      compareHTML: compareHTML, timeLabel: timeLabel
    }
  };
})(window);
