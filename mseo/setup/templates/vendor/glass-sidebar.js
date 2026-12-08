// Glass Sidebar controller. Framework-free; React wraps this (GlassSidebar.jsx).
// Usage: const sb = createGlassSidebar(el, config); sb.select("home"); sb.toggle(); sb.destroy();

const ICONS = {
  leaf: '<path d="M11 20A7 7 0 0 1 9.8 6.1C15.5 5 17 4.5 19 2c1 2 2 4.2 2 8 0 5.5-4.8 10-10 10Z"/><path d="M2 21c0-3 1.9-5.4 5.1-6"/>',
  search: '<circle cx="11" cy="11" r="7.5"/><path d="m20.5 20.5-4.2-4.2"/>',
  home: '<path d="M3 10.5 12 3l9 7.5V20a1.5 1.5 0 0 1-1.5 1.5h-15A1.5 1.5 0 0 1 3 20z"/><path d="M9.5 21.5v-6h5v6"/>',
  measure: '<path d="M21.3 15.3a2.4 2.4 0 0 1 0 3.4l-2.6 2.6a2.4 2.4 0 0 1-3.4 0L2.7 8.7a2.4 2.4 0 0 1 0-3.4l2.6-2.6a2.4 2.4 0 0 1 3.4 0Z"/><path d="m14.5 12.5 2-2M11.5 9.5l2-2M8.5 6.5l2-2M17.5 15.5l2-2"/>',
  analyze: '<path d="M3 3v18h18"/><path d="m19 9-5 5-4-4-3 3"/>',
  reduce: '<path d="M4 4v16h16"/><path d="M8.5 16V9M13 16V6M17.5 16v-4"/>',
  report: '<rect x="4" y="3" width="16" height="18" rx="2.5"/><path d="M8 8h8M8 12h8M8 16h5"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  refresh: '<path d="M20.5 12a8.5 8.5 0 1 1-2.8-6.3L20.5 8"/><path d="M20.5 3v5h-5"/>',
  share: '<circle cx="18" cy="5" r="2.6"/><circle cx="6" cy="12" r="2.6"/><circle cx="18" cy="19" r="2.6"/><path d="m8.4 13.4 7.2 4.2M15.6 6.4 8.4 10.6"/>',
  upload: '<path d="M12 15V4M7 9l5-5 5 5"/><path d="M5 20h14"/>',
  download: '<path d="M12 4v11M7 10l5 5 5-5"/><path d="M5 20h14"/>',
  filter: '<path d="M4 6h16M7 12h10M10 18h4"/>',
  target: '<circle cx="12" cy="12" r="8.5"/><circle cx="12" cy="12" r="3.5"/>',
  calendar: '<rect x="3.5" y="5" width="17" height="15.5" rx="2.5"/><path d="M3.5 10h17M8 3v4M16 3v4"/>',
  folderPlus: '<path d="M4 20h16a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.7-.9L9.6 3.9A2 2 0 0 0 7.9 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z"/><path d="M12 10v6M9 13h6"/>',
  chevronLeft: '<path d="m15 18-6-6 6-6"/>',
  chevronDown: '<path d="m6 9 6 6 6-6"/>',
  more: '<circle cx="5" cy="12" r="1.2"/><circle cx="12" cy="12" r="1.2"/><circle cx="19" cy="12" r="1.2"/>',
  crown: '<path d="M3 8l4.5 4L12 5l4.5 7L21 8l-2 11H5z"/>',
  play: '<path d="M7 4.5v15l12-7.5z"/>',
  check: '<path d="m5 12.5 4.5 4.5L19 7.5"/>',
  shield: '<path d="M12 3 4.5 6v5.5c0 4.6 3.2 8.4 7.5 9.5 4.3-1.1 7.5-4.9 7.5-9.5V6z"/><path d="m9 12 2 2 4-4"/>',
  copy: '<rect x="8" y="8" width="12" height="12" rx="2.5"/><path d="M16 8V5.5A1.5 1.5 0 0 0 14.5 4h-9A1.5 1.5 0 0 0 4 5.5v9A1.5 1.5 0 0 0 5.5 16H8"/>',
  list: '<path d="M9 6h11M9 12h11M9 18h11"/><circle cx="4.5" cy="6" r="1"/><circle cx="4.5" cy="12" r="1"/><circle cx="4.5" cy="18" r="1"/>',
  pen: '<path d="M4 20h4L19.5 8.5a2.8 2.8 0 0 0-4-4L4 16z"/><path d="m13.5 6.5 4 4"/>',
  clock: '<circle cx="12" cy="12" r="8.5"/><path d="M12 7.5V12l3 2"/>',
  radar: '<circle cx="12" cy="12" r="8.5"/><circle cx="12" cy="12" r="4.5"/><path d="M12 12 18 6"/>',
};

