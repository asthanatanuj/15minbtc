const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const fs = require('node:fs');
const {spawnSync} = require('node:child_process');
const {createRequire} = require('node:module');
const root = path.resolve(__dirname, '..');
const dependencies = createRequire(path.resolve(process.env.BTC_DESK_SOURCE
  ? path.join(process.env.BTC_DESK_SOURCE, 'data/js-tests/package.json') : 'package.json'));
const {JSDOM} = dependencies('jsdom');
const python = [process.env.BTC_DESK_PYTHON, path.join(root, '.venv/Scripts/python.exe'),
  path.join(root, '.venv/bin/python'), process.env.BTC_DESK_SOURCE &&
  path.join(process.env.BTC_DESK_SOURCE, '.venv/Scripts/python.exe')].find(p => p && fs.existsSync(p)) || 'python';
const build = spawnSync(python, ['-c',
  'import json; from btcdesk.terminal import terminal_assets; from btc15.terminal_chart import CHART_HTML; h,c,j=terminal_assets(); print(json.dumps(dict(html=h,css=c,js=j,original=CHART_HTML)))'],
  {cwd:root, encoding:'utf8', env:{...process.env, OMP_NUM_THREADS:'2', OPENBLAS_NUM_THREADS:'2'}});
assert.equal(build.status, 0, build.stderr);
const source = JSON.parse(build.stdout);
const css = source.css + fs.readFileSync(path.join(root, 'btcdesk/web/terminal.css'), 'utf8');

function fixtureState(query) {
  const tf = Number(query.get('tf') || 10);
  const bars = Array.from({length:100}, (_,i)=>({ts:1796000000+i*tf, close_ts:1796000000+(i+1)*tf,
    open:60000+i*.5, close:60001+i*.5, high:60006+i*.5, low:59996+i*.5, buy_usd:42000, sell_usd:18000}));
  const zone = (tag,level,origin,touches=0)=>({tag,level,high:level+1,low:level-1,
    created_ts:bars[origin].ts,rejection:tag.length===2,weakened:touches>0,touches});
  const signals = ['A','B',...(query.get('show_c')==='1'?['C']:[])].map((grade,i)=>({
    grade,ts:bars[95+i].ts,close_ts:bars[95+i].close_ts,price:bars[95+i].close,
    side:i===1?'NO':'YES',setup:i===1?'reject_supply':'break_supply',score:11-i,
    fresh_zone_blocked:grade==='C'})).filter(s=>query.get('bias')!=='1'||s.side==='YES');
  return {tf_seconds:tf,bars,signals,
    supply_zones:[zone('S',60053,35,1),zone('SR',60044,45)],
    demand_zones:[zone('D',60024,40),zone('DR',60012,60,2)],
    fvgs:[{kind:'bull_fvg',high:60031,low:60029},{kind:'bear_fvg',high:60041,low:60039}],
    market:{ticker:'KXBTC15M-TEST',strike:60020,brti:60042.22,remaining_s:125,
      yes_bid:.86,yes_ask:.88,no_bid:.12,no_ask:.14},
    analytics:{spot_source:'BRTI',gap:22.22,dollars_per_min:10.7,high_theta_stretch:true,
      theta_severity:'yellow',yes_expensive:true,no_expensive:false,fair_yes_c:90,fair_no_c:10,
      guide_side:'YES',yes_ask_c:88,no_ask_c:14,yes_edge_c:2,no_edge_c:-4,
      guide_ask_c:88,guide_tp10_c:98,guide_tp15_c:99},
    oracle:{price:60050.5,lean:'BULLISH',tf:Object.fromEntries(['15s','1m','3m','15m'].map((k,i)=>[k,{dir:i%2?-1:1,delta:(i%2?-1:1)*12}])),
      flow:{buy_15s:42000,sell_15s:18000,buy_30s:84000,sell_30s:36000,buy_60s:168000,sell_60s:72000,volume_ok:true},
      chop:{range_60s:42,efficiency_3m:.34,clear:true},room_up:21,room_down:13,into_fresh_zone:true},
    session:{session:'London',utc_time:'13:20 UTC',open_warning:'NY Open in 10m'},
    feed_health:{bars_stale:false,brti_stale:false,brti_age_s:1,bar_age_s:1}};
}
async function fixture({dark=false, stale=false}={}) {
  const dom = new JSDOM(source.html.replace('<link rel="stylesheet" href="/terminal.css">', `<style>${css}</style>`)
    .replace('<script src="/terminal.js" defer></script>', ''),
    {url:'http://127.0.0.1:8787/terminal', runScripts:'dangerously', pretendToBeVisual:true});
  const {window:w}=dom;
  const log={text:[],rects:[],dash:[],queries:[]};
  const ctx={setTransform(){},clearRect(){},beginPath(){},moveTo(){},lineTo(){},stroke(){},save(){},restore(){},
    fillText(value,x,y){log.text.push({value,x,y,color:this.fillStyle});},
    fillRect(x,y,width,height){log.rects.push({x,y,width,height,color:this.fillStyle});},
    setLineDash(value){log.dash.push([...value]);}};
  w.HTMLCanvasElement.prototype.getContext=()=>ctx;
  w.HTMLElement.prototype.getBoundingClientRect=()=>({width:1100,height:700,left:0,top:0,right:1100,bottom:700});
  w.setInterval=()=>1;
  if(dark) w.localStorage.setItem('btc.theme','dark');
  w.fetch=async url=>{
    log.queries.push(url);
    const data=fixtureState(new URL(url,w.location.href).searchParams);
    if(stale){data.feed_health.bars_stale=true;data.feed_health.brti_stale=true;data.feed_health.brti_age_s=300;
      data.feed_health.bar_age_s=90;data.market.brti_last=data.market.brti;delete data.market.brti;data.analytics={};}
    return {ok:true,json:async()=>data};
  };
  const script=w.document.createElement('script');script.textContent=source.js;w.document.body.append(script);
  await w.poll();
  return {w,log,ctx,close:()=>dom.window.close(),id:name=>w.document.getElementById(name)};
}
function change(f,id,checked){const input=f.id(id);input.checked=checked;input.dispatchEvent(new f.w.Event('change'));}
const tick=()=>new Promise(resolve=>setImmediate(resolve));

