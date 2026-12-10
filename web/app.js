/* Keepstack single-page client. Vanilla JS, no build step. */
const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => [...r.querySelectorAll(s)];

// One page of the library grid. The offset is derived from the page number, so
// there is exactly one place where "which rows are on screen" is decided.
const PAGE_SIZE = 12;

const state = {
  token: localStorage.getItem("keepstack_token"), user: null,
  q: "", media: null, collection: null,
  includeTags: [], excludeTags: [],   // tag names, already appended as repeated params
  sort: "newest", page: 1,
};

// ---------- API helper ----------
// Requests are cancellable per key: starting a new library request aborts the
// previous one, so a slow response describing an older set of conditions can
// never repaint the grid after a newer one has. Cancellation lives here rather
// than at each call site — one implementation, one place to get it right.
const inflight = new Map();

async function api(path, opts = {}) {
  const { cancel, ...rest } = opts;
  const headers = rest.headers || {};
  if (state.token) headers["Authorization"] = "Bearer " + state.token;
  if (rest.json) {
    headers["Content-Type"] = "application/json";
    rest.body = JSON.stringify(rest.json);
    // A JSON body makes this a write, and fetch refuses a body on GET/HEAD.
    // Every caller that sends one is a POST unless it says otherwise.
    rest.method = rest.method || "POST";
  }

  let controller = null;
  if (cancel) {
    inflight.get(cancel)?.abort();
    controller = new AbortController();
    inflight.set(cancel, controller);
    rest.signal = controller.signal;
  }
  try {
    const res = await fetch(path, { ...rest, headers });
    if (res.status === 401) { logout(); throw new Error("unauthorised"); }
    if (!res.ok) { const t = await res.text(); throw new Error(t || res.statusText); }
    return res.headers.get("content-type")?.includes("json") ? res.json() : res;
  } finally {
    if (controller && inflight.get(cancel) === controller) inflight.delete(cancel);
  }
}


function toast(msg, kind = "ok") {
  const t = $("#toast"); t.textContent = msg; t.className = "toast " + kind;
  setTimeout(() => t.classList.add("hidden"), 2600);
}
const fmtBytes = (b) => { if (!b) return "0 B"; const u = ["B","KB","MB","GB","TB"]; const i = Math.floor(Math.log(b)/Math.log(1024)); return (b/Math.pow(1024,i)).toFixed(i?1:0)+" "+u[i]; };
const esc = (s) => (s ?? "").toString().replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));

// ---------- auth ----------
$("#login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const r = await api("/api/auth/login", { json: { username: $("#login-user").value, password: $("#login-pass").value } });
    state.token = r.token; localStorage.setItem("keepstack_token", r.token);
    state.user = r.user; enterApp();
  } catch { $("#login-error").textContent = "Invalid credentials"; $("#login-error").classList.remove("hidden"); }
});
$("#btn-logout").addEventListener("click", logout);
function logout() { localStorage.removeItem("keepstack_token"); state.token = null; state.user = null;
  $("#app").classList.add("hidden"); $("#login").classList.remove("hidden"); }

function enterApp() {
  $("#login").classList.add("hidden"); $("#app").classList.remove("hidden");
  $("#user-label").textContent = `${state.user.username} (${state.user.role})`;
  const isAdmin = state.user.role === "admin";
  $$(".admin-only").forEach(el => el.classList.toggle("hidden", !isAdmin));
  loadSidebarCollections();
  loadTagVocabulary();   // only the manual tag box needs it; it handles its own failure
  loadLibrary();
}

// ---------- navigation ----------
$$(".nav-item").forEach(btn => btn.addEventListener("click", () => {
  $$(".nav-item").forEach(b => b.classList.remove("active")); btn.classList.add("active");
  const view = btn.dataset.view;
  $$(".view").forEach(v => v.classList.add("hidden"));
  $("#view-" + (view === "library" ? "library" : view)).classList.remove("hidden");
  if (view === "library") loadLibrary();
  if (view === "collections") loadCollections();
  if (view === "dashboard") loadDashboard();
  if (view === "users") loadUsers();
  if (view === "audit") loadAudit();
}));

