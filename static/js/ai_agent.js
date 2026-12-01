// Project AI Agent: scoped conversations and grounded, read-only tool results.
(() => {
  const root = document.querySelector("#project-workspace");
  const page = document.querySelector("#ai-agent");
  if (!root || !page) return;

  const $ = (selector) => page.querySelector(selector);
  const token = document.querySelector('meta[name="csrf-token"]')?.content || "";
  const base = `/api/projects/${root.dataset.projectId}/agent`;
  const historyList = $("#agent-conversations");
  const historyPanel = $("#agent-history");
  const messages = $("#agent-messages");
  const form = $("#agent-form");
  const question = $("#agent-question");
  const send = $("#agent-send");
  const newChat = $("#agent-new");
  const mobile = window.matchMedia("(max-width: 760px)");
  let conversationId = null;
  let currentMessages = [];
  let loading = false;
  let conversationRequest = 0;

  if (mobile.matches) historyPanel.open = false;
  mobile.addEventListener("change", (event) => { historyPanel.open = !event.matches; });

  const node = (tag, className, value) => {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (value !== undefined) element.textContent = value;
    return element;
  };
  const show = (element, value) => {
    element.textContent = value || "";
    element.hidden = !value;
  };
  const api = async (path, options = {}) => {
    let response;
    try {
      response = await fetch(base + path, {
        credentials: "same-origin",
        ...options,
        headers: { "X-CSRFToken": token, ...(options.headers || {}) },
      });
    } catch {
      throw new Error("Could not reach the server. Check your connection and try again.");
    }
    let body = {};
    try { body = await response.json(); } catch { /* report a consistent request error */ }
    if (!response.ok) throw new Error(body?.error?.message || "The request failed. Please try again.");
    return body;
  };
  const postJson = (path, body) => api(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });

  function renderMarkdown(content) {
    const container = node("div", "agent-message-content");
    if (!window.marked || !window.DOMPurify) {
      console.error("Markdown rendering is unavailable; showing the response as plain text.");
      container.classList.add("agent-plain-text");
      container.textContent = content;
      return container;
    }
    const html = window.marked.parse(content, { gfm: true, breaks: true });
    container.innerHTML = window.DOMPurify.sanitize(html, {
      ALLOWED_TAGS: ["p", "br", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li",
        "strong", "em", "del", "blockquote", "pre", "code", "a", "table", "thead",
        "tbody", "tr", "th", "td", "hr"],
      ALLOWED_ATTR: ["href", "title"],
    });
    container.querySelectorAll("a[href]").forEach((link) => {
      link.target = "_blank";
      link.rel = "noopener noreferrer";
    });
    container.querySelectorAll("table").forEach((table) => {
      const wrapper = node("div", "agent-table-wrap");
      table.before(wrapper);
      wrapper.append(table);
    });
    return container;
  }

  function renderAction(action) {
    const wrapper = node("div", "agent-action");
    const result = action.result;
    if (result?.sources?.length) {
      const sourceList = node("ul", "agent-sources");
      result.sources.forEach((source) => {
        const item = node("li");
        const reference = Number.isInteger(source.number) ? `[${source.number}] ` : "";
        const label = `${reference}${source.document_name || "Document"}${source.page_number ? ` · page ${source.page_number}` : ""}`;
        if (source.view_url && source.view_url.startsWith("/") && !source.view_url.startsWith("//")) {
          const link = node("a", "text-link", label);
          link.href = source.view_url;
          link.target = "_blank";
          link.rel = "noopener noreferrer";
          item.append(link);
        } else {
          item.textContent = label;
        }
        if (source.excerpt) item.append(node("p", "", source.excerpt));
        sourceList.append(item);
      });
      wrapper.append(sourceList);
    }
    const details = node("details");
    details.append(node("summary", "", `${action.label || action.name || "Project data"} · ${action.status || "completed"}`));
    details.append(node("pre", "agent-action-output", JSON.stringify(result, null, 2)));
    wrapper.append(details);
    return wrapper;
  }

  function renderMessage(item) {
    const role = item.role === "user" ? "user" : "assistant";
    const article = node("article", `agent-message agent-message-${role}`);
    const meta = node("div", "agent-message-meta");
    meta.append(node("strong", "", role === "user" ? "You" : "AI Agent"));
    if (item.created_at) {
      const timestamp = new Date(item.created_at);
      if (!Number.isNaN(timestamp.getTime())) {
        const time = node("time", "", timestamp.toLocaleString(undefined, {
          month: "short", day: "numeric", hour: "numeric", minute: "2-digit",
        }));
        time.dateTime = item.created_at;
        meta.append(time);
      }
    }
    article.append(meta);
    article.append(role === "user"
      ? node("div", "agent-message-content", item.content || "")
      : renderMarkdown(item.content || ""));
    if (Array.isArray(item.actions) && item.actions.length) {
      const actions = node("section", "agent-actions");
      actions.append(node("h3", "", "Sources & project data"));
      item.actions.forEach((action) => actions.append(renderAction(action)));
      article.append(actions);
    }
    messages.append(article);
  }

  function renderMessages(items, typing = false) {
    messages.replaceChildren();
    if (!items.length && !typing) {
      const empty = node("div", "agent-empty");
      empty.append(node("h3", "", "How can I help with this project?"));
      empty.append(node("p", "", "Ask about your reports, documents, progress, predictions, or expenses."));
      messages.append(empty);
    } else {
      items.forEach(renderMessage);
    }
    if (typing) {
      const indicator = node("div", "agent-typing");
      indicator.setAttribute("role", "status");
      indicator.setAttribute("aria-label", "AI Agent is responding");
      for (let i = 0; i < 3; i += 1) indicator.append(node("span"));
      messages.append(indicator);
    }
    messages.scrollTop = messages.scrollHeight;
  }

  function setLoading(value) {
    loading = value;
    send.disabled = value;
    question.disabled = value;
    newChat.disabled = value;
    historyList.querySelectorAll("button").forEach((button) => { button.disabled = value; });
  }

  async function loadConversations(selectId) {
    const request = conversationRequest;
    show($("#agent-history-status"), "Loading conversations…");
    try {
      const data = await api("/conversations");
      historyList.replaceChildren();
      show($("#agent-history-status"), data.conversations.length ? "" : "No conversations yet.");
      data.conversations.forEach((item) => {
        const button = node("button", "agent-conversation", item.title);
        button.type = "button";
        button.disabled = loading;
        button.dataset.conversationId = String(item.id);
        button.setAttribute("aria-current", String(item.id === conversationId));
        button.addEventListener("click", () => loadConversation(item.id));
        historyList.append(button);
      });
      if (request === conversationRequest && selectId) await loadConversation(selectId);
      else if (request === conversationRequest && !loading && data.conversations.length && conversationId === null) {
        await loadConversation(data.conversations[0].id);
      }
    } catch (error) {
      show($("#agent-history-status"), error.message);
    }
  }

  async function loadConversation(id) {
    const request = ++conversationRequest;
    show($("#agent-error"), "");
    show($("#agent-status"), "Loading conversation…");
    try {
      const data = await api(`/conversations/${id}`);
      if (request !== conversationRequest) return;
      conversationId = data.conversation.id;
      currentMessages = data.messages || [];
      renderMessages(currentMessages);
      historyList.querySelectorAll(".agent-conversation").forEach((button) => {
        button.setAttribute("aria-current", String(button.dataset.conversationId === String(conversationId)));
      });
      if (mobile.matches) historyPanel.open = false;
    } catch (error) {
      if (request === conversationRequest) show($("#agent-error"), error.message);
    } finally {
      if (request === conversationRequest) show($("#agent-status"), "");
    }
  }

  newChat.addEventListener("click", () => {
    conversationRequest += 1;
    conversationId = null;
    currentMessages = [];
    show($("#agent-status"), "");
    show($("#agent-error"), "");
    historyList.querySelectorAll(".agent-conversation").forEach((button) => button.setAttribute("aria-current", "false"));
    renderMessages([]);
    if (mobile.matches) historyPanel.open = false;
    question.focus();
  });

  question.addEventListener("input", () => {
    question.style.height = "auto";
    question.style.height = `${Math.min(question.scrollHeight, 140)}px`;
  });
  question.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing && !event.repeat) {
      event.preventDefault();
      if (!loading) form.requestSubmit();
    }
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const content = question.value.trim();
    if (!content || loading) return;
    conversationRequest += 1;
    setLoading(true);
    show($("#agent-error"), "");
    show($("#agent-status"), "");
    renderMessages([...currentMessages, { role: "user", content }], true);
    try {
      const data = await postJson("/chat", {
        message: content,
        ...(conversationId ? { conversation_id: conversationId } : {}),
      });
      conversationId = data.conversation.id;
      currentMessages.push({ role: "user", content }, data.message);
      renderMessages(currentMessages);
      question.value = "";
      question.style.height = "auto";
      await loadConversations(conversationId);
    } catch (error) {
      renderMessages(currentMessages);
      show($("#agent-error"), error.message);
    } finally {
      setLoading(false);
      question.focus();
    }
  });

  renderMessages([]);
  loadConversations(null);
})();
