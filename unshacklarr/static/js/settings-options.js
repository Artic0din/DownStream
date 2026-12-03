/* The command a download starts as: for every series, and for each service's. */
const argsOf = (opts) => Object.entries(opts || {}).flatMap(([f, v]) => v === true ? [f] : v === false || v === "" || v == null ? [] : [f, /\s/.test(v) ? `"${v}"` : String(v)]);
function renderCommands() {
  const box = $("#dx-cmd");
  if (!box || !S.config.defaults) return;
  // a ladder picks the video: the options it takes over are left out, its steps said below
  const without = (opts, lad) => lad ? Object.fromEntries(Object.entries(opts).filter(([f]) => !LADDER_FLAGS.includes(f))) : opts;
  const top = ladderNamed(S.config.settings.quality_ladder);
  box.textContent = ["unshackle dl", ...argsOf(without(S.config.defaults, top)), "<service>", "<series>"].join(" ");
  ladderLine(box, top);
  document.querySelectorAll(".dx-svc-cmd").forEach((c) => {
    const l = S.config.service_defaults?.[c.dataset.tag] || {}, lad = ladderNamed(l.ladder || S.config.settings.quality_ladder);
    c.textContent = ["unshackle dl", ...argsOf(without({ ...S.config.defaults, ...l.options }, lad)), c.dataset.tag, ...argsOf(l.service_options), "<series>"].join(" ");
    ladderLine(c, lad);
  });
  document.querySelectorAll(".dx-remote-note").forEach((n) => {  // --remote on, its server's options not listed (Unshackle 6.0.0)
    const l = S.config.service_defaults?.[n.dataset.tag] || {};
    n.hidden = n.dataset.known === "1" || !{ ...S.config.defaults, ...l.options }["--remote"];
  });
}

/* Options per service: defaults < service < series, for every series on that service. */
async function renderServiceDefaults() {
  const all = (S.config.service_defaults ??= {});
  const blocks = [];
  for (const tag of Object.keys(all).sort()) {
    const levels = all[tag];
    levels.options ??= {}; levels.service_options ??= {};
    const own = el("div", { className: "opts" }), dl = el("div", { className: "opts" });
    const specs = await loadServiceOptions(tag).catch(() => []);  // Unshackle down or the service gone: still drawn, so it can be removed
    optionsEditor(dl, S.dlOptions, levels.options);
    optionsEditor(own, specs, levels.service_options, true);
    const count = Object.keys(levels.options).length + Object.keys(levels.service_options).length + (levels.backend ? 1 : 0) + (levels.ladder ? 1 : 0);
    const servers = S.config.settings.backends || [];
    const backend = el("select", { onchange: (e) => { if (e.target.value) levels.backend = e.target.value; else delete levels.backend; dirty(); } },
      el("option", { value: "", textContent: "The main one (Settings › Connections › Unshackle)" }), ...servers.map((b) => el("option", { value: b.name, textContent: b.name })));
    backend.value = levels.backend || "";
    const clash = el("div", { className: "ladder-clash" });
    const clashes = () => ladderClash(clash, ladderNamed(levels.ladder || S.config.settings.quality_ladder), levels.options, renderServiceDefaults);
    const ladder = ladderChips(levels.ladder, S.config.settings.quality_ladder, (v) => {
      if (v) levels.ladder = v; else delete levels.ladder;
      clashes(); dirty();
    });
    clashes();
    blocks.push(el("div", { className: "svc-block" },
      el("div", { className: "svc-block-head" }, el("b", { textContent: svcName(tag) }),
        el("small", { textContent: count ? COUNT.option(count) : "Nothing set yet" }),
        el("button", { className: "btn small", textContent: "Clear cache", title: `Deletes the logins, tokens and sessions Unshackle keeps for ${svcName(tag)}: it logs in again next time`,
          onclick: async (e) => {
            if (!confirmClick(e.target, `Clear ${svcName(tag)} cache? It signs out`)) return;
            e.target.disabled = true;
            try {
              const r = await api(`/api/unshackle/cache/${encodeURIComponent(tag)}/clear`, { method: "POST" });
              toast(`${svcName(tag)} cache cleared: ${r.freed_bytes >= 2 ** 20 ? `${(r.freed_bytes / 2 ** 20).toFixed(0)} MB` : `${Math.ceil(r.freed_bytes / 1024)} KB`} freed`);
            } catch (err) { toast(err.message, true); }
            e.target.disabled = false;
          } }),
        el("button", { className: "btn small danger", textContent: "Remove", onclick: () => { delete all[tag]; dirty(); renderServiceDefaults(); } })),
      el("div", { className: "sx-grid svc-picks" },
        ...(servers.length || levels.backend ? [field("Unshackle server", backend, `Where ${svcName(tag)} downloads.`)] : []),
        field("Quality ladder", ladder, "Default: the one of Settings › Quality & Upgrades › Quality.", clash)),
      el("span", { className: "sub", textContent: "Download options" }), dl,
      el("span", { className: "sub", textContent: trWith("Options of {0}", svcName(tag)) }), own,  // any flag, even none listed (a remote server's)
      el("small", { className: "help dx-remote-note", hidden: true, dataset: { tag, known: specs.some((s) => s.remote) ? "1" : "" },
        textContent: "The remote server's options are not known with this Unshackle: write them as they are." }),
      el("div", { className: "dx-cmd" }, el("span", { textContent: `A ${svcName(tag)} download starts as` }),
        el("code", { className: "dx-svc-cmd", translate: "no", dataset: { tag } }))));
  }
  $("#svc-defaults").replaceChildren(...(blocks.length ? blocks : [el("p", { className: "dx-empty", textContent: "No service has options of its own yet." })]));
  renderCommands();
  $("#svc-add").replaceChildren(el("option", { value: "", textContent: "+ Add a service" }),
    ...S.services.filter((t) => !all[t]).map((t) => el("option", { value: t, textContent: t })));
}
$("#svc-add").onchange = (e) => {
  if (!e.target.value) return;
  S.config.service_defaults[e.target.value] = { options: {}, service_options: {} };
  dirty();
  renderServiceDefaults();
};

/* What Settings' Per service sets for the series' service, so its page shows it applies; one the series sets
   itself replaces it, struck through here. */
function renderInherited(conf) {
  const svc = conf.service, per = S.config.service_defaults?.[svc] || {}, src = `Settings › Downloading › Download options › Per service: ${svcName(svc)}`;
  const layer = (values) => Object.entries(values || {}).filter(([, v]) => v !== false && v !== "" && v != null).map(([f, v]) => [f, v, src]);
  inheritedRows($("#d-inherited"), layer(svc && per.options), conf.options, () => optionsEditor($("#d-opts"), S.dlOptions, conf.options));
  const own = layer(svc && per.service_options);
  inheritedRows($("#d-service-inherited"), own, conf.service_options, () => renderServiceOptions(conf));
  if (own.length) $("#d-service-field").hidden = false;
}
function inheritedRows(root, from, own, redraw) {
  const last = new Map(from.map((x) => [x[0], x]));
  root.replaceChildren(el("span", { className: "inh-label", textContent: "Set for this service" }), ...[...last.values()].map(([flag, value, src]) => {
    const over = flag in own;
    return el("div", { className: `opt inh${over ? " over" : ""}` },
      el("code", { textContent: flag }),
      el("span", { className: "val" }, el("span", { className: "v", textContent: value === true ? "on" : String(value) }),
        el("small", { textContent: over ? `${src} · replaced below for this series` : src })),
      over ? el("span") : el("button", { type: "button", className: "btn small", textContent: "Change", ariaLabel: trWith("Change {0} for this series", flag), title: "Set it differently for this series only",
        onclick: () => { own[flag] = value; dirty(); redraw(); } }));
  }));
  root.hidden = !last.size;
}

