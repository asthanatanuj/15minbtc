"""Present the original Live terminal with a theme, not a second implementation.

The source HTML, renderer, panels, thresholds and interactions all come from
btc15.terminal_chart. Only colors, CSS and CSP-compatible event binding change.
"""

from functools import lru_cache
import re


# Color tokens only: keep every drawing instruction, coordinate, tag and rule.
CHART_COLORS = {
    "'#182436'": "chartColor('--grid')",
    "'#7c93b0'": "chartColor('--muted')",
    "'#26a69a'": "chartColor('--green')",
    "'#ef5350'": "chartColor('--red')",
    "'#ff6b6b'": "chartColor('--supply')",
    "'#4be3c1'": "chartColor('--demand')",
    "'#ff4081'": "chartColor('--supply-rejection')",
    "'#00e6b4'": "chartColor('--demand-rejection')",
    "'#f6c358'": "chartColor('--gold')",
    "'#58e1bb'": "chartColor('--green')",
    "'#ff7c7c'": "chartColor('--red')",
    "'#1b3b4b'": "chartColor('--price-bg')",
    "'#5ce1e6'": "chartColor('--cyan')",
    "'rgba(255,255,255,0.22)'": "chartColor('--crosshair')",
}


@lru_cache(maxsize=1)
def terminal_assets():
    from btc15.terminal_chart import CHART_HTML

    css = re.search(r"<style>(.*?)</style>", CHART_HTML, re.S).group(1)
    script = re.search(r"<script>(.*?)</script>", CHART_HTML, re.S).group(1)
    html = re.sub(r"<style>.*?</style>", '<link rel="stylesheet" href="/terminal.css">', CHART_HTML, flags=re.S)
    html = re.sub(r"<script>.*?</script>", '<script src="/terminal.js" defer></script>', html, flags=re.S)
    html = html.replace('<canvas id="chart">', '<canvas id="chart" tabindex="0" role="img" aria-label="Terminal live candles with A, B and optional C signals, supply and demand, rejection zones, fair-value gaps and strike">')
    html = html.replace('  <aside>', '  <aside>' + STRIKE_PANEL, 1)
    html = html.replace('    <button onclick="resetView()">Follow Live</button>', CALL_CHECKS + '    <button onclick="resetView()">Follow Live</button>', 1)
    bindings = []

    def bind(match):
        prefix, event, code = match.groups()
        identifier = re.search(r'\bid="([^"]+)"', prefix)
        if identifier:
            element_id = identifier.group(1)
        else:
            element_id = f"terminal-action-{len(bindings)}"
            prefix += f' id="{element_id}"'
        bindings.append(f'document.getElementById("{element_id}").addEventListener("{event[2:]}", () => {{ {code}; }});')
        return prefix

    # The original inline callbacks become equivalent listeners; no unsafe-inline
    # script policy is required for the embedded terminal.
    html = re.sub(r'(<(?:button|input)\b[^>]*?)\s+(onclick|onchange)="([^"]*)"', bind, html)
    for original, themed in CHART_COLORS.items():
        script = script.replace(original, themed)
    script = script.replace("function draw() {", """function draw() {
  const chartStyle = getComputedStyle(document.documentElement);
  const chartColor = name => chartStyle.getPropertyValue(name).trim();""")
    script = script.replace('function updatePanels() {', 'function updatePanels() {\n  updateStrikePanel();', 1)
    script += "\n" + CALL_CHECK_SCRIPT + "\n" + STRIKE_SCRIPT + "\n" + "\n".join(bindings) + "\n" + THEME_BRIDGE
    script = "const workspaceFetch = window.fetch.bind(window);\nwindow.fetch = async (...args) => { const response = await workspaceFetch(...args); if (response.status === 401) window.top.location.replace('/login'); return response; };\n" + script
    return html, css, script


STRIKE_PANEL = """
    <section class="card strike-model" aria-label="One-minute strike model">
      <h3>BTC15 · 60-second call</h3>
      <div class="strike-model-reading"><b id="strike-model-side">Waiting</b><strong id="strike-model-confidence">—</strong></div>
      <p class="strike-model-caption">Coinbase price on the called side of strike at +60s</p>
      <div class="kv"><span>At / above strike</span><b id="strike-model-up">—</b></div>
      <div class="kv"><span>Below strike</span><b id="strike-model-down">—</b></div>
      <div class="kv"><span>Call deadline</span><b id="strike-model-due">—</b></div>
      <div class="kv"><span>Original 15m · YES</span><b id="strike-model-legacy">—</b></div>
      <div class="kv"><span>Scored live calls</span><b id="strike-model-score">0</b></div>
      <div id="strike-model-last" class="strike-model-note"></div>
      <div id="strike-model-test" class="strike-model-note"></div>
      <p id="strike-model-status" class="strike-model-note" role="status">Preparing model inputs…</p>
    </section>
"""