test('optional combo and model boxes show independent live checks and expire safely',async()=>{
  const f=await fixture();try{
    const now=Date.now()/1000;
    f.w.eval(`state.tf_seconds=10;state.market.strike=60020;
      state.oracle.bar_close_ts=${now};state.oracle.price=60050;
      state.oracle.into_fresh_zone=false;state.supply_zones=[];
      state.oracle.tf=Object.fromEntries(['15s','1m','3m','15m'].map(t=>[t,{dir:1}]));
      state.strike_minute=${JSON.stringify({state:'ready',ticker:'KXBTC15M-TEST',strike:60020,side:'UP',p_up:.72,created_at:now-5,due_at:now+55,close_time:now+600})};`);
    assert.equal(f.id('three-combo-check').textContent,'—');
    change(f,'chk-three-combo',true);change(f,'chk-model-reading',true);
    assert.equal(f.id('three-combo-check').textContent,'✓');
    assert.equal(f.id('model-reading-check').textContent,'✓ UP 72.0%');
    assert.ok(f.id('three-combo-check').classList.contains('call-check-pass'));
    f.w.eval("state.supply_zones=[{level:60055,weakened:false}];updateCallChecks();");
    assert.equal(f.id('three-combo-check').textContent,'✗');
    assert.ok(f.id('model-reading-check').textContent.startsWith('✓'));
    f.w.eval('state.strike_minute.due_at=1;updateCallChecks();');
    assert.equal(f.id('model-reading-check').textContent,'✗');
    assert.equal(f.id('three-combo-check').textContent,'—');
    change(f,'chk-three-combo',false);
    assert.equal(f.w.localStorage.getItem('btc.chk-three-combo'),'0');
  }finally{f.close();}
});

test('combo checks mirror DOWN and reject stale charts or a conflicting 15m bias',async()=>{
  const f=await fixture();try{
    const now=Date.now()/1000;
    const values=f.w.eval(`callCheckValues({tf_seconds:10,market:{ticker:'T',strike:100},
      strike_minute:{state:'ready',ticker:'T',strike:100,side:'DOWN',p_up:.2,created_at:${now-5},due_at:${now+55},close_time:${now+600}},
      oracle:{price:99,bar_close_ts:${now},tf:Object.fromEntries(['15s','1m','3m','15m'].map(t=>[t,{dir:-1}]))},demand_zones:[]},${now})`);
    assert.equal(values.combo,true);assert.equal(values.model,true);
    f.w.eval(`state.strike_minute={state:'ready',ticker:'KXBTC15M-TEST',strike:60020,side:'UP',p_up:.7,created_at:${now-5},due_at:${now+55},close_time:${now+600}};state.tf_seconds=10;state.oracle.bar_close_ts=${now-30};`);
    assert.equal(f.w.eval(`callCheckValues(state,${now}).combo`),null);
  }finally{f.close();}
});