function renderSettings() {
  renderServiceDefaults();
  const set = S.config.settings;
  document.querySelectorAll("[data-set]").forEach((f) => {
    const key = f.dataset.set;
    if (key.endsWith("api_key")) {  // never shown back: only whether one is saved
      f.value = "";
      f.placeholder = set[`${key}_set`] ? (f.closest(".sx") ? "Type a new key to replace it" : "Saved (leave empty to keep it)") : "";
    } else f.value = set[key] ?? "";
  });
  settingsCountry?.sync();
  settingsZone?.sync();
  $("#sx-key-saved").hidden = !set.sonarr_api_key_set;
  $("#ux-key-saved").hidden = !set.unshackle_api_key_set;
  renderUnshackleState();
  renderAutomation();
  renderBackends();
  renderSonarrs();
  renderQuality();
  renderImportMode();
  renderUpgradeMode();
  renderLearnWindow();
  $("#sx-tmdb-saved").hidden = !set.tmdb_api_key_set;
  renderSonarrState();
  $("#downloads-input").placeholder = "In DownStream's settings folder";
  showMode();
  $("#countries").value = S.config.tmdb_countries.join(", ");
  renderRegion();
  renderBackups();
  renderOffsite();
  const n = S.config.notifications;
  n.targets ||= [];
  document.querySelectorAll("[data-event]").forEach((c) => { c.checked = (n.events || {})[c.dataset.event] ?? true; });
  document.querySelectorAll("[data-level]").forEach((c) => { c.checked = n[c.dataset.level] ?? true; });
  renderTargets();
  renderNotify();
  $("#debug-mode").checked = set.debug === true;
  renderHistory();
}
$("#tmdb-hint").replaceChildren(...tmdbHint());  // on the page before the settings come: what is under it stays put
$("#debug-mode").onchange = (e) => { S.config.settings.debug = e.target.checked; renderHistory(); dirty(); };
/* Activity history: how much is kept now, against the limits; debug said plainly, since it fills the logs. */
let hsCards = null;
async function loadHistory() {
  try { hsCards = (await api("/api/runs")).filter((c) => c.started); } catch { hsCards = null; }
  renderHistory();
}
function renderHistory() {
  const set = S.config.settings || {}, keep = Number($("#hs-keep").value), days = Number($("#hs-days").value);
  const box = $("#hs-state");
  if (hsCards) {
    const count = (...o) => hsCards.filter((c) => o.includes(c.outcome)).length;
    const done = count("downloaded", "kept", "import"), failed = count("failed", "interrupted"), missing = count("unavailable");
    const oldest = hsCards.map((c) => c.started).sort()[0];
    box.className = "sx-state";  // a count, neither good nor bad
    box.querySelector("b").textContent = hsCards.length ? `${COUNT.download(hsCards.length)} kept` : "Nothing kept yet";
    box.querySelector("small").textContent = hsCards.length ? [done ? `${done} downloaded` : "", failed ? `${failed} failed` : "", missing ? `${missing} not out yet` : "", oldest ? `the oldest ${ago(oldest)}` : ""].filter(Boolean).join(" · ") : "";
  }
  const full = hsCards && keep && hsCards.length >= keep;
  $("#hs-say").textContent = !(keep && days) ? "" : `Keeps the last ${keep} downloads, none older than ${COUNT.day(days)}.`
    + (full ? ` Full now: each new download pushes the oldest out.` : hsCards ? ` Now: ${hsCards.length} of ${keep}.` : "");
  const on = set.debug === true;
  $("#hs-debug-card").classList.toggle("hs-on", on);
  $("#hs-debug-say").replaceChildren(on ? el("span", { className: "hs-warn", textContent: "On: the logs are much longer. Turn it off once the problem is found." })
    : "Off. Turn it on to look into a problem, and send the output with the report.");
}
["#hs-keep", "#hs-days"].forEach((id) => $(id).addEventListener("input", renderHistory));
$("#hs-open").onclick = () => showTab("log");
document.querySelectorAll("[data-set]").forEach((f) => f[f.tagName === "SELECT" ? "onchange" : "oninput"] = () => {
  const key = f.dataset.set;
  S.config.settings[key] = "num" in f.dataset ? Number(f.value) : key === "country" ? f.value.toUpperCase() : f.value.trim();
  dirty();
});
/* The main Sonarr's name: checked as it is typed, like the other Sonarr's names */
$("#sx-name").addEventListener("input", (e) => {
  const v = e.target.value.trim(), help = $("#sx-name-help");
  const why = !v ? "" : (S.config.settings.sonarrs || []).some((i) => i.name === v) ? "Another Sonarr has this name"
    : !/^[A-Za-z][A-Za-z0-9-]{0,23}$/.test(v) ? "A letter, then letters, digits or dashes" : "";
  markInvalid(e.target, help, !!why);
  help.classList.toggle("bad", !!why);
  help.textContent = why || "The name shown on each series to tell the libraries apart when you have more than one Sonarr. Leave empty to use “Sonarr”.";
});
function showMode() {
  $("#unshackle-sec").dataset.mode = $("#mode-select").value;
  pickTile($(".ux-tiles"), $("#mode-select").value);
}
document.querySelectorAll(".ux-tiles .wz-tile").forEach((t) => t.onclick = () => {
  $("#mode-select").value = t.dataset.value;
  $("#mode-select").dispatchEvent(new Event("change"));
});
arrowPicks($(".ux-tiles"));
$("#mode-select").addEventListener("change", showMode);
$("#unshackle-test").onclick = async () => {
  const b = $("#unshackle-test"), box = $("#ux-state"), v = (k) => $(`[data-set=${k}]`).value.trim();
  b.disabled = true;
  box.className = "sx-state";
  box.querySelector("b").textContent = "Testing…";
  box.querySelector("small").textContent = "A first start of Unshackle takes a few seconds";
  try {
    const { services } = await api("/api/unshackle/test", { method: "POST", body: JSON.stringify({
      unshackle_mode: v("unshackle_mode"), unshackle_command: v("unshackle_command"),
      unshackle_url: v("unshackle_url"), unshackle_api_key: v("unshackle_api_key") }) });
    renderUnshackleState({ ...S.health?.unshackle, ok: true, mode: v("unshackle_mode"), services }, true);
  } catch (e) { renderUnshackleState({ ok: false, mode: v("unshackle_mode"), error: e.message }, true); }
  b.disabled = false;
};
$("#sonarr-test").onclick = async () => {
  const b = $("#sonarr-test"), box = $("#sx-state");
  b.disabled = true;
  box.className = "sx-state";
  box.querySelector("b").textContent = "Testing…";
  box.querySelector("small").textContent = $("[data-set=sonarr_url]").value.trim();
  try {
    const { version } = await api("/api/sonarr/test", { method: "POST", body: JSON.stringify({
      sonarr_url: $("[data-set=sonarr_url]").value.trim(), sonarr_api_key: $("[data-set=sonarr_api_key]").value.trim() }) });
    renderSonarrState({ ok: true, version }, true);
  } catch (e) { renderSonarrState({ ok: false, error: e.message }, true); }
  b.disabled = false;
};
/* A new password: its strength while typed (length first, then the kinds of characters), and whether it's typed the same twice. */
function pwStrength(pw) {
  if (!pw) return 0;
  if (pw.length < 8) return 1;
  const kinds = [/[a-z]/, /[A-Z]/, /\d/, /[^A-Za-z\d]/].filter((r) => r.test(pw)).length;
  return Math.min(4, 1 + (pw.length >= 12) + (pw.length >= 16) + (kinds >= 3));
}
function pwCheck() {
  const pw = $("#pw-new").value, again = $("#pw-again").value, score = pwStrength(pw);
  $("#pw-meter").dataset.score = score;
  $("#pw-meter span").textContent = ["", pw.length < 8 ? "Too short" : "Weak", "Fair", "Good", "Strong"][score];
    $("#pw-new").classList.toggle("good", pw.length >= 8);
  const same = again && again === pw, typing = again && !same && pw.startsWith(again);  // still typing it: neither yet
  $("#pw-again").classList.toggle("good", !!same);
  markInvalid($("#pw-new"), null, pw.length > 0 && pw.length < 8);  // the state said to a screen reader too, not only in red
  markInvalid($("#pw-again"), $("#pw-match"), !!again && !same && !typing);
  $("#pw-match").className = `pw-match ${!again || typing ? "" : same ? "good" : "bad"}`;
  $("#pw-match").replaceChildren(...(!again || typing ? [] : same ? [icon("check", "inl"), "Passwords match"] : ["Passwords do not match"]));
}
$("#pw-new").oninput = $("#pw-again").oninput = $("#pw-current").oninput = (e) => { pwClear(e.target.id); pwCheck(); };  // only the field edited loses its mistake
/* Account: a mistake said on its field when the button is pressed (a button that stays off says nothing); the session in words. */
const PW_SAYS = { "pw-current": "pw-current-say", "pw-new": "pw-new-say", "pw-again": "pw-match" };
function pwClear(only = null) {
  for (const [id, say] of Object.entries(PW_SAYS)) {
    if (only && id !== only) continue;
    markInvalid($(`#${id}`), $(`#${say}`), false);
    if (id !== "pw-again") $(`#${say}`).textContent = "";
  }
}
function pwMistake() {
  const pw = $("#pw-new").value;
  return !$("#pw-current").value ? ["pw-current", "Enter your current password"]
    : pw.length < 8 ? ["pw-new", "Password must be at least 8 characters"]
    : pw !== $("#pw-again").value ? ["pw-again", "Passwords do not match"] : null;
}
$("#pw-change").onclick = async () => {
  const b = $("#pw-change"), mistake = pwMistake();
  pwClear();
  if (mistake) {
    const [id, text] = mistake, say = $(`#${PW_SAYS[id]}`);
    say.className = "pw-match bad"; say.textContent = text;
    markInvalid($(`#${id}`), say);
    return $(`#${id}`).focus();
  }
  b.disabled = true;
  try {
    await api("/api/password", { method: "POST", body: JSON.stringify({ current: $("#pw-current").value, new: $("#pw-new").value }) });
    $("#pw-current").value = $("#pw-new").value = $("#pw-again").value = "";
    pwCheck();
    b.replaceChildren(icon("check", "inl"), "Changed");
    setTimeout(() => { b.textContent = "Change the password"; }, 2500);
    loadAccount();
  } catch (e) {
    if (/current password/i.test(errorDetail(e))) {
      markInvalid($("#pw-current"), $("#pw-current-say")); $("#pw-current-say").className = "pw-match bad"; $("#pw-current-say").textContent = e.message; $("#pw-current").focus();
    } else toast(e.message, true);
  }
  b.disabled = false;
};
async function loadAccount() {
  let s;
  try { s = await api("/api/session"); } catch { return; }
  const until = s.expires ? new Date(s.expires * 1000).toLocaleDateString(LOCALE, { day: "numeric", month: "long" }) : "";
  // Let in by the reverse proxy, with no session of its own here: logging out is done there
  $("#ac-state b").textContent = s.proxy_user && !s.expires ? `Signed in by your reverse proxy as ${s.proxy_user}` : "Signed in on this device";
  $("#logout").hidden = Boolean(s.proxy_user && !s.expires);
  $("#ac-state small").textContent = [until && `until ${until}`, s.password_changed ? `password changed ${ago(s.password_changed)}` : "password set at the first run"].filter(Boolean).join(" · ");
  akShow(s.api_key);
}
/* Account, API key: shown once, in the command that uses it; afterwards only "✓ Saved" (the server keeps its hash). */
function akShow(k, key) {
  const set = !!k?.set;
  $("#ak-saved").hidden = $("#ak-delete").hidden = $("#ak-show").hidden = !set;
  $("#ak-new").textContent = set ? "Replace the key" : "Create a key";
  $("#ak-delete").dataset.sure = "";
  $("#ak-pass-row").hidden = true; $("#ak-pass").value = ""; akPassSay();
  $("#ak-delete").textContent = "Delete the key";
  $("#ak-cmd").textContent = `curl -H "X-Api-Key: ${key || "<your key>"}" ${location.origin}/api/v1/status`;
  $("#ak-say").className = `pw-match ${key ? "bad" : ""}`;
  $("#ak-say").textContent = key ? "Copy it now: it will not be shown again." : set && k.created ? `Created ${ago(k.created)}` : "";
}
function akPassSay(text) {
  markInvalid($("#ak-pass"), $("#ak-pass-say"), !!text);
  $("#ak-pass-say").className = `pw-match ${text ? "bad" : ""}`;
  $("#ak-pass-say").textContent = text || ($("#ak-saved").hidden ? "Asked again before a key is made." : "Asked again: the old key stops working.");
}
/* A new key: the password first (a session left open must not be enough), then the key, once. */
$("#ak-new").onclick = async () => {
  if ($("#ak-pass-row").hidden) { $("#ak-pass-row").hidden = false; akPassSay(); return $("#ak-pass").focus(); }
  if (!$("#ak-pass").value) { akPassSay("Type your password first"); return $("#ak-pass").focus(); }
  try {
    const r = await api("/api/api-key/new", { method: "POST", body: JSON.stringify({ password: $("#ak-pass").value }) });
    akShow({ set: true, created: r.created }, r.key);
  } catch (e) {
    if (/password/i.test(errorDetail(e))) { akPassSay(e.message); $("#ak-pass").select(); } else toast(e.message, true);
  }
};
$("#ak-pass").oninput = () => akPassSay();
$("#ak-pass").onkeydown = (e) => { if (e.key === "Enter") $("#ak-new").click(); };
$("#ak-delete").onclick = async (e) => {
  const b = e.currentTarget;
  if (!confirmClick(b, "Delete the key? Programs using it will stop working")) return;
  try { await api("/api/api-key/delete", { method: "POST" }); akShow({ set: false }); }
  catch (err) { toast(err.message, true); }
};
$("#ak-cmd").after((() => {
  const copy = el("button", { type: "button", className: "jact", ariaLabel: "Copy the command",
    onclick: () => navigator.clipboard.writeText($("#ak-cmd").textContent).then(() => toast("Command copied"), () => toast("The browser refused to copy", true)) });
  copy.innerHTML = ICON_COPY;
  return copy;
})());
$("#ac-others").onclick = async (e) => {
  const b = e.currentTarget;
  if (!confirmClick(b, "Sign out other devices? They sign in again")) return;
  try { await api("/api/logout-others", { method: "POST" }); b.replaceChildren(icon("check", "inl"), "Others signed out"); loadAccount(); }
  catch (err) { toast(err.message, true); }
};
$("#ac-reset").after((() => {
  const copy = el("button", { type: "button", className: "jact", ariaLabel: "Copy the command",
    onclick: () => navigator.clipboard.writeText($("#ac-reset").textContent).then(() => toast("Command copied"), () => toast("The browser refused to copy", true)) });
  copy.innerHTML = ICON_COPY;
  return copy;
})());
/* Account, backup: the settings to a file and back, the password asked first (the file holds the keys). */
/* Account, automatic backups: the saved ones, newest first, each downloaded with the password (it holds the keys). */
function renderBackups() {
  const saved = S.backups?.saved || [];
  $("#bk-saved").hidden = !saved.length;
  if (!saved.length) return;
  const when = (at) => new Date(at).toLocaleString(LOCALE, { dateStyle: "medium", timeStyle: "short" });
  $("#bk-saved-head").replaceChildren("Saved backups", el("small", { textContent: ` · ${saved.length} in ${S.backups.folder}` }));
  $("#bk-list").replaceChildren(...saved.map((f) => el("div", { className: "bk-row" },
    el("span", { textContent: when(f.at) }), el("small", { textContent: `${Math.max(1, Math.round(f.size / 1024))} KB` }),
    el("button", { className: "btn small", type: "button", textContent: "Download", ariaLabel: trWith("Download backup from {0}", when(f.at)), onclick: () => backupFile(f.name) }))));
}
/* Account, backups sent elsewhere: WebDAV or S3, its fields, the passphrase, and how the last one went. Saved with
   its own button and the password, never by the settings' Save: a session alone must not send the keys elsewhere. */
