const STORAGE_KEY = "downstream_bearer_token";

const state = {
  token: sessionStorage.getItem(STORAGE_KEY) || "",
  schema: null,
  configVersion: null,
  configData: null,
};

const els = {
  authForm: document.getElementById("auth-form"),
  tokenInput: document.getElementById("api-token-input"),
  logoutBtn: document.getElementById("auth-logout"),
  versionBadge: document.getElementById("version-badge"),
  statusBanner: document.getElementById("status-banner"),
  errorBanner: document.getElementById("error-banner"),
  configLoading: document.getElementById("config-loading"),
  configForm: document.getElementById("config-form"),
  saveConfigBtn: document.getElementById("save-config-btn"),
  reloadConfigBtn: document.getElementById("reload-config-btn"),
  reloadSecretsBtn: document.getElementById("reload-secrets-btn"),
  secretsEmpty: document.getElementById("secrets-empty"),
  secretsTable: document.getElementById("secrets-table"),
  secretsTbody: document.getElementById("secrets-tbody"),
  credForm: document.getElementById("cred-form"),
  cookieForm: document.getElementById("cookie-form"),
  cdmForm: document.getElementById("cdm-form"),
  reloadAdaptersBtn: document.getElementById("reload-adapters-btn"),
  adaptersEmpty: document.getElementById("adapters-empty"),
  adaptersList: document.getElementById("adapters-list"),
  reloadJobsBtn: document.getElementById("reload-jobs-btn"),
  jobsEmpty: document.getElementById("jobs-empty"),
  jobsTable: document.getElementById("jobs-table"),
  jobsTbody: document.getElementById("jobs-tbody"),
};

function clearBanners() {
  els.statusBanner.hidden = true;
  els.statusBanner.textContent = "";
  els.errorBanner.hidden = true;
  els.errorBanner.textContent = "";
}

function showStatus(message) {
  els.errorBanner.hidden = true;
  els.statusBanner.textContent = message;
  els.statusBanner.hidden = false;
}

function showError(message) {
  els.statusBanner.hidden = true;
  els.errorBanner.textContent = message;
  els.errorBanner.hidden = false;
}

async function apiFetch(path, options = {}) {
  if (!state.token) {
    throw new Error("Enter your Bearer API token to connect.");
  }
  const headers = {
    Authorization: `Bearer ${state.token}`,
    ...(options.body ? { "Content-Type": "application/json" } : {}),
    ...(options.headers || {}),
  };
  const resp = await fetch(path, { ...options, headers });
  let payload = null;
  if (resp.status !== 204) {
    try {
      payload = await resp.json();
    } catch {
      payload = null;
    }
  }
  if (!resp.ok) {
    const detail = payload?.detail || `HTTP ${resp.status}`;
    const err = new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
    err.status = resp.status;
    throw err;
  }
  return payload;
}

function resolveSchemaNode(node, root) {
  if (!node || typeof node !== "object") return {};
  if (node.$ref) {
    const key = node.$ref.replace("#/$defs/", "");
    return resolveSchemaNode(root.$defs?.[key] || {}, root);
  }
  if (Array.isArray(node.anyOf)) {
    const nonNull = node.anyOf.find((n) => n.type !== "null");
    if (nonNull) return { ...node, ...resolveSchemaNode(nonNull, root) };
  }
  return node;
}

function createFieldControl(path, labelText, propSchema, value) {
  const wrapper = document.createElement("div");
  wrapper.className = "field";
  const inputId = `cfg-${path.replace(/[^a-zA-Z0-9_-]/g, "_")}`;

  const label = document.createElement("label");
  label.htmlFor = inputId;
  label.textContent = labelText;

  let control;
  if (propSchema.type === "boolean") {
    wrapper.classList.add("checkbox-field");
    control = document.createElement("input");
    control.type = "checkbox";
    control.checked = Boolean(value);
    control.dataset.fieldType = "boolean";
    wrapper.append(control, label);
  } else if (Array.isArray(propSchema.enum)) {
    control = document.createElement("select");
    control.dataset.fieldType = "string";
    for (const opt of propSchema.enum) {
      const o = document.createElement("option");
      o.value = String(opt);
      o.textContent = String(opt);
      if (String(value) === String(opt)) o.selected = true;
      control.appendChild(o);
    }
    wrapper.append(label, control);
  } else if (propSchema.type === "integer" || propSchema.type === "number") {
    control = document.createElement("input");
    control.type = "number";
    control.step = propSchema.type === "integer" ? "1" : "any";
    if (propSchema.minimum !== undefined) control.min = String(propSchema.minimum);
    if (propSchema.maximum !== undefined) control.max = String(propSchema.maximum);
    control.value = value ?? "";
    control.dataset.fieldType = propSchema.type;
    wrapper.append(label, control);
  } else if (propSchema.type === "object") {
    control = document.createElement("textarea");
    control.rows = 3;
    control.value = JSON.stringify(value ?? {}, null, 2);
    control.dataset.fieldType = "json";
    wrapper.append(label, control);
  } else {
    control = document.createElement("input");
    control.type = "text";
    control.value = value ?? "";
    control.dataset.fieldType = "string";
    wrapper.append(label, control);
  }

  control.id = inputId;
  control.dataset.fieldPath = path;
  return wrapper;
}

