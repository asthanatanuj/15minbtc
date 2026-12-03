(async function () {
  "use strict";
  if (!location.hash.startsWith("#btc15=")) return;
  const token = location.hash.slice(7);
  const box = document.createElement("section");
  box.id = "btc15-review-box";
  box.setAttribute("aria-label", "BTC15 manual trade review");
  const title = document.createElement("strong");
  title.textContent = "BTC15 · Review in Robinhood";
  const details = document.createElement("p");
  const status = document.createElement("p");
  const countdown = document.createElement("p");
  const button = document.createElement("button");
  button.textContent = "Prepare recognized fields";
  button.disabled = true;
  const close = document.createElement("button");
  close.textContent = "Close helper";
  close.addEventListener("click", () => box.remove());
  box.append(title, details, status, countdown, button, close);
  document.body.append(box);
  let ticket;
  function props() {
    const node = document.getElementById("__NEXT_DATA__");
    if (!node) throw new Error("Page data unavailable; prepare the draft manually");
    return JSON.parse(node.textContent).props.pageProps;
  }
  function fill() {
    try {
      const result = BTC15.fillDraft(document, ticket, props(), location, Date.now() / 1000);
      status.textContent = result.limit
        ? "Quantity and limit price filled. Choose the highlighted side, verify all terms and fees, then confirm in Robinhood yourself."
        : `Quantity filled. Set a limit price at or below $${ticket.limit_price.toFixed(3)}, choose the highlighted side, verify fees and confirm in Robinhood yourself.`;
    } catch (error) {
      status.textContent = String(error.message);
    }
  }
  try {
    ticket = await BTC15.verifyEnvelope(token, globalThis.BTC15_PUBLIC_KEY, Date.now() / 1000);
    BTC15.matchPage(ticket, props(), location, Date.now() / 1000);
    history.replaceState(history.state, "", location.pathname + location.search);
    details.textContent = `${ticket.side.toUpperCase()} · ${ticket.quantity} contracts · limit $${ticket.limit_price.toFixed(3)} · target $${ticket.target.toFixed(2)} · estimated total $${ticket.estimated_total.toFixed(2)}. Probability estimate ${(ticket.confidence * 100).toFixed(1)}%.`;
    button.disabled = false;
    button.addEventListener("click", fill);
    fill();
    const timer = setInterval(() => {
      const left = ticket.expires_at - Date.now() / 1000;
      countdown.textContent = left > 0 ? `Draft expires in ${Math.ceil(left)} seconds. No order has been placed.` : "Draft expired. Do not use these terms; wait for a new signal.";
      if (left <= 0 || !box.isConnected) {
        button.disabled = true;
        document.querySelectorAll(".btc15-side-target").forEach(node => node.classList.remove("btc15-side-target"));
        clearInterval(timer);
      }
    }, 250);
  } catch (error) {
    status.textContent = `Draft blocked: ${error.message}. No fields were changed and no order was placed.`;
  }
})();