let boKind = null;
function renderOffsite() {
  const set = S.config.settings;
  if (boKind === null) {
    boKind = set.backup_remote || "";
    $("#bo-url").value = set.backup_remote_url || ""; $("#bo-bucket").value = set.backup_remote_bucket || "";
    $("#bo-user").value = set.backup_remote_user || ""; $("#bo-region").value = set.backup_remote_region || "";
  }
  const s3 = boKind === "s3";
  $("#bo-kind").replaceChildren(...[["", "Off"], ["webdav", "WebDAV"], ["s3", "S3-compatible"]].map(([v, label]) => el("button", {
    type: "button", textContent: label, ariaPressed: String(boKind === v),
    onclick: () => { boKind = v; renderOffsite(); } })));
  $("#bo-fields").hidden = !boKind && !set.backup_remote;
  $("#bo-fields .sx-grid").hidden = !boKind;
  document.querySelectorAll(".bo-s3").forEach((x) => x.hidden = !s3);
  $("#bo-url-l").textContent = s3 ? "Endpoint URL" : "Folder URL";
  $("#bo-url").placeholder = s3 ? "https://s3.eu-west-3.amazonaws.com" : "https://cloud.example.com/remote.php/dav/files/me/backups";
  $("#bo-url-help").textContent = s3 ? "Backblaze B2, Cloudflare R2, Wasabi, Scaleway, OVH, AWS or MinIO." : "Nextcloud, Synology, QNAP, kDrive, pCloud… The folder must already exist.";
  $("#bo-user-l").textContent = s3 ? "Access key" : "User name";
  $("#bo-user-help").textContent = s3 ? "" : "Leave empty if the folder needs no sign-in.";
  $("#bo-secret-l").textContent = s3 ? "Secret key" : "Password";
  $("#bo-secret-help").textContent = s3 ? (set.backup_remote_secret_set ? "Leave empty to keep the saved one." : "")
    : set.backup_remote_secret_set ? "An app password is safer than your account's password. Leave empty to keep the saved one."
    : "An app password is safer than your account's password.";
  $("#bo-secret-saved").hidden = !set.backup_remote_secret_set;
  $("#bo-pass-saved").hidden = !set.backup_passphrase_set;
  $("#bo-pass-help").textContent = set.backup_passphrase_set
    ? "At least 12 characters. It encrypts the backups, and you need it to restore one: keep it somewhere safe, outside this server. Leave empty to keep the saved one."
    : "At least 12 characters. It encrypts the backups, and you need it to restore one: keep it somewhere safe, outside this server.";
  $("#bo-send").textContent = boKind ? "Save and test" : "Save";
  const last = S.backups?.offsite || {}, when = last.at && new Date(last.at).toLocaleString(LOCALE, { dateStyle: "medium", timeStyle: "short" });
  $("#bo-say").className = `rt-who${last.at && !last.ok ? " status-err" : ""}`;
  $("#bo-say").textContent = !set.backup_remote ? ""
    : !Number(set.backup_every_days) ? "Automatic backups are off: set how often above, or send one now."
    : !last.at ? "Nothing sent yet. The next automatic backup will be sent here."
    : last.ok ? `Last upload: ${when}` : `Last upload failed (${when}): ${last.error}`;
  $("#bo-say").title = last.ok ? last.name : "";
  $("#bo-say").hidden = !$("#bo-say").textContent;
}
const boWrong = (id, text) => {
  const f = $(id), help = f.closest(".field").querySelector("small");
  markInvalid(f, help, true);
  help.dataset.was ??= help.textContent;
  help.textContent = text;
  help.classList.add("status-err");
  f.focus();
  f.addEventListener("input", () => { markInvalid(f, help, false); help.textContent = help.dataset.was; help.classList.remove("status-err"); delete help.dataset.was; }, { once: true });
};
$("#bo-send").onclick = async (e) => {
  const set = S.config.settings, s3 = boKind === "s3";
  if (boKind && !/^https?:\/\/\S+$/.test($("#bo-url").value.trim())) return boWrong("#bo-url", s3 ? "Enter the endpoint URL, starting with https://" : "Enter the folder URL, starting with https://");
  if (s3 && !$("#bo-bucket").value.trim()) return boWrong("#bo-bucket", "Enter the bucket.");
  if (s3 && !$("#bo-user").value.trim()) return boWrong("#bo-user", "Enter the access key.");
  if (s3 && !$("#bo-secret").value && !set.backup_remote_secret_set) return boWrong("#bo-secret", "Enter the secret key.");
  const phrase = $("#bo-pass").value;
  if (boKind && !phrase && !set.backup_passphrase_set) return boWrong("#bo-pass", "Choose a passphrase: the backups are encrypted with it.");
  if (phrase && phrase.length < 12) return boWrong("#bo-pass", "At least 12 characters: a few words are easy to remember.");
  if (!$("#bo-pw").value) return boWrong("#bo-pw", "Type your password first.");
  e.target.disabled = true;
  try {
    const settings = { backup_remote: boKind, backup_remote_url: $("#bo-url").value, backup_remote_bucket: $("#bo-bucket").value,
      backup_remote_user: $("#bo-user").value, backup_remote_secret: $("#bo-secret").value, backup_remote_region: $("#bo-region").value,
      backup_passphrase: $("#bo-pass").value };
    const r = await api("/api/backup/offsite", { method: "POST", body: JSON.stringify({ password: $("#bo-pw").value, settings }) });
    const clean = savedUnits.settings === JSON.stringify(S.config.settings);  // no other settings change unsaved
    // saved on the server already, these fields only: another unsaved edit stays unsaved
    const saved = JSON.parse(savedConfig);
    for (const k of Object.keys(settings).concat(["backup_remote_secret_set", "backup_passphrase_set"])) S.config.settings[k] = saved.settings[k] = r.settings[k];
    savedConfig = stableJSON(saved);
    if (clean) savedUnits.settings = JSON.stringify(S.config.settings);
    $("#bo-secret").value = $("#bo-pass").value = $("#bo-pw").value = "";
    if (r.sent.at) S.backups = { ...(S.backups || {}), offsite: r.sent };
    boKind = null;
    renderOffsite();
    toast(!r.sent.at ? "Saved" : r.sent.ok ? `Backup sent: ${r.sent.name}` : r.sent.error, r.sent.at && !r.sent.ok);
  } catch (err) { if (/^Wrong password/.test(errorDetail(err))) boWrong("#bo-pw", err.message); else toast(err.message, true); }
  finally { e.target.disabled = false; }
};
async function backupFile(name) {
  if (!bkPassword()) return;
  try {
    const r = await api("/api/backups/download", { method: "POST", body: JSON.stringify({ password: $("#bk-pass").value, name }) });
    const a = el("a", { href: URL.createObjectURL(new Blob([r.text], { type: "text/yaml" })), download: r.name });
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 30000);  // Safari fails the download if the file goes at the click
    bkSay(`${r.name} downloaded`, false);
    $("#bk-pass").value = "";  // typed to get the file, not kept
  } catch (e) { if (/password/i.test(errorDetail(e))) { bkSay(e.message); $("#bk-pass").select(); } else toast(e.message, true); }
}
const bkSay = (text = "", bad = true) => { $("#bk-say").replaceChildren(...(text && !bad ? [icon("check", "inl"), text] : [text || "Asked again: the file holds secrets."])); $("#bk-say").className = `pw-match${text ? (bad ? " bad" : " good") : ""}`; };
const bkPassword = () => { if ($("#bk-pass").value) return true; bkSay("Type your password first"); $("#bk-pass").focus(); return false; };
$("#bk-pass").oninput = () => bkSay();
$("#bk-save").onclick = async () => {
  if (!bkPassword()) return;
  try {
    const r = await api("/api/backup", { method: "POST", body: JSON.stringify({ password: $("#bk-pass").value }) });
    const a = el("a", { href: URL.createObjectURL(new Blob([r.text], { type: "text/yaml" })), download: r.name });
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 30000);  // Safari fails the download if the file goes at the click
    bkSay(`${r.name} downloaded`, false);
    $("#bk-pass").value = "";  // typed to get the file, not kept
  } catch (e) { if (/password/i.test(errorDetail(e))) { bkSay(e.message); $("#bk-pass").select(); } else toast(e.message, true); }
};
$("#bk-load").onclick = () => { if (bkPassword()) $("#bk-file").click(); };
$("#bk-file").onchange = async (e) => {
  const file = e.target.files[0];
  e.target.value = "";
  if (!file) return;
  if (!await askToConfirm(`Restore the settings from ${file.name}?`, "Every setting now in DownStream is replaced by the ones in this file: series, addresses, passwords and keys. They cannot be brought back. The page reloads.", "Replace the settings")) return;
  try {
    const text = await file.text();
    bkFile = text;
    const r = await api("/api/restore", { method: "POST", body: JSON.stringify({ password: $("#bk-pass").value, text, passphrase: $("#bk-phrase").value }) });
    $("#bk-pass").value = "";
    toast(`Settings restored: ${r.series} series`);
    setTimeout(() => location.reload(), 900);  // everything on the page comes from the settings
  } catch (err) {
    if (/passphrase/i.test(errorDetail(err))) { $("#bk-phrase-row").hidden = false; $("#bk-phrase").focus(); bkSay(err.message); }
    else if (/password/i.test(errorDetail(err))) { bkSay(err.message); $("#bk-pass").select(); } else bkSay(err.message);
  }
};
let bkFile = "";  // an encrypted backup picked: Enter in its passphrase restores it
$("#bk-phrase").onkeydown = async (e) => {
  if (e.key !== "Enter" || !bkFile) return;
  try {
    const r = await api("/api/restore", { method: "POST", body: JSON.stringify({ password: $("#bk-pass").value, text: bkFile, passphrase: e.target.value }) });
    $("#bk-pass").value = "";
    toast(`Settings restored: ${r.series} series`);
    setTimeout(() => location.reload(), 900);
  } catch (err) { bkSay(err.message); }
};
$("#logout").onclick = async () => { await api("/api/logout", { method: "POST" }).catch(() => {}); location.reload(); };
$("#countries").oninput = (e) => {
  S.config.tmdb_countries = e.target.value.toUpperCase().split(/[\s,]+/).filter((c) => COUNTRIES.split(" ").includes(c));
  renderRegion();
  dirty();
};
/* Interface: language for this browser and spoilers on or off for the account. */
function renderInterface() {
  if (!S.config?.settings) return;  // reloaded on this page: drawn once the config is in
  const on = S.config.settings.spoiler_free === true;
  $("#rg-spoiler").checked = on;
  $("#if-state b").textContent = LANGS[LANG];
  $("#if-state small").textContent = on ? "Episode titles hidden" : "Episode titles shown";
}
/* Region: the time where you are, the countries as flags, a time zone that exists. */
const ZONES = Intl.supportedValuesOf?.("timeZone") || [];
function renderRegion() {
  const set = S.config.settings || {}, tz = set.timezone || Intl.DateTimeFormat().resolvedOptions().timeZone;
  const names = new Intl.DisplayNames([LOCALE, "en"], { type: "region" });
  const now = new Date(), at = (o) => now.toLocaleString(LOCALE, { timeZone: tz, ...o });
  const state = $("#rg-state");
  state.querySelector("b").textContent = `${at({ weekday: "long" })} ${at({ hour: "2-digit", minute: "2-digit" })}`;
  const offset = at({ timeZoneName: "shortOffset" }).split(" ").pop().replace("GMT", "UTC");
  state.querySelector("small").textContent = [tz.replaceAll("_", " "), offset, set.country ? names.of(set.country) || set.country : ""].filter(Boolean).join(" · ");
  const typed = $("#countries").value.toUpperCase().split(/[\s,]+/).filter(Boolean);
  markInvalid($("#countries"), $("#rg-countries"), typed.some((c) => !COUNTRIES.split(" ").includes(c)));
  $("#rg-countries").replaceChildren(...typed.map((c) => COUNTRIES.split(" ").includes(c)
    ? el("span", { className: "rg-chip", textContent: names.of(c) || c })
    : el("span", { className: "rg-chip bad", textContent: `${c}: not a country code` })));
  const mine = Intl.DateTimeFormat().resolvedOptions().timeZone;
  $("#tz-hint").replaceChildren(`Now ${at({ hour: "2-digit", minute: "2-digit" })} there.`,
    ...(mine && mine !== tz ? [" This browser is on ", el("button", { type: "button", className: "linkish", textContent: mine.replaceAll("_", " "), onclick: () => { $("#tz-select").value = mine; $("#tz-select").dispatchEvent(new Event("input")); settingsZone.sync(); } }), "."] : []));
}
$("#tz-select").addEventListener("input", () => renderRegion());
setInterval(() => { if (showingSettings("region") && !document.hidden && S.config.settings) renderRegion(); }, 30000);  // its clock, while in sight
/* Notifications: the addresses (each by its app's name: an address holds its secret), what each takes,
   what is sent, the quiet hours, a preview, and what went out lately. */