function renderSchemaForm() {
  els.configForm.innerHTML = "";
  const root = state.schema;
  const cfg = state.configData || {};
  const topProps = root?.properties || {};

  const scalarFields = [];
  for (const [key, rawProp] of Object.entries(topProps)) {
    const resolved = resolveSchemaNode(rawProp, root);
    if (resolved.type === "object" && resolved.properties) {
      const fieldset = document.createElement("fieldset");
      fieldset.className = "schema-group";
      const legend = document.createElement("legend");
      legend.textContent = resolved.title || key;
      const grid = document.createElement("div");
      grid.className = "field-grid";
      const sectionVal = cfg[key] || {};
      for (const [subKey, subRaw] of Object.entries(resolved.properties)) {
        const subResolved = resolveSchemaNode(subRaw, root);
        grid.appendChild(
          createFieldControl(`${key}.${subKey}`, subResolved.title || subKey, subResolved, sectionVal[subKey])
        );
      }
      fieldset.append(legend, grid);
      els.configForm.appendChild(fieldset);
    } else {
      scalarFields.push([key, resolved]);
    }
  }

  if (scalarFields.length > 0) {
    const general = document.createElement("fieldset");
    general.className = "schema-group";
    const legend = document.createElement("legend");
    legend.textContent = "General & References";
    const grid = document.createElement("div");
    grid.className = "field-grid";
    for (const [key, resolved] of scalarFields) {
      grid.appendChild(createFieldControl(key, resolved.title || key, resolved, cfg[key]));
    }
    general.append(legend, grid);
    els.configForm.prepend(general);
  }

  els.configLoading.hidden = true;
  els.configForm.hidden = false;
}

function collectConfigUpdates() {
  const updates = {};
  const controls = els.configForm.querySelectorAll("[data-field-path]");
  for (const el of controls) {
    const path = el.dataset.fieldPath;
    const type = el.dataset.fieldType;
    let val;
    if (type === "boolean") {
      val = el.checked;
    } else if (type === "integer") {
      val = el.value === "" ? null : Number.parseInt(el.value, 10);
    } else if (type === "number") {
      val = el.value === "" ? null : Number.parseFloat(el.value);
    } else if (type === "json") {
      val = JSON.parse(el.value || "{}");
    } else {
      val = el.value === "" ? null : el.value;
    }
    const parts = path.split(".");
    if (parts.length === 1) {
      updates[parts[0]] = val;
    } else {
      updates[parts[0]] = updates[parts[0]] || {};
      updates[parts[0]][parts[1]] = val;
    }
  }
  return updates;
}

async function loadConfig() {
  els.configLoading.textContent = "Loading configuration schema...";
  els.configLoading.hidden = false;
  els.configForm.hidden = true;
  const [schema, snap] = await Promise.all([apiFetch("/api/v1/config/schema"), apiFetch("/api/v1/config")]);
  state.schema = schema;
  state.configVersion = snap.version;
  state.configData = snap.config;
  renderSchemaForm();
}

async function saveConfig() {
  clearBanners();
  try {
    const updates = collectConfigUpdates();
    const snap = await apiFetch("/api/v1/config", {
      method: "PUT",
      body: JSON.stringify({ expected_version: state.configVersion, updates }),
    });
    state.configVersion = snap.version;
    state.configData = snap.config;
    renderSchemaForm();
    showStatus("Saved configuration to config.yaml.");
  } catch (err) {
    if (err.status === 409) {
      showError("Conflict detected: config.yaml was modified externally. Click 'Reload from disk' to keep hand edits.");
    } else {
      showError(`Save failed: ${err.message}`);
    }
  }
}