export function icon(name) {
  const body = ICONS[name];
  if (!body) throw new Error(`glass-sidebar: unknown icon "${name}"`);
  return `<svg viewBox="0 0 24 24" aria-hidden="true">${body}</svg>`;
}

const esc = (s) => String(s).replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);

function flatSections(sections) {
  return sections.flatMap((s) => [s, ...(s.children ?? []).map((c) => ({ ...c, parent: s.id }))]);
}

function validate(config) {
  if (!Array.isArray(config.sections) || config.sections.length === 0) {
    throw new Error("glass-sidebar: config.sections must be a non-empty array");
  }
  const ids = flatSections(config.sections).map((s) => s.id);
  if (new Set(ids).size !== ids.length) throw new Error("glass-sidebar: section ids must be unique");
  if (config.active && !ids.includes(config.active)) {
    throw new Error(`glass-sidebar: active "${config.active}" is not a section id`);
  }
}

function itemHTML(s, depth = 0) {
  const hasKids = Boolean(s.children?.length);
  const glass = depth === 0 ? " gs-glass" : "";
  const tail = hasKids
    ? `<svg class="gs-chevron gs-hide-collapsed" viewBox="0 0 24 24" aria-hidden="true">${ICONS.chevronDown}</svg>`
    : s.badge != null
      ? `<span class="gs-badge" aria-label="${esc(s.badge)} new">${esc(s.badge)}</span>`
      : "";
  const kids = hasKids
    ? `<ul class="gs-sub" id="gs-sub-${esc(s.id)}" hidden>${s.children.map((c) => `<li>${itemHTML(c, 1)}</li>`).join("")}</ul>`
    : "";
  return `<button class="gs-item${glass}" data-id="${esc(s.id)}" data-tip="${esc(s.label)}"${
    hasKids ? ` aria-expanded="false" aria-controls="gs-sub-${esc(s.id)}"` : ""
  }>${depth === 0 ? icon(s.icon) : ""}<span class="gs-label">${esc(s.label)}</span>${tail}</button>${kids}`;
}

function render(config) {
  const { brand, sections, projects = [], plan, user } = config;
  const used = Math.max(0, Math.min(100, plan?.used ?? 0));
  return `
  <span class="gs-pip" aria-hidden="true"></span>
  <span class="gs-tab" data-ready="false" aria-hidden="true"></span>
  <div class="gs-main">
    <div class="gs-head">
      <button class="gs-orb gs-logo gs-glass" data-act="toggle" data-tip="Expand ⌘B" aria-label="Toggle sidebar">${icon(brand.icon ?? "leaf")}</button>
      <div class="gs-brand gs-label"><strong>${esc(brand.name)}</strong><span>${esc(brand.subtitle ?? "")}</span></div>
      <button class="gs-collapse gs-glass gs-hide-collapsed" data-act="toggle" aria-label="Collapse sidebar">${icon("chevronLeft")}</button>
    </div>
    <label class="gs-search gs-glass" data-tip="Search ⌘K">
      ${icon("search")}
      <input class="gs-label" type="search" placeholder="Search…" aria-label="Search" />
      <kbd class="gs-kbd gs-hide-collapsed">⌘K</kbd>
    </label>
    <nav class="gs-nav" aria-label="Primary"><ul>${sections.map((s) => `<li>${itemHTML(s)}</li>`).join("")}</ul></nav>
    <hr class="gs-divider" />
    ${
      projects.length
        ? `<section class="gs-projects" aria-label="Projects">
      <div class="gs-section-head"><span>Projects</span><button class="gs-mini" data-act="add-project" aria-label="Add project">${icon("plus")}</button></div>
      <ul>${projects
        .map(
          (p, i) =>
            `<li><button class="gs-item gs-project${i === 0 ? " is-pinned" : ""}" data-project="${esc(p.id ?? p.label)}" data-tip="${esc(p.label)}" style="--dot:${esc(p.color)}"><span class="gs-dot"></span><span class="gs-label">${esc(p.label)}</span>${
              p.count != null ? `<span class="gs-count gs-hide-collapsed">${esc(p.count)}</span>` : ""
            }</button></li>`,
        )
        .join("")}</ul>
    </section>`
        : ""
    }
    <div class="gs-spacer"></div>
    ${
      plan
        ? `<div class="gs-plan" data-tip="${esc(plan.title)} · ${esc(plan.meta ?? `${used}% used`)}">
      <div class="gs-ring" style="--used:${used}" role="img" aria-label="${esc(plan.ringLabel ?? `${used}% of plan used`)}">
        <svg class="gs-ring-track" viewBox="0 0 38 38"><circle class="gs-ring-bg" cx="19" cy="19" r="15.9" pathLength="100"/><circle class="gs-ring-fg" cx="19" cy="19" r="15.9" pathLength="100"/></svg>
        ${icon("crown")}
      </div>
      <div class="gs-plan-text gs-label"><strong>${esc(plan.title)}</strong><span>${esc(plan.meta ?? `${used}% used`)}</span></div>
      <button class="gs-upgrade gs-hide-collapsed" data-act="upgrade">${esc(plan.cta ?? "Upgrade")}</button>
    </div>`
        : ""
    }
    ${
      user
        ? `<div class="gs-user">
      <span class="gs-avatar" data-tip="${esc(user.name)}" aria-label="${esc(user.name)}, online">${esc(user.initials)}</span>
      <div class="gs-user-text gs-label"><strong>${esc(user.name)}</strong><span>${esc(user.email ?? "")}</span></div>
      <button class="gs-more gs-hide-collapsed" data-act="user-menu" aria-label="Account menu">${icon("more")}</button>
    </div>`
        : ""
    }
  </div>
  <aside class="gs-rail" aria-label="Section tools">
    <button class="gs-rail-primary" data-act="primary" aria-label="${esc(config.primaryAction?.label ?? "New")}">${icon(config.primaryAction?.icon ?? "folderPlus")}</button>
    <span class="gs-rail-sep" aria-hidden="true"></span>
    <div class="gs-rail-actions"></div>
    <span class="gs-rail-label" aria-hidden="true"></span>
  </aside>`;
}

