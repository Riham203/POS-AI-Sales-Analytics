(function () {
  const root = document.getElementById("pos");
  if (!root) return;

  const byId = (id) => document.getElementById(id);
  const cart = new Map();
  const lines = byId("cart-lines");
  const totalNode = byId("cart-total");
  const subtotalNode = byId("cart-subtotal");
  const cashInput = byId("cash-received");
  const cashStatus = byId("cash-status");
  const payment = byId("payment-method");
  const complete = byId("complete-sale");
  const message = byId("checkout-message");
  const cashSection = byId("cash-calculator");
  let totalPaise = 0;
  const inr = (paise) => new Intl.NumberFormat("en-IN", {
    style: "currency", currency: "INR", minimumFractionDigits: 2,
  }).format(paise / 100);
  const itemKey = (kind, id) => `${kind}:${id}`;
  const getCashPaise = () => {
    const value = parseFloat(cashInput?.value || "");
    return Number.isFinite(value) ? Math.max(0, Math.round(value * 100)) : 0;
  };

  function updateCashStatus() {
    if (!cashInput || !cashStatus) return;
    const received = getCashPaise();
    if (totalPaise === 0 && received === 0) {
      cashStatus.className = "cash-status neutral";
      cashStatus.textContent = "Add items to calculate due / change";
      return;
    }
    const due = Math.max(0, totalPaise - received);
    const change = Math.max(0, received - totalPaise);
    if (totalPaise > 0 && received < totalPaise) {
      cashStatus.className = "cash-status due";
      cashStatus.textContent = `Still Due: ${inr(due)}`;
    } else if (received >= totalPaise) {
      cashStatus.className = "cash-status change";
      cashStatus.textContent = `Return Change: ${inr(change)}`;
    }
  }

  function updateSplitStatus() {
    const splitCalculator = byId("split-calculator");
    const upiPortion = byId("upi-portion");
    const splitWarning = byId("split-warning");
    if (!cashInput || !upiPortion || !splitWarning) return;
    const received = getCashPaise();
    const upiDue = Math.max(totalPaise - received, 0);
    if (totalPaise === 0 && received === 0) {
      upiPortion.className = "upi-portion neutral";
      upiPortion.textContent = "Add items to calculate the UPI portion";
    } else if (upiDue === 0) {
      upiPortion.className = "upi-portion covered";
      upiPortion.textContent = `UPI Due: ${inr(0)} · Covered by cash`;
    } else {
      upiPortion.className = "upi-portion due";
      upiPortion.textContent = `UPI Due: ${inr(upiDue)}`;
    }
    splitWarning.hidden = received <= totalPaise;
    if (splitCalculator) splitCalculator.classList.toggle("over-allocated", received > totalPaise);
  }

  function renderCart() {
    if (!lines) return;
    lines.replaceChildren();
    totalPaise = 0;
    let count = 0;
    for (const entry of cart.values()) {
      totalPaise += entry.pricePaise * entry.quantity;
      count += entry.quantity;
      const li = document.createElement("li");
      li.className = "cart-line";
      const name = document.createElement("span");
      name.className = "cart-line-name";
      name.textContent = entry.name;
      const price = document.createElement("span");
      price.className = "cart-line-price";
      price.textContent = inr(entry.pricePaise * entry.quantity);
      const controls = document.createElement("div");
      controls.className = "cart-controls";
      const minus = document.createElement("button");
      minus.type = "button";
      minus.className = "qty-button";
      minus.textContent = "−";
      minus.setAttribute("aria-label", `Remove one ${entry.name}`);
      minus.addEventListener("click", () => changeQuantity(entry.key, -1));
      const quantity = document.createElement("span");
      quantity.className = "qty-value";
      quantity.textContent = String(entry.quantity);
      const plus = document.createElement("button");
      plus.type = "button";
      plus.className = "qty-button";
      plus.textContent = "+";
      plus.setAttribute("aria-label", `Add one ${entry.name}`);
      plus.addEventListener("click", () => changeQuantity(entry.key, 1));
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "remove-line";
      remove.textContent = "Remove";
      remove.addEventListener("click", () => { cart.delete(entry.key); renderCart(); });
      controls.append(minus, quantity, plus, remove);
      li.append(name, price, controls);
      lines.append(li);
    }
    if (count === 0) {
      const empty = document.createElement("li");
      empty.className = "empty-cart";
      empty.textContent = "Tap a menu card to add an item.";
      lines.append(empty);
    }
    totalNode.textContent = inr(totalPaise);
    subtotalNode.textContent = inr(totalPaise);
    if (cashInput && totalPaise === 0) cashInput.value = "";
    updateCashStatus();
    updateCheckout();
  }

  function changeQuantity(key, delta) {
    const entry = cart.get(key);
    if (!entry) return;
    entry.quantity += delta;
    if (entry.quantity <= 0) cart.delete(key);
    renderCart();
  }

  function updateCheckout() {
    if (!complete) return;
    const isCash = payment.value === "CASH";
    const isSplit = payment.value === "SPLIT";
    const receivedPaise = getCashPaise();
    const enoughCash = isCash
      ? totalPaise > 0 && receivedPaise >= totalPaise
      : isSplit
        ? totalPaise > 0 && receivedPaise <= totalPaise
        : true;
    complete.disabled = cart.size === 0 || !enoughCash;
    complete.textContent = isCash
      ? "Complete Cash Sale"
      : isSplit
        ? (totalPaise > 0 && receivedPaise === totalPaise ? "Complete Split Sale" : "Continue to UPI")
        : `Continue to ${payment.value === "UPI" ? "UPI" : "Razorpay"}`;
    if (cashSection) cashSection.hidden = !isCash && !isSplit;
    const cashStatusNode = byId("cash-status");
    const splitCalculator = byId("split-calculator");
    if (cashStatusNode) cashStatusNode.hidden = isSplit;
    if (splitCalculator) splitCalculator.hidden = !isSplit;
    updateSplitStatus();
  }

  document.querySelectorAll(".add-item").forEach((button) => {
    button.addEventListener("click", () => {
      const kind = button.dataset.kind;
      const id = button.dataset.id;
      const key = itemKey(kind, id);
      const existing = cart.get(key);
      if (existing) existing.quantity += 1;
      else cart.set(key, {
        key, kind, id, name: button.dataset.name,
        pricePaise: Number.parseInt(button.dataset.pricePaise, 10), quantity: 1,
      });
      message.textContent = "";
      renderCart();
    });
  });

  byId("clear-cart")?.addEventListener("click", () => { cart.clear(); renderCart(); });
  cashInput?.addEventListener("input", () => { updateCashStatus(); updateCheckout(); });
  cashInput?.addEventListener("change", () => { updateCashStatus(); updateCheckout(); });
  byId("clear-cash")?.addEventListener("click", () => {
    if (!cashInput) return;
    cashInput.value = "0.00";
    updateCashStatus();
    updateCheckout();
    cashInput.focus();
  });
  payment?.addEventListener("change", () => { updateCashStatus(); updateCheckout(); });
  document.querySelectorAll("[data-cash]").forEach((button) => {
    button.addEventListener("click", () => {
      if (!cashInput) return;
      const amountPaise = button.dataset.cash === "exact"
        ? totalPaise
        : getCashPaise() + Number(button.dataset.cash) * 100;
      cashInput.value = (amountPaise / 100).toFixed(2);
      updateCashStatus();
      updateCheckout();
    });
  });

  document.querySelectorAll(".category-tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      document.querySelectorAll(".category-tab").forEach((node) => node.classList.toggle("active", node === tab));
      filterMenu();
    });
  });
  byId("menu-search")?.addEventListener("input", filterMenu);

  function filterMenu() {
    const category = document.querySelector(".category-tab.active")?.dataset.category || "all";
    const term = (byId("menu-search")?.value || "").trim().toLocaleLowerCase();
    let visible = 0;
    document.querySelectorAll(".menu-card").forEach((card) => {
      const categoryMatch = category === "all" || card.dataset.category === category;
      const searchMatch = !term || card.dataset.search.includes(term);
      card.hidden = !(categoryMatch && searchMatch);
      if (!card.hidden) visible += 1;
    });
    const empty = byId("empty-menu");
    if (empty) empty.hidden = visible > 0;
  }

  complete?.addEventListener("click", async () => {
    if (complete.disabled) return;
    complete.disabled = true;
    message.textContent = "Saving order…";
    const method = payment.value;
    const hasCashPortion = method === "CASH" || method === "SPLIT";
    const cashReceived = hasCashPortion ? getCashPaise() : null;
    const changeDue = method === "CASH" ? Math.max(0, cashReceived - totalPaise) : method === "SPLIT" ? 0 : null;
    const orderNotes = method === "CASH" || method === "SPLIT"
      ? `cash_received_paise=${cashReceived};change_due_paise=${changeDue}`
      : "";
    const items = [...cart.values()].map((entry) => ({
      menu_item_id: entry.kind === "item" ? Number(entry.id) : null,
      combo_item_id: entry.kind === "combo" ? Number(entry.id) : null,
      quantity: entry.quantity,
    }));
    try {
      const response = await fetch(root.dataset.orderUrl, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "Accept": "application/json",
          "X-CSRFToken": document.querySelector('meta[name="csrf-token"]').content,
        },
        body: JSON.stringify({
          idempotency_key: (window.crypto?.randomUUID?.() || `${Date.now()}-${Math.random().toString(16).slice(2)}`),
          payment_method: method,
          cash_received_paise: method === "CASH" || method === "SPLIT" ? cashReceived : null,
          customer_name: byId("customer-name").value,
          notes: orderNotes,
          items,
        }),
      });
      const payload = await response.json();
      if (!response.ok) throw new Error(payload.message || "Could not save the order.");
      if (payload.paid && payload.receipt_url) {
        window.location.assign(payload.receipt_url);
      } else if (payload.order_id) {
        window.location.assign(`${root.dataset.paymentUrl}${payload.order_id}`);
      } else {
        throw new Error("Order saved, but its payment status could not be confirmed.");
      }
    } catch (error) {
      message.textContent = error.message || "Connection problem. Please try again.";
      updateCheckout();
    }
  });

  renderCart();
  filterMenu();
})();