// ---------- library / search ----------
let searchTimer;
$("#search").addEventListener("input", (e) => {
  state.q = e.target.value;
  clearTimeout(searchTimer);
  searchTimer = setTimeout(applyConditions, 250);
});
$("#sort").addEventListener("change", (e) => { state.sort = e.target.value; applyConditions(); });
$("#collection-filter").addEventListener("change", (e) => {
  state.collection = e.target.value || null;
  applyConditions();
});
$("#page-prev").addEventListener("click", () => {
  if (state.page > 1) { state.page -= 1; loadLibrary(); }
});
$("#page-next").addEventListener("click", () => { state.page += 1; loadLibrary(); });
$("#btn-export").addEventListener("click", exportCsv);

// Any condition change starts over at page one: page 4 of the previous result
// set says nothing about the new one.
function applyConditions() { state.page = 1; loadLibrary(); }

// ---------- conditions (chips) ----------
// Every condition in force is visible and individually removable, so the
// sidebar's toggles never have to be the only way back out of a filter.
$("#conditions").addEventListener("click", (e) => {
  const target = e.target.closest("[data-remove]");
  if (!target) return;
  if (target.dataset.remove === "all") clearConditions();
  else removeCondition(target.dataset.remove, target.dataset.value);
  applyConditions();
});

function clearConditions() {
  state.q = ""; $("#search").value = "";
  state.media = null; state.collection = null;
  state.includeTags = []; state.excludeTags = [];
  state.sort = "newest"; $("#sort").value = "newest";
  state.page = 1;
  // A stale "tag does not exist" message would otherwise outlive the
  // conditions that provoked it.
  tagInputError("");
}

function removeCondition(kind, value) {
  if (kind === "q") { state.q = ""; $("#search").value = ""; }
  else if (kind === "media") state.media = null;
  else if (kind === "collection") state.collection = null;
  else if (kind === "include") state.includeTags = state.includeTags.filter(n => n !== value);
  else if (kind === "exclude") state.excludeTags = state.excludeTags.filter(n => n !== value);
}

function conditionChip(kind, value, label, cls = "") {
  return `<button class="chip ${cls}" data-remove="${kind}" data-value="${esc(value)}"
    title="Remove this condition">${esc(label)}<span class="x">&times;</span></button>`;
}

function collectionLabel() {
  const select = $("#collection-filter");
  const option = select && [...select.options].find(o => o.value === String(state.collection));
  return option ? option.textContent : "collection";
}

function renderConditions() {
  const chips = [];
  if (state.q) chips.push(conditionChip("q", "", `“${state.q}”`));
  if (state.collection) chips.push(conditionChip("collection", "", collectionLabel()));
  state.includeTags.forEach(name => chips.push(conditionChip("include", name, "#" + name, "include")));
  state.excludeTags.forEach(name => chips.push(conditionChip("exclude", name, "−" + name, "exclude")));
  if (state.media) chips.push(conditionChip("media", "", state.media));
  const box = $("#conditions");
  box.classList.toggle("hidden", chips.length === 0);
  box.innerHTML = chips.join("") +
    (chips.length ? '<button class="chip chip-clear" data-remove="all">Clear all</button>' : "");
  // Keep the sidebar controls showing the same state the chips do.
  const select = $("#collection-filter");
  if (select && select.value !== (state.collection || "")) select.value = state.collection || "";
}

// ---------- tag vocabulary ----------
// The facet list is only the top 25, so it cannot answer "does this tag
// exist?". The full vocabulary comes from /api/tags and is the gate for the
// manual input box: a typo must be reported, not silently return zero rows.
// When that request fails the gate is simply unknown, so the box is disabled
// with an explanation — answering "does not exist" for a tag that does exist
// would be a lie the user cannot tell apart from a typo.
let knownTags = new Set();
let tagVocabularyReady = false;

function tagInputError(message) {
  const box = $("#tag-input-error");
  box.textContent = message;
  box.classList.toggle("hidden", !message);
}