async function loadSecrets() {
  const res = await apiFetch("/api/v1/secrets");
  const items = res.items || [];
  els.secretsTbody.innerHTML = "";
  if (items.length === 0) {
    els.secretsEmpty.hidden = false;
    els.secretsTable.hidden = true;
    return;
  }
  for (const item of items) {
    const tr = document.createElement("tr");
    const cells = [item.kind, item.name, item.ref, `${item.size_bytes} B`];
    for (const text of cells) {
      const td = document.createElement("td");
      td.textContent = text;
      tr.appendChild(td);
    }
    const actTd = document.createElement("td");
    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "btn";
    delBtn.textContent = "Delete";
    delBtn.addEventListener("click", async () => {
      clearBanners();
      try {
        await apiFetch(`/api/v1/secrets/${encodeURIComponent(item.kind)}/${encodeURIComponent(item.name)}`, {
          method: "DELETE",
        });
        showStatus(`Deleted ${item.ref}.`);
        await loadSecrets();
      } catch (err) {
        showError(`Delete failed: ${err.message}`);
      }
    });
    actTd.appendChild(delBtn);
    tr.appendChild(actTd);
    els.secretsTbody.appendChild(tr);
  }
  els.secretsEmpty.hidden = true;
  els.secretsTable.hidden = false;
}

async function loadAdapters() {
  const res = await apiFetch("/api/v1/adapters");
  const tags = res.adapters || [];
  els.adaptersList.innerHTML = "";
  if (tags.length === 0) {
    els.adaptersEmpty.hidden = false;
    els.adaptersList.hidden = true;
    return;
  }
  for (const tag of tags) {
    const li = document.createElement("li");
    li.className = "adapter-item";
    const span = document.createElement("strong");
    span.textContent = tag;
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn";
    btn.textContent = "Reload";
    btn.addEventListener("click", async () => {
      clearBanners();
      try {
        const rel = await apiFetch(`/api/v1/adapters/${encodeURIComponent(tag)}/reload`, { method: "POST" });
        showStatus(`Reloaded ${rel.service} (generation ${rel.generation}).`);
      } catch (err) {
        showError(`Reload failed for ${tag}: ${err.message}`);
      }
    });
    li.append(span, btn);
    els.adaptersList.appendChild(li);
  }
  els.adaptersEmpty.hidden = true;
  els.adaptersList.hidden = false;
}

async function loadJobs() {
  const res = await apiFetch("/api/v1/jobs");
  const jobs = res.jobs || [];
  els.jobsTbody.innerHTML = "";
  if (jobs.length === 0) {
    els.jobsEmpty.hidden = false;
    els.jobsTable.hidden = true;
    return;
  }
  for (const job of jobs) {
    const tr = document.createElement("tr");
    const vals = [
      job.job_id,
      job.service,
      job.title,
      `${job.request_origin} / ${job.import_owner}`,
      job.state,
      job.checkpoint_stage,
    ];
    for (const v of vals) {
      const td = document.createElement("td");
      td.textContent = String(v ?? "");
      tr.appendChild(td);
    }
    const actTd = document.createElement("td");
    if (job.state === "failed") {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn";
      btn.textContent = "Retry";
      btn.addEventListener("click", async () => {
        clearBanners();
        try {
          await apiFetch(`/api/v1/jobs/${encodeURIComponent(job.job_id)}/retry`, { method: "POST" });
          showStatus(`Re-queued ${job.job_id}.`);
          await loadJobs();
        } catch (err) {
          showError(`Retry failed: ${err.message}`);
        }
      });
      actTd.appendChild(btn);
    }
    tr.appendChild(actTd);
    els.jobsTbody.appendChild(tr);
  }
  els.jobsEmpty.hidden = true;
  els.jobsTable.hidden = false;
}

async function connectAndLoad() {
  clearBanners();
  try {
    const sys = await apiFetch("/api/v1/system");
    els.versionBadge.textContent = `v${sys.version} · Python ${sys.python_version}`;
    els.logoutBtn.hidden = false;
    await Promise.all([loadConfig(), loadSecrets(), loadAdapters(), loadJobs()]);
  } catch (err) {
    els.versionBadge.textContent = "Disconnected";
    showError(`Connection failed: ${err.message}`);
  }
}