export function createGlassSidebar(root, config) {
  validate(config);
  const flat = flatSections(config.sections);
  const byId = new Map(flat.map((s) => [s.id, s]));
  const state = { active: config.active ?? flat[0].id, collapsed: Boolean(config.collapsed) };

  root.classList.add("gs");
  root.setAttribute("data-collapsed", String(state.collapsed));
  root.innerHTML = render(config);

  const $ = (sel) => root.querySelector(sel);
  const tab = $(".gs-tab");
  const pip = $(".gs-pip");
  const railActions = $(".gs-rail-actions");
  const railLabel = $(".gs-rail-label");
  const rail = $(".gs-rail");
  const searchInput = $(".gs-search input");
  const main = $(".gs-main");

  function placeTab() {
    const item = root.querySelector(`.gs-item[data-id="${CSS.escape(state.active)}"]`);
    if (!item || item.offsetParent === null) return;
    const r = root.getBoundingClientRect();
    const i = item.getBoundingClientRect();
    const x = i.left - r.left - root.clientLeft;
    const y = i.top - r.top - root.clientTop;
    const railLeft = rail.getBoundingClientRect().left - r.left - root.clientLeft;
    const width = state.collapsed ? i.width : Math.max(i.width, railLeft - x);
    root.style.setProperty("--gs-tab-x", `${x}px`);
    root.style.setProperty("--gs-tab-y", `${y}px`);
    root.style.setProperty("--gs-tab-w", `${width}px`);
    root.style.setProperty("--gs-tab-h", `${i.height}px`);
    pip.style.setProperty("--gs-pip-y", `${y + i.height / 2 - 2}px`);
    // Clip the tab to the visible part of the scrolling column (fillets reach r beyond the item).
    const m = main.getBoundingClientRect();
    const mTop = m.top - r.top - root.clientTop;
    const mBottom = mTop + m.height;
    const fillet = -parseFloat(getComputedStyle(tab).getPropertyValue("--r") || "0");
    root.style.setProperty("--gs-tab-ct", `${Math.max(fillet, mTop - y)}px`);
    root.style.setProperty("--gs-tab-cb", `${Math.max(fillet, y + i.height - mBottom)}px`);
  }

  // Follow layout frame by frame while the panel resizes, so the tab never lags.
  let followUntil = 0;
  function follow(ms) {
    followUntil = performance.now() + ms;
    tab.dataset.ready = "false";
    const step = () => {
      placeTab();
      if (performance.now() < followUntil) requestAnimationFrame(step);
      else requestAnimationFrame(() => (tab.dataset.ready = "true"));
    };
    requestAnimationFrame(step);
  }
  const expandMs = () => parseFloat(getComputedStyle(root).getPropertyValue("--gs-t-expand")) || 0;

  function renderRail() {
    const s = byId.get(state.active);
    const top = s.parent ? byId.get(s.parent) : s;
    const actions = s.actions ?? top.actions ?? [];
    railActions.innerHTML = actions
      .map(
        (a, i) =>
          `<button class="gs-rail-action" style="--i:${i}" data-rail="${esc(a.id ?? a.icon)}" aria-label="${esc(a.label)}" title="${esc(a.label)}">${icon(a.icon)}</button>`,
      )
      .join("");
    railLabel.textContent = s.label;
    railLabel.style.animation = "none";
    void railLabel.offsetWidth; // restart the entrance animation
    railLabel.style.animation = "";
  }

  function select(id, { silent = false } = {}) {
    if (!byId.has(id)) throw new Error(`glass-sidebar: unknown section "${id}"`);
    state.active = id;
    root.querySelectorAll(".gs-item[data-id]").forEach((el) => {
      if (el.dataset.id === id) el.setAttribute("aria-current", "page");
      else el.removeAttribute("aria-current");
    });
    const parent = byId.get(id).parent;
    if (parent) setGroup(parent, true);
    renderRail();
    placeTab();
    if (!silent) config.onSelect?.(id);
  }

  function setGroup(id, open) {
    const btn = root.querySelector(`.gs-item[data-id="${CSS.escape(id)}"]`);
    const sub = root.querySelector(`#gs-sub-${CSS.escape(id)}`);
    if (!btn || !sub) return;
    btn.setAttribute("aria-expanded", String(open));
    sub.hidden = !open;
    placeTab();
  }

  function toggle(force) {
    state.collapsed = typeof force === "boolean" ? force : !state.collapsed;
    root.setAttribute("data-collapsed", String(state.collapsed));
    $(".gs-logo").dataset.tip = state.collapsed ? "Expand ⌘B" : "Collapse ⌘B";
    follow(expandMs() + 60);
    config.onToggle?.(state.collapsed);
  }

  function ripple(el, ev) {
    const r = el.getBoundingClientRect();
    const dot = document.createElement("span");
    dot.className = "gs-ripple";
    dot.style.left = `${(ev.clientX || r.left + r.width / 2) - r.left}px`;
    dot.style.top = `${(ev.clientY || r.top + r.height / 2) - r.top}px`;
    el.appendChild(dot);
    dot.addEventListener("animationend", () => dot.remove(), { once: true });
  }

  function onClick(ev) {
    const t = ev.target.closest("button, label");
    if (!t || !root.contains(t)) return;
    if (t.classList.contains("gs-search")) {
      const was = state.collapsed;
      if (was) toggle(false);
      setTimeout(() => searchInput.focus(), was ? expandMs() : 0);
      return;
    }
    if (t.dataset.id) {
      ripple(t, ev);
      const s = byId.get(t.dataset.id);
      if (s.children?.length && !state.collapsed) {
        setGroup(s.id, t.getAttribute("aria-expanded") !== "true");
      }
      select(s.id);
      return;
    }
    if (t.dataset.project) return config.onProject?.(t.dataset.project);
    if (t.dataset.rail) return config.onAction?.(state.active, t.dataset.rail);
    switch (t.dataset.act) {
      case "toggle": return toggle();
      case "upgrade": return config.onUpgrade?.();
      case "primary": return config.onAction?.(state.active, "primary");
      case "add-project": return config.onAddProject?.();
      case "user-menu": return config.onUserMenu?.();
    }
  }

  function onKey(ev) {
    if (!(ev.metaKey || ev.ctrlKey)) return;
    const k = ev.key.toLowerCase();
    if (k === "b") { ev.preventDefault(); toggle(); }
    if (k === "k") {
      ev.preventDefault();
      const was = state.collapsed;
      if (was) toggle(false);
      setTimeout(() => searchInput.focus(), was ? expandMs() : 0);
    }
  }

  root.addEventListener("click", onClick);
  main.addEventListener("scroll", placeTab, { passive: true });
  if (config.shortcuts !== false) window.addEventListener("keydown", onKey);
  const ro = new ResizeObserver(() => placeTab());
  ro.observe(root);
  ro.observe($(".gs-nav"));
  document.fonts?.ready.then(placeTab);

  select(state.active, { silent: true });
  requestAnimationFrame(() => {
    placeTab();
    requestAnimationFrame(() => (tab.dataset.ready = "true"));
  });

  return {
    select,
    toggle,
    get state() { return { ...state }; },
    destroy() {
      root.removeEventListener("click", onClick);
      main.removeEventListener("scroll", placeTab);
      window.removeEventListener("keydown", onKey);
      ro.disconnect();
      root.innerHTML = "";
      root.classList.remove("gs");
    },
  };
}
