/*
 * Single-page admin dashboard client for the Tomato AI Platform.
 * Talks to /admin/* and /v1/chat/completions to render the Overview analytics,
 * paginated Requests & traces, Teams & keys, Policies, Prompts, Evals, and Playground tabs.
 * All dynamic text is inserted via textContent to prevent XSS.
 */

// Look up a DOM element by its ID.
const $ = (id) => document.getElementById(id);
let token = sessionStorage.getItem("token"), data, tab = "Overview";

// Create a DOM element with properties and child nodes/strings (XSS-safe via text nodes).
const el = (tag, props = {}, ...kids) => {
  const n = Object.assign(document.createElement(tag), props);
  n.append(...kids.filter((k) => k !== null && k !== undefined));
  return n;
};

// Send an authenticated JSON request to the backend API and return parsed JSON with _requestId.
async function api(path, body, method = body ? "POST" : "GET", key = token, extra = {}) {
  const r = await fetch(path, {
    method, body: body && JSON.stringify(body),
    headers: { Authorization: "Bearer " + key, "Content-Type": "application/json", ...extra }
  });
  const json = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(json.error?.message ?? `Request failed (${r.status})`);
  json._requestId = r.headers.get("x-request-id");
  return json;
}

let timer;
// Show a temporary status or error toast message in the bottom-right corner.
function toast(text, bad = false) {
  clearTimeout(timer);
  $("msg").textContent = text;
  $("msg").className = bad ? "bad" : "";
  timer = setTimeout(() => ($("msg").textContent = ""), 6000);
}

// Wrap an async UI action to disable the clicked button while running and surface errors as toasts.
const run = (fn) => async (e) => {
  e?.preventDefault();
  const busy = e?.submitter ?? e?.currentTarget?.closest?.("button");
  if (busy) busy.disabled = true;
  try { await fn(); } catch (err) { toast(err.message, true); }
  finally { if (busy) busy.disabled = false; }
};

// Wrap child elements inside a styled dashboard card with an optional heading.
const card = (title, ...kids) => el("section", { className: "card" }, title ? el("h2", {}, title) : null, ...kids);

// Build a scrollable HTML table from header labels and row arrays, or show an empty-state note.
const table = (heads, rows) => rows.length
  ? el("div", { className: "scroll" }, el("table", {},
    el("tr", {}, ...heads.map((h) => el("th", {}, h))),
    ...rows.map((r) => el("tr", {}, ...r.map((c) => el("td", {}, c))))))
  : el("p", { className: "empty" }, "Nothing here yet. New items appear after you create them.");

// Create a secondary ghost button wired to an async action handler.
const button = (text, fn) => el("button", { type: "button", className: "ghost", onclick: run(fn) }, text);

// Build a labeled form from field specs ([name, label, type/options, default]) and a submit handler.
function form(action, fields, submit) {
  const f = el("form", { className: "row" });
  for (const [name, label, type = "text", value] of fields) {
    const optional = value === "";
    const input = Array.isArray(type)
      ? el("select", { name }, ...type.map(([v, t]) => el("option", { value: v }, t)))
      : type === "textarea" ? el("textarea", { name, required: true })
        : el("input", { name, type, required: !optional, step: "any" });
    if (value !== undefined) input.value = value;
    f.append(el("label", { className: type === "textarea" ? "wide" : "" }, label, input));
  }
  f.append(el("button", {}, action));
  f.onsubmit = run(() => submit(Object.fromEntries(new FormData(f))));
  return f;
}

// Return [id, name] pairs for all loaded teams to populate select dropdowns.
const teams = () => data.teams.map((t) => [t.id, t.name]);
// Resolve a numeric team ID to its display name.
const teamName = (id) => data.teams.find((t) => t.id === id)?.name ?? id;
// Convert a list of strings into [value, label] pairs for select inputs.
const same = (list) => list.map((x) => [x, x]);
// Create an empty container div for dynamic detail or result panels.
const out = () => el("div");

const hints = {
  Overview: "How your gateway is doing over the last 24 hours.",
  Requests: "Select a request to see every step it went through.",
  "Teams and keys": "Each product team gets its own keys.",
  Policies: "Routing, budgets, safety and shadow testing per team.",
  Prompts: "Write, publish and roll back prompts without changing code.",
  Evals: "Check answer quality before you publish a change.",
  Playground: "Try the gateway the way an application would.",
};

const EXAMPLE = [
  ["Please refund ORD-1001, it arrived cold", "refund, 499", ""],
  ["Can I return my order from last month?", "7 days", ""],
  ["Where is my order?", "order", ""],
];

