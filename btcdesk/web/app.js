'use strict';

const $ = id => document.getElementById(id);
const icons = {
  grid:'M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z',
  chart:'M3 3v18h18M6 15l4-5 4 3 6-8', clock:'M12 8v5l3 2M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0',
  wallet:'M20 8V5a2 2 0 0 0-2-2H5a3 3 0 0 0 0 6h15v11H5a3 3 0 0 1-3-3V6m18 6h-5v5h5m-3-2.5h.01',
  book:'M12 5v16M3 3c4 0 6 0 9 2 3-2 5-2 9-2v16c-4 0-6 0-9 2-3-2-5-2-9-2z',
  settings:'M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8m-2-6h4l1 3 3 1 2 3-2 3 1 3-2 3-3 1-2 3h-4l-1-3-3-1-2-3 2-3-1-3 2-3 3-1z',
  moon:'M21 13a9 9 0 1 1-10-10 7 7 0 0 0 10 10',sun:'M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5',
  help:'M9.1 9a3 3 0 0 1 5.8 1c0 2-3 2-3 4m0 3h.01M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0',
  trending:'M3 17l6-6 4 4 8-10m-6 0h6v6',target:'M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8m10 4a10 10 0 1 1-20 0 10 10 0 0 1 20 0M12 2v3m0 14v3M2 12h3m14 0h3',
  shield:'M12 2l9 4v6c0 6-9 10-9 10S3 18 3 12V6zM8 12l3 3 5-6',
  layers:'M12 3l10 5-10 5L2 8zm-10 9 10 5 10-5M2 16l10 5 10-5',
  download:'M12 3v12m-5-5 5 5 5-5M4 16v5h16v-5',plus:'M12 5v14M5 12h14',
  search:'M21 21l-5-5M18 10a8 8 0 1 1-16 0 8 8 0 0 1 16 0'
};
function icon(name) { return `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="${icons[name] || icons.chart}"/></svg>`; }
function fillIcons(root=document) { root.querySelectorAll('[data-icon]').forEach(e => { e.innerHTML=icon(e.dataset.icon); }); }
fillIcons();
const escapeHTML = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const money = (v, digits=2) => Number.isFinite(v) ? new Intl.NumberFormat('en-US',{style:'currency',currency:'USD',minimumFractionDigits:digits,maximumFractionDigits:digits}).format(v) : '—';
const number = v => Number.isFinite(v) ? new Intl.NumberFormat('en-US',{maximumFractionDigits:0}).format(v) : '—';
const percent = (v, digits=1) => Number.isFinite(v) ? `${(100*v).toFixed(digits)}%` : '—';
const cents = v => Number.isFinite(v) ? `${(100*v).toFixed(Number.isInteger(Math.round(v*10000)/100) ? 0 : 1)}¢` : '—';
const signedMoney = (v, digits=2) => Number.isFinite(v) ? `${v>0?'+':''}${money(v, digits)}` : '—';
const signedCents = v => Number.isFinite(v) ? `${v>0?'+':''}${v.toFixed(1)}¢` : '—';
const clock = t => Number.isFinite(t) && t>0 ? new Date(t*1000).toLocaleTimeString([],{hour:'2-digit',minute:'2-digit',second:'2-digit'}) : '—';
const age = seconds => !Number.isFinite(seconds) ? 'Waiting' : seconds<0 ? 'Clock mismatch' : seconds<60 ? `${Math.floor(seconds)}s ago` : seconds<3600 ? `${Math.floor(seconds/60)}m ago` : `${Math.floor(seconds/3600)}h ago`;
const names = {overview:'Overview',models:'Live & models',pnl:'Bots & P&L',chart:'Live terminal',hourly:'One-hour outlook',paper:'Paper portfolio',research:'Research library',help:'System & help'};
const regimeName = value => !value?'Waiting':String(value).toUpperCase().includes('QUIET')?'Quiet':String(value).toUpperCase().includes('TREND')?'Trending':String(value).toUpperCase().includes('RANGE')?'Range-bound':String(value).replaceAll('_',' ');
let storage = {get(k,f) { try {return localStorage.getItem(k) ?? f;} catch {return f;} },set(k,v) {try {localStorage.setItem(k,String(v));} catch {}}};
const state = {page:'overview',tf:Number(storage.get('btc.tf','10')),token:null,overview:null,models:null,pnl:null,pnlScope:storage.get('btc.pnlScope','active'),pnlBotFilter:'all',pnlFocus:null,paper:null,library:[],system:null,
  offline:false,stopped:false,lastSuccess:0,serverOffset:0,documentRequest:0,busy:false,action:null};
if (!['active','all'].includes(state.pnlScope)) state.pnlScope='active';
if (![5,10,15].includes(state.tf)) state.tf=10;
function text(id,value) { const node=$(id); if(node) node.textContent=value; }
function setHTML(id,html) { const node=$(id); if(node && node.innerHTML!==html) node.innerHTML=html; }
function now() { return Date.now()/1000 + state.serverOffset; }
function isFreshQuote(q) { return !!(q && !state.offline && !q.stale && q.ticker && Number.isFinite(q.updated_at) && now()-q.updated_at>=-2 && now()-q.updated_at<=2.5 && now()<q.close_time); }
function toast(message) { text('toast',message); $('toast').hidden=false; clearTimeout(toast.timer); toast.timer=setTimeout(()=>{$('toast').hidden=true;},5000); }
async function api(path, options={}) {
  const controller=new AbortController(); const timeout=setTimeout(()=>controller.abort(),15000);
  try {
    const res=await fetch(path,{...options,signal:controller.signal,cache:'no-store',headers:{'Content-Type':'application/json',...(options.method?{'X-Desk-Token':state.token}:{}),...options.headers}});
    const value=await res.json();
    if(res.status===401) { window.location.replace('/login'); throw new Error('Please sign in again.'); }
    if(!res.ok) throw new Error(value.error || `Request failed (${res.status})`);
    return value;
  } finally {clearTimeout(timeout);}
}
function switchPage() {
  const page=location.hash.slice(1).split('?')[0]||'overview';
  state.page=names[page]?page:'overview';
  window.scrollTo({top:0,behavior:'instant'});
  document.querySelectorAll('.page').forEach(e=>e.hidden=e.id!==`page-${state.page}`);
  document.querySelectorAll('nav [data-page]').forEach(e=>{const active=e.dataset.page===state.page;e.classList.toggle('active',active);if(active)e.setAttribute('aria-current','page');else e.removeAttribute('aria-current');});
  text('breadcrumb',names[state.page]); document.title=`${names[state.page]} · BTC Workspace`;
  if(state.page==='research') loadLibrary();
  if(state.page==='paper') loadPaper();
  if(state.page==='models') loadModels();
  if(state.page==='pnl') loadPnl();
  if(state.page==='help') loadSystem();
  if(state.overview) renderOverview(state.overview);
  requestAnimationFrame(drawCharts);
}
window.addEventListener('hashchange',switchPage);
function applyTheme(theme) {
  document.body.classList.toggle('dark',theme==='dark');storage.set('btc.theme',theme);
  $('theme-toggle').innerHTML=icon(theme==='dark'?'sun':'moon');
  $('theme-toggle').setAttribute('aria-label',`Switch to ${theme==='dark'?'light':'dark'} theme`);
  syncTerminalTheme();
  drawCharts();
}
function syncTerminalTheme() {
  for(const id of ['live-terminal','model-terminal']) $(id)?.contentWindow?.postMessage({type:'btc-workspace-theme',
    theme:document.body.classList.contains('dark')?'dark':'light'},location.origin);
}
for(const id of ['live-terminal','model-terminal']) $(id)?.addEventListener('load',syncTerminalTheme);
window.addEventListener('message',event=>{
  const frame=['live-terminal','model-terminal'].map($).find(item=>item&&event.source===item.contentWindow);
  if(!frame||event.origin!==location.origin||event.data?.type!=='btc-terminal-size')return;
  if(event.data.stacked&&Number.isFinite(event.data.height))frame.style.height=`${Math.max(600,Math.min(12000,event.data.height))}px`;
  else frame.style.height='';
});
$('theme-toggle').addEventListener('click',()=>applyTheme(document.body.classList.contains('dark')?'light':'dark'));
$('logout').addEventListener('click',async()=>{try {await api('/api/logout',{method:'POST',body:'{}'}); window.location.replace('/login');} catch(error) {window.alert(error.message);}});
applyTheme(storage.get('btc.theme','light'));
text('today',new Date().toLocaleDateString('en-US',{weekday:'long',month:'long',day:'numeric'}).toUpperCase()+'  /  YOUR MARKET AT A GLANCE');
document.querySelectorAll('[data-tf]').forEach(button=>button.addEventListener('click',()=>{
  state.tf=Number(button.dataset.tf);storage.set('btc.tf',state.tf);updateTimeframes();pollOverview();
}));
function updateTimeframes() {document.querySelectorAll('[data-tf]').forEach(b=>{const active=Number(b.dataset.tf)===state.tf;b.classList.toggle('selected',active);b.setAttribute('aria-pressed',String(active));});}
updateTimeframes();