async function loadTagVocabulary() {
  const input = $("#tag-input");
  const recovering = !tagVocabularyReady;
  try {
    const data = await api("/api/tags");
    knownTags = new Set(data.tags.map(t => t.name));
    tagVocabularyReady = true;
    input.disabled = false;
    // The "unavailable" notice no longer holds; leave a "does not exist"
    // message alone — that one is about what the user typed.
    if (recovering) tagInputError("");
  } catch {
    tagVocabularyReady = false;
    input.disabled = true;
    input.value = "";
    tagInputError("Tag list is unavailable — use the + / − buttons above.");
  }
}

$("#tag-input").addEventListener("keydown", (e) => {
  if (e.key !== "Enter") return;
  e.preventDefault();
  if (!tagVocabularyReady) return;   // disabled; the message above says why
  const raw = e.target.value.trim();
  if (!raw) return;
  const excludes = raw.startsWith("−") || raw.startsWith("-");
  const name = (excludes ? raw.slice(1) : raw).trim().toLowerCase();
  if (!name) return;
  if (!knownTags.has(name)) { tagInputError(`Tag "${name}" does not exist.`); return; }
  tagInputError("");
  addTag(excludes ? "exclude" : "include", name);
  e.target.value = "";
  applyConditions();
});

// The conditions, as they go on the wire. The list and the export share this
// so "the file holds what the page shows" is one function, not two.
function conditionParams(snapshot) {
  const p = new URLSearchParams({ q: snapshot.q, sort: snapshot.sort });
  if (snapshot.media) p.set("media_type", snapshot.media);
  if (snapshot.collection) p.set("collection_id", snapshot.collection);
  // Repeated parameters rather than a separator: a tag name may contain a comma.
  snapshot.includeTags.forEach(name => p.append("include_tag", name));
  snapshot.excludeTags.forEach(name => p.append("exclude_tag", name));
  return p;
}

function libraryParams(snapshot) {
  const p = conditionParams(snapshot);
  p.set("limit", String(PAGE_SIZE));
  p.set("offset", String((snapshot.page - 1) * PAGE_SIZE));
  return p.toString();
}

function snapshotConditions() {
  return {
    q: state.q, media: state.media, collection: state.collection,
    includeTags: [...state.includeTags], excludeTags: [...state.excludeTags],
    sort: state.sort,
  };
}

// The conditions that produced the page currently on screen. A failed request
// deliberately leaves the previous page, chips and total in place while
// `state` already holds the newer conditions — so the export follows this
// snapshot: the file has to describe what the page shows, not what the last
// click asked for. It is set on every successful load, so in the normal case
// it is identical to `state`.
let renderedConditions = null;

async function loadLibrary() {
  $("#load-error").classList.add("hidden");
  const request = { ...snapshotConditions(), page: state.page };
  try {
    const data = await api("/api/assets?" + libraryParams(request), { cancel: "library" });
    const pages = Math.max(1, Math.ceil(data.total / PAGE_SIZE));
    // A page can fall out of range when the result set shrinks (a tag removed,
    // an asset edited away). Land on the last real page instead of an empty one.
    if (state.page > pages) {
      state.page = pages;
      return loadLibrary();
    }
    renderedConditions = request;
    renderFacets(data.facets);
    renderGrid(data.items, data.total);
    renderConditions();
    renderPager(data.total);
    // A vocabulary that failed to load stays unavailable until a retry works;
    // one successful list response is as good a moment as any to try again.
    if (!tagVocabularyReady) loadTagVocabulary();
  } catch (err) {
    // A cancelled request is not a failure — the newest one is still running.
    if (err.name === "AbortError") return;
    // Keep the previous results on screen and say what happened, instead of
    // blanking the grid or failing silently. Say which page is still there:
    // the chips and the total now describe the previous conditions.
    $("#load-error").textContent = renderedConditions
      ? "Could not load results. The list still shows your previous conditions."
      : "Could not load results. Check your connection and try again.";
    $("#load-error").classList.remove("hidden");
  }
}

function hasConditions() {
  return !!(state.q || state.media || state.collection
            || state.includeTags.length || state.excludeTags.length);
}

