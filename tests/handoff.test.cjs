const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const {createRequire} = require('node:module');
// Normal clones use npm install at the root. Linked worktrees may reuse the
// existing development cache by explicitly setting BTC_DESK_SOURCE.
const dependencies = createRequire(path.resolve(process.env.BTC_DESK_SOURCE
  ? path.join(process.env.BTC_DESK_SOURCE, 'data/js-tests/package.json')
  : 'package.json'));
const {JSDOM} = dependencies('jsdom');
const api = require('../handoff_extension/logic.js');

const NOW = 1800000001;
function fixture(extra = '') {
  const dom = new JSDOM(`<form id="order"><button type="button">Buy Yes</button>
    <button type="button">Buy No</button><label for="q">Quantity</label><input id="q" type="number" value="0">
    <label for="limit">Limit price (USD)</label><input id="limit" type="number" value="0.70">
    ${extra}<button type="submit">Place order</button></form>`, {
      url: 'https://robinhood.com/us/en/prediction-markets/crypto/events/test-btc/'
    });
  // jsdom has no layout engine. Supply visibility while retaining real HTML
  // labels, input prototypes, event dispatch and form semantics.
  dom.window.HTMLInputElement.prototype.getClientRects = function () {
    return this.hidden ? [] : [{width: 100, height: 30}];
  };
  const document = dom.window.document;
  let brokerActions = 0;
  for (const button of document.querySelectorAll('form button')) {
    button.addEventListener('click', () => brokerActions++);
  }
  document.querySelector('form').addEventListener('submit', event => {
    event.preventDefault(); brokerActions++;
  });
  const t = {
    version: 2, synthetic: false, decision_seconds_before_close: 480,
    id: '33333333-3333-4333-8333-333333333333', event_id: '11111111-1111-4111-8111-111111111111',
    contract_id: '22222222-2222-4222-8222-222222222222',
    created_at: NOW, expires_at: NOW + 18, close_time: NOW + 479, window_start: NOW - 421,
    target: 60000, confidence: .85, p_yes: .85, side: 'yes', quote_at: NOW,
    limit_price: .71, quantity: 13, estimated_total: 9.49, maximum_spend: 10,
    ticker: 'KXBTC15M-TEST-1800000480', url: dom.window.location.href,
  };
  const props = {
    event: {id: t.event_id, state: 'ARSENAL_EVENT_STATE_ACTIVE',
      longDescription: 'CF Benchmarks BRTI sixty seconds at least',
      timeline: {entries: [{title: 'Contract resolves', timestamp: new Date(t.close_time * 1000).toISOString()}]},
      eventContracts: {'0': {id: t.contract_id, eventId: t.event_id, symbol: t.ticker,
        exchange: 'EXCHANGE_SOURCE_KALSHI', multiplier: '1',
        tradability: 'EVENT_CONTRACT_TRADABILITY_TRADABLE', floorStrikeValue: '60000',
        openDate: new Date(t.window_start * 1000).toISOString()}}},
    quotes: {[t.contract_id]: {instrument_id: t.contract_id, symbol: t.ticker,
      updated_at: new Date(NOW * 1000).toISOString(),
      bid_venue_timestamp: new Date(NOW * 1000).toISOString(),
      ask_venue_timestamp: new Date(NOW * 1000).toISOString(),
      yes_bid_price: '.69', yes_ask_price: '.70', no_bid_price: '.30', no_ask_price: '.31'}}
  };
  return {dom, document, t, props, brokerActions: () => brokerActions};
}

test('seven- and eight-minute signed-draft schemas use their own decision windows', () => {
  const {t} = fixture();
  for (const seconds of [420, 480]) {
    const close = NOW - 1 + seconds;
    assert.equal(api.validateTicket({...t, decision_seconds_before_close: seconds,
      close_time: close, window_start: close - 900}, NOW).decision_seconds_before_close, seconds);
  }
  for (const seconds of [60, 120, 540, 840, 900]) {
    const close = NOW - 1 + seconds;
    assert.equal(api.validateTicket({...t, decision_seconds_before_close: seconds,
      close_time: close, window_start: close - 900}, NOW).decision_seconds_before_close, seconds);
  }
  assert.throws(() => api.validateTicket({...t, version: 1}, NOW), /unsupported/);
  assert.throws(() => api.validateTicket({...t, decision_seconds_before_close: 300}, NOW), /window/);
  assert.throws(() => api.validateTicket({...t, decision_seconds_before_close: 450}, NOW), /horizon/);
});

