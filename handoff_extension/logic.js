/* Pure validation functions; no network, account access or order submission. */
(function (scope) {
  "use strict";
  function requireValue(condition, message) {
    if (!condition) throw new Error(message);
  }
  function bytes(value) {
    requireValue(/^[A-Za-z0-9_-]+$/.test(value), "Malformed draft encoding");
    return Uint8Array.from(atob(value.replace(/-/g, "+").replace(/_/g, "/")), c => c.charCodeAt(0));
  }
  function validateTicket(t, now) {
    requireValue(t && t.version === 2 && t.synthetic === false, "Demo or unsupported draft");
    for (const name of ["created_at", "expires_at", "close_time", "window_start", "target",
      "confidence", "p_yes", "quote_at", "limit_price", "quantity", "estimated_total", "maximum_spend"]) {
      requireValue(typeof t[name] === "number" && Number.isFinite(t[name]), "Invalid draft number");
    }
    requireValue(t.created_at - 2 <= now && now < t.expires_at &&
      t.expires_at <= t.created_at + 30, "Draft expired or PC clock differs");
    requireValue(Number.isSafeInteger(t.decision_seconds_before_close) &&
      t.decision_seconds_before_close >= 60 && t.decision_seconds_before_close <= 900 &&
      t.decision_seconds_before_close % 60 === 0, "Unknown decision horizon");
    requireValue(t.close_time - t.window_start === 900 && t.close_time % 60 === 0 &&
      t.created_at >= t.close_time - t.decision_seconds_before_close &&
      t.expires_at <= t.close_time - t.decision_seconds_before_close + 30,
    "Wrong decision window");
    requireValue(t.side === "yes" || t.side === "no", "Unknown outcome side");
    requireValue(t.p_yes >= 0 && t.p_yes <= 1 && t.confidence > 0.5 && t.confidence <= 1 &&
      Math.abs(t.confidence - (t.side === "yes" ? t.p_yes : 1 - t.p_yes)) < 1e-9,
    "Inconsistent probability or side");
    requireValue(Number.isSafeInteger(t.quantity) && t.quantity >= 1 && t.limit_price > 0 &&
      t.limit_price < 1 && t.estimated_total > 0 && t.estimated_total <= t.maximum_spend &&
      t.estimated_total + 1e-7 >= t.quantity * t.limit_price, "Invalid draft size or cost");
    requireValue(t.target > 0 && /^KXBTC15M-[A-Z0-9-]+$/.test(t.ticker), "Wrong contract series");
    for (const name of ["id", "event_id", "contract_id"]) {
      requireValue(typeof t[name] === "string" &&
        /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(t[name]),
      "Invalid draft identifier");
    }
    const url = new URL(t.url);
    requireValue(url.origin === "https://robinhood.com" && !url.username && !url.password &&
      !url.search && !url.hash &&
      /^\/us\/en\/prediction-markets\/crypto\/events\/[a-zA-Z0-9-]+\/$/.test(url.pathname),
    "Invalid handoff destination");
    return t;
  }
  async function verifyEnvelope(token, publicKey, now) {
    requireValue(typeof token === "string" && token.length < 16000, "Draft is too large");
    const pieces = token.split(".");
    requireValue(pieces.length === 2 && publicKey, "No trusted local draft key");
    const raw = bytes(pieces[0]), signature = bytes(pieces[1]);
    requireValue(signature.length === 64, "Invalid draft signature");
    const key = await crypto.subtle.importKey("jwk", publicKey,
      {name: "ECDSA", namedCurve: "P-256"}, false, ["verify"]);
    requireValue(await crypto.subtle.verify({name: "ECDSA", hash: "SHA-256"}, key, signature, raw),
      "Draft signature does not match this PC");
    return validateTicket(JSON.parse(new TextDecoder().decode(raw)), now);
  }
  function matchPage(ticket, props, location, now) {
    validateTicket(ticket, now);
    const expected = new URL(ticket.url);
    requireValue(location.origin === expected.origin && location.pathname === expected.pathname,
      "Opened page is different from the reviewed event");
    const event = props.event;
    requireValue(event && event.id === ticket.event_id && event.state === "ARSENAL_EVENT_STATE_ACTIVE",
      "Robinhood event changed or closed");
    const matches = Object.values(event.eventContracts || {}).filter(c => c.id === ticket.contract_id);
    requireValue(matches.length === 1, "Exact Robinhood contract not found");
    const c = matches[0];
    requireValue(c.symbol === ticket.ticker && c.eventId === ticket.event_id &&
      c.exchange === "EXCHANGE_SOURCE_KALSHI" && c.multiplier === "1" &&
      c.tradability === "EVENT_CONTRACT_TRADABILITY_TRADABLE" &&
      Math.abs(Number(c.floorStrikeValue) - ticket.target) < 1e-7 &&
      Date.parse(c.openDate) / 1000 === ticket.window_start, "Contract identity or target changed");
    const ends = (event.timeline?.entries || []).filter(e => e.title?.toLowerCase() === "contract resolves");
    requireValue(ends.length === 1 && Date.parse(ends[0].timestamp) / 1000 === ticket.close_time,
      "Contract settlement time changed");
    requireValue(["CF Benchmarks", "BRTI", "sixty seconds", "at least"].every(
      s => (event.longDescription || "").includes(s)), "Unknown settlement rules");
    const q = props.quotes?.[ticket.contract_id];
    requireValue(q && q.instrument_id === ticket.contract_id && q.symbol === ticket.ticker,
      "Current quote does not match the draft");
    for (const field of ["updated_at", "bid_venue_timestamp", "ask_venue_timestamp"]) {
      const age = now - Date.parse(q[field]) / 1000;
      requireValue(Number.isFinite(age) && age >= -2 && age <= 5, "Robinhood page quote is stale");
    }
    const rawBid = q[ticket.side + "_bid_price"], rawAsk = q[ticket.side + "_ask_price"];
    requireValue(rawBid !== null && rawBid !== undefined && rawAsk !== null && rawAsk !== undefined,
      "No current Robinhood quote for this side");
    const bid = Number(rawBid), ask = Number(rawAsk);
    requireValue(Number.isFinite(ask) && bid > 0 && bid <= ask && ask < 1 &&
      ask <= ticket.limit_price + 1e-9, "Robinhood ask exceeds the draft limit");
    return {bid, ask};
  }
  function quantityInput(document) {
    const candidates = [...document.querySelectorAll("input")].filter(input => {
      if (input.disabled || input.readOnly || !["number", "text", ""].includes(input.getAttribute("type") || "")) return false;
      const label = [input.getAttribute("aria-label"), ...[...(input.labels || [])].map(x => x.textContent)]
        .filter(Boolean).map(x => x.trim().toLowerCase());
      const knownRobinhoodField = input.id === "event-order-form-quantity-input";
      return (label.includes("quantity") || knownRobinhoodField) && input.getClientRects().length > 0;
    });
    requireValue(candidates.length === 1, "Quantity field is not uniquely recognized; fill it manually");
    return candidates[0];
  }
  function fillQuantity(document, ticket, props, location, now) {
    matchPage(ticket, props, location, now);
    requireValue(![...document.querySelectorAll('[role="dialog"], dialog')].some(
      dialog => dialog.getClientRects().length > 0), "Close other dialogs before preparing this draft");
    const side = [...document.querySelectorAll("button")].filter(b =>
      b.textContent.trim().toLowerCase() === "buy " + ticket.side);
    requireValue(side.length === 1, "Buy-side control is not uniquely recognized; prepare manually");
    const input = quantityInput(document);
    requireValue(!input.value || Number(input.value) === 0 || Number(input.value) === ticket.quantity,
      "An existing quantity is present; it was not overwritten");
    const setter = Object.getOwnPropertyDescriptor(input.ownerDocument.defaultView.HTMLInputElement.prototype, "value").set;
    setter.call(input, String(ticket.quantity));
    input.dispatchEvent(new input.ownerDocument.defaultView.Event("input", {bubbles: true}));
    input.dispatchEvent(new input.ownerDocument.defaultView.Event("change", {bubbles: true}));
    requireValue(Number(input.value) === ticket.quantity, "Robinhood did not retain the quantity");
    side[0].classList.add("btc15-side-target");
    // Intentionally no click(), submit(), account request, or broker API call.
    return input;
  }
  function fillDraft(document, ticket, props, location, now) {
    fillQuantity(document, ticket, props, location, now);
    const fields = [...document.querySelectorAll("input")].map(input => {
      const labels = [input.getAttribute("aria-label"), ...[...(input.labels || [])].map(n => n.textContent)]
        .filter(Boolean).map(x => x.trim().toLowerCase());
      const text = labels.join(" ");
      const usd = /\busd\b|\bdollars?\b|\$/.test(text);
      const cents = /\bcents?\b|¢/.test(text);
      const valid = labels.some(x => x.startsWith("limit price")) && usd !== cents &&
        !input.disabled && !input.readOnly && ["number", "text", ""].includes(input.getAttribute("type") || "") &&
        input.getClientRects().length > 0;
      return {input, valid, cents};
    }).filter(field => field.valid);
    if (fields.length !== 1) return {quantity: true, limit: false};
    const {input, cents} = fields[0];
    const expectedValue = ticket.limit_price * (cents ? 100 : 1);
    const setter = Object.getOwnPropertyDescriptor(input.ownerDocument.defaultView.HTMLInputElement.prototype, "value").set;
    setter.call(input, expectedValue.toFixed(3));
    input.dispatchEvent(new input.ownerDocument.defaultView.Event("input", {bubbles: true}));
    input.dispatchEvent(new input.ownerDocument.defaultView.Event("change", {bubbles: true}));
    return {quantity: true, limit: Math.abs(Number(input.value) - expectedValue) < 1e-9};
  }
  const api = {validateTicket, verifyEnvelope, matchPage, quantityInput, fillQuantity, fillDraft};
  scope.BTC15 = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(globalThis);
