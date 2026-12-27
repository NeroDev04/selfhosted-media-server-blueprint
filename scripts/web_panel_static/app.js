"use strict";

const WEB_UI = {
  en: {
    login_subtitle: "Local Read-Only Control Panel",
    login_label: "Local session token",
    login_placeholder: "Paste token printed in terminal",
    login_hint: "The one-time token is printed only to the local terminal running scripts/web_panel.py. It is never stored in browser storage.",
    login_submit: "Sign in",
    login_invalid: "Invalid token or too many attempts.",
    nav_dashboard: "Dashboard",
    nav_wizard: "Setup Wizard",
    nav_plan: "Plan Preview",
    nav_export: "Export",
    logout: "Sign out",
    mode_pill: "READ-ONLY / PLAN-ONLY",
    valid_ok: "CONFIG VALID",
    valid_err: "NEEDS FIX",
    title_dashboard: "Dashboard",
    sub_dashboard: "Real host prerequisites, selected stack summary, and safe defaults.",
    title_wizard: "Guided Setup Wizard",
    sub_wizard: "Configure profiles, overlays, and opt-ins using the shared versioned installer schema.",
    title_plan: "Plan Preview",
    sub_plan: "Live validated Compose preview — zero files modified, zero containers started.",
    title_export: "Export Configuration",
    sub_export: "Download secret-free JSON files for repeatable CLI runs.",
    dash_prereq: "Host & Docker Prerequisites",
    dash_selected: "Current Selection",
    dash_roadmap: "Planned Next Phases (Not Active Yet)",
    stat_host: "Host OS",
    stat_resources: "Host Resources",
    stat_docker: "Docker / Compose",
    stat_env: "Local .env Status",
    unknown: "Unknown",
    available: "Available",
    missing: "Missing",
    present: "Present",
    absent: "Not created yet",
    secrets_preserved: "local secret(s) detected (values hidden)",
    profiles_label: "Profiles",
    overlays_label: "Overlays",
    none_jf: "None (Jellyfin core only)",
    none: "None",
    tier_label: "Tier",
    step_base: "1. Base & Paths",
    step_profiles: "2. Profiles",
    step_overlays: "3. Overlays",
    step_options: "4. Opt-In Options",
    step_summary: "5. Summary",
    back: "Back",
    next: "Next",
    purpose: "Purpose",
    prereqs: "Prerequisites",
    impact: "Impact",
    default_lbl: "Default",
    risk_lbl: "Risk",
    copy: "Copy",
    copied: "Copied",
    plan_cmd: "Compose Command Preview",
    plan_overrides: "Changed Non-Default Settings",
    plan_steps: "Next Steps (Run Locally)",
    plan_no_changes: "Using safe defaults — no overrides differ from .env.example.",
    plan_errors: "Validation Errors",
    plan_warnings: "Warnings",
    plan_confirmations: "Risky / Security-Sensitive Selections (Require CONFIRM in CLI)",
    export_cfg: "Secret-Free Config JSON",
    export_cfg_desc: "Reusable directly with: python3 scripts/install.py --config-file installer-config.json --plan",
    export_cfg_btn: "Download installer-config.json",
    export_plan: "Validated Plan JSON",
    export_plan_desc: "Includes command preview, overrides, warnings, and manual next steps — zero secrets or private absolute paths.",
    export_plan_btn: "Download installer-plan.json",
    export_prepared: "Download prepared: {file} ({bytes} bytes). Check your browser download prompt or folder.",
    export_note: "Local CLI Usage (No Auto-Apply in Phase 1)",
    col_key: "Env Key",
    col_value: "Value",
  },
  de: {
    login_subtitle: "Lokales Read-only Control Panel",
    login_label: "Lokales Sitzungs-Token",
    login_placeholder: "Token aus dem Terminal einfügen",
    login_hint: "Das Einmal-Token wird nur im lokalen Terminal beim Start von scripts/web_panel.py ausgegeben und nie im Browser-Storage gespeichert.",
    login_submit: "Anmelden",
    login_invalid: "Ungültiges Token oder zu viele Versuche.",
    nav_dashboard: "Dashboard",
    nav_wizard: "Setup-Assistent",
    nav_plan: "Plan-Vorschau",
    nav_export: "Export",
    logout: "Abmelden",
    mode_pill: "READ-ONLY / NUR PLANUNG",
    valid_ok: "KONFIGURATION GÜLTIG",
    valid_err: "PRÜFUNG NÖTIG",
    title_dashboard: "Dashboard",
    sub_dashboard: "Echte Host-Voraussetzungen, ausgewählter Stack und sichere Standardwerte.",
    title_wizard: "Geführter Setup-Assistent",
    sub_wizard: "Profile, Overlays und Opt-ins auf Basis des gemeinsamen versionierten Schemas.",
    title_plan: "Plan-Vorschau",
    sub_plan: "Live validierte Compose-Vorschau — keine Dateien geändert, keine Container gestartet.",
    title_export: "Konfiguration exportieren",
    sub_export: "Secret-freie JSON-Dateien für wiederholbare CLI-Läufe herunterladen.",
    dash_prereq: "Host- & Docker-Voraussetzungen",
    dash_selected: "Aktuelle Auswahl",
    dash_roadmap: "Geplante nächste Phasen (noch nicht aktiv)",
    stat_host: "Host-System",
    stat_resources: "Host-Ressourcen",
    stat_docker: "Docker / Compose",
    stat_env: "Lokaler .env-Status",
    unknown: "Unbekannt",
    available: "Verfügbar",
    missing: "Fehlt",
    present: "Vorhanden",
    absent: "Noch nicht angelegt",
    secrets_preserved: "lokale(s) Secret(s) erkannt (Werte verborgen)",
    profiles_label: "Profile",
    overlays_label: "Overlays",
    none_jf: "Keine (nur Basis Jellyfin)",
    none: "Keine",
    tier_label: "Stufe",
    step_base: "1. Basis & Pfade",
    step_profiles: "2. Profile",
    step_overlays: "3. Overlays",
    step_options: "4. Opt-in-Optionen",
    step_summary: "5. Zusammenfassung",
    back: "Zurück",
    next: "Weiter",
    purpose: "Zweck",
    prereqs: "Voraussetzungen",
    impact: "Auswirkung",
    default_lbl: "Standard",
    risk_lbl: "Risiko",
    copy: "Kopieren",
    copied: "Kopiert",
    plan_cmd: "Compose-Befehlsvorschau",
    plan_overrides: "Geänderte Nicht-Standardwerte",
    plan_steps: "Nächste Schritte (lokal ausführen)",
    plan_no_changes: "Sichere Standardwerte aktiv — keine Abweichungen zu .env.example.",
    plan_errors: "Validierungsfehler",
    plan_warnings: "Warnungen",
    plan_confirmations: "Riskante / sicherheitsrelevante Optionen (erfordern CONFIRM in der CLI)",
    export_cfg: "Secret-freie Konfigurations-JSON",
    export_cfg_desc: "Direkt nutzbar mit: python3 scripts/install.py --config-file installer-config.json --plan",
    export_cfg_btn: "installer-config.json herunterladen",
    export_plan: "Validierte Plan-JSON",
    export_plan_desc: "Enthält Befehlsvorschau, Änderungen, Warnungen und nächste Schritte — ohne Secrets oder private absolute Pfade.",
    export_plan_btn: "installer-plan.json herunterladen",
    export_prepared: "Download vorbereitet: {file} ({bytes} Bytes). Browser-Freigabe oder Download-Ordner prüfen.",
    export_note: "Lokale CLI-Nutzung (kein Auto-Apply in Phase 1)",
    col_key: "Env-Schlüssel",
    col_value: "Wert",
  },
};

