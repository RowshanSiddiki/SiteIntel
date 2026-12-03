(() => {
  const dataNode = document.getElementById("finance-chart-data");
  if (!dataNode) return;
  const charts = JSON.parse(dataNode.textContent).charts;
  const COLORS = ["#e86946", "#557e92", "#8a769b", "#b98a53", "#608779", "#ad6d78"];
  const NS = "http://www.w3.org/2000/svg";
  const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  const EMPTY = {
    expense: "No recorded expense data in this date range.",
    labour: "No workforce data in this date range.",
    material: "No material quantities in this date range.",
    progress: "No activity or progress data in this date range.",
    equipment: "No equipment status data in this date range.",
    weather: "No weather observations in this date range.",
  };
  const AXES = {
    expense: ["Expense", ""], labour: ["Workforce", ""], material: ["Quantity", ""],
    progress: ["Activities completed", "Progress (%)"], equipment: ["Equipment", ""],
    weather: ["Temperature (°C)", "Rainfall (mm)"],
  };
  const label = (iso) => `${Number(iso.slice(8, 10))} ${MONTHS[Number(iso.slice(5, 7)) - 1]}`;
  const fmt = (n) => Math.abs(n) >= 1000
    ? n.toLocaleString("en", { maximumFractionDigits: 1 })
    : String(Math.round(n * 10) / 10);
  const tick = (n) => Math.abs(n) >= 1000
    ? new Intl.NumberFormat("en", { notation: "compact", maximumFractionDigits: 1 }).format(n)
    : fmt(n);
  const el = (tag, attrs = {}, parent) => {
    const node = document.createElementNS(NS, tag);
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
    if (parent) parent.appendChild(node);
    return node;
  };
  const niceMax = (max) => {
    if (max <= 0) return 1;
    const power = 10 ** Math.floor(Math.log10(max));
    return [1, 2, 2.5, 5, 10].map((m) => m * power).find((v) => v >= max);
  };
  const trust = (series) => ["unverified", "report_only"].includes(series.trust) ? series.trust : "verified";
  const hasData = (chart) => chart && chart.dates.length &&
    chart.series.some((s) => s.values.some((v) => v !== null && v !== undefined));

  function render(host) {
    const key = host.dataset.chart;
    const chart = host.dataset.group !== undefined ? charts[key].groups[Number(host.dataset.group)] : charts[key];
    const patternKey = host.dataset.group !== undefined ? `${key}-${host.dataset.group}` : key;
    host.replaceChildren();
    if (!hasData(chart)) {
      const empty = document.createElement("div");
      empty.className = "fa-empty";
      const icon = document.createElement("span");
      icon.className = "fa-empty-icon";
      icon.append(document.getElementById("fa-empty-icon").content.cloneNode(true));
      const title = document.createElement("strong");
      title.textContent = EMPTY[key];
      const instruction = document.createElement("p");
      instruction.textContent = "Upload daily construction reports to view this trend.";
      empty.append(icon, title, instruction);
      host.append(empty);
      return;
    }

    const type = host.dataset.type;
    const stacked = type === "stack";
    const barMode = stacked || type === "bars";
    const width = Math.max(host.clientWidth, 240);
    const height = 230;
    const rightAxis = chart.series.some((s) => s.axis === "right");
    const margins = { top: 10, right: rightAxis ? 44 : 22, bottom: 30, left: 48 };
    const w = width - margins.left - margins.right;
    const h = height - margins.top - margins.bottom;
    const n = chart.dates.length;
    const hidden = host._hidden || (host._hidden = new Set());
    const names = [...new Set(chart.series.map((s) => s.name))];
    const all = chart.series.map((s, index) => ({
      ...s, index, color: COLORS[names.indexOf(s.name) % COLORS.length], trust: trust(s),
    }));
    const visible = all.filter((s) => !hidden.has(s.index));
    const groups = ["verified", "unverified", "report_only"].filter((level) => all.some((s) => s.trust === level));
    const range = (axis) => {
      const items = visible.filter((s) => (s.axis === "right") === (axis === "right"));
      const values = stacked && axis === "left"
        ? chart.dates.flatMap((_, d) => groups.map((level) =>
          items.filter((s) => s.trust === level).reduce((sum, s) => sum + (s.values[d] ?? 0), 0)))
        : items.flatMap((s) => s.values.filter((v) => v !== null && v !== undefined));
      const minimum = Math.min(0, ...values);
      return { min: minimum < 0 ? -niceMax(-minimum) : 0, max: niceMax(Math.max(0, ...values)) };
    };
    const left = range("left"), right = rightAxis ? range("right") : left;
    const x = (i) => barMode ? margins.left + w / n * (i + 0.5)
      : margins.left + (n === 1 ? w / 2 : w * i / (n - 1));
    const y = (v, axis = "left") => {
      const scale = axis === "right" ? right : left;
      return margins.top + h - ((v - scale.min) / (scale.max - scale.min)) * h;
    };

    const axes = document.createElement("div");
    axes.className = "fa-axis-labels";
    const leftLabel = document.createElement("span");
    leftLabel.textContent = `${AXES[key][0]}${chart.unit ? ` (${chart.unit})` : ""}`;
    axes.append(leftLabel);
    if (rightAxis) {
      const rightLabel = document.createElement("span");
      rightLabel.textContent = AXES[key][1];
      axes.append(rightLabel);
    }
    host.append(axes);

    const svg = el("svg", {
      viewBox: `0 0 ${width} ${height}`, class: "fa-plot", role: "img",
      "aria-label": `${host.closest(".fa-card").querySelector("h2").textContent}, verified, unverified and report-only data shown separately`,
    });
    const defs = el("defs", {}, svg);
    all.filter((s) => s.trust !== "verified").forEach((s) => {
      const pattern = el("pattern", { id: `fa-${patternKey}-${s.index}`, width: 6, height: 6, patternUnits: "userSpaceOnUse", patternTransform: `rotate(${s.trust === "report_only" ? -45 : 45})` }, defs);
      el("rect", { width: 6, height: 6, fill: "#fff" }, pattern);
      el("line", { x1: 0, y1: 0, x2: 0, y2: 6, stroke: s.color, "stroke-width": 3 }, pattern);
    });
    for (let t = 0; t <= 4; t++) {
      const yy = margins.top + h * t / 4;
      el("line", { x1: margins.left, x2: margins.left + w, y1: yy, y2: yy, class: "fa-grid-line" }, svg);
      el("text", { x: margins.left - 8, y: yy + 4, "text-anchor": "end", class: "fa-tick" }, svg)
        .textContent = tick(left.max - (left.max - left.min) * t / 4);
      if (rightAxis) el("text", { x: margins.left + w + 8, y: yy + 4, class: "fa-tick" }, svg)
        .textContent = tick(right.max - (right.max - right.min) * t / 4);
    }
    const step = Math.ceil(n / Math.max(2, Math.floor(w / 75)));
    chart.dates.forEach((day, i) => {
      if (i % step !== 0) return;
      const anchor = !barMode && n > 1 ? (i === 0 ? "start" : i === n - 1 ? "end" : "middle") : "middle";
      el("text", { x: x(i), y: height - 8, "text-anchor": anchor, class: "fa-tick" }, svg).textContent = label(day);
    });

    const slot = w / n;
    if (barMode) {
      const positions = stacked ? groups : all.map((s) => s.index);
      const bw = Math.min(25, slot * .72 / Math.max(positions.length, 1));
      chart.dates.forEach((_, i) => {
        const bases = { verified: 0, unverified: 0, report_only: 0 };
        visible.forEach((s) => {
          const value = s.values[i];
          if (value === null || value === undefined) return;
          const index = positions.indexOf(stacked ? s.trust : s.index);
          const base = stacked ? bases[s.trust] : 0;
          const bx = x(i) - bw * positions.length / 2 + index * bw;
          const by = y(base + value);
          el("rect", {
            x: bx, y: by, width: Math.max(bw - 2, 1), height: Math.max(y(base) - by, 0), rx: 2,
            fill: s.trust !== "verified" ? `url(#fa-${patternKey}-${s.index})` : s.color,
          }, svg);
          bases[s.trust] += value;
        });
      });
    } else {
      visible.forEach((s) => {
        const axis = s.axis === "right" ? "right" : "left";
        const points = s.values.map((v, i) => v === null || v === undefined ? null : [x(i), y(v, axis)]);
        const path = points.map((p, i) => p ? `${i && points[i - 1] ? "L" : "M"}${p[0]},${p[1]}` : "").join(" ");
        el("path", { d: path, fill: "none", stroke: s.color, "stroke-width": 2.5, "stroke-linejoin": "round",
          "stroke-dasharray": s.trust === "report_only" ? "2 4" : s.trust === "unverified" ? "5 4" : "none" }, svg);
        points.forEach((p) => p && el("circle", {
          cx: p[0], cy: p[1], r: 3.5, fill: s.trust !== "verified" ? "#fff" : s.color,
          stroke: s.color, "stroke-width": 2,
        }, svg));
      });
    }

    const tip = document.createElement("div");
    tip.className = "fa-tip";
    tip.hidden = true;
    const guide = el("line", { y1: margins.top, y2: margins.top + h, class: "fa-guide", visibility: "hidden" }, svg);
    svg.addEventListener("pointermove", (event) => {
      const box = svg.getBoundingClientRect();
      const px = (event.clientX - box.left) * width / box.width;
      const i = Math.min(n - 1, Math.max(0, barMode ? Math.floor((px - margins.left) / slot)
        : Math.round(((px - margins.left) / w) * (n - 1))));
      guide.setAttribute("x1", x(i)); guide.setAttribute("x2", x(i)); guide.setAttribute("visibility", "visible");
      tip.replaceChildren();
      const title = document.createElement("b");
      title.textContent = chart.dates[i];
      tip.append(title);
      visible.forEach((s) => {
        const value = s.values[i];
        const row = document.createElement("span");
        row.textContent = `${s.label || s.name}: ${value === null || value === undefined ? "—" : fmt(value)}${chart.unit ? ` ${chart.unit}` : ""}`;
        row.style.setProperty("--dot", s.color);
        tip.append(row);
      });
      tip.hidden = false;
      tip.style.left = `${Math.max(0, Math.min(x(i) + 10, width - tip.offsetWidth - 4))}px`;
      tip.style.top = `${axes.offsetHeight + margins.top}px`;
    });
    svg.addEventListener("pointerleave", () => { tip.hidden = true; guide.setAttribute("visibility", "hidden"); });

    const legend = document.createElement("div");
    legend.className = "fa-legend";
    groups.forEach((level) => {
      const group = document.createElement("div");
      group.className = `fa-legend-group is-${level}`;
      const title = document.createElement("span");
      title.className = "fa-legend-label";
      title.textContent = level === "verified" ? "Verified" : level === "unverified" ? "Unverified" : "Report only";
      group.append(title);
      all.filter((s) => s.trust === level).forEach((s) => {
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = s.name;
        button.title = `${title.textContent} · ${s.name}`;
        button.style.setProperty("--dot", s.color);
        button.setAttribute("aria-label", button.title);
        button.setAttribute("aria-pressed", String(!hidden.has(s.index)));
        button.addEventListener("click", () => {
          hidden.has(s.index) ? hidden.delete(s.index) : hidden.add(s.index);
          if (hidden.size === all.length) hidden.clear();
          render(host);
        });
        group.append(button);
      });
      legend.append(group);
    });
    const caption = document.createElement("small");
    caption.className = "fa-caption";
    caption.textContent = "Reporting date";
    host.append(svg, tip, legend, caption);
  }

  const materialHost = document.querySelector('.fa-chart[data-chart="material"]');
  if (materialHost && charts.material.groups?.length) {
    materialHost.dataset.group = "0";
    let previous = materialHost;
    charts.material.groups.slice(1).forEach((_, index) => {
      const host = materialHost.cloneNode(false);
      host.dataset.group = String(index + 1);
      previous.after(host);
      previous = host;
    });
  }
  document.querySelectorAll(".fa-chart").forEach((host) => {
    render(host);
    let lastWidth = host.clientWidth;
    new ResizeObserver(() => {
      if (host.clientWidth !== lastWidth) { lastWidth = host.clientWidth; render(host); }
    }).observe(host);
  });
})();
