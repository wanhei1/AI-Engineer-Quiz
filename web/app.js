/* Keepstack single-page client. Vanilla JS, no build step. */
const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => [...r.querySelectorAll(s)];
const state = { token: localStorage.getItem("keepstack_token"), user: null,
  // search conditions (keyword search only; the semantic entry is hidden)
  q: "", media: null, collection: null, tags: [], exclude: [], sort: "newest",
  page: 0, pageSize: 24, total: 0, collections: [] };

// ---------- API helper ----------
async function api(path, opts = {}) {
  const headers = opts.headers || {};
  if (state.token) headers["Authorization"] = "Bearer " + state.token;
  // fetch() refuses a GET with a body, so JSON payloads default to POST.
  if (opts.json) { headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(opts.json); opts.method = opts.method || "POST"; }
  const { json, ...init } = opts;
  const res = await fetch(path, { ...init, headers });
  if (res.status === 401) { logout(); throw new Error("unauthorised"); }
  if (!res.ok) { const t = await res.text(); throw new Error(t || res.statusText); }
  return res.headers.get("content-type")?.includes("json") ? res.json() : res;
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
  loadFilterOptions();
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
// Same normalisation the server applies to tag names (strip + lower).
const normTag = (t) => (t || "").trim().toLowerCase();
const hasConditions = () => !!(state.q.trim() || state.media || state.collection || state.tags.length || state.exclude.length);

// Every condition change goes through here, and always returns to page 1.
function setConditions(mutate) {
  clearTimeout(searchTimer);  // this load already includes any pending keyword
  mutate(state);
  state.page = 0;
  syncControls();
  loadLibrary();
}

function goToPage(page) {
  state.page = Math.max(0, page);
  loadLibrary();
  $("#view-library").scrollIntoView({ block: "start" });
}
$("#page-prev").addEventListener("click", () => goToPage(state.page - 1));
$("#page-next").addEventListener("click", () => goToPage(state.page + 1));
$("#page-size").addEventListener("change", (e) => setConditions(s => { s.pageSize = +e.target.value; }));

// Query string for the current conditions.
function searchParams() {
  const p = new URLSearchParams({ q: state.q, sort: state.sort });
  if (state.media) p.set("media_type", state.media);
  if (state.collection) p.set("collection_id", state.collection);
  state.tags.forEach(t => p.append("tags", t));
  state.exclude.forEach(t => p.append("exclude_tags", t));
  return p;
}

// The keyword is stored on every keystroke and only the request is
// debounced, so changing another filter mid-typing keeps the keyword.
let searchTimer;
$("#search").addEventListener("input", (e) => {
  state.q = e.target.value;
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => setConditions(() => {}), 250);
});
$("#sort").addEventListener("change", (e) => setConditions(s => { s.sort = e.target.value; }));
$("#f-collection").addEventListener("change", (e) => setConditions(s => { s.collection = e.target.value || null; }));
$("#f-media").addEventListener("change", (e) => setConditions(s => { s.media = e.target.value || null; }));
$("#filters").addEventListener("submit", (e) => e.preventDefault());
for (const [id, key] of [["#f-tags", "tags"], ["#f-exclude", "exclude"]]) {
  $(id).addEventListener("keydown", (e) => {
    if (e.key !== "Enter") return;
    e.preventDefault();
    const t = normTag(e.target.value);
    e.target.value = "";
    if (t && !state[key].includes(t)) setConditions(s => { s[key] = [...s[key], t]; });
  });
}

// Reflect state in the form controls (e.g. after a chip is removed).
function syncControls() {
  if ($("#search").value !== state.q) $("#search").value = state.q;
  $("#sort").value = state.sort;
  $("#f-collection").value = state.collection || "";
  $("#f-media").value = state.media || "";
  renderConditions();
}

// Chips for every active condition, each removable, plus "Clear all".
function renderConditions() {
  const chips = [];
  const chip = (label, remove) => chips.push({ label, remove });
  if (state.q.trim()) chip(`Keyword: ${state.q.trim()}`, s => { s.q = ""; });
  if (state.collection) {
    const c = state.collections.find(c => String(c.id) === String(state.collection));
    chip(`Collection: ${c ? c.name : "#" + state.collection}`, s => { s.collection = null; });
  }
  if (state.media) chip(`Type: ${state.media}`, s => { s.media = null; });
  state.tags.forEach(t => chip(`Has tag: ${t}`, s => { s.tags = s.tags.filter(x => x !== t); }));
  state.exclude.forEach(t => chip(`Without tag: ${t}`, s => { s.exclude = s.exclude.filter(x => x !== t); }));
  if (state.tags.some(t => state.exclude.includes(t))) chips.push({ label: "A tag is both required and excluded: nothing can match", warn: true });

  const box = $("#active-filters");
  box.classList.toggle("hidden", !chips.length);
  box.innerHTML = chips.length ? `<span class="muted">Filters:</span>` +
    chips.map((c, i) => c.warn
      ? `<span class="chip-warn">${esc(c.label)}</span>`
      : `<button type="button" class="chip" data-i="${i}" aria-label="Remove filter ${esc(c.label)}">${esc(c.label)}</button>`).join("") +
    `<button type="button" class="btn btn-ghost" id="clear-filters">Clear all</button>` : "";
  $$("#active-filters .chip").forEach(b => b.addEventListener("click", () => setConditions(chips[+b.dataset.i].remove)));
  $("#clear-filters")?.addEventListener("click", () => setConditions(s => {
    s.q = ""; s.media = null; s.collection = null; s.tags = []; s.exclude = [];
  }));
}

