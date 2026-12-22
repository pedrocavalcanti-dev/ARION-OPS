/* Claro PBroker operational panel vanilla JS (selection, batch confirmation, controlled polling) */
(() => {
  const selectAll = document.querySelector("[data-pbroker-select-all]");
  const rowChecks = () => Array.from(document.querySelectorAll("[data-pbroker-row-check]"));
  const countEl = document.querySelector("[data-pbroker-selected-count]");
  const batchForm = document.querySelector("[data-pbroker-batch-form]");
  const batchActionSelect = document.querySelector("[data-pbroker-batch-select]");
  const batchSubmit = document.querySelector("[data-pbroker-batch-submit]");

  function updateSelectionState() {
    const checks = rowChecks();
    const checked = checks.filter((cb) => cb.checked);
    if (countEl) countEl.textContent = String(checked.length);
    if (selectAll && checks.length) {
      selectAll.checked = checked.length === checks.length;
      selectAll.indeterminate = checked.length > 0 && checked.length < checks.length;
    }
    if (batchSubmit) {
      batchSubmit.disabled = checked.length === 0;
    }
  }

  if (selectAll) {
    selectAll.addEventListener("change", () => {
      rowChecks().forEach((cb) => {
        cb.checked = selectAll.checked;
      });
      updateSelectionState();
    });
  }

  document.addEventListener("change", (event) => {
    if (event.target && event.target.matches("[data-pbroker-row-check]")) {
      updateSelectionState();
    }
  });

  if (batchForm) {
    batchForm.addEventListener("submit", (event) => {
      const count = rowChecks().filter((cb) => cb.checked).length;
      if (!count) {
        event.preventDefault();
        return;
      }
      const action = batchActionSelect ? batchActionSelect.value : "";
      if (action === "approve_send") {
        const confirmed = window.confirm(
          `Confirmar aprovação e envio de solicitação para ${count} REC(s) selecionada(s)?`
        );
        if (!confirmed) event.preventDefault();
      }
    });
  }

  // Controlled lightweight polling (30s) updating KPI counters without resetting user selection
  const pollRoot = document.querySelector("[data-pbroker-summary-url]");
  const pollToggle = document.querySelector("[data-pbroker-poll-toggle]");
  const pollStamp = document.querySelector("[data-pbroker-poll-stamp]");
  let pollEnabled = true;
  let pollTimer = null;

  async function refreshSummary() {
    if (!pollRoot || !pollEnabled || document.hidden) return;
    const url = pollRoot.getAttribute("data-pbroker-summary-url");
    if (!url) return;
    try {
      const response = await fetch(url, { credentials: "same-origin", headers: { Accept: "application/json" } });
      if (!response.ok) return;
      const data = await response.json();
      if (data && data.kpis) {
        Object.entries(data.kpis).forEach(([key, val]) => {
          const target = document.querySelector(`[data-pbroker-kpi="${key}"]`);
          if (target) target.textContent = String(val ?? 0);
        });
      }
      if (pollStamp && data.server_time) {
        pollStamp.textContent = `Atualizado às ${data.server_time}`;
      }
    } catch (_err) {
      // Silent retry on next controlled cycle
    }
  }

  if (pollToggle) {
    pollToggle.addEventListener("click", () => {
      pollEnabled = !pollEnabled;
      pollToggle.setAttribute("aria-pressed", String(pollEnabled));
      pollToggle.textContent = pollEnabled ? "Auto-atualização: ativa" : "Auto-atualização: pausada";
    });
  }

  if (pollRoot) {
    pollTimer = window.setInterval(refreshSummary, 30000);
    window.addEventListener("beforeunload", () => {
      if (pollTimer) window.clearInterval(pollTimer);
    });
  }

  updateSelectionState();
})();