// Build the visual question-by-question dataset creator/editor form.
function datasetBuilder(editing = null, onDone = null) {
  const rows = el("div");
  // Append one editable question/expectation/variables row to the dataset builder.
  const addRow = (q = "", expected = "", vars = "", mode = "contains") => {
    const field = (ph, v) => Object.assign(el("input", { placeholder: ph }), { value: v });
    const match = el("select", { className: "mode" },
      el("option", { value: "contains" }, "contains"),
      el("option", { value: "equals" }, "equals"));
    match.value = mode;
    const row = el("div", { className: "row", style: "display:flex;flex-wrap:wrap;gap:8px;margin:8px 0" },
      Object.assign(field("Question a customer would ask", q), { className: "q", style: "flex:3;min-width:220px" }),
      match,
      Object.assign(field("Expected words (comma separated for contains)", expected), { className: "m", style: "flex:2;min-width:180px" }),
      Object.assign(field("Prompt variables, e.g. name=Asha (optional)", vars), { className: "v", style: "flex:2;min-width:180px" }),
      el("button", { type: "button", className: "ghost", onclick: () => row.remove() }, "Remove"));
    rows.append(row);
  };
  const name = Object.assign(el("input", { required: true, placeholder: "e.g. Refund questions" }), { value: editing?.name ?? "" });
  const team = el("select", { disabled: Boolean(editing) }, ...teams().map(([v, t]) => el("option", { value: v }, t)));
  if (editing) {
    team.value = String(editing.team_id);
    for (const ex of editing.examples) {
      const mode = "equals" in ex ? "equals" : "contains";
      const expected = mode === "equals" ? String(ex.equals) : (ex.contains || []).join(", ");
      const vars = Object.entries(ex.variables || {}).map(([k, v]) => `${k}=${v}`).join(", ");
      addRow(ex.input ?? "", expected, vars, mode);
    }
  } else {
    addRow();
  }
  // Validate all rows and save or update the dataset via the admin API.
  const save = run(async () => {
    const examples = [...rows.children].map((r, i) => {
      const get = (c) => r.querySelector(c).value.trim();
      const mode = r.querySelector(".mode").value;
      const variables = Object.fromEntries(get(".v").split(",").map((p) => p.split("=").map((x) => x.trim())).filter((p) => p[0] && p[1]));
      const ex = { id: String(i + 1), input: get(".q"), variables };
      if (mode === "equals") ex.equals = get(".m");
      else ex.contains = get(".m").split(",").map((x) => x.trim()).filter(Boolean);
      return ex;
    }).filter((e) => e.input);
    if (!name.value.trim()) throw new Error("Give the dataset a name.");
    if (!examples.length || examples.some((e) => ("equals" in e ? !e.equals : !e.contains.length))) {
      throw new Error("Every question needs expected text.");
    }
    if (editing) {
      await api(`/admin/evaluations/datasets/${editing.id}`, { name: name.value.trim(), examples }, "PUT");
      toast(`Dataset updated with ${examples.length} questions.`);
    } else {
      await api("/admin/evaluations/datasets", { team_id: Number(team.value), name: name.value.trim(), examples });
      toast(`Dataset saved with ${examples.length} questions.`);
    }
    if (onDone) onDone();
    await load();
  });
  return el("div", {},
    editing ? el("h3", {}, `Editing dataset: ${editing.name}`) : null,
    el("p", {}, "Each row is one test. Choose 'contains' (all comma-separated words must appear) or 'equals' (exact match ignoring case and extra spaces)."),
    el("div", { className: "row", style: "display:flex;gap:12px;flex-wrap:wrap" },
      el("label", {}, "Team", team), el("label", {}, "Dataset name", name)),
    rows,
    el("div", { style: "display:flex;gap:8px;flex-wrap:wrap" },
      button("Add question", async () => addRow()),
      editing ? null : button("Fill with example", async () => { rows.replaceChildren(); EXAMPLE.forEach((e) => addRow(...e)); name.value ||= "Refund questions (example)"; }),
      editing && onDone ? button("Cancel", async () => onDone()) : null,
      el("button", { type: "button", onclick: save }, editing ? "Update dataset" : "Save dataset")));
}

// Build the evaluation runner form supporting multiple prompts/versions per dataset across models.
function runForm() {
  // Look up the team ID owning the selected dataset.
  const teamOf = (id) => data.datasets.find((d) => d.id === Number(id))?.team_id;
  // List unique prompt keys belonging to the selected dataset's team.
  const teamPrompts = () => [...new Set(data.prompts.filter((p) => p.team_id === teamOf(dataset.value)).map((p) => p.key))];
  const dataset = el("select", {}, ...data.datasets.map((d) => el("option", { value: d.id }, `${d.name} (${teamName(d.team_id)})`)));
  const promptRows = el("div", { style: "flex-basis:100%" });
  const models = Object.assign(el("input", { required: true }), { value: "tomato-openai,tomato-anthropic" });

  // Append a prompt selector + versions input row to the eval run form.
  const addPromptRow = (selectedKey = "", verText = "1") => {
    const keys = teamPrompts();
    const sel = el("select", { className: "pk" }, ...(keys.length ? keys : ["(this team has no prompts)"]).map((k) => el("option", { value: keys.length ? k : "" }, k)));
    if (selectedKey && keys.includes(selectedKey)) sel.value = selectedKey;
    const ver = Object.assign(el("input", { className: "pv", required: true, placeholder: "e.g. 1,2" }), { value: verText });
    const row = el("div", { className: "row", style: "display:flex;flex-wrap:wrap;gap:8px;align-items:end;margin:6px 0" },
      el("label", {}, "Prompt", sel),
      el("label", {}, "Versions (e.g. 1,2)", ver),
      el("button", { type: "button", className: "ghost", onclick: () => row.remove() }, "Remove"));
    promptRows.append(row);
  };

  // Reset prompt rows whenever the selected dataset changes.
  const resetPrompts = () => {
    promptRows.replaceChildren();
    const keys = teamPrompts();
    addPromptRow(keys[0] ?? "", "1");
  };

  dataset.onchange = resetPrompts;
  resetPrompts();

  // Populate one row for every prompt owned by the selected dataset's team.
  const addAll = button("Add all team prompts", async () => {
    const keys = teamPrompts();
    if (!keys.length) throw new Error("This team has no prompts yet.");
    promptRows.replaceChildren();
    for (const k of keys) addPromptRow(k, "1");
  });

  const f = el("form", { className: "row" },
    el("label", {}, "Dataset (the team's question list)", dataset),
    el("label", {}, "Models, separated by commas", models),
    promptRows,
    el("div", { className: "wide", style: "display:flex;gap:8px;flex-wrap:wrap" },
      button("Add prompt", async () => addPromptRow()),
      addAll,
      el("button", {}, "Start run")));

  f.onsubmit = run(async () => {
    if (!dataset.value) throw new Error("Pick a dataset first.");
    const prompts = [...promptRows.children].map((r) => ({
      prompt_key: r.querySelector(".pk").value,
      versions: r.querySelector(".pv").value.split(",").map((x) => Number(x.trim())).filter((n) => Number.isInteger(n) && n > 0),
    })).filter((p) => p.prompt_key);
    if (!prompts.length || prompts.some((p) => !p.versions.length)) {
      throw new Error("Add at least one prompt with valid version numbers (e.g. 1,2).");
    }
    const modelList = models.value.split(",").map((m) => m.trim()).filter(Boolean);
    if (!modelList.length) throw new Error("Enter at least one model alias.");
    await api("/admin/evaluations/runs", { dataset_id: Number(dataset.value), prompts, models: modelList });
    toast(`Run queued for ${prompts.length} prompt(s). Refresh in a moment.`);
    await load();
  });
  return f;
}