function renderGrid(items, total) {
  $("#result-title").textContent = state.q ? `Results (${total})` : `Library (${total})`;
  $("#empty").textContent = hasConditions()
    ? "No assets match these conditions."
    : "No assets yet. Click Upload to get started.";
  $("#empty").classList.toggle("hidden", items.length > 0);
  $("#grid").innerHTML = items.map(a => `
    <div class="card" data-uuid="${a.uuid}">
      <img class="thumb" loading="lazy" src="/api/assets/${a.uuid}/thumb" alt="${esc(a.alt_text || a.title)}">
      <div class="meta">
        <span class="title" title="${esc(a.title)}">${esc(a.title)}</span>
        <span class="sub"><span class="badge">${esc(a.media_type)}</span><span>${fmtBytes(a.size)}</span></span>
      </div>
    </div>`).join("");
  $$("#grid .card").forEach(c => c.addEventListener("click", () => openAsset(c.dataset.uuid)));
}

// Paging is only meaningful when something matched: zero results show the
// empty state alone, never a "page 1 / 0" control.
function renderPager(total) {
  const pages = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const pager = $("#pager");
  pager.classList.toggle("hidden", total === 0);
  if (total === 0) return;
  $("#page-label").textContent = `Page ${state.page} / ${pages}`;
  $("#page-total").textContent = `· ${total} assets`;
  $("#page-prev").disabled = state.page <= 1;
  $("#page-next").disabled = state.page >= pages;
}

async function exportCsv() {
  // Snapshot when the button is pressed: the file must describe the page on
  // screen — the conditions that last rendered, which can be older than
  // `state` if the newest request failed.
  const snapshot = renderedConditions || snapshotConditions();
  const button = $("#btn-export");
  button.disabled = true;
  try {
    const res = await api("/api/assets/export?" + conditionParams(snapshot).toString());
    const blob = await res.blob();
    const disposition = res.headers.get("content-disposition") || "";
    const match = /filename="?([^";]+)"?/.exec(disposition);
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = match ? match[1] : "keepstack-export.csv";
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    toast("Export downloaded");
  } catch {
    // A failed download stays on the page with a message — never a dead end.
    toast("Export failed", "err");
  } finally {
    button.disabled = false;
  }
}

// Puts a tag on one side and takes it off the other. Requiring and forbidding
// the same tag can only ever match nothing, so every entry point — the sidebar
// buttons and the manual box alike — moves a tag between sides instead of
// stacking a contradiction that would always answer zero rows.
function addTag(mode, name) {
  const list = mode === "exclude" ? state.excludeTags : state.includeTags;
  const other = mode === "exclude" ? state.includeTags : state.excludeTags;
  const opposite = other.indexOf(name);
  if (opposite !== -1) other.splice(opposite, 1);
  if (!list.includes(name)) list.push(name);
}

function toggleTag(mode, name) {
  const list = mode === "exclude" ? state.excludeTags : state.includeTags;
  const at = list.indexOf(name);
  if (at === -1) addTag(mode, name);
  else list.splice(at, 1);
  applyConditions();
}

function renderFacets(facets) {
  (facets.tags || []).forEach(t => knownTags.add(t.value));
  $("#facet-media").innerHTML = (facets.media_types || []).map(m =>
    `<li class="${state.media===m.value?'active':''}" data-media="${esc(m.value)}"><span>${esc(m.value)}</span><span class="count">${m.count}</span></li>`).join("");
  $("#facet-tags").innerHTML = (facets.tags || []).slice(0, 18).map(t => {
    const inc = state.includeTags.includes(t.value);
    const exc = state.excludeTags.includes(t.value);
    return `<li class="facet-tag">
      <span class="name">${esc(t.value)}</span><span class="count">${t.count}</span>
      <button class="tag-toggle inc${inc ? ' on' : ''}" data-mode="include" data-tag="${esc(t.value)}"
              title="Require this tag">+</button>
      <button class="tag-toggle exc${exc ? ' on' : ''}" data-mode="exclude" data-tag="${esc(t.value)}"
              title="Exclude this tag">&minus;</button>
    </li>`;
  }).join("");
  $$("#facet-media li").forEach(li => li.addEventListener("click", () => {
    state.media = state.media===li.dataset.media?null:li.dataset.media; applyConditions();
  }));
  $$("#facet-tags .tag-toggle").forEach(btn =>
    btn.addEventListener("click", () => toggleTag(btn.dataset.mode, btn.dataset.tag)));
}