const state = {
  lang: "en",
  csrf: "",
  view: "dashboard",
  wizardStep: 0,
  schema: null,
  catalogs: {},
  status: null,
  config: null,
  plan: null,
};

function ui(key) {
  return (WEB_UI[state.lang] && WEB_UI[state.lang][key]) || WEB_UI.en[key] || key;
}

function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k.startsWith("data-")) node.setAttribute(k, v);
    else if (k === "checked") node.checked = Boolean(v);
    else if (k === "disabled") node.disabled = Boolean(v);
    else if (v !== undefined && v !== null) node.setAttribute(k, String(v));
  }
  for (const child of children) {
    if (child !== null && child !== undefined) node.appendChild(typeof child === "string" ? document.createTextNode(child) : child);
  }
  return node;
}

function clear(node) {
  while (node.firstChild) node.removeChild(node.firstChild);
}

function locEntry(group, entry) {
  if (state.lang !== "de") return entry;
  const cat = state.catalogs.de;
  const tr = cat && cat[group] && cat[group][entry.id];
  if (!tr) return entry;
  return { ...entry, ...tr };
}

function locRisk(risk) {
  const low = String(risk || "low").toLowerCase();
  if (state.lang === "de" && state.catalogs.de && state.catalogs.de.risk_levels) {
    return state.catalogs.de.risk_levels[low] || low.toUpperCase();
  }
  return low.toUpperCase();
}