test('every original Terminal control, panel and output survives the visual integration',()=>{
  const old=new JSDOM(source.original), themed=new JSDOM(source.html);
  for(const element of old.window.document.querySelectorAll('[id]'))
    assert.ok(themed.window.document.getElementById(element.id),`Missing original output/control: ${element.id}`);
  assert.equal(themed.window.document.querySelectorAll('[onclick],[onchange]').length,0);
  assert.equal(themed.window.document.querySelectorAll('script:not([src])').length,0);
  const originalFunctions=[...source.original.matchAll(/function (\w+)\(/g)].map(m=>m[1]);
  for(const name of originalFunctions)assert.ok(source.js.includes(`function ${name}(`),`Missing original behavior: ${name}`);
  old.window.close();themed.window.close();
});

test('all contract, BRTI, alignment, pressure and chop/room outputs show the original values',async()=>{
  const f=await fixture();try{
    const expected={'mkt-ticker':'KXBTC15M-TEST','mkt-strike':'$60020.00','mkt-brti':'$60042.22 (1s)',
      'mkt-gap':'+$22.2','mkt-gap-src':'BRTI','mkt-theta':'125s ($10.7/m)',
      'mkt-guide':'YES +10c: 98c | +15c: 99c','chop-range':'$42.0','chop-eff':'0.34',
      'chop-status':'CLEAR','zone-room':'+$21 / -$13','lean-badge':'BULLISH'};
    for(const [id,value] of Object.entries(expected)) assert.equal(f.id(id).textContent,value,id);
    assert.match(f.id('mkt-yes').textContent,/86c \/ 88c.*EXPENSIVE/);
    assert.match(f.id('mkt-no').textContent,/12c \/ 14c/);
    assert.match(f.id('mkt-fair').textContent,/YES Fair 90c vs Ask 88c.*\+2c/);
    for(const label of ['15s Flow','30s Flow (floor $30k)','60s Flow','Volume Gate','ACTIVE'])assert.ok(f.id('flow-panel').textContent.includes(label),label);
    for(const label of ['15s','1m','3m','15m'])assert.ok(f.id('tf-grid').textContent.includes(label),label);
    assert.match(f.id('mkt-theta-warn').textContent,/HIGH THETA \/ STRETCH/);
    assert.match(f.id('fresh-zone-note').textContent,/INTO FRESH ZONE/);
    assert.match(f.id('hdr-session').textContent,/London.*13:20 UTC/);
    assert.equal(f.id('hdr-session-warn').textContent,'NY Open in 10m');
  }finally{f.close();}
});

test('A and B grades are labeled on candles, while C is optional and still flagged when blocked',async()=>{
  const f=await fixture();try{
    assert.ok(f.log.text.some(t=>t.value==='A▲'));assert.ok(f.log.text.some(t=>t.value==='B▼'));
    assert.ok(!f.log.text.some(t=>t.value==='C▲'));
    change(f,'chk-c',true);await tick();
    assert.match(f.log.queries.at(-1),/show_c=1/);
    assert.ok(f.log.text.some(t=>t.value==='C▲'));
    assert.match(f.id('sig-list').textContent,/INTO FRESH ZONE/);
    f.log.text.length=0;change(f,'chk-c',false);await tick();
    assert.ok(!f.log.text.some(t=>t.value==='C▲'));
  }finally{f.close();}
});

test('5s, 10s, 15s and Require 15m Bias use the original request filters',async()=>{
  const f=await fixture();try{
    for(const tf of [5,15,10]){f.id(`btn-${tf}s`).click();await tick();assert.match(f.log.queries.at(-1),new RegExp(`tf=${tf}&`));assert.ok(f.id(`btn-${tf}s`).classList.contains('active'));}
    change(f,'chk-bias',true);await tick();assert.match(f.log.queries.at(-1),/bias=1/);
    assert.ok(!f.id('sig-list').textContent.includes('NO'));
    change(f,'chk-bias',false);await tick();assert.ok(f.id('sig-list').textContent.includes('NO'));
  }finally{f.close();}
});

test('FVG control hides just the FVG layer and leaves labeled rejection zones intact',async()=>{
  const f=await fixture();try{
    const fvg=r=>r.color==='rgba(92,225,230,0.08)'||r.color==='rgba(246,195,88,0.08)';
    assert.ok(f.log.rects.some(fvg));f.log.rects.length=0;f.log.text.length=0;
    change(f,'chk-fvg',false);
    assert.ok(!f.log.rects.some(fvg));
    assert.ok(f.log.text.some(t=>t.value.startsWith('SR [t=0]')));
    assert.ok(f.log.text.some(t=>t.value.startsWith('DR [t=2]')));
  }finally{f.close();}
});

test('zones retain their origin, full height, touch counts, weakening strokes and strike line',async()=>{
  const f=await fixture();try{
    for(const tag of ['S [t=1]','SR [t=0]','D [t=0]','DR [t=2]'])assert.ok(f.log.text.some(t=>t.value.startsWith(tag)),tag);
    for(const dash of [[5,4],[10,2],[8,3,2,3],[6,4]])assert.ok(f.log.dash.some(d=>JSON.stringify(d)===JSON.stringify(dash)),`Missing stroke ${dash}`);
    assert.ok(f.log.text.some(t=>t.value==='STRIKE $60020.00'));
    assert.ok(f.log.rects.some(r=>r.x>14&&r.width>100&&r.height>3),'Zone must start at its origin candle and span its high/low');
    assert.match(f.id('hud').textContent,/O:.*H:.*L:.*C:.*Buy:.*Sell:/);
  }finally{f.close();}
});

test('wheel zoom, drag panning, crosshair and Follow Live retain original chart behavior',async()=>{
  const f=await fixture();try{
    const canvas=f.id('chart');assert.equal(f.w.eval('viewCount'),85);
    canvas.dispatchEvent(new f.w.WheelEvent('wheel',{deltaY:-100,cancelable:true}));assert.ok(f.w.eval('viewCount')<85);
    canvas.dispatchEvent(new f.w.MouseEvent('mousedown',{clientX:100}));
    canvas.dispatchEvent(new f.w.MouseEvent('mousemove',{clientX:400,clientY:220}));
    f.w.dispatchEvent(new f.w.MouseEvent('mouseup'));
    assert.ok(f.w.eval('panOffset')>0);
    assert.ok(f.log.dash.some(d=>d.join(',')==='3,3'),'Crosshair strokes');
    [...f.w.document.querySelectorAll('button')].find(b=>b.textContent==='Follow Live').click();
    assert.equal(f.w.eval('viewCount'),85);assert.equal(f.w.eval('panOffset'),0);
  }finally{f.close();}
});

test('stale feed, stale BRTI and withheld fair-value states remain visible',async()=>{
  const f=await fixture({stale:true});try{
    assert.equal(f.id('stale-warn').style.display,'block');
    assert.match(f.id('stale-warn').textContent,/CANDLES STALE.*BRTI STALE.*withheld/);
    assert.match(f.id('mkt-brti').textContent,/STALE 300s/);
    assert.equal(f.id('mkt-fair').textContent,'--');
  }finally{f.close();}
});

test('one-minute strike panel shows a fixed call and hides it after its deadline',async()=>{
  const f=await fixture();try{
    const timestamp=Date.now()/1000;
    f.w.eval(`state.strike_minute=${JSON.stringify({state:'ready',ticker:'KXBTC15M-TEST',side:'UP',p_up:.72,
      created_at:timestamp-5,due_at:timestamp+55,close_time:timestamp+600,legacy_p_yes:.64,
      feedback:{scored:5,wins:3,last:{side:'DOWN',state:'scored',success:1}},
      historical_test:{accuracy:.85,current_side_accuracy:.84}})};state.market.ticker='KXBTC15M-TEST';updateStrikePanel();`);
    assert.equal(f.id('strike-model-up').textContent,'72.0%');
    assert.equal(f.id('strike-model-down').textContent,'28.0%');
    assert.equal(f.id('strike-model-side').textContent,'UP');
    assert.match(f.id('strike-model-score').textContent,/3 \/ 5/);
    assert.match(f.id('strike-model-test').textContent,/85.0%.*84.0%/);
    f.w.eval('state.strike_minute.due_at=1;updateStrikePanel();');
    assert.equal(f.id('strike-model-side').textContent,'Waiting');
    assert.equal(f.id('strike-model-up').textContent,'—');
  }finally{f.close();}
});

test('light and dark skins preserve the exact same data, controls and grade labels',async()=>{
  const light=await fixture(),dark=await fixture({dark:true});try{
    assert.equal(light.w.document.documentElement.dataset.theme,'light');
    assert.equal(dark.w.document.documentElement.dataset.theme,'dark');
    assert.equal(light.id('mkt-fair').textContent,dark.id('mkt-fair').textContent);
    light.w.dispatchEvent(new light.w.MessageEvent('message',{source:light.w,origin:'http://127.0.0.1:8787',data:{type:'btc-workspace-theme',theme:'dark'}}));
    assert.equal(light.w.document.documentElement.dataset.theme,'dark');
    light.w.dispatchEvent(new light.w.MessageEvent('message',{source:light.w,origin:'https://unrelated.example',data:{type:'btc-workspace-theme',theme:'light'}}));
    assert.equal(light.w.document.documentElement.dataset.theme,'dark','Unrelated origins cannot change the terminal');
    assert.deepEqual(light.log.text.filter(t=>/^[ABC][▲▼]$/.test(t.value)).slice(-2).map(t=>t.value),
      dark.log.text.filter(t=>/^[ABC][▲▼]$/.test(t.value)).slice(-2).map(t=>t.value));
  }finally{light.close();dark.close();}
});