// ---------- asset detail drawer ----------
const drawer = $("#drawer");
$("#drawer-close").addEventListener("click", closeDrawer);
$(".drawer-backdrop").addEventListener("click", closeDrawer);
function closeDrawer() { drawer.classList.add("hidden"); document.body.classList.remove("modal-open"); }

async function openAsset(uuid) {
  drawer.classList.remove("hidden");
  document.body.classList.add("modal-open");
  $("#drawer-body").innerHTML = '<p class="muted">Loading...</p>';
  const [d, meta, sim] = await Promise.all([
    api("/api/assets/" + uuid),
    api("/api/assets/" + uuid + "/metadata"),
    api("/api/assets/" + uuid + "/similar"),
  ]);
  const a = d.asset;
  const canEdit = ["admin","editor","contributor"].includes(state.user.role);
  const preview = a.media_type === "image"
    ? `<img class="detail-preview" src="/api/assets/${uuid}/preview" alt="${esc(a.alt_text||a.title)}">`
    : `<img class="detail-preview" src="/api/assets/${uuid}/thumb" alt="${esc(a.title)}">`;
  const dc = a.dublin_core || {};
  $("#drawer-body").innerHTML = `
    ${preview}
    <h2 class="detail-title">${esc(a.title)}</h2>
    <p class="muted">${a.media_type} &middot; ${a.ext?.toUpperCase()} &middot; ${fmtBytes(a.size)} ${a.width?`&middot; ${a.width}&times;${a.height}`:""}</p>
    <div class="btn-row">
      <a class="btn" href="/api/assets/${uuid}/file" download>Download</a>
      ${canEdit?`<button class="btn" id="d-share">Create share link</button>`:""}
      ${["admin","editor"].includes(state.user.role)?`<button class="btn btn-danger" id="d-delete">Delete</button>`:""}
    </div>

    ${canEdit ? `<div class="detail-section"><h4>Edit metadata</h4>
      <div class="edit-grid">
        <label>Title<input id="e-title" value="${esc(a.title)}"></label>
        <label>Description<textarea id="e-description" rows="2">${esc(a.description)}</textarea></label>
        <label>Alt text (accessibility)<input id="e-alt_text" value="${esc(a.alt_text)}"></label>
        <label>Creator<input id="e-dc_creator" value="${esc(a.dc_creator)}"></label>
        <label>Rights / license<input id="e-rights_statement" value="${esc(a.rights_statement)}"></label>
        <label>Retention until<input id="e-retention_until" type="date" value="${esc((a.retention_until||'').slice(0,10))}"></label>
      </div>
      <div class="btn-row"><button class="btn btn-primary" id="d-save">Save changes</button></div></div>` : ""}

    <div class="detail-section"><h4>Tags</h4>
      <div class="tag-row" id="tag-row">
        ${d.tags.map(t => `<span class="tag ${t.source==='ai'?'ai':''}">${esc(t.name)}${canEdit?`<span class="rm" data-tag="${esc(t.name)}">&times;</span>`:""}</span>`).join("")}
        ${canEdit?`<input class="tag-add" id="tag-add" placeholder="+ add tag">`:""}
      </div></div>

    ${sim.items.length?`<div class="detail-section"><h4>Similar assets</h4>
      <div class="similar-strip">${sim.items.slice(0,8).map(s=>`<img src="/api/assets/${s.uuid}/thumb" data-uuid="${s.uuid}" title="${esc(s.title)}">`).join("")}</div></div>`:""}

    <div class="detail-section"><h4>Dublin Core</h4>
      ${Object.entries(dc).filter(([,v])=>v).map(([k,v])=>`<div class="field-row"><span class="k">${k}</span><span class="v">${esc(v)}</span></div>`).join("")}
      <div class="btn-row"><a class="btn btn-ghost" href="/oai?verb=GetRecord&metadataPrefix=oai_dc&identifier=oai::${a.uuid}" target="_blank">View OAI-PMH XML</a></div>
    </div>

    ${Object.keys(meta.exif||{}).length||Object.keys(meta.iptc||{}).length?`<div class="detail-section"><h4>Embedded metadata (EXIF / IPTC)</h4>
      <div class="kv-scroll">${[...Object.entries(meta.iptc||{}),...Object.entries(meta.exif||{})].slice(0,40).map(([k,v])=>`<div class="field-row"><span class="k">${esc(k)}</span><span class="v">${esc(typeof v==='object'?JSON.stringify(v):v)}</span></div>`).join("")}</div></div>`:""}

    ${d.versions.length?`<div class="detail-section"><h4>Versions</h4>${d.versions.map(v=>`<div class="field-row"><span class="k">v${v.version_no}</span><span class="v">${esc(v.note||'')} &middot; ${fmtBytes(v.size)} &middot; ${(v.created_at||'').slice(0,10)}</span></div>`).join("")}</div>`:""}
  `;

  // wire detail actions
  $$("#drawer-body .similar-strip img").forEach(img => img.addEventListener("click", () => openAsset(img.dataset.uuid)));
  if (canEdit) {
    $("#d-save")?.addEventListener("click", async () => {
      const body = {};
      ["title","description","alt_text","dc_creator","rights_statement","retention_until"].forEach(f => { const el = $("#e-"+f); if (el) body[f] = el.value; });
      await api("/api/assets/"+uuid, { method: "PATCH", json: body });
      toast("Saved"); openAsset(uuid); loadLibrary();
    });
    $("#tag-add")?.addEventListener("keydown", async (e) => {
      if (e.key === "Enter" && e.target.value.trim()) {
        await api("/api/assets/"+uuid+"/tags", { json: { name: e.target.value.trim() } });
        loadTagVocabulary();
        openAsset(uuid);
      }
    });
    $$("#tag-row .rm").forEach(rm => rm.addEventListener("click", async () => {
      await api("/api/assets/"+uuid+"/tags/"+encodeURIComponent(rm.dataset.tag), { method: "DELETE" });
      loadTagVocabulary();
      openAsset(uuid);
    }));
    $("#d-share")?.addEventListener("click", async () => {
      const r = await api("/api/shares", { json: { target_type: "asset", target_id: a.id, permission: "download" } });
      await navigator.clipboard?.writeText(r.url).catch(()=>{});
      toast("Share link copied: " + r.url);
    });
  }
  $("#d-delete")?.addEventListener("click", async () => {
    if (!confirm("Delete this asset?")) return;
    await api("/api/assets/"+uuid, { method: "DELETE" });
    toast("Deleted"); closeDrawer(); loadLibrary();
  });
}