function riskPillClass(risk) {
  const low = String(risk || "low").toLowerCase();
  if (low === "critical" || low === "high") return "pill pill-danger";
  if (low === "medium") return "pill pill-warn";
  return "pill pill-ok";
}

async function apiFetch(url, options = {}) {
  const headers = { ...(options.headers || {}) };
  if (options.method === "POST") {
    headers["Content-Type"] = "application/json";
    if (state.csrf) headers["X-CSRF-Token"] = state.csrf;
  }
  const resp = await fetch(url, { ...options, headers, credentials: "same-origin" });
  const data = await resp.json().catch(() => ({}));
  return { ok: resp.ok, status: resp.status, data, headers: resp.headers };
}

function updateValidPill() {
  const vp = document.getElementById("valid-pill");
  if (!state.plan || !state.plan.validation) {
    vp.textContent = "—";
    vp.className = "pill pill-muted";
    return;
  }
  const valid = Boolean(state.plan.validation.valid);
  vp.textContent = valid ? ui("valid_ok") : ui("valid_err");
  vp.className = valid ? "pill pill-ok" : "pill pill-danger";
}

function locList(kind, rawList) {
  if (state.lang === "de" && state.plan && state.plan.localized && Array.isArray(state.plan.localized[kind]) && state.plan.localized[kind].length === rawList.length) {
    return state.plan.localized[kind];
  }
  return rawList;
}

function setLang(lang) {
  if (lang !== "en" && lang !== "de") return;
  state.lang = lang;
  document.documentElement.lang = lang;
  document.querySelectorAll("[data-lang]").forEach((btn) => {
    btn.classList.toggle("active", btn.getAttribute("data-lang") === lang);
  });
  applyStaticLabels();
  if (state.schema) {
    if (lang === "de" && (!state.plan || !state.plan.localized)) {
      refreshPlan();
    } else {
      renderAll();
    }
  }
}

