"use strict";

/* ==========================================================================
   B-Roll Platform frontend. Vanilla JS, no build step, no frameworks.
   ========================================================================== */

const COMPANION_URL = "http://127.0.0.1:8899";

// Fixed vocabulary from schema.sql's quality_flags CHECK constraint / SPEC.md.
const QUALITY_FLAGS = [
  "shaky",
  "soft_focus",
  "overexposed",
  "underexposed",
  "noisy",
  "rolling_shutter",
];

// The sprite-sheet constants and geometry helpers (SPRITE_*, spriteGeometry,
// positionSprite, wireSpriteScrub) live in sprite.js since 2026-08-18: the
// client-folder viewer page (share.js) hover-scrubs the same sheets and must
// read them with the same arithmetic. index.html loads sprite.js first.
const SHUTTLE_RATES = [1, 2, 4, 8];

/* ---------------------------------------------------------------------- */
/* State                                                                   */
/* ---------------------------------------------------------------------- */

const SEARCH_MODES = ["hybrid", "keyword", "semantic"];
const SEARCH_SOURCES = ["all", "visual", "transcript"];

// The own-footage collection's slug. SITE DATA since 2026-08-17 (the server's
// BROLL_DEFAULT_COLLECTION -- docs/COMMERCIAL_READINESS.md item 4): it was the
// literal "creators_club", one customer's name, in this file and in every
// search URL. It is LEARNED from /api/tree, which names each root, so no
// spelling of it is compiled in here -- "downloads" is the only slug the
// product itself owns, and the other root is whatever this site calls it.
const COLLECTION_DOWNLOADS = "downloads";
let ownedCollection = "";

function isOwnedCollection(slug) {
  return !!slug && slug !== COLLECTION_DOWNLOADS && slug === ownedCollection;
}

function learnCollections(tree) {
  const owned = (tree || []).find((r) => r.collection !== COLLECTION_DOWNLOADS);
  if (owned) ownedCollection = owned.collection;
}

const state = {
  q: "",
  category: "",
  collection: "", // "" | "downloads" | <the own-footage slug> -- the tree root
  // `<share>::<rel/prefix>` from a clicked path crumb in the detail panel.
  // Independent of `category`/`collection`, which are the folder TREE's own
  // pair: the tree browses own-footage shoots by slug and downloads by
  // subject, so neither can express "this folder of this downloads share".
  path: "",
  // A bin's id (number) or null: the third sidebar root, the editors' own
  // folders (app/bins.py). Exclusive with collection/category/path: picking
  // a bin replaces the folder choice, and picking a folder leaves the bin.
  // Typing in the search box keeps it, so a search runs inside the bin.
  bin: null,
  bins: { bins: [], total: 0 },
  // Selected cards, by video id, and the card a Shift-click ranges from.
  // Only cards in the current grid can be selected; a new search prunes it.
  selected: new Set(),
  selAnchor: null,
  tree: [],
  hiddenFlags: new Set(),
  mode: "hybrid", // "hybrid" | "keyword" | "semantic"
  sources: "all", // "all" | "visual" | "transcript"
  fuzzy: true,
  limit: 24,
  offset: 0,
  total: 0,
  lastResults: [],
  // What /api/search says each mode can do here, and why not (BROLL-10):
  // {keyword|semantic|hybrid: {available, reason}}. Null until the first
  // response, so a page that has not searched yet disables nothing.
  modeAvailable: null,
  // How many clips the filters left to search, from the response of a search
  // that found none (BROLL-9). Null when it was not asked for.
  scopeTotal: null,
  searching: false,
  detail: null, // {video, segments, transcript, themes, quality_flags}
  detailHits: [], // search hits carried into the detail view (yellow seekbar bands)
  detailSeekTo: null, // seconds the detail view was opened at (kept in the URL)
  gridScrollY: 0, // scroll position to restore when leaving the detail view
  inPoint: null, // seconds
  outPoint: null, // seconds
  shuttleDir: 0, // -1, 0, +1
  shuttleRateIdx: 0,
  shuttleTimer: null,
};

/* ---------------------------------------------------------------------- */
/* Small utilities                                                        */
/* ---------------------------------------------------------------------- */

function $(sel) {
  return document.querySelector(sel);
}

function el(tag, opts) {
  const node = document.createElement(tag);
  if (opts) {
    if (opts.className) node.className = opts.className;
    if (opts.text !== undefined) node.textContent = opts.text;
    if (opts.html !== undefined) node.innerHTML = opts.html;
    if (opts.attrs) {
      for (const [k, v] of Object.entries(opts.attrs)) node.setAttribute(k, v);
    }
  }
  return node;
}