// Options for the collection / media / tag pickers.
async function loadFilterOptions() {
  try {
    const [cols, tags] = await Promise.all([api("/api/collections"), api("/api/tags")]);
    state.collections = cols.collections;
    $("#f-collection").innerHTML = `<option value="">Any collection</option>` +
      cols.collections.map(c => `<option value="${c.id}">${esc(c.name)}</option>`).join("");
    $("#tag-options").innerHTML = tags.tags.map(t => `<option value="${esc(t.name)}">`).join("");
    syncControls();
  } catch (err) { toast("Could not load filter options", "err"); }
}

// Only the newest request may render. Each load gets a sequence number and
// aborts the previous request, so a slow response for old conditions can
// never overwrite the results for the current ones.
let loadSeq = 0, loadCtl = null;
async function loadLibrary() {
  const seq = ++loadSeq;
  loadCtl?.abort();
  loadCtl = new AbortController();
  const p = searchParams();
  p.set("limit", state.pageSize);
  p.set("offset", state.page * state.pageSize);
  setListStatus("loading");
  let data;
  try {
    data = await api("/api/assets?" + p.toString(), { signal: loadCtl.signal });
  } catch (err) {
    if (seq !== loadSeq || err.name === "AbortError") return;
    setListStatus("error", err.message === "unauthorised" ? "Session expired." : "Could not load assets.");
    return;
  }
  if (seq !== loadSeq) return;
  // The page can fall off the end if assets were removed meanwhile.
  const lastPage = Math.max(0, Math.ceil(data.total / state.pageSize) - 1);
  if (state.page > lastPage) { state.page = lastPage; return loadLibrary(); }
  setListStatus(null);
  state.total = data.total;
  renderFacets(data.facets);
  renderGrid(data.items, data.total);
  renderPager();
}

// CSV export of every match. A plain link cannot carry the Bearer token,
// so fetch the file with the token and hand the blob to the browser.
$("#btn-export").addEventListener("click", async () => {
  const btn = $("#btn-export");
  btn.disabled = true; btn.textContent = "Exporting...";
  try {
    const res = await api("/api/assets/export?" + searchParams().toString());
    const blob = await res.blob();
    const name = /filename="([^"]+)"/.exec(res.headers.get("content-disposition") || "")?.[1] || "keepstack-export.csv";
    const url = URL.createObjectURL(blob);
    const a = Object.assign(document.createElement("a"), { href: url, download: name });
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
    toast("CSV downloaded: " + name);
  } catch (err) {
    toast(err.message === "unauthorised" ? "Session expired, sign in again" : "Export failed, please try again", "err");
  } finally {
    btn.disabled = false; btn.textContent = "Export CSV";
  }
});

function setListStatus(kind, message) {
  const box = $("#list-status");
  $("#grid").classList.toggle("loading", kind === "loading");
  if (kind === "error") {
    box.className = "list-status error";
    box.innerHTML = `${esc(message)} <button type="button" class="btn" id="retry-load">Retry</button>`;
    $("#retry-load").addEventListener("click", loadLibrary);
    $("#grid").innerHTML = "";
    $("#empty").classList.add("hidden");
    $("#pager").classList.add("hidden");
  } else if (kind === "loading") {
    box.className = "list-status muted";
    box.textContent = "Loading...";
  } else {
    box.className = "list-status hidden";
    box.textContent = "";
  }
}

function renderPager() {
  const pages = Math.max(1, Math.ceil(state.total / state.pageSize));
  $("#pager").classList.toggle("hidden", state.total === 0);
  $("#page-info").textContent = `Page ${state.page + 1} of ${pages} · ${state.total} matching`;
  $("#page-prev").disabled = state.page === 0;
  $("#page-next").disabled = state.page + 1 >= pages;
  $("#page-size").value = String(state.pageSize);
}