function applyStaticLabels() {
  document.getElementById("login-subtitle").textContent = ui("login_subtitle");
  document.getElementById("login-label").textContent = ui("login_label");
  document.getElementById("token-input").setAttribute("placeholder", ui("login_placeholder"));
  document.getElementById("login-hint").textContent = ui("login_hint");
  document.getElementById("login-submit").textContent = ui("login_submit");
  document.getElementById("nav-dashboard").textContent = ui("nav_dashboard");
  document.getElementById("nav-wizard").textContent = ui("nav_wizard");
  document.getElementById("nav-plan").textContent = ui("nav_plan");
  document.getElementById("nav-export").textContent = ui("nav_export");
  document.getElementById("logout-btn").textContent = ui("logout");
  document.getElementById("mode-pill").textContent = ui("mode_pill");
  document.getElementById("dash-prereq-heading").textContent = ui("dash_prereq");
  document.getElementById("dash-selected-heading").textContent = ui("dash_selected");
  document.getElementById("dash-roadmap-heading").textContent = ui("dash_roadmap");
  document.getElementById("wizard-prev").textContent = ui("back");
  document.getElementById("wizard-next").textContent = ui("next");
  document.getElementById("plan-cmd-heading").textContent = ui("plan_cmd");
  document.getElementById("copy-cmd-btn").textContent = ui("copy");
  document.getElementById("plan-overrides-heading").textContent = ui("plan_overrides");
  document.getElementById("plan-steps-heading").textContent = ui("plan_steps");
  document.getElementById("export-cfg-heading").textContent = ui("export_cfg");
  document.getElementById("export-cfg-desc").textContent = ui("export_cfg_desc");
  document.getElementById("download-config-btn").textContent = ui("export_cfg_btn");
  document.getElementById("export-plan-heading").textContent = ui("export_plan");
  document.getElementById("export-plan-desc").textContent = ui("export_plan_desc");
  document.getElementById("download-plan-btn").textContent = ui("export_plan_btn");
  document.getElementById("export-note-heading").textContent = ui("export_note");
  const vt = {
    dashboard: ["title_dashboard", "sub_dashboard"],
    wizard: ["title_wizard", "sub_wizard"],
    plan: ["title_plan", "sub_plan"],
    export: ["title_export", "sub_export"],
  }[state.view];
  document.getElementById("view-title").textContent = ui(vt[0]);
  document.getElementById("view-subtitle").textContent = ui(vt[1]);
  updateValidPill();
}

function showView(name) {
  state.view = name;
  document.querySelectorAll(".view").forEach((s) => s.classList.add("hidden"));
  document.getElementById(`view-${name}`).classList.remove("hidden");
  document.querySelectorAll(".nav-item").forEach((b) => b.classList.toggle("active", b.getAttribute("data-view") === name));
  applyStaticLabels();
}

async function refreshPlan() {
  const errBox = document.getElementById("global-alert");
  const res = await apiFetch("/api/plan", {
    method: "POST",
    body: JSON.stringify({ config: state.config, lang: state.lang }),
  });
  if (res.status === 401) {
    showLogin();
    return;
  }
  if (!res.ok) {
    errBox.textContent = res.data.error || "Request failed";
    errBox.classList.remove("hidden");
    return;
  }
  errBox.classList.add("hidden");
  state.plan = res.data;
  updateValidPill();
  renderDashboard();
  renderPlan();
  renderWizardValidation();
}