let overviewPending=false;
async function pollOverview() {
  if(overviewPending || !state.token || state.stopped || document.hidden) return;
  overviewPending=true;
  try {
    const requestedTF=state.tf;
    const data=await api(`/api/overview?tf=${requestedTF}`);
    if(requestedTF!==state.tf||state.stopped) return;
    state.overview=data;state.serverOffset=data.server_ts-Date.now()/1000;state.lastSuccess=Date.now();state.offline=false;
    $('offline-banner').hidden=true;$('demo-banner').hidden=!data.demo;
    renderOverview(data);
  } catch(error) {setOffline();} finally {overviewPending=false;}
}
function setOffline() {
  state.offline=true; $('offline-banner').hidden=false;
  setHTML('connection','<span class="status-dot"></span>Reconnecting');$('connection').className='pill error';
  if(state.overview) renderOverview(state.overview);
  if(state.paper) renderPaper(state.paper);
}
function quoteFromOverview(data) {return data.quote || {};}
function renderOverview(data) {
  const chart=data.chart||{}, bars=chart.bars||[], analytics=chart.analytics||{}, oracle=chart.oracle||{}, q=quoteFromOverview(data);
  const last=bars.at(-1), price=last?.close || analytics.spot;
  const priceAge=last ? now()-(last.close_ts||last.ts) : Infinity;
  const live=!state.offline && bars.length>0 && priceAge>=-20 && priceAge<30 && !chart.error;
  const f=data.forecast||{}; const current=f.state==='current' && !state.offline && now()-f.forecast_created_at<=90 && now()<f.close_time;
  const forecastP=current?f.p_yes:null;
  setHTML('connection',`<span class="status-dot"></span>${state.stopped?'Workspace stopped':state.offline?'Reconnecting':data.demo?'Demo workspace':live?'Market live':'Waiting for data'}`);
  $('connection').className=`pill ${state.stopped?'neutral':state.offline?'error':live?'healthy':'neutral'}`;
  text('btc-price',money(price));
  const first=bars[0]?.open, change=price&&first?(price-first)/first:null;
  setHTML('btc-change',change===null?'Waiting for live prices':`<span class="pill ${change>=0?'healthy':'error'}">${change>=0?'↗ +':'↘ '}${percent(change,2)}</span> over visible history${live?'':' · delayed'}`);
  setHTML('minute-value',`${percent(forecastP,1)}<small>YES</small>`);
  text('minute-foot',current?`${f.regime?f.regime[0].toUpperCase()+f.regime.slice(1)+' context · ':''}${age(now()-f.forecast_created_at)}`:f.state==='delayed'?'Last forecast delayed · fresh inputs needed':'Waiting for minute forecast');
  $('minute-meter').style.width=`${Number.isFinite(forecastP)?forecastP*100:0}%`;
  const hourly=data.hourly||{}, hourlyCurrent=hourly.state==='ready'&&!state.offline&&now()-hourly.created_at<=150;
  const hp=hourlyCurrent?hourly.p_btc_up_to_close:null;
  text('hourly-value',Number.isFinite(hp)?`${hp>=.5?'↗':'↘'} ${percent(Math.max(hp,1-hp),0)}`:'—');
  text('hourly-foot',Number.isFinite(hp)?`${hp>=.5?'Upward':'Downward'} estimate · ${regimeName(hourly.regime)}`:hourly.state==='loading'?'Preparing model inputs':'Waiting for hourly inputs');
  const account=data.account||{};
  text('account-equity',money(account.equity));
  setHTML('account-foot',`${Number.isFinite(account.net_pnl)?`<span class="${account.net_pnl>=0?'green':'red'}">${signedMoney(account.net_pnl)}</span> net P&L · `:''}Simulated funds`);
  text('chart-source',data.demo?'Synthetic preview · demonstration candles':`${chart.market?.candles_source==='coinbase_rest_fallback'?'Coinbase public trades':'Coinbase spot'} · ${live?'live market structure':'waiting for fresh trades'}`);
  text('chart-range',bars.length?`${Math.round(bars.length*state.tf/60)} minute view · ${state.tf}s candles`:'Live candles');
  text('chart-freshness',last?`${live?'Live':'Delayed'} · ${age(Math.max(0,priceAge))}`:'Connecting to price feed');
  text('contract-strike',money(q.strike || chart.market?.strike || (current?f.target:null)));
  const strikeSpan=document.createElement('span');strikeSpan.textContent='?';$('contract-strike').append(strikeSpan);
  text('yes-probability',percent(forecastP,0));text('no-probability',Number.isFinite(forecastP)?percent(1-forecastP,0):'—');
  $('yes-probability-bar').style.width=`${Number.isFinite(forecastP)?forecastP*100:0}%`;
  text('forecast-age',current?age(now()-f.forecast_created_at):'Waiting');
  const freshQuote=isFreshQuote(q);
  text('yes-ask',freshQuote?cents(q.yes_ask):'—');text('no-ask',freshQuote?cents(q.no_ask):'—');
  text('quote-age',q.updated_at?`${Math.max(0,now()-q.updated_at).toFixed(1)}s${freshQuote?'':' · delayed'}`:'—');
  const flow=oracle.flow||{}, buy=flow.buy_30s, sell=flow.sell_30s, total=(buy||0)+(sell||0), fraction=total>0?buy/total:.5;
  text('flow-buy',money(buy,0));text('flow-sell',money(sell,0));$('flow-meter').style.width=`${fraction*100}%`;
  text('flow-summary',total>0?`${percent(fraction,0)} buy / ${percent(1-fraction,0)} sell${live?'':' · delayed'}`:'Waiting for observed trades');
  const lean=live?(oracle.lean||'Waiting'):'Waiting for fresh trades';text('flow-lean',lean.replaceAll('_',' '));
  $('flow-lean').className=`pill ${lean==='BULLISH'?'healthy':lean==='BEARISH'?'error':'neutral'}`;
  setHTML('alignment',['15s','1m','3m','15m'].map(tf=>{const d=oracle.tf?.[tf];return `<div><small>${tf}</small><strong class="${live?(d?.dir>0?'green':'red'):''}">${d&&live?(d.dir>0?'↗ Up':'↘ Down'):'—'}</strong></div>`;}).join(''));
  const healthy=(data.feeds||[]).filter(f=>f.health==='healthy').length;
  const feeds=(data.feeds||[]).filter(f=>!f.source.startsWith('diagnostic_'));
  setHTML('pulse',[
    ['target',current?'Minute model updated':f.state==='delayed'?'Minute forecast delayed':'Minute model standing by',current?`${f.probability_source||'Settlement model'}${f.model_stale_research_only?' · older frozen model':''}`:'Waiting for current inputs',current?age(now()-f.forecast_created_at):'Auto retry'],
    ['layers',hourlyCurrent?'Hourly perspective ready':hourly.state==='needs_model'?'Hourly model needed':'Hourly advisor preparing',hourlyCurrent?`${number(hourly.strikes?.length)} strikes · ${regimeName(hourly.regime)} context`:'Open the one-hour outlook for status',hourlyCurrent?age(now()-hourly.created_at):'Auto retry'],
    ['shield',`${healthy} recorded feeds healthy`,feeds.length?`${feeds.length} sources checked · Freshness verified`:'Public price and quote services are connecting','Live status']
  ].map(([i,title,detail,right])=>`<div class="pulse-item"><span class="pulse-icon">${icon(i)}</span><div><strong>${escapeHTML(title)}</strong><p>${escapeHTML(detail)}</p></div><span class="caption">${escapeHTML(right)}</span></div>`).join(''));
  text('updated-at',`Updated ${clock(data.server_ts)} · ${Intl.DateTimeFormat().resolvedOptions().timeZone}`);
  renderDirection(data.direction);renderHourly(hourly);
  if(state.page==='help')renderFeeds(data.feeds||[]);
  if(state.page==='paper')renderTradeEstimate();
  updateCountdown();drawCharts();
}