const LEVEL_NAMES = { success: "Downloaded", warning: "Needs a look", error: "Failed" };
const APPS = [[/discord(app)?\.com\/api\/webhooks|^discord:/, "Discord"], [/^tgram:/, "Telegram"], [/^ntfys?:/, "ntfy"], [/^pover:/, "Pushover"],
  [/^slack:|hooks\.slack\.com/, "Slack"], [/^mailtos?:/, "E-mail"], [/^gotifys?:/, "Gotify"], [/^matrixs?:/, "Matrix"], [/^signals?:/, "Signal"], [/^whatsapp:/, "WhatsApp"]];
const appOf = (u) => APPS.find(([re]) => re.test(u))?.[1] || u.split(":")[0];
const badgeOf = (app) => ({ "E-mail": "@", Other: "…" })[app] || app.slice(0, 2);
const ntTested = new Map();  // address -> what its last test said
const BUILDERS = {
  Discord: { hint: "In Discord: the channel's settings, Integrations, Webhooks, New Webhook, Copy Webhook URL.",
    fields: [["webhook", "Webhook URL", "https://discord.com/api/webhooks/…"]], url: (f) => f.webhook,
    check: (f) => /^https:\/\/([\w-]+\.)?discord(app)?\.com\/api\/webhooks\/\d+\/[\w-]+/.test(f.webhook) || ["webhook", "Paste the whole webhook URL: it starts with https://discord.com/api/webhooks/"] },
  Telegram: { hint: "Create a bot with @BotFather to get its token. Then send your bot a message, and get your chat ID from @userinfobot.",
    fields: [["token", "Bot token", "123456789:AAE…"], ["chat", "Chat ID", "123456789"]], url: (f) => `tgram://${f.token}/${f.chat}`,
    check: (f) => !/^\d+:[\w-]{20,}$/.test(f.token) ? ["token", "A bot token looks like 123456789:AAE…"] : /^-?\d+$|^@\w+$/.test(f.chat) || ["chat", "A chat ID is a number (or @channel)"] },
  ntfy: { hint: "Install the ntfy app and subscribe to a topic. Pick a name that is hard to guess: anyone who knows it can read your messages.",
    fields: [["topic", "Topic", "downstream-7f3k"], ["server", "Server, if not ntfy.sh", "ntfy.example.com"]],
    url: (f) => f.server ? `ntfys://${f.server.replace(/^https?:\/\//, "").replace(/\/+$/, "")}/${f.topic}` : `ntfy://${f.topic}`,
    check: (f) => /^[\w-]{1,64}$/.test(f.topic) || ["topic", "A topic: letters, digits, - and _"] },
  Pushover: { hint: "Your user key is shown on pushover.net once you sign in. Create an application there to get the API token.",
    fields: [["user", "User key"], ["token", "API token"]], url: (f) => `pover://${f.user}@${f.token}`,
    check: (f) => !/^\w{30}$/.test(f.user) ? ["user", "A user key is 30 letters and digits"] : /^\w{30}$/.test(f.token) || ["token", "An API token is 30 letters and digits"] },
  "E-mail": { hint: "For Gmail, Outlook or iCloud: use an app password, created in your account's security settings (not your usual password).",
    fields: [["email", "Your address", "you@gmail.com"], ["password", "App password", "", "password"]],
    url: (f) => { const [user, domain] = f.email.split("@"); return `mailtos://${encodeURIComponent(user)}:${encodeURIComponent(f.password)}@${domain}?to=${encodeURIComponent(f.email)}`; },
    check: (f) => !/^[^@\s]+@[^@\s]+\.\w+$/.test(f.email) ? ["email", "An e-mail address, like you@gmail.com"] : Boolean(f.password) || ["password", "The app password"] },
  Gotify: { hint: "In Gotify: Apps, Create Application, then copy its token.",
    fields: [["server", "Server", "https://gotify.example.com"], ["token", "App token"]],
    url: (f) => { const u = new URL(f.server); return `${u.protocol === "https:" ? "gotifys" : "gotify"}://${u.host}${u.pathname.replace(/\/+$/, "")}/${f.token}`; },
    check: (f) => { try { new URL(f.server); } catch { return ["server", "The server's address, with https://"]; } return Boolean(f.token) || ["token", "The app token"]; } },
  Other: { hint: "Any of Apprise's 100+ services. Find its address format in Apprise's list (linked at the top of the page).",
    fields: [["url", "Apprise address", "slack://…"]], url: (f) => f.url.trim(),
    check: (f) => /^[a-z][a-z0-9+.-]*:\/\/\S+$/i.test(f.url.trim()) || ["url", "An address like slack://…"] },
};
let ntApp = "Discord";
function renderTargets() {
  const targets = S.config.notifications.targets;
  keepFocus($("#nt-targets"), () => $("#nt-targets").replaceChildren(...(targets.length ? targets.map((t, i) => {
    const tested = ntTested.get(t.url);
    const nth = targets.filter((x, j) => j <= i && appOf(x.url) === appOf(t.url)).length;
    const name = tr(appOf(t.url)) + (targets.filter((x) => appOf(x.url) === appOf(t.url)).length > 1 ? ` ${nth}` : "");  // two Discords are told apart; "E-mail" in the language
    const chips = Object.entries(LEVEL_NAMES).map(([lv, name]) => el("button", { type: "button", role: "checkbox", className: `nt-pick ${lv}`,
      ariaChecked: String(t.levels.includes(lv)), onclick: () => {
        t.levels = t.levels.includes(lv) ? t.levels.filter((x) => x !== lv) : [...t.levels, lv];
        renderTargets(); renderNotify(); dirty();
      } }, el("i", { ariaHidden: "true" }), name));
    const test = el("button", { type: "button", className: "btn small", textContent: tested === "…" ? "Sending…" : "Test", disabled: tested === "…", ...(tested === "…" ? {} : { ariaLabel: trWith("Test {0}", name) }), onclick: () => testTargets([t.url]) });
    const remove = el("button", { type: "button", className: "btn small danger", textContent: "Remove", ariaLabel: trWith("Remove {0}", name), onclick: () => { targets.splice(i, 1); renderTargets(); renderNotify(); dirty(); } });
    return el("div", { className: `nt-target${t.levels.length ? "" : " off"}` },
      el("span", { className: "nt-badge", textContent: badgeOf(appOf(t.url)), ariaHidden: "true" }),
      el("span", { className: "nt-who" }, el("b", { textContent: name }),
        ...(tested && tested !== "…" ? [el("em", { className: tested.ok ? "ok" : "bad" }, icon(tested.ok ? "check" : "x", "inl"), tested.ok ? "Delivered" : tested.error)] : [])),
      el("span", { className: "nt-chips", role: "group", ariaLabel: `What ${appOf(t.url)} gets` }, el("small", { textContent: "Sends" }), ...chips),
      el("span", { className: "btns" }, test, remove));
  }) : [el("p", { className: "muted cdm-empty", textContent: "No address yet: add Discord, Telegram, ntfy or another." })])));
}
async function testTargets(urls) {
  urls.forEach((u) => ntTested.set(u, "…"));
  renderTargets();
  try {
    const { results } = await api("/api/notifications/test", { method: "POST", body: JSON.stringify({ urls }) });
    urls.forEach((u, i) => ntTested.set(u, results[i]));
  } catch (e) { urls.forEach((u) => ntTested.set(u, { ok: false, error: e.message })); }
  renderTargets();
  loadSent();
}
$("#test-notif").onclick = () => S.config.notifications.targets.length ? testTargets(S.config.notifications.targets.map((t) => t.url)) : toast("Add an address first", true);
function renderNotify() {
  const n = S.config.notifications || {}, targets = n.targets || [];
  const on = Object.keys(LEVEL_NAMES).filter((k) => n[k] ?? true), used = targets.filter((t) => t.levels.some((lv) => on.includes(lv)));
  const box = $("#nt-state");
  box.className = `sx-state ${used.length ? "ok" : targets.length ? "warn" : ""}`;
  box.querySelector("b").textContent = !targets.length ? "No address yet" : !used.length ? "Nothing goes out" : used.length === 1 ? "Sending to 1 address" : `Sending to ${used.length} addresses`;
  box.querySelector("small").textContent = [[...new Set(used.map((t) => appOf(t.url)))].join(", "), n.quiet ? `quiet ${n.quiet.from}–${n.quiet.to}` : ""].filter(Boolean).join(" · ");
  const late = Number($("#nt-late").value), warnOff = !(n.warning ?? true);
  $("#nt-late-say").replaceChildren(late > 0 ? `Now: a message when an episode is still missing ${COUNT.hour(late)} after airing.` : "Now: no message for late episodes.",
    ...(late > 0 && warnOff ? [el("span", { className: "status-err", textContent: " Needs a look is turned off above, so this message will not be sent." })] : []));
  $("#nt-quiet-on").checked = Boolean(n.quiet);
  $("#nt-quiet").hidden = !n.quiet;
  if (n.quiet) { $("#nt-quiet-from").value = n.quiet.from; $("#nt-quiet-to").value = n.quiet.to; }
  $("#nt-quiet-say").textContent = n.quiet ? `Messages are held, then sent as one summary at ${n.quiet.to} (${S.config.settings.timezone.replaceAll("_", " ")}). A code to enter is sent at once.`
    : "Messages are held, then sent as one summary when they end.";
  renderNotifPreview();
}
function renderNotifPreview() {
  const lv = document.querySelector("#nt-pv-pick [aria-pressed=true]")?.dataset.pv || "success";
  const show = S.series.find((x) => x.poster) || { title: "The Series", poster: "" };
  const label = `${show.title} S02E05`;
  const [kind, text, fields] = {
    success: ["Downloaded", "Imported by Sonarr.", [["Service", "RMCP"], ["Size", "1.4 GB"], ["Took", "38 s"]]],
    warning: ["Still unavailable", "Aired 2026-09-28, still not on RMCP.", [["Service", "RMCP"]]],
    error: ["Failed", "No stream in the requested quality.\nThe history in Activity has Unshackle's full output.", [["Service", "RMCP"]]],
  }[lv];
  const now = new Date().toLocaleTimeString(LOCALE, { hour: "2-digit", minute: "2-digit" });
  $("#nt-preview").replaceChildren(
    el("div", { className: `nt-discord ${lv}` },
      el("div", { className: "nt-dc-body" }, el("small", { textContent: kind }), el("b", { textContent: label }), el("p", { textContent: text }),
        el("div", { className: "nt-dc-fields" }, ...fields.map(([k, v]) => el("span", {}, el("b", { textContent: k }), v))),
        el("small", { className: "nt-dc-foot", textContent: `DownStream · Today at ${now}` })),
      ...(show.poster ? [el("img", { src: show.poster, alt: "", loading: "lazy", onerror: (e) => e.target.remove() })] : [])),
    el("div", { className: "nt-phone" }, el("img", { src: "/icon-192.png", alt: "" }),
      el("span", {}, el("span", { className: "nt-ph-top" }, el("b", { textContent: "DownStream" }), el("small", { textContent: "now" })),
        el("b", { textContent: `${kind}: ${label}` }), el("small", { textContent: text.split("\n")[0] }))));
}
document.querySelectorAll("#nt-pv-pick button").forEach((b) => b.onclick = () => {
  document.querySelectorAll("#nt-pv-pick button").forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
  renderNotifPreview();
});
document.querySelector("#nt-pv-pick button").setAttribute("aria-pressed", "true");
async function loadSent() {
  let data;
  try { data = await api("/api/notifications/sent"); } catch (e) { return $("#nt-sent").replaceChildren(failed(e.message, loadSent)); }
  $("#nt-sent").replaceChildren(
    ...(data.held ? [el("p", { className: "nt-held", textContent: `${COUNT.message(data.held)} waiting for the end of the quiet hours` })] : []),
    ...(data.sent.length ? data.sent.map((m) => el("div", { className: `nt-msg ${m.level}` }, el("i"),
      el("span", { className: "nt-who" }, el("b", { textContent: m.title }), el("small", { textContent: ago(m.at) })),
      el("span", { className: "nt-to" }, ...m.to.map((t) => t.ok ? el("span", { className: "rg-chip ok" }, icon("check", "inl", "Delivered"), t.app)
        : hoverTip(el("span", { className: "rg-chip bad" }, icon("x", "inl", "Not delivered"), t.app), () => [t.error || "Not delivered"])))))
      : [el("p", { className: "muted cdm-empty", textContent: "Nothing sent yet." })]));
}
document.querySelectorAll("[data-level]").forEach((c) => c.onchange = () => { S.config.notifications[c.dataset.level] = c.checked; renderNotify(); dirty(); });
document.querySelectorAll("[data-event]").forEach((c) => c.onchange = () => { S.config.notifications.events = { ...(S.config.notifications.events || {}), [c.dataset.event]: c.checked }; dirty(); });
$("#nt-late").addEventListener("input", () => renderNotify());
$("#nt-quiet-on").onchange = (e) => { S.config.notifications.quiet = e.target.checked ? { from: $("#nt-quiet-from").value || "23:00", to: $("#nt-quiet-to").value || "08:00" } : null; renderNotify(); dirty(); };
["#nt-quiet-from", "#nt-quiet-to"].forEach((id) => $(id).onchange = () => {
  if (!$("#nt-quiet-from").value || !$("#nt-quiet-to").value) return;
  S.config.notifications.quiet = { from: $("#nt-quiet-from").value, to: $("#nt-quiet-to").value };
  renderNotify(); dirty();
});
/* Adding an address: the app, two or three fields said plainly, the Apprise address made from them. */
function ntDraw() {
  const b = BUILDERS[ntApp];
  $("#nt-apps").replaceChildren(...Object.keys(BUILDERS).map((name) => el("button", { type: "button", className: "nt-app", ariaPressed: String(name === ntApp),
    onclick: () => { ntApp = name; ntDraw(); $("#nt-fields input")?.focus(); } }, el("span", { className: "nt-badge", textContent: badgeOf(name), ariaHidden: "true" }), name)));
  $("#nt-d-hint").textContent = b.hint;
  $("#nt-fields").replaceChildren(...b.fields.map(([key, label, ph = "", type = "text"]) => el("label", { className: "field" }, label,
    el("input", { type, name: key, placeholder: ph, spellcheck: false, autocomplete: "off", dataset: { bwignore: "", "1pIgnore": "", lpignore: "true" },
      oninput: () => { $("#nt-fields").querySelectorAll("input").forEach((i) => markInvalid(i, $("#nt-d-result"), false)); $("#nt-d-result").replaceChildren(); } }))));  // the message goes, so does the mark it explained
  $("#nt-d-result").replaceChildren();
}
function ntBuilt() {
  const b = BUILDERS[ntApp], f = Object.fromEntries([...$("#nt-fields").querySelectorAll("input")].map((i) => [i.name, i.value.trim()]));
  const ok = b.check(f);
  if (ok !== true) {
    const input = $(`#nt-fields [name=${ok[0]}]`);
    markInvalid(input, $("#nt-d-result")); input.focus();
    $("#nt-d-result").replaceChildren(el("span", { className: "status-err", textContent: ok[1] }));
    return null;
  }
  return b.url(f);
}
$("#nt-add").onclick = () => { ntApp = "Discord"; ntDraw(); $("#nt-dialog").showModal(); $("#nt-fields input").focus(); };
$("#nt-d-test").onclick = async () => {
  const url = ntBuilt();
  if (!url) return;
  $("#nt-d-result").replaceChildren(el("span", { className: "muted", textContent: "Sending…" }));
  try {
    const { results: [r] } = await api("/api/notifications/test", { method: "POST", body: JSON.stringify({ urls: [url] }) });
    $("#nt-d-result").replaceChildren(el("span", { className: r.ok ? "ok" : "status-err" }, icon(r.ok ? "check" : "x", "inl"), r.ok ? "Delivered: look for it, then Add." : r.error));
  } catch (e) { $("#nt-d-result").replaceChildren(el("span", { className: "status-err", textContent: e.message })); }
};
$("#nt-form").onsubmit = (e) => {
  if (e.submitter?.value !== "add") return;
  e.preventDefault();
  const url = ntBuilt();
  if (!url) return;
  if (S.config.notifications.targets.some((t) => t.url === url)) return $("#nt-d-result").replaceChildren(el("span", { className: "status-err", textContent: "This address is already there." }));
  S.config.notifications.targets.push({ url, levels: Object.keys(LEVEL_NAMES) });
  $("#nt-dialog").close();
  renderTargets(); renderNotify(); dirty();
};

