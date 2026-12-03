(() => {
  const list = document.querySelector("#prediction-projects");
  const status = document.querySelector("#project-status");
  const error = document.querySelector("#project-error");
  if (!list || !status || !error) return;

  fetch("/api/projects", { credentials: "same-origin" })
    .then(async (response) => {
      const payload = await response.json();
      if (!response.ok) throw new Error(payload?.error?.message || "Could not load projects.");
      return payload;
    })
    .then((payload) => {
      status.textContent = payload.projects.length ? "" : "No projects yet. Create one from the dashboard.";
      payload.projects.forEach((project) => {
        const card = document.createElement("section");
        card.className = "ml-card";
        const heading = document.createElement("h2");
        heading.textContent = project.name;
        const link = document.createElement("a");
        link.className = "text-link";
        link.href = `/dashboard/projects/${encodeURIComponent(project.id)}/ml-predictions/`;
        link.textContent = "Open predictions";
        card.append(heading, link);
        list.append(card);
      });
    })
    .catch((failure) => {
      status.textContent = "";
      error.textContent = failure.message || "Could not load projects.";
      error.hidden = false;
    });
})();
