/* Claro PBroker Configuration tab vanilla JS (dynamic email transport visibility) */
(() => {
  const form = document.querySelector("[data-pbroker-config-form]");
  if (!form) return;

  const providerSelect = form.querySelector('[name="email_provider"]');
  const customSmtpBox = form.querySelector("[data-pbroker-smtp-custom]");
  const brevoSmtpBox = form.querySelector("[data-pbroker-brevo-smtp]");
  const simulatedBox = form.querySelector("[data-pbroker-simulated-email]");

  const syncTransport = () => {
    const mode = providerSelect ? providerSelect.value : "brevo_smtp";
    if (customSmtpBox) customSmtpBox.hidden = mode !== "smtp_custom";
    if (brevoSmtpBox) brevoSmtpBox.hidden = mode !== "brevo_smtp";
    if (simulatedBox) simulatedBox.hidden = mode !== "simulated";
  };

  if (providerSelect) {
    providerSelect.addEventListener("change", syncTransport);
  }
  syncTransport();

  const errorSummary = form.querySelector("[data-pbroker-error-summary]");
  if (errorSummary && typeof errorSummary.scrollIntoView === "function") {
    errorSummary.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }
})();