function renderDashboard() {
  const st = state.status;
  const host = st.host;
  const stats = document.getElementById("dashboard-stats");
  clear(stats);

  const ram = host.mem_total_mib ? `${host.mem_total_mib} MiB` : ui("unknown");
  const free = host.root_free_gib !== null && host.root_free_gib !== undefined ? `${host.root_free_gib} GiB /` : ui("unknown");
  const dockerTxt = host.docker_available && host.docker_compose_available ? ui("available") : ui("missing");
  const envTxt = st.env_status.exists ? ui("present") : ui("absent");

  const cards = [
    [ui("stat_host"), `${host.os} ${host.machine}`, `Python ${host.python}`],
    [ui("stat_resources"), `${host.cpu_count || ui("unknown")} CPU / ${ram}`, `${free} • ${ui("tier_label")}: ${host.recommended_tier}`],
    [ui("stat_docker"), dockerTxt, `GPU: ${host.suggested_gpu_overlay}`],
    [ui("stat_env"), envTxt, `${st.env_status.configured_secret_count} ${ui("secrets_preserved")}`],
  ];
  for (const [label, value, sub] of cards) {
    stats.appendChild(el("div", { class: "stat-card" }, [
      el("div", { class: "stat-label", text: label }),
      el("div", { class: "stat-value", text: value }),
      el("div", { class: "stat-sub", text: sub }),
    ]));
  }

  const plist = document.getElementById("prereq-list");
  clear(plist);
  const deChecks = (state.catalogs.de && state.catalogs.de.prereq_checks) || {};
  for (const chk of st.checks) {
    const tr = state.lang === "de" ? deChecks[chk.id] : null;
    const title = tr ? tr.title : chk.title;
    let detail = chk.detail;
    if (tr) {
      const tpl = tr[`detail_${chk.status}`] || tr.detail_ok || chk.detail;
      detail = tpl.replace("{os}", host.os).replace("{machine}", host.machine).replace("{python}", host.python);
    }
    const cls = chk.status === "ok" ? "pill pill-ok" : chk.status === "warn" ? "pill pill-warn" : chk.status === "missing" ? "pill pill-danger" : "pill pill-muted";
    plist.appendChild(el("div", { class: "prereq-item" }, [
      el("div", { class: "prereq-top" }, [
        el("strong", { text: title }),
        el("span", { class: cls, text: chk.status.toUpperCase() }),
      ]),
      el("div", { class: "prereq-detail", text: detail }),
    ]));
  }

  const sel = document.getElementById("selected-summary");
  clear(sel);
  const profs = state.config.profiles.length ? state.config.profiles.join(", ") : ui("none_jf");
  const ovs = state.config.overlays.length ? state.config.overlays.join(", ") : ui("none");
  sel.appendChild(el("p", {}, [el("strong", { text: `${ui("profiles_label")}: ` }), profs]));
  sel.appendChild(el("p", {}, [el("strong", { text: `${ui("overlays_label")}: ` }), ovs]));
  if (state.plan) {
    sel.appendChild(el("pre", { class: "code-box", text: state.plan.compose_command }));
  }

  const rlist = document.getElementById("roadmap-list");
  clear(rlist);
  for (const item of st.roadmap || []) {
    rlist.appendChild(el("li", { text: item[state.lang] || item.en }));
  }
}

function renderWizardValidation() {
  const banner = document.getElementById("wizard-validation-banner");
  clear(banner);
  if (!state.plan || !state.plan.validation) {
    banner.classList.add("hidden");
    return;
  }
  const errors = locList("errors", state.plan.validation.errors);
  const warnings = locList("warnings", state.plan.validation.warnings);
  if (!errors.length && !warnings.length) {
    banner.classList.add("hidden");
    return;
  }
  banner.classList.remove("hidden");
  if (errors.length) {
    banner.appendChild(el("div", { class: "alert alert-error" }, [
      el("strong", { text: `${ui("plan_errors")}: ` }),
      errors.join(" | "),
    ]));
  }
  if (warnings.length) {
    banner.appendChild(el("div", { class: "alert alert-warn" }, [
      el("strong", { text: `${ui("plan_warnings")}: ` }),
      warnings.join(" | "),
    ]));
  }
}