function escapeHtml(str) {
  return String(str)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

/** Snippets from the API use sentinel control chars (\x01/\x02) around
 * matched terms instead of raw HTML, so we escape everything first and only
 * then turn the sentinels into real <mark> elements -- this makes it
 * impossible for indexed text to inject markup. */
function renderHighlighted(snippetText) {
  if (!snippetText) return "";
  const escaped = escapeHtml(snippetText);
  return escaped
    .replaceAll("\x01", "<mark>")
    .replaceAll("\x02", "</mark>");
}

function basename(relPath) {
  const parts = relPath.split("/");
  return parts[parts.length - 1];
}

function formatDuration(seconds) {
  if (seconds == null) return "--:--";
  const s = Math.round(seconds);
  const m = Math.floor(s / 60);
  const r = s % 60;
  return `${m}:${String(r).padStart(2, "0")}`;
}

/** Editorial timecode HH:MM:SS:FF from seconds + fps. */
function timecode(seconds, fps) {
  if (seconds == null || !isFinite(seconds) || !fps) return "--:--:--:--";
  const totalFrames = Math.max(0, Math.round(seconds * fps));
  const ff = totalFrames % Math.round(fps);
  const totalSeconds = Math.floor(totalFrames / Math.round(fps));
  const ss = totalSeconds % 60;
  const mm = Math.floor(totalSeconds / 60) % 60;
  const hh = Math.floor(totalSeconds / 3600);
  const pad = (n) => String(n).padStart(2, "0");
  return `${pad(hh)}:${pad(mm)}:${pad(ss)}:${pad(ff)}`;
}

// ui-broll-web-17 (2026-09-25): every toast lived exactly 5 s, so the
// ~330-character "Couldn't reach the CC Sync tray ... open
// http://127.0.0.1:8899/status" error, the only instruction that tells "tray
// down" from "browser blocked", was gone before it could be read or copied.
// An ERROR now stays until dismissed; anything else stays long enough to read
// (about 60 ms a character, 5 to 15 s). Repeats replace their earlier copy and
// at most TOAST_MAX_STICKY errors are kept, so a burst of failures (a folder of
// uploads) cannot fill the screen.
const TOAST_MAX_STICKY = 4;

function toastLifetimeMs(message) {
  return Math.min(15000, Math.max(5000, String(message).length * 60));
}

function toast(message, kind) {
  const container = $("#toast-container");
  const key = `${kind || ""}\n${message}`;
  for (const old of Array.from(container.children)) {
    if (old._toastKey === key) old.remove();
  }
  const node = el("div", { className: `toast${kind ? " " + kind : ""}` });
  node._toastKey = key;
  node.appendChild(el("span", { className: "toast-text", text: message }));
  const close = el("button", {
    className: "toast-close", text: "×",
    attrs: { type: "button", title: "dismiss", "aria-label": "dismiss" },
  });
  close.addEventListener("click", () => node.remove());
  node.appendChild(close);
  container.appendChild(node);
  if (kind === "error") {
    const sticky = Array.from(container.children).filter((n) => n.classList.contains("error"));
    for (const extra of sticky.slice(0, Math.max(0, sticky.length - TOAST_MAX_STICKY))) extra.remove();
    return;
  }
  setTimeout(() => node.remove(), toastLifetimeMs(message));
}

async function fetchJson(url, opts) {
  const res = await fetch(url, opts);
  let body = null;
  try {
    body = await res.json();
  } catch (e) {
    body = null;
  }
  if (!res.ok) {
    // Served from the cc_sync dashboard, the session can expire underneath a
    // long-open tab. The gate answers /broll/api with 401 JSON rather than a
    // 303 to an HTML login page precisely so this is detectable - otherwise the
    // SPA would try to parse the login page as JSON and report nonsense.
    // Standalone (no dashboard) nothing ever returns 401, so this never fires.
    if (res.status === 401 && window.location.pathname.startsWith("/broll")) {
      const back = encodeURIComponent(window.location.pathname);
      toast("Session expired, signing in again…", "error");
      window.location.assign(`/login?next=${back}`);
    }
    // broll-2 (2026-09-11b): a route that raises HTTPException(409, {...})
    // with a DICT detail (routes_batches' held-batch refusal is one) put an
    // object into `new Error(...)`, and `Error.message` of an object is the
    // string "[object Object]" - which is what the editor read in a red
    // toast instead of the sentence telling them which computer to stop.
    // Unwrapped once HERE so every caller gets a sentence; `err.body` still
    // carries the whole object for the callers that read `reason`.
    let detail = body && (body.detail || body.message);
    if (detail && typeof detail === "object") {
      detail = detail.detail || detail.message || "";
    }
    const err = new Error(detail || `HTTP ${res.status}`);
    err.status = res.status;
    err.body = body;
    throw err;
  }
  return body;
}

function debounce(fn, ms) {
  let t = null;
  return (...args) => {
    clearTimeout(t);
    t = setTimeout(() => fn(...args), ms);
  };
}

/* ---------------------------------------------------------------------- */
/* Init                                                                    */
/* ---------------------------------------------------------------------- */

document.addEventListener("DOMContentLoaded", init);

function init() {
  trackHeaderHeight();
  loadDashboardTopbar();
  buildFlagToggles();
  wireHeader();
  wireModeAndFuzzyToggles();
  wireSourceToggle();
  wireDetailView();
  wireSettingsPanel();
  loadCategories();
  loadFolderTree();
  loadBins();
  wireGridKeys();
  wireFolderClear();
  wireHistory();
  // applyHistoryState runs the initial search itself (and re-opens a detail
  // view if the URL carries one), so the page is deep-linkable and reloads
  // land where they were.
  applyHistoryState();
}

/* ui-broll-web-4 (2026-09-25): the folder rail is sticky at
 * `top: var(--header-h)`, and --header-h was a constant 88px nothing ever
 * updated. The header is the injected dashboard topbar (chips, session, a nav
 * that wraps by whole items) plus the controls row, measured at 98 px on a
 * 1920 window, 132 at 1366 and 233 at 500, so the rail's BROWSE / clear head
 * and first folder parked underneath it while the results scrolled. The
 * height changes when the topbar is injected and whenever the rows re-wrap,
 * so it is observed, not read once. */
function trackHeaderHeight() {
  const header = document.getElementById("app-header");
  if (!header) return;
  const apply = () => {
    const h = Math.ceil(header.getBoundingClientRect().height);
    if (h > 0) document.documentElement.style.setProperty("--header-h", `${h}px`);
  };
  apply();
  if (typeof ResizeObserver === "function") {
    new ResizeObserver(apply).observe(header);
  } else {
    window.addEventListener("resize", apply);
  }
}

/* ---------------------------------------------------------------------- */
/* Dashboard topbar                                                        */
/* ---------------------------------------------------------------------- */

/* The static header in index.html is a fallback for the standalone dev loop.
 * Mounted at /broll/ this document-relative fetch resolves to the dashboard's
 * /partials/topbar, and the real header -- session, admin links, the whole nav
 * -- replaces the fallback, making this a page of the dashboard rather than an
 * imitation of one. Standalone the same fetch resolves inside THIS app, 404s,
 * and the fallback stays. Never made root-relative: see
 * tests/test_mounted_prefix.py. */
/* UI port phase 1: after an injection, html.cc-chrome stays only when a HUD
   came back. html.cc is the only look and is never switched (2026-09-25). */
function syncDashboardLook(host) {
  const hud = !!(host && host.querySelector(".hud"));
  document.documentElement.classList.toggle("cc-chrome", hud);
  relayoutDetail();
}

async function loadDashboardTopbar() {
  let host = null;
  try {
    const res = await fetch("../partials/topbar?current=broll");
    // redirected = an expired session answered with the login PAGE; injecting
    // that into the header would be worse than keeping the fallback.
    if (!res.ok || res.redirected) return;
    const html = await res.text();
    if (!html.includes("data-dash-topbar")) return;
    host = document.getElementById("dash-topbar");
    host.innerHTML = html;
  } catch {
    /* dashboard unreachable -- the fallback header stands */
  } finally {
    // Every path: the hold ends, and cc-chrome stays only if a HUD arrived.
    if (host && host.querySelector("[data-dash-topbar]")) syncDashboardLook(host);
    else document.documentElement.classList.remove("cc-chrome");
    document.documentElement.classList.remove("cc-chrome-pending");
  }
}

/* ---------------------------------------------------------------------- */
/* History: the back button walks logical pages, not out to the dashboard  */
/* ---------------------------------------------------------------------- */

/* Navigation state lives in the URL hash (never the path: mounted at /broll/
 * the SPA must not invent server-side routes). Folder clicks, pagination and
 * opening a clip PUSH an entry; typing in the search box REPLACES, so Back
 * never crawls through half-typed queries. popstate re-applies whatever the
 * entry describes. */

let applyingHistory = false;

function currentHash() {
  const p = new URLSearchParams();
  if (state.q) p.set("q", state.q);
  if (state.category) p.set("cat", state.category);
  if (state.collection) p.set("coll", state.collection);
  if (state.path) p.set("path", state.path);
  if (state.bin != null) p.set("bin", String(state.bin));
  if (state.offset) p.set("off", String(state.offset));
  if (state.detail) {
    p.set("v", String(state.detail.video.id));
    if (state.detailSeekTo != null) p.set("t", state.detailSeekTo.toFixed(2));
  }
  return "#" + p.toString();
}

function syncHistory(push) {
  if (applyingHistory) return; // popstate is re-applying, don't re-record it
  const hash = currentHash();
  if (push) history.pushState({ broll: true }, "", hash);
  else history.replaceState(history.state || { broll: true }, "", hash);
}

function wireHistory() {
  window.addEventListener("popstate", () => {
    applyHistoryState();
  });
}

async function applyHistoryState() {
  applyingHistory = true;
  try {
    const p = new URLSearchParams(window.location.hash.replace(/^#/, ""));
    state.q = p.get("q") || "";
    state.category = p.get("cat") || "";
    state.collection = p.get("coll") || "";
    state.path = p.get("path") || "";
    state.bin = parseBinId(p.get("bin"));
    state.offset = parseInt(p.get("off") || "0", 10) || 0;
    $("#q-input").value = state.q;
    syncCategorySelect();
    renderFolderTree();

    const vid = parseInt(p.get("v") || "", 10);
    let leftDetail = false;
    if (vid) {
      // Hits are not serialized, so a restored detail view has no yellow
      // bands -- they belong to the search interaction, not the clip.
      await openDetail(vid, p.has("t") ? parseFloat(p.get("t")) : null, null);
    } else if (state.detail) {
      closeDetail();
      leftDetail = true;
    }
    await runSearch();
    // closeDetail already restored the scroll, but re-running the search empties
    // the grid for an instant and the browser clamps the scroll to the height of
    // an empty page. So put it back once the cards exist again.
    if (leftDetail) window.scrollTo(0, state.gridScrollY || 0);
  } finally {
    applyingHistory = false;
  }
}

function wireFolderClear() {
  $("#folder-clear").addEventListener("click", () => selectFolder("", ""));
}

function wireModeAndFuzzyToggles() {
  const container = $("#mode-toggles");
  for (const btn of container.querySelectorAll(".mode-btn")) {
    btn.classList.toggle("active", btn.dataset.mode === state.mode);
    btn.addEventListener("click", () => {
      state.mode = btn.dataset.mode;
      for (const b of container.querySelectorAll(".mode-btn")) {
        b.classList.toggle("active", b === btn);
      }
      state.offset = 0;
      runSearch();
    });
  }

  const fuzzyCheckbox = $("#fuzzy-checkbox");
  fuzzyCheckbox.checked = state.fuzzy;
  fuzzyCheckbox.addEventListener("change", () => {
    state.fuzzy = fuzzyCheckbox.checked;
    state.offset = 0;
    runSearch();
  });
}

/** "All" / "Visuals" / "Transcript" -- restricts search to what's seen
 * (segments, including burned-in on-screen text) vs. what's said
 * (transcript_segments). Same wiring pattern as the mode toggle above. */
function wireSourceToggle() {
  const container = $("#source-toggles");
  for (const btn of container.querySelectorAll(".mode-btn")) {
    btn.classList.toggle("active", btn.dataset.source === state.sources);
    btn.addEventListener("click", () => {
      state.sources = btn.dataset.source;
      for (const b of container.querySelectorAll(".mode-btn")) {
        b.classList.toggle("active", b === btn);
      }
      state.offset = 0;
      runSearch();
    });
  }
}

function buildFlagToggles() {
  const container = $("#flag-toggles");
  for (const flag of QUALITY_FLAGS) {
    const label = el("label");
    const input = el("input", { attrs: { type: "checkbox" } });
    input.dataset.flag = flag;
    input.addEventListener("change", () => {
      if (input.checked) state.hiddenFlags.add(flag);
      else state.hiddenFlags.delete(flag);
      state.offset = 0;
      runSearch();
    });
    label.appendChild(input);
    label.appendChild(document.createTextNode(flag.replace("_", " ")));
    container.appendChild(label);
  }
}

function wireHeader() {
  const qInput = $("#q-input");
  const debounced = debounce(() => {
    state.q = qInput.value;
    state.offset = 0;
    // REPLACE, not push: Back must jump out of the search, not crawl back
    // through every debounced prefix of what was typed.
    syncHistory(false);
    runSearch();
  }, 250);
  qInput.addEventListener("input", debounced);

  $("#category-select").addEventListener("change", (e) => {
    state.category = e.target.value;
    state.bin = null;
    // Same reason as selectFolder's (BROLL-3): the dropdown is the third way
    // into the same "where am I browsing" state, and leaving a crumb's path
    // filter ANDed underneath it is a reachable zero-result dead end.
    state.path = "";
    state.offset = 0;
    // Two controls onto one piece of state: the tree must not keep highlighting
    // a folder the dropdown has just navigated away from.
    renderFolderTree();
    syncHistory(true);
    runSearch();
  });

  $("#pager-prev").addEventListener("click", () => {
    state.offset = Math.max(0, state.offset - state.limit);
    syncHistory(true);
    runSearch();
  });
  $("#pager-next").addEventListener("click", () => {
    state.offset = state.offset + state.limit;
    syncHistory(true);
    runSearch();
  });
}

async function loadCategories() {
  try {
    const categories = await fetchJson("api/categories");
    const select = $("#category-select");
    for (const cat of categories) {
      const depth = (cat.slug.match(/\//g) || []).length;
      const opt = el("option", { text: `${"  ".repeat(depth)}${cat.label}` });
      opt.value = cat.slug;
      select.appendChild(opt);
    }
  } catch (e) {
    console.error("failed to load categories", e);
  }
}

/* ---------------------------------------------------------------------- */
/* Folder tree                                                            */
/* ---------------------------------------------------------------------- */

/* The subject tree, two roots deep: Downloads (footage sourced from the web)
 * and Creators_Club (footage we shot). Folders are SUBJECT only -- what the
 * clip is about. Format, place and look are descriptors of what is likely
 * visually inside a clip, not places in the tree, so they stay as filters.
 *
 * A root with nothing in it is not rendered at all: an unconfigured deployment
 * has no own-footage shares, and an empty shelf is worse than no shelf. */
async function loadFolderTree() {
  try {
    state.tree = await fetchJson("api/tree");
    // The own-footage root names itself; nothing here spells it (item 4).
    learnCollections(state.tree);
  } catch (e) {
    console.error("failed to load folder tree", e);
    return;
  }
  renderFolderTree();
}

function renderFolderTree() {
  const body = $("#folder-tree-body");
  body.innerHTML = "";
  // Bins first: the one root the editors arrange themselves (2026-12-07).
  body.appendChild(renderBinsRoot());

  for (const root of state.tree) {
    if (!root.total) continue;

    const rootEl = el("div", { className: "tree-root" });
    const rootBtn = el("button", { className: "tree-node tree-node-root", type: "button" });
    rootBtn.innerHTML =
      `<span class="tree-name">${escapeHtml(root.label)}</span>` +
      `<span class="tree-count">${root.total}</span>`;
    if (state.collection === root.collection && !state.category) {
      rootBtn.classList.add("active");
    }
    rootBtn.addEventListener("click", () => selectFolder(root.collection, ""));
    rootEl.appendChild(rootBtn);

    for (const group of root.groups) {
      rootEl.appendChild(renderTreeNode(root.collection, group, 0));
    }
    body.appendChild(rootEl);
  }
}

/* One folder row plus its subtree, recursively.
 *
 * Creators_Club nests as deep as the shoot did (share :: event / day / camera),
 * so a fixed root>group>leaf renderer could only ever show the first two
 * levels - everything below was unreachable by clicking (2026-08-10). Downloads
 * is the same shape, two levels deep, and its leaves may arrive with no
 * "children" key at all, hence the `|| []`. */
function renderTreeNode(collection, node, depth) {
  const children = node.children || [];
  const wrap = el("div", { className: depth === 0 ? "tree-group" : "tree-subtree" });
  const open = state.collection === collection && isAncestorCategory(node.slug, state.category);

  const btn = el("button", {
    className: `tree-node ${depth === 0 ? "tree-node-group" : "tree-node-leaf"}`,
    type: "button",
  });
  // A leaf-less node (Uncategorised, a camera folder) gets no caret - there is
  // nothing to expand, and a caret that does nothing when clicked reads as
  // broken. The span stays either way so labels line up down the rail.
  const caret = children.length ? (open ? "▾" : "▸") : "";
  btn.innerHTML =
    `<span class="tree-caret">${caret}</span>` +
    `<span class="tree-name">${escapeHtml(node.label)}</span>` +
    `<span class="tree-count">${node.count}</span>`;
  btn.title = node.slug;
  // Depth is unbounded, so the indent is computed rather than one CSS class per
  // level. Depth 0 keeps the stylesheet's own padding.
  if (depth > 0) btn.style.paddingLeft = `${26 + (depth - 1) * 14}px`;
  if (state.collection === collection && state.category === node.slug) {
    btn.classList.add("active");
  }
  btn.addEventListener("click", () => selectFolder(collection, node.slug));
  wrap.appendChild(btn);

  if (children.length) {
    const kids = el("div", { className: `tree-children${open ? "" : " hidden"}` });
    for (const child of children) {
      kids.appendChild(renderTreeNode(collection, child, depth + 1));
    }
    wrap.appendChild(kids);
  }
  return wrap;
}

/* ---------------------------------------------------------------------- */
/* Bins: the editors' own folders (app/bins.py, 2026-12-07)                */
/* ---------------------------------------------------------------------- */

/* "the folders and things, their order, their name, should be controllable
 * in the UI ... like bins in resolve, regardless of their placement on disk."
 * The other two roots are derived from the index and nobody can rearrange
 * them; this one is nothing but what the editors made. Every change goes to
 * /api/bins and then re-reads the tree (one small GET), so every count is the
 * server's, never a client-side guess that drifts from what a click returns.
 *
 * Drag and drop is the native HTML5 kind. What is being dragged lives in
 * `binDrag` rather than only in the DataTransfer, because a dragover handler
 * may read a DataTransfer's types but not its data, and the drop indicator
 * has to know whether a bin may land somewhere before the drop. Our own types
 * never include "Files", so ingest.js's window-wide drop veil ignores them. */

const BIN_CLIP_TYPE = "application/x-broll-clips";
const BIN_BIN_TYPE = "application/x-broll-bin";
const BIN_OPEN_KEY = "broll-bins-open";
const BIN_NEW_NAME = "New bin";

// {kind: "clips", ids, fromBin} or {kind: "bin", id}; null when nothing of
// ours is being dragged.
let binDrag = null;
// id -> {node, parent} for every bin in state.bins, rebuilt on each load.
let binIndex = new Map();
// The bin whose name is being edited in place, or null, and what has been
// typed so far: the tree can be redrawn under the input (the folder tree or
// the bin list arriving late), and a redraw must not lose the typing.
let binRenaming = null;
let binRenameDraft = null;
// The last bin row clicked and when, for the double click (renderBinNode).
let binLastClick = { id: null, at: 0 };
const BIN_DOUBLE_CLICK_MS = 450;
const binOpen = binLoadOpen();

function parseBinId(raw) {
  const n = parseInt(raw || "", 10);
  return Number.isFinite(n) && n > 0 ? n : null;
}

function binLoadOpen() {
  try {
    const raw = JSON.parse(localStorage.getItem(BIN_OPEN_KEY) || "[]");
    return new Set(Array.isArray(raw) ? raw.filter((n) => Number.isFinite(n)) : []);
  } catch {
    return new Set();
  }
}

function binSaveOpen() {
  try {
    localStorage.setItem(BIN_OPEN_KEY, JSON.stringify([...binOpen]));
  } catch {
    /* private mode: the tree just forgets what was open */
  }
}

async function loadBins() {
  try {
    state.bins = await fetchJson("api/bins");
  } catch (e) {
    console.error("failed to load bins", e);
    return;
  }
  binIndex = new Map();
  const walk = (nodes, parent) => {
    for (const node of nodes) {
      binIndex.set(node.id, { node, parent });
      walk(node.children || [], node.id);
    }
  };
  walk(state.bins.bins || [], null);
  renderFolderTree();
  // The meta line names the bin; a rename must show there too.
  if (state.bin != null) renderResultsMeta();
}

/** "A / B / C" for a bin, from the loaded tree ("#12" before it loads). */
function binPathLabel(id) {
  const names = [];
  let current = id;
  const seen = new Set();
  while (current != null && binIndex.has(current) && !seen.has(current)) {
    seen.add(current);
    names.unshift(binIndex.get(current).node.name);
    current = binIndex.get(current).parent;
  }
  return names.length ? names.join(" / ") : `#${id}`;
}

/** Is `candidate` the bin `id` or somewhere inside it? */
function binIsWithin(candidate, id) {
  let current = candidate;
  const seen = new Set();
  while (current != null && !seen.has(current)) {
    if (current === id) return true;
    seen.add(current);
    const entry = binIndex.get(current);
    current = entry ? entry.parent : null;
  }
  return false;
}

function binSiblings(parentId) {
  if (parentId == null) return state.bins.bins || [];
  const entry = binIndex.get(parentId);
  return entry ? entry.node.children || [] : [];
}

function binsWrite(url, method, body) {
  return fetchJson(url, {
    method,
    headers: { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
}

function renderBinsRoot() {
  const rootEl = el("div", { className: "tree-root bins-root" });
  const head = el("div", { className: "tree-node tree-node-root bins-root-row" });
  head.appendChild(el("span", { className: "tree-name", text: "Bins" }));
  head.title = "Your own folders of clips. Drag a bin here to move it to the top level.";
  const add = el("button", {
    className: "text-btn bin-new",
    text: "+ new bin",
    attrs: { type: "button", title: "Make a new bin at the top level" },
  });
  add.addEventListener("click", (e) => {
    e.stopPropagation();
    binCreate(null);
  });
  head.appendChild(add);
  head.appendChild(el("span", { className: "tree-count", text: String(state.bins.total || 0) }));
  // The root takes a dragged bin (to the top level, last).
  head.addEventListener("dragover", (e) => {
    if (!binDrag || binDrag.kind !== "bin") return;
    e.preventDefault();
    e.dataTransfer.dropEffect = "move";
    binMark(head, "drop-into");
  });
  head.addEventListener("dragleave", (e) => binUnmarkOnLeave(head, e));
  head.addEventListener("drop", (e) => {
    if (!binDrag || binDrag.kind !== "bin") return;
    e.preventDefault();
    const id = binDrag.id;
    binClearMarks();
    binMove(id, null, null);
  });
  rootEl.appendChild(head);

  const bins = state.bins.bins || [];
  if (!bins.length) {
    rootEl.appendChild(el("div", {
      className: "bins-empty muted",
      text: "No bins yet. Make one, then drag clips onto it.",
    }));
  }
  for (const node of bins) rootEl.appendChild(renderBinNode(node, 0));
  return rootEl;
}

function binIsOpen(node) {
  return binOpen.has(node.id) || (state.bin != null && state.bin !== node.id
    && binIsWithin(state.bin, node.id));
}

function renderBinNode(node, depth) {
  const children = node.children || [];
  const wrap = el("div", { className: "tree-subtree bin-node" });
  const open = binIsOpen(node);
  const row = el("div", {
    className: `tree-node ${depth === 0 ? "tree-node-group" : "tree-node-leaf"} bin-row`,
    attrs: { tabindex: "0", role: "treeitem", draggable: "true" },
  });
  row.dataset.binId = String(node.id);
  row.style.paddingLeft = `${10 + depth * 14}px`;
  if (state.bin === node.id) row.classList.add("active");
  row.title = `${binPathLabel(node.id)}: double-click or F2 to rename, drag to move`;

  const caret = el("span", {
    className: "tree-caret",
    text: children.length ? (open ? "▾" : "▸") : "",
  });
  caret.addEventListener("click", (e) => {
    if (!children.length) return;
    e.stopPropagation();
    if (open) binOpen.delete(node.id);
    else binOpen.add(node.id);
    binSaveOpen();
    renderFolderTree();
  });
  row.appendChild(caret);

  if (binRenaming === node.id) {
    row.appendChild(binRenameInput(node, row));
  } else {
    row.appendChild(el("span", { className: "tree-name", text: node.name }));
  }

  const actions = el("span", { className: "bin-actions" });
  const sub = el("button", {
    className: "bin-act", text: "+",
    attrs: { type: "button", title: "New bin inside this one", tabindex: "-1" },
  });
  sub.addEventListener("click", (e) => {
    e.stopPropagation();
    binCreate(node.id);
  });
  const del = el("button", {
    className: "bin-act", text: "×",
    attrs: { type: "button", title: "Delete this bin (the clips stay in the archive)", tabindex: "-1" },
  });
  del.addEventListener("click", (e) => {
    e.stopPropagation();
    binDelete(node);
  });
  actions.appendChild(sub);
  actions.appendChild(del);
  row.appendChild(actions);
  row.appendChild(el("span", { className: "tree-count", text: String(node.count) }));

  // A double click is detected here rather than with `dblclick`: the first
  // click selects the bin, which redraws the tree, so the second click lands
  // on a NEW row and the browser never pairs the two into a dblclick.
  row.addEventListener("click", () => {
    if (binRenaming === node.id) return;
    const now = Date.now();
    if (binLastClick.id === node.id && now - binLastClick.at < BIN_DOUBLE_CLICK_MS) {
      binLastClick = { id: null, at: 0 };
      binStartRename(node.id);
      return;
    }
    binLastClick = { id: node.id, at: now };
    selectBin(node.id);
  });
  row.addEventListener("keydown", (e) => {
    if (e.target !== row) return;
    if (e.key === "F2") {
      e.preventDefault();
      binStartRename(node.id);
    } else if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      selectBin(node.id);
    }
  });
  binWireRowDrag(row, node);
  wrap.appendChild(row);

  if (children.length) {
    const kids = el("div", { className: `tree-children${open ? "" : " hidden"}` });
    for (const child of children) kids.appendChild(renderBinNode(child, depth + 1));
    wrap.appendChild(kids);
  }
  return wrap;
}

function selectBin(id) {
  if (state.bin === id) return;
  state.bin = id;
  state.collection = "";
  state.category = "";
  state.path = "";
  state.offset = 0;
  syncCategorySelect();
  renderFolderTree();
  syncHistory(true);
  runSearch();
}

/* --- rename ----------------------------------------------------------- */

function binStartRename(id) {
  binRenaming = id;
  binRenameDraft = null;
  renderFolderTree();
}

function binRenameInput(node, row) {
  const input = el("input", {
    className: "bin-rename",
    attrs: { type: "text", maxlength: "200", spellcheck: "false", "aria-label": "Bin name" },
  });
  input.value = binRenameDraft != null ? binRenameDraft : node.name;
  row.draggable = false;
  let done = false;
  input.addEventListener("input", () => { binRenameDraft = input.value; });
  const finish = async (save) => {
    // A blur from being REDRAWN away is not the editor leaving the field:
    // the redraw has already put a fresh input (with the draft) in its place.
    if (done || !input.isConnected) return;
    done = true;
    binRenaming = null;
    binRenameDraft = null;
    const name = input.value.trim();
    if (!save || !name || name === node.name) {
      renderFolderTree();
      return;
    }
    try {
      await binsWrite(`api/bins/${node.id}`, "PATCH", { name });
    } catch (e) {
      toast(`Could not rename the bin: ${e.message}`, "error");
    }
    await loadBins();
  };
  input.addEventListener("keydown", (e) => {
    e.stopPropagation();
    if (e.key === "Enter") {
      e.preventDefault();
      finish(true);
    } else if (e.key === "Escape") {
      e.preventDefault();
      finish(false);
    }
  });
  input.addEventListener("blur", () => finish(true));
  for (const type of ("click dblclick mousedown dragstart".split(" "))) {
    input.addEventListener(type, (e) => e.stopPropagation());
  }
  // A microtask, not a frame: renderFolderTree attaches the row in the same
  // turn, and keys typed before a frame came went to the page instead.
  queueMicrotask(() => {
    if (!input.isConnected) return;
    input.focus();
    if (binRenameDraft == null) input.select();
  });
  return input;
}

/* --- create / delete / move ------------------------------------------- */

async function binCreate(parentId) {
  let made;
  try {
    made = await binsWrite("api/bins", "POST", { name: BIN_NEW_NAME, parent_id: parentId });
  } catch (e) {
    toast(`Could not make a bin: ${e.message}`, "error");
    return;
  }
  if (parentId != null) {
    binOpen.add(parentId);
    binSaveOpen();
  }
  binRenaming = made.id;
  await loadBins();
}

async function binDelete(node) {
  const subs = binCountDescendants(node);
  const q = subs
    ? `Delete the bin "${node.name}" and the ${subs} bin${subs === 1 ? "" : "s"} inside it? ` +
      "The clips stay in the archive."
    : `Delete the bin "${node.name}"? The clips stay in the archive.`;
  if (!((window.ccSpa && window.ccSpa.active()) ? await window.ccSpa.confirm(q) : window.confirm(q))) return;
  const leaving = state.bin != null && binIsWithin(state.bin, node.id);
  try {
    await binsWrite(`api/bins/${node.id}`, "DELETE");
  } catch (e) {
    toast(`Could not delete the bin: ${e.message}`, "error");
    return;
  }
  binOpen.delete(node.id);
  binSaveOpen();
  if (leaving) {
    state.bin = null;
    state.offset = 0;
    syncHistory(true);
    runSearch();
  }
  await loadBins();
}

function binCountDescendants(node) {
  let n = 0;
  for (const child of node.children || []) n += 1 + binCountDescendants(child);
  return n;
}

async function binMove(id, parentId, position) {
  try {
    await binsWrite(`api/bins/${id}/move`, "POST", { parent_id: parentId, position });
  } catch (e) {
    toast(`Could not move the bin: ${e.message}`, "error");
  }
  if (parentId != null) {
    binOpen.add(parentId);
    binSaveOpen();
  }
  await loadBins();
}

/* --- drag and drop onto the tree --------------------------------------- */

function binMark(node, cls) {
  for (const other of document.querySelectorAll(".drop-before, .drop-after, .drop-into")) {
    if (other !== node) other.classList.remove("drop-before", "drop-after", "drop-into");
  }
  node.classList.remove("drop-before", "drop-after", "drop-into");
  node.classList.add(cls);
}

function binClearMarks() {
  for (const node of document.querySelectorAll(".drop-before, .drop-after, .drop-into")) {
    node.classList.remove("drop-before", "drop-after", "drop-into");
  }
}

function binUnmarkOnLeave(node, e) {
  if (e.relatedTarget && node.contains(e.relatedTarget)) return;
  node.classList.remove("drop-before", "drop-after", "drop-into");
}

/** Where a dragged BIN would land on `node`'s row: the top quarter is
 * "before", the bottom quarter "after", the middle "into". Null when that
 * would put the bin inside itself (the server refuses it too). */
function binDropZone(node, row, e) {
  const r = row.getBoundingClientRect();
  const y = e.clientY - r.top;
  const zone = y < r.height * 0.25 ? "before" : y > r.height * 0.75 ? "after" : "into";
  const parentId = zone === "into" ? node.id : binIndex.get(node.id).parent;
  if (parentId != null && binIsWithin(parentId, binDrag.id)) return null;
  if (node.id === binDrag.id) return null;
  return zone;
}

function binWireRowDrag(row, node) {
  row.addEventListener("dragstart", (e) => {
    if (binRenaming === node.id) {
      e.preventDefault();
      return;
    }
    e.stopPropagation();
    binDrag = { kind: "bin", id: node.id };
    e.dataTransfer.setData(BIN_BIN_TYPE, String(node.id));
    e.dataTransfer.effectAllowed = "move";
  });
  row.addEventListener("dragend", () => {
    binDrag = null;
    binClearMarks();
  });
  row.addEventListener("dragover", (e) => {
    if (!binDrag) return;
    if (binDrag.kind === "clips") {
      e.preventDefault();
      e.dataTransfer.dropEffect = binClipEffect(e, node.id);
      binMark(row, "drop-into");
      return;
    }
    const zone = binDropZone(node, row, e);
    if (!zone) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = "move";
    binMark(row, `drop-${zone}`);
  });
  row.addEventListener("dragleave", (e) => binUnmarkOnLeave(row, e));
  row.addEventListener("drop", (e) => {
    if (!binDrag) return;
    e.preventDefault();
    const drag = binDrag;
    binClearMarks();
    if (drag.kind === "clips") {
      binDropClips(drag, node, e);
      return;
    }
    const zone = binDropZone(node, row, e);
    if (!zone) return;
    if (zone === "into") {
      binMove(drag.id, node.id, null);
      return;
    }
    const parentId = binIndex.get(node.id).parent;
    const siblings = binSiblings(parentId).filter((n) => n.id !== drag.id);
    const at = siblings.findIndex((n) => n.id === node.id);
    binMove(drag.id, parentId, zone === "before" ? at : at + 1);
  });
}

/* --- clips: selection, dragging, dropping ------------------------------ */

/** Copy or move? Dragged out of the bin being viewed, a drop is a MOVE out
 * of it; from anywhere else (search, a disk folder) it is an ADD. Alt or
 * Ctrl held at the drop makes either one a copy. */
function binClipEffect(e, targetId) {
  if (!binDrag || binDrag.kind !== "clips") return "none";
  if (binDrag.fromBin != null && binDrag.fromBin === targetId) return "none";
  const copy = e.altKey || e.ctrlKey || e.metaKey || binDrag.fromBin == null;
  return copy ? "copy" : "move";
}

function binPlural(n) {
  return `${n} clip${n === 1 ? "" : "s"}`;
}

async function binDropClips(drag, node, e) {
  const ids = drag.ids;
  if (!ids.length) return;
  const effect = binClipEffect(e, node.id);
  if (effect === "none") return;
  let res;
  try {
    if (effect === "move") {
      res = await binsWrite(`api/bins/${node.id}/items/move`, "POST",
                            { from_bin_id: drag.fromBin, video_ids: ids });
    } else {
      res = await binsWrite(`api/bins/${node.id}/items`, "POST", { video_ids: ids });
    }
  } catch (err) {
    toast(`Could not ${effect === "move" ? "move" : "add"} the clips: ${err.message}`, "error");
    return;
  }
  const added = (res.added || []).length;
  const already = (res.already || []).length;
  const verb = effect === "move" ? "Moved" : "Added";
  const count = effect === "move" ? (res.removed || []).length || added : added;
  let msg = `${verb} ${binPlural(count)} to "${node.name}".`;
  if (already && effect !== "move") msg += ` ${binPlural(already)} already there.`;
  if ((res.missing || []).length) msg += ` ${binPlural(res.missing.length)} no longer in the archive.`;
  toast(msg, "success");
  await loadBins();
  if (effect === "move" && state.bin === drag.fromBin) {
    state.selected.clear();
    runSearch();
  }
}

function selectedIdsInGridOrder() {
  return state.lastResults.map((r) => r.video.id).filter((id) => state.selected.has(id));
}

function selectOnly(id) {
  state.selected = new Set([id]);
  state.selAnchor = id;
  paintSelection();
}

function selectByClick(id, e) {
  const order = state.lastResults.map((r) => r.video.id);
  if (e.shiftKey && state.selAnchor != null && order.includes(state.selAnchor)) {
    const a = order.indexOf(state.selAnchor);
    const b = order.indexOf(id);
    const range = order.slice(Math.min(a, b), Math.max(a, b) + 1);
    if (!(e.ctrlKey || e.metaKey)) state.selected = new Set();
    for (const v of range) state.selected.add(v);
  } else {
    if (state.selected.has(id)) state.selected.delete(id);
    else state.selected.add(id);
    state.selAnchor = id;
  }
  paintSelection();
}

function paintSelection() {
  for (const card of document.querySelectorAll("#results-grid .card")) {
    const on = state.selected.has(Number(card.dataset.videoId));
    card.classList.toggle("selected", on);
    card.setAttribute("aria-selected", on ? "true" : "false");
  }
}

/** Only cards on screen can be selected: a new page or search keeps the ones
 * still showing and lets the rest go. */
function pruneSelection() {
  const showing = new Set(state.lastResults.map((r) => r.video.id));
  state.selected = new Set([...state.selected].filter((id) => showing.has(id)));
  if (!showing.has(state.selAnchor)) state.selAnchor = null;
  paintSelection();
}

/** Reordering is offered only where the grid IS the bin's order: inside a
 * bin, browsing (a text search lists by relevance), with the cards dragged
 * out of this same bin. */
function binCanReorderHere() {
  return !!binDrag && binDrag.kind === "clips" && state.bin != null
    && binDrag.fromBin === state.bin && !state.q;
}

function wireCardDrag(card, video) {
  card.draggable = true;
  card.addEventListener("dragstart", (e) => {
    if (!state.selected.has(video.id)) selectOnly(video.id);
    const ids = selectedIdsInGridOrder();
    binDrag = { kind: "clips", ids, fromBin: state.bin };
    e.dataTransfer.clearData();
    e.dataTransfer.setData(BIN_CLIP_TYPE, JSON.stringify(ids));
    e.dataTransfer.effectAllowed = "copyMove";
    if (ids.length > 1) {
      const ghost = el("div", { className: "bin-drag-ghost", text: binPlural(ids.length) });
      document.body.appendChild(ghost);
      e.dataTransfer.setDragImage(ghost, 12, 12);
      setTimeout(() => ghost.remove(), 0);
    }
    document.documentElement.classList.add("bin-dragging");
  });
  card.addEventListener("dragend", () => {
    binDrag = null;
    binClearMarks();
    document.documentElement.classList.remove("bin-dragging");
  });
  card.addEventListener("dragover", (e) => {
    if (!binCanReorderHere()) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = "move";
    const r = card.getBoundingClientRect();
    binMark(card, e.clientX > r.left + r.width / 2 ? "drop-after" : "drop-before");
  });
  card.addEventListener("dragleave", (e) => binUnmarkOnLeave(card, e));
  card.addEventListener("drop", async (e) => {
    if (!binCanReorderHere()) return;
    e.preventDefault();
    const after = card.classList.contains("drop-after");
    const drag = binDrag;
    binClearMarks();
    const before = after ? await binIdAfter(video.id) : video.id;
    try {
      await binsWrite(`api/bins/${state.bin}/items/reorder`, "POST",
                      { video_ids: drag.ids, before });
    } catch (err) {
      toast(`Could not reorder: ${err.message}`, "error");
      return;
    }
    runSearch();
  });
}

/** The clip that follows `id` in the bin: the next card, or the first card
 * of the next page when `id` is the last one on this page. Null = the end. */
async function binIdAfter(id) {
  const order = state.lastResults.map((r) => r.video.id);
  const i = order.indexOf(id);
  if (i >= 0 && i + 1 < order.length) return order[i + 1];
  if (state.offset + order.length >= state.total) return null;
  try {
    const params = new URLSearchParams({
      bin: String(state.bin), limit: "1", offset: String(state.offset + order.length),
    });
    if (state.hiddenFlags.size) params.set("flags", [...state.hiddenFlags].join(","));
    const data = await fetchJson(`api/search?${params.toString()}`);
    return data.results.length ? data.results[0].video.id : null;
  } catch {
    return null;
  }
}

async function binRemoveSelection() {
  const ids = selectedIdsInGridOrder();
  if (!ids.length || state.bin == null) return;
  const name = binPathLabel(state.bin);
  try {
    await binsWrite(`api/bins/${state.bin}/items/remove`, "POST", { video_ids: ids });
  } catch (e) {
    toast(`Could not remove the clips: ${e.message}`, "error");
    return;
  }
  toast(`Removed ${binPlural(ids.length)} from "${name}". The clips stay in the archive.`, "success");
  state.selected.clear();
  await loadBins();
  runSearch();
}

/** The grid's keys: Ctrl/Cmd+A selects every card showing, Escape lets the
 * selection go, and Delete/Backspace inside a bin takes the selection out of
 * it. Never while typing, and never while a drawer is open over the page. */
function wireGridKeys() {
  document.addEventListener("keydown", (e) => {
    const t = e.target;
    const tag = (t && t.tagName) || "";
    if (tag === "INPUT" || tag === "SELECT" || tag === "TEXTAREA") return;
    if (t && t.isContentEditable) return;
    if (hotkeysYieldToOverlay(t)) return;
    if ((e.ctrlKey || e.metaKey) && !e.altKey && (e.key === "a" || e.key === "A")) {
      if (!state.lastResults.length) return;
      e.preventDefault();
      state.selected = new Set(state.lastResults.map((r) => r.video.id));
      paintSelection();
    } else if (e.key === "Escape" && state.selected.size) {
      state.selected.clear();
      paintSelection();
    } else if ((e.key === "Delete" || e.key === "Backspace") && state.bin != null
               && state.selected.size && !(t && t.closest && t.closest(".bin-row"))) {
      e.preventDefault();
      binRemoveSelection();
    }
  });
}

/** Is `slug` the selection itself, or on the path down to it? (Which is what
 * decides whether a node shows its children.) A bare startsWith is not enough:
 * "Whisky" must not count as an ancestor of "Whisky Bar", so the remainder has
 * to begin at a real separator - "::" under a share, " / " between shoot path
 * components, "/" between subject slugs. */
function isAncestorCategory(slug, category) {
  if (!slug || !category) return false;
  if (category === slug) return true;
  if (!category.startsWith(slug)) return false;
  const rest = category.slice(slug.length);
  return rest.startsWith("::") || rest.startsWith(" / ") || rest.startsWith("/");
}

/** One level up from a folder slug, "" at the top of either root. Shoot slugs
 * are "share::Event / Day 1 / A-cam" - the share joins with "::" and the path
 * under it with " / "; subject slugs nest with plain "/". */
function parentFolder(category) {
  if (!category) return "";
  const cut = category.indexOf("::");
  if (cut !== -1) {
    const share = category.slice(0, cut);
    const path = category.slice(cut + 2);
    const lastSep = path.lastIndexOf(" / ");
    return lastSep === -1 ? share : `${share}::${path.slice(0, lastSep)}`;
  }
  const lastSlash = category.lastIndexOf("/");
  return lastSlash === -1 ? "" : category.slice(0, lastSlash);
}

/** Point the category <select> at whatever state now says, from ONE place.
 *
 * Creators_Club folders are shoot paths (`ff4::Whisky / Interviews`), and
 * loadCategories only ever populates this control from /api/categories --
 * subject slugs. Assigning a <select> a value no option carries silently sets
 * selectedIndex = -1 and renders the box empty, which reads as a filter the
 * editor can neither see nor identify (the trap R15 fix 1 documents for the
 * ytdl project picker). applyHistoryState and jumpToSearch both guarded it;
 * selectFolder did not, so the same folder rendered two different ways
 * depending on whether it was reached by click or by Back (BROLL-WEB-8,
 * 2026-08-14). Hoisted rather than triplicated so the next writer of this
 * control cannot diverge again. */
function syncCategorySelect() {
  const select = $("#category-select");
  if (select) select.value = isOwnedCollection(state.collection) ? "" : state.category;
}

function selectFolder(collection, category) {
  // Clicking the folder you are already in backs out to its parent, so the
  // tree doubles as its own breadcrumb and there is no dead click. Exactly one
  // level: jumping straight back to the share from four levels down threw away
  // the descent the editor had just made.
  if (state.collection === collection && state.category === category) {
    category = parentFolder(category);
    if (!category && !state.category) collection = "";
  }
  state.collection = collection;
  state.category = category;
  // The crumb-derived path filter is ANDed with this one, and only
  // renderResultsMeta's own "clear folder" link ever reset it -- so navigating
  // the tree after clicking a detail-panel crumb produced a mutually exclusive
  // pair (collection=downloads AND path=ff4::Erosion), zero results, and a
  // "clear" button in the tree that could not escape it (BROLL-3, 2026-08-11).
  // Picking a folder in the tree IS choosing where to browse; it replaces the
  // previous choice rather than intersecting with it.
  state.path = "";
  state.bin = null;
  state.offset = 0;
  syncCategorySelect();
  renderFolderTree();
  syncHistory(true);
  runSearch();
}

/* ---------------------------------------------------------------------- */
/* Search / grid                                                          */
/* ---------------------------------------------------------------------- */

/* Every runSearch takes the next token and only the newest one is allowed to
 * paint. Semantic mode costs a query embedding plus a brute-force scan, so a
 * folder click landing while an earlier text search is still in flight used to
 * be overwritten by that older response -- unfiltered results in the grid with
 * the folder highlighted in the sidebar, and no way to tell (BROLL-8,
 * 2026-08-11). A token rather than AbortController: a superseded response is
 * merely uninteresting, not worth tearing the connection down for. */
let searchToken = 0;

async function runSearch() {
  const token = ++searchToken;
  const params = new URLSearchParams();
  if (state.q) params.set("q", state.q);
  // Creators_Club folders are shoot paths, not subject slugs - own footage is
  // not model-indexed, so there is no subject to filter on.
  if (isOwnedCollection(state.collection)) {
    if (state.category) params.set("shoot", state.category);
  } else if (state.category) {
    params.set("category", state.category);
  }
  if (state.collection) params.set("collection", state.collection);
  if (state.path) params.set("path", state.path);
  if (state.bin != null) params.set("bin", String(state.bin));
  if (state.hiddenFlags.size) params.set("flags", [...state.hiddenFlags].join(","));
  params.set("mode", state.mode);
  params.set("sources", state.sources);
  params.set("fuzzy", state.fuzzy ? "true" : "false");
  params.set("limit", state.limit);
  params.set("offset", state.offset);

  // BROLL-23: the grid keeps the PREVIOUS query's results until the new ones
  // land, and a semantic query costs a model load plus a scan over Tailscale.
  // For those seconds the editor was looking at the wrong footage with nothing
  // to say it was stale, and retyped. Cleared by the winning token only, on
  // every outcome, so a superseded response cannot switch the spinner off
  // under a search that is still running.
  unfoldResults();
  setSearching(true);
  let data;
  try {
    data = await fetchJson(`api/search?${params.toString()}`);
  } catch (e) {
    if (token !== searchToken) return;
    setSearching(false);
    toast(`Search failed: ${e.message}`, "error");
    return;
  }
  if (token !== searchToken) return; // a newer search is already authoritative
  setSearching(false);

  state.total = data.total;
  state.lastResults = data.results;
  state.modeAvailable = data.mode_available || state.modeAvailable;
  state.scopeTotal = typeof data.scope_total === "number" ? data.scope_total : null;
  if (applyModeAvailability()) {
    // The mode this ran in cannot answer on this server. The results in hand
    // are that mode's empty answer, so re-ask in the one that works rather
    // than painting them (hybrid is always available, so this hops once).
    runSearch();
    return;
  }
  renderGrid(data.results);
  renderPager();
}

/** A search or folder click always lands somewhere visible. The results
 *  window's fold is remembered per browser (cc_spa.js), and one stray click on
 *  its title bar left it shut for good: folder clicks and searches then ran
 *  into a folded window and the page looked empty (2026-12-07, Alex: "I can't
 *  see anything"). Clicking the bar goes through cc_spa's own handler, so the
 *  remembered state is cleared too; cc_spa.js itself must stay byte-identical
 *  across the apps, hence this lives here. */
function unfoldResults() {
  const win = $("#grid-view");
  if (!win || !win.classList.contains("cc-folded")) return;
  const bar = win.querySelector(":scope > .cc-bar");
  if (bar) bar.click();
}

/** The in-flight indicator (BROLL-23). aria-busy as well as the class: the
 *  grid is the live region an editor's screen reader is on. */
function setSearching(on) {
  state.searching = !!on;
  const grid = $("#results-grid");
  if (!grid) return;
  grid.classList.toggle("searching", state.searching);
  grid.setAttribute("aria-busy", state.searching ? "true" : "false");
  const meta = $("#results-meta");
  if (state.searching && meta) {
    const note = el("span", { className: "meta-searching", text: "Searching..." });
    meta.appendChild(note);
  } else if (meta) {
    for (const node of meta.querySelectorAll(".meta-searching")) node.remove();
  }
}

/** BROLL-10: a mode that cannot answer says so on its own button instead of
 *  returning an empty grid on every query for ever. Hybrid is never disabled
 *  (it is keyword plus a booster), it just carries what it lost as a title. */
function applyModeAvailability() {
  const modes = state.modeAvailable;
  if (!modes) return false;
  const container = $("#mode-toggles");
  if (!container) return false;
  for (const btn of container.querySelectorAll(".mode-btn")) {
    const info = modes[btn.dataset.mode];
    if (!info) continue;
    btn.disabled = info.available === false;
    btn.classList.toggle("mode-unavailable", info.available === false);
    if (info.reason) btn.title = info.reason;
    else btn.removeAttribute("title");
  }
  // The page defaults to hybrid and remembers a mode in the URL, so an editor
  // can arrive in a mode this server cannot run. Fall back rather than leave
  // them typing into a search that answers nothing.
  const current = modes[state.mode];
  if (current && current.available === false) {
    state.mode = "hybrid";
    for (const btn of container.querySelectorAll(".mode-btn")) {
      btn.classList.toggle("active", btn.dataset.mode === state.mode);
    }
    // ui-broll-web-16 (2026-09-25): the toast said "by keyword" while the
    // Hybrid button lit up. Name the mode the page switched to, and say that
    // it is keyword-only when the server reports hybrid lost its meaning half
    // (semantic.NOTE_HYBRID_DEGRADED), which is the usual reason for the hop.
    const hybrid = modes.hybrid || {};
    toast(`${current.reason} Switched to Hybrid` +
          (hybrid.reason ? ", which is searching by keyword only for now." : "."), "warn");
    return true;
  }
  return false;
}

function renderPager() {
  const status = $("#pager-status");
  const shown = state.lastResults.length;
  const from = shown ? state.offset + 1 : 0;
  const to = state.offset + shown;
  status.textContent = `${from}–${to} of ${state.total}`;
  $("#pager-prev").disabled = state.offset <= 0;
  $("#pager-next").disabled = state.offset + state.limit >= state.total;
}

function renderGrid(results) {
  const grid = $("#results-grid");
  grid.innerHTML = "";
  renderResultsMeta();

  if (!results.length) {
    grid.appendChild(buildEmptyState());
    pruneSelection();
    return;
  }

  // Semantic-only rows ("match": "semantic" -- surfaced only by the vector
  // side, never a keyword result -- see app/search.py's module docstring)
  // are grouped after every keyword result, under a "Related" heading, so
  // an editor can tell a confident match from a suggestion at a glance.
  let relatedHeadingShown = false;
  for (const row of results) {
    if (row.match === "semantic" && !relatedHeadingShown) {
      grid.appendChild(
        el("div", { className: "results-related-heading", text: "Related" })
      );
      relatedHeadingShown = true;
    }
    grid.appendChild(buildCard(row));
  }
  pruneSelection();
}

/** Where the search just looked, in the words the sidebar uses. */
function scopeLabel() {
  const names = [];
  if (state.collection) {
    const root = state.tree.find((r) => r.collection === state.collection);
    names.push(root ? root.label : state.collection);
  }
  if (state.category) names.push(treeLabel(state.category));
  if (state.path) {
    const [share, prefix] = state.path.split("::");
    names.push(prefix ? `${share}/${prefix}` : share);
  }
  if (state.bin != null) names.push(`bin ${binPathLabel(state.bin)}`);
  return names.length ? names.join(" / ") : "the whole archive";
}

/** BROLL-9: "nothing matched" said out loud, with the levers that are actually
 *  on this page.
 *
 *  An empty grid, a meta line reading `search: "wedding ceremony"` and a pager
 *  reading `0-0 of 0` is the same picture as a request that failed to paint,
 *  and search.py's whole keyword-first design exists to produce this answer
 *  honestly. Each lever is offered only when that filter is actually on, so
 *  the list never suggests turning off something that is already off. */
function buildEmptyState() {
  const box = el("div", { className: "results-empty" });
  const semantic = (state.modeAvailable && state.modeAvailable.semantic) || null;

  if (!state.q) {
    box.appendChild(el("div", {
      className: "results-empty-head",
      text: `There are no clips in ${scopeLabel()}.`,
    }));
  } else {
    box.appendChild(el("div", {
      className: "results-empty-head",
      text: `Nothing matched "${state.q}" in ${scopeLabel()}.`,
    }));
    if (typeof state.scopeTotal === "number") {
      box.appendChild(el("div", {
        className: "results-empty-scope muted",
        text: state.scopeTotal === 1
          ? "1 clip was searched."
          : `${state.scopeTotal} clips were searched.`,
      }));
    }
    box.appendChild(el("div", {
      className: "results-empty-scope muted",
      text: "Try fewer words, or switch to Semantic search, which finds " +
            "meaning rather than words.",
    }));
  }

  // BROLL-10: the one case where "nothing matched" is not about the query.
  if (state.mode !== "keyword" && semantic && semantic.available === false) {
    box.appendChild(el("div", {
      className: "results-empty-scope bad",
      text: semantic.reason,
    }));
  }

  const levers = el("div", { className: "results-empty-levers" });
  if (state.mode !== "semantic" && semantic && semantic.available !== false) {
    levers.appendChild(metaLink("switch to Semantic search", () => {
      state.mode = "semantic";
      for (const b of $("#mode-toggles").querySelectorAll(".mode-btn")) {
        b.classList.toggle("active", b.dataset.mode === state.mode);
      }
      jumpToSearch(() => {});
    }));
  }
  if (state.collection || state.category || state.path || state.bin != null) {
    levers.appendChild(metaLink("clear the folder filter", () => jumpToSearch(() => {
      state.collection = "";
      state.category = "";
      state.path = "";
      state.bin = null;
    })));
  }
  if (state.hiddenFlags.size) {
    levers.appendChild(metaLink("stop hiding flagged clips", () => {
      for (const input of $("#flag-toggles").querySelectorAll("input")) {
        input.checked = false;
      }
      jumpToSearch(() => state.hiddenFlags.clear());
    }));
  }
  if (!state.fuzzy) {
    levers.appendChild(metaLink("turn fuzzy matching back on", () => {
      const box2 = $("#fuzzy-checkbox");
      if (box2) box2.checked = true;
      jumpToSearch(() => { state.fuzzy = true; });
    }));
  }
  if (levers.childNodes.length) box.appendChild(levers);
  return box;
}

function buildCard(row) {
  const { video, hits } = row;
  const isSemanticOnly = row.match === "semantic";
  const card = el("div", { className: `card${isSemanticOnly ? " card-semantic" : ""}` });

  const thumb = el("div", { className: "card-thumb" });
  // One sheet cell tall, from the same geometry positionSprite offsets by --
  // a card sized off the SOURCE aspect ratio while the overlay is offset by
  // the sheet's own cell height shows a sliver of the next row (BROLL-1).
  thumb.style.height = `${spriteGeometry(video).cellHeight}px`;

  const poster = el("img", { className: "poster" });
  // The CARD is what drags (into a bin); a natively dragged <img> would
  // carry the poster as a file, which ingest.js would read as a drop of
  // footage to add to the archive.
  poster.draggable = false;
  poster.src = `media/poster/${video.id}.jpg`;
  poster.loading = "lazy";
  // A few videos are real archive footage that never got a poster because
  // probe or proxy failed on a corrupt source. They belong in the library, so
  // show the placeholder rather than a broken-image icon -- and rather than
  // hiding the file, which would make a damaged source look like it isn't
  // there at all.
  poster.addEventListener("error", () => {
    poster.remove();
    thumb.classList.add("thumb-missing");
  });
  thumb.appendChild(poster);

  // No background-image here: sprite.js fetches the sheet on the first
  // pointer (or, for a search hit, when the card nears the screen).
  const spriteOverlay = el("div", { className: "sprite-overlay" });
  thumb.appendChild(spriteOverlay);

  if (video.duration_s != null) {
    thumb.appendChild(
      el("div", { className: "duration-badge", text: formatDuration(video.duration_s) })
    );
  }

  wireSpriteScrub(thumb, spriteOverlay, video);

  // A result's thumbnail shows the frame that MATCHED rather than the poster
  // (frame 0): in a long-form archive the poster is usually a slate or a wall,
  // and every card in a search then looks the same. The overlay stays visible
  // (.sprite-static) and hover-scrub still works on top of it, snapping back to
  // the hit frame on the way out. If the sprite sheet 404s the overlay simply
  // paints nothing and the poster/placeholder underneath shows through.
  if (hits.length && video.duration_s) {
    spriteOverlay.classList.add("sprite-static");
    loadSpriteWhenSeen(spriteOverlay, video);
    positionSprite(spriteOverlay, video, hits[0].t_start);
    thumb.addEventListener("mouseleave", () => {
      positionSprite(spriteOverlay, video, hits[0].t_start);
    });
  }

  // Thumbnails ONLY -- no filename, category or hit chips under the image
  // (2026-08-10, by request): b-roll is chosen by eye, and a card of text under
  // every frame pulled the eye away from the one thing that matters. What the
  // text carried survives elsewhere: the filename/category as a hover tooltip,
  // the best hit as the card's click target, and every hit as a yellow band on
  // the detail seekbar.
  card.title = `${basename(video.rel_path)} - ${video.category || video.category_hint || "uncategorised"}`;
  card.appendChild(thumb);
  // Open at the moment that matched, not at 0:00. The whole point of a hit is
  // that the archive is long-form: the match is often minutes in, and landing
  // at the head of a 13-minute clip means hunting for what search already
  // found. hits[0] is the best-ranked hit (search returns them ordered), and
  // the chips above seek the same way. Browse mode has no hits -> null -> 0:00.
  const seekTo = hits.length ? hits[0].t_start : null;
  // Bins (2026-12-07): a PLAIN click still opens the clip, exactly as before,
  // and also makes it the one selected card. Ctrl/Cmd-click toggles and
  // Shift-click ranges, and neither opens anything: the modifier is what
  // says "I am choosing cards", the same split a file manager makes.
  card.dataset.videoId = String(video.id);
  card.addEventListener("mousedown", (e) => {
    // Shift-click would otherwise also select the page's text.
    if (e.shiftKey) e.preventDefault();
  });
  card.addEventListener("click", (e) => {
    if (e.shiftKey || e.ctrlKey || e.metaKey) {
      e.preventDefault();
      selectByClick(video.id, e);
      return;
    }
    selectOnly(video.id);
    openDetail(video.id, seekTo, hits);
  });
  wireCardDrag(card, video);
  // Client folders (clientfolders.js) hang their "+" on the card here. A soft
  // hook rather than a hard call so this file still runs standalone if that
  // script is ever not loaded.
  if (typeof cfDecorateCard === "function") cfDecorateCard(card, video);
  return card;
}

/* ---------------------------------------------------------------------- */
/* Detail view                                                            */
/* ---------------------------------------------------------------------- */

function wireDetailView() {
  $("#detail-back").addEventListener("click", () => {
    // The detail view is a history entry of its own, so the in-page button and
    // the browser's Back button must do the same thing - otherwise leaving by
    // one of them leaves a stale entry the other then walks back into.
    if (history.state && history.state.broll) {
      history.back();
    } else {
      closeDetail();
      syncHistory(true);
    }
  });

  const player = $("#player");
  player.addEventListener("timeupdate", updatePlayhead);
  player.addEventListener("loadedmetadata", updatePlayhead);
  // The probed duration_s is sometimes short, which put markers past the right
  // edge of the bar; the real duration only exists once metadata is in, so the
  // markers are laid out again here.
  player.addEventListener("loadedmetadata", renderSeekMarkers);
  player.addEventListener("loadedmetadata", applyPendingSeek);
  wireSeekQueue(player);
  wireSeekbarScrub(player);
  wireDragScrub(player);

  // Explicit modes, not the bare handler: an event object arriving as `mode`
  // would read as junk and be refused by the companion.
  $("#send-resolve-btn").addEventListener("click", () => sendToResolve("append"));
  $("#place-resolve-btn").addEventListener("click", () => sendToResolve("playhead"));

  document.addEventListener("keydown", onKeydown);
}

/* One seek in flight at a time.
 *
 * A drag fires pointermove far faster than the decoder can service seeks, and
 * assigning currentTime on every one makes the picture crawl seconds behind the
 * pointer as the element works through a backlog. Coalescing to "the most
 * recently requested time" instead keeps the scrub live: an intermediate target
 * the user has already dragged past is worthless. */
const seekQueue = { busy: false, pending: null };

function wireSeekQueue(player) {
  player.addEventListener("seeked", () => {
    if (seekQueue.pending != null) {
      const next = seekQueue.pending;
      seekQueue.pending = null;
      player.currentTime = next; // still busy: this is the next seek, not idle
      return;
    }
    seekQueue.busy = false;
  });
  // A new clip: whatever was in flight belongs to the old one.
  player.addEventListener("emptied", () => {
    seekQueue.busy = false;
    seekQueue.pending = null;
  });
}

function requestSeek(player, t) {
  const duration = player.duration || (state.detail && state.detail.video.duration_s) || 0;
  const target = Math.min(duration, Math.max(0, t));
  // Paint from the REQUESTED time, not the element's: the playhead and timecode
  // have to track the pointer even while the decoder is still catching up.
  showSeekTarget(target, duration);
  if (seekQueue.busy) {
    seekQueue.pending = target;
    return;
  }
  // Already there. Assigning anyway is a no-op that some browsers never answer
  // with "seeked", which would leave the queue busy forever and kill scrubbing
  // for the rest of the clip.
  if (target === player.currentTime) return;
  seekQueue.busy = true;
  player.currentTime = target;
}

function showSeekTarget(t, duration) {
  if (!state.detail) return;
  if (duration > 0) {
    $("#seekbar-playhead").style.left = `${Math.min(100, (t / duration) * 100)}%`;
  }
  $("#tc-current").textContent = timecode(t, state.detail.video.fps || 24);
}

/* Press-and-drag on the seekbar.
 *
 * ABSOLUTE, unlike the relative drag on the picture below: the bar IS the
 * timeline, so pressing at a point means "go there" and holding scrubs from
 * there. It replaced a plain click listener, which meant scrubbing along the
 * bar took a row of separate clicks. */
function wireSeekbarScrub(player) {
  const seekbar = $("#seekbar");
  let dragging = false;
  let wasPlaying = false;

  const seekToPointer = (e) => {
    const rect = seekbar.getBoundingClientRect();
    const frac = Math.min(1, Math.max(0, (e.clientX - rect.left) / (rect.width || 1)));
    requestSeek(player, frac * player.duration);
  };

  seekbar.addEventListener("pointerdown", (e) => {
    if (!state.detail || !player.duration || e.button !== 0) return;
    e.preventDefault();
    dragging = true;
    wasPlaying = !player.paused;
    seekbar.setPointerCapture(e.pointerId); // keep scrubbing outside the bar
    // A held shuttle rate would fight the drag for control of currentTime.
    resetShuttle();
    player.pause();
    seekToPointer(e);
  });

  seekbar.addEventListener("pointermove", (e) => {
    if (dragging) seekToPointer(e);
  });

  const end = (e) => {
    if (!dragging) return;
    dragging = false;
    if (seekbar.hasPointerCapture?.(e.pointerId)) seekbar.releasePointerCapture(e.pointerId);
    if (wasPlaying) player.play().catch(() => {});
  };
  seekbar.addEventListener("pointerup", end);
  seekbar.addEventListener("pointercancel", end);
}

// How far the pointer must travel before a press counts as a scrub rather than
// a click. Without it every play/pause click lands a few stray pixels of seek.
const SCRUB_THRESHOLD_PX = 4;

/* Drag anywhere on the video to scrub.
 *
 * RELATIVE, not absolute: the playhead moves by how far you drag, it does not
 * jump to where you pressed. On a seekbar absolute is right -- the bar IS the
 * timeline. On the picture it would mean every click on the image threw the
 * playhead somewhere else before you had moved at all, which makes clicking to
 * pause impossible. Dragging the full width of the player covers the full clip,
 * so the gearing matches the seekbar underneath it.
 */
function wireDragScrub(player) {
  let drag = null;

  player.addEventListener("pointerdown", (e) => {
    if (!state.detail || !player.duration || e.button !== 0) return;
    e.preventDefault();
    drag = {
      x: e.clientX,
      startTime: player.currentTime,
      wasPlaying: !player.paused,
      moved: false,
      width: player.getBoundingClientRect().width || 1,
    };
    player.setPointerCapture(e.pointerId);  // keep scrubbing outside the element
    player.classList.add("scrubbing");
    // A held shuttle rate would fight the drag for control of currentTime.
    resetShuttle();
    player.pause();
  });

  player.addEventListener("pointermove", (e) => {
    if (!drag) return;
    const dx = e.clientX - drag.x;
    if (!drag.moved && Math.abs(dx) < SCRUB_THRESHOLD_PX) return;
    drag.moved = true;
    requestSeek(player, drag.startTime + (dx / drag.width) * player.duration);
  });

  const end = (e) => {
    if (!drag) return;
    const wasDrag = drag.moved;
    const resume = drag.wasPlaying;
    drag = null;
    player.classList.remove("scrubbing");
    if (player.hasPointerCapture?.(e.pointerId)) player.releasePointerCapture(e.pointerId);
    if (!wasDrag) {
      // A clean click: the video has no native controls, so this is the only
      // pointer affordance for play/pause.
      togglePlayPause();
      return;
    }
    if (resume) player.play().catch(() => {});
  };
  player.addEventListener("pointerup", end);
  player.addEventListener("pointercancel", end);
}

async function openDetail(videoId, seekToSeconds, hits) {
  let data;
  try {
    data = await fetchJson(`api/videos/${videoId}`);
  } catch (e) {
    toast(`Could not load video: ${e.message}`, "error");
    return;
  }
  state.detail = data;
  // The hits that brought the editor here, carried in so the seekbar can show
  // WHERE the match was. They belong to the search, not the clip, which is why
  // they are passed rather than fetched.
  state.detailHits = hits || [];
  state.detailSeekTo = seekToSeconds;
  state.gridScrollY = window.scrollY;
  state.inPoint = null;
  state.outPoint = null;
  resetShuttle();
  syncHistory(true);

  // The WHOLE browse layout goes, not just the grid: the folder rail is a
  // full-height sticky column, so leaving it mounted kept a 210px gutter beside
  // the player and left the page scrolled halfway down the results.
  // The terminal look (UI port phase 6) opens the clip BESIDE the grid
  // instead: relayoutDetail keeps the browse layout and moves the detail into
  // it, so the grid keeps its place and its scroll.
  $("#detail-view").classList.remove("hidden");
  if (relayoutDetail()) {
    $("#detail-view").scrollIntoView({ block: "nearest" });
  } else {
    window.scrollTo(0, 0);
  }

  const player = $("#player");
  player.src = `media/proxy/${videoId}.mp4`;
  player.playbackRate = 1;
  player.load();

  renderVideoMeta(data);
  renderSegmentList(data);
  renderTranscriptList(data);
  renderSeekMarkers();
  renderInOutRange();
  $("#tc-in").textContent = "--:--:--:--";
  $("#tc-out").textContent = "--:--:--:--";
  $("#tc-rate").textContent = "1x";
  renderSendButtons();

  // The seek itself is applied by applyPendingSeek off the ONE permanent
  // loadedmetadata handler, from state.detailSeekTo set above -- see there.
}

/** Jump to the timecode of the hit that brought the editor here, once this
 * clip's metadata is in (duration/seekability do not exist before that).
 *
 * Registered once on the persistent #player, not armed per-open with
 * {once:true}: that only detaches after it FIRES, so a clip whose proxy 404s
 * (an un-archived row's /media/proxy has nothing behind it) or that the editor
 * left before metadata arrived kept its listener attached -- and closeDetail's
 * removeAttribute("src") + load() fires `emptied`, never `loadedmetadata`, so
 * nothing cleared it. It then fired against the NEXT clip and silently opened
 * it two minutes in, at a timecode belonging to a different video (BROLL-WEB-4,
 * 2026-08-14). state.detailSeekTo is per-clip, set by openDetail and cleared by
 * closeDetail, so there is no listener state left to leak. */
function applyPendingSeek() {
  if (state.detailSeekTo == null) return;
  $("#player").currentTime = state.detailSeekTo;
  state.detailSeekTo = null;
}

function closeDetail() {
  const player = $("#player");
  player.pause();
  player.removeAttribute("src");
  player.load();
  state.detail = null;
  state.detailHits = [];
  state.detailSeekTo = null;
  resetShuttle();
  const beside = detailIsBeside();
  $("#detail-view").classList.add("hidden");
  relayoutDetail();
  renderSendButtons();
  // Back to the row of results the clip was opened from, not to the top of a
  // freshly re-shown grid. Beside the grid nothing moved, so nothing scrolls.
  if (!beside) window.scrollTo(0, state.gridScrollY || 0);
}

/** Where the clip detail sits (UI port phase 6, 2026-09-25). Classic: the
 * detail REPLACES the browse layout, which is hidden while a clip is open.
 * Terminal (html.cc): the detail sits BESIDE the grid, inside #browse-layout
 * (.cc-with-detail), and the grid stays. Called on open, on close, and when
 * the look changes under an open clip (syncDashboardLook: a deep link opens
 * a clip before the topbar's marker has settled the look). Returns true when
 * the detail is open beside the grid. */
function detailIsBeside() {
  const layout = document.getElementById("browse-layout");
  return !!(layout && layout.classList.contains("cc-with-detail"));
}

function relayoutDetail() {
  const layout = document.getElementById("browse-layout");
  const detail = document.getElementById("detail-view");
  if (!layout || !detail) return false;
  const open = !!state.detail && !detail.classList.contains("hidden");
  const beside = open && document.documentElement.classList.contains("cc");
  if (beside) {
    if (detail.parentNode !== layout) layout.appendChild(detail);
    layout.classList.add("cc-with-detail");
    layout.classList.remove("hidden");
  } else {
    // Home again, straight after the browse layout, whatever the look.
    if (detail.parentNode === layout) layout.after(detail);
    layout.classList.remove("cc-with-detail");
    layout.classList.toggle("hidden", open);
  }
  const back = document.getElementById("detail-back");
  if (back) back.textContent = beside ? "close this clip" : "← back to results";
  return beside;
}

/** A piece of metadata you can click to search by it. Kept to <button> rather
 * than <a href>: every one of these is an in-page state change, and an anchor
 * would need its own href kept in step with currentHash() for no gain. */
function metaLink(text, onClick, extraClass) {
  const node = el("button", {
    className: `meta-link${extraClass ? " " + extraClass : ""}`,
    text,
    attrs: { type: "button" },
  });
  node.addEventListener("click", (e) => {
    e.preventDefault();
    e.stopPropagation();
    onClick();
  });
  return node;
}

/** Leave the detail view and run `mutate`'s search. PUSHes, so Back returns to
 * the clip you clicked out of rather than to whatever preceded it. */
function jumpToSearch(mutate) {
  closeDetail();
  state.offset = 0;
  mutate();
  syncCategorySelect();
  renderFolderTree();
  syncHistory(true);
  runSearch();
}

function renderVideoMeta(data) {
  const { video, themes, quality_flags } = data;
  const meta = $("#video-meta");
  meta.innerHTML = "";
  meta.appendChild(el("div", { className: "title", text: basename(video.rel_path) }));

  // The path, one clickable crumb per level. The share is a crumb too (the
  // whole share is a folder), and the filename is NOT -- it is the clip you
  // are already looking at. Every intermediate directory is selectable, so
  // ff4 / Erosion / Interviewees / Lin Tsung-yi / B-roll is five destinations,
  // not one.
  const parts = video.rel_path.split("/");
  const dirs = parts.slice(0, -1);
  const pathLine = el("div", { className: "meta-path" });
  pathLine.appendChild(
    metaLink(video.share, () =>
      jumpToSearch(() => {
        state.path = `${video.share}::`;
        state.bin = null;
        state.q = "";
        $("#q-input").value = "";
      })
    )
  );
  dirs.forEach((name, i) => {
    pathLine.appendChild(el("span", { className: "meta-sep", text: "/" }));
    const prefix = dirs.slice(0, i + 1).join("/");
    pathLine.appendChild(
      metaLink(name, () =>
        jumpToSearch(() => {
          state.path = `${video.share}::${prefix}`;
          state.bin = null;
          state.q = "";
          $("#q-input").value = "";
        })
      )
    );
  });
  pathLine.appendChild(el("span", { className: "meta-sep", text: "/" }));
  pathLine.appendChild(el("span", { text: basename(video.rel_path) }));
  pathLine.appendChild(
    el("span", {
      text: ` - ${formatDuration(video.duration_s)} @ ${video.fps || "?"}fps`,
    })
  );
  meta.appendChild(pathLine);

  const category = video.category || video.category_hint || "";
  const catLine = el("div", { text: "category: " });
  if (category) {
    catLine.appendChild(
      metaLink(category, () =>
        jumpToSearch(() => {
          state.path = "";
          state.collection = "";
          state.bin = null;
          state.category = category;
          // Clear the query like the path and theme closures above do
          // (BROLL-12, 2026-08-11): "show me this category" carrying the
          // previous search term silently intersects the two and shows a
          // near-empty grid with nothing on screen saying why.
          state.q = "";
          $("#q-input").value = "";
        })
      )
    );
  } else {
    catLine.appendChild(el("span", { text: "none" }));
  }
  meta.appendChild(catLine);

  if (themes && themes.length) {
    // A theme is not a filter the API has -- it is a phrase the model wrote
    // about the footage -- so clicking one searches FOR it rather than
    // filtering BY it. Quoted, because a two-word theme searched loose
    // ("wind farm") is a different question from the theme itself.
    const themeLine = el("div", { text: "themes: " });
    themes.forEach((theme, i) => {
      if (i) themeLine.appendChild(el("span", { text: ", " }));
      themeLine.appendChild(
        metaLink(theme, () =>
          jumpToSearch(() => {
            state.path = "";
            state.q = `"${theme}"`;
            $("#q-input").value = `"${theme}"`;
          })
        )
      );
    });
    meta.appendChild(themeLine);
  }
  if (quality_flags && quality_flags.length) {
    meta.appendChild(el("div", { text: `flags: ${quality_flags.join(", ")}`, className: "muted" }));
  }
}

/** The label the folder tree shows for a slug, or the slug itself if the tree
 * has not loaded (or the slug came from a category crumb the tree omits --
 * folders with no videos in a root are not rendered). */
function treeLabel(slug) {
  const walk = (nodes) => {
    for (const n of nodes) {
      if (n.slug === slug) return n.label;
      const hit = walk(n.children || []);
      if (hit) return hit;
    }
    return null;
  };
  for (const root of state.tree) {
    const hit = walk(root.groups || []);
    if (hit) return hit;
  }
  return slug;
}

/** The line above the grid. It has to name the folder filter as well as the
 * query: a path crumb click can leave the grid showing a subset with an empty
 * search box, and "browsing all videos" over 40 results of 5000 is a lie.
 *
 * `category`/`collection` belong here for the same reason `path` does
 * (BROLL-11, 2026-08-11): clicking a category crumb in the detail panel
 * filters the grid, activates no tree node (the crumb's slug need not be a
 * rendered folder) and used to leave the line reading "browsing all videos". */
function renderResultsMeta() {
  const node = $("#results-meta");
  node.innerHTML = "";
  const bits = [];
  if (state.q) bits.push(`search: "${state.q}"`);
  if (state.collection || state.category) {
    const root = state.tree.find((r) => r.collection === state.collection);
    const names = [];
    if (state.collection) names.push(root ? root.label : state.collection);
    if (state.category) names.push(treeLabel(state.category));
    bits.push(`folder: ${names.join(" / ")}`);
  }
  if (state.path) {
    const [share, prefix] = state.path.split("::");
    bits.push(`folder: ${prefix ? `${share}/${prefix}` : share}`);
  }
  if (state.bin != null) bits.push(`bin: ${binPathLabel(state.bin)}`);
  node.appendChild(el("span", { text: bits.length ? bits.join("  ·  ") : "browsing all videos" }));
  if (state.bin != null) {
    node.appendChild(
      metaLink("leave bin", () => jumpToSearch(() => { state.bin = null; }), "meta-clear")
    );
    if (!state.q) {
      node.appendChild(el("span", {
        className: "meta-hint muted",
        text: "drag cards to reorder; Delete takes the selected clips out of this bin",
      }));
    }
  }
  if (state.path) {
    node.appendChild(
      metaLink("clear folder", () => jumpToSearch(() => { state.path = ""; }), "meta-clear")
    );
  }
}

function renderSegmentList(data) {
  const { video, segments } = data;
  const list = $("#segment-list");
  list.innerHTML = "";
  for (const seg of segments) {
    const item = el("div", { className: "segment-item" });
    item.appendChild(
      el("div", {
        className: "seg-tc mono",
        text: `${timecode(seg.t_start, video.fps || 24)} – ${timecode(seg.t_end, video.fps || 24)}`,
      })
    );
    item.appendChild(el("div", { className: "seg-desc", text: seg.description }));
    if (seg.onscreen_text) {
      // .text (textContent) escapes automatically, same as seg-desc above --
      // onscreen_text/onscreen_text_en are arbitrary text read off screen by
      // the model, never trusted as markup.
      item.appendChild(
        el("div", { className: "seg-onscreen", text: `“${seg.onscreen_text}”` })
      );
      if (seg.onscreen_text_en) {
        item.appendChild(
          el("div", { className: "seg-onscreen-en", text: seg.onscreen_text_en })
        );
      }
    }
    item.addEventListener("click", () => {
      const player = $("#player");
      player.currentTime = seg.t_start;
      player.play().catch(() => {});
    });
    list.appendChild(item);
  }
}

/** Transcript cues (spoken word -- transcript_segments, distinct from the
 * visual segments list above it) in their own list, distinct style (see
 * .transcript-list in style.css), each clickable to seek the player like a
 * segment item. */
function renderTranscriptList(data) {
  const { video, transcript } = data;
  const section = $("#transcript-section");
  const list = $("#transcript-list");
  list.innerHTML = "";

  if (!transcript || !transcript.length) {
    section.classList.add("hidden");
    return;
  }
  section.classList.remove("hidden");

  for (const cue of transcript) {
    const item = el("div", { className: "segment-item" });
    item.appendChild(
      el("div", {
        className: "seg-tc mono",
        text: `${timecode(cue.t_start, video.fps || 24)} – ${timecode(cue.t_end, video.fps || 24)}`,
      })
    );
    // .text (textContent) escapes automatically -- transcript text is a
    // local whisper transcription, never trusted as markup (same rule as
    // onscreen_text/onscreen_text_en above).
    item.appendChild(el("div", { className: "seg-desc", text: cue.text }));
    item.addEventListener("click", () => {
      const player = $("#player");
      player.currentTime = cue.t_start;
      player.play().catch(() => {});
    });
    list.appendChild(item);
  }
}

/* Two layers on one bar: amber bands for the search hits that brought the
 * editor to this clip (so the matched moments are visible before a frame
 * plays), then the green ticks for the model's visual segment boundaries.
 *
 * Duration comes from the loaded media FIRST. The probed duration_s is
 * sometimes short (VFR sources, truncated recordings) and dividing by it drove
 * markers off the right-hand end of the bar - the cause of the stray green
 * ticks past the edge. Reads state rather than taking the payload so the
 * loadedmetadata re-render has something to re-render from. */
function renderSeekMarkers() {
  const markersEl = $("#seekbar-markers");
  markersEl.innerHTML = "";
  if (!state.detail) return;
  const { video, segments } = state.detail;
  const duration = $("#player").duration || video.duration_s || 0;
  if (!duration) return;

  for (const hit of state.detailHits || []) {
    if (hit.t_start == null || hit.t_start > duration) continue;
    const end = Math.min(hit.t_end != null ? hit.t_end : hit.t_start + 1, duration);
    const band = el("div", { className: "seekbar-hit" });
    band.style.left = `${(hit.t_start / duration) * 100}%`;
    // A floor on the width: a one-second hit in a thirteen-minute clip is
    // otherwise a band too thin to see, let alone aim at.
    band.style.width = `${Math.max(0.5, ((end - hit.t_start) / duration) * 100)}%`;
    markersEl.appendChild(band);
  }

  for (const seg of segments) {
    if (seg.t_start > duration) continue;
    const marker = el("div", { className: "seekbar-marker" });
    marker.style.left = `${Math.min(100, (seg.t_start / duration) * 100)}%`;
    markersEl.appendChild(marker);
  }
}

function updatePlayhead() {
  const player = $("#player");
  if (!state.detail) return;
  const duration = player.duration || state.detail.video.duration_s || 0;
  if (duration > 0) {
    $("#seekbar-playhead").style.left =
      `${Math.min(100, (player.currentTime / duration) * 100)}%`;
  }
  $("#tc-current").textContent = timecode(player.currentTime, state.detail.video.fps || 24);
}

function renderInOutRange() {
  const rangeEl = $("#seekbar-range");
  // Same duration fallback as the markers and the playhead: all three have to
  // agree or the in/out shading drifts against the ticks it brackets.
  const duration = state.detail
    ? $("#player").duration || state.detail.video.duration_s || 0
    : 0;

  // Each flag drops the moment ITS key lands - the shaded range still needs
  // both ends, but "did my I register?" must be answerable immediately.
  const place = (el, seconds) => {
    if (seconds == null || !duration) {
      el.style.display = "none";
      return;
    }
    el.style.display = "block";
    el.style.left = `${Math.min(100, (seconds / duration) * 100)}%`;
  };
  place($("#seekbar-in"), state.inPoint);
  place($("#seekbar-out"), state.outPoint);

  if (state.inPoint == null || state.outPoint == null || !duration) {
    rangeEl.style.display = "none";
    return;
  }
  const lo = Math.min(state.inPoint, state.outPoint);
  const hi = Math.max(state.inPoint, state.outPoint);
  rangeEl.style.display = "block";
  rangeEl.style.left = `${(lo / duration) * 100}%`;
  rangeEl.style.width = `${((hi - lo) / duration) * 100}%`;
}

/* ---------------------------------------------------------------------- */
/* Keyboard transport: space/K play-pause, J/L shuttle, arrows +-1 frame,  */
/* I/O in/out points, Enter send to Resolve.                              */
/* ---------------------------------------------------------------------- */

function onKeydown(e) {
  if (!state.detail) return;
  // Don't hijack typing in the search box etc.
  const tag = (e.target && e.target.tagName) || "";
  if (tag === "INPUT" || tag === "SELECT" || tag === "TEXTAREA") return;
  // ui-broll-web-3 (2026-09-25): the transport keys belong to the clip, not
  // to whatever sits over it. With the client-folder, ingest or settings
  // drawer open (or focus inside one, or in the card popover) every key is
  // the drawer's: Enter used to preventDefault a focused "Save details" /
  // "Copy" / "Run" and append the clip to the live Resolve timeline instead.
  if (hotkeysYieldToOverlay(e.target)) return;
  // And a focused control in the detail view itself keeps Enter: it presses
  // the button (or follows the link) as it does everywhere else on the page.
  // Space deliberately stays play/pause: focus sits on whatever button the
  // editor last CLICKED (send, set in), and Space re-pressing that one would
  // be a second append to the timeline where they meant "play".
  // Shift+Enter stays "insert at playhead": no control here uses it.
  if (e.key === "Enter" && !e.shiftKey && isActivatable(e.target)) return;

  const player = $("#player");
  const fps = state.detail.video.fps || 24;

  switch (e.key) {
    case " ":
    case "k":
    case "K":
      e.preventDefault();
      togglePlayPause();
      break;
    case "j":
    case "J":
      e.preventDefault();
      shuttle(-1);
      break;
    case "l":
    case "L":
      e.preventDefault();
      shuttle(1);
      break;
    case "ArrowLeft":
      e.preventDefault();
      resetShuttle();
      player.pause();
      player.currentTime = Math.max(0, player.currentTime - 1 / fps);
      break;
    case "ArrowRight":
      e.preventDefault();
      resetShuttle();
      player.pause();
      player.currentTime = Math.min(player.duration || Infinity, player.currentTime + 1 / fps);
      break;
    case "i":
    case "I":
      e.preventDefault();
      state.inPoint = player.currentTime;
      $("#tc-in").textContent = timecode(state.inPoint, fps);
      renderInOutRange();
      break;
    case "o":
    case "O":
      e.preventDefault();
      state.outPoint = player.currentTime;
      $("#tc-out").textContent = timecode(state.outPoint, fps);
      renderInOutRange();
      break;
    case "Enter":
      e.preventDefault();
      sendToResolve(e.shiftKey ? "playhead" : "append");
      break;
    default:
      break;
  }
}

// The drawers that open over the detail view, and the card popover. A drawer
// is open when it lacks `hidden` (cfOpen / ingestOpen / openSettings all
// toggle that class), and a target inside any of them is the drawer's.
const HOTKEY_OVERLAYS = ["#cf-panel", "#ingest-panel", "#settings-panel", "#cf-popover"];

function hotkeysYieldToOverlay(target) {
  for (const sel of HOTKEY_OVERLAYS) {
    const node = document.querySelector(sel);
    if (!node) continue;
    if (!node.classList.contains("hidden")) return true;
    if (target && typeof target.closest === "function" && target.closest(sel)) return true;
  }
  return false;
}

function isActivatable(target) {
  if (!target || typeof target.closest !== "function") return false;
  if (target.isContentEditable) return true;
  return !!target.closest("button, a[href], summary, [role=button], [role=menuitem], [role=menuitemcheckbox]");
}

function togglePlayPause() {
  const player = $("#player");
  resetShuttle();
  if (player.paused) player.play().catch(() => {});
  else player.pause();
}

/** J/L shuttle: L steps forward through increasing playback rates
 * (1x, 2x, 4x, 8x); J does the same in reverse. Since <video> playbackRate
 * can't go negative in browsers, reverse shuttle is simulated by stepping
 * currentTime backwards on a timer. */
function shuttle(dir) {
  const player = $("#player");
  if (state.shuttleDir === dir) {
    state.shuttleRateIdx = Math.min(SHUTTLE_RATES.length - 1, state.shuttleRateIdx + 1);
  } else {
    state.shuttleDir = dir;
    state.shuttleRateIdx = 0;
  }
  const rate = SHUTTLE_RATES[state.shuttleRateIdx];
  $("#tc-rate").textContent = `${dir < 0 ? "-" : ""}${rate}x`;

  if (dir > 0) {
    stopShuttleTimer();
    player.playbackRate = rate;
    player.play().catch(() => {});
  } else {
    player.pause();
    player.playbackRate = 1;
    startReverseShuttle(rate);
  }
}

function startReverseShuttle(rate) {
  const player = $("#player");
  stopShuttleTimer();
  const stepMs = 50;
  state.shuttleTimer = setInterval(() => {
    player.currentTime = Math.max(0, player.currentTime - (rate * stepMs) / 1000);
    if (player.currentTime <= 0) resetShuttle();
  }, stepMs);
}

function stopShuttleTimer() {
  if (state.shuttleTimer) {
    clearInterval(state.shuttleTimer);
    state.shuttleTimer = null;
  }
}

function resetShuttle() {
  stopShuttleTimer();
  state.shuttleDir = 0;
  state.shuttleRateIdx = 0;
  const player = $("#player");
  if (player) player.playbackRate = 1;
  const rateEl = $("#tc-rate");
  if (rateEl) rateEl.textContent = "1x";
}

/* ---------------------------------------------------------------------- */
/* Send to Resolve                                                        */
/* ---------------------------------------------------------------------- */

/* One send in flight at a time: while a clip is still syncing down from the
 * NAS this loop re-POSTs the same /insert body every 1.5s (the companion
 * joins the running download and answers with progress), and both the click
 * handler and the Enter shortcut land here. */
let sendInFlight = false;

/* ui-broll-web-6 (2026-09-25): the send loop can run for minutes (a sync
 * down, then a queue wait) and the transport buttons are shared by every
 * clip, so the loop used to paint "SYNCING 40%" onto whichever clip the
 * editor had opened since, hold its buttons dead with no reason given, and
 * finish with a bare "Sent to Resolve" while clip B was on screen although
 * clip A went into the timeline. The loop still runs to the end (the
 * companion joins a download, and abandoning the poll would leave the insert
 * unannounced); what changes is that the buttons and the toasts say WHICH
 * clip is in flight. sendClip is that clip, or null. */
let sendClip = null;
let sendOriginalLabels = null;

function sendShowingInFlightClip() {
  return !!(sendClip && state.detail && state.detail.video && state.detail.video.id === sendClip.id);
}

/** A toast about the send, named when the editor is no longer looking at it. */
function sendClipMessage(message) {
  if (!sendClip || sendShowingInFlightClip()) return message;
  return `"${sendClip.name}": ${message}`;
}

function renderSendButtons() {
  const send = $("#send-resolve-btn");
  const place = $("#place-resolve-btn");
  if (!send || !place) return;
  if (!sendOriginalLabels) sendOriginalLabels = { send: send.innerHTML, place: place.innerHTML };
  send.innerHTML = sendOriginalLabels.send;
  place.innerHTML = sendOriginalLabels.place;
  if (!sendClip) {
    send.disabled = false;
    place.disabled = false;
    send.removeAttribute("title");
    place.removeAttribute("title");
    return;
  }
  // "One send in flight" is per companion, not per button or per clip.
  send.disabled = true;
  place.disabled = true;
  if (sendShowingInFlightClip()) {
    const active = sendClip.mode === "playhead" ? place : send;
    if (sendClip.label) active.textContent = sendClip.label;
    send.removeAttribute("title");
    place.removeAttribute("title");
  } else {
    const why = `Still sending "${sendClip.name}" to Resolve. This clip can go when that one has finished.`;
    send.title = why;
    place.title = why;
  }
}

function syncProgressLabel(progress) {
  if (progress && typeof progress.percent === "number") {
    return `SYNCING ${progress.percent}%`;
  }
  return "SYNCING…";
}

async function sendToResolve(mode = "append") {
  if (!state.detail) return;
  if (sendInFlight) {
    if (sendClip && !sendShowingInFlightClip()) {
      toast(`Still sending "${sendClip.name}" to Resolve. Send this clip when that one has finished.`, "warn");
    }
    return;
  }
  const { video } = state.detail;
  const fps = video.fps || 24;

  if (state.inPoint == null || state.outPoint == null) {
    toast("Set both an in point (I) and an out point (O) first.", "error");
    return;
  }
  const inSeconds = Math.min(state.inPoint, state.outPoint);
  const outSeconds = Math.max(state.inPoint, state.outPoint);
  const inFrame = Math.round(inSeconds * fps);
  const outFrame = Math.round(outSeconds * fps);
  if (outFrame <= inFrame) {
    toast("Out point must be after in point.", "error");
    return;
  }

  const payload = {
    // insert_* is the clip's ARCHIVE identity (share "broll" + top-slot
    // path), which every companion can mount and fetch; the bare
    // share/rel_path is the ingest identity, which only machines with a
    // hand-written mount for that share can translate (the base rig
    // resolved ff3 to Z:\ and inserted from outside the tree, 2026-08-12).
    // The fallback keeps un-archived clips inserting exactly as before.
    share: video.insert_share || video.share,
    rel_path: video.insert_rel_path || video.rel_path,
    in_frame: inFrame,
    out_frame: outFrame,
    fps: fps,
    mode: mode,
    // The proxy-tiers object (plan §5, audit F2): the companion never fetches
    // the detail API, so the page is the only thing that can carry which file
    // is the original, which is the preview, whether an editing proxy exists
    // and the clip's geometry. undefined when this dashboard is older than the
    // field, which is exactly what a companion that has never seen it expects
    // - it falls back to the stem convention and behaves as it does today.
    insert: video.insert || undefined,
  };

  // The active button carries the SYNCING label; both are disabled, because
  // "one send in flight" is per companion, not per button.
  sendInFlight = true;
  sendClip = { id: video.id, name: basename(video.rel_path), mode, label: null };
  renderSendButtons();
  let announcedSync = false;
  let announcedBusy = false;
  // A cap on the QUEUE wait only (CMEDIA-7): waiting for another download's
  // slot is worth minutes, and a wait with no end is the shape of the bug
  // above it. The sync poll's own dead end is BROLL-17.
  const busyUntil = Date.now() + 15 * 60 * 1000;
  try {
    for (;;) {
      let res;
      try {
        res = await fetch(`${COMPANION_URL}/insert`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
      } catch (e) {
        // A rejected fetch is NOT proof the companion is down: Chrome's
        // local-network permission can block a plain-HTTP dashboard origin
        // from reaching 127.0.0.1 with the identical error (seen live
        // 2026-08-12 -- the companion was healthy the whole time). Opening
        // /status directly in a tab is never gated, so it disambiguates.
        toast(sendClipMessage(
          "Couldn't reach the CC Sync tray. It may not be running, or your " +
          "browser blocked the connection (look for a “local network” " +
          "permission prompt, or allow it in site settings). Self-test: open " +
          "http://127.0.0.1:8899/status - if that shows ok:true, it's the " +
          "browser, not the CC Sync tray. Downloads are in Settings."),
          "error"
        );
        return;
      }

      let body = null;
      try {
        body = await res.json();
      } catch (e) {
        body = null;
      }

      if (res.ok && body && body.state === "downloading") {
        if (!announcedSync) {
          announcedSync = true;
          toast(sendClipMessage("Clip isn't on this computer yet: syncing it down, then inserting."), "");
        }
        sendClip.label = syncProgressLabel(body.progress);
        renderSendButtons();
        await new Promise((r) => setTimeout(r, 1500));
        continue;
      }

      // CMEDIA-7 (2026-09-04): this machine's download cap is a QUEUE, not a
      // refusal. The companion's own comment said "the web UI re-POSTs every
      // 1.5 s anyway, so busy IS the retry mechanism" - and this loop only
      // ever polled on `downloading`, so a red toast was the whole answer and
      // the editor had to remember to come back in an hour. Both shapes are
      // accepted: `{ok: true, state: "busy", retry_after}` from companion
      // 0.9.67+, and the older `{ok: false}` whose message is the only way to
      // tell it from a real failure.
      const busyNow = res.ok && body && body.state === "busy";
      const busyOld = !!(body && body.ok === false && body.message &&
                         /already downloading/i.test(body.message));
      if (busyNow || busyOld) {
        if (Date.now() > busyUntil) {
          toast(sendClipMessage("This computer has been busy with other downloads for a while. " +
                "Try again when they have finished."), "warn");
          return;
        }
        if (!announcedBusy) {
          announcedBusy = true;
          toast(sendClipMessage("Waiting for this computer's other downloads to finish."), "");
        }
        sendClip.label = "WAITING…";
        renderSendButtons();
        const wait = Math.max(1, Number(body && body.retry_after) || 1.5);
        await new Promise((r) => setTimeout(r, wait * 1000));
        continue;
      }

      if (!res.ok || !body || body.ok === false) {
        let message = (body && body.message) || `The CC Sync tray returned HTTP ${res.status}`;
        // Fleet companions built before Place at Playhead existed (0.6.x-0.7.x)
        // answer an unknown mode with a bare "not implemented yet" -- true, but
        // it names no action. Newer builds refuse junk modes with their own
        // "needs an update" text, so only the legacy string is rewritten.
        if (mode === "playhead" && /not implemented yet/.test(message)) {
          message =
            "This CC Sync tray build predates Place at Playhead. Take the " +
            "update your tray offers, or use Append.";
        }
        toast(sendClipMessage(message), "error");
        return;
      }

      toast(sendClipMessage(body.message || "Sent to Resolve."), "success");
      return;
    }
  } finally {
    sendInFlight = false;
    sendClip = null;
    renderSendButtons();
  }
}

/* ---------------------------------------------------------------------- */
/* Settings panel                                                        */
/* ---------------------------------------------------------------------- */

function wireSettingsPanel() {
  $("#settings-btn").addEventListener("click", openSettings);
  $("#settings-close").addEventListener("click", closeSettings);
  $("#companion-recheck").addEventListener("click", checkCompanionStatus);
}

async function openSettings() {
  $("#settings-panel").classList.remove("hidden");
  await loadShares();
  checkCompanionStatus();
}

function closeSettings() {
  $("#settings-panel").classList.add("hidden");
}

async function loadShares() {
  const list = $("#shares-list");
  list.innerHTML = "";
  let shares;
  try {
    shares = await fetchJson("api/shares");
  } catch (e) {
    list.appendChild(el("div", { className: "muted small", text: "failed to load shares" }));
    return;
  }
  if (!shares.length) {
    list.appendChild(el("div", { className: "muted small", text: "no shares configured" }));
    return;
  }
  for (const s of shares) {
    const row = el("div", { className: "share-row" });
    row.innerHTML = `<span class="share-name mono">${escapeHtml(s.share)}</span> - <span class="share-desc">${escapeHtml(s.description)}</span>`;
    list.appendChild(row);
  }
}

async function checkCompanionStatus() {
  const dot = $("#companion-dot");
  const text = $("#companion-text");
  dot.className = "status-dot status-unknown";
  text.textContent = "checking…";
  try {
    const status = await fetchJson(`${COMPANION_URL}/status`);
    dot.className = `status-dot ${status.ok ? "status-ok" : "status-bad"}`;
    text.textContent = status.ok
      ? `connected (Resolve: ${status.resolve_connected ? "yes" : "no"}, v${status.version})`
      : "the CC Sync tray reports a problem";
  } catch (e) {
    dot.className = "status-dot status-bad";
    // Same caveat as the insert path: a blocked fetch (Chrome local-network
    // permission on an http:// dashboard origin) looks identical to a
    // stopped companion from here.
    text.textContent =
      "not reachable: the CC Sync tray is not running, or the browser blocked " +
      "local connections (self-test: open http://127.0.0.1:8899/status)";
  }
}
