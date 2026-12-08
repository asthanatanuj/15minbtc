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
    script += "\n" + "\n".join(bindings) + "\n" + THEME_BRIDGE
    script = "const workspaceFetch = window.fetch.bind(window);\nwindow.fetch = async (...args) => { const response = await workspaceFetch(...args); if (response.status === 401) window.top.location.replace('/login'); return response; };\n" + script
    return html, css, script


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