async function save() {
  // The server's words for a page it refuses as out of date: said here too, then every Save refused until a reload.
  const OUT_OF_DATE = "This page is out of date. Reload it, then make your change again.";
  if (S.outOfDate) throw new Error(OUT_OF_DATE);
  // Drop series with no service so the file only lists what Unshackle downloads.
  const series = Object.fromEntries(Object.entries(S.config.series).filter(([, c]) => c.service));
  // Saved is what was sent: an edit made while the request ran is not in it and stays unsaved.
  const sent = configKey(S.config);
  const sentDrawer = current && { id: current.tvdbId, existed: true, conf: JSON.stringify(S.config.series[current.tvdbId]) };
  // Keep S.config as is: the open editors hold references into it.
  const units = configUnits(S.config);
  const changed = [...new Set([...Object.keys(units), ...Object.keys(savedUnits)])].filter((u) => units[u] !== savedUnits[u]);
  const unitBase = Object.fromEntries(changed.map((u) => [u, S.config.versions?.[u] ?? null]));
  const names = sonarrNames();  // as sent: a rename made while the Save runs is not saved yet
  const sentLibraries = JSON.stringify(S.sonarrsOf);  // under those names
  const sentUrls = names.map(([i]) => i.url);  // and their addresses as sent: one edited meanwhile is no rename
  // signing in through a reverse proxy lets people in without the password: changed with it only
  const was = JSON.parse(savedConfig || "{}").settings || {};
  const proxyChanged = ["proxy_auth_header", "proxy_auth_from"].some((k) => (S.config.settings[k] || "") !== (was[k] || ""));
  if (proxyChanged && !$("#ac-proxy-pw").value) throw new Error("Type your password to change signing in through a reverse proxy");
  const password = proxyChanged ? { password: $("#ac-proxy-pw").value } : {};
  const saved = await api("/api/config", { method: "PUT", body: JSON.stringify({ ...S.config, series, changed, base: unitBase, ...password }) });
  $("#ac-proxy-pw").value = "";
  // Another tab renamed a Sonarr: each series' settings and libraries on this page are keyed by the old name, so the
  // page asks for a reload rather than re-key them all. This Save stays saved.
  const theirSonarrs = Array.isArray(saved?.settings?.sonarrs) ? saved.settings.sonarrs : [];
  if (names.some(([, name], n) => sentUrls[n] && theirSonarrs.some((o) => o.url === sentUrls[n] && o.name !== name))) {
    S.outOfDate = true;
    throw Object.assign(new Error("Saved. Another tab renamed a Sonarr: reload this page before your next change."), { saved: true });
  }
  keepSonarrNames(names);
  for (const u of changed) {  // only these are as the server has them now: the others keep the version they were loaded at
    if (saved?.versions?.[u]) (S.config.versions ??= {})[u] = saved.versions[u]; else delete S.config.versions?.[u];
  }
  savedUnits = units;
  // The server stamps a series saved without a start date (a new one, or one stopped and set up again): kept here,
  // or the next Save would send it without one and the server would stamp it again, skipping the episodes in between.
  // Also a release time the sync learnt after the page loaded, which the server kept for a series sent without one.
  // A field is missing when it was not sent at all ("" clears a release time); a start date, when it is empty.
  const missing = (conf, k) => k === "since" ? !conf.since : !(k in conf);
  const base = JSON.parse(sent), stamped = {};
  for (const [id, conf] of Object.entries(saved?.series || {})) {
    const was = base.series[id];  // what was sent, not what the page holds now
    for (const k of ["since", "release_time", "release_day"]) {
      if (!was || !conf[k] || !missing(was, k)) continue;
      was[k] = (stamped[id] ??= {})[k] = conf[k];
      const now = S.config.series[id];  // stopped meanwhile (no service): its date stays cleared; edited meanwhile: kept
      const same = now?.service === was.service && now?.title === was.title;  // a time learnt for another source is not its
      if (now?.service && missing(now, k) && (k === "since" || same)) now[k] = conf[k];
    }
  }
  // The parts sent, as the server merged them with another tab's saves: taken key by key, never over an edit made
  // while the request ran, so the next save of them does not send this page's older copy back. In place, down to
  // each Sonarr or server of a list: the open editors hold references into S.config.
  const alike = (a, b) => stableJSON(a) === stableJSON(b);
  const plain = (x) => x && typeof x === "object" && !Array.isArray(x);
  // the same entry of a list: by its address or its name, so one removed and another added is not taken for it
  const same = (a, b) => alike(a, b) || (plain(a) && plain(b) && ((a.url !== undefined && a.url === b.url) || (a.name !== undefined && a.name === b.name)));
  const nested = (a, b) => a && b && typeof a === "object" && typeof b === "object" && Array.isArray(a) === Array.isArray(b)
    && (!Array.isArray(a) || (a.length === b.length && a.every((x, n) => same(x, b[n]))));
  let clash = false;  // a list changed here while the Save ran and elsewhere: the next Save is merged by the server
  const take = (into, was, now, series = false) => {
    // moved here while the Save ran: a time the answer has is for the source sent, not this one
    const moved = series && (into.service !== was.service || into.title !== was.title);
    let took = false;
    for (const k of new Set([...Object.keys(was), ...Object.keys(now)])) {
      if (alike(now[k], was[k]) || (moved && ["release_time", "release_day"].includes(k))) continue;
      if (nested(into[k], now[k]) && nested(into[k], was[k]) && nested(now[k], was[k])) { took = take(into[k], was[k], now[k]) || took; continue; }  // each key inside on its own
      if (!alike(into[k], was[k])) { clash ||= Array.isArray(was[k]) || Array.isArray(into[k]); continue; }  // changed here while the Save ran
      if (k in now) into[k] = now[k]; else delete into[k];
      took = true;
    }
    return took;
  };
  const merged = {};
  let redraw = false;
  for (const u of changed) {
    const id = u.startsWith("series:") ? u.slice("series:".length) : null;
    const theirs = id ? saved?.series?.[id] : saved?.[u], mine = id ? S.config.series[id] : S.config[u];
    if (!units[u] || !plain(theirs) || !plain(mine) || (id && !mine.service)) continue;  // stopped meanwhile: stays so
    merged[u] = [JSON.parse(units[u]), theirs, Boolean(id)];
    clash = false;
    if (take(mine, ...merged[u]) && !id) redraw = true;
    if (clash) { if (unitBase[u]) S.config.versions[u] = unitBase[u]; else delete S.config.versions?.[u]; }  // the version it started from: refused there, a reload
    if (id) base.series[id] = theirs; else base[u] = theirs;
    const kept = alike(mine, theirs) ? mine : theirs;
    savedUnits[u] = id ? stableJSON(cleanSeries(kept)) : JSON.stringify(kept);  // in configUnits' own form, or it never matches again
  }
  // the names the server now knows: each entry the page holds now, found by its address (each Sonarr has its own),
  // the entries of a list taken whole too
  keepSonarrNames((S.config.settings.sonarrs || []).flatMap((i) => theirSonarrs.filter((o) => i.url && o.url === i.url).map((o) => [i, o.name])));
  savedConfig = stableJSON(base);
  savedSonarrsOf = sentLibraries;
  if (redraw) renderSettings();  // another tab's settings now shown, its Sonarrs and servers too
  if (sentDrawer && current?.tvdbId === sentDrawer.id) drawerSnapshot = sentDrawer;
  const open = drawerSnapshot && JSON.parse(drawerSnapshot.conf || "{}");  // its drawer, open since or opened meanwhile
  const sentShow = open && base.series[drawerSnapshot.id];  // and, for a release time, the source it was learnt for
  const added = open && Object.entries(stamped[drawerSnapshot.id] || {}).filter(([k]) => missing(open, k)
    && (k === "since" || (open.service === sentShow?.service && open.title === sentShow?.title)));
  if (added?.length) drawerSnapshot.conf = JSON.stringify({ ...open, ...Object.fromEntries(added) });
  const panel = drawerSnapshot && merged[`series:${drawerSnapshot.id}`];
  if (panel) { const snap = JSON.parse(drawerSnapshot.conf); take(snap, ...panel); drawerSnapshot.conf = JSON.stringify(snap); }
  const shown = current && S.config.series[current.tvdbId];  // its editor shows what is saved
  const learnt = stamped[current?.tvdbId];
  if (shown && (learnt?.release_time || learnt?.release_day)) {
    $("#d-release").value = shown.release_time || "";
    $("#d-release-day").value = String(shown.release_day || 0);
    renderReleaseNext();
  }
  dirty();
  if (currentTab === "schedule") loadSchedule();  // a series just added shows up as managed at once
  renderServiceFilter();
  renderWall();
}
/* The button pressed says it is done ("Saved", in green) rather than a notice elsewhere, then
   leaves as before, unless something was changed meanwhile. */