// ---------- upload ----------
const uploadModal = $("#upload-modal");
$("#btn-upload").addEventListener("click", () => { uploadModal.classList.remove("hidden"); document.body.classList.add("modal-open"); });
$("#upload-cancel").addEventListener("click", () => { uploadModal.classList.add("hidden"); document.body.classList.remove("modal-open"); loadLibrary(); });
$(".modal-backdrop").addEventListener("click", () => { uploadModal.classList.add("hidden"); document.body.classList.remove("modal-open"); });
const dz = $("#dropzone"), fileInput = $("#file-input");
dz.addEventListener("click", () => fileInput.click());
dz.addEventListener("dragover", e => { e.preventDefault(); dz.classList.add("drag"); });
dz.addEventListener("dragleave", () => dz.classList.remove("drag"));
dz.addEventListener("drop", e => { e.preventDefault(); dz.classList.remove("drag"); uploadFiles(e.dataTransfer.files); });
fileInput.addEventListener("change", () => uploadFiles(fileInput.files));

async function uploadFiles(files) {
  const list = $("#upload-list");
  for (const file of files) {
    const row = document.createElement("div");
    row.className = "upload-item"; row.innerHTML = `<span>${esc(file.name)}</span><span>uploading...</span>`;
    list.prepend(row);
    const fd = new FormData(); fd.append("files", file); fd.append("run_ai", $("#ai-toggle").checked);
    try {
      const r = await api("/api/assets", { method: "POST", body: fd });
      const created = r.created[0];
      row.classList.add(created.duplicate ? "dup" : "ok");
      row.lastChild.textContent = created.duplicate ? "duplicate (deduped)" : "done";
    } catch (err) { row.classList.add("err"); row.lastChild.textContent = "failed"; }
  }
}

