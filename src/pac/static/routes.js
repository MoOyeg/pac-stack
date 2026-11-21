/* PAC routes panel. All server text is written with textContent, never as HTML. */
(function () {
  "use strict";
  const REFRESH_MS = 15000;
  const STALE_MS = 45000;
  const $ = (id) => document.getElementById(id);
  const state = { data: null, fetchedAt: 0, skew: 0, csrf: "", viewer: null, error: null, loading: true,
                  action: null, commandId: "" };

  const fmt = new Intl.DateTimeFormat(undefined, { year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", timeZoneName: "short" });

  function el(tag, attrs, ...kids) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (k === "class") node.className = v; else if (k === "text") node.textContent = v;
      else if (v !== false && v !== null && v !== undefined) node.setAttribute(k, v === true ? "" : v);
    }
    for (const kid of kids) if (kid !== null && kid !== undefined) node.append(kid);
    return node;
  }
  const badge = (kind, text) => el("span", { class: "badge " + kind, text });
  const serverNow = () => Date.now() + state.skew;

  function when(iso) {
    if (!iso) return null;
    const d = new Date(iso);
    return el("time", { datetime: iso, title: "UTC " + d.toISOString(), text: fmt.format(d) });
  }
  function countdown(iso) {
    const s = Math.round((new Date(iso).getTime() - serverNow()) / 1000);
    if (s <= 0) return "expired";
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
    return (h ? h + "h " : "") + (h || m ? String(m).padStart(2, "0") + "m " : "") + String(r).padStart(2, "0") + "s left";
  }

  // ---- API ------------------------------------------------------------------------------
  async function api(method, path, body) {
    const headers = { Accept: "application/json" };
    if (body !== undefined) headers["Content-Type"] = "application/json";
    if (method !== "GET" && state.csrf) headers["X-CSRF-Token"] = state.csrf;
    const res = await fetch(path, { method, headers, credentials: "same-origin",
      body: body === undefined ? undefined : JSON.stringify(body) });
    let payload = null;
    try { payload = await res.json(); } catch (_) { /* not JSON */ }
    return { status: res.status, ok: res.ok, body: payload };
  }

  async function load() {
    try {
      const res = await api("GET", "/v1/routes");
      if (res.status === 401) { state.viewer = null; state.error = null; state.loading = false; return render(); }
      if (!res.ok) throw new Error((res.body && res.body.message) || "HTTP " + res.status);
      state.data = res.body; state.fetchedAt = Date.now(); state.error = null; state.loading = false;
      state.skew = new Date(res.body.now).getTime() - Date.now();
      state.viewer = res.body.viewer;
    } catch (err) {
      state.error = String(err.message || err); state.loading = false;
    }
    render();
  }

  async function whoami() {
    const res = await api("GET", "/v1/session");
    if (res.ok) { state.csrf = res.body.csrf_token; }
    return res.ok;
  }

  // ---- rendering ------------------------------------------------------------------------
  function setBanner() {
    const b = $("banner");
    const stale = state.data && Date.now() - state.fetchedAt > STALE_MS;
    let kind = "", text = "";
    if (state.loading) { kind = "loading"; text = "Loading routes…"; }
    else if (state.error) { kind = "unavailable"; text = "Router unavailable: " + state.error + (state.data ? " Showing the last data read at " + fmt.format(new Date(state.fetchedAt)) + "; controls are disabled." : ""); }
    else if (stale) { kind = "stale"; text = "Data is stale (last read " + fmt.format(new Date(state.fetchedAt)) + "); controls are disabled until it refreshes."; }
    else if (state.data && !state.data.inventory_synced) { kind = "stale"; text = "The router has not received the route configuration yet; controls are disabled."; }
    else if (state.data && state.data.inventory_drift && state.data.inventory_drift.length) { kind = "stale"; text = "Routes in the configuration the router does not know yet: " + state.data.inventory_drift.join(", ") + ". Restart the control worker."; }
    else if (state.data && state.data.audit_pending) { kind = "stale"; text = state.data.audit_pending + " action(s) await the audit log; they are applied."; }
    b.hidden = !kind; b.className = "banner " + kind; b.textContent = text;
    return !!state.data && !state.error && !stale && !!state.data.inventory_synced;
  }

  function operatorCell(r) {
    const op = r.operator, kids = [];
    if (op.active === "paused") kids.push(badge("bad", "Paused"));
    else if (op.active === "cooldown") kids.push(badge("warn", "Cooldown"));
    else kids.push(badge("ok", "Available"));
    if (op.mode === "cooldown" && op.active === "available") kids.push(el("div", { class: "muted", text: "cooldown expired" }));
    return kids;
  }
  function providerCell(r) {
    const p = r.provider, kids = [];
    const map = { ok: ["ok", "Verified OK"], unknown: ["none", "Unknown (not verified)"], cooling: ["warn", "Cooling"],
                  login_needed: ["bad", "Login needed"], degraded: ["warn", "Last report failed"] };
    const [kind, text] = map[p.state] || ["none", p.state];
    kids.push(badge(kind, text));
    if (p.cooling && p.cooling_until) kids.push(el("div", { class: "reason", text: "provider cooldown until " }, when(p.cooling_until)));
    if (p.reason) kids.push(el("div", { class: "reason", text: p.reason }));
    if (p.last_seen) kids.push(el("div", { class: "muted", text: "last report: " + p.last_status + ", " }, when(p.last_seen)));
    if (p.used_percent !== null && p.used_percent !== undefined) kids.push(el("div", { class: "muted", text: Math.round(p.used_percent) + "% of window used" }));
    return kids;
  }
  function effectiveCell(r) {
    const e = r.effective;
    return [e.eligible ? badge("ok", "Eligible") : badge("bad", "Blocked"), el("div", { class: "reason", text: e.reason })];
  }
  function untilCell(r) {
    const e = r.effective;
    if (e.eligible) return [el("span", { class: "muted", text: "—" })];
    if (e.indefinite) return [el("span", { text: "until resumed" })];
    return [when(e.open_at), el("div", { class: "muted countdown", "data-until": e.open_at, text: countdown(e.open_at) })];
  }
  function workerCell(r) {
    const w = r.worker, map = { up: ["ok", "Worker up"], down: ["bad", "No worker polling"], stale: ["warn", "Stale observation"], unknown: ["none", "Unknown"] };
    const [kind, text] = map[w.state] || ["none", w.state];
    const kids = [badge(kind, text)];
    if (w.observed_at) kids.push(el("div", { class: "muted", text: "seen " }, when(w.observed_at)));
    kids.push(el("div", { class: "muted", text: "active attempts: " + (w.active_attempts === null ? "unknown" : w.active_attempts) }));
    return kids;
  }
  function lastCell(r) {
    const op = r.operator;
    if (!op.revision) return [el("span", { class: "muted", text: "no operator action" })];
    return [el("div", { text: op.changed_by + " · " }, when(op.changed_at)), el("div", { class: "reason", text: op.reason || "(no reason given)" }),
            el("div", { class: "muted", text: "revision " + op.revision })];
  }
  function controlCell(r, enabled) {
    const wrap = el("div", { class: "actions", role: "group", "aria-label": "Control " + r.route });
    const can = enabled && state.viewer && state.viewer.can_write;
    for (const [mode, label] of [["available", "Available"], ["cooldown", "Cooldown…"], ["paused", "Pause"]]) {
      const btn = el("button", { type: "button", "data-mode": mode, "data-route": r.route, disabled: !can,
        "aria-pressed": r.operator.active === mode ? "true" : "false",
        "aria-label": (mode === "available" ? "Resume " : mode === "paused" ? "Pause " : "Cool down ") + r.route, text: label });
      btn.addEventListener("click", () => openDialog(r, mode, btn));
      wrap.append(btn);
    }
    if (state.viewer && !state.viewer.can_write) wrap.append(el("span", { class: "muted", text: "read-only" }));
    return [wrap];
  }

  function render() {
    const enabled = setBanner();
    state.lastEnabled = enabled;
    $("sign-in").hidden = !!state.viewer || state.loading;
    $("panel").hidden = !state.viewer || !state.data;
    $("who").hidden = !state.viewer;
    if (state.viewer) $("who-text").textContent = state.viewer.actor + " (" + state.viewer.role + ")";
    if (!state.data || !state.viewer) return;
    const rows = $("rows"); rows.replaceChildren();
    for (const r of state.data.routes) {
      const tr = el("tr", { "data-route": r.route });
      const cells = [
        ["Route", [el("b", { text: r.route }), el("div", { class: "models", text: r.models.join(", ") + " · concurrency " + r.cap })], "route"],
        ["Operator setting", operatorCell(r)], ["Provider", providerCell(r)], ["Effective routing", effectiveCell(r)],
        ["Until", untilCell(r)], ["Worker", workerCell(r)], ["Last action", lastCell(r)], ["Control", controlCell(r, enabled)],
      ];
      for (const [label, kids, cls] of cells) tr.append(el("td", { "data-label": label, class: cls || false }, ...kids));
      rows.append(tr);
    }
    $("status-line").textContent = state.data.routes.length + " configured route(s); read " + fmt.format(new Date(state.fetchedAt)) + ".";
    const hist = state.data.historical || [];
    $("historical-wrap").hidden = !hist.length;
    $("historical").replaceChildren(...hist.map((h) => el("li", { text: h.route + " — " + h.effective.reason })));
  }

  function tick() {
    document.querySelectorAll(".countdown").forEach((n) => { n.textContent = countdown(n.dataset.until); });
    if (setBanner() !== state.lastEnabled) render();   // controls lock the moment the data goes stale
  }

  // ---- dialog ---------------------------------------------------------------------------
  const TITLES = { available: "Resume route", cooldown: "Cool down route", paused: "Pause route" };
  function newId() { return (crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random().toString(16).slice(2)).replace(/[^A-Za-z0-9._-]/g, ""); }

  function openDialog(r, mode, opener) {
    state.action = { route: r.route, mode, revision: r.operator.revision, opener };
    state.commandId = newId();
    $("dialog-title").textContent = TITLES[mode];
    $("dialog-route").textContent = r.route + " — operator revision " + r.operator.revision;
    $("cooldown-fields").hidden = mode !== "cooldown";
    $("reason").value = ""; $("dialog-error").hidden = true;
    $("tz-name").textContent = Intl.DateTimeFormat().resolvedOptions().timeZone;
    $("dialog-submit").textContent = mode === "available" ? "Resume" : mode === "paused" ? "Pause until resumed" : "Start cooldown";
    syncPreset(); $("dialog").showModal();
    (mode === "cooldown" ? document.querySelector('input[name="preset"]:checked') : $("reason")).focus();
  }
  function selectedPreset() { return document.querySelector('input[name="preset"]:checked').value; }
  function syncPreset() {
    const p = selectedPreset();
    $("custom-duration").hidden = p !== "duration"; $("custom-until").hidden = p !== "until";
    const secs = durationSeconds();
    $("preview").textContent = secs && secs > 0 ? "Ends " + fmt.format(new Date(serverNow() + secs * 1000)) + "." : "";
  }
  function durationSeconds() {
    const p = selectedPreset();
    if (p === "duration") return Math.round(Number($("dur-n").value) * Number($("dur-u").value));
    if (p === "until") { const t = new Date($("until").value).getTime(); return Number.isFinite(t) ? Math.round((t - serverNow()) / 1000) : null; }
    return Number(p);
  }
  function showDialogError(msg) { const e = $("dialog-error"); e.textContent = msg; e.hidden = false; }
  function flash(kind, text) { const f = $("flash"); f.hidden = false; f.className = "flash " + kind; f.textContent = text; }

  async function submit(ev) {
    ev.preventDefault();
    const a = state.action; if (!a) return;
    const body = { command_id: state.commandId, mode: a.mode, expected_revision: a.revision, reason: $("reason").value.trim() };
    if (a.mode === "cooldown") {
      if (selectedPreset() === "until") {
        const t = new Date($("until").value);
        if (Number.isNaN(t.getTime())) return showDialogError("Choose a date and time.");
        body.until = t.toISOString();   // timezone-aware UTC; the API stores UTC
      } else {
        const secs = durationSeconds();
        if (!secs || secs < 60) return showDialogError("The cooldown must be at least one minute.");
        body.duration_seconds = secs;
      }
    }
    $("dialog-submit").disabled = true;
    $("flash").hidden = true;   // the previous outcome is not this one's
    let res;
    try { res = await api("PUT", "/v1/routes/" + a.route.replaceAll("/", "~") + "/availability", body); }
    catch (_) { res = { status: 0, body: null }; }
    $("dialog-submit").disabled = false;
    if (res.ok) {
      $("dialog").close();
      await load();   // confirm from server state, not from the click
      const row = (state.data && state.data.routes.find((r) => r.route === a.route));
      if (row && row.operator.revision >= res.body.revision) {
        flash("ok", a.route + ": " + (a.mode === "available" ? "resumed" : a.mode === "paused" ? "paused" : "cooling down") + " — acknowledged as revision " + res.body.revision + (res.body.audit === "pending" ? " (audit entry pending)" : "") + ".");
      } else {
        flash("unknown", a.route + ": the router acknowledged revision " + res.body.revision + " but the refreshed state does not show it yet. Reload before acting again.");
      }
      if (a.opener) a.opener.focus();
    } else if (res.status === 409 && res.body && res.body.error === "revision_conflict") {
      $("dialog").close(); await load();
      flash("conflict", a.route + " was changed by someone else (now revision " + res.body.current_revision + "). The panel has refreshed; review it and try again.");
    } else if (res.status === 401) {
      $("dialog").close(); state.viewer = null; render(); flash("rejected", "Your session ended. Sign in again.");
    } else if (res.status === 504 || res.status === 0 || res.status === 503) {
      showDialogError("No acknowledgement (" + (res.body && res.body.message || "network error") + "). The change may or may not have applied; pressing the button again retries it safely (same command id).");
    } else {
      showDialogError("Rejected: " + ((res.body && (res.body.message || JSON.stringify(res.body.detail))) || "HTTP " + res.status));
    }
  }

  // ---- startup --------------------------------------------------------------------------
  async function signIn(ev) {
    ev.preventDefault();
    const res = await api("POST", "/v1/session", { token: $("token").value });
    $("token").value = "";
    if (!res.ok) { const e = $("sign-in-error"); e.hidden = false; e.textContent = (res.body && res.body.message) || "Sign-in failed."; return; }
    state.csrf = res.body.csrf_token; $("sign-in-error").hidden = true; state.loading = true; render(); load();
  }

  document.addEventListener("DOMContentLoaded", async () => {
    $("sign-in-form").addEventListener("submit", signIn);
    $("dialog-form").addEventListener("submit", submit);
    $("dialog-cancel").addEventListener("click", () => $("dialog").close());
    $("dialog").addEventListener("close", () => { if (state.action && state.action.opener) state.action.opener.focus(); });
    document.querySelectorAll('input[name="preset"], #dur-n, #dur-u, #until').forEach((n) => n.addEventListener("input", syncPreset));
    $("sign-out").addEventListener("click", async () => { await api("DELETE", "/v1/session"); state.viewer = null; state.data = null; state.csrf = ""; render(); });
    render();
    await whoami();
    await load();
    setInterval(load, REFRESH_MS);
    setInterval(tick, 1000);
  });
})();
