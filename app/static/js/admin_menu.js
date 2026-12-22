(function () {
  const addDialog = document.getElementById("add-catalog-dialog");
  const addForm = document.getElementById("add-catalog-form");
  const kindSelect = document.getElementById("catalog-kind");
  const addButton = document.getElementById("save-catalog-entry");

  const configureEntryType = () => {
    if (!addForm || !kindSelect) return;
    const kind = kindSelect.value;
    addForm.querySelectorAll("[data-entry-fields]").forEach((fieldset) => {
      const selected = fieldset.dataset.entryFields === kind;
      fieldset.hidden = !selected;
      fieldset.disabled = !selected;
    });
    const labels = { item: "Save menu item", category: "Add category", combo: "Add combo" };
    if (addButton) addButton.textContent = labels[kind] || "Save entry";
    const name = addForm.querySelector('[name="name"]');
    if (name) name.maxLength = kind === "category" ? 80 : 120;
    const active = addForm.querySelector(`[data-entry-fields="${kind}"] [name="is_active"]`);
    const price = addForm.querySelector(`[data-entry-fields="${kind}"] [name="price_rupees"]`);
    if (price) price.required = Boolean(active?.checked);
    const components = addForm.querySelector('[data-entry-fields="combo"] [name="component_ids"]');
    if (components) components.required = kind === "combo";
  };

  document.getElementById("open-add-catalog")?.addEventListener("click", () => {
    configureEntryType();
    addDialog?.showModal();
  });
  document.getElementById("close-add-catalog")?.addEventListener("click", () => addDialog?.close());
  kindSelect?.addEventListener("change", configureEntryType);
  addForm?.querySelectorAll('[data-entry-fields] [name="is_active"]').forEach((checkbox) => {
    checkbox.addEventListener("change", configureEntryType);
  });
  addDialog?.addEventListener("click", (event) => {
    if (event.target === addDialog) addDialog.close();
  });

  const dialog = document.getElementById("menu-edit-dialog");
  const form = document.getElementById("menu-edit-form");
  if (dialog && form) {
    const name = document.getElementById("edit-name");
    const category = document.getElementById("edit-category");
    const price = document.getElementById("edit-price");
    const active = document.getElementById("edit-active");
    const available = document.getElementById("edit-available");
    const save = document.getElementById("save-item");

    document.querySelectorAll(".edit-menu-item").forEach((button) => {
      button.addEventListener("click", () => {
        form.action = button.dataset.url;
        name.value = button.dataset.name;
        category.value = button.dataset.category;
        price.value = button.dataset.price;
        active.checked = button.dataset.active === "1";
        available.checked = button.dataset.available === "1";
        const shouldActivate = button.dataset.needsPrice === "1" && button.dataset.active !== "1";
        price.required = shouldActivate;
        save.textContent = shouldActivate ? "Set Price & Activate" : "Save changes";
        save.classList.toggle("button-primary", shouldActivate);
        save.classList.toggle("button-secondary", !shouldActivate);
        save.removeAttribute("name");
        save.removeAttribute("value");
        if (shouldActivate) {
          save.name = "activate";
          save.value = "1";
          document.getElementById("menu-dialog-title").textContent = "Set price and activate";
        } else {
          document.getElementById("menu-dialog-title").textContent = "Edit menu item";
        }
        dialog.showModal();
        name.focus();
      });
    });

    document.getElementById("cancel-edit")?.addEventListener("click", () => dialog.close());
    dialog.addEventListener("click", (event) => {
      if (event.target === dialog) dialog.close();
    });
  }

  document.querySelectorAll("[data-combo-editor]").forEach((editor) => {
    const chips = editor.querySelector("[data-component-chips]");
    const inputs = editor.querySelector("[data-component-inputs]");
    const select = editor.querySelector("[data-add-component]");
    const addButton = editor.querySelector("[data-add-component-button]");
    const emptyHint = editor.querySelector("[data-component-empty]");
    if (!chips || !inputs || !select || !addButton) return;

    const syncEmptyState = () => {
      const hasItems = chips.querySelectorAll("[data-component-chip]").length > 0;
      if (emptyHint) emptyHint.hidden = hasItems;
    };

    const addComponent = () => {
      const id = select.value;
      const option = select.selectedOptions[0];
      if (!id || !option || option.disabled) return;

      const chip = document.createElement("span");
      chip.className = "combo-component-chip";
      chip.dataset.componentChip = "";
      chip.dataset.itemId = id;
      const label = document.createElement("span");
      label.textContent = option.dataset.itemName || option.textContent.trim();
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "combo-component-remove";
      remove.dataset.removeComponent = "";
      remove.setAttribute("aria-label", `Remove ${label.textContent}`);
      remove.textContent = "×";
      chip.append(label, remove);
      chips.append(chip);

      const input = document.createElement("input");
      input.type = "hidden";
      input.name = "component_ids";
      input.value = id;
      input.dataset.componentInput = "";
      inputs.append(input);
      option.disabled = true;
      select.value = "";
      syncEmptyState();
    };

    addButton.addEventListener("click", addComponent);
    select.addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        addComponent();
      }
    });
    chips.addEventListener("click", (event) => {
      const remove = event.target.closest("[data-remove-component]");
      if (!remove) return;
      const chip = remove.closest("[data-component-chip]");
      if (!chip) return;
      const id = chip.dataset.itemId;
      inputs.querySelectorAll("[data-component-input]").forEach((input) => {
        if (input.value === id) input.remove();
      });
      const option = Array.from(select.options).find((entry) => entry.value === id);
      if (option) option.disabled = false;
      chip.remove();
      syncEmptyState();
    });
    editor.addEventListener("submit", (event) => {
      if (!chips.querySelector("[data-component-chip]")) {
        event.preventDefault();
        if (emptyHint) emptyHint.hidden = false;
        select.focus();
      }
    });
  });

  document.querySelectorAll("[data-combo-target]").forEach((button) => {
    button.addEventListener("click", () => {
      document.getElementById(button.dataset.comboTarget)?.showModal();
    });
  });
  document.querySelectorAll("[data-combo-dialog]").forEach((dialog) => {
    dialog.querySelectorAll("[data-close-combo-dialog]").forEach((button) => {
      button.addEventListener("click", () => dialog.close());
    });
    dialog.addEventListener("click", (event) => {
      if (event.target === dialog) dialog.close();
    });
  });

})();