function renderWizard() {
  const stepsEl = document.getElementById("wizard-steps");
  clear(stepsEl);
  const labels = [ui("step_base"), ui("step_profiles"), ui("step_overlays"), ui("step_options"), ui("step_summary")];
  labels.forEach((lbl, idx) => {
    const chip = el("button", { type: "button", class: `step-chip${idx === state.wizardStep ? " active" : ""}`, text: lbl });
    chip.addEventListener("click", () => { state.wizardStep = idx; renderWizard(); });
    stepsEl.appendChild(chip);
  });

  const body = document.getElementById("wizard-body");
  clear(body);
  const schema = state.schema;

  if (state.wizardStep === 0) {
    const grid = el("div", { class: "form-grid" });
    for (const f of schema.base_fields) {
      const loc = locEntry("base_fields", f);
      const wrap = el("div");
      wrap.appendChild(el("label", { text: loc.title }));
      if (f.type === "bool") {
        const cb = el("input", { type: "checkbox", checked: Boolean(state.config.base[f.id]) });
        cb.addEventListener("change", () => { state.config.base[f.id] = cb.checked; refreshPlan(); });
        wrap.appendChild(el("label", { class: "option-toggle" }, [cb, loc.description]));
      } else if (f.type === "enum") {
        const sel = el("select");
        for (const ch of f.choices) {
          const opt = el("option", { value: ch, text: ch });
          if (state.config.base[f.id] === ch) opt.selected = true;
          sel.appendChild(opt);
        }
        sel.addEventListener("change", () => { state.config.base[f.id] = sel.value; refreshPlan(); });
        wrap.appendChild(sel);
        wrap.appendChild(el("p", { class: "option-meta", text: loc.description }));
      } else {
        const inp = el("input", { type: "text", value: String(state.config.base[f.id] ?? "") });
        inp.addEventListener("change", () => { state.config.base[f.id] = inp.value; refreshPlan(); });
        wrap.appendChild(inp);
        wrap.appendChild(el("p", { class: "option-meta", text: loc.description }));
      }
      grid.appendChild(wrap);
    }
    body.appendChild(grid);
  } else if (state.wizardStep === 1 || state.wizardStep === 2) {
    const isProfiles = state.wizardStep === 1;
    const group = isProfiles ? "profiles" : "overlays";
    const list = el("div", { class: "option-list" });
    for (const entry of schema[group]) {
      const loc = locEntry(group, entry);
      const active = state.config[group].includes(entry.id);
      const cb = el("input", { type: "checkbox", checked: active });
      cb.addEventListener("change", () => {
        const set = new Set(state.config[group]);
        if (cb.checked) set.add(entry.id); else set.delete(entry.id);
        state.config[group] = Array.from(set);
        renderWizard();
        refreshPlan();
      });
      list.appendChild(el("div", { class: `option-card${active ? " selected" : ""}` }, [
        el("div", { class: "option-head" }, [
          el("label", { class: "option-toggle" }, [cb, loc.title]),
          el("span", { class: riskPillClass(entry.risk_level), text: `${ui("risk_lbl")}: ${locRisk(entry.risk_level)}` }),
        ]),
        el("p", { class: "option-meta", text: `${ui("purpose")}: ${loc.description}` }),
        entry.prerequisites && entry.prerequisites.length
          ? el("p", { class: "option-meta", text: `${ui("prereqs")}: ${loc.prerequisites.join("; ")}` })
          : null,
        el("p", { class: "option-meta", text: `${ui("impact")}: ${loc.impact} (${ui("default_lbl")}: ${JSON.stringify(entry.default)})` }),
      ]));
    }
    body.appendChild(list);
  } else if (state.wizardStep === 3) {
    for (const cat of schema.categories) {
      const opts = schema.options.filter((o) => o.category === cat.id);
      if (!opts.length) continue;
      const locCat = locEntry("categories", cat);
      body.appendChild(el("h4", { class: "cat-heading", text: `${locCat.title} — ${locCat.description}` }));
      const list = el("div", { class: "option-list" });
      for (const opt of opts) {
        const loc = locEntry("options", opt);
        const cur = state.config.options[opt.id];
        let control;
        if (opt.type === "bool") {
          const cb = el("input", { type: "checkbox", checked: Boolean(cur) });
          cb.addEventListener("change", () => { state.config.options[opt.id] = cb.checked; renderWizard(); refreshPlan(); });
          control = el("label", { class: "option-toggle" }, [cb, loc.title]);
        } else if (opt.type === "enum") {
          const sel = el("select", { class: "option-control" });
          for (const ch of opt.choices) {
            const o = el("option", { value: ch, text: ch });
            if (cur === ch) o.selected = true;
            sel.appendChild(o);
          }
          sel.addEventListener("change", () => { state.config.options[opt.id] = sel.value; refreshPlan(); });
          control = el("div", {}, [el("strong", { text: loc.title }), sel]);
        } else {
          const inp = el("input", { type: "number", class: "option-control", value: String(cur), min: opt.min, max: opt.max, step: opt.type === "float" ? "0.5" : "1" });
          inp.addEventListener("change", () => {
            const parsed = opt.type === "float" ? parseFloat(inp.value) : parseInt(inp.value, 10);
            if (!Number.isNaN(parsed)) { state.config.options[opt.id] = parsed; refreshPlan(); }
          });
          control = el("div", {}, [el("strong", { text: loc.title }), inp]);
        }
        list.appendChild(el("div", { class: `option-card${opt.type === "bool" && cur !== opt.default ? " selected" : ""}` }, [
          el("div", { class: "option-head" }, [
            control,
            el("span", { class: riskPillClass(opt.risk_level), text: `${ui("risk_lbl")}: ${locRisk(opt.risk_level)}` }),
          ]),
          el("p", { class: "option-meta", text: `${ui("purpose")}: ${loc.description}` }),
          loc.prerequisites && loc.prerequisites.length
            ? el("p", { class: "option-meta", text: `${ui("prereqs")}: ${loc.prerequisites.join("; ")}` })
            : null,
          el("p", { class: "option-meta", text: `${ui("impact")}: ${loc.impact} (${ui("default_lbl")}: ${JSON.stringify(opt.default)})` }),
        ]));
      }
      body.appendChild(list);
    }
  } else {
    body.appendChild(el("pre", { class: "code-box", text: state.plan ? state.plan.compose_command : "" }));
    body.appendChild(el("button", { type: "button", class: "btn btn-primary", text: ui("nav_plan") }));
    body.lastChild.addEventListener("click", () => showView("plan"));
  }

  document.getElementById("wizard-prev").disabled = state.wizardStep === 0;
  document.getElementById("wizard-next").disabled = state.wizardStep === labels.length - 1;
  renderWizardValidation();
}

