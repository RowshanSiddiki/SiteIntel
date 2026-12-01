// Project workspace controller. Each workspace page renders a subset of the
// elements below, so every lookup is optional and guarded.
(() => {
  const root = document.querySelector("#project-workspace");
  if (!root) return;
  const $ = (selector) => document.querySelector(selector);
  const token = $('meta[name="csrf-token"]')?.content || "";
  const projectId = root.dataset.projectId;
  const form = $("#report-upload-form");
  const fileInput = $("#report-image");
  const previewWrap = $("#report-preview-wrap");
  const preview = $("#report-preview");
  const pdfPreview = $("#report-pdf-preview");
  const uploadButton = $("#extract-report-button");
  const loading = $("#extract-report-loading");
  const error = $("#report-error");
  const workspaceError = $("#workspace-error");
  const results = $("#report-results");
  const reviewForm = $("#review-form");
  const predictionsBox = $("#workspace-predictions");
  const runPredictions = $("#run-project-predictions");
  const reportList = $("#report-list");
  const historyBox = $("#history-content");
  const overviewReports = $("#overview-reports");
  const overviewPredictions = $("#overview-predictions");
  let project = null;
  let report = null;
  let previewUrl = null;
  let generation = 0;
  let uploadId = null;

  const api = async (url, options = {}) => {
    const headers = new Headers(options.headers || {});
    headers.set("X-CSRFToken", token);
    const response = await fetch(url, { ...options, headers, credentials: "same-origin" });
    const body = await response.text();
    let data = {};
    try { data = body ? JSON.parse(body) : {}; } catch { /* Non-JSON server errors use the status below. */ }
    if (!response.ok) {
      throw new Error(data?.error?.message || `Could not load project data (HTTP ${response.status}).`);
    }
    return data;
  };
  const json = (value) => ({ method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(value) });
  const message = (element, value) => {
    if (!element) return;
    element.textContent = value;
    element.hidden = !value;
  };
  const text = (parent, tag, value, className = "") => {
    const element = document.createElement(tag);
    element.textContent = value;
    if (className) element.className = className;
    parent.append(element);
    return element;
  };
  const renderLoadError = (element, retry) => {
    if (!element) return;
    element.replaceChildren();
    text(element, "p", "Could not load this section.", "empty-copy");
    const button = text(element, "button", "Retry", "text-button");
    button.type = "button";
    button.addEventListener("click", retry, { once: true });
  };
  const date = (value) => value ? value.slice(0, 10) : "";
  const displayPreview = (url, isPdf) => {
    if (!previewWrap) return;
    previewWrap.hidden = false;
    preview.hidden = isPdf;
    pdfPreview.hidden = !isPdf;
    if (isPdf) { pdfPreview.src = url; preview.removeAttribute("src"); }
    else { preview.src = url; pdfPreview.removeAttribute("src"); }
  };

  const hideReview = () => {
    report = null;
    if (results) results.hidden = true;
    if (previewWrap) previewWrap.hidden = true;
  };

  const renderReview = (data) => {
    // Review applies only until the report is confirmed.
    if (!results || data.reviewed) { hideReview(); return; }
    report = data;
    const container = $("#extracted-information");
    container.replaceChildren();
    $("#original-extracted-text").textContent = data.extracted_text;
    $("#ocr-empty-message").hidden = Object.keys(data.fields).length > 0;
    $("#review-status").textContent = "Needs review";
    $("#confirm-report").hidden = !data.editable;
    $("#review-message").textContent = data.editable ? "" : "Only a project owner or editor can confirm information.";
    for (const [label, value] of Object.entries(data.fields)) {
      const wrapper = document.createElement("label");
      wrapper.textContent = label;
      const input = document.createElement("input");
      input.type = "text";
      input.name = label;
      input.value = value;
      input.maxLength = 2000;
      input.readOnly = !data.editable;
      wrapper.append(input);
      container.append(wrapper);
    }
    displayPreview(`/api/reports/documents/${data.document_id}/file`, data.content_type === "application/pdf");
    results.hidden = false;
  };

  const openReport = async (id) => {
    message(error, "");
    try {
      const data = await api(`/api/reports/documents/${id}`);
      if (!project || !project.documents.some((item) => item.id === id)) return;
      renderReview(data);
      if (!data.reviewed) results?.scrollIntoView({ behavior: "smooth", block: "start" });
    } catch (failure) { message(error, failure.message); }
  };

  const resultText = (item) => {
    if (item.model_key === "cement_demand") return `${item.result.predicted_consumption_tonnes.toFixed(2)} tonnes`;
    if (item.model_key === "concrete_strength") return `${item.result.compressive_strength_mpa.toFixed(2)} MPa`;
    return `${item.result.delay_risk} · ${(item.result.delay_probability * 100).toFixed(1)}%`;
  };
  const inputList = (item) => {
    const list = document.createElement("ul");
    for (const field of Object.values(item.inputs)) {
      text(list, "li", `${field.label}: ${field.value}${field.unit ? ` ${field.unit}` : ""} (${field.source === "ocr" ? "from report" : "entered by you"})`);
    }
    return list;
  };

  const SVG = "http://www.w3.org/2000/svg";
  const ICONS = {
    check: '<path d="M20 6 9 17l-5-5"/>',
    upload: '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><path d="m17 8-5-5-5 5"/><path d="M12 3v12"/>',
    chart: '<path d="M3 3v18h18"/><path d="m19 9-5 5-4-4-3 3"/>',
    dot: '<circle cx="12" cy="12" r="3"/>',
    doc: '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6"/>',
    clock: '<circle cx="12" cy="12" r="10"/><path d="M12 6v6l4 2"/>',
    error: '<circle cx="12" cy="12" r="10"/><path d="M12 7v6"/><path d="M12 17h.01"/>',
    flag: '<path d="M4 15s1-1 4-1 5 2 8 2 4-1 4-1V3s-1 1-4 1-5-2-8-2-4 1-4 1z"/><path d="M4 22v-7"/>',
    strength: '<path d="M6 4v16M18 4v16M3 8h6M3 16h6M15 8h6M15 16h6M6 12h12"/>',
    material: '<path d="M12 2 3 7l9 5 9-5-9-5z"/><path d="m3 7 0 10 9 5 9-5V7M12 12v10"/>',
  };
  const smallIcon = (name) => {
    const svg = document.createElementNS(SVG, "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("width", "14");
    svg.setAttribute("height", "14");
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "2");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
    svg.setAttribute("aria-hidden", "true");
    svg.innerHTML = ICONS[name] || ICONS.dot;
    return svg;
  };
  const shortDate = (value) => value
    ? new Date(value).toLocaleDateString("en", { month: "short", day: "numeric" }) : "";
  const EVENT_ICONS = {
    report_confirmed: "check", report_updated: "check", report_uploaded: "upload",
    predictions_generated: "chart", project_created: "flag", construction_record: "doc", expense: "doc",
  };

  // Overview shows the newest events first; the API returns oldest first.
  const renderHistory = (items) => {
    if (!historyBox) return;
    historyBox.replaceChildren();
    const recent = items.slice().reverse().slice(0, 4);
    if (!recent.length) text(historyBox, "p", "No activity yet.", "empty-copy");
    for (const item of recent) {
      const row = document.createElement("div");
      row.className = "history-item";
      const badge = document.createElement("span");
      badge.className = "ov-icon";
      badge.append(smallIcon(EVENT_ICONS[item.type]));
      row.append(badge);
      const info = document.createElement("span");
      info.className = "ov-grow";
      if (item.report) {
        text(info, "strong", item.report, "ov-ellipsis");
        const label = ({ report_confirmed: "Confirmed", report_updated: "Updated", report_uploaded: "Uploaded" })[item.type] || item.description;
        text(info, "small", label);
      } else {
        text(info, "strong", item.description, "ov-ellipsis");
      }
      row.append(info);
      const time = text(row, "time", new Date(item.time).toLocaleString("en", {
        month: "short", day: "numeric", hour: "numeric", minute: "2-digit",
      }), "muted");
      time.dateTime = item.time;
      time.title = new Date(item.time).toLocaleString();
      historyBox.append(row);
    }
  };

  const PREDICTION_CARDS = [
    ["delay_risk", "Construction Delay Risk", "clock",
     (r) => `${r.delay_risk} · ${Math.round(r.delay_probability * 100)}%`],
    ["concrete_strength", "Concrete Strength", "strength", (r) => `${r.compressive_strength_mpa.toFixed(2)} MPa`],
    ["cement_demand", "Cement Demand", "material", (r) => `${r.predicted_consumption_tonnes.toFixed(2)} tonnes`],
  ];
  const renderPredictionSummary = (data) => {
    if (!overviewPredictions) return;
    overviewPredictions.replaceChildren();
    const href = overviewPredictions.dataset.href;
    for (const [key, title, glyph, format] of PREDICTION_CARDS) {
      const item = data.current.find((entry) => entry.model_key === key);
      const card = document.createElement("a");
      card.className = "ov-card";
      card.href = href;
      const head = document.createElement("span");
      head.className = "ov-card-head";
      text(head, "span", title, "ov-card-title");
      const badge = document.createElement("span");
      badge.className = "ov-prediction-icon";
      badge.append(smallIcon(glyph));
      head.append(badge);
      card.append(head);
      if (item && item.result) text(card, "strong", format(item.result), "ov-card-value");
      else text(card, "strong", "—", "ov-card-value ov-none");
      if (!item || !item.result) {
        text(card, "small", item && item.status === "unavailable" ? "Unavailable" : "No prediction yet", "muted");
      }
      overviewPredictions.append(card);
    }
  };

  const renderPredictions = (data) => {
    if (!predictionsBox) return;
    predictionsBox.replaceChildren();
    predictionsBox.parentElement.querySelectorAll(".earlier-predictions").forEach((item) => item.remove());
    // The API returns exactly one current prediction per model, so a model can
    // never show a result and a missing-information form together.
    const current = data.current;
    if (!current.length) {
      text(predictionsBox, "p", "Upload documents and generate a daily report to see predictions.", "empty-copy");
      return;
    }
    for (const item of current) {
      const card = document.createElement("article");
      card.className = "prediction-card";
      if (item.reporting_date) text(card, "p", `${item.reporting_date} · ${item.source_trust === "unverified" ? "Includes unverified OCR" : "Verified sources"}`, "muted");
      const head = document.createElement("div");
      head.className = "prediction-head";
      text(head, "h4", item.model_name);
      const complete = item.status === "complete";
      text(head, "span", complete ? "Complete" : item.status === "unavailable" ? "Unavailable" : "Needs information", `prediction-status${complete ? "" : " pending"}`);
      card.append(head);
      text(card, "p", item.document_name, "muted");
      if (item.result) text(card, "strong", resultText(item), "result-value");
      else if (item.status === "unavailable") text(card, "p", "This prediction is unavailable. Try again later.");
      if (Object.keys(item.inputs).length) {
        const details = document.createElement("details");
        text(details, "summary", "Information used");
        details.append(inputList(item));
        card.append(details);
      }
      if (item.missing.length) {
        text(card, "p", "More information is needed:");
        const missingForm = document.createElement("form");
        for (const field of item.missing) {
          const label = document.createElement("label");
          label.textContent = `${field.label}${field.unit ? ` (${field.unit})` : ""} · Example: ${field.example}`;
          let input;
          if (field.options) {
            input = document.createElement("select");
            input.add(new Option("Select", ""));
            for (const option of field.options) input.add(new Option(option, option));
          } else {
            input = document.createElement("input");
            input.type = "number"; input.step = "any";
            if (field.name !== "avg_temp_c") input.min = "0";
          }
          input.name = field.name; input.required = true; input.disabled = !data.editable;
          label.append(input);
          text(label, "small", field.reason, "field-help");
          missingForm.append(label);
        }
        if (data.editable) {
          const button = text(missingForm, "button", "Complete prediction", "button button-primary");
          button.type = "submit";
          missingForm.addEventListener("submit", async (event) => {
            event.preventDefault();
            if (button.disabled || !missingForm.reportValidity()) return;
            button.disabled = true;
            const values = {};
            for (const field of item.missing) {
              const value = missingForm.elements.namedItem(field.name).value;
              values[field.name] = field.options ? value : Number(value);
            }
            try {
              await api(`/api/predictions/${item.id}/complete`, json(values));
              await refreshPredictions();
            } catch (failure) { message(workspaceError, failure.message); button.disabled = false; }
          });
        }
        card.append(missingForm);
      } else if (data.editable && complete) {
        const button = text(card, "button", "Run again", "text-button");
        button.type = "button";
        button.addEventListener("click", async () => {
          button.disabled = true;
          try { await api(`/api/predictions/${item.id}/rerun`, json({})); await refreshPredictions(); }
          catch (failure) { message(workspaceError, failure.message); button.disabled = false; }
        });
      }
      predictionsBox.append(card);
    }
    const currentIds = new Set(current.map((item) => item.id));
    const earlier = data.history.filter((item) => item.status === "complete" && !currentIds.has(item.id));
    if (earlier.length) {
      const details = document.createElement("details");
      details.className = "earlier-predictions";
      text(details, "summary", `Earlier predictions (${earlier.length})`);
      for (const item of earlier) {
        const entry = document.createElement("details");
        text(entry, "summary", `${item.model_name} · ${item.document_name} · ${date(item.created_at)} · ${resultText(item)}`);
        entry.append(inputList(item));
        details.append(entry);
      }
      predictionsBox.after(details);
    }
  };

  const refreshPredictions = async () => {
    if (!project || !(predictionsBox || overviewPredictions)) return;
    const id = project.id;
    try {
      const data = await api(`/api/projects/${id}/predictions`);
      if (project?.id !== id) return;
      if (runPredictions) runPredictions.disabled = !data.editable;
      renderPredictions(data);
      renderPredictionSummary(data);
      message(workspaceError, "");
    } catch (failure) {
      if (project?.id !== id) return;
      renderLoadError(predictionsBox || overviewPredictions, () => refreshPredictions());
      if (predictionsBox && overviewPredictions) {
        renderLoadError(overviewPredictions, () => refreshPredictions());
      }
      if (workspaceError) message(workspaceError, failure.message);
    }
  };

  runPredictions?.addEventListener("click", async () => {
    if (!project || runPredictions.disabled) return;
    runPredictions.disabled = true;
    message(workspaceError, "");
    message($("#prediction-run-status"), "Running predictions…");
    try {
      const result = await api(`/api/projects/${project.id}/predictions/generate`, json({}));
      await refreshPredictions();
      message($("#prediction-run-status"), `Predictions updated for ${result.reporting_date}. Complete any missing information below.`);
    } catch (failure) {
      message($("#prediction-run-status"), "");
      message(workspaceError, failure.message);
    } finally { runPredictions.disabled = false; }
  });

  const reportRow = (documentItem) => {
    const row = document.createElement("div"); row.className = "reports-document";
    const extension = documentItem.name.split(".").pop().toLowerCase();
    const type = ["pdf", "jpg", "jpeg", "png"].includes(extension) ? extension.toUpperCase() : "FILE";
    const typeIcon = document.createElement("span");
    typeIcon.className = "reports-file-type";
    typeIcon.append(smallIcon("doc"));
    text(typeIcon, "span", type);
    typeIcon.title = `${type} document`;
    row.append(typeIcon);
    const link = text(row, "a", documentItem.name, "reports-document-name");
    link.href = `/api/reports/documents/${documentItem.id}/file`;
    link.target = "_blank";
    link.rel = "noopener";
    link.title = `Preview ${documentItem.name}`;
    const status = documentItem.processing_status || "completed";
    const statusText = ({ completed: "Completed", processing: "Processing", pending: "Pending", failed: "Failed" })[status] || "Unknown";
    const statusIcon = document.createElement("span");
    statusIcon.className = `reports-document-status status-${statusText.toLowerCase()}`;
    statusIcon.title = statusText;
    statusIcon.setAttribute("role", "img");
    statusIcon.setAttribute("aria-label", `Processing status: ${statusText}`);
    statusIcon.append(smallIcon(status === "completed" ? "check" : status === "failed" ? "error" : "clock"));
    row.append(statusIcon);
    if ((!documentItem.reporting_date || !documentItem.processing_status) && !documentItem.reviewed) {
      const button = text(row, "button", "Review", "text-button");
      button.type = "button"; button.addEventListener("click", () => openReport(documentItem.id));
    }
    return row;
  };

  const renderReportDocuments = (documents) => {
    reportList.replaceChildren();
    if (!documents.length) {
      text(reportList, "p", "No documents uploaded yet.", "empty-copy");
      return;
    }
    const groups = new Map();
    for (const item of documents) {
      const key = item.reporting_date || "";
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(item);
    }
    const dates = [...groups.keys()].sort((a, b) => b.localeCompare(a));
    for (const day of dates) {
      const section = document.createElement("details");
      section.className = "reports-document-group";
      const summary = document.createElement("summary");
      text(summary, "span", day || "Undated");
      const items = groups.get(day);
      const unique = new Map();
      for (const item of items) {
        const key = item.sha256 ? `hash:${item.sha256}` : `id:${item.id}`;
        if (!unique.has(key)) unique.set(key, []);
        unique.get(key).push(item);
      }
      text(summary, "small", `${unique.size}`, "reports-group-count");
      section.append(summary);
      for (const duplicates of unique.values()) {
        duplicates.sort((a, b) =>
          Number(b.processing_status === "completed" || !b.processing_status) - Number(a.processing_status === "completed" || !a.processing_status)
          || Number(b.reviewed) - Number(a.reviewed) || b.id - a.id
        );
        section.append(reportRow(duplicates[0]));
        if (duplicates.length > 1) {
          const copies = document.createElement("details");
          copies.className = "reports-duplicates";
          text(copies, "summary", `Other identical uploads (${duplicates.length - 1})`);
          for (const duplicate of duplicates.slice(1)) copies.append(reportRow(duplicate));
          section.append(copies);
        }
      }
      reportList.append(section);
    }
  };

  const renderProject = (data) => {
    project = data;
    if (form) form.hidden = !data.editable;
    if (reportList) {
      renderReportDocuments(data.documents);
    }
    if (overviewReports) {
      overviewReports.replaceChildren();
      if (!data.documents.length) text(overviewReports, "p", "No reports uploaded yet.", "empty-copy");
      const recentDocuments = data.documents.slice().sort((a, b) =>
        b.created_at.localeCompare(a.created_at) || b.id - a.id
      ).slice(0, 3);
      for (const documentItem of recentDocuments) {
        const row = document.createElement("div");
        row.className = "ov-report";
        const badge = document.createElement("span");
        badge.className = "ov-icon";
        badge.append(smallIcon("doc"));
        row.append(badge);
        const info = document.createElement("span");
        info.className = "ov-grow";
        text(info, "strong", documentItem.name, "ov-ellipsis");
        text(info, "small", shortDate(documentItem.created_at), "muted");
        row.append(info);
        const status = documentItem.processing_status || "completed";
        const label = ({ completed: "Completed", processing: "Processing", pending: "Pending", failed: "Failed" })[status] || "Unknown";
        text(row, "span", label, `ov-badge status-${label.toLowerCase()}`);
        overviewReports.append(row);
      }
    }
    renderHistory(data.history);
  };

  const loadProject = async (id, keepReview = false) => {
    const serial = ++generation;
    message(workspaceError, "");
    if (!keepReview) hideReview();
    try {
      const data = await api(`/api/projects/${encodeURIComponent(id)}`);
      if (serial !== generation) return;
      renderProject(data);
      await refreshPredictions();
    } catch (failure) {
      if (serial !== generation) return;
      message(workspaceError, failure.message);
      renderLoadError(overviewReports, () => loadProject(id));
      renderLoadError(historyBox, () => loadProject(id));
      renderLoadError(overviewPredictions, () => loadProject(id));
      renderLoadError(predictionsBox, () => loadProject(id));
      renderLoadError(reportList, () => loadProject(id));
    }
  };

  if (form) {
    fileInput.addEventListener("change", () => {
      uploadId = null;
      results.hidden = true;
      message(error, "");
      uploadButton.disabled = true;
      if (previewUrl) URL.revokeObjectURL(previewUrl);
      previewUrl = null; previewWrap.hidden = true;
      const file = fileInput.files?.[0];
      if (!file) return;
      const extension = file.name.split(".").pop().toLowerCase();
      if (!["jpg", "jpeg", "png", "pdf"].includes(extension) || file.size > 10 * 1024 * 1024) {
        message(error, "Choose a JPG, PNG, or PDF report no larger than 10 MB.");
        fileInput.value = ""; return;
      }
      previewUrl = URL.createObjectURL(file);
      uploadId = crypto.randomUUID().replaceAll("-", "");
      displayPreview(previewUrl, extension === "pdf");
      uploadButton.disabled = false;
    });
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const file = fileInput.files?.[0];
      if (!file || !project?.editable || uploadButton.disabled) return;
      const id = project.id;
      uploadButton.disabled = true; loading.hidden = false; message(error, "");
      const data = new FormData(); data.append("image", file); data.append("project_id", id);
      try {
        const response = await api("/api/reports/extract", { method: "POST", body: data, headers: { "Idempotency-Key": uploadId } });
        if (project?.id !== id) return;
        await loadProject(id);
        await openReport(response.document_id);
        fileInput.value = "";
      } catch (failure) { message(error, failure.message); }
      finally { loading.hidden = true; uploadButton.disabled = !fileInput.files?.length; }
    });
  }
  if (reviewForm) {
    reviewForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (!report || !project?.editable) return;
      const activeReport = report;
      const id = project.id;
      const button = $("#confirm-report");
      if (button.disabled) return;
      button.disabled = true;
      const fields = Object.fromEntries(new FormData(reviewForm));
      try {
        await api(`/api/reports/documents/${activeReport.document_id}/confirm`, json({ fields, review_id: activeReport.review_id }));
        if (project?.id !== id || report?.document_id !== activeReport.document_id) return;
        hideReview();
        // Results live on the ML Predictions page, so continue there.
        if (root.dataset.mlUrl) { location.assign(root.dataset.mlUrl); return; }
        await loadProject(id);
      } catch (failure) { $("#review-message").textContent = failure.message; }
      finally { button.disabled = false; }
    });
  }
  loadProject(projectId).catch((failure) => message(workspaceError, failure.message));
})();