let modelsPending=false;
async function loadModels() {
  if(modelsPending||!state.token||state.stopped||document.hidden)return;
  modelsPending=true;
  try {
    const data=await api('/api/models');
    state.models=data;
    renderModels(data);
  } catch(error) {
    if(state.page==='models')setHTML('model-list',`<div class="empty-small">${escapeHTML(error.message)}</div>`);
  } finally {modelsPending=false;}
}
function modelFilter(id,label,value) {
  const node=$(id);if(!node)return;
  node.textContent=`${label} ${value?'✓':'✕'}`;
  node.className=`model-filter ${value?'pass':'fail'}`;
}
function renderModels(data) {
  const items=data.models||[];
  text('models-contract',data.ticker||'Waiting for the next BTC15 market');
  text('models-strike',Number.isFinite(data.strike)?money(data.strike,2):'—');
  text('models-call-time',clock(data.source_call_at));
  text('models-freshness',data.source_call_at?`Call ${age(Math.max(0,now()-data.source_call_at))}`:'Waiting for a call');
  text('model-count',String(items.length));
  modelFilter('models-three-filter','3-filter combo',data.filters?.three_filter);
  modelFilter('models-context','Context',data.filters?.context);
  modelFilter('models-bucko','Full Bucko',data.filters?.full_bucko);
  const groups=new Map();
  for(const item of items){const key=item.group||'Other';if(!groups.has(key))groups.set(key,[]);groups.get(key).push(item);}
  const cards=[...groups].map(([group,models])=>`<section class="model-group"><h3>${escapeHTML(group)}</h3>${models.map(item=>{
    const ready=item.state==='ready';
    const sideClass=ready&&item.side==='DOWN'?' down':ready&&item.side==='UP'?' up':'';
    const barPct=Math.max(0,Math.min(100,((Number.isFinite(item.confidence)?item.confidence:item.p_yes)??0)*100));
    const stamp=Number.isFinite(item.as_of)?clock(item.as_of):'—';
    const id=item.model_id?String(item.model_id).slice(0,12):'—';
    return `<article class="model-card ${ready?'ready':'waiting'}${sideClass}"><div class="model-card-top"><div><h4>${escapeHTML(item.label)}</h4><span>${escapeHTML(item.target)}</span></div><strong class="${item.side==='UP'?'green':item.side==='DOWN'?'red':''}">${ready?escapeHTML(item.side):'WAIT'}</strong></div>
      ${ready?`<div class="model-reading"><b>${percent(item.confidence)}</b><span>confidence</span></div><div class="model-probability-bar"><span style="width:${barPct}%"></span></div>${Number.isFinite(item.p_yes)?`<div class="model-split"><span>UP / YES <b>${percent(item.p_yes)}</b></span><span>DOWN / NO <b>${percent(item.p_no)}</b></span></div>`:''}`:`<p class="model-wait">${escapeHTML(item.detail||'Waiting for inputs')}</p>`}
      ${ready&&item.detail?`<p class="model-detail">${escapeHTML(item.detail)}</p>`:''}<div class="model-meta"><span>${escapeHTML(id)}</span><span>${escapeHTML(stamp)}</span></div></article>`;
  }).join('')}</section>`).join('');
  setHTML('model-list',cards||'<div class="empty-small">No models are available.</div>');
}
const PNL_COLORS = ['#157f5b','#2563eb','#d97706','#9333ea','#0891b2','#db2777','#65a30d','#dc2626','#6366f1','#0d9488','#b45309','#64748b'];
let pnlPending=false;
async function loadPnl() {
  if(pnlPending||!state.token||state.stopped||document.hidden)return;
  pnlPending=true;
  try {
    const data=await api('/api/pnl');
    state.pnl=data;
    renderPnl(data);
  } catch(error) {
    if(state.page==='pnl')toast(error.message);
  } finally {pnlPending=false;}
}
function scopedBots(data) {
  const all=data?.bots||[];
  const active=all.filter(b=>b.active);
  if(state.pnlScope==='active'&&active.length)return active;
  return all;
}
function botPillClass(bot) {
  if(bot.active)return 'healthy';
  const s=String(bot.status||'').toLowerCase();
  if(s.includes('waiting')||s.includes('finish'))return 'delayed';
  return 'neutral';
}
function renderPnl(data) {
  if(!data)return;
  const allBots=data.bots||[];
  const activeBots=allBots.filter(b=>b.active);
  const effectiveScope=state.pnlScope==='active'&&activeBots.length?'active':'all';
  document.querySelectorAll('.pnl-scopes button').forEach(btn=>{
    const on=btn.dataset.scope===effectiveScope;
    btn.classList.toggle('selected',on);btn.setAttribute('aria-pressed',on);
  });
  const bots=effectiveScope==='active'?activeBots:allBots;
  const sum=(effectiveScope==='active'?data.summary?.active:data.summary?.all)||{};
  text('pnl-freshness',activeBots.length?`${activeBots.length} running · ${clock(data.server_ts)}`:`Updated ${clock(data.server_ts)}`);
  $('pnl-freshness').className=`pill ${activeBots.length?'healthy':'neutral'}`;
  const rEl=$('pnl-realized');
  text('pnl-realized',signedMoney(sum.realized_pnl));
  rEl.classList.toggle('green',(sum.realized_pnl||0)>0);
  rEl.classList.toggle('red',(sum.realized_pnl||0)<0);
  const unrlText=Number.isFinite(sum.unrealized_pnl)&&Math.abs(sum.unrealized_pnl)>=0.005?` · unrl ${signedMoney(sum.unrealized_pnl)}`:'';
  text('pnl-realized-foot',`${sum.bot_count||0} ${effectiveScope==='active'?'running bots':'accounts'}${unrlText}`);
  text('pnl-equity',money(sum.estimated_equity));
  text('pnl-equity-foot',`Floor ${money(sum.equity_floor)} · open ${money(sum.open_cost)} / ${money(sum.initial_cash,0)}`);
  text('pnl-winrate',percent(sum.win_rate));
  text('pnl-winrate-foot',`${number(sum.wins||0)}W / ${number(sum.losses||0)}L (${number(sum.settled||0)} settled · ${number(sum.open||0)} open)`);
  text('pnl-fees',money(sum.fees));
  text('pnl-fees-foot',`${money(sum.total_entry_cost,0)} wagered across ${number(sum.entries||0)} entries`);
  text('pnl-bot-count',`${bots.length} ${bots.length===1?'account':'accounts'}`);
  if(state.pnlFocus&&!bots.some(b=>b.id===state.pnlFocus))state.pnlFocus=null;
  setHTML('pnl-legend',bots.map((b,i)=>{
    const color=PNL_COLORS[i%PNL_COLORS.length],selected=state.pnlFocus===b.id,muted=state.pnlFocus&&!selected;
    return `<button type="button" class="pnl-legend-item${selected?' selected':''}${muted?' muted':''}" data-bot="${escapeHTML(b.id)}"><span class="pnl-swatch" style="background:${color}"></span><span>${escapeHTML(b.label)}</span><strong class="${b.realized_pnl>0?'green':b.realized_pnl<0?'red':''}">${signedMoney(b.realized_pnl)}</strong></button>`;
  }).join(''));
  $('pnl-legend').querySelectorAll('[data-bot]').forEach(btn=>btn.addEventListener('click',()=>{
    const id=btn.dataset.bot;state.pnlFocus=state.pnlFocus===id?null:id;renderPnl(state.pnl);
  }));
  setHTML('pnl-bot-rows',bots.length?bots.map(b=>{
    const stamp=b.checked_at?age(Math.max(0,now()-b.checked_at)):'Recorded';
    const rate=b.settled?`${b.wins} / ${b.losses} (${percent(b.win_rate)})`:'—';
    const openNote=b.open?`${number(b.open)} · ${money(b.open_cost)}`:money(0);
    return `<tr><td><strong>${escapeHTML(b.label)}</strong><span class="subtle">${escapeHTML(b.rule||b.group)}</span></td><td><span class="pill ${botPillClass(b)}">${escapeHTML(b.status)}</span><span class="subtle">${escapeHTML(stamp)}</span></td><td class="align-right ${b.realized_pnl>0?'green':b.realized_pnl<0?'red':''}">${signedMoney(b.realized_pnl)}</td><td class="align-right ${b.unrealized_pnl>0?'green':b.unrealized_pnl<0?'red':''}">${signedMoney(b.unrealized_pnl)}</td><td class="align-right">${money(b.equity_floor)}</td><td class="align-right">${openNote}</td><td class="align-right">${money(b.estimated_equity)}</td><td class="align-right">${escapeHTML(rate)}</td><td class="align-right">${money(b.fees)}<span class="subtle">DD ${money(b.max_drawdown)}</span></td><td class="align-right ${b.roi_on_wagered>0?'green':b.roi_on_wagered<0?'red':''}">${percent(b.roi_on_wagered)}</td></tr>`;
  }).join(''):'<tr><td colspan="10" class="empty-cell">No bot accounts recorded yet.</td></tr>');
  const models=data.models||[];
  text('pnl-model-count',`${models.length} ${models.length===1?'tracker':'trackers'}`);
  setHTML('pnl-model-rows',models.length?models.map(m=>`<tr><td><strong>${escapeHTML(m.label)}</strong><span class="subtle">${escapeHTML(m.source)}</span></td><td>${escapeHTML(m.horizon)}</td><td><span class="pill ${['Live','Recording'].includes(m.status)?'healthy':'neutral'}">${escapeHTML(m.status)}</span></td><td class="align-right">${number(m.scored)}</td><td class="align-right">${number(m.correct)}</td><td class="align-right"><strong>${percent(m.accuracy)}</strong></td><td class="align-right">${percent(m.baseline_rate)}</td><td class="align-right">${number(m.pending||0)} / ${number(m.unobserved||0)}</td><td class="align-right">${number(m.markets||0)}</td></tr>`).join(''):'<tr><td colspan="9" class="empty-cell">No model signal trackers recorded yet.</td></tr>');
  const select=$('pnl-bot-filter');
  if(select){
    const prev=state.pnlBotFilter;
    const opts=['<option value="all">All bots</option>',...allBots.map(b=>`<option value="${escapeHTML(b.id)}">${escapeHTML(b.label)}</option>`)].join('');
    if(select.innerHTML!==opts){select.innerHTML=opts;select.value=allBots.some(b=>b.id===prev)?prev:'all';state.pnlBotFilter=select.value;}
  }
  renderPnlTrades(data);
  if($('pnl-chart')?.getBoundingClientRect().width)drawPnlChart($('pnl-chart'));
}
function renderPnlTrades(data) {
  const trades=(data?.recent_trades||[]).filter(t=>state.pnlBotFilter==='all'||t.bot_id===state.pnlBotFilter);
  setHTML('pnl-trade-rows',trades.length?trades.slice(0,40).map(t=>`<tr><td>${clock(t.at)}<span class="subtle">${t.at?escapeHTML(new Date(t.at*1000).toLocaleDateString()):'—'}</span></td><td>${escapeHTML(t.bot_label)}</td><td>${escapeHTML(t.ticker||'—')}</td><td><span class="pill ${['UP','YES'].includes(String(t.side).toUpperCase())?'healthy':'error'}">${escapeHTML(t.side||'—')}</span></td><td>${number(t.qty)}</td><td>${Number.isFinite(t.price)?cents(t.price):'—'}</td><td>${escapeHTML(t.state||'—')}${t.result?`<span class="subtle">${escapeHTML(t.result)}</span>`:''}</td><td class="align-right">${money(t.fee)}</td><td class="align-right ${t.pnl>0?'green':t.pnl<0?'red':''}">${signedMoney(t.pnl)}</td></tr>`).join(''):'<tr><td colspan="9" class="empty-cell">No matching bot fills yet.</td></tr>');
}
document.querySelectorAll('.pnl-scopes button').forEach(btn=>btn.addEventListener('click',()=>{
  state.pnlScope=btn.dataset.scope;storage.set('btc.pnlScope',state.pnlScope);
  state.pnlFocus=null;renderPnl(state.pnl);
}));
$('pnl-bot-filter')?.addEventListener('change',e=>{state.pnlBotFilter=e.target.value;renderPnlTrades(state.pnl);});
function updateCountdown() {
  const q=state.overview?.quote||{}; const remaining=q.close_time-now();
  text('contract-time',Number.isFinite(remaining)&&remaining>0?`${Math.floor(remaining/60).toString().padStart(2,'0')}:${Math.floor(remaining%60).toString().padStart(2,'0')}`:q.close_time?'Closed':'—');
}
function renderDirection(d) {
  if(!d||d.state!=='ready'||state.offline){setHTML('direction-outlook',`<div class="empty-small">${escapeHTML(d?.message||'Waiting for fresh contract-direction inputs.')}</div>`);return;}
  const side=$('direction-side').value;
  setHTML('direction-outlook',[120,180].map(h=>{const x=d.outcomes?.find(o=>o.side===side&&o.horizon===h);return `<div class="direction-card"><h3>${side.toUpperCase()} BID · NEXT ${h/60} MINUTES</h3><strong class="${x?.direction==='UP'?'green':x?.direction==='DOWN'?'red':''}">${escapeHTML(x&&!x.unavailable?x.direction:'Waiting')}</strong><p>${x&&!x.unavailable?`${percent(x.probability)} model estimate`:'Not enough time before close'}</p>${x&&!x.unavailable?`<span class="caption">Bid ${cents(x.current_bid)} → est. ${cents(x.predicted_bid)}</span><span class="caption">Expected change ${signedCents(x.change_cents)}</span><span class="caption">Estimated net / contract: ${signedMoney(x.estimated_net)}</span>`:''}</div>`;}).join(''));
}
$('direction-side').addEventListener('change',()=>renderDirection(state.overview?.direction));
function renderHourly(h) {
  const ready=(h.state==='ready'||h.state==='delayed')&&!state.offline;
  const fresh=h.state==='ready'&&now()-h.created_at<=150&&!state.offline;
  text('hourly-status',fresh?'Hourly estimates are ready. Updated from the frozen BTC1H model.':h.message||'Preparing the hourly model. Other workspace tools are ready to use.');
  $('hourly-status').className=`notice ${fresh?'positive':''}`;
  text('hourly-up',ready?percent(h.p_btc_up_to_close):'—');text('hourly-regime',ready?regimeName(h.regime):'—');
  const remaining=ready?Math.max(0,h.minutes_remaining-(now()-h.created_at)/60):null;
  text('hourly-remaining',Number.isFinite(remaining)?`${Math.ceil(remaining)} min`:'—');text('hourly-event',ready?h.event:'Waiting for a supported hourly market');
  text('hourly-timestamp',ready?`${age(now()-h.created_at)}${fresh?'':' · delayed'}`:'Updates about every minute');
  const strikes=ready?h.strikes||[]:[];const closest=strikes.length?strikes.reduce((a,b)=>Math.abs(a.strike-h.btc_spot)<Math.abs(b.strike-h.btc_spot)?a:b):null;
  setHTML('hourly-rows',strikes.length?strikes.map(s=>`<tr${s===closest?' class="closest"':''}><td>${money(s.strike,0)}${s===closest?'<span class="subtle">Nearest current spot</span>':''}</td><td>${cents(s.yes_bid)} / ${cents(s.yes_ask)}</td><td>${percent(s.p_fair_yes)}</td><td>${percent(s.p_res_yes)}</td><td><span class="pill ${s.suggested_side==='yes'?'healthy':'error'}">${escapeHTML(s.suggested_side?.toUpperCase())}</span></td><td>${fresh&&s.maker_available!==false&&s.maker_limit!==null?cents(s.maker_limit):'—'}</td><td class="align-right">${fresh?signedCents(s.res_maker_edge_c):'—'}</td></tr>`).join(''):'<tr><td colspan="7" class="empty-cell">The strike ladder appears when the model and fresh hourly inputs are available.</td></tr>');
}

