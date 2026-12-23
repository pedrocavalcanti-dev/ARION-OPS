(() => {
  const form = document.querySelector("[data-brevo-form]");
  if (!form) return;

  const methodField = form.querySelector('[name="send_method"]');
  const tabs = [...form.querySelectorAll("[data-brevo-method]")];
  const panels = [...form.querySelectorAll("[data-brevo-panel]")];
  const unsavedHint = form.querySelector("[data-brevo-unsaved]");
  const credentialInputs = [
    form.querySelector('[name="smtp_login"]'),
    form.querySelector('[name="smtp_key"]'),
    form.querySelector('[name="api_key"]'),
  ].filter(Boolean);

  const activate = (method) => {
    if (!methodField || !["smtp", "api_rest"].includes(method)) return;
    methodField.value = method;
    tabs.forEach((tab) => {
      const selected = tab.dataset.brevoMethod === method;
      tab.setAttribute("aria-selected", String(selected));
      tab.tabIndex = selected ? 0 : -1;
    });
    panels.forEach((panel) => {
      panel.hidden = panel.dataset.brevoPanel !== method;
    });
  };

  tabs.forEach((tab) => tab.addEventListener("click", () => activate(tab.dataset.brevoMethod)));

  const panelWithError = panels.find((panel) => panel.querySelector("ul.errorlist"));
  const initial = panelWithError?.dataset.brevoPanel
    || methodField?.value
    || tabs.find((tab) => tab.getAttribute("aria-selected") === "true")?.dataset.brevoMethod;
  activate(initial || "smtp");

  const markUnsaved = () => {
    if (unsavedHint) unsavedHint.hidden = false;
  };
  credentialInputs.forEach((input) => input.addEventListener("input", markUnsaved));

  const errorSummary = form.querySelector("[data-brevo-error-summary]");
  if (errorSummary && typeof errorSummary.scrollIntoView === "function") {
    errorSummary.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }
})();
