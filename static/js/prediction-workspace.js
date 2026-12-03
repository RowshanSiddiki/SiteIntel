(() => {
  const root = document.querySelector("#project-workspace");
  const workspace = document.querySelector("#prediction-workspace");
  if (!root || !workspace) return;
  const projectId = root.dataset.projectId;
  const token = document.querySelector('meta[name="csrf-token"]')?.content || "";
  const form = workspace.querySelector("#prediction-form");
  const selector = workspace.querySelector("#prediction-report-selector");
  const viewer = workspace.querySelector("#prediction-report-viewer");
  const download = workspace.querySelector("#prediction-report-download");
  const reportMessage = workspace.querySelector("#prediction-report-message");
  const error = workspace.querySelector("#prediction-workspace-error");
  const run = workspace.querySelector("#run-ml-predictions");
  const cards = [...workspace.querySelectorAll("[data-model]")];
  const extractedStatus = workspace.querySelector("#extracted-ml-status");
  const extractedGroups = workspace.querySelector("#extracted-ml-groups");
  const extractedFields = [
    ["Construction Delay Risk", [
      ["Weather_Risk", "Weather risk"], ["Supplier_Delay", "Supplier delay"],
      ["Material_Availability", "Material availability"], ["Equipment_Availability", "Equipment availability"],
    ]],
    ["Concrete Strength", [
      ["age", "Concrete age (days)"], ["slag", "Slag (kg/m³)"],
      ["water", "Water (kg/m³)"], ["cement", "Cement (kg/m³)"],
    ]],
    ["Cement Demand", [
      ["rain_mm", "Rainfall (mm)"], ["avg_temp_c", "Average temperature (°C)"],
      ["planned_pour_tonnes", "Planned pour (tonnes)"], ["site_rolling_mean_30", "30-day site demand average (tonnes)"],
    ]],
  ];
  let selected = null;
  let editable = false;
  let generation = 0;
  let busy = false;

  const api = async (url, options = {}) => {
    const headers = new Headers(options.headers || {});
    headers.set("X-CSRFToken", token);
    const response = await fetch(url, { ...options, headers, credentials: "same-origin" });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(body.error?.message || `Request failed (HTTP ${response.status}).`);
    return body;
  };
  const endpoint = (id, model) => `/api/projects/${projectId}/reports/${id}/prediction-workspace/${model}`;
  const showError = (message) => { error.textContent = message; error.hidden = !message; };
  const controls = (card) => [...card.querySelectorAll("input, select")];
  const setDisabled = () => {
    for (const card of cards) for (const input of controls(card)) input.disabled = busy || !selected || !editable;
    run.disabled = busy || !selected || !editable;
    selector.disabled = busy || selector.options.length === 0;
  };
  const resultText = (prediction) => {
    const result = prediction.result;
    if (prediction.model_key === "delay_risk") return `${result.delay_risk} · ${(result.delay_probability * 100).toFixed(1)}%`;
    if (prediction.model_key === "concrete_strength") return `${result.compressive_strength_mpa.toFixed(2)} MPa`;
    return `${result.predicted_consumption_tonnes.toFixed(2)} tonnes`;
  };
  const resetCard = (card) => {
    for (const input of controls(card)) {
      input.value = "";
      input.removeAttribute("aria-invalid");
      card.querySelector(`[data-source-for="${input.name}"]`).textContent = "";
    }
    card.querySelector(".prediction-feedback").textContent = "";
    card.querySelector("output").textContent = "";
  };
  const fillCard = (card, data) => {
    const prediction = data.prediction;
    for (const input of controls(card)) {
      const field = prediction?.inputs[input.name] || data.inputs[input.name];
      if (!field) continue;
      input.value = field.value;
      card.querySelector(`[data-source-for="${input.name}"]`).textContent =
        field.source === "manual" ? "Previously entered" : "Verified report data";
    }
    if (prediction?.status === "complete") card.querySelector("output").textContent = resultText(prediction);
    else if (data.automatic_prediction) {
      const auto = data.automatic_prediction;
      const unverified = Object.values(auto.inputs).some((item) => item.trust !== "verified");
      card.querySelector("output").textContent = `${resultText(auto)} (automatic${unverified ? ", unreviewed sources" : ""})`;
    }
  };
  const loadExtractedInputs = async (report, requestId) => {
    extractedGroups.replaceChildren();
    extractedStatus.textContent = report ? "Loading report observations…" : "No report selected.";
    if (!report) return;
    try {
      const data = await api(`/api/reports/projects/${projectId}/builder/reports/${report.id}/extracted-ml-inputs`);
      if (requestId !== generation) return;
      extractedStatus.textContent = `Report ${data.reporting_date} · Version ${data.version}. Saved OCR and reviewed values are shown as recorded; check units and source dates.`;
      for (const [title, fields] of extractedFields) {
        const group = document.createElement("section");
        group.className = "extracted-ml-group";
        const heading = document.createElement("h4");
        heading.textContent = title;
        const list = document.createElement("dl");
        for (const [name, label] of fields) {
          const row = document.createElement("div");
          row.className = "extracted-ml-row";
          const term = document.createElement("dt");
          term.textContent = label;
          row.append(term);
          const observations = data.observations[name] || [];
          if (!observations.length) {
            const value = document.createElement("dd");
            value.textContent = "Not found";
            row.append(value);
          }
          for (const observation of observations) {
            const value = document.createElement("dd");
            value.textContent = observation.value;
            const details = document.createElement("small");
            const trust = observation.trust === "verified" ? "Verified" : "Unverified OCR";
            const sources = observation.sources.map((source) =>
              `${source.name}${source.dates.length ? ` (${source.dates.join(", ")})` : ""}`
            ).join("; ");
            details.textContent = `${trust} · Recorded as: ${observation.label}${sources ? ` · ${sources}` : ""}`;
            value.append(details);
            row.append(value);
          }
          list.append(row);
        }
        group.append(heading, list);
        extractedGroups.append(group);
      }
    } catch (failure) {
      if (requestId !== generation) return;
      extractedStatus.textContent = `Could not load extracted observations: ${failure.message}`;
    }
  };
  const loadReport = async (report) => {
    const requestId = ++generation;
    selected = report;
    loadExtractedInputs(report, requestId);
    editable = false;
    showError("");
    for (const card of cards) resetCard(card);
    viewer.hidden = !report;
    download.hidden = !report;
    if (!report) {
      viewer.removeAttribute("src");
      reportMessage.textContent = "No generated reports yet.";
      setDisabled();
      return;
    }
    viewer.src = `${report.download_url}?inline=1`;
    download.href = report.download_url;
    reportMessage.textContent = "Loading report inputs…";
    setDisabled();
    try {
      const data = await Promise.all(cards.map((card) => api(endpoint(report.id, card.dataset.model))));
      if (requestId !== generation) return;
      editable = data.every((item) => item.editable);
      cards.forEach((card, index) => fillCard(card, data[index]));
      reportMessage.textContent = editable ? "" : "Only project editors can run predictions.";
      setDisabled();
    } catch (failure) {
      if (requestId !== generation) return;
      reportMessage.textContent = "Could not load report inputs.";
      showError(failure.message);
      setDisabled();
    }
  };
  for (const card of cards) {
    card.addEventListener("input", (event) => {
      if (!event.target.matches("input, select")) return;
      event.target.removeAttribute("aria-invalid");
      card.querySelector(`[data-source-for="${event.target.name}"]`).textContent = "Your entry";
      card.querySelector("output").textContent = "";
      card.querySelector(".prediction-feedback").textContent = "";
    });
  }
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!selected || !editable || busy) return;
    busy = true;
    setDisabled();
    showError("");
    await Promise.all(cards.map(async (card) => {
      const feedback = card.querySelector(".prediction-feedback");
      const output = card.querySelector("output");
      const values = {};
      const invalid = [];
      for (const input of controls(card)) {
        const label = input.closest("label").childNodes[0].textContent.trim();
        const empty = input.value.trim() === "";
        const number = input.type === "number" ? Number(input.value) : input.value;
        const bad = empty || (input.type === "number" && (!Number.isFinite(number) || (input.min !== "" && number < Number(input.min))));
        input.setAttribute("aria-invalid", bad ? "true" : "false");
        if (bad) invalid.push(label);
        else values[input.name] = number;
      }
      output.textContent = "";
      if (invalid.length) {
        feedback.textContent = `Enter valid values for: ${invalid.join(", ")}.`;
        return;
      }
      feedback.textContent = "Running…";
      try {
        const data = await api(endpoint(selected.id, card.dataset.model), {
          method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(values),
        });
        output.textContent = resultText(data.prediction);
        feedback.textContent = "";
      } catch (failure) { feedback.textContent = failure.message; }
    }));
    busy = false;
    setDisabled();
  });
  (async () => {
    try {
      const data = await api(`/api/reports/projects/${projectId}/builder/reports`);
      data.reports.sort((a, b) => b.id - a.id);
      selector.replaceChildren();
      for (const report of data.reports) {
        const option = new Option(`${report.reporting_date} · Version ${report.version}`, report.id);
        selector.add(option);
      }
      selector.addEventListener("change", () => loadReport(data.reports.find((report) => String(report.id) === selector.value)));
      await loadReport(data.reports[0] || null);
    } catch (failure) {
      selector.replaceChildren(new Option("Reports unavailable", ""));
      reportMessage.textContent = "Could not load reports.";
      showError(failure.message);
    }
  })();
})();