const feedNames={coinbase_micro:'Coinbase order flow',brti:'BRTI settlement index',bitstamp_quote:'Bitstamp spot',bitfinex_quote:'Bitfinex spot',kraken_quote:'Kraken spot',news_fed:'Federal Reserve news',news_coindesk:'CoinDesk news',calendar_bea:'Economic calendar',equities:'Equity context',diagnostic_spike_watch:'Spike diagnostics'};
function renderFeeds(feeds) {
  setHTML('feed-grid',feeds.length?feeds.map(f=>`<div class="feed-item"><div><strong>${escapeHTML(feedNames[f.source]||f.source)}</strong><span class="pill ${escapeHTML(f.health)}">${escapeHTML({healthy:'Healthy',delayed:'Delayed',waiting:'Optional',error:'Unavailable'}[f.health]||f.health)}</span></div><p>${escapeHTML(f.detail||f.state)}<br>Checked ${age(f.age_seconds)}</p></div>`).join(''):'<div class="empty-small">No collector status has been recorded yet. The app is connecting to public Coinbase and Kalshi feeds.</div>');
}
async function loadSystem() {
  try {state.system=await api('/api/system'); const s=state.system;setHTML('system-details',[
    ['App',`${s.app} ${s.version}${s.demo?' · Synthetic demo':''}`],['Recordings & models',s.source],['Separate app data',s.state],
    ['Models found',Object.entries(s.models).map(([k,v])=>`${k}: ${v?'installed':'not found'}`).join(' · ')],['Minute service',s.forecast_message],
    ['Display timezone',Intl.DateTimeFormat().resolvedOptions().timeZone],['Server uptime',`${Math.floor(s.uptime_seconds/60)} minutes`]
  ].map(([k,v])=>`<dt>${escapeHTML(k)}</dt><dd>${escapeHTML(v)}</dd>`).join(''));}catch(e){toast(e.message);}
  renderFeeds(state.overview?.feeds||[]);
}