const views = {
  // Render the 24-hour Overview dashboard with KPI cards, hourly chart, team/provider breakdowns, and latest requests.
  Overview() {
    const st = data.stats;
    // Format a rupee value with 4 decimal places.
    const rupees = (v) => "₹" + Number(v || 0).toFixed(4);
    // Format a 0..1 ratio as a percentage string.
    const pct = (v) => (v * 100).toFixed(1) + "%";
    // Format large token or request integers using k/M suffixes.
    const compact = (n) => n >= 1e6 ? (n / 1e6).toFixed(1) + "M" : n >= 1e3 ? (n / 1e3).toFixed(1) + "k" : String(n ?? 0);
    // Return an async click handler that switches to another dashboard tab.
    const go = (name) => async () => { tab = name; await load(); };
    // Build a KPI stat card with optional top accent tone.
    const stat = (label, value, note, tone = "") =>
      el("div", { className: "card" + (tone ? " tone-" + tone : "") },
        el("span", { className: "label" }, label),
        el("b", {}, value),
        el("p", {}, note ?? ""));

    const errTone = st.error_rate >= 0.1 ? "bad" : st.error_rate >= 0.02 ? "warn" : "ok";
    const cacheTone = st.cache_hit_rate >= 0.2 ? "ok" : st.cache_hit_rate > 0 ? "info" : "warn";
    const avgCost = st.requests ? (st.total_spend_inr ?? 0) / st.requests : 0;
    const okCount = st.requests - (st.error_count ?? 0);

    const kpis = el("div", { className: "stats" },
      stat("Requests (24h)", compact(st.requests), `${okCount} ok · ${st.error_count ?? 0} errors`, "accent"),
      stat("Estimated spend", rupees(st.total_spend_inr ?? 0), `avg ${rupees(avgCost)} / req`, "accent"),
      stat("Latency (p50)", st.p50_ms + " ms", `p95: ${st.p95_ms} ms`, st.p95_ms > 500 ? "warn" : "ok"),
      stat("Error rate", pct(st.error_rate), `${st.error_count ?? 0} of ${st.requests} failed`, errTone),
      stat("Cache hit rate", pct(st.cache_hit_rate), `${st.cache_hits ?? 0} / ${st.cache_looked ?? 0} eligible`, cacheTone),
      stat("Tokens (24h)", compact(st.total_tokens ?? 0), `${compact(st.input_tokens ?? 0)} in · ${compact(st.output_tokens ?? 0)} out · ${st.fallbacks} fallback`, "violet"));

    // Hourly traffic chart (pure CSS stacked bars)
    const hourly = st.hourly || [];
    const maxHour = Math.max(1, ...hourly.map((h) => h.ok + h.errors));
    const chartCard = el("section", { className: "card" },
      el("div", { className: "card-head" },
        el("h2", {}, "Traffic — last 24 hours"),
        el("div", { className: "toolbar" },
          el("div", { className: "chart-legend" },
            el("span", {}, el("i", { className: "ok" }), "OK"),
            el("span", {}, el("i", { className: "err" }), "Errors")),
          button("Refresh", async () => { await load(); toast("Dashboard refreshed."); }))),
      hourly.length
        ? el("div", {},
            el("div", { className: "chart" }, ...hourly.map((h) => {
              const total = h.ok + h.errors;
              const label = `${h.hour} UTC — ${h.ok} ok, ${h.errors} error${h.errors === 1 ? "" : "s"}`;
              if (!total) return el("div", { className: "chart-col", title: label }, el("div", { className: "chart-bar" }));
              return el("div", { className: "chart-col", title: label },
                h.errors ? el("div", { className: "chart-bar err", style: `height:${Math.max(4, (h.errors / maxHour) * 100)}%` }) : null,
                h.ok ? el("div", { className: "chart-bar ok", style: `height:${Math.max(4, (h.ok / maxHour) * 100)}%` }) : null);
            })),
            el("div", { className: "chart-labels" },
              el("span", {}, hourly[0].hour + " UTC"),
              el("span", {}, hourly[Math.floor(hourly.length / 2)].hour + " UTC"),
              el("span", {}, hourly[hourly.length - 1].hour + " UTC")))
        : el("p", {}, "No hourly data yet."));

    // Spend by team
    const spend = Object.entries(st.spend_inr || {}).sort((a, b) => b[1] - a[1]);
    const totalSpend = st.total_spend_inr || spend.reduce((s, [, v]) => s + v, 0) || 1;
    const topSpend = spend.length ? Math.max(0.0001, spend[0][1]) : 1;
    const teamCard = card("Spend by team (24h)", ...(spend.length ? spend.map(([id, v]) => {
      const reqs = st.team_requests?.[id] ?? 0;
      const share = ((v / totalSpend) * 100).toFixed(0);
      return el("div", { className: "bar-row" },
        el("div", { className: "bar-meta" },
          el("strong", {}, teamName(Number(id))),
          el("span", {}, `${rupees(v)} (${share}%) · ${reqs} req`)),
        el("div", { className: "bar-track" },
          el("div", { className: "bar-fill", style: `width:${Math.max(v > 0 ? 2 : 0, (v / topSpend) * 100)}%` })));
    }) : [el("p", {}, "No spend yet. Try the Playground.")]));

    // Provider breakdown
    const provRows = (st.by_provider || []).map((p) => {
      const health = data.providers[p.provider];
      const badgeCls = p.provider === "none" ? "" : health === "closed" ? "ok" : "bad";
      const errRate = ((p.errors / Math.max(1, p.requests)) * 100).toFixed(0) + "%";
      return [
        el("span", { className: "badge " + badgeCls }, p.provider),
        p.requests,
        p.p50_ms + " ms",
        errRate,
        rupees(p.cost_inr),
      ];
    });
    const provCard = card("Provider breakdown (24h)",
      table(["Provider", "Reqs", "p50", "Errors", "Est. ₹"], provRows));

    // Status breakdown
    const statuses = st.by_status || [];
    const topStatus = statuses.length ? statuses[0].count : 1;
    const statusCard = card("Request outcomes (24h)", ...(statuses.length ? statuses.map((s) => {
      const ok = s.status === "ok";
      const share = ((s.count / Math.max(1, st.requests)) * 100).toFixed(1);
      return el("div", { className: "bar-row" },
        el("div", { className: "bar-meta" },
          el("span", { className: "badge " + (ok ? "ok" : "bad") }, s.status),
          el("span", {}, `${s.count} (${share}%)`)),
        el("div", { className: "bar-track" },
          el("div", { className: "bar-fill " + (ok ? "ok" : "bad"), style: `width:${Math.max(2, (s.count / topStatus) * 100)}%` })));
    }) : [el("p", {}, "No requests in the last 24 hours.")]));

    // Platform inventory + quick actions
    const activeKeys = data.keys.filter((k) => !k.revoked).length;
    const mini = (n, label) => el("div", { className: "mini-stat" }, el("b", {}, n), el("span", {}, label));
    const inventoryCard = card("Platform summary",
      el("div", { className: "mini-grid" },
        mini(data.teams.length, "Teams"),
        mini(activeKeys, "Active keys"),
        mini((data.policies || []).length, "Policies"),
        mini(data.prompts.length, "Prompts"),
        mini(data.datasets.length, "Datasets"),
        mini(data.runs.length, "Eval runs")),
      el("h3", {}, "Quick actions"),
      el("div", { className: "quick-actions" },
        button("View requests", go("Requests")),
        button("Manage policies", go("Policies")),
        button("Edit prompts", go("Prompts")),
        button("Run evals", go("Evals")),
        button("Open playground", go("Playground"))));

    // Recent requests preview
    const recentRows = data.requests.slice(0, 6).map((r) => [
      r.request_id.slice(0, 8),
      teamName(r.team_id),
      el("span", { className: "badge " + (r.status === "ok" ? "ok" : "bad") }, r.status),
      r.alias,
      r.provider ?? "none",
      r.cache,
      r.duration_ms + " ms",
      "₹" + r.cost_inr.toFixed(6),
    ]);
    const recentCard = el("section", { className: "card" },
      el("div", { className: "card-head" },
        el("h2", {}, "Latest requests"),
        button("View all requests →", go("Requests"))),
      table(["Request", "Team", "Status", "Model", "Provider", "Cache", "Latency", "Est. cost"], recentRows));

    return [
      kpis,
      chartCard,
      el("div", { className: "ov-grid" }, teamCard, provCard),
      el("div", { className: "ov-grid" }, statusCard, inventoryCard),
      recentCard,
    ];
  },

  // Render the paginated, filterable Requests explorer and per-request trace viewer.
  Requests() {
    const detail = el("div", {}, el("p", {}, "No request selected."));
    const listHost = out();
    const pagerHost = out();
    // Fetch and display the step-by-step execution trace for a selected request ID.
    const show = async (id) => {
      const t = await api(`/admin/requests/${id}/trace`);
      detail.replaceChildren(el("h2", {}, `Path of request ${id.slice(0, 8)}`),
        el("ol", { className: "steps" }, ...t.spans.map((s) => {
          const { name, ...rest } = s;
          return el("li", { className: rest.outcome && !["ok", "hit", "miss", "reserved"].includes(rest.outcome) ? "bad" : "" },
            el("strong", {}, name.replaceAll("_", " ")),
            " " + Object.entries(rest).map(([k, v]) => `${k}: ${v}`).join(", "));
        })));
    };

    const state = { page: 1, page_size: 20 };
    // Build a <select> element from [value, label] option pairs.
    const mkSelect = (name, options) => el("select", { name }, ...options.map(([v, label]) => el("option", { value: v }, label)));
    const qInput = el("input", { name: "q", placeholder: "Request ID contains..." });
    const teamSel = mkSelect("team_id", [["", "All teams"], ...teams()]);
    const statusSel = mkSelect("status", [["", "All statuses"]]);
    const providerSel = mkSelect("provider", [["", "All providers"], ["none", "none"]]);
    const cacheSel = mkSelect("cache", [["", "All cache"], ...same(["hit", "miss", "off"])]);
    const fallbackSel = mkSelect("fallback", [["", "All"], ["true", "Yes"], ["false", "No"]]);
    const modelSel = mkSelect("model", [["", "All models"]]);
    const sizeSel = mkSelect("page_size", [["10", "10"], ["20", "20"], ["50", "50"], ["100", "100"]]);
    sizeSel.value = String(state.page_size);

    // Repopulate a filter dropdown while preserving the user's current selection if still valid.
    const setOptions = (sel, allLabel, values, extra = []) => {
      const current = sel.value;
      const items = [["", allLabel], ...values.map((v) => [v, v]), ...extra];
      sel.replaceChildren(...items.map(([v, label]) => el("option", { value: v }, label)));
      if (items.some(([v]) => v === current)) sel.value = current;
    };

    // Query /admin/requests with active filters and page settings, then render the table and pager.
    const fetchPage = async () => {
      const params = new URLSearchParams({ page: String(state.page), page_size: sizeSel.value });
      if (qInput.value.trim()) params.set("q", qInput.value.trim());
      for (const [k, sel] of [["team_id", teamSel], ["status", statusSel], ["provider", providerSel],
        ["cache", cacheSel], ["fallback", fallbackSel], ["model", modelSel]]) {
        if (sel.value) params.set(k, sel.value);
      }
      const res = await api(`/admin/requests?${params.toString()}`);
      state.page = res.page;
      state.page_size = res.page_size;
      setOptions(statusSel, "All statuses", res.filters.statuses || []);
      setOptions(providerSel, "All providers", res.filters.providers || [], [["none", "none"]]);
      setOptions(modelSel, "All models", res.filters.models || []);

      listHost.replaceChildren(table(
        ["Request", "Time", "Team", "Status", "Model", "Provider", "Cache", "Latency", "Est. cost", "Fallback"],
        res.items.map((r) => [
          button(r.request_id.slice(0, 8), () => show(r.request_id)),
          r.created_at ? new Date(r.created_at).toLocaleString() : "-",
          teamName(r.team_id),
          r.status,
          r.alias,
          r.provider ?? "none",
          r.cache,
          r.duration_ms + " ms",
          "₹" + r.cost_inr.toFixed(6),
          r.fallback ? "Yes" : "",
        ])));

      const start = res.total ? (res.page - 1) * res.page_size + 1 : 0;
      const end = Math.min(res.total, res.page * res.page_size);
      const prev = el("button", { type: "button", className: "ghost", disabled: res.page <= 1,
        onclick: run(async () => { state.page -= 1; await fetchPage(); }) }, "Previous");
      const next = el("button", { type: "button", className: "ghost", disabled: res.page >= res.pages,
        onclick: run(async () => { state.page += 1; await fetchPage(); }) }, "Next");
      pagerHost.replaceChildren(el("div", { style: "display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;margin-top:12px" },
        el("p", {}, `Showing ${start}–${end} of ${res.total} requests (page ${res.page} of ${res.pages})`),
        el("div", { style: "display:flex;gap:8px" }, prev, next)));
    };

    const filterForm = el("form", { className: "row", style: "margin-bottom:14px" },
      el("label", {}, "Request ID", qInput),
      el("label", {}, "Team", teamSel),
      el("label", {}, "Status", statusSel),
      el("label", {}, "Provider", providerSel),
      el("label", {}, "Cache", cacheSel),
      el("label", {}, "Fallback", fallbackSel),
      el("label", {}, "Model", modelSel),
      el("label", {}, "Per page", sizeSel),
      el("button", {}, "Apply"),
      button("Reset", async () => {
        qInput.value = "";
        for (const sel of [teamSel, statusSel, providerSel, cacheSel, fallbackSel, modelSel]) sel.value = "";
        sizeSel.value = "20";
        state.page = 1;
        await fetchPage();
      }));
    filterForm.onsubmit = run(async () => { state.page = 1; await fetchPage(); });
    for (const sel of [teamSel, statusSel, providerSel, cacheSel, fallbackSel, modelSel, sizeSel]) {
      sel.onchange = run(async () => { state.page = 1; await fetchPage(); });
    }

    listHost.replaceChildren(el("p", {}, "Loading requests..."));
    run(fetchPage)();
    return [card(null, detail), card("Requests", filterForm, listHost, pagerHost)];
  },

  // Render the Teams and API keys management tab (create teams, issue keys, revoke keys).
  "Teams and keys"() {
    const secret = out();
    return [
      form("Create team", [["name", "Team name"]], async (v) => { await api("/admin/teams", v); await load(); }),
      form("Create key", [["team", "Team", teams()], ["role", "Role", same(["inference", "admin"])], ["rpm", "Requests per minute (optional)", "number", ""]], async (v) => {
        const k = await api(`/admin/teams/${v.team}/keys`, { role: v.role, rpm: v.rpm ? Number(v.rpm) : null });
        await load();
        $("view").prepend(card("Copy this key now. It is shown only once.", el("pre", {}, k.api_key),
          button("Copy key", async () => { await navigator.clipboard.writeText(k.api_key); toast("Key copied"); })));
      }),
      table(["Key", "Team", "Role", "Per minute", "State", ""], data.keys.map((k) => [k.id, teamName(k.team_id), k.role, k.rpm ?? "unlimited",
      k.revoked ? "Revoked" : "Active", k.revoked ? "" : button("Revoke", async () => {
        if (!confirm("Revoke this key? Apps using it will stop working.")) return;
        await api(`/admin/teams/${k.team_id}/keys/${k.id}/revoke`, null, "POST"); await load();
      })])), secret];
  },

  // Render the Policies tab: existing policies list, single-policy-per-team editor, pricing, and reports.
  Policies() {
    const report = out(), pick = [["", "none"], ...same(data.models)];
    // Convert blank form inputs to null and numeric strings to numbers.
    const num = (v) => (v === "" ? null : Number(v));
    const policies = data.policies || [];
    const withPolicy = new Set(policies.map((p) => p.team_id));
    const formHost = out();

    // Build either the create-policy form (unused teams only) or edit-policy form (locked team).
    const buildPolicyForm = (editing = null) => {
      const available = editing ? [[editing.team_id, teamName(editing.team_id)]] : teams().filter(([id]) => !withPolicy.has(Number(id)));
      if (!editing && !available.length) {
        return card(null, el("p", {}, "Every team already has a policy (one policy per team). Click Edit above to change one, or Delete to remove it."));
      }
      const status = el("p", {}, editing
        ? `Editing existing policy for ${teamName(editing.team_id)} (one policy per team).`
        : "Create a policy for a team that does not have one yet (one policy per team).");
      const targetTeamId = editing ? editing.team_id : Number(available[0][0]);
      const policyForm = form(editing ? "Update policy" : "Create policy", [
        ["team", "Team", available],
        ["strategy", "Unknown model names choose the", [["cheapest", "cheapest provider"], ["fastest", "fastest provider"], ["quality", "best-quality provider"]]],
        ["daily_inr", "Daily budget ₹", "number", ""], ["monthly_inr", "Monthly budget ₹", "number", ""],
        ["monthly_tokens", "Monthly token limit", "number", ""], ["action", "When budget is reached", same(["block", "downgrade"])],
        ["cheaper_alias", "Downgrade to", pick], ["blocked_topics", "Blocked topics (comma separated)", "text", ""],
        ["cache_threshold", "Cache similarity (0 to 1)", "number", ""], ["cache_ttl", "Cache seconds", "number", ""],
        ["shadow_alias", "Shadow-test model", pick], ["shadow_percent", "Shadow share %", "number", 0]], async (v) => {
        const tid = editing ? editing.team_id : Number(v.team);
        await api(`/admin/teams/${tid}/policy`, {
          strategy: v.strategy, daily_inr: num(v.daily_inr),
          monthly_inr: num(v.monthly_inr), monthly_tokens: num(v.monthly_tokens), action: v.action,
          cheaper_alias: v.cheaper_alias || null, shadow_alias: v.shadow_alias || null, shadow_percent: Number(v.shadow_percent || 0),
          blocked_topics: v.blocked_topics.split(",").map((t) => t.trim()).filter(Boolean),
          cache_threshold: num(v.cache_threshold), cache_ttl: num(v.cache_ttl)
        }, "PUT");
        toast(editing ? "Policy updated. It applies within a few seconds." : "Policy created. It applies within a few seconds.");
        await load();
      });
      const setVal = (name, value) => { policyForm.elements[name].value = value ?? ""; };
      setVal("team", targetTeamId);
      if (editing) {
        policyForm.elements.team.disabled = true;
        setVal("strategy", editing.strategy ?? "quality");
        setVal("daily_inr", editing.daily_inr ?? "");
        setVal("monthly_inr", editing.monthly_inr ?? "");
        setVal("monthly_tokens", editing.monthly_tokens ?? "");
        setVal("action", editing.action ?? "block");
        setVal("cheaper_alias", editing.cheaper_alias ?? "");
        setVal("blocked_topics", (editing.blocked_topics || []).join(", "));
        setVal("cache_threshold", editing.cache_threshold ?? "");
        setVal("cache_ttl", editing.cache_ttl ?? "");
        setVal("shadow_alias", editing.shadow_alias ?? "");
        setVal("shadow_percent", editing.shadow_percent ?? 0);
        policyForm.append(button("Cancel", async () => formHost.replaceChildren(buildPolicyForm())));
      }
      return card(null, status, policyForm);
    };

    formHost.replaceChildren(buildPolicyForm());

    // Confirm and delete a team's policy via DELETE /admin/teams/{id}/policy.
    const deletePolicy = async (p) => {
      const tname = teamName(p.team_id);
      if (!confirm(`Delete policy for "${tname}"? The team will revert to default settings within a few seconds.`)) return;
      await api(`/admin/teams/${p.team_id}/policy`, null, "DELETE");
      toast(`Deleted policy for "${tname}".`);
      await load();
    };

    const policyTable = table(
      ["Team", "Strategy", "Daily ₹", "Monthly ₹", "Tokens", "Action", "Blocked topics", "Cache", "Shadow", ""],
      policies.map((p) => [
        teamName(p.team_id),
        p.strategy,
        p.daily_inr ?? "no limit",
        p.monthly_inr ?? "no limit",
        p.monthly_tokens ?? "no limit",
        p.action === "downgrade" && p.cheaper_alias ? `downgrade → ${p.cheaper_alias}` : p.action,
        (p.blocked_topics || []).join(", ") || "none",
        p.cache_threshold != null || p.cache_ttl != null ? `${p.cache_threshold ?? "default"} / ${p.cache_ttl ?? "default"}s` : "default",
        p.shadow_alias && p.shadow_percent ? `${p.shadow_alias} (${p.shadow_percent}%)` : "off",
        el("span", { style: "display:flex;gap:8px" },
          button("Edit", async () => {
            formHost.replaceChildren(buildPolicyForm(p));
            formHost.scrollIntoView({ behavior: "smooth", block: "nearest" });
          }),
          button("Delete", () => deletePolicy(p))),
      ]));

    return [el("h2", {}, "Existing team policies"),
    policyTable,
    el("h2", {}, "Routing, budgets and safety for a team"),
    formHost,
    el("h2", {}, "Model price (USD per million tokens)"),
    form("Save price", [["provider", "Provider", same(Object.keys(data.providers))], ["model", "Model ID"],
    ["input_usd_per_mtok", "Input", "number"], ["output_usd_per_mtok", "Output", "number"]], async (v) => {
      await api("/admin/prices", v); toast("Price saved");
    }),
    el("h2", {}, "Spending and shadow-test report"),
    form("Show", [["team", "Team", teams()]], async (v) => {
      const [b, u, sh] = await Promise.all([api(`/admin/teams/${v.team}/budget`), api(`/admin/teams/${v.team}/usage`),
      api(`/admin/shadow/report?team_id=${v.team}`)]);
      report.replaceChildren(
        el("p", {}, `Today ₹${b.spent_today_inr ?? 0} of ${b.daily_limit_inr ?? "no limit"}. Month ₹${b.spent_month_inr ?? 0} of ${b.monthly_limit_inr ?? "no limit"}. Tokens ${b.tokens_month ?? 0}.`),
        table(["Provider", "Model", "Requests", "In", "Out", "Est. ₹"], u.rows.map((r) => [r.provider ?? "none", r.model ?? "none",
        r.requests, r.input_tokens, r.output_tokens, r.estimated_cost_inr])),
        el("p", {}, sh.samples ? `Shadow: ${sh.samples} samples, ${sh.candidate.model} answered ${sh.avg_answer_similarity ?? "n/a"} similar to ${sh.primary.model}; average ${sh.candidate.avg_ms} ms vs ${sh.primary.avg_ms} ms.` : "No shadow samples yet."));
    }), report];
  },

  // Render the Prompts registry tab with create, edit, delete, version editing, publish, and rollback actions.
  Prompts() {
    const detail = out();
    const descCells = new Map();
    // Load a prompt's full version history and render description/version controls.
    const open = async (p) => {
      const h = await api(`/admin/prompts/${p.id}/history`);
      // Publish or roll back a specific prompt version on an alias.
      const move = (action, version, alias) => async () => {
        await api(`/admin/prompts/${p.id}/${action}`, { version, alias }); await open(p);
      };
      const descInput = Object.assign(el("input", { placeholder: "Short description (optional)" }), { value: h.description ?? "" });
      const descForm = el("form", { className: "row" },
        el("label", { style: "flex:1;min-width:240px" }, "Description", descInput),
        el("button", {}, "Save description"));
      descForm.onsubmit = run(async () => {
        const updated = await api(`/admin/prompts/${p.id}`, { description: descInput.value.trim() }, "PUT");
        p.description = updated.description;
        const cell = descCells.get(p.id);
        if (cell) cell.textContent = updated.description;
        toast("Prompt description saved.");
      });

      // Build an inline view/edit widget for a single prompt version.
      const versionBlock = (v) => {
        const box = el("div", {});
        // Display the read-only version text and action buttons.
        const renderView = () => {
          box.replaceChildren(
            el("pre", {}, `v${v.version} (${v.published ? "published" : "draft"})${v.note ? ` — ${v.note}` : ""}\n${v.content}`),
            button("Edit", async () => renderEdit()), " ",
            button("Publish to production", move("publish", v.version, "production")), " ",
            button("Roll back to this", move("rollback", v.version, "production")));
        };
        // Replace the version block with an inline editor form for content and note.
        const renderEdit = () => {
          const content = Object.assign(el("textarea", { required: true }), { value: v.content });
          const note = Object.assign(el("input", { placeholder: "Change note (optional)" }), { value: v.note ?? "" });
          const f = el("form", { className: "row" },
            el("label", { className: "wide" }, `Editing v${v.version}`, content),
            el("label", { style: "flex:1;min-width:200px" }, "Note", note),
            el("button", {}, "Save changes"), " ",
            button("Cancel", async () => renderView()));
          f.onsubmit = run(async () => {
            await api(`/admin/prompts/${p.id}/versions/${v.version}`, { content: content.value, note: note.value.trim() }, "PUT");
            toast(`Updated v${v.version}.`);
            await open(p);
          });
          box.replaceChildren(f);
        };
        renderView();
        return box;
      };

      detail.replaceChildren(el("h2", {}, p.key),
        el("p", {}, "Live: " + (Object.entries(h.aliases).map(([a, v]) => `${a} is v${v}`).join(", ") || "nothing published")),
        descForm,
        ...h.versions.map(versionBlock),
        form("Add version", [["content", "New prompt text", "textarea"], ["note", "Note (optional)", "text", ""]], async (v) => {
          await api(`/admin/prompts/${p.id}/versions`, v); await open(p);
        }));
    };
    // Confirm and delete a prompt along with all its versions.
    const deletePrompt = async (p) => {
      if (!confirm(`Delete prompt "${p.key}" and all its versions? Past run summaries are kept.`)) return;
      await api(`/admin/prompts/${p.id}`, null, "DELETE");
      toast(`Deleted prompt "${p.key}".`);
      await load();
    };
    // Open the prompt editor panel and scroll it into view.
    const editPrompt = async (p) => {
      await open(p);
      detail.scrollIntoView({ behavior: "smooth", block: "nearest" });
    };
    return [form("Create prompt", [["team_id", "Team", teams()], ["key", "Key, e.g. support-assistant"], ["description", "Description (optional)", "text", ""]], async (v) => {
      await api("/admin/prompts", v); await load();
    }),
    table(["Prompt", "Team", "Description", ""], data.prompts.map((p) => {
      const desc = el("span", {}, p.description ?? "");
      descCells.set(p.id, desc);
      return [button(p.key, () => editPrompt(p)), teamName(p.team_id), desc,
        el("span", { style: "display:flex;gap:8px" },
          button("Edit", () => editPrompt(p)),
          button("Delete", () => deletePrompt(p)))];
    })), detail];
  },

  // Render the Evals tab: dataset builder/editor/delete, multi-prompt eval runner, and run results.
  Evals() {
    const detail = out();
    const editorHost = out();
    // Reset the dataset panel to create-new mode.
    const showCreate = () => editorHost.replaceChildren(datasetBuilder());
    // Fetch a dataset and load it into the builder in edit mode.
    const editDataset = async (id) => {
      const ds = await api(`/admin/evaluations/datasets/${id}`);
      editorHost.replaceChildren(datasetBuilder(ds, showCreate));
      editorHost.scrollIntoView({ behavior: "smooth", block: "nearest" });
    };
    // Confirm and delete an evaluation dataset.
    const deleteDataset = async (d) => {
      if (!confirm(`Delete dataset "${d.name}"? Past run summaries are kept.`)) return;
      await api(`/admin/evaluations/datasets/${d.id}`, null, "DELETE");
      toast(`Deleted dataset "${d.name}".`);
      await load();
    };
    showCreate();
    return [el("h2", {}, "1. Build or edit a question list (dataset)"),
    editorHost,
    table(["Dataset", "Team", ""], data.datasets.map((d) => [d.name, teamName(d.team_id),
      el("span", { style: "display:flex;gap:8px" },
        button("Edit", () => editDataset(d.id)),
        button("Delete", () => deleteDataset(d)))])),
    el("h2", {}, "2. Compare prompts and versions across models"),
    runForm(),
    table(["Run", "Team", "Status"], data.runs.map((r) => [button("#" + r.id, async () => {
      const x = await api(`/admin/evaluations/runs/${r.id}`);
      detail.replaceChildren(card("Run results", x.summary.length ? table(["Prompt", "Version", "Model", "Accuracy", "Errors", "Median ms", "Cost ₹"],
        x.summary.map((c) => [c.prompt_key ?? x.config.prompt_key ?? "-", "v" + c.version, c.model, Math.round(c.accuracy * 100) + "%", c.errors ? `${c.errors} (${c.error_codes.join(", ")})` : "0", c.p50_ms, c.cost_inr])) : el("p", {}, "Status: " + x.status + (x.results[0]?.error ? ". Reason: " + x.results[0].error : ""))));
    }), teamName(r.team_id), r.status])), detail];
  },

  // Render the Playground tab for testing chat requests directly through the gateway.
  Playground() {
    const answer = out();
    return [form("Send", [["key", "Team API key", "password"], ["model", "Model", same(["auto", ...data.models])],
    ["content", "Message", "textarea"]], async (v) => {
      const r = await api("/v1/chat/completions", { model: v.model, messages: [{ role: "user", content: v.content }] }, "POST", v.key);
      answer.replaceChildren(el("pre", {}, r.choices[0].message.content),
        el("p", {}, `Request ${r._requestId}. See its path under Requests.`));
    }), answer];
  },
};