async function saveHere(button, bar = null) {
  button.disabled = true;
  $("#discard").disabled = true;  // a discard now would say so while the request still saves what it sent
  try { await save(); }
  catch (e) { button.disabled = false; $("#discard").disabled = false; return toast(e.saved ? e.message : `Could not save: ${e.message}`, true); }
  $("#discard").disabled = false;
  const label = button.innerHTML;
  const shown = bar || button;  // what save() just hid
  shown.hidden = false;
  button.classList.add("saved");
  button.replaceChildren(icon("check", "inl"), "Saved");
  setTimeout(() => {
    button.classList.remove("saved");
    button.innerHTML = label;
    button.disabled = false;
    if (!unsaved) shown.hidden = true;
  }, 1600);
}
$("#save").onclick = () => saveHere($("#save"), $("#savebar"));
/* Back to what is saved: every part the bar counts as a change (the settings, the series with a service), drawn again.
   Notification addresses staged for removal are in the settings, so they come back too. */
function discardChanges() {
  const saved = JSON.parse(savedConfig);
  const { series: savedSeries = {}, ...savedRest } = saved;
  const outside = ["series", "versions", "hidden_series"];  // not part of a save's changes: left as they are
  for (const k of Object.keys(S.config)) if (!outside.includes(k) && !(k in savedRest)) delete S.config[k];
  Object.assign(S.config, savedRest);
  for (const [id, conf] of Object.entries(S.config.series)) if (conf.service && !(id in savedSeries)) delete S.config.series[id];
  Object.assign(S.config.series, savedSeries);
  S.sonarrsOf = JSON.parse(savedSonarrsOf);
  keepSonarrNames(sonarrNames());  // the restored entries are new objects, under their saved names
  savedUnits = configUnits(S.config);  // the same as saved, its keys now in order: a Save sends none of it as changed
  optionsEditor($("#defaults"), S.dlOptions, S.config.defaults);
  renderSettings();
  // drawn when their section opens, not by renderSettings: their handlers hold the objects just replaced
  renderUpgradeSeries();
  if (ugGroups) renderUpgradeGroups(false);
  else $("#ug-other").checked = !!S.config.settings.upgrade_other_groups;  // groups not looked up (yet): Upgrades does as it opens
  renderInterface();
  renderServiceFilter();
  renderWall();
  dirty();
  toast("Changes discarded");
}
$("#discard").onclick = discardChanges;