test('recognised quantity and limit fields are filled without any broker button or submit', () => {
  const f = fixture();
  const result = api.fillDraft(f.document, f.t, f.props, f.dom.window.location, NOW);
  assert.deepEqual(result, {quantity: true, limit: true});
  assert.equal(f.document.querySelector('#q').value, '13');
  assert.equal(Number(f.document.querySelector('#limit').value), .71);
  assert.equal(f.brokerActions(), 0);
});

test('different contract blocks before touching the form', () => {
  const f = fixture();
  f.props.event.eventContracts['0'].symbol = 'OTHER';
  assert.throws(() => api.fillDraft(f.document, f.t, f.props, f.dom.window.location, NOW), /identity/);
  assert.equal(f.document.querySelector('#q').value, '0');
  assert.equal(f.brokerActions(), 0);
});

test('price moved above the proposal limit blocks autofill', () => {
  const f = fixture();
  f.props.quotes[f.t.contract_id].yes_ask_price = '.72';
  assert.throws(() => api.fillDraft(f.document, f.t, f.props, f.dom.window.location, NOW), /ask exceeds/);
  assert.equal(f.document.querySelector('#q').value, '0');
});

test('an expired ticket and a stale page quote both leave quantity unchanged', () => {
  const f = fixture();
  assert.throws(() => api.fillDraft(f.document, f.t, f.props, f.dom.window.location, NOW + 20), /expired/);
  assert.throws(() => api.fillDraft(f.document, f.t, f.props, f.dom.window.location, NOW + 7), /stale/);
  assert.equal(f.document.querySelector('#q').value, '0');
});

test('multiple quantity inputs are not guessed', () => {
  const f = fixture('<label for="second">Quantity</label><input id="second" type="number" value="0">');
  assert.throws(() => api.fillDraft(f.document, f.t, f.props, f.dom.window.location, NOW), /uniquely/);
  assert.equal(f.document.querySelector('#q').value, '0');
  assert.equal(f.document.querySelector('#second').value, '0');
});

test('a pre-existing different quantity is not overwritten', () => {
  const f = fixture();
  f.document.querySelector('#q').value = '99';
  assert.throws(() => api.fillDraft(f.document, f.t, f.props, f.dom.window.location, NOW), /not overwritten/);
  assert.equal(f.document.querySelector('#q').value, '99');
});

test('missing or ambiguous limit field is reported for manual entry', () => {
  const f = fixture('<label for="second-limit">Limit price (USD)</label><input id="second-limit" value=".5">');
  const result = api.fillDraft(f.document, f.t, f.props, f.dom.window.location, NOW);
  assert.equal(result.quantity, true);
  assert.equal(result.limit, false);
  assert.equal(f.document.querySelector('#limit').value, '0.70');
  assert.equal(f.brokerActions(), 0);
});

test('different destination and a demo draft cannot prepare a real page', () => {
  const f = fixture();
  assert.throws(() => api.matchPage(f.t, f.props, new URL('https://example.com/'), NOW), /different/);
  assert.throws(() => api.fillDraft(f.document, {...f.t, synthetic: true}, f.props, f.dom.window.location, NOW), /Demo/);
  assert.equal(f.document.querySelector('#q').value, '0');
});

test('Robinhood native quantity ID works without a semantic HTML label', () => {
  const f = fixture();
  f.document.querySelector('label[for="q"]').remove();
  f.document.querySelector('#q').id = 'event-order-form-quantity-input';
  api.fillDraft(f.document, f.t, f.props, f.dom.window.location, NOW);
  assert.equal(f.document.querySelector('#event-order-form-quantity-input').value, '13');
  assert.equal(f.brokerActions(), 0);
});

test('an unrelated open dialog blocks all draft preparation', () => {
  const f = fixture('<div role="dialog">Another account action</div>');
  f.document.querySelector('[role="dialog"]').getClientRects = () => [{width: 100, height: 50}];
  assert.throws(() => api.fillDraft(f.document, f.t, f.props, f.dom.window.location, NOW), /Close other dialogs/);
  assert.equal(f.document.querySelector('#q').value, '0');
});

test('explicit cents are converted and an unspecified price unit is left manual', () => {
  const f = fixture();
  f.document.querySelector('label[for="limit"]').textContent = 'Limit price (cents)';
  assert.equal(api.fillDraft(f.document, f.t, f.props, f.dom.window.location, NOW).limit, true);
  assert.equal(Number(f.document.querySelector('#limit').value), 71);
  const g = fixture();
  g.document.querySelector('label[for="limit"]').textContent = 'Limit price';
  assert.equal(api.fillDraft(g.document, g.t, g.props, g.dom.window.location, NOW).limit, false);
  assert.equal(g.document.querySelector('#limit').value, '0.70');
});