// Render sidebar navigation, header title/hint, and the currently selected tab view.
function render() {
  $("nav").replaceChildren(...Object.keys(views).map((name) => Object.assign(
    el("button", { onclick: run(async () => { tab = name; await load(); }) }, name),
    name === tab ? { ariaCurrent: "page" } : {})));
  $("title").textContent = tab;
  $("hint").textContent = hints[tab];
  const parts = views[tab]();
  $("view").replaceChildren(...parts.map((p) => p.matches(".card,.stats") ? p : p.matches("h2") ? p : card(null, p)));
}

// Clear the saved session token and reload back to the login screen.
$("logout").onclick = () => { sessionStorage.removeItem("token"); location.reload(); };

// Fetch fresh dashboard overview data, update provider health chips, and render the active tab.
async function load() {
  data = await api("/admin/overview");
  $("providers").replaceChildren(...Object.entries(data.providers).map(([n, s]) =>
    el("span", { className: "chip" + (s === "closed" ? "" : " bad") },
      el("span", { className: "dot" }),
      `${n}: ${s === "closed" ? "healthy" : s.replace("_", " ")}`)));
  $("login").hidden = true;
  $("app").hidden = false;
  render();
}

// Authenticate with the entered admin token and load the dashboard.
$("login").onsubmit = run(async () => {
  token = $("token").value;
  await load();
  sessionStorage.setItem("token", token);
});
if (token) run(load)();