function renderPlan() {
  if (!state.plan) return;
  document.getElementById("plan-compose-cmd").textContent = state.plan.compose_command;

  const issues = document.getElementById("plan-issues");
  clear(issues);
  const errors = locList("errors", state.plan.validation.errors);
  const warnings = locList("warnings", state.plan.validation.warnings);
  const confs = state.plan.validation.requires_confirmations;
  const confReasons = locList("confirmation_reasons", confs.map((c) => c.reason));
  if (errors.length) {
    issues.appendChild(el("div", { class: "alert alert-error" }, [
      el("strong", { text: `${ui("plan_errors")}: ` }),
      el("ul", {}, errors.map((e) => el("li", { text: e }))),
    ]));
  }
  if (warnings.length) {
    issues.appendChild(el("div", { class: "alert alert-warn" }, [
      el("strong", { text: `${ui("plan_warnings")}: ` }),
      el("ul", {}, warnings.map((w) => el("li", { text: w }))),
    ]));
  }
  if (confs.length) {
    issues.appendChild(el("div", { class: "alert alert-warn" }, [
      el("strong", { text: `${ui("plan_confirmations")}: ` }),
      el("ul", {}, confs.map((c, idx) => el("li", { text: `[${locRisk(c.risk_level)}] ${c.id}: ${confReasons[idx]}` }))),
    ]));
  }

  const ovBox = document.getElementById("plan-overrides-table");
  clear(ovBox);
  const entries = Object.entries(state.plan.env_changes_vs_example || {});
  if (!entries.length) {
    ovBox.appendChild(el("p", { class: "muted", text: ui("plan_no_changes") }));
  } else {
    const tbody = el("tbody");
    for (const [k, v] of entries) {
      tbody.appendChild(el("tr", {}, [el("td", {}, [el("code", { text: k })]), el("td", { text: String(v) })]));
    }
    ovBox.appendChild(el("table", {}, [
      el("thead", {}, [el("tr", {}, [el("th", { text: ui("col_key") }), el("th", { text: ui("col_value") })])]),
      tbody,
    ]));
  }

  const sl = document.getElementById("plan-steps-list");
  clear(sl);
  for (const s of locList("manual_next_steps", state.plan.manual_next_steps || [])) {
    sl.appendChild(el("li", { text: s }));
  }
}

function renderAll() {
  applyStaticLabels();
  renderDashboard();
  renderWizard();
  renderPlan();
}