CALL_CHECKS = """
    <span class="call-checks" aria-label="Optional live call checks">
      <label class="toggle"><input type="checkbox" id="chk-three-combo"> 3 filter combo <b id="three-combo-check" class="call-check" role="status" aria-live="polite">—</b></label>
      <label class="toggle"><input type="checkbox" id="chk-model-reading"> Model <b id="model-reading-check" class="call-check" role="status" aria-live="polite">—</b></label>
    </span>
"""

CALL_CHECK_SCRIPT = """
let callCheckAux = null, callCheckAuxAt = 0, callCheckBusy = false;
function callCheckValues(snapshot, now) {
  const s = snapshot?.strike_minute || {}, market = snapshot?.market || {}, o = snapshot?.oracle || {};
  const valid = s.state === 'ready' && ['UP','DOWN'].includes(s.side) &&
    Number.isFinite(s.p_up) && s.p_up >= 0 && s.p_up <= 1 &&
    s.side === (s.p_up >= .5 ? 'UP' : 'DOWN') &&
    Number.isFinite(s.created_at) && s.created_at <= now && now < s.due_at && now < s.close_time &&
    s.ticker === market.ticker && Number.isFinite(s.strike) && s.strike === market.strike && !snapshot?.error;
  const fresh = snapshot?.tf_seconds === 10 && Number.isFinite(o.bar_close_ts) &&
    now-o.bar_close_ts >= -10 && now-o.bar_close_ts <= 20 && !snapshot?.feed_health?.bars_stale;
  if (!valid) return {model:false,combo:null,reading:'Waiting'};
  const sign = s.side === 'UP' ? 1 : -1;
  const dirs = ['15s','1m','3m','15m'].map(t => o.tf?.[t]?.dir);
  const zones = snapshot[sign === 1 ? 'supply_zones' : 'demand_zones'] || [];
  const opposing = zones.some(z => Number.isFinite(z.level) && !z.weakened &&
    sign*(z.level-o.price) > 0 && sign*(z.level-o.price) <= 15);
  const combo = fresh && Number.isFinite(o.price) && dirs.every(d => [-1,0,1].includes(d)) &&
    sign*dirs.reduce((a,b) => a+b,0) >= 2 && dirs[3] === sign && !opposing && !o.into_fresh_zone;
  return {model:true,combo:fresh ? combo : null,reading:s.side+' '+(100*Math.max(s.p_up,1-s.p_up)).toFixed(1)+'%'};
}
function updateCallChecks() {
  const comboEnabled = document.getElementById('chk-three-combo').checked;
  const modelEnabled = document.getElementById('chk-model-reading').checked;
  const now = Date.now()/1000;
  const snapshot = state?.tf_seconds === 10 ? state :
    (callCheckAux && now-callCheckAuxAt < 20 && callCheckAux.market?.ticker === state?.market?.ticker ? callCheckAux : null);
  const values = callCheckValues(snapshot,now);
  const show = (id,enabled,pass,reading) => {
    const el = document.getElementById(id);
    el.textContent = !enabled ? '—' : pass === true ? '✓'+(reading ? ' '+reading : '') : pass === false ? '✗' : '—';
    el.className = 'call-check'+(enabled && pass === true ? ' call-check-pass' : '');
    el.title = !enabled ? 'Enable this live check' : pass === true ? 'Passing'+(reading ? ': '+reading : '') : pass === false ? 'Not passing' : 'Waiting for a fresh 10-second chart and model call';
  };
  show('three-combo-check',comboEnabled,values.combo,'');
  show('model-reading-check',modelEnabled,values.model,values.reading);
  if ((comboEnabled || modelEnabled) && state?.tf_seconds !== 10 && !callCheckBusy && now-callCheckAuxAt > 1.5) {
    callCheckBusy = true;
    fetch('/api/state?tf=10').then(r => { if (!r.ok) throw Error('Unavailable'); return r.json(); })
      .then(data => { callCheckAux = data; callCheckAuxAt = Date.now()/1000; })
      .catch(() => { callCheckAux = null; callCheckAuxAt = Date.now()/1000; })
      .finally(() => { callCheckBusy = false; updateCallChecks(); });
  }
}
for (const id of ['chk-three-combo','chk-model-reading']) {
  const input = document.getElementById(id);
  try { input.checked = localStorage.getItem('btc.'+id) === '1'; } catch {}
  input.addEventListener('change',() => {
    try { localStorage.setItem('btc.'+id,input.checked ? '1' : '0'); } catch {}
    updateCallChecks();
  });
}
"""


