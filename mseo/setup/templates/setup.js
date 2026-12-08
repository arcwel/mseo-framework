// mseo setup page. The page gathers the form into a plan, signs it with the plan key and opens the link. It runs
// nothing and holds no setup logic: `mseo setup apply` checks the signature, builds the commands, shows them and asks.
"use strict";
(() => {
  const BOOT = JSON.parse(document.getElementById("boot").textContent);
  const main = document.getElementById("main");
  const toastEl = document.getElementById("toast");
  const REDUCED = matchMedia("(prefers-reduced-motion: reduce)").matches;

  // ---------- helpers ----------
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  // One shell word, as Python's shlex.quote writes it: a command the operator copies can hold no second command.
  const shq = (s) => (/^[\w@%+=:,./-]+$/.test(String(s)) ? String(s) : `'${String(s).replace(/'/g, `'"'"'`)}'`);
  const doctorCmd = (slug) => `mseo doctor --workspace ${shq(slug)}`;
  const same = (a, b) => JSON.stringify(a ?? "") === JSON.stringify(b ?? "");
  const clone = (o) => JSON.parse(JSON.stringify(o));
  const sleep = (ms) => new Promise((r) => setTimeout(r, REDUCED ? 0 : ms));
  const ic = (name) => icon(name);

  let toastTimer;
  async function offer(text, label) {
    let copied = false;
    try { await navigator.clipboard.writeText(text); copied = true; } catch { /* clipboard blocked: still show it */ }
    toastEl.innerHTML = `<span>${esc(label ?? (copied ? "Copied" : "Run in Terminal"))}</span><code>${esc(text)}</code>`;
    toastEl.classList.add("is-on");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toastEl.classList.remove("is-on"), 3600);
  }
  function say(text) {
    toastEl.innerHTML = `<span>${esc(text)}</span>`;
    toastEl.classList.add("is-on");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toastEl.classList.remove("is-on"), 4200);
  }

  // ---------- HMAC-SHA256 (inline, no library; checked against RFC 4231 on load) ----------
  const K = new Uint32Array([
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5, 0xd807aa98, 0x12835b01,
    0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc,
    0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147,
    0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070, 0x19a4c116, 0x1e376c08,
    0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3, 0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208,
    0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2]);
  const ror = (x, n) => (x >>> n) | (x << (32 - n));
  function sha256(bytes) {
    const n = bytes.length, buf = new Uint8Array((((n + 9) + 63) >> 6) << 6);
    buf.set(bytes); buf[n] = 0x80;
    const dv = new DataView(buf.buffer);
    dv.setUint32(buf.length - 8, Math.floor(n / 0x20000000)); dv.setUint32(buf.length - 4, (n * 8) >>> 0);
    const h = new Uint32Array([0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19]);
    const w = new Uint32Array(64);
    for (let off = 0; off < buf.length; off += 64) {
      for (let t = 0; t < 16; t++) w[t] = dv.getUint32(off + t * 4);
      for (let t = 16; t < 64; t++) {
        const s0 = ror(w[t - 15], 7) ^ ror(w[t - 15], 18) ^ (w[t - 15] >>> 3);
        const s1 = ror(w[t - 2], 17) ^ ror(w[t - 2], 19) ^ (w[t - 2] >>> 10);
        w[t] = (w[t - 16] + s0 + w[t - 7] + s1) | 0;
      }
      let [a, b, c, d, e, f, g, hh] = h;
      for (let t = 0; t < 64; t++) {
        const t1 = (hh + (ror(e, 6) ^ ror(e, 11) ^ ror(e, 25)) + ((e & f) ^ (~e & g)) + K[t] + w[t]) | 0;
        const t2 = ((ror(a, 2) ^ ror(a, 13) ^ ror(a, 22)) + ((a & b) ^ (a & c) ^ (b & c))) | 0;
        hh = g; g = f; f = e; e = (d + t1) | 0; d = c; c = b; b = a; a = (t1 + t2) | 0;
      }
      [a, b, c, d, e, f, g, hh].forEach((v, i) => { h[i] = (h[i] + v) | 0; });
    }
    const out = new Uint8Array(32), odv = new DataView(out.buffer);
    h.forEach((v, i) => odv.setUint32(i * 4, v));
    return out;
  }
  function hmacSha256(key, msg) {
    let k = key.length > 64 ? sha256(key) : key;
    const kp = new Uint8Array(64); kp.set(k);
    const inner = new Uint8Array(64 + msg.length), outer = new Uint8Array(64 + 32);
    for (let i = 0; i < 64; i++) { inner[i] = kp[i] ^ 0x36; outer[i] = kp[i] ^ 0x5c; }
    inner.set(msg, 64); outer.set(sha256(inner), 64);
    return sha256(outer);
  }
  const utf8 = (s) => new TextEncoder().encode(s);
  const hex = (b) => Array.from(b, (x) => x.toString(16).padStart(2, "0")).join("");
  const unhex = (s) => new Uint8Array(s.match(/../g).map((x) => parseInt(x, 16)));
  const b64url = (s) => { let bin = ""; utf8(s).forEach((x) => { bin += String.fromCharCode(x); }); return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, ""); };
  const unb64url = (s) => { const bin = atob(s.replace(/-/g, "+").replace(/_/g, "/")); return new TextDecoder().decode(Uint8Array.from(bin, (c) => c.charCodeAt(0))); };
  const SELF_TEST = (() => {
    const v1 = hex(hmacSha256(new Uint8Array(20).fill(0x0b), utf8("Hi There")));
    const v2 = hex(hmacSha256(utf8("Jefe"), utf8("what do ya want for nothing?")));
    return v1 === "b0344c61d8db38535ca8afceaf0bf12b881dc200c9833da726e9376c2e32cff7"
      && v2 === "5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843";
  })();

  // ---------- model ----------
  const STEPS = [
    ["workspace", "Workspace"], ["details", "Customer details"], ["sources", "Accounts and data sources"],
    ["credentials", "Credentials"], ["google_api", "Google API connections"], ["identity", "Chrome identity"],
    ["schedule", "Schedule and wake"], ["delivery", "Report delivery"], ["alerts", "Alerts and heartbeat"], ["seal", "Seal and doctor"],
  ];
  const DETAILS = [
    { path: "$.business.name", label: "Business name", re: /\S/, bad: "Required" },
    { path: "$.business.site", label: "Website", hint: "Starts with https://", re: /^https:\/\/[A-Za-z0-9.-]+(:\d+)?(\/\S*)?$/, bad: "Must start with https://" },
    { path: "$.business.phone", label: "Phone", hint: "(NNN) NNN-NNNN or +1 and 10 digits", re: /^(\+[1-9]\d{6,14}|\(\d{3}\) \d{3}-\d{4})$/, bad: "Use (NNN) NNN-NNNN or +1 and 10 digits" },
    { path: "$.timezone", label: "Customer's time zone", tz: true },
    { path: "$.identity.email", label: "Identity email", hint: "The Google account mseo signs in as for this customer", re: /^[^@\s<>]+@[^@\s<>]+\.[A-Za-z]{2,}$/, bad: "Not an email address" },
    { path: "$.cms.site", label: "WordPress site", hint: "Where posts are published", re: /^https:\/\/[A-Za-z0-9.-]+(:\d+)?(\/\S*)?$/, bad: "Must start with https://" },
  ];
  const TZS = ["America/New_York", "America/Chicago", "America/Denver", "America/Phoenix", "America/Los_Angeles", "America/Anchorage", "Pacific/Honolulu"];
  const SOURCES = [
    { key: "search_console", label: "Search Console", idLabel: "Property", hint: "sc-domain:example.com", re: /^(sc-domain:[a-z0-9.-]+\.[a-z]{2,}|https:\/\/\S+)$/ },
    { key: "ga4", label: "Google Analytics 4", idLabel: "Property ID", hint: "Digits, for example 381204417", re: /^\d{6,12}$/ },
    { key: "google_ads", label: "Google Ads", idLabel: "Customer ID", hint: "NNN-NNN-NNNN", re: /^\d{3}-\d{3}-\d{4}$/ },
    { key: "business_profile", label: "Business Profile", idLabel: "Location ID", hint: "Digits from the profile's URL", re: /^\d{6,25}$/ },
  ];
  const SEALED = /^\$\.accounts\.[a-z_]+\.(enabled|api)$|^\$\.identity\.allow_shared$|^\$\.delivery\.recipients$/;
  const DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
  const CLIENT_RE = /^\/Users\/[^/]+\/.+\.json$/;

  let base, draft, lastLink = null;
  function reset() {
    base = clone(BOOT.state);
    base.plan_key = BOOT.plan_key;
    draft = { ws: {}, added: [], wake: "", alerts: { password: false, heartbeat: false } };
  }
  const wsList = () => [...base.workspaces, ...draft.added];
  const wsBySlug = (slug) => wsList().find((w) => w.slug === slug);
  const d = (ws) => (draft.ws[ws.slug] ??= { set: {}, creds: {}, connect: {}, client_file: "", ads_customer_id: "", ads_login_customer_id: "", identity: false, schedule: {}, pull_test: false });
  const cur = (ws, path) => ws.values[path] ?? (path === "$.locations" ? [] : path.endsWith(".enabled") || path.endsWith(".api") ? false : "");
  const val = (ws, path) => (path in d(ws).set ? d(ws).set[path] : cur(ws, path));
  function setVal(ws, path, v) {
    if (!ws.isNew && same(v, cur(ws, path))) delete d(ws).set[path];
    else d(ws).set[path] = v;
  }
  const schedCur = (ws, k) => ws.schedule?.[k] ?? "";
  const schedVal = (ws, k) => (k in d(ws).schedule ? d(ws).schedule[k] : schedCur(ws, k));
  function setSched(ws, k, v) {
    if (!ws.isNew && v === schedCur(ws, k)) delete d(ws).schedule[k];
    else d(ws).schedule[k] = v;
  }
  const label = (ws) => val(ws, "$.business.name") || ws.slug;

  function missingFields(ws) {
    const out = DETAILS.filter((f) => !String(val(ws, f.path) ?? "").trim()).map((f) => f.label.toLowerCase());
    if (!(val(ws, "$.locations") || []).length) out.push("locations");
    return out;
  }
  function fieldError(f, v) {
    if (f.tz || v === "" || v == null) return "";
    return f.re && !f.re.test(v) ? f.bad : "";
  }
  function errors(ws) {
    const out = [];
    DETAILS.forEach((f) => { const e = fieldError(f, val(ws, f.path)); if (e && f.path in d(ws).set) out.push(`${label(ws)}: ${f.label} — ${e}`); });
    SOURCES.forEach((s) => {
      const p = `$.accounts.${s.key}.id`, v = val(ws, p);
      if (p in d(ws).set && v && !s.re.test(v)) out.push(`${label(ws)}: ${s.label} ${s.idLabel} — use ${s.hint}`);
    });
    const dd = d(ws);
    if (Object.values(dd.connect).some(Boolean) && !CLIENT_RE.test(dd.client_file)) out.push(`${label(ws)}: OAuth client file — an absolute path to a .json file in your home folder`);
    if (dd.connect["google-ads"] && !/^\d{3}-?\d{3}-?\d{4}$/.test(dd.ads_customer_id)) out.push(`${label(ws)}: Ads customer ID — NNN-NNN-NNNN`);
    const w = schedVal(ws, "weekly");
    if ("weekly" in dd.schedule && w && !/^(Mon|Tue|Wed|Thu|Fri|Sat|Sun)@([01]\d|2[0-3]):[0-5]\d$/.test(w)) out.push(`${label(ws)}: weekly time`);
    const md = schedVal(ws, "monthly_days");
    if ("monthly_days" in dd.schedule && md) {
      const m = md.match(/^(\d{1,2})-(\d{1,2})$/);
      if (!m || +m[1] < 1 || +m[2] > 28 || +m[1] > +m[2]) out.push(`${label(ws)}: monthly days — two days from 1 to 28, like 1-3`);
    }
    return out;
  }

  // Which steps an edit touches (the gold markers).
  function edited(ws) {
    const dd = d(ws), keys = Object.keys(dd.set), out = new Set();
    if (ws.isNew) out.add("workspace");
    if (keys.some((k) => DETAILS.some((f) => f.path === k) || k === "$.locations")) out.add("details");
    if (keys.some((k) => k.startsWith("$.accounts."))) out.add("sources");
    if (keys.includes("$.delivery.recipients")) out.add("delivery");
    if (Object.values(dd.creds).some(Boolean)) out.add("credentials");
    if (Object.values(dd.connect).some(Boolean)) out.add("google_api");
    if (dd.identity) out.add("identity");
    if (Object.keys(dd.schedule).length) out.add("schedule");
    if (dd.pull_test || (ws.sealed && keys.some((k) => SEALED.test(k)))) out.add("seal");
    return out;
  }
  const hasChanges = (ws) => edited(ws).size > 0;

  // ---------- wake projection (mirrors milestone 1's expected_wake, simplified: no stagger or sign-in slot) ----------
  function zoneOffsetMin(zone, at) {
    const parts = Object.fromEntries(new Intl.DateTimeFormat("en-US", { timeZone: zone, hourCycle: "h23", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" })
      .formatToParts(at).map((p) => [p.type, p.value]));
    const asUtc = Date.UTC(+parts.year, +parts.month - 1, +parts.day, +parts.hour % 24, +parts.minute);
    return Math.round((asUtc - at.getTime()) / 60000);
  }
  const toMin = (hhmm) => { const [h, m] = hhmm.split(":").map(Number); return h * 60 + m; };
  const toHHMM = (m) => `${String(Math.floor(m / 60)).padStart(2, "0")}:${String(m % 60).padStart(2, "0")}`;
  function macMinutes(hhmm, zone) {
    const now = new Date(), shift = zoneOffsetMin(base.mac_zone, now) - zoneOffsetMin(zone || base.mac_zone, now);
    return ((toMin(hhmm) + shift) % 1440 + 1440) % 1440;
  }
  function expectedWake(useDraft) {
    let earliest = null;
    for (const ws of wsList()) {
      if (ws.isNew && !useDraft) continue;
      const get = (k) => (useDraft ? schedVal(ws, k) : schedCur(ws, k));
      const zone = useDraft ? val(ws, "$.timezone") : cur(ws, "$.timezone");
      const times = [];
      const w = get("weekly"); if (w && w.includes("@")) times.push(w.split("@")[1]);
      const mt = get("monthly_time"); if (mt && get("monthly_days")) times.push(mt);
      for (const t of times) { const m = macMinutes(t, zone); earliest = earliest == null ? m : Math.min(earliest, m); }
    }
    if (earliest == null) return null;
    return { days: "MTWRFSU", time: toHHMM(Math.max(0, earliest - 10)) };
  }
  const covers = (current, expected) => !expected || (current && [...expected.days].every((c) => current.days.includes(c)) && toMin(current.time) <= toMin(expected.time));
  const fmtWake = (w) => (w ? `${w.days === "MTWRFSU" ? "Every day" : w.days} ${w.time}` : "None");

  // ---------- plan ----------
  function planFor(ws) {
    const dd = d(ws), set = {}, unset = [];
    for (const [k, v] of Object.entries(dd.set)) {
      if (v === "" || (Array.isArray(v) && !v.length)) { if (!ws.isNew) unset.push(k); } else set[k] = v;
    }
    const connect = Object.entries(dd.connect).filter(([, on]) => on).map(([service]) => ({
      service, client_file: dd.client_file,
      ...(service === "google-ads" ? { ads_customer_id: dd.ads_customer_id, ...(dd.ads_login_customer_id ? { ads_login_customer_id: dd.ads_login_customer_id } : {}) } : {}),
    }));
    const schedule = {};
    for (const k of ["weekly", "monthly_days", "monthly_time"]) if (k in dd.schedule && dd.schedule[k]) schedule[k] = dd.schedule[k];
    return {
      slug: ws.slug, new: Boolean(ws.isNew), set, unset,
      credentials: Object.entries(dd.creds).filter(([, on]) => on).map(([s]) => s),
      connect, identity: dd.identity, schedule, pull_test: Boolean(ws.isNew || dd.pull_test),
    };
  }
  function buildPlan() {
    const alerts = [];
    if (draft.alerts.password) alerts.push({ item: "password", replace: base.machine.alerts.password });
    if (draft.alerts.heartbeat) alerts.push({ item: "heartbeat", replace: base.machine.alerts.heartbeat });
    return {
      v: 1, issued_at: new Date().toISOString().replace(/\.\d+Z$/, "Z"), page_id: base.page_id,
      workspaces: wsList().filter(hasChanges).map(planFor),
      ...(draft.wake ? { wake: draft.wake } : {}),
      alerts,
    };
  }
  function signLink(plan, keyHex) {
    const p = b64url(JSON.stringify(plan));
    return `mseo://apply?v=1&plan=${p}&sig=${hex(hmacSha256(unhex(keyHex), utf8(p)))}`;
  }
  const changeCount = () => wsList().reduce((n, ws) => n + edited(ws).size, 0) + (draft.wake ? 1 : 0) + (draft.alerts.password ? 1 : 0) + (draft.alerts.heartbeat ? 1 : 0);
  const allErrors = () => wsList().flatMap(errors).concat(draft.wake && !/^([01]\d|2[0-3]):[0-5]\d$/.test(draft.wake) ? ["This Mac: wake time"] : []);

  // ---------- rendering ----------
  const chip = (s, text) => `<span class="mc-chip" data-s="${esc(s)}">${esc(text ?? { done: "Done", todo: "To do", failing: "Failing", edited: "Edited" }[s])}</span>`;
  const head = (crumb, title, sub, tools = "") => `
    <header class="mc-head"><div><div class="mc-crumb">${crumb}</div><h1 class="mc-title">${esc(title)}</h1>${sub ? `<p class="mc-sub">${sub}</p>` : ""}</div>
    <div class="mc-tools">${tools}</div></header>`;
  const field = (ws, f) => {
    const v = val(ws, f.path), changed = f.path in d(ws).set && !ws.isNew, err = fieldError(f, v);
    const id = esc(`f-${ws.slug}-${f.path.replace(/\W/g, "_")}`);  // goes into id, for and aria-describedby
    const input = f.tz
      ? `<select class="sp-select${changed ? " is-changed" : ""}" id="${id}" data-ws="${esc(ws.slug)}" data-path="${esc(f.path)}">${["", ...TZS].map((z) => `<option value="${esc(z)}"${z === v ? " selected" : ""}>${esc(z || "Pick a time zone")}</option>`).join("")}</select>`
      : `<input class="sp-input${changed ? " is-changed" : ""}" id="${id}" data-ws="${esc(ws.slug)}" data-path="${esc(f.path)}" value="${esc(v)}" placeholder="${esc(f.hint ?? "")}" aria-invalid="${err ? "true" : "false"}" aria-describedby="${id}-h" />`;
    const was = changed ? `<span class="sp-was">Was <s>${esc(cur(ws, f.path) || "empty")}</s></span>` : "";
    return `<label class="sp-field" for="${id}"><span>${esc(f.label)}</span>${input}<small id="${id}-h" class="${err ? "is-bad" : ""}">${esc(err || f.hint || "")}</small>${was}</label>`;
  };

  function stepBody(ws, id) {
    const dd = d(ws);
    switch (id) {
      case "workspace":
        return ws.isNew
          ? `<div class="sp-note">${ic("folderPlus")}<span>Apply creates <code>${esc(ws.slug)}</code> from the workspace template. Its folder lives outside every repo, next to the other workspaces.</span></div>`
          : `<p class="mc-hint">Slug <code>${esc(ws.slug)}</code>. The slug can't change after the workspace exists.</p>`;
      case "details": {
        const locs = val(ws, "$.locations") || [];
        return `<div class="sp-grid">${DETAILS.map((f) => field(ws, f)).join("")}</div>
          <div class="sp-field is-wide"><span>Locations</span>
          ${locs.map((l, i) => `<div class="sp-loc">
            <label class="sp-field"><small>Label</small><input class="sp-input" data-ws="${esc(ws.slug)}" data-loc="${i}" data-k="label" value="${esc(l.label)}" placeholder="Main office" /></label>
            <label class="sp-field"><small>Street address</small><input class="sp-input" data-ws="${esc(ws.slug)}" data-loc="${i}" data-k="address" value="${esc(l.address)}" placeholder="410 SE Morrison St, Portland, OR 97214" /></label>
            <label class="sp-field"><small>City</small><input class="sp-input" data-ws="${esc(ws.slug)}" data-loc="${i}" data-k="city" value="${esc(l.city)}" placeholder="Portland" /></label>
            <button type="button" class="sp-icon-btn" data-act="loc-del" data-ws="${esc(ws.slug)}" data-i="${i}" aria-label="Remove location ${i + 1}"><svg viewBox="0 0 24 24"><path d="M6 6l12 12M18 6 6 18"/></svg></button>
          </div>`).join("") || `<small>No locations yet. Add the customer's main office.</small>`}
          <button type="button" class="mc-pill sp-add" data-act="loc-add" data-ws="${esc(ws.slug)}">${ic("plus")}Add a location</button></div>`;
      }
      case "sources":
        return `<div class="sp-rows">${SOURCES.map((s) => {
          const ep = `$.accounts.${s.key}.enabled`, ip = `$.accounts.${s.key}.id`, on = Boolean(val(ws, ep)), idv = val(ws, ip);
          const changed = ep in dd.set || ip in dd.set, err = idv && !s.re.test(idv);
          return `<div class="sp-row${changed && !ws.isNew ? " is-changed" : ""}">
            <div class="sp-row-name"><b>${esc(s.label)} ${ws.sealed ? `<span class="sp-lock" title="Changing this needs your approval in Terminal">Sealed</span>` : ""}</b><small>${on ? "On" : "Off"}${ep in dd.set && !ws.isNew ? ` · was ${cur(ws, ep) ? "on" : "off"}` : ""}</small></div>
            <label class="sp-field"><small class="${err ? "is-bad" : ""}">${esc(err ? `Use ${s.hint}` : `${s.idLabel} · ${s.hint}`)}</small>
              <input class="sp-input is-mono${ip in dd.set && !ws.isNew ? " is-changed" : ""}" data-ws="${esc(ws.slug)}" data-path="${esc(ip)}" value="${esc(idv)}" ${on ? "" : "disabled"} aria-label="${esc(s.label)} ${esc(s.idLabel)}" aria-invalid="${err ? "true" : "false"}" /></label>
            <input type="checkbox" role="switch" class="sp-switch" data-ws="${esc(ws.slug)}" data-path="${esc(ep)}" ${on ? "checked" : ""} aria-label="Pull ${esc(s.label)}" />
          </div>`;
        }).join("")}</div>`;
      case "credentials": {
        const has = ws.credentials?.wordpress;
        return `<div class="sp-rows"><div class="sp-row${dd.creds.wordpress ? " is-changed" : ""}">
            <div class="sp-row-name"><b>WordPress app password</b><small>${has ? "Stored in the Keychain" : "Not stored"}</small></div>
            <small class="sp-was">Site, user and app password for ${esc(val(ws, "$.cms.site") || "the WordPress site")}. From WordPress › Users › the editor › Application Passwords.</small>
            <label class="sp-check"><input type="checkbox" data-ws="${esc(ws.slug)}" data-cred="wordpress" ${dd.creds.wordpress ? "checked" : ""} />${has ? "Replace" : "Store"}</label>
          </div></div>
          <div class="sp-note">${ic("shield")}<span>Secrets are never typed on this page. Terminal asks for them at a hidden prompt, and they go straight to the Keychain.</span></div>`;
      }
      case "google_api": {
        const rows = [
          ["google", "Google (Search Console, GA4)", ws.credentials?.google_oauth ? "Connected by API" : "Not connected", ws.credentials?.google_oauth],
          ["google-ads", "Google Ads API", ws.credentials?.google_ads_api ? "Connected by API" : val(ws, "$.accounts.google_ads.enabled") ? "Pulls through the browser" : "Google Ads is off", ws.credentials?.google_ads_api],
          ["google-business", "Business Profile API", ws.credentials?.google_business_api ? "Connected by API" : "Not connected", ws.credentials?.google_business_api],
        ];
        const any = Object.values(dd.connect).some(Boolean), ferr = any && dd.client_file && !CLIENT_RE.test(dd.client_file);
        return `<div class="sp-rows">${rows.map(([svc, name, status, has]) => `<div class="sp-row${dd.connect[svc] ? " is-changed" : ""}">
            <div class="sp-row-name"><b>${esc(name)}</b><small>${esc(status)}</small></div>
            <small class="sp-was">${svc === "google-business" ? "Google must approve Business Profile API access for the Cloud project first." : svc === "google-ads" ? "Needs the adwords scope on the same OAuth client." : "One consent covers Search Console and GA4."}</small>
            <label class="sp-check"><input type="checkbox" data-ws="${esc(ws.slug)}" data-connect="${svc}" ${dd.connect[svc] ? "checked" : ""} />${has ? "Reconnect" : "Connect"}</label>
          </div>`).join("")}</div>
          ${any ? `<div class="sp-grid">
            <label class="sp-field is-wide"><span>OAuth client file</span><input class="sp-input is-mono" data-ws="${esc(ws.slug)}" data-dd="client_file" value="${esc(dd.client_file)}" placeholder="/Users/you/Downloads/client_secret_….json" aria-invalid="${ferr ? "true" : "false"}" />
              <small class="${ferr ? "is-bad" : ""}">${ferr ? "An absolute path to a .json file in your home folder" : "Downloaded from Google Cloud › Credentials. The file stays on this Mac; only its path goes in the plan."}</small></label>
            ${dd.connect["google-ads"] ? `<label class="sp-field"><span>Ads customer ID</span><input class="sp-input is-mono" data-ws="${esc(ws.slug)}" data-dd="ads_customer_id" value="${esc(dd.ads_customer_id)}" placeholder="NNN-NNN-NNNN" /></label>
            <label class="sp-field"><span>Manager (MCC) ID <small>optional</small></span><input class="sp-input is-mono" data-ws="${esc(ws.slug)}" data-dd="ads_login_customer_id" value="${esc(dd.ads_login_customer_id)}" placeholder="NNN-NNN-NNNN" /></label>` : ""}
          </div>` : ""}`;
      }
      case "identity": {
        const email = val(ws, "$.identity.email");
        return `<label class="sp-check"><input type="checkbox" data-ws="${esc(ws.slug)}" data-dd="identity" ${dd.identity ? "checked" : ""} ${email ? "" : "disabled"} />${ws.steps.identity[0] === "done" ? "Check the Chrome sign-in again" : "Set up the Chrome profile and sign in"}</label>
          <p class="mc-hint">${email ? `Chrome signs in as <code>${esc(email)}</code>. Terminal opens Chrome and waits while you sign in.` : "Add the identity email in Customer details first."}</p>`;
      }
      case "schedule": {
        const pt = dd.parts ?? {}, w = schedVal(ws, "weekly"), [wd0, wt0] = w ? w.split("@") : ["", ""];
        const wd = pt["weekly-day"] ?? wd0, wt = pt["weekly-time"] ?? wt0;
        const md = schedVal(ws, "monthly_days"), [ma0, mb0] = md ? md.split("-") : ["", ""], mt = schedVal(ws, "monthly_time");
        const ma = pt["mdays-a"] ?? ma0, mb = pt["mdays-b"] ?? mb0;
        const zone = val(ws, "$.timezone") || base.mac_zone;
        const exp = expectedWake(true), now = base.machine.wake, ok = covers(draft.wake ? { days: "MTWRFSU", time: draft.wake } : now, exp);
        const dayOpts = (sel) => ["", ...DAYS].map((x) => `<option value="${x}"${x === sel ? " selected" : ""}>${x || "Day"}</option>`).join("");
        const numOpts = (sel) => ["", ...Array.from({ length: 28 }, (_, i) => String(i + 1))].map((x) => `<option value="${x}"${x === sel ? " selected" : ""}>${x || "—"}</option>`).join("");
        const ch = (k) => (k in dd.schedule && !ws.isNew ? " is-changed" : "");
        return `<div class="sp-grid">
            <div class="sp-field"><span>Weekly run</span><div style="display:flex;gap:8px">
              <select class="sp-select${ch("weekly")}" data-ws="${esc(ws.slug)}" data-sched="weekly-day" aria-label="Weekly day">${dayOpts(wd)}</select>
              <input type="time" class="sp-input${ch("weekly")}" data-ws="${esc(ws.slug)}" data-sched="weekly-time" value="${esc(wt)}" aria-label="Weekly time" /></div>
              <small>${esc(zone)} (the customer's time)${"weekly" in dd.schedule && schedCur(ws, "weekly") ? ` · was ${esc(schedCur(ws, "weekly").replace("@", " "))}` : ""}</small></div>
            <div class="sp-field"><span>Monthly report</span><div style="display:flex;gap:8px;align-items:center">
              <select class="sp-select${ch("monthly_days")}" data-ws="${esc(ws.slug)}" data-sched="mdays-a" aria-label="First day of the month">${numOpts(ma)}</select><span>to</span>
              <select class="sp-select${ch("monthly_days")}" data-ws="${esc(ws.slug)}" data-sched="mdays-b" aria-label="Last day of the month">${numOpts(mb)}</select>
              <input type="time" class="sp-input${ch("monthly_time")}" data-ws="${esc(ws.slug)}" data-sched="mtime" value="${esc(mt)}" aria-label="Monthly time" /></div>
              <small>Runs on the first day in the window that the weekly data is ready</small></div>
          </div>
          <div class="sp-wake">
            <div><small>Mac wakes now</small><b>${esc(fmtWake(now))}</b><em>Set with pmset</em></div>
            <div><small>Jobs need</small><b>${esc(fmtWake(exp))}</b><em>10 minutes before the earliest job, in ${esc(base.mac_zone)}</em></div>
            <div><small>Covered</small><b>${ok ? "Yes" : "No"}</b><em>${ok ? "Every job starts after the Mac wakes" : "Apply adds wake set, which asks your Mac password"}</em></div>
          </div>`;
      }
      case "delivery": {
        const on = BOOT.state.machine.delivery_supported, list = val(ws, "$.delivery.recipients") || [];
        return `<label class="sp-field is-wide"><span>Report recipients</span>
          <textarea class="sp-input is-mono${"$.delivery.recipients" in dd.set && !ws.isNew ? " is-changed" : ""}" rows="3" data-ws="${esc(ws.slug)}" data-recip="1" ${on ? "" : "disabled"} placeholder="owner@example.com" aria-label="Report recipients, one address per line">${esc(list.join("\n"))}</textarea>
          <small>${on ? "One address per line, up to 5. The monthly report goes only to these, after you approve it." : "Needs report delivery, which this install does not have yet."}</small></label>`;
      }
      case "alerts": {
        const m = base.machine.alerts;
        return `<p class="mc-hint">Alerts are set once for this Mac, not per customer. Password ${m.password ? "stored" : "missing"}, heartbeat URL ${m.heartbeat ? "set" : "not set"}.</p>
          <button type="button" class="mc-pill" data-go="mac">${ic("home")}Set them on This Mac</button>`;
      }
      case "seal": {
        const sealedTouched = Object.keys(dd.set).filter((k) => SEALED.test(k));
        return `${ws.sealed && sealedTouched.length ? `<div class="sp-note is-warn">${ic("shield")}<span>You changed a sealed field (${sealedTouched.map((k) => `<code>${esc(k)}</code>`).join(", ")}). Terminal shows the change and asks you to type <b>yes</b> before any sign-in or secret prompt. If you refuse, nothing after it runs.</span></div>` : ""}
          <label class="sp-check"><input type="checkbox" data-ws="${esc(ws.slug)}" data-dd="pull_test" ${dd.pull_test || ws.isNew ? "checked" : ""} ${ws.isNew ? "disabled" : ""} />Pull each source once, then seal${ws.isNew ? " (always for a new workspace)" : ""}</label>
          <p class="mc-hint">${ws.sealed ? "Sealed." : "Never sealed."} Doctor runs for every workspace in the plan at the end, after the wake and alerts.</p>`;
      }
    }
    return "";
  }

  function renderWorkspace(ws) {
    const ed = edited(ws), open = ws.steps;
    const steps = STEPS.map(([id, title], i) => {
      const [s, reason] = open[id];
      return `<li class="mc-card sp-step" id="step-${esc(ws.slug)}-${id}" data-s="${s}" data-edited="${ed.has(id)}">
        <div class="sp-step-head"><span class="sp-num" aria-hidden="true">${s === "done" ? "✓" : i + 1}</span>
          <h3>${esc(title)}</h3><div class="sp-chips">${chip(s)}${ed.has(id) ? chip("edited") : ""}</div>
          <p class="sp-reason">${esc(reason)}</p></div>
        <div class="sp-body">${stepBody(ws, id)}</div></li>`;
    }).join("");
    const done = STEPS.filter(([id]) => open[id][0] === "done").length;
    return `${head(`<b>Customers</b> · ${esc(ws.slug)}`, label(ws), `${done} of ${STEPS.length} steps done.${ed.size ? ` ${ed.size} edited, not applied yet.` : ""}`,
      `<button type="button" class="mc-pill" data-copy="${esc(doctorCmd(ws.slug))}">${ic("copy")}Copy doctor</button>`)}
      <nav class="sp-progress" aria-label="Steps">${STEPS.map(([id, t]) => `<a href="#step-${esc(ws.slug)}-${id}" data-s="${open[id][0]}" data-edited="${ed.has(id)}" title="${esc(t)}: ${esc(open[id][0])}" aria-label="${esc(t)}: ${esc(open[id][0])}"></a>`).join("")}</nav>
      <ol class="sp-steps">${steps}</ol>`;
  }

  function renderMac() {
    const m = base.machine, exp = expectedWake(true), now = m.wake;
    const rows = wsList().map((ws) => {
      const done = STEPS.filter(([id]) => ws.steps[id][0] === "done").length, bad = STEPS.filter(([id]) => ws.steps[id][0] === "failing").length;
      return `<div class="sp-row"><div class="sp-row-name"><b>${esc(label(ws))}</b><small><code>${esc(ws.slug)}</code></small></div>
        <small class="sp-was">${done} of ${STEPS.length} done${bad ? ` · ${bad} failing` : ""}${hasChanges(ws) ? ` · ${edited(ws).size} edited` : ""}</small>
        <button type="button" class="mc-pill" data-go="ws:${esc(ws.slug)}">Open</button></div>`;
    }).join("");
    return `${head("<b>This Mac</b>", "Setup", "Every customer on this Mac and the settings they share. Change anything, then Apply: Terminal lists each command and asks once.",
      `<button type="button" class="mc-pill" data-copy="mseo setup show">${ic("copy")}Copy setup show</button>`)}
      <section class="mc-card"><h2>Customers</h2><p class="mc-hint">Each has ${STEPS.length} setup steps.</p><div class="sp-rows">${rows}</div>
        <button type="button" class="mc-pill sp-add" data-go="add" style="margin-top:14px">${ic("plus")}Add a workspace</button></section>
      <section class="mc-card"><h2>Wake</h2><p class="mc-hint">The Mac must be awake when a job starts. Leave the time empty and Apply works it out from the schedules.</p>
        <div class="sp-wake">
          <div><small>Mac wakes now</small><b>${esc(fmtWake(now))}</b><em>Repeating wake from pmset</em></div>
          <div><small>Jobs need</small><b>${esc(fmtWake(exp))}</b><em>With your edits</em></div>
          <div><small>Covered</small><b>${covers(draft.wake ? { days: "MTWRFSU", time: draft.wake } : now, exp) ? "Yes" : "No"}</b><em>Watchdog passes at ${esc(m.watchdog_times.join(" and "))} may run late</em></div>
        </div>
        <label class="sp-field" style="max-width:260px;margin-top:14px"><span>Set the wake yourself <small>optional</small></span>
          <input type="time" class="sp-input${draft.wake ? " is-changed" : ""}" data-mac="wake" value="${esc(draft.wake)}" aria-label="Wake time" /><small>Every day. Applying asks your Mac password.</small></label></section>
      <section class="mc-card"><h2>Alerts and heartbeat</h2><p class="mc-hint">How mseo tells you a run failed, and the push URL that proves the Mac is alive. Both are typed in Terminal at a hidden prompt.</p>
        <div class="sp-rows">
          <div class="sp-row${draft.alerts.password ? " is-changed" : ""}"><div class="sp-row-name"><b>Alert email app password</b><small>${m.alerts.password ? "Stored" : "Missing"}</small></div><small class="sp-was">Used to send the failure email.</small>
            <label class="sp-check"><input type="checkbox" data-alert="password" ${draft.alerts.password ? "checked" : ""} />${m.alerts.password ? "Replace" : "Store"}</label></div>
          <div class="sp-row${draft.alerts.heartbeat ? " is-changed" : ""}"><div class="sp-row-name"><b>Heartbeat push URL</b><small>${m.alerts.heartbeat ? "Set" : "Not set"}</small></div><small class="sp-was">Never shown here; it carries a token.</small>
            <label class="sp-check"><input type="checkbox" data-alert="heartbeat" ${draft.alerts.heartbeat ? "checked" : ""} />${m.alerts.heartbeat ? "Replace" : "Set"}</label></div>
        </div></section>
      <section class="mc-card"><h2>mseo on this Mac</h2><div class="sp-rows">
        <div class="sp-row"><div class="sp-row-name"><b>Release</b><small>The pinned copy jobs run from</small></div><code>${esc(m.release)}</code><span></span></div>
        <div class="sp-row"><div class="sp-row-name"><b>Link handler</b><small>Lets Apply open Terminal</small></div><span>${chip(handlerOn() ? "done" : "todo", handlerOn() ? "Installed" : "Not installed")}</span>
          ${handlerOn() ? "<span></span>" : `<button type="button" class="mc-pill" data-copy="mseo setup handler install">${ic("copy")}Copy install</button>`}</div>
      </div></section>`;
  }

  function renderAdd() {
    return `${head("<b>Customers</b> · new", "Add a workspace", "Pick the slug: lowercase letters, digits and dashes, starting with a letter. It names the folder and every job, and can't change later.")}
      <section class="mc-card"><form id="add-form" class="sp-grid">
        <label class="sp-field"><span>Slug</span><input class="sp-input is-mono" id="add-slug" required pattern="[a-z][a-z0-9-]{1,30}" placeholder="acme-dental" autocomplete="off" /><small id="add-err">2 to 31 characters</small></label>
        <label class="sp-field"><span>Business name</span><input class="sp-input" id="add-name" placeholder="Acme Dental" /></label>
        <div class="sp-field is-wide"><button class="mc-pill is-primary" type="submit" style="justify-self:start">${ic("plus")}Add to the plan</button>
          <small>Nothing is created until you Apply. Then the workspace starts from the template, and Terminal asks for anything still missing.</small></div>
      </form></section>`;
  }

  function renderReview() {
    const plan = buildPlan(), errs = allErrors(), n = changeCount();
    if (!n) return `${head("<b>Review</b>", "Review and apply", "")}<section class="mc-card sp-empty">No changes yet. Edit a customer or This Mac, then come back here.</section>`;
    const changes = [];
    for (const ws of wsList().filter(hasChanges)) {
      const dd = d(ws);
      if (ws.isNew) changes.push([ws.slug, "New workspace"]);
      for (const [k, v] of Object.entries(dd.set)) changes.push([ws.slug, `<code>${esc(k)}</code> ${ws.isNew ? "" : `<s>${esc(JSON.stringify(cur(ws, k)))}</s> → `}<ins>${esc(JSON.stringify(v))}</ins>${SEALED.test(k) && ws.sealed ? ` <span class="sp-lock">Sealed</span>` : ""}`]);
      for (const [s, on] of Object.entries(dd.creds)) if (on) changes.push([ws.slug, `${ws.credentials?.[s] ? "Replace" : "Store"} the ${esc(s)} credential (typed in Terminal)`]);
      for (const [s, on] of Object.entries(dd.connect)) if (on) changes.push([ws.slug, `Connect ${esc(s)} with <code>${esc(dd.client_file || "?")}</code>`]);
      if (dd.identity) changes.push([ws.slug, "Set up the Chrome profile and check sign-in"]);
      for (const [k, v] of Object.entries(dd.schedule)) changes.push([ws.slug, `${esc(k.replace("_", " "))} <s>${esc(schedCur(ws, k) || "none")}</s> → <ins>${esc(v || "none")}</ins>`]);
      if (dd.pull_test && !ws.isNew) changes.push([ws.slug, "Pull test, then seal"]);
    }
    if (draft.wake) changes.push(["This Mac", `Wake <s>${esc(fmtWake(base.machine.wake))}</s> → <ins>Every day ${esc(draft.wake)}</ins>`]);
    if (draft.alerts.password) changes.push(["This Mac", `${base.machine.alerts.password ? "Replace" : "Store"} the alert email password (typed in Terminal)`]);
    if (draft.alerts.heartbeat) changes.push(["This Mac", `${base.machine.alerts.heartbeat ? "Replace" : "Set"} the heartbeat URL (typed in Terminal)`]);
    const ready = !errs.length;
    const link = errs.length ? "" : signLink(plan, base.plan_key);
    return `${head("<b>Review</b>", "Review and apply", `${n} change${n === 1 ? "" : "s"}. Apply opens Terminal, which shows every command with old and new values and asks once before anything runs.`,
      `<button type="button" class="mc-pill" data-act="discard">Discard changes</button>`)}
      ${errs.length ? `<section class="mc-card"><div class="sp-note is-warn">${ic("shield")}<span><b>Fix these first:</b><br>${errs.map(esc).join("<br>")}</span></div></section>` : ""}
      <section class="mc-card"><h2>What changes</h2><ul class="sp-changes">${changes.map(([k, v]) => `<li><span class="k">${esc(k)}</span><span class="v">${v}</span></li>`).join("")}</ul></section>
      ${ready ? `<section class="mc-card"><h2>What happens next</h2><p class="mc-hint">Terminal opens and lists every command, with the old and new value of each field. It asks <code>[y/N]</code> once. Passwords, consent screens and Chrome sign-in come up in that window as each step is reached. When it finishes, this page is written again with a new key and reopens.</p></section>
      <section class="mc-card"><h2>Apply</h2><p class="mc-hint">The link holds the plan and its signature (HMAC-SHA256 with this page's key${SELF_TEST ? ", self-test passed" : ", <b>self-test FAILED</b>"}). It never holds a secret.</p>
        <div class="sp-linkbox" aria-label="Signed link">${esc(link)}</div>
        <div class="mc-tools" style="margin-top:14px">
          <button type="button" class="mc-pill is-primary" data-act="apply" ${handlerOn() ? "" : "disabled"}>${ic("play")}Apply in Terminal</button>
          <button type="button" class="mc-pill" data-act="copy-link">${ic("copy")}Copy command</button>
        </div>
        ${handlerOn() ? "" : `<p class="mc-hint" style="margin-top:10px">The link handler isn't installed. Copy the command and paste it into Terminal, or install the handler on This Mac.</p>`}
      </section>` : ""}`;
  }

  // ---------- sidebar ----------
  let sb, active = "mac";
  const handlerOn = () => BOOT.state.machine.handler === "installed";
  const narrow = matchMedia("(max-width: 760px)");
  narrow.addEventListener("change", (e) => sb?.toggle(e.matches));
  function mountSidebar() {
    const wasCollapsed = sb ? sb.state.collapsed : narrow.matches;
    sb?.destroy();
    const open = (ws) => STEPS.filter(([id]) => ws.steps[id][0] !== "done").length;
    sb = createGlassSidebar(document.getElementById("sidebar"), {
      brand: { name: "mseo", subtitle: "Setup", icon: "radar" },
      primaryAction: { label: "Review and apply", icon: "play" },
      active,
      collapsed: wasCollapsed || narrow.matches,
      sections: [
        { id: "mac", label: "This Mac", icon: "home", actions: [{ id: "show", label: "Copy mseo setup show", icon: "list" }] },
        ...wsList().map((ws) => ({ id: `ws:${ws.slug}`, label: label(ws), icon: ws.isNew ? "plus" : "target", badge: open(ws) || null,
          actions: [{ id: "doctor", label: "Copy doctor for this workspace", icon: "shield" }, { id: "review", label: "Review changes", icon: "check" }] })),
        { id: "add", label: "Add a workspace", icon: "folderPlus", actions: [] },
        { id: "review", label: "Review and apply", icon: "check", badge: changeCount() || null, actions: [{ id: "copy", label: "Copy apply command", icon: "copy" }] },
      ],
      plan: { title: "Setup", used: progressPct(), meta: `${progressPct()}% of steps done`, ringLabel: `${progressPct()}% of setup steps done across customers`, cta: "Apply" },
      user: { name: "Operator", email: "this Mac", initials: "OP" },
      onSelect: (id) => { active = id; render(); },
      onUpgrade: () => go("review"),
      onAction: (section, action) => {
        if (action === "primary" || action === "review") return go("review");
        if (action === "show") return offer("mseo setup show");
        if (action === "doctor") return offer(doctorCmd(section.slice(3)));
        if (action === "copy") return copyLink();
      },
    });
  }
  function progressPct() {
    const all = wsList().flatMap((ws) => STEPS.map(([id]) => ws.steps[id][0]));
    return all.length ? Math.round((100 * all.filter((s) => s === "done").length) / all.length) : 0;
  }
  function go(id) { active = id; sb.select(id); }
  function refreshBadges() {
    const set = (id, n) => {
      const el = document.querySelector(`.gs-item[data-id="${CSS.escape(id)}"] .gs-badge`);
      if (el) { el.textContent = n; el.hidden = !n; } else if (n) mountSidebar();
    };
    set("review", changeCount());
  }

  // ---------- render + events ----------
  function render() {
    const keepId = document.activeElement?.id;
    main.innerHTML = active === "mac" ? renderMac() : active === "add" ? renderAdd() : active === "review" ? renderReview()
      : wsBySlug(active.slice(3)) ? renderWorkspace(wsBySlug(active.slice(3))) : renderMac();
    renderDock();
    if (keepId) document.getElementById(keepId)?.focus();
  }
  function renderDock() {
    let dock = document.getElementById("dock");
    if (!dock) { dock = document.createElement("div"); dock.id = "dock"; dock.className = "sp-dock"; document.body.appendChild(dock); }
    const n = changeCount();
    dock.hidden = !n || active === "review";
    dock.innerHTML = `<span><b>${n}</b> change${n === 1 ? "" : "s"} not applied</span><button type="button" class="mc-pill is-solid" data-go="review">${ic("check")}Review and apply</button>`;
  }
  let softTimer;
  function soft() { // after typing: refresh markers without stealing focus mid-word
    refreshBadges(); renderDock();
    clearTimeout(softTimer);
    softTimer = setTimeout(() => { if (active !== "review") render(); }, 700);
  }

  main.addEventListener("input", (e) => {
    const t = e.target, ws = t.dataset.ws && wsBySlug(t.dataset.ws);
    if (t.dataset.path && t.type !== "checkbox") { setVal(ws, t.dataset.path, t.value.trim()); return soft(); }
    if (t.dataset.recip) { setVal(ws, "$.delivery.recipients", t.value.split("\n").map((s) => s.trim()).filter(Boolean)); return soft(); }
    if (t.dataset.loc != null) {
      const locs = clone(val(ws, "$.locations") || []); locs[+t.dataset.loc][t.dataset.k] = t.value; setVal(ws, "$.locations", locs); return soft();
    }
    if (t.dataset.dd && t.type !== "checkbox") { d(ws)[t.dataset.dd] = t.value.trim(); return soft(); }
  });
  main.addEventListener("change", (e) => {
    const t = e.target, ws = t.dataset.ws && wsBySlug(t.dataset.ws);
    if (t.dataset.path && t.type === "checkbox") setVal(ws, t.dataset.path, t.checked);
    else if (t.dataset.path && t.tagName === "SELECT") setVal(ws, t.dataset.path, t.value);
    else if (t.dataset.cred) d(ws).creds[t.dataset.cred] = t.checked;
    else if (t.dataset.connect) d(ws).connect[t.dataset.connect] = t.checked;
    else if (t.dataset.dd && t.type === "checkbox") d(ws)[t.dataset.dd] = t.checked;
    else if (t.dataset.sched) {
      const pt = (d(ws).parts ??= {});  // half-picked values (a day with no time yet) survive a redraw
      pt[t.dataset.sched] = t.value;
      const q2 = (s) => pt[s] ?? main.querySelector(`[data-ws="${CSS.escape(ws.slug)}"][data-sched="${s}"]`).value;
      if (t.dataset.sched.startsWith("weekly")) { const day = q2("weekly-day"), time = q2("weekly-time"); setSched(ws, "weekly", day && time ? `${day}@${time}` : ""); }
      if (t.dataset.sched.startsWith("mdays")) { const a = q2("mdays-a"), b = q2("mdays-b"); setSched(ws, "monthly_days", a && b ? `${a}-${b}` : ""); }
      if (t.dataset.sched === "mtime") setSched(ws, "monthly_time", t.value);
    } else if (t.dataset.mac === "wake") draft.wake = t.value;
    else if (t.dataset.alert) draft.alerts[t.dataset.alert] = t.checked;
    else return;
    clearTimeout(softTimer);
    refreshBadges(); render();
  });
  document.addEventListener("click", (e) => {
    const t = e.target.closest("button, a");
    if (!t) return;
    if (t.dataset.go) return go(t.dataset.go);
    if (t.dataset.copy) return offer(t.dataset.copy);
    const ws = t.dataset.ws && wsBySlug(t.dataset.ws);
    switch (t.dataset.act) {
      case "loc-add": { const l = clone(val(ws, "$.locations") || []); l.push({ label: "", address: "", city: "" }); setVal(ws, "$.locations", l); refreshBadges(); return render(); }
      case "loc-del": { const l = clone(val(ws, "$.locations") || []); l.splice(+t.dataset.i, 1); setVal(ws, "$.locations", l); refreshBadges(); return render(); }
      case "discard": draft = { ws: {}, added: [], wake: "", alerts: { password: false, heartbeat: false } }; mountSidebar(); go("mac"); return say("Changes discarded. Nothing ran.");
      case "copy-link": return copyLink();
      case "apply": return apply();
    }
  });
  main.addEventListener("submit", (e) => {
    if (e.target.id !== "add-form") return;
    e.preventDefault();
    const slug = document.getElementById("add-slug").value.trim(), name = document.getElementById("add-name").value.trim();
    const err = document.getElementById("add-err");
    if (!/^[a-z][a-z0-9-]{1,30}$/.test(slug)) { err.textContent = "Lowercase letters, digits and dashes, starting with a letter"; err.className = "is-bad"; return; }
    if (wsBySlug(slug)) { err.textContent = `${slug} already exists`; err.className = "is-bad"; return; }
    const todo = (r) => ["todo", r];
    draft.added.push({ slug, isNew: true, sealed: false, values: {}, credentials: {}, schedule: {},
      steps: { workspace: todo("Created when you apply"), details: todo("Every field is a placeholder"), sources: todo("No source enabled"), credentials: todo("No Keychain items stored yet"),
        google_api: todo("No Google source can use an API yet"), identity: todo("identity.groups is empty"), schedule: todo("No weekly job scheduled"), delivery: todo("No report recipients yet"),
        alerts: base.machine.alerts.heartbeat && base.machine.alerts.password ? ["done", "Set for this Mac"] : ["failing", "heartbeat_url is not set"], seal: todo("Never sealed") } });
    const ws = wsBySlug(slug);
    setVal(ws, "$.business.name", name);
    setVal(ws, "$.timezone", base.mac_zone);
    active = `ws:${slug}`; mountSidebar(); render();
  });
  function apply() {
    if (allErrors().length || !changeCount()) return say(changeCount() ? "Fix the fields marked on Review first." : "No changes to apply yet.");
    lastLink = signLink(buildPlan(), base.plan_key);
    say("Opening Terminal. If nothing opens, use Copy command.");
    location.href = lastLink;
  }
  function copyLink() {
    if (allErrors().length || !changeCount()) return say(changeCount() ? "Fix the fields marked on Review first." : "No changes to apply yet.");
    const link = signLink(buildPlan(), base.plan_key);
    lastLink = link;
    offer(`mseo setup apply --link '${link}'`, "Copied. Paste it into Terminal");
  }

  // ---------- theme ----------
  function setTheme(t) {
    document.documentElement.dataset.theme = t;
    try { localStorage.setItem("mseo-setup-theme", t); } catch { /* storage blocked: theme still switches */ }
  }
  let savedTheme = null;
  try { savedTheme = localStorage.getItem("mseo-setup-theme"); } catch { /* ignore */ }
  setTheme(savedTheme ?? (matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark"));
  document.addEventListener("keydown", (e) => { if (e.key === "t" && e.altKey) setTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark"); });

  reset();
  mountSidebar();
  render();
  if (!SELF_TEST) say("HMAC self-test failed: signing is broken.");
})();