function showLogin() {
  document.getElementById("login-screen").classList.remove("hidden");
  document.getElementById("app-shell").classList.add("hidden");
}

function showApp() {
  document.getElementById("login-screen").classList.add("hidden");
  document.getElementById("app-shell").classList.remove("hidden");
}

async function loadBootstrap() {
  const res = await apiFetch(`/api/bootstrap?lang=${encodeURIComponent(state.lang)}`);
  if (!res.ok) {
    showLogin();
    return false;
  }
  state.schema = res.data.schema;
  state.catalogs = res.data.i18n;
  state.status = res.data.status;
  state.config = res.data.defaults;
  showApp();
  await refreshPlan();
  renderWizard();
  return true;
}

async function downloadExport(kind) {
  const res = await apiFetch("/api/export", {
    method: "POST",
    body: JSON.stringify({ kind, config: state.config }),
  });
  if (!res.ok) {
    const box = document.getElementById("global-alert");
    box.textContent = res.data.error || "Export failed";
    box.classList.remove("hidden");
    return;
  }
  const text = JSON.stringify(res.data, null, 2) + "\n";
  const blob = new Blob([text], { type: "application/json" });
  const filename = kind === "plan" ? "installer-plan.json" : "installer-config.json";
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.rel = "noopener";
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 60000);
  const statusEl = document.getElementById("export-status");
  statusEl.textContent = ui("export_prepared").replace("{file}", filename).replace("{bytes}", String(blob.size));
  statusEl.classList.remove("hidden");
}

function bindEvents() {
  document.querySelectorAll("[data-lang]").forEach((btn) => {
    btn.addEventListener("click", () => setLang(btn.getAttribute("data-lang")));
  });
  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.addEventListener("click", () => showView(btn.getAttribute("data-view")));
  });
  document.getElementById("wizard-prev").addEventListener("click", () => {
    if (state.wizardStep > 0) { state.wizardStep -= 1; renderWizard(); }
  });
  document.getElementById("wizard-next").addEventListener("click", () => {
    if (state.wizardStep < 4) { state.wizardStep += 1; renderWizard(); }
  });
  document.getElementById("copy-cmd-btn").addEventListener("click", async () => {
    const cmd = document.getElementById("plan-compose-cmd").textContent;
    if (navigator.clipboard && cmd) {
      await navigator.clipboard.writeText(cmd).catch(() => {});
      const b = document.getElementById("copy-cmd-btn");
      b.textContent = ui("copied");
      setTimeout(() => { b.textContent = ui("copy"); }, 1500);
    }
  });
  document.getElementById("download-config-btn").addEventListener("click", () => downloadExport("config"));
  document.getElementById("download-plan-btn").addEventListener("click", () => downloadExport("plan"));
  document.getElementById("logout-btn").addEventListener("click", async () => {
    await apiFetch("/api/auth/logout", { method: "POST", body: "{}" });
    state.csrf = "";
    state.schema = null;
    state.catalogs = {};
    state.status = null;
    state.config = null;
    state.plan = null;
    document.getElementById("global-alert").classList.add("hidden");
    document.getElementById("login-error").classList.add("hidden");
    document.getElementById("export-status").classList.add("hidden");
    updateValidPill();
    showLogin();
  });
  document.getElementById("login-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const inp = document.getElementById("token-input");
    const err = document.getElementById("login-error");
    err.classList.add("hidden");
    const res = await apiFetch("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({ token: inp.value.trim() }),
    });
    inp.value = "";
    if (!res.ok) {
      err.textContent = ui("login_invalid");
      err.classList.remove("hidden");
      return;
    }
    state.csrf = res.data.csrf_token || "";
    await loadBootstrap();
  });
}

(async function init() {
  bindEvents();
  setLang("en");
  const sess = await apiFetch("/api/auth/session");
  if (sess.ok && sess.data.authenticated) {
    state.csrf = sess.data.csrf_token || "";
    await loadBootstrap();
  } else {
    showLogin();
  }
})();