function renderGrid(items, total) {
  $("#result-title").textContent = hasConditions() ? `${total} matching asset${total === 1 ? "" : "s"}` : `Library (${total})`;
  $("#empty").textContent = hasConditions() ? "No assets match these filters." : "No assets yet. Click Upload to get started.";
  $("#empty").classList.toggle("hidden", items.length > 0);
  $("#grid").innerHTML = items.map(a => `
    <div class="card" data-uuid="${a.uuid}">
      <img class="thumb" loading="lazy" src="/api/assets/${a.uuid}/thumb" alt="${esc(a.alt_text || a.title)}">
      <div class="meta">
        <span class="title" title="${esc(a.title)}">${esc(a.title)}</span>
        <span class="sub"><span class="badge">${a.media_type}</span><span>${fmtBytes(a.size)}</span></span>
      </div>
    </div>`).join("");
  $$("#grid .card").forEach(c => c.addEventListener("click", () => openAsset(c.dataset.uuid)));
}

// Sidebar counts are whole-library statistics (labelled as such in the
// markup); they do not follow the current filters.
function renderFacets(facets) {
  const media = facets.media_types || [];
  $("#facet-media").innerHTML = media.map(m =>
    `<li class="${state.media===m.value?'active':''}" data-media="${esc(m.value)}" title="${m.count} active assets in the library"><span>${esc(m.value)}</span><span class="count">${m.count}</span></li>`).join("");
  $("#facet-tags").innerHTML = (facets.tags || []).slice(0, 18).map(t =>
    `<li class="${state.tags.includes(t.value)?'active':''}" data-tag="${esc(t.value)}" title="${t.count} active assets in the library"><span>${esc(t.value)}</span><span class="count">${t.count}</span></li>`).join("");
  $$("#facet-media li").forEach(li => li.addEventListener("click", () =>
    setConditions(s => { s.media = s.media === li.dataset.media ? null : li.dataset.media; })));
  $$("#facet-tags li").forEach(li => li.addEventListener("click", () => setConditions(s => {
    const t = li.dataset.tag;
    s.tags = s.tags.includes(t) ? s.tags.filter(x => x !== t) : [...s.tags, t];
  })));
  // Keep the media dropdown's options in step with the library.
  const sel = $("#f-media");
  const opts = `<option value="">Any type</option>` + media.map(m => `<option value="${esc(m.value)}">${esc(m.value)}</option>`).join("");
  if (sel.innerHTML !== opts) { sel.innerHTML = opts; sel.value = state.media || ""; }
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
    // After an edit, refresh the list too: the asset may now (not) match.
    $("#d-save")?.addEventListener("click", async () => {
      const body = {};
      ["title","description","alt_text","dc_creator","rights_statement","retention_until"].forEach(f => { const el = $("#e-"+f); if (el) body[f] = el.value; });
      try { await api("/api/assets/"+uuid, { method: "PATCH", json: body }); }
      catch { toast("Save failed", "err"); return; }
      toast("Saved"); openAsset(uuid); loadLibrary();
    });
    $("#tag-add")?.addEventListener("keydown", async (e) => {
      if (e.key === "Enter" && e.target.value.trim()) {
        try { await api("/api/assets/"+uuid+"/tags", { json: { name: e.target.value.trim() } }); }
        catch { toast("Could not add tag", "err"); return; }
        openAsset(uuid); loadLibrary(); loadFilterOptions();
      }
    });
    $$("#tag-row .rm").forEach(rm => rm.addEventListener("click", async () => {
      try { await api("/api/assets/"+uuid+"/tags/"+encodeURIComponent(rm.dataset.tag), { method: "DELETE" }); }
      catch { toast("Could not remove tag", "err"); return; }
      openAsset(uuid); loadLibrary();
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
async function loadCollections() {
  const data = await api("/api/collections");
  $("#collection-list").innerHTML = data.collections.map(c =>
    `<div class="collection-card" data-id="${c.id}"><span class="n">${esc(c.name)}</span><span class="muted">${c.asset_count} assets</span><span class="muted">${esc(c.description||"")}</span></div>`).join("")
    || '<p class="muted">No collections yet.</p>';
  $$("#collection-list .collection-card").forEach(card => card.addEventListener("click", () => {
    $$(".nav-item").forEach(b => b.classList.remove("active"));
    $('.nav-item[data-view="library"]').classList.add("active");
    $$(".view").forEach(v => v.classList.add("hidden")); $("#view-library").classList.remove("hidden");
    setConditions(s => { s.collection = card.dataset.id; });
  }));
}
$("#btn-new-collection").addEventListener("click", async () => {
  const name = prompt("Collection name"); if (!name) return;
  await api("/api/collections", { json: { name } }); loadCollections(); loadFilterOptions();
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
