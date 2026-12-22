(function () {
  const form = document.getElementById("analytics-ask-form");
  const thread = document.getElementById("analytics-chat-thread");
  const question = document.getElementById("analytics-question");
  const csrf = form?.querySelector('[name="csrf_token"]')?.value || "";
  if (!form || !thread || !question) return;

  const inr = (paise) => `₹${(Number(paise || 0) / 100).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  const appendText = (parent, tag, text, className) => {
    const element = document.createElement(tag);
    element.textContent = text;
    if (className) element.className = className;
    parent.append(element);
    return element;
  };
  const scrollToLatest = () => { thread.scrollTop = thread.scrollHeight; };
  const assistantBubble = () => {
    const bubble = document.createElement("article");
    bubble.className = "chat-message assistant-message";
    appendText(bubble, "span", "Phoenix", "chat-speaker");
    thread.append(bubble);
    return bubble;
  };

  const addStructuredRows = (bubble, tableData) => {
    if (!tableData?.columns?.length || !tableData.rows?.length) return;
    const list = document.createElement("ul");
    list.className = "chat-result-list";
    tableData.rows.forEach((row) => {
      const li = document.createElement("li");
      const links = [];
      const parts = row.map((cell, index) => {
        const column = tableData.columns[index] || "";
        if (cell === null || cell === undefined || cell === "") return `${column}: —`;
        if (typeof cell === "string" && cell.startsWith("https://www.google.com/maps")) {
          links.push(cell);
          return `${column}: available`;
        }
        if (column.includes("(₹)") || column.includes("paise")) return `${column.replace(" (paise)", "")}: ${inr(cell)}`;
        if (column.includes("Share (%)")) return `${column.replace(" (%)", "")}: ${cell}%`;
        return `${column}: ${cell}`;
      });
      li.textContent = parts.join(" · ");
      links.forEach((url) => {
        const link = document.createElement("a");
        link.href = url;
        link.target = "_blank";
        link.rel = "noopener";
        link.textContent = "Open map";
        li.append(" · ", link);
      });
      list.append(li);
    });
    bubble.append(list);
    if (tableData.menu_url) {
      const link = document.createElement("a");
      link.href = tableData.menu_url;
      link.textContent = "Review menu hygiene";
      bubble.append(link);
    }
  };

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const message = question.value.trim();
    if (!message) return;
    const userBubble = document.createElement("article");
    userBubble.className = "chat-message user-message";
    appendText(userBubble, "span", "You", "chat-speaker");
    appendText(userBubble, "p", message);
    thread.append(userBubble);
    question.value = "";

    const responseBubble = assistantBubble();
    appendText(responseBubble, "p", "Checking verified sales records…", "muted");
    const send = form.querySelector('button[type="submit"]');
    if (send) { send.disabled = true; send.textContent = "Sending…"; }
    scrollToLatest();
    try {
      const response = await fetch(form.action, {
        method: "POST",
        headers: { "Content-Type": "application/json", "Accept": "application/json", "X-CSRFToken": csrf },
        body: JSON.stringify({ question: message }),
        credentials: "same-origin",
      });
      const payload = await response.json();
      if (!response.ok) throw new Error(payload.error || "Analytics request failed.");
      responseBubble.replaceChildren();
      appendText(responseBubble, "span", "Phoenix", "chat-speaker");
      appendText(responseBubble, "p", payload.answer || "No answer returned.");
      addStructuredRows(responseBubble, payload.table);
    } catch (error) {
      responseBubble.replaceChildren();
      appendText(responseBubble, "span", "Phoenix", "chat-speaker");
      appendText(responseBubble, "p", error.message || "Could not load analytics.", "analytics-error");
    } finally {
      if (send) { send.disabled = false; send.textContent = "Send"; }
      question.focus();
      scrollToLatest();
    }
  });

  document.querySelectorAll("[data-prompt]").forEach((chip) => {
    chip.addEventListener("click", () => {
      question.value = chip.dataset.prompt || "";
      form.requestSubmit();
    });
  });
})();
