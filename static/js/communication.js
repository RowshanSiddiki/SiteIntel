(() => {
  const root = document.querySelector("#communication-module");
  const workspace = document.querySelector("#project-workspace");
  if (!root || !workspace) return;
  const $ = (selector) => root.querySelector(selector);
  const base = `/api/projects/${workspace.dataset.projectId}/communication`;
  const token = document.querySelector('meta[name="csrf-token"]')?.content || "";
  const editable = root.dataset.editable === "true";
  let contacts = [], drafts = [], sourceIds = [], editingContact = null, editingDraft = null;
  let busy = false, draftDirty = false;
  let previewSubject = "", previewBody = "";
  const node = (tag, text, className = "") => {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = text;
    if (className) element.className = className;
    return element;
  };
  const message = (selector, text) => {
    const element = $(selector);
    element.textContent = text || "";
    element.hidden = !text;
  };
  const api = async (path = "", method = "GET", data) => {
    const response = await fetch(base + path, {
      method, credentials: "same-origin",
      headers: { "X-CSRFToken": token, ...(data ? { "Content-Type": "application/json" } : {}) },
      ...(data ? { body: JSON.stringify(data) } : {}),
    });
    let result;
    try { result = await response.json(); }
    catch { throw new Error(`The server returned an invalid response (HTTP ${response.status}).`); }
    if (!response.ok) throw new Error(result?.error?.message || `Request failed (HTTP ${response.status}).`);
    return result;
  };
  const action = async (operation, success) => {
    if (busy) return;
    busy = true;
    root.querySelectorAll("button").forEach((button) => { button.disabled = true; });
    message("#communication-error", "");
    message("#communication-status", "Working…");
    try {
      const notice = await operation();
      message("#communication-status", success || notice || "");
    } catch (error) {
      message("#communication-status", "");
      message("#communication-error", error.message || "The request failed. Please try again.");
    } finally {
      busy = false;
      root.querySelectorAll("button").forEach((button) => { button.disabled = false; });
    }
  };
  const preview = (draft) => {
    previewSubject = draft.subject || "";
    previewBody = draft.body || "";
    $("#preview-recipient").textContent = draft.recipient_email || "Not specified";
    $("#preview-subject").textContent = draft.subject || "No subject";
    $("#preview-body").textContent = draft.body || "No message";
    message("#preview-copy-status", "");
    $("#communication-preview").showModal();
  };
  $("#preview-close").addEventListener("click", () => $("#communication-preview").close());
  const copyEmail = async (subject, body) => {
    if (!subject.trim() || !body.trim()) throw new Error("Enter a subject and message before copying.");
    if (!navigator.clipboard?.writeText) throw new Error("Clipboard access is unavailable. Select and copy the subject and message manually.");
    try {
      await navigator.clipboard.writeText(`Subject: ${subject.trim()}\n\n${body.trim()}`);
    } catch {
      throw new Error("Clipboard access was denied. Select and copy the subject and message manually.");
    }
  };
  $("#preview-copy").addEventListener("click", async () => {
    try {
      await copyEmail(previewSubject, previewBody);
      message("#preview-copy-status", "Email copied. Paste it into your email application.");
    } catch (error) {
      message("#preview-copy-status", error.message);
    }
  });
  const button = (parent, label, handler) => {
    const item = node("button", label);
    item.type = "button";
    item.addEventListener("click", handler);
    parent.append(item);
  };
  const row = (title, lines) => {
    const entry = node("div", undefined, "communication-row");
    const info = node("div", undefined, "communication-row-info");
    info.append(node("strong", title));
    lines.filter(Boolean).forEach((line) => info.append(node("span", line)));
    const actions = node("div", undefined, "communication-row-actions");
    entry.append(info, actions);
    return { entry, actions };
  };
  function showSources(sources) {
    const container = $("#draft-sources");
    container.replaceChildren();
    sourceIds = sources.map((source) => source.chunk_id);
    container.hidden = !sources.length;
    $("#draft-clear-sources").hidden = !sources.length;
    if (!sources.length) return;
    container.append(node("strong", "Sources supplied to AI — verify the draft against them."));
    const list = node("ul");
    sources.forEach((source) => {
      const item = node("li");
      const link = node("a", `${source.document_name} · page ${source.page_number}`);
      link.href = source.view_url;
      link.target = "_blank";
      link.rel = "noopener";
      item.append(link);
      list.append(item);
    });
    container.append(list);
  }
  function render() {
    const contactList = $("#contact-list");
    const draftList = $("#draft-list");
    contactList.replaceChildren();
    draftList.replaceChildren();
    if (!contacts.length) contactList.append(node("p", "No contacts yet.", "communication-help"));
    if (!drafts.length) draftList.append(node("p", "No saved drafts yet.", "communication-help"));
    if (editable) {
      const select = $("#draft-contact");
      const selected = select.value;
      select.replaceChildren(new Option("Choose a contact (optional)", ""));
      contacts.forEach((contact) => select.add(new Option(`${contact.name} · ${contact.email}`, String(contact.id))));
      select.value = contacts.some((contact) => String(contact.id) === selected) ? selected : "";
    }
    contacts.forEach((contact) => {
      const item = row(contact.name, [contact.role, contact.email, contact.phone]);
      if (editable) {
        button(item.actions, "Edit", () => {
          editingContact = contact.id;
          const form = $("#contact-form");
          ["name", "role", "email", "phone"].forEach((key) => { form.elements.namedItem(key).value = contact[key]; });
          $("#contact-form-title").textContent = "Edit contact";
          form.hidden = false;
          form.elements.namedItem("name").focus();
        });
        button(item.actions, "Delete", () => {
          if (!confirm(`Delete contact ${contact.name}? Existing drafts will be preserved.`)) return;
          action(async () => { await api(`/contacts/${contact.id}`, "DELETE"); await refresh(); }, "Contact deleted.");
        });
      }
      contactList.append(item.entry);
    });
    drafts.forEach((draft) => {
      const item = row(draft.subject, [draft.recipient_email || "No recipient", draft.updated_at ? `Updated ${draft.updated_at.slice(0, 10)}` : ""]);
      button(item.actions, "Open", () => preview(draft));
      if (editable) {
        button(item.actions, "Edit", () => {
          if (draftDirty && !confirm("Discard the current unsaved draft changes?")) return;
          editingDraft = draft.id;
          $("#composer-title").textContent = "Edit Draft";
          $("#draft-contact").value = "";
          $("#draft-recipient").value = draft.recipient_email;
          $("#draft-subject").value = draft.subject;
          $("#draft-body").value = draft.body;
          $("#assistant-input").value = "";
          $("#improve-subject").value = "";
          $("#improve-subject").closest("details").open = false;
          showSources(draft.sources || []);
          $("#update-reports").hidden = true;
          draftDirty = false;
          $("#draft-panel").scrollIntoView({ behavior: "smooth" });
        });
        button(item.actions, "Delete", () => {
          if (!confirm(`Delete draft "${draft.subject}"?`)) return;
          action(async () => {
            await api(`/drafts/${draft.id}`, "DELETE");
            if (editingDraft === draft.id) newDraft();
            await refresh();
          }, "Draft deleted.");
        });
      }
      draftList.append(item.entry);
    });
  }
  async function refresh() {
    try {
      const data = await api();
      contacts = data.contacts;
      drafts = data.drafts;
      render();
      $("#communication-retry").hidden = true;
    } catch (error) {
      $("#communication-retry").hidden = false;
      throw new Error(`Could not refresh the lists. Changes may already have been saved. ${error.message}`);
    }
  }
  $("#communication-retry").addEventListener("click", () => action(refresh));
  function newDraft() {
    editingDraft = null;
    $("#composer-title").textContent = "Email Draft";
    $("#draft-form").reset();
    $("#assistant-form").reset();
    $("#improve-subject").closest("details").open = false;
    $("#draft-contact").value = "";
    $("#draft-recipient").value = "";
    $("#update-reports").hidden = true;
    showSources([]);
    draftDirty = false;
  }
  if (editable) {
    const contactForm = $("#contact-form");
    $("#contact-new").addEventListener("click", () => {
      editingContact = null;
      contactForm.reset();
      $("#contact-form-title").textContent = "New contact";
      contactForm.hidden = false;
      contactForm.elements.namedItem("name").focus();
    });
    $("#contact-cancel").addEventListener("click", () => { contactForm.hidden = true; contactForm.reset(); editingContact = null; });
    contactForm.addEventListener("submit", (event) => {
      event.preventDefault();
      if (!contactForm.reportValidity()) return;
      const values = Object.fromEntries(new FormData(contactForm));
      action(async () => {
        await api(editingContact ? `/contacts/${editingContact}` : "/contacts", editingContact ? "PUT" : "POST", values);
        contactForm.hidden = true;
        editingContact = null;
        await refresh();
      }, "Contact saved.");
    });
    $("#draft-new").addEventListener("click", () => {
      if (draftDirty && !confirm("Start a new draft and discard the current unsaved changes?")) return;
      newDraft();
      $("#draft-panel").scrollIntoView({ behavior: "smooth" });
    });
    $("#draft-contact").addEventListener("change", (event) => {
      const contact = contacts.find((item) => String(item.id) === event.target.value);
      if (contact) $("#draft-recipient").value = contact.email;
      draftDirty = true;
    });
    $("#draft-recipient").addEventListener("input", () => { draftDirty = true; });
    $("#draft-form").addEventListener("input", () => { draftDirty = true; });
    $("#draft-form").addEventListener("change", () => { draftDirty = true; });
    $("#assistant-form").addEventListener("submit", (event) => {
      event.preventDefault();
      if (!event.currentTarget.reportValidity()) return;
      if ($("#assistant-input").value.trim().length > 1000) {
        message("#communication-error", "Email instructions must be at most 1000 characters.");
        $("#assistant-input").focus();
        return;
      }
      if (($("#draft-subject").value || $("#draft-body").value) && !confirm("Replace the current subject and message with an AI draft?")) return;
      action(async () => {
        const result = await api("/generate", "POST", { instruction: $("#assistant-input").value,
          contact_id: $("#draft-contact").value ? Number($("#draft-contact").value) : null });
        $("#draft-subject").value = result.subject;
        $("#draft-body").value = result.body;
        showSources(result.sources);
        $("#update-reports").hidden = true;
        draftDirty = true;
        return result.notice;
      });
    });
    $("#improve-use-draft").addEventListener("click", () => {
      $("#improve-subject").value = $("#draft-subject").value;
      $("#assistant-input").value = $("#draft-body").value;
      $("#improve-subject").closest("details").open = Boolean($("#improve-subject").value);
      $("#assistant-input").focus();
    });
    const replaceDraft = () => !($("#draft-subject").value || $("#draft-body").value) ||
      confirm("Replace the current subject and message with an AI draft?");
    const applyDraft = (result, keepSources = false) => {
      $("#draft-subject").value = result.subject;
      $("#draft-body").value = result.body;
      if (!keepSources) showSources([]);
      draftDirty = true;
    };
    $("#improve-email").addEventListener("click", () => {
      if (!$("#assistant-input").reportValidity() || !replaceDraft()) return;
      const keepSources = $("#improve-subject").value === $("#draft-subject").value &&
        $("#assistant-input").value === $("#draft-body").value;
      action(async () => {
        const result = await api("/improve", "POST", {
          subject: $("#improve-subject").value, body: $("#assistant-input").value,
          tone: $('#assistant-form input[name="tone"]:checked').value,
        });
        applyDraft(result, keepSources);
        $("#update-reports").hidden = true;
        return result.notice;
      });
    });
    $("#project-update").addEventListener("click", () => {
      if (!replaceDraft()) return;
      action(async () => {
        const result = await api("/project-update", "POST", {
          contact_id: $("#draft-contact").value ? Number($("#draft-contact").value) : null,
        });
        applyDraft(result);
        const details = $("#update-reports");
        const container = $("#update-report-list");
        container.replaceChildren();
        details.hidden = !result.reports.length;
        details.open = false;
        if (result.reports.length) {
          const list = node("ul");
          result.reports.forEach((report) => {
            const item = node("li"), link = node("a", report.date);
            link.href = report.url;
            item.append(link);
            list.append(item);
          });
          container.append(list);
        }
        return result.notice;
      });
    });
    $("#draft-copy").addEventListener("click", () => action(async () => {
      const subject = $("#draft-subject").value.trim(), body = $("#draft-body").value.trim();
      await copyEmail(subject, body);
      return "Email copied. Open your email application, paste the copied content, and send manually.";
    }));
    $("#draft-form").addEventListener("submit", (event) => {
      event.preventDefault();
      if (!event.currentTarget.reportValidity()) return;
      const payload = {
        recipient_email: $("#draft-recipient").value, subject: $("#draft-subject").value,
        body: $("#draft-body").value, source_ids: sourceIds,
      };
      action(async () => {
        const result = await api(editingDraft ? `/drafts/${editingDraft}` : "/drafts", editingDraft ? "PUT" : "POST", payload);
        if (result.draft) editingDraft = result.draft.id;
        $("#composer-title").textContent = "Edit Draft";
        draftDirty = false;
        await refresh();
      }, "Draft saved. No email was sent.");
    });
    $("#draft-preview").addEventListener("click", () => preview({
      recipient_email: $("#draft-recipient").value, subject: $("#draft-subject").value, body: $("#draft-body").value,
    }));
    $("#draft-clear-sources").addEventListener("click", () => { showSources([]); draftDirty = true; });
  }
  action(refresh);
})();