// ---------- collections ----------
// The sidebar dropdown and the Collections view read the same endpoint; the
// dropdown is a shortcut, so a failure there must not take the grid with it.
async function loadSidebarCollections() {
  try {
    const data = await api("/api/collections");
    const select = $("#collection-filter");
    select.innerHTML = '<option value="">All collections</option>' +
      data.collections.map(c => `<option value="${esc(c.id)}">${esc(c.name)}</option>`).join("");
    select.value = state.collection || "";
  } catch { /* the filters and the grid still work without the dropdown */ }
}

async function loadCollections() {
  const data = await api("/api/collections");
  $("#collection-list").innerHTML = data.collections.map(c =>
    `<div class="collection-card" data-id="${esc(c.id)}"><span class="n">${esc(c.name)}</span><span class="muted">${esc(c.asset_count)} assets</span><span class="muted">${esc(c.description||"")}</span></div>`).join("")
    || '<p class="muted">No collections yet.</p>';
  $$("#collection-list .collection-card").forEach(card => card.addEventListener("click", () => {
    state.collection = card.dataset.id; state.media = null;
    state.includeTags = []; state.excludeTags = [];
    $$(".nav-item").forEach(b => b.classList.remove("active"));
    $('.nav-item[data-view="library"]').classList.add("active");
    $$(".view").forEach(v => v.classList.add("hidden")); $("#view-library").classList.remove("hidden");
    applyConditions();
  }));
}
$("#btn-new-collection").addEventListener("click", async () => {
  const name = prompt("Collection name"); if (!name) return;
  await api("/api/collections", { json: { name } }); loadCollections();
});

// ---------- dashboard ----------
async function loadDashboard() {
  const s = await api("/api/stats");
  const cards = [
    ["Total assets", s.total_assets], ["Storage used", fmtBytes(s.total_bytes)],
    ["Saved by dedup", fmtBytes(s.dedup_saved_bytes)], ["Tags", s.tags], ["Collections", s.collections],
    ...Object.entries(s.by_type).map(([k,v]) => [k.charAt(0).toUpperCase()+k.slice(1), v]),
  ];
  $("#stat-cards").innerHTML = cards.map(([l,n]) => `<div class="stat-card"><div class="n">${n}</div><div class="l">${l}</div></div>`).join("");
}
$("#btn-fixity").addEventListener("click", async () => {
  $("#fixity-result").textContent = "Checking...";
  const r = await api("/api/admin/fixity", { method: "POST" });
  $("#fixity-result").textContent = r.ok ? `All ${r.checked} blobs verified. Integrity intact.` : `${r.failures.length} of ${r.checked} failed fixity.`;
});

// ---------- users ----------
async function loadUsers() {
  const data = await api("/api/users");
  $("#user-rows").innerHTML = data.users.map(u =>
    `<tr><td>${esc(u.username)}</td><td>${esc(u.email||"")}</td><td>${u.role}</td><td>${u.is_active?"Yes":"No"}</td><td>${(u.last_login||"").slice(0,16).replace("T"," ")}</td></tr>`).join("");
}
$("#btn-new-user").addEventListener("click", async () => {
  const username = prompt("Username"); if (!username) return;
  const password = prompt("Temporary password"); if (!password) return;
  const role = prompt("Role (admin/editor/contributor/viewer)", "contributor") || "viewer";
  await api("/api/users", { json: { username, password, role } }); loadUsers();
});

// ---------- audit ----------
async function loadAudit() {
  const data = await api("/api/audit");
  $("#audit-rows").innerHTML = data.entries.map(e =>
    `<tr><td>${(e.ts||"").slice(0,19).replace("T"," ")}</td><td>${esc(e.username||"-")}</td><td>${esc(e.action)}</td>
     <td>${esc(e.target_type||"")} ${esc((e.target_id||"").slice(0,8))}</td><td>${esc(e.detail||"")}</td><td>${esc(e.ip||"")}</td></tr>`).join("");
}

// ---------- boot ----------
(async function boot() {
  if (state.token) {
    try { state.user = await api("/api/auth/me"); enterApp(); return; } catch {}
  }
  $("#login").classList.remove("hidden");
})();
