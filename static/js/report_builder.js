// The server stores each original before processing the entire selected batch.
(() => {
  const root = document.querySelector("#project-workspace");
  const form = document.querySelector("#builder-upload-form");
  if (!root || !form) return;
  const $ = (selector) => document.querySelector(selector);
  const projectId = root.dataset.projectId;
  const base = `/api/reports/projects/${projectId}/builder`;
  const date = $("#builder-date");
  const button = $("#builder-upload-button");
  const filesInput = $("#builder-files");
  const dropzone = $("#builder-dropzone");
  const retry = $("#builder-retry");
  const generate = $("#builder-generate");
  const progress = $("#builder-progress");
  const token = $('meta[name="csrf-token"]')?.content || "";
  let editable = false;
  let busy = false;
  let loadId = 0;
  let recoveryDate = null;
  let currentReports = new Map();
  const openDates = new Set();
  const openVersions = new Set();
  const openDuplicates = new Set();
  const reprocessDialog = $("#builder-reprocess-dialog");
  let reprocessPreview = null;

  function updateControls() {
    button.disabled = !editable || busy;
    filesInput.disabled = !editable || busy;
    date.disabled = busy;
    retry.disabled = busy;
    generate.disabled = !editable || busy;
    document.querySelectorAll(".builder-retry-date").forEach((item) => { item.disabled = busy; });
    document.querySelectorAll(".builder-reprocess-document").forEach((item) => { item.disabled = busy || !editable; });
    dropzone.classList.toggle("is-disabled", !editable || busy);
  }
  function node(tag, className, value) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (value !== undefined) element.textContent = value;
    return element;
  }
  function message(selector, value) {
    const element = $(selector);
    element.textContent = value || "";
    element.hidden = !value;
  }
  function icon(name) {
    return $(`#builder-icon-${name}`).content.cloneNode(true);
  }
  function iconLink(name, label, href) {
    const link = node("a", "builder-icon-action");
    link.href = href;
    link.title = label;
    link.setAttribute("aria-label", label);
    link.append(icon(name));
    return link;
  }
  async function api(url, options = {}) {
    const response = await fetch(url, {
      credentials: "same-origin", ...options,
      headers: { "X-CSRFToken": token, ...(options.headers || {}) },
    });
    let data;
    try { data = await response.json(); }
    catch { throw new Error(`The server returned an invalid response (HTTP ${response.status}).`); }
    if (!response.ok) throw new Error(data?.error?.message || `The request failed (HTTP ${response.status}).`);
    return data;
  }
  function upload(body) {
    return new Promise((resolve, reject) => {
      const request = new XMLHttpRequest();
      request.open("POST", `${base}/upload`);
      request.setRequestHeader("X-CSRFToken", token);
      request.upload.addEventListener("progress", (event) => {
        if (event.lengthComputable) {
          progress.value = Math.round(event.loaded * 100 / event.total);
          message("#builder-status", `Uploading documents… ${progress.value}%`);
        }
      });
      request.upload.addEventListener("load", () => {
        progress.removeAttribute("value");
        message("#builder-status", "Upload complete. Processing documents and generating report…");
      });
      request.addEventListener("load", () => {
        let data;
        try { data = JSON.parse(request.responseText); }
        catch { reject(new Error(`The server returned an invalid response (HTTP ${request.status}).`)); return; }
        if (request.status < 200 || request.status >= 300) {
          reject(new Error(data?.error?.message || `The upload failed (HTTP ${request.status}).`));
          return;
        }
        resolve(data);
      });
      request.addEventListener("error", () => reject(new Error("Upload failed. Check your connection and try again.")));
      request.addEventListener("abort", () => reject(new Error("Upload was interrupted. Check the document list before retrying.")));
      request.send(body);
    });
  }
  function statusBadge(status, prefix = "") {
    const value = status || "unknown";
    const labels = { completed: "Completed", failed: "Failed", pending: "Pending", processing: "Processing", unknown: "Unknown" };
    const badge = node("span", `builder-status-badge is-${value}`);
    badge.append(icon(value === "completed" ? "check" : value === "failed" ? "error" : "clock"));
    badge.append(document.createTextNode(`${prefix}${labels[value] || "Unknown"}`));
    return badge;
  }
  function retryDate(day) {
    return run(() => api(`${base}/retry`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ reporting_date: day }),
    }), day);
  }
  function documentRow(item) {
    const row = node("div", "builder-document");
    row.dataset.documentId = String(item.id);
    const head = node("div", "builder-document-main");
    const fileIcon = node("span", "builder-file-icon");
    fileIcon.append(icon("document"));
    const ext = item.name.split(".").pop().toUpperCase();
    fileIcon.title = `${ext} document`;
    head.append(fileIcon, node("strong", "builder-document-name", item.name));
    const actions = node("div", "builder-document-actions");
    actions.append(statusBadge(item.processing_status || "completed"));
    const link = iconLink("preview", `View original: ${item.name}`, `/api/reports/documents/${item.id}/file`);
    link.target = "_blank";
    link.rel = "noopener";
    actions.append(link);
    if (editable && (!item.processing_status || item.processing_status === "completed") && item.reporting_date) {
      const reprocess = node("button", "text-button builder-reprocess-document", "Reprocess");
      reprocess.type = "button";
      reprocess.disabled = busy;
      reprocess.addEventListener("click", () => previewReprocessing(item));
      actions.append(reprocess);
    }
    row.append(head, actions);
    return row;
  }
  async function previewReprocessing(item) {
    if (busy) return;
    busy = true;
    updateControls();
    message("#builder-error", "");
    message("#builder-status", "Reprocessing original document for preview…");
    try {
      const data = await api(`/api/reports/documents/${item.id}/reprocess/preview`, { method: "POST" });
      reprocessPreview = data;
      $("#builder-reprocess-name").textContent = data.file_name;
      $("#builder-reprocess-review-warning").hidden = !data.reviewed;
      $("#builder-reprocess-generate").checked = false;
      $("#builder-reprocess-text").textContent = data.extracted_text;
      const fields = $("#builder-reprocess-fields");
      fields.replaceChildren();
      const list = node("dl", "builder-reprocess-list");
      for (const [label, value] of Object.entries(data.fields)) {
        const previous = data.current_fields[label];
        const display = previous !== undefined && previous !== value
          ? `${value}\nPreviously: ${previous}` : value;
        list.append(node("dt", "", label), node("dd", "", display));
      }
      for (const [label, value] of Object.entries(data.current_fields)) {
        if (!(label in data.fields)) list.append(node("dt", "", label), node("dd", "", `Not detected now\nPreviously: ${value}`));
      }
      fields.append(list);
      message("#builder-reprocess-error", "");
      message("#builder-status", "");
      reprocessDialog.showModal();
    } catch (error) {
      message("#builder-status", "");
      message("#builder-error", error.message);
    } finally {
      busy = false;
      updateControls();
    }
  }
  $("#builder-reprocess-cancel").addEventListener("click", () => reprocessDialog.close());
  $("#builder-reprocess-save").addEventListener("click", async () => {
    if (!reprocessPreview || busy) return;
    const preview = reprocessPreview;
    const makeReport = $("#builder-reprocess-generate").checked;
    const expectedReportId = currentReports.get(preview.reporting_date) ?? null;
    busy = true;
    $("#builder-reprocess-save").disabled = true;
    $("#builder-reprocess-cancel").disabled = true;
    message("#builder-reprocess-error", "");
    let saved = false;
    try {
      const result = await api(`/api/reports/documents/${preview.document_id}/reprocess`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: preview.token, confirmed: true }),
      });
      saved = true;
      if (makeReport) {
        const generated = await api(`${base}/generate`, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ reporting_date: preview.reporting_date, expected_report_id: expectedReportId }),
        });
        message("#builder-status", `Reprocessed OCR saved. Report version ${generated.report.version} created.${result.review_preserved ? " Reviewed observations were preserved." : ""}`);
      } else {
        message("#builder-status", `Reprocessed OCR saved. Generate a report to use it.${result.review_preserved ? " Reviewed observations were preserved." : ""}`);
      }
      reprocessDialog.close();
      reprocessPreview = null;
    } catch (error) {
      if (saved) {
        reprocessDialog.close();
        reprocessPreview = null;
        message("#builder-error", `OCR was saved, but the report was not generated: ${error.message}`);
      } else {
        message("#builder-reprocess-error", error.message);
      }
    } finally {
      openDates.add(preview.reporting_date);
      await refresh();
      busy = false;
      $("#builder-reprocess-save").disabled = false;
      $("#builder-reprocess-cancel").disabled = false;
      updateControls();
    }
  });
  async function loadFailureDetails(section, day) {
    try {
      const data = await api(`${base}/intake?date=${encodeURIComponent(day)}`);
      if (!section.isConnected) return;
      data.documents.forEach((item) => {
        if (!item.processing_error) return;
        const row = section.querySelector(`[data-document-id="${item.id}"]`);
        if (row && !row.querySelector(".builder-document-error")) {
          row.append(node("p", "builder-document-error", item.processing_error));
        }
      });
    } catch (error) {
      if (section.isConnected) section.append(node("p", "form-error", error.message));
    }
  }
  function renderDocuments(documents) {
    const intake = $("#builder-intake");
    intake.replaceChildren();
    if (!documents.length) {
      intake.append(node("p", "empty-copy", "No documents uploaded yet."));
      return;
    }
    const groups = new Map();
    documents.forEach((item) => {
      const day = item.reporting_date || "";
      if (!groups.has(day)) groups.set(day, []);
      groups.get(day).push(item);
    });
    [...groups.keys()].sort((a, b) => b.localeCompare(a)).forEach((day) => {
      const items = groups.get(day);
      const section = node("details", "builder-date-group");
      section.open = openDates.has(day);
      section.addEventListener("toggle", () => {
        if (section.open) {
          openDates.add(day);
          if (day && items.some((item) => item.processing_status === "failed")) loadFailureDetails(section, day);
        } else openDates.delete(day);
      });
      const unique = new Map();
      items.forEach((item) => {
        const key = item.sha256 ? `hash:${item.sha256}` : `id:${item.id}`;
        if (!unique.has(key)) unique.set(key, []);
        unique.get(key).push(item);
      });
      const summary = node("summary", "builder-date-summary");
      summary.append(node("strong", "", day || "Undated"), node("span", "builder-count", `${unique.size}`));
      section.append(summary);
      if (editable && day && items.some((item) => ["failed", "pending", "processing"].includes(item.processing_status))) {
        const failed = items.some((item) => item.processing_status === "failed");
        const retryButton = node("button", "builder-retry-date", failed ? "Retry Failed" : "Resume processing");
        retryButton.type = "button";
        retryButton.addEventListener("click", () => retryDate(day));
        section.append(retryButton);
      }
      unique.forEach((copies, key) => {
        copies.sort((a, b) =>
          Number(b.processing_status === "completed" || !b.processing_status) - Number(a.processing_status === "completed" || !a.processing_status)
          || b.id - a.id);
        section.append(documentRow(copies[0]));
        if (copies.length > 1) {
          const duplicateKey = `${day}:${key}`;
          const more = node("details", "builder-duplicates");
          more.open = openDuplicates.has(duplicateKey);
          more.addEventListener("toggle", () => more.open ? openDuplicates.add(duplicateKey) : openDuplicates.delete(duplicateKey));
          more.append(node("summary", "", `Other identical uploads (${copies.length - 1})`));
          copies.slice(1).forEach((item) => more.append(documentRow(item)));
          section.append(more);
        }
      });
      intake.append(section);
    });
  }
  function formatTime(value) {
    if (!value) return "Time unavailable";
    const parsed = new Date(value);
    return Number.isNaN(parsed.getTime()) ? value : parsed.toLocaleString(undefined, {
      year: "numeric", month: "short", day: "numeric", hour: "numeric", minute: "2-digit",
    });
  }
  function reportVersion(report, current) {
    const row = node("div", `builder-report-version${current ? " is-current" : ""}`);
    const info = node("div", "builder-report-info");
    if (current) info.append(node("span", "builder-version-badge is-current", "Current"));
    info.append(node("strong", "", `Version ${report.version}`));
    info.append(node("span", "builder-report-detail", `${report.source_count} source${report.source_count === 1 ? "" : "s"} · ${formatTime(report.created_at)}`));
    info.append(statusBadge(report.processing_status, "Index: "));
    const actions = node("div", "builder-report-actions");
    if (current && editable && report.processing_status !== "completed") {
      const retryButton = node("button", "builder-retry-date", "Retry report processing");
      retryButton.type = "button";
      retryButton.addEventListener("click", () => retryDate(report.reporting_date));
      actions.append(retryButton);
    }
    actions.append(
      iconLink("preview", `Preview report ${report.reporting_date}, version ${report.version}`, report.url),
      iconLink("download", `Download PDF for ${report.reporting_date}, version ${report.version}`, report.download_url),
    );
    actions.querySelectorAll("a").forEach((link, index) => {
      link.classList.add("builder-labeled-action");
      link.append(node("span", "", index === 0 ? "Preview" : "Download PDF"));
    });
    row.append(info, actions);
    return row;
  }
  function renderHistory(reports) {
    const history = $("#builder-history");
    history.replaceChildren();
    if (!reports.length) {
      history.append(node("p", "empty-copy", "Generated reports will appear here."));
      return;
    }
    const groups = new Map();
    reports.forEach((report) => {
      if (!groups.has(report.reporting_date)) groups.set(report.reporting_date, []);
      groups.get(report.reporting_date).push(report);
    });
    groups.forEach((versions, day) => {
      const card = node("article", "builder-report-card");
      card.append(node("h3", "", day));
      const current = versions.find((item) => item.is_current);
      if (current) card.append(reportVersion(current, true));
      const previous = versions.filter((item) => !item.is_current);
      if (previous.length) {
        const details = node("details", "builder-versions");
        details.open = openVersions.has(day);
        details.addEventListener("toggle", () => details.open ? openVersions.add(day) : openVersions.delete(day));
        details.append(node("summary", "", `Previous versions (${previous.length})`));
        previous.forEach((report) => details.append(reportVersion(report, false)));
        card.append(details);
      }
      history.append(card);
    });
  }
  async function refresh() {
    const serial = ++loadId;
    try {
      const [project, history] = await Promise.all([
        api(`/api/projects/${projectId}`), api(`${base}/reports`),
      ]);
      if (serial !== loadId) return;
      editable = project.editable;
      currentReports = new Map(history.reports.filter((item) => item.is_current)
        .map((item) => [item.reporting_date, item.id]));
      $("#builder-refresh").hidden = true;
      if (recoveryDate && !project.documents.some((item) => item.reporting_date === recoveryDate)) {
        retry.hidden = true;
      }
      renderDocuments(project.documents);
      renderHistory(history.reports);
      updateControls();
    } catch (error) {
      if (serial === loadId) {
        message("#builder-error", error.message);
        $("#builder-refresh").hidden = false;
        for (const selector of ["#builder-intake", "#builder-history"]) {
          const container = $(selector);
          if (container.querySelector(".empty-copy")?.textContent.startsWith("Loading")) {
            container.replaceChildren(node("p", "empty-copy", "Could not load this section."));
          }
        }
      }
    }
  }
  async function run(operation, day, uploading = false) {
    if (busy || !editable) return;
    busy = true;
    recoveryDate = null;
    retry.hidden = true;
    updateControls();
    progress.hidden = false;
    if (uploading) progress.value = 0;
    else progress.removeAttribute("value");
    message("#builder-error", "");
    message("#builder-status", uploading ? "Uploading documents… 0%" : "Processing documents and generating report…");
    try {
      const result = await operation();
      message("#builder-status", result.report.processing_status !== "completed"
        ? `Report saved; indexing status: ${result.report.processing_status || "unknown"}.`
        : result.prediction_status === "failed"
          ? "Report saved and indexed, but prediction generation failed."
          : result.created ? `Report version ${result.report.version} ready. Preview or download it below.`
            : `Report version ${result.report.version} is already up to date. Preview or download it below.`);
      if (uploading) $("#builder-selected").hidden = true;
    } catch (error) {
      message("#builder-status", "");
      message("#builder-error", error.message);
      recoveryDate = day;
      retry.hidden = false;
    } finally {
      openDates.add(day);
      await refresh();
      progress.hidden = true;
      busy = false;
      updateControls();
    }
  }
  function submitFiles(files) {
    if (!files.length || busy || !editable) return;
    const selected = $("#builder-selected");
    selected.replaceChildren();
    files.forEach((file) => selected.append(node("li", "", file.name)));
    selected.hidden = false;
    if (!date.value) { message("#builder-error", "Choose a reporting date before uploading."); return; }
    const invalid = files.find((file) => !/\.(pdf|jpe?g|png)$/i.test(file.name));
    if (invalid) { message("#builder-error", `${invalid.name}: choose a PDF, JPG, or PNG file.`); return; }
    const day = date.value;
    const body = new FormData();
    body.append("reporting_date", day);
    files.forEach((file) => body.append("files", file));
    run(() => upload(body), day, true);
  }
  date.addEventListener("change", () => { if (date.value) openDates.add(date.value); refresh(); });
  form.addEventListener("submit", (event) => event.preventDefault());
  button.addEventListener("click", () => { if (!busy && editable) filesInput.click(); });
  filesInput.addEventListener("change", () => {
    const files = [...filesInput.files];
    filesInput.value = "";
    submitFiles(files);
  });
  ["dragenter", "dragover"].forEach((name) => dropzone.addEventListener(name, (event) => {
    event.preventDefault();
    if (editable && !busy) dropzone.classList.add("is-dragging");
  }));
  ["dragleave", "drop"].forEach((name) => dropzone.addEventListener(name, (event) => {
    event.preventDefault();
    dropzone.classList.remove("is-dragging");
  }));
  dropzone.addEventListener("drop", (event) => submitFiles([...event.dataTransfer.files]));
  retry.addEventListener("click", () => { if (recoveryDate) retryDate(recoveryDate); });
  generate.addEventListener("click", () => {
    if (!date.value) { message("#builder-error", "Choose a reporting date first."); return; }
    const day = date.value;
    run(() => api(`${base}/generate`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ reporting_date: day, expected_report_id: currentReports.get(day) ?? null }),
    }), day);
  });
  $("#builder-refresh").addEventListener("click", () => { message("#builder-error", ""); refresh(); });
  const today = new Date();
  date.value = [today.getFullYear(), String(today.getMonth() + 1).padStart(2, "0"),
    String(today.getDate()).padStart(2, "0")].join("-");
  openDates.add(date.value);
  refresh();
})();