STRIKE_SCRIPT = """
function updateStrikePanel() {
  const s = state?.strike_minute || {};
  const currentTime = Date.now() / 1000;
  const sameMarket = !state?.market?.ticker || s.ticker === state.market.ticker;
  const ready = s.state === 'ready' && Number.isFinite(s.p_up) && s.p_up >= 0 && s.p_up <= 1 &&
    Number.isFinite(s.created_at) && s.created_at <= currentTime && currentTime < s.due_at &&
    currentTime < s.close_time && sameMarket;
  const side = document.getElementById('strike-model-side');
  const set = (id, value) => { document.getElementById(id).textContent = value; };
  const pct = value => (100 * value).toFixed(1) + '%';
  side.textContent = ready ? s.side : 'Waiting';
  side.className = ready ? (s.side === 'UP' ? 'up' : 'dn') : '';
  set('strike-model-confidence', ready ? pct(Math.max(s.p_up, 1 - s.p_up)) : '—');
  set('strike-model-up', ready ? pct(s.p_up) : '—');
  set('strike-model-down', ready ? pct(1 - s.p_up) : '—');
  set('strike-model-due', ready ? new Date(s.due_at * 1000).toLocaleTimeString() +
    ' · ' + Math.ceil(s.due_at - currentTime) + 's' : '—');
  set('strike-model-legacy', ready && Number.isFinite(s.legacy_p_yes) ? pct(s.legacy_p_yes) : '—');
  const f = s.feedback || {};
  set('strike-model-score', f.scored ? `${f.wins} / ${f.scored} · ${pct(f.wins / f.scored)}` : '0');
  const last = f.last;
  set('strike-model-last', last ? `Last ${last.side} · ${last.state === 'scored' ?
    (last.success ? 'correct' : 'incorrect') : 'endpoint unobserved'}` : 'First result appears 60 seconds after a call');
  const test = s.historical_test || {};
  set('strike-model-test', Number.isFinite(test.accuracy) ?
    `Historical ${pct(test.accuracy)} · current-side baseline ${pct(test.current_side_accuracy)}` : '');
  set('strike-model-status', ready ? (s.demo ? 'Synthetic preview' :
    'Fixed call · exact +60s deadline · Coinbase BTC-USD') :
    (s.message || 'Waiting for the next fresh one-minute call'));
  updateCallChecks();
}
setInterval(() => { if (state) updateStrikePanel(); }, 1000);
"""


THEME_BRIDGE = """
// Presentation only. The original poll, draw, updatePanels and all handlers above
// remain the terminal's single implementation.
function setWorkspaceTheme(theme) {
  document.documentElement.dataset.theme = theme === 'dark' ? 'dark' : 'light';
  draw();
}
setWorkspaceTheme(localStorage.getItem('btc.theme'));
window.addEventListener('message', event => {
  if (event.source === window.parent && event.origin === location.origin &&
      event.data?.type === 'btc-workspace-theme') setWorkspaceTheme(event.data.theme);
});
function fitWorkspaceFrame() {
  if (window.parent !== window) window.parent.postMessage({type:'btc-terminal-size',
    stacked:innerWidth <= 650, height:document.body.scrollHeight}, location.origin);
}
const legend = document.createElement('div');
legend.className = 'zone-legend';
legend.setAttribute('aria-label', 'Chart legend');
legend.innerHTML = '<span class="legend-supply">S · Supply</span><span class="legend-demand">D · Demand</span>' +
  '<span class="legend-supply-rejection">SR · Supply rejection</span><span class="legend-demand-rejection">DR · Demand rejection</span>' +
  '<span>Dashed = weakened · t = touches</span>';
document.querySelector('.layout').before(legend);
if (typeof ResizeObserver !== 'undefined') {
  const sizeObserver = new ResizeObserver(fitWorkspaceFrame);
  sizeObserver.observe(document.body);
  window.addEventListener('pagehide', () => sizeObserver.disconnect(), {once:true});
}
window.addEventListener('resize', fitWorkspaceFrame);
fitWorkspaceFrame();
"""