let paperPending=false;
async function loadPaper() {
  if(paperPending||!state.token||state.stopped)return;paperPending=true;
  try {const data=await api('/api/paper');state.paper=data;renderPaper(data);}catch(e){if(state.page==='paper')toast(e.message);}finally{paperPending=false;}
}
function renderPaper(data) {
  const a=data.account||{},q=data.quote||{},positions=data.open_positions||[];
  text('paper-equity',money(a.equity));text('paper-cash',money(a.cash));text('paper-realized',signedMoney(a.realized_pnl));text('paper-count',number(positions.length));
  $('paper-realized').classList.toggle('green',a.realized_pnl>0);$('paper-realized').classList.toggle('red',a.realized_pnl<0);
  text('paper-results',a.closed_count?`${a.wins} ${a.wins===1?'win':'wins'} · ${a.losses} ${a.losses===1?'loss':'losses'}`:'No closed positions yet');
  setHTML('position-rows',positions.length?positions.map((p,i)=>`<tr><td><strong>${escapeHTML(p.side.toUpperCase())}</strong><span class="subtle">${escapeHTML(p.ticker)}</span></td><td>${number(p.qty)}</td><td>${cents(p.avg_price)}</td><td>${money(p.mark_value)}<span class="subtle">${escapeHTML(p.mark_basis||'Estimated mark')}</span></td><td class="${p.unrealized_pnl>=0?'green':'red'}">${signedMoney(p.unrealized_pnl)}</td><td><button class="small-button sell-position" data-index="${i}"${p.can_sell&&isFreshQuote(q)?'':' disabled'}>Sell</button></td></tr>`).join(''):'<tr><td colspan="6" class="empty-cell">Your portfolio starts here.<br>Practice a trade when a fresh quote is available.</td></tr>');
  $('position-rows').querySelectorAll('.sell-position').forEach(b=>b.addEventListener('click',()=>reviewSell(positions[Number(b.dataset.index)])));
  setHTML('order-rows',(data.recent_orders||[]).length?data.recent_orders.map(o=>`<tr><td>${clock(Date.parse(o.created_at)/1000)}<span class="subtle">${escapeHTML(new Date(o.created_at).toLocaleDateString())}</span></td><td>${escapeHTML(o.action)}</td><td>${escapeHTML(o.ticker)}</td><td><span class="pill ${o.side==='yes'?'healthy':'error'}">${escapeHTML(o.side.toUpperCase())}</span></td><td>${number(o.qty)}</td><td>${cents(o.price)}</td><td>${money(o.fee)}</td><td class="align-right ${o.realized_pnl>0?'green':o.realized_pnl<0?'red':''}">${signedMoney(o.realized_pnl)}</td></tr>`).join(''):'<tr><td colspan="8" class="empty-cell">No paper orders yet. Completed actions will appear here.</td></tr>');
  renderTradeEstimate();
}
function paperQuote() { return state.paper?.quote||state.overview?.quote||{}; }
function tradeDetails(action='buy',side=null,qty=null) {
  const q=paperQuote();side=side||document.querySelector('input[name="side"]:checked').value;qty=qty??Number($('trade-qty').value);
  const price=q[`${side}_${action==='buy'?'ask':'bid'}`]; const fee=Number.isFinite(price)&&Number.isInteger(qty)?Math.ceil((.07*qty*price*(1-price)-1e-10)*100)/100:null;
  return {q,side,qty,price,fee,total:Number.isFinite(price)&&Number.isFinite(fee)?qty*price+(action==='buy'?fee:-fee):null};
}
function renderTradeEstimate() {
  const d=tradeDetails(),fresh=isFreshQuote(d.q);
  text('trade-contract',d.q.ticker?`${d.q.ticker} · target ${money(d.q.strike)}`:'Waiting for an active contract…');
  text('trade-yes',fresh?cents(d.q.yes_ask):'—');text('trade-no',fresh?cents(d.q.no_ask):'—');
  text('trade-fee',fresh?money(d.fee):'—');text('trade-total',fresh?money(d.total):'—');
  const qtyValid=Number.isInteger(d.qty)&&d.qty>0&&d.qty<=100000;
  const depth=d.q[`${d.side}_ask_size`];const cash=state.paper?.account?.cash;
  $('review-trade').disabled=!fresh||!qtyValid||!Number.isFinite(d.price)||d.price<=0||d.price>=1||!Number.isFinite(depth)||d.qty>Math.floor(depth)||!Number.isFinite(cash)||d.total>cash;
  text('trade-status',!fresh?'Waiting for a fresh executable quote.':!qtyValid?'Enter a whole number of contracts.':!Number.isFinite(depth)||d.qty>Math.floor(depth)?'Not enough displayed ask depth for this quantity.':d.total>cash?'Add simulated funds or lower the quantity.':`Quote ${age(now()-d.q.updated_at)} · Includes estimated Kalshi fees.`);
}
$('trade-form').addEventListener('input',renderTradeEstimate);
$('trade-form').addEventListener('submit',e=>{e.preventDefault();const d=tradeDetails();if($('review-trade').disabled)return;showTradeDialog('buy',d);});
function reviewSell(p) { const d=tradeDetails('sell',p.side,p.qty);if(!isFreshQuote(d.q)||d.q.ticker!==p.ticker){toast('Waiting for a fresh quote for this position.');return;}showTradeDialog('sell',d); }
function showTradeDialog(action,d) {
  state.action={path:`/api/paper/${action}`,body:{ticker:d.q.ticker,side:d.side,qty:d.qty,expected_price:d.price}};
  text('dialog-title',action==='buy'?'Review paper purchase':'Review paper sale');text('confirm-action',action==='buy'?'Confirm paper purchase':'Confirm paper sale');
  setHTML('dialog-body',`<p>${escapeHTML(d.q.ticker)}<br>This action uses simulated funds.</p><div class="review-details"><div><span>Outcome</span><strong>${escapeHTML(d.side.toUpperCase())}</strong></div><div><span>Contracts</span><strong>${number(d.qty)}</strong></div><div><span>${action==='buy'?'Ask':'Bid'} price</span><strong>${cents(d.price)}</strong></div><div><span>Estimated fees</span><strong>${money(d.fee)}</strong></div><div><span>${action==='buy'?'Total debit':'Net proceeds'}</span><strong>${money(d.total)}</strong></div></div><p class="microcopy">The quote and available depth are checked again when you confirm. A less favorable price requires another review.</p>`);
  openActionDialog();
}
function openActionDialog(){ $('dialog-error').hidden=true;$('confirm-action').disabled=false;$('action-dialog').showModal(); }
function closeAction(){if(state.busy)return;$('action-dialog').close();state.action=null;}
$('cancel-dialog').addEventListener('click',closeAction);$('close-dialog').addEventListener('click',closeAction);
$('action-dialog').addEventListener('cancel',e=>{if(state.busy)e.preventDefault();});
$('add-funds').addEventListener('click',()=>{state.action={path:'/api/paper/deposit'};text('dialog-title','Add paper funds');text('confirm-action','Add simulated funds');setHTML('dialog-body','<p>Top up this workspace’s simulated balance. Your deposits and trading results are recorded separately.</p><label class="field-label" for="deposit-amount">Simulated deposit (USD)</label><input id="deposit-amount" type="number" min="1" max="1000000" step="0.01" value="300" required>');openActionDialog();});
$('stop-workspace').addEventListener('click',()=>{state.action={path:'/api/shutdown',body:{}};text('dialog-title','Stop this workspace?');text('confirm-action','Stop workspace');setHTML('dialog-body','<p>Your paper account and research receipts are saved. Live updates stop until you open run.bat again.</p><p>Other collectors and the original programs keep running.</p>');openActionDialog();});
$('dialog-form').addEventListener('submit',async e=>{
  e.preventDefault();if(state.busy||!state.action)return;state.busy=true;$('confirm-action').disabled=true;$('cancel-dialog').disabled=true;$('close-dialog').disabled=true;$('dialog-error').hidden=true;
  try {
    const action=state.action;const body=action.body||{amount:Number($('deposit-amount').value)};
    await api(action.path,{method:'POST',body:JSON.stringify(body)});
    if(action.path==='/api/shutdown'){
      state.stopped=true;state.offline=true;$('action-dialog').close();state.action=null;
      text('offline-banner','Workspace stopped. Double-click run.bat to start it again.');$('offline-banner').hidden=false;
      text('connection','Workspace stopped');$('connection').className='pill neutral';$('stop-workspace').disabled=true;
      renderTradeEstimate();toast('Workspace stopped. Your data is saved.');return;
    }
    $('action-dialog').close();state.action=null;toast(action.path.endsWith('deposit')?'Simulated funds added.':'Paper order recorded.');
    await loadPaper();await pollOverview();
  }catch(error){text('dialog-error',error.message);$('dialog-error').hidden=false;await loadPaper();}
  finally{state.busy=false;$('confirm-action').disabled=false;$('cancel-dialog').disabled=false;$('close-dialog').disabled=false;}
});