// Accessible tabs with keyboard ArrowLeft / ArrowRight navigation
const tabs = Array.from(document.querySelectorAll('[role="tab"]'));
const panels = Array.from(document.querySelectorAll('[role="tabpanel"]'));

function activateTab(tab) {
  for (const t of tabs) {
    const active = t === tab;
    t.setAttribute("aria-selected", String(active));
    t.tabIndex = active ? 0 : -1;
  }
  const targetId = tab.getAttribute("aria-controls");
  for (const p of panels) {
    p.hidden = p.id !== targetId;
  }
}

for (const tab of tabs) {
  tab.addEventListener("click", () => activateTab(tab));
  tab.addEventListener("keydown", (e) => {
    const idx = tabs.indexOf(tab);
    if (e.key === "ArrowRight") {
      const next = tabs[(idx + 1) % tabs.length];
      activateTab(next);
      next.focus();
    } else if (e.key === "ArrowLeft") {
      const prev = tabs[(idx - 1 + tabs.length) % tabs.length];
      activateTab(prev);
      prev.focus();
    }
  });
}

els.authForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  state.token = els.tokenInput.value.trim();
  els.tokenInput.value = "";
  sessionStorage.setItem(STORAGE_KEY, state.token);
  await connectAndLoad();
});

els.logoutBtn.addEventListener("click", () => {
  state.token = "";
  sessionStorage.removeItem(STORAGE_KEY);
  els.logoutBtn.hidden = true;
  els.versionBadge.textContent = "Disconnected";
  els.configForm.hidden = true;
  els.configLoading.textContent = "Signed out. Enter your Bearer API token to reconnect.";
  els.configLoading.hidden = false;
  clearBanners();
});

els.saveConfigBtn.addEventListener("click", saveConfig);
els.reloadConfigBtn.addEventListener("click", async () => {
  clearBanners();
  try {
    await loadConfig();
    showStatus("Reloaded latest configuration from disk.");
  } catch (err) {
    showError(`Reload failed: ${err.message}`);
  }
});
els.reloadSecretsBtn.addEventListener("click", () => loadSecrets().catch((e) => showError(e.message)));
els.reloadAdaptersBtn.addEventListener("click", () => loadAdapters().catch((e) => showError(e.message)));
els.reloadJobsBtn.addEventListener("click", () => loadJobs().catch((e) => showError(e.message)));

els.credForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  clearBanners();
  const name = document.getElementById("cred-name").value.trim();
  const value = document.getElementById("cred-value").value || null;
  const username = document.getElementById("cred-username").value || null;
  const password = document.getElementById("cred-password").value || null;
  try {
    const meta = await apiFetch(`/api/v1/secrets/credentials/${encodeURIComponent(name)}`, {
      method: "PUT",
      body: JSON.stringify({ value, username, password }),
    });
    els.credForm.reset();
    showStatus(`Stored ${meta.ref}.`);
    await loadSecrets();
  } catch (err) {
    showError(`Credential upload failed: ${err.message}`);
  }
});

els.cookieForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  clearBanners();
  const provider = document.getElementById("cookie-provider").value.trim();
  const content = document.getElementById("cookie-content").value;
  try {
    const meta = await apiFetch(`/api/v1/secrets/cookies/${encodeURIComponent(provider)}`, {
      method: "PUT",
      body: JSON.stringify({ content }),
    });
    els.cookieForm.reset();
    showStatus(`Stored ${meta.ref}.`);
    await loadSecrets();
  } catch (err) {
    showError(`Cookie upload failed: ${err.message}`);
  }
});

els.cdmForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  clearBanners();
  const name = document.getElementById("cdm-name").value.trim();
  const format = document.getElementById("cdm-format").value;
  const file = document.getElementById("cdm-file").files?.[0];
  if (!file) {
    showError("Choose a .wvd or .prd file first.");
    return;
  }
  try {
    const bytes = new Uint8Array(await file.arrayBuffer());
    let bin = "";
    for (const b of bytes) bin += String.fromCharCode(b);
    const meta = await apiFetch(`/api/v1/secrets/cdms/${encodeURIComponent(name)}`, {
      method: "PUT",
      body: JSON.stringify({ format, content_b64: btoa(bin) }),
    });
    els.cdmForm.reset();
    showStatus(`Stored ${meta.ref}.`);
    await loadSecrets();
  } catch (err) {
    showError(`CDM upload failed: ${err.message}`);
  }
});

if (state.token) {
  connectAndLoad();
}