let logTimer = null;
function ago(iso) {
  const date = new Date(/^\d{4}-\d{2}-\d{2}$/.test(iso) ? `${iso}T00:00` : iso);
  const ageMinutes = (Date.now() - date) / 60000, minutesPerDay = 1440;
  if (ageMinutes >= 30 * minutesPerDay) return date.toLocaleDateString(LOCALE, { month: "short", year: "numeric" });
  const min = Math.round(ageMinutes);
  return min < 1 ? "just now" : min < 60 ? `${min} min ago` : min < minutesPerDay ? `${Math.round(min / 60)} h ago` : `${Math.round(min / minutesPerDay)} d ago`;
}
async function refreshLog() {
  if (document.hidden) { clearTimeout(logTimer); logTimer = setTimeout(refreshLog, 60000); return; }  // out of sight: back on sight
  let running, updated;
  try { ({ running, updated } = await api("/api/log")); }
  catch { clearTimeout(logTimer); logTimer = setTimeout(refreshLog, 15000); return; }  // a restart: try again, never stop
  $("#last-sync").textContent = !running && updated ? `Last sync ${ago(updated)}` : "";
  $("#sync-state").textContent = running
    ? "A sync is running."
    : `No sync running. One starts automatically every ${S.config?.settings?.sync_every_hours == 1 ? "hour" : `${S.config?.settings?.sync_every_hours ?? 2} hours`}, or run one now.`;
  // another Sonarr whose ladder was never chosen: nothing downloads for it, said here too
  const paused = (S.config?.settings?.sonarrs || []).filter((i) => !i.quality_ladder).map((i) => i.name);
  if (paused.length) $("#sync-state").append(el("span", { className: "status-err", textContent:
    ` Paused for ${paused.join(", ")}: choose a quality ladder in Settings › Connections › Sonarr.` }));
  $("#sync").disabled = running;
  const syncText = running ? "Sync running…" : "Run sync now";
  $("#sync-label").textContent = syncText;
  $("#sync").setAttribute("aria-label", tr(syncText));
  $("#sync").classList.toggle("spin", running);
  clearTimeout(logTimer);
  logTimer = setTimeout(refreshLog, running ? 3000 : 60000);
}