async function loadLibrary() {
  try{state.library=await api('/api/library');renderLibrary();}catch(e){setHTML('library-grid',`<div class="empty-small">${escapeHTML(e.message)} <button class="small-button" id="retry-library">Try again</button></div>`);$('retry-library')?.addEventListener('click',loadLibrary);}
}
function renderLibrary(){
  const search=$('library-search').value.toLowerCase(),filter=$('library-filter').value;
  const list=state.library.filter(e=>(filter==='all'||(filter==='reports')===(e.category==='Saved reports'))&&`${e.title} ${e.category}`.toLowerCase().includes(search));
  list.sort((a,b)=>(a.category==='Saved reports')-(b.category==='Saved reports')||(a.category==='Saved reports'?b.modified_at-a.modified_at:0));
  text('library-count',`${list.length} ${list.length===1?'item':'items'}`);
  setHTML('library-grid',list.length?list.map(e=>`<button class="library-card" data-document="${escapeHTML(e.id)}"><span class="library-top"><span class="feature-icon">${icon(e.category==='Saved reports'?'chart':'book')}</span><span class="caption">${escapeHTML(e.format.toUpperCase())}</span></span><h2>${escapeHTML(e.title)}</h2><span class="library-bottom"><span>${escapeHTML(e.category)} · ${new Date(e.modified_at*1000).toLocaleDateString()}</span><span>↗</span></span></button>`).join(''):'<div class="empty-small">No matching items. Try another search or filter.</div>');
  $('library-grid').querySelectorAll('[data-document]').forEach(b=>b.addEventListener('click',()=>openDocument(b.dataset.document)));
}
$('library-search').addEventListener('input',renderLibrary);$('library-filter').addEventListener('change',renderLibrary);
$('open-guide').addEventListener('click',()=>openDocument('getting-started'));
$('close-document').addEventListener('click',()=>{$('document-dialog').close();state.documentRequest++;});
function jsonView(value,depth=0){
  if(value===null||typeof value!=='object')return `<span>${escapeHTML(value===null?'Not available':value)}</span>`;
  const allEntries=Object.entries(value),entries=allEntries.slice(0,100);
  if(depth>8)return `<pre>${escapeHTML(JSON.stringify(value,null,2))}</pre>`;
  const rendered=entries.map(([key,item])=>{
    const label=key.replaceAll('_',' ');
    if(item!==null&&typeof item==='object')return `<details${depth<1?' open':''}><summary><span class="json-key">${escapeHTML(label)}</span> <span class="caption">(${Object.keys(item).length} items)</span></summary>${jsonView(item,depth+1)}</details>`;
    return `<div class="json-leaf"><span>${escapeHTML(label)}</span><span>${escapeHTML(item===null?'Not available':typeof item==='number'?new Intl.NumberFormat('en-US',{maximumFractionDigits:6}).format(item):item)}</span></div>`;
  }).join('');
  return rendered+(allEntries.length>100?`<p class="caption">Showing 100 of ${number(allEntries.length)} items. Download the original for the full data.</p>`:'');
}
async function openDocument(id){
  const request=++state.documentRequest;const entry=state.library.find(e=>e.id===id);
  text('document-title',entry?.title||'Getting started');text('document-type',entry?.category||'WORKSPACE GUIDE');
  $('document-download').href=`/api/document?id=${encodeURIComponent(id)}&download=1`;
  setHTML('document-content','<div class="empty-small">Opening document…</div>');if(!$('document-dialog').open)$('document-dialog').showModal();
  if(entry?.format==='html'){
    const frame=document.createElement('iframe');frame.setAttribute('sandbox','');frame.title=entry.title;frame.src=`/api/document?id=${encodeURIComponent(id)}`;$('document-content').replaceChildren(frame);return;
  }
  try{
    const d=await api(`/api/document?id=${encodeURIComponent(id)}`);if(request!==state.documentRequest)return;text('document-title',d.title);
    if(d.format==='json'){let parsed;try{parsed=JSON.parse(d.content);}catch{}setHTML('document-content',parsed?jsonView(parsed):`<pre>${escapeHTML(d.content)}</pre>`);}
    else {setHTML('document-content',`<div class="document-prose">${markdownView(d.content)}</div>`);$('document-content').querySelectorAll('[data-guide-link]').forEach(b=>b.addEventListener('click',()=>openDocument(b.dataset.guideLink)));}
  }catch(e){if(request===state.documentRequest)setHTML('document-content',`<div class="form-error">${escapeHTML(e.message)}</div>`);}
}

function markdownView(content){
  const aliases={'APP_GUIDE.md':'getting-started','LEGACY_README.md':'original-platform','README.md':'original-platform','FEED_SETUP.md':'feeds','ONE_MINUTE_LAB.md':'minute','INDEX_QUEUE.md':'queue','RESALE_MODEL.md':'resale','RETRAINING_RESEARCH.md':'trials','PROFITABILITY_REVIEW.md':'profitability','ENTRY_DEVELOPMENT.md':'entry','TRANSFER_EXPERIMENT.md':'transfer','NOTIFICATIONS.md':'alerts'};
  const inline=s=>escapeHTML(s).replace(/`([^`]+)`/g,'<code>$1</code>').replace(/\*\*([^*]+)\*\*/g,'<strong>$1</strong>').replace(/\[([^\]]+)\]\(([^)]+)\)/g,(_,label,url)=>{
    const local=aliases[url.split('#')[0]];
    return local?`<button class="inline-link" data-guide-link="${local}">${label}</button>`:/^https?:\/\//.test(url)?`<a href="${url}" target="_blank" rel="noopener noreferrer">${label} ↗</a>`:label;
  });
  const lines=content.replace(/\r/g,'').split('\n');let html='',i=0;
  while(i<lines.length){const line=lines[i];
    if(!line.trim()){i++;continue;}
    if(/^```/.test(line)){const code=[];i++;while(i<lines.length&&!/^```/.test(lines[i]))code.push(lines[i++]);i++;html+=`<pre><code>${escapeHTML(code.join('\n'))}</code></pre>`;continue;}
    if(/^ {4}/.test(line)){const code=[];while(i<lines.length&&(/^ {4}/.test(lines[i])||!lines[i].trim()))code.push(lines[i++].replace(/^ {4}/,''));html+=`<pre><code>${escapeHTML(code.join('\n').trimEnd())}</code></pre>`;continue;}
    const heading=line.match(/^(#{1,6})\s+(.+)$/);if(heading){const level=heading[1].length;html+=`<h${level}>${inline(heading[2])}</h${level}>`;i++;continue;}
    if(line.trim().startsWith('|')&&i+1<lines.length&&/^\s*\|?[\s:|-]+\|\s*$/.test(lines[i+1])){
      const cells=s=>s.trim().replace(/^\||\|$/g,'').split('|').map(x=>x.trim());const header=cells(line);i+=2;const rows=[];while(i<lines.length&&lines[i].trim().startsWith('|'))rows.push(cells(lines[i++]));
      html+=`<div class="table-wrap"><table><thead><tr>${header.map(x=>`<th>${inline(x)}</th>`).join('')}</tr></thead><tbody>${rows.map(r=>`<tr>${r.map(x=>`<td>${inline(x)}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`;continue;
    }
    if(/^\s*[-*]\s+/.test(line)){const list=[];while(i<lines.length&&/^\s*[-*]\s+/.test(lines[i]))list.push(lines[i++].replace(/^\s*[-*]\s+/,''));html+=`<ul>${list.map(s=>`<li>${inline(s)}</li>`).join('')}</ul>`;continue;}
    if(/^\d+\.\s+/.test(line)){const list=[];while(i<lines.length&&/^\d+\.\s+/.test(lines[i]))list.push(lines[i++].replace(/^\d+\.\s+/,''));html+=`<ol>${list.map(s=>`<li>${inline(s)}</li>`).join('')}</ol>`;continue;}
    const paragraph=[line];i++;while(i<lines.length&&lines[i].trim()&&!/^(#|```| {4}|[-*] |\d+\. |\|)/.test(lines[i]))paragraph.push(lines[i++]);html+=`<p>${inline(paragraph.join(' '))}</p>`;
  }
  return html;
}

// Native canvas keeps live charts local: no CDN, tracking, or chart dependency.
const chartState = new Map();
function colors(){const c=getComputedStyle(document.body);return Object.fromEntries(['text','muted','border','surface','green','red'].map(k=>[k,c.getPropertyValue(`--${k}`).trim()]));}
function canvasSize(canvas){const rect=canvas.getBoundingClientRect();if(rect.width<10||rect.height<10)return null;const dpr=window.devicePixelRatio||1;const w=Math.round(rect.width*dpr),h=Math.round(rect.height*dpr);if(canvas.width!==w||canvas.height!==h){canvas.width=w;canvas.height=h;}const ctx=canvas.getContext('2d');ctx.setTransform(dpr,0,0,dpr,0,0);ctx.clearRect(0,0,rect.width,rect.height);return {ctx,w:rect.width,h:rect.height};}
function drawCharts(){
  if(state.overview)for(const id of ['overview-chart'])if($(id).getBoundingClientRect().width)drawChart($(id));
  if(state.overview)drawSparkline();
  if(state.pnl&&$('pnl-chart')?.getBoundingClientRect().width)drawPnlChart($('pnl-chart'));
}
function drawPnlChart(canvas){
  const size=canvasSize(canvas);if(!size||!state.pnl)return;
  const {ctx,w,h}=size,c=colors(),allVisible=scopedBots(state.pnl);
  const series=allVisible.map((b,i)=>({bot:b,color:PNL_COLORS[i%PNL_COLORS.length],pts:(b.pnl_curve||[]).filter(p=>p.length>=2&&Number.isFinite(p[0])&&Number.isFinite(p[1]))})).filter(s=>s.pts.length>0&&(!state.pnlFocus||s.bot.id===state.pnlFocus));
  const empty=$('pnl-chart-empty');empty.hidden=series.length>0;if(!series.length)return;
  const allPts=series.flatMap(s=>s.pts);
  let tMin=Math.min(...allPts.map(p=>p[0])),tMax=Math.max(...allPts.map(p=>p[0]));
  if(tMax<=tMin){tMin-=60;tMax+=60;}
  let lo=Math.min(0,...allPts.map(p=>p[1])),hi=Math.max(0,...allPts.map(p=>p[1]));
  const pad=Math.max((hi-lo)*.12,2);lo-=pad;hi+=pad;
  const left=14,right=66,top=16,bottom=28,pw=w-left-right,ph=h-top-bottom;
  const x=t=>left+(t-tMin)/(tMax-tMin)*pw,y=v=>top+(hi-v)/(hi-lo)*ph;
  const spanHours=(tMax-tMin)/3600;
  text('pnl-chart-range',`${series.length} ${series.length===1?'account':'accounts'} · ${spanHours>=24?`${(spanHours/24).toFixed(1)}d`:`${spanHours.toFixed(1)}h`} window`);
  ctx.font='9px "Segoe UI", sans-serif';ctx.lineWidth=1;ctx.textBaseline='middle';
  for(let i=0;i<=4;i++){const v=lo+(hi-lo)*i/4,yy=y(v);ctx.strokeStyle=c.border;ctx.setLineDash([2,4]);ctx.beginPath();ctx.moveTo(left,yy);ctx.lineTo(w-right+2,yy);ctx.stroke();ctx.setLineDash([]);ctx.fillStyle=c.muted;ctx.fillText(signedMoney(v,0),w-right+8,yy);}
  const zeroY=y(0);ctx.strokeStyle=c.muted;ctx.globalAlpha=.45;ctx.setLineDash([4,4]);ctx.beginPath();ctx.moveTo(left,zeroY);ctx.lineTo(w-right,zeroY);ctx.stroke();ctx.setLineDash([]);ctx.globalAlpha=1;
  for(const s of series){
    ctx.strokeStyle=s.color;ctx.lineWidth=state.pnlFocus?2.5:1.8;ctx.beginPath();
    s.pts.forEach((p,idx)=>{const xx=x(p[0]),yy=y(p[1]);idx?ctx.lineTo(xx,yy):ctx.moveTo(xx,yy);});
    ctx.stroke();
    const last=s.pts[s.pts.length-1];ctx.fillStyle=s.color;ctx.beginPath();ctx.arc(x(last[0]),y(last[1]),2.8,0,Math.PI*2);ctx.fill();
  }
  ctx.fillStyle=c.muted;ctx.font='9px "Segoe UI", sans-serif';
  const count=Math.max(2,Math.min(5,Math.floor(pw/120)));
  for(let k=0;k<count;k++){
    const ts=tMin+(tMax-tMin)*k/(count-1),d=new Date(ts*1000);
    const lbl=spanHours>=18?`${d.toLocaleDateString([],{month:'short',day:'numeric'})} ${d.toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'})}`:d.toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'});
    ctx.textAlign=k===0?'left':k===count-1?'right':'center';ctx.fillText(lbl,x(ts),h-11);
  }
  ctx.textAlign='left';
  const hoverTs=chartState.get('pnl-chart')?.hoverTs;
  chartState.set('pnl-chart',{series,left,right,top,bottom,pw,ph,tMin,tMax,hoverTs});
  if(Number.isFinite(hoverTs)){
    const clamped=Math.max(tMin,Math.min(tMax,hoverTs)),xx=x(clamped);
    ctx.strokeStyle=c.muted;ctx.globalAlpha=.55;ctx.setLineDash([3,3]);ctx.beginPath();ctx.moveTo(xx,top);ctx.lineTo(xx,h-bottom);ctx.stroke();ctx.setLineDash([]);ctx.globalAlpha=1;
    const rows=series.map(s=>{
      let val=s.pts[0][1];for(const p of s.pts){if(p[0]<=clamped)val=p[1];else break;}
      return {label:s.bot.label,val};
    }).sort((a,b)=>b.val-a.val).slice(0,5);
    const tt=$('pnl-chart-tooltip');tt.hidden=false;
    tt.textContent=`${clock(clamped)} · `+rows.map(r=>`${r.label}: ${signedMoney(r.val)}`).join(' · ');
  }
}
function drawChart(canvas){
  const size=canvasSize(canvas);if(!size)return;const {ctx,w,h}=size,c=colors(),chart=state.overview.chart||{};
  const all=chart.bars||[],bars=all.slice(-105);
  const empty=$(`${canvas.id}-empty`);empty.hidden=bars.length>0;if(!bars.length)return;
  const left=10,right=64,top=20,bottom=33,pw=w-left-right,ph=h-top-bottom;
  let lo=Math.min(...bars.map(b=>b.low)),hi=Math.max(...bars.map(b=>b.high));const pad=Math.max((hi-lo)*.16,8);lo-=pad;hi+=pad;
  const y=v=>top+(hi-v)/(hi-lo)*ph,step=pw/bars.length,x=i=>left+(i+.5)*step;
  const hover=chartState.get(canvas.id)?.hover;
  chartState.set(canvas.id,{bars,left,right,top,bottom,pw,ph,step,x,y,lo,hi,hover});
  ctx.font='9px "Segoe UI", sans-serif';ctx.lineWidth=1;ctx.textBaseline='middle';
  const volumeMax=Math.max(...bars.map(b=>(b.buy_usd||0)+(b.sell_usd||0)),1);
  for(let i=0;i<=5;i++){const v=lo+(hi-lo)*i/5,yy=y(v);ctx.strokeStyle=c.border;ctx.setLineDash([2,4]);ctx.beginPath();ctx.moveTo(left,yy);ctx.lineTo(w-right+2,yy);ctx.stroke();ctx.setLineDash([]);ctx.fillStyle=c.muted;ctx.fillText(number(v),w-right+9,yy);}
  const zones=true;
  if(zones){for(const [items,color] of [[chart.demand_zones,'#42a17d'],[chart.supply_zones,'#cc7487']])for(const z of items||[]){if(z.level<lo||z.level>hi)continue;const yy=y(z.level);ctx.globalAlpha=.08;ctx.fillStyle=color;ctx.fillRect(left,yy-5,pw,10);ctx.globalAlpha=.48;ctx.strokeStyle=color;ctx.setLineDash(z.weakened?[4,4]:[]);ctx.beginPath();ctx.moveTo(left,yy);ctx.lineTo(w-right,yy);ctx.stroke();ctx.setLineDash([]);ctx.globalAlpha=1;}}
  for(let i=0;i<bars.length;i++){const b=bars[i],xx=x(i),up=b.close>=b.open,col=up?c.green:c.red;ctx.fillStyle=col;ctx.globalAlpha=.1;const vh=((b.buy_usd||0)+(b.sell_usd||0))/volumeMax*ph*.13;ctx.fillRect(xx-step*.3,h-bottom-vh,Math.max(1,step*.6),vh);ctx.globalAlpha=1;ctx.strokeStyle=col;ctx.lineWidth=1;ctx.beginPath();ctx.moveTo(xx,y(b.high));ctx.lineTo(xx,y(b.low));ctx.stroke();ctx.fillStyle=col;ctx.fillRect(xx-Math.max(1.5,step*.58)/2,Math.min(y(b.open),y(b.close)),Math.max(1.5,step*.58),Math.max(1,Math.abs(y(b.open)-y(b.close))));}
  const last=bars.at(-1);const lastY=y(last.close);ctx.strokeStyle=last.close>=last.open?c.green:c.red;ctx.globalAlpha=.6;ctx.setLineDash([3,3]);ctx.beginPath();ctx.moveTo(left,lastY);ctx.lineTo(w-right,lastY);ctx.stroke();ctx.setLineDash([]);ctx.globalAlpha=1;
  ctx.fillStyle=last.close>=last.open?c.green:c.red;ctx.fillRect(w-right+2,lastY-8,right-5,17);ctx.fillStyle=document.body.classList.contains('dark')?'#10261f':'#ffffff';ctx.font='bold 9px "Segoe UI",sans-serif';ctx.fillText(number(last.close),w-right+7,lastY+.5);
  ctx.font='9px "Segoe UI", sans-serif';ctx.fillStyle=c.muted;const count=Math.max(2,Math.floor(pw/105));for(let k=0;k<count;k++){const i=Math.round(k*(bars.length-1)/(count-1));ctx.textAlign=k===0?'left':k===count-1?'right':'center';ctx.fillText(new Date(bars[i].ts*1000).toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'}),x(i),h-12);}ctx.textAlign='left';
  if(Number.isInteger(hover)&&hover>=0&&hover<bars.length){const b=bars[hover],xx=x(hover);ctx.strokeStyle=c.muted;ctx.globalAlpha=.5;ctx.setLineDash([3,3]);ctx.beginPath();ctx.moveTo(xx,top);ctx.lineTo(xx,h-bottom);ctx.stroke();ctx.setLineDash([]);ctx.globalAlpha=1;const tooltip=$(`${canvas.id}-tooltip`);tooltip.hidden=false;tooltip.textContent=`${clock(b.ts)} · O ${money(b.open)} · H ${money(b.high)} · L ${money(b.low)} · C ${money(b.close)}`;}
  canvas.setAttribute('aria-label',`Bitcoin ${state.tf} second candles. Latest close ${money(last.close)}, at ${clock(last.close_ts||last.ts)}. Visible low ${money(lo+pad)}, high ${money(hi-pad)}. Arrow keys inspect candles.`);
}
function drawSparkline(){const canvas=$('sparkline');const size=canvasSize(canvas);if(!size)return;const bars=state.overview?.chart?.bars||[];if(bars.length<2)return;const {ctx,w,h}=size,c=colors();const lo=Math.min(...bars.map(b=>b.close)),hi=Math.max(...bars.map(b=>b.close));ctx.strokeStyle=c.green;ctx.lineWidth=1.2;ctx.beginPath();bars.forEach((b,i)=>{const xx=i/(bars.length-1)*w,yy=h-4-(b.close-lo)/Math.max(hi-lo,1)*(h-9);i?ctx.lineTo(xx,yy):ctx.moveTo(xx,yy);});ctx.stroke();}
for(const id of ['overview-chart']){
  const canvas=$(id);
  canvas.addEventListener('pointermove',event=>{const cs=chartState.get(id);if(!cs)return;const xx=event.clientX-canvas.getBoundingClientRect().left;cs.hover=Math.max(0,Math.min(cs.bars.length-1,Math.floor((xx-cs.left)/cs.step)));drawChart(canvas);});
  const clear=()=>{const cs=chartState.get(id);if(cs)cs.hover=null;$(`${id}-tooltip`).hidden=true;drawChart(canvas);};
  canvas.addEventListener('pointerleave',clear);canvas.addEventListener('blur',clear);
  canvas.addEventListener('keydown',event=>{if(!['ArrowLeft','ArrowRight','Escape'].includes(event.key))return;event.preventDefault();const cs=chartState.get(id);if(!cs)return;if(event.key==='Escape'){clear();return;}cs.hover=Math.max(0,Math.min(cs.bars.length-1,(cs.hover??cs.bars.length-1)+(event.key==='ArrowLeft'?-1:1)));drawChart(canvas);});
}
$('pnl-chart')?.addEventListener('pointermove',event=>{
  const cs=chartState.get('pnl-chart');if(!cs)return;
  const xx=event.clientX-$('pnl-chart').getBoundingClientRect().left;
  cs.hoverTs=cs.tMin+Math.max(0,Math.min(1,(xx-cs.left)/cs.pw))*(cs.tMax-cs.tMin);
  drawPnlChart($('pnl-chart'));
});
const clearPnlHover=()=>{const cs=chartState.get('pnl-chart');if(cs)cs.hoverTs=null;$('pnl-chart-tooltip').hidden=true;if($('pnl-chart'))drawPnlChart($('pnl-chart'));};
$('pnl-chart')?.addEventListener('pointerleave',clearPnlHover);
$('pnl-chart')?.addEventListener('blur',clearPnlHover);
window.addEventListener('resize',drawCharts);document.addEventListener('visibilitychange',()=>{if(!document.hidden){pollOverview();if(state.page==='paper')loadPaper();if(state.page==='models')loadModels();if(state.page==='pnl')loadPnl();}});
async function init(){
  switchPage();
  try{const data=await api('/api/bootstrap');state.token=data.token;state.system=data;$('demo-banner').hidden=!data.demo;await pollOverview();if(state.page==='paper')await loadPaper();if(state.page==='models')await loadModels();if(state.page==='pnl')await loadPnl();}
  catch(error){setOffline();setTimeout(init,3000);return;}
  setInterval(()=>{if(!document.hidden){pollOverview();if(state.page==='paper')loadPaper();if(state.page==='models')loadModels();if(state.page==='pnl')loadPnl();}},2000);
  setInterval(()=>{if(state.stopped)return;updateCountdown();if(state.page==='paper')renderTradeEstimate();if(state.lastSuccess&&Date.now()-state.lastSuccess>8000&&!state.offline)setOffline();},500);
}
init();
