const $ = id => document.getElementById(id);
const canDeleteFiles = document.querySelector("main")?.dataset.canDelete === "true";
const canRenameItems = document.querySelector("main")?.dataset.canRename === "true";
const jobs = [];
let running = false, cancelled = false;
const activeXhrs = new Set();
let browseMediaItems = [], favoriteMediaItems = [];
let previewMediaItems = [], previewMediaIndex = -1, previewRequestId = 0, previewItem = null, previewReturnFocus = null;
let previewBackgroundState = null;
let previewVideoFullscreen = false;
const MAX_IMAGE_ZOOM = 4;
let imageZoomState = null;
const libraryLayoutStorageKey = "sbm-library-layout";

function readLibraryLayout() {
  try {
    return localStorage.getItem(libraryLayoutStorageKey) === "grid" ? "grid" : "list";
  } catch (_) {
    return "list";
  }
}

let libraryLayout = readLibraryLayout();

function setLibraryLayout(layout, persist = true) {
  if (layout !== "list" && layout !== "grid") return;
  libraryLayout = layout;
  for (const id of ["browseItems", "favoriteItems"]) {
    const container = $(id);
    if (container) container.classList.toggle("grid-mode", layout === "grid");
  }
  document.querySelectorAll("[data-library-layout]").forEach(button => {
    const selected = button.dataset.libraryLayout === layout;
    button.setAttribute("aria-pressed", String(selected));
    button.classList.toggle("active", selected);
  });
  if (persist) {
    try { localStorage.setItem(libraryLayoutStorageKey, layout); } catch (_) { /* storage may be disabled */ }
  }
}

function lockPreviewBackground() {
  if (previewBackgroundState) return;
  const body = document.body;
  const root = document.documentElement;
  const main = document.querySelector("main");
  previewBackgroundState = {
    scrollY: window.scrollY,
    bodyPosition: body.style.position,
    bodyTop: body.style.top,
    bodyLeft: body.style.left,
    bodyRight: body.style.right,
    bodyWidth: body.style.width,
    bodyOverflow: body.style.overflow,
    rootOverflow: root.style.overflow,
    main,
    mainInert: main?.inert || false,
    mainAriaHidden: main?.getAttribute("aria-hidden") ?? null,
  };
  root.style.overflow = "hidden";
  body.style.position = "fixed";
  body.style.top = `-${previewBackgroundState.scrollY}px`;
  body.style.left = "0";
  body.style.right = "0";
  body.style.width = "100%";
  body.style.overflow = "hidden";
  if (main) {
    main.inert = true;
    main.setAttribute("aria-hidden", "true");
  }
}

function unlockPreviewBackground() {
  if (!previewBackgroundState) return;
  const state = previewBackgroundState;
  const body = document.body;
  const root = document.documentElement;
  body.style.position = state.bodyPosition;
  body.style.top = state.bodyTop;
  body.style.left = state.bodyLeft;
  body.style.right = state.bodyRight;
  body.style.width = state.bodyWidth;
  body.style.overflow = state.bodyOverflow;
  root.style.overflow = state.rootOverflow;
  if (state.main) {
    state.main.inert = state.mainInert;
    if (state.mainAriaHidden === null) state.main.removeAttribute("aria-hidden");
    else state.main.setAttribute("aria-hidden", state.mainAriaHidden);
  }
  previewBackgroundState = null;
  window.scrollTo(0, state.scrollY);
}

function fmtSize(b) {
  if (b < 1024) return b + " B";
  if (b < 1048576) return (b / 1024).toFixed(0) + " KB";
  if (b < 1073741824) return (b / 1048576).toFixed(1) + " MB";
  return (b / 1073741824).toFixed(2) + " GB";
}
function fmtTime(s) {
  if (!isFinite(s) || s < 0) return "--";
  s = Math.round(s);
  if (s < 60) return s + "s";
  return Math.floor(s / 60) + "m " + (s % 60) + "s";
}
function fmtSeconds(s) {
  return Number.isFinite(s) ? s.toFixed(2) + "s" : "";
}

// Stable id from path+size+lastModified so retries resume the same upload.
function hashId(s) {
  let h1 = 0xdeadbeef, h2 = 0x41c6ce57;
  for (let i = 0; i < s.length; i++) {
    const c = s.charCodeAt(i);
    h1 = Math.imul(h1 ^ c, 2654435761);
    h2 = Math.imul(h2 ^ c, 1597334677);
  }
  h1 = Math.imul(h1 ^ (h1 >>> 16), 2246822507) ^ Math.imul(h2 ^ (h2 >>> 13), 3266489909);
  h2 = Math.imul(h2 ^ (h2 >>> 16), 2246822507) ^ Math.imul(h1 ^ (h1 >>> 13), 3266489909);
  return (h2 >>> 0).toString(16).padStart(8, "0") + (h1 >>> 0).toString(16).padStart(8, "0");
}

async function postJSON(url, body) {
  const r = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!r.ok) throw new Error(url + " " + r.status);
  return r.json();
}

/* ---------- job rows ---------- */
function makeJob(file, path) {
  const key = path + "|" + file.size + "|" + file.lastModified;
  const el = document.createElement("div");
  el.className = "file";
  el.innerHTML =
    '<div class="top"><div class="name"></div><button class="x" title="Remove">\u00d7</button></div>' +
    '<div class="meta"><span class="size"></span><span class="status"></span></div>' +
    '<div class="bar"><i></i></div>';
  el.querySelector(".name").textContent = path;
  el.querySelector(".size").textContent = fmtSize(file.size);
  const job = {
    file, path, key, id: hashId(key), el, state: "ready",
    bar: el.querySelector(".bar"), fill: el.querySelector(".bar i"),
    status: el.querySelector(".status"), inflight: {}, doneBytes: 0, remaining: 0, total: 1, finished: false,
  };
  el.querySelector(".x").onclick = () => {
    if (running) return;
    jobs.splice(jobs.indexOf(job), 1);
    el.remove();
    refreshUI();
  };
  $("list").append(el);
  setState(job, "ready", "Ready");
  return job;
}

function setState(job, state, text) {
  job.state = state;
  job.status.textContent = text;
  job.status.className = "status st-" + state;
  job.bar.className = "bar" + (state === "done" ? " ok" : state === "failed" ? " bad" : (state === "skipped" || state === "cancelled") ? " warn" : "");
  if (state === "done" || state === "skipped") job.fill.style.width = "100%";
}

function resetJob(job) {
  job.inflight = {}; job.doneBytes = 0; job.remaining = 0; job.finished = false;
  job.firstChunkAt = null; job.lastChunkAt = null;
  job.fill.style.width = "0%";
}

function sentBytes(j) {
  return j.doneBytes + Object.values(j.inflight).reduce((a, b) => a + b, 0);
}

// iOS hands over a dragged or picked folder as a 0-byte, type-less file with no extension.
function looksLikeFolder(file, path) {
  return file.size === 0 && !file.type && !file.name.includes(".") && !path.includes("/");
}

// items: [{ file, path }] where path is the relative path (folder/sub/name.ext) or just the name.
function addItems(items) {
  if (running) return;
  const force = $("force").checked;
  let folderHits = 0;
  for (const { file, path } of items) {
    if (file.name === ".DS_Store" || file.name === "Thumbs.db") continue;
    if (looksLikeFolder(file, path)) { folderHits++; continue; }
    const key = path + "|" + file.size + "|" + file.lastModified;
    const existing = jobs.find(j => j.key === key);
    if (existing) {
      if (force && (existing.state === "done" || existing.state === "skipped")) {
        resetJob(existing);
        setState(existing, "ready", "Ready");
      }
      continue;
    }
    jobs.push(makeJob(file, path));
  }
  $("notice").hidden = folderHits === 0;
  refreshUI();
}

function pendingJobs() {
  return jobs.filter(j => ["ready", "failed", "cancelled"].includes(j.state));
}

function refreshUI() {
  const n = pendingJobs().length;
  $("listCard").hidden = jobs.length === 0;
  const totalBytes = jobs.reduce((s, j) => s + j.file.size, 0);
  $("listHead").textContent = jobs.length + " file" + (jobs.length === 1 ? "" : "s") + " \u00b7 " + fmtSize(totalBytes);
  $("go").disabled = running || n === 0;
  $("go").textContent = running ? "Uploading\u2026" : n ? "Upload " + n + " file" + (n === 1 ? "" : "s") : "Upload";
  $("cancel").hidden = !running;
  $("clear").hidden = running || jobs.length === 0;
}

/* ---------- overall progress ---------- */
let run = { jobs: [], total: 0, baseline: 0, t0: 0 };
let rafPending = false;
function scheduleOverall() {
  if (rafPending) return;
  rafPending = true;
  requestAnimationFrame(() => { rafPending = false; paintOverall(); });
}
function paintOverall() {
  for (const j of run.jobs) {
    if (j.state === "uploading") j.fill.style.width = Math.min(100, j.file.size ? sentBytes(j) / j.file.size * 100 : 100) + "%";
  }
  const sent = run.jobs.reduce((s, j) => s + (j.state === "done" ? j.file.size : sentBytes(j)), 0);
  const pct = run.total ? Math.min(100, sent / run.total * 100) : 100;
  const secs = (performance.now() - run.t0) / 1000;
  const rate = secs > 0.5 ? (sent - run.baseline) / secs : 0;
  $("ovPct").textContent = pct.toFixed(0) + "%";
  $("ovBar").firstElementChild.style.width = pct + "%";
  $("ovBytes").textContent = fmtSize(sent) + " of " + fmtSize(run.total);
  $("ovSpeed").textContent = rate > 0
    ? (rate / 1048576).toFixed(1) + " MB/s \u00b7 " + fmtTime((run.total - sent) / rate) + " left"
    : "";
}

/* ---------- chunk upload ---------- */
function sendChunk(job, index, blob) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    activeXhrs.add(xhr);
    xhr.upload.onprogress = e => { job.inflight[index] = e.loaded; scheduleOverall(); };
    xhr.onload = () => { activeXhrs.delete(xhr); xhr.status === 200 ? resolve() : reject(new Error("status " + xhr.status)); };
    xhr.onerror = () => { activeXhrs.delete(xhr); reject(new Error("network")); };
    xhr.onabort = () => { activeXhrs.delete(xhr); reject(new Error("aborted")); };
    xhr.open("POST", "/chunk?id=" + job.id + "&index=" + index);
    xhr.setRequestHeader("Content-Type", "application/octet-stream");
    xhr.send(blob);
  });
}

async function sendChunkWithRetry(job, index, csize) {
  const start = index * csize;
  const blob = job.file.slice(start, Math.min(start + csize, job.file.size));
  for (let attempt = 1; attempt <= 3; attempt++) {
    if (cancelled) throw new Error("aborted");
    try {
      if (job.firstChunkAt == null) job.firstChunkAt = performance.now();
      await sendChunk(job, index, blob);
      job.inflight[index] = 0;
      job.doneBytes += blob.size;
      return;
    } catch (e) {
      job.inflight[index] = 0;
      if (cancelled || attempt === 3) throw e;
      await new Promise(r => setTimeout(r, 500 * attempt));
    }
  }
}

async function finish(job) {
  if (job.finished) return;
  job.finished = true;
  const isZip = job.file.name.toLowerCase().endsWith(".zip") && $("extract").checked;
  job.status.textContent = isZip ? "Assembling and extracting\u2026" : "Assembling\u2026";
  try {
    const r = await postJSON("/complete", {
      id: job.id,
      extract: $("extract").checked,
      delete_zip: $("delzip").checked,
    });
    if (r.extracted) {
      const timing = r.timings ? " (assembled " + fmtSeconds(r.timings.assembly_seconds) +
        ", extracted " + fmtSeconds(r.timings.extraction_seconds) + ")" : "";
      setState(job, "done", "Extracted " + r.extracted.files + " files \u2192 " + r.extracted.root + timing);
    } else if (r.extract_error) {
      const timing = r.timings ? " (assembled " + fmtSeconds(r.timings.assembly_seconds) + ")" : "";
      setState(job, "done", "Saved .zip (could not extract: " + r.extract_error + ")" + timing);
    } else {
      const timing = r.timings ? " (assembled " + fmtSeconds(r.timings.assembly_seconds) + ")" : "";
      setState(job, "done", "Saved \u2192 " + r.saved + timing);
    }
  } catch (e) {
    setState(job, "failed", "Could not assemble file");
  }
  scheduleOverall();
}

/* ---------- main run ---------- */
async function start() {
  if (running) return;
  const todo = pendingJobs();
  if (!todo.length) return;

  running = true; cancelled = false;
  $("notice").hidden = true;
  refreshUI();
  const limit = parseInt($("conc").value);
  const csize = parseInt($("csize").value) * 1048576;
  const force = $("force").checked;
  // Optional batch folder: every file in this run is saved inside it on the laptop.
  let folder = "";
  if ($("useFolder").checked) {
    folder = ($("folderName").value.trim() || $("folderName").placeholder).replace(/[\\/]+/g, "-");
  }

  $("overall").hidden = false;
  $("ovTitle").textContent = "Preparing\u2026";
  $("ovBar").className = "bar";
  $("ovBar").firstElementChild.style.width = "0%";
  $("ovBytes").textContent = ""; $("ovSpeed").textContent = "";

  // 1. Init each file; the server reports finished uploads and chunks it already holds.
  run = { jobs: [], total: 0, baseline: 0, t0: performance.now() };
  const tasks = [];
  const alreadyComplete = [];
  let skipped = 0;
  for (const job of todo) {
    if (cancelled) break;
    resetJob(job);
    setState(job, "uploading", "Preparing\u2026");
    job.total = Math.max(1, Math.ceil(job.file.size / csize));
    // The id includes the folder, so the same photo sent to two folders is not treated as a duplicate.
    job.target = folder ? folder + "/" + job.path : job.path;
    job.id = hashId(job.target + "|" + job.file.size + "|" + job.file.lastModified);
    job.el.querySelector(".name").textContent = job.target;
    try {
      const info = await postJSON("/init", {
        id: job.id, name: job.target, size: job.file.size, total: job.total, force,
      });
      if (info.done) {
        setState(job, "skipped", "Already on laptop \u2014 skipped");
        skipped++;
        continue;
      }
      const have = new Set(info.received);
      for (const i of have) job.doneBytes += Math.min(csize, job.file.size - i * csize);
      for (let i = 0; i < job.total; i++) {
        if (!have.has(i)) { tasks.push({ job, index: i }); job.remaining++; }
      }
      run.jobs.push(job);
      run.total += job.file.size;
      run.baseline += job.doneBytes;
      setState(job, "uploading", have.size ? "Resuming\u2026" : "Uploading\u2026");
      if (job.remaining === 0) {
        job.lastChunkAt = performance.now();
        alreadyComplete.push(job);
      }
    } catch (e) {
      setState(job, "failed", "Could not start (server unreachable?)");
    }
  }

  // 2. Worker pool pulls chunks across all files.
  run.t0 = performance.now();
  $("ovTitle").textContent = "Uploading";
  paintOverall();
  let cursor = 0;
  async function worker() {
    while (cursor < tasks.length && !cancelled) {
      const { job, index } = tasks[cursor++];
      if (job.state !== "uploading") continue;
      try {
        await sendChunkWithRetry(job, index, csize);
        if (--job.remaining === 0) {
          job.lastChunkAt = performance.now();
          await finish(job);
        }
      } catch (e) {
        if (!cancelled && job.state === "uploading") {
          setState(job, "failed", "Failed \u2014 tap Upload to resume");
        }
      }
      scheduleOverall();
    }
  }
  const workerTasks = Array.from({ length: limit }, worker);
  const completionTasks = alreadyComplete.map(finish);
  await Promise.all([...workerTasks, ...completionTasks]);

  // 3. Wrap up.
  for (const j of run.jobs) {
    if (j.state === "uploading" && !j.finished) setState(j, "cancelled", "Paused \u2014 tap Upload to resume");
  }
  const ok = run.jobs.filter(j => j.state === "done").length;
  const bad = run.jobs.filter(j => j.state === "failed").length;
  const secs = ((performance.now() - run.t0) / 1000);
  const mb = run.jobs.reduce((s, j) => s + j.file.size, 0) / 1048576;
  const uploadedJobs = run.jobs.filter(j => Number.isFinite(j.firstChunkAt) && Number.isFinite(j.lastChunkAt));
  const uploadSecs = uploadedJobs.length
    ? (Math.max(...uploadedJobs.map(j => j.lastChunkAt)) - Math.min(...uploadedJobs.map(j => j.firstChunkAt))) / 1000
    : 0;
  paintOverall();
  if (cancelled) {
    $("ovTitle").textContent = "Paused";
  } else if (bad) {
    $("ovTitle").textContent = ok + " uploaded, " + bad + " failed";
    $("ovBar").className = "bar bad";
  } else {
    $("ovTitle").textContent = ok + " uploaded" + (skipped ? ", " + skipped + " skipped" : "") + " \u2713";
    $("ovBar").className = "bar ok";
  }
  if (ok && secs > 0) {
    const uploadLabel = uploadSecs > 0 ? "upload " + uploadSecs.toFixed(1) + "s \u00b7 " : "";
    $("ovSpeed").textContent = uploadLabel + secs.toFixed(1) + "s end-to-end \u00b7 " + (mb / secs).toFixed(1) + " MB/s avg";
  }

  running = false;
  refreshUI();
}

/* ---------- picking and dropping ---------- */
$("files").onchange = e => {
  addItems([...e.target.files].map(f => ({ file: f, path: f.name })));
  e.target.value = "";   // lets the same selection be picked again later
};
$("folder").onchange = e => {
  addItems([...e.target.files].map(f => ({ file: f, path: f.webkitRelativePath || f.name })));
  e.target.value = "";
};

async function walk(entry, prefix, out) {
  if (entry.isFile) {
    const file = await new Promise((res, rej) => entry.file(res, rej));
    out.push({ file, path: prefix + entry.name });
  } else if (entry.isDirectory) {
    const reader = entry.createReader();
    let batch;
    do {   // readEntries returns results in batches, so loop until it returns empty
      batch = await new Promise((res, rej) => reader.readEntries(res, rej));
      for (const child of batch) await walk(child, prefix + entry.name + "/", out);
    } while (batch.length);
  }
}

async function collectDropped(dt) {
  const out = [];
  // Read dt.items before the first await; the browser clears them afterwards.
  const entries = [...(dt.items || [])].map(i => (i.webkitGetAsEntry ? i.webkitGetAsEntry() : null));
  if (entries.length && entries.every(Boolean)) {
    for (const en of entries) await walk(en, "", out);
  } else {
    for (const f of dt.files) out.push({ file: f, path: f.name });
  }
  return out;
}

$("go").onclick = start;
$("cancel").onclick = () => { cancelled = true; activeXhrs.forEach(x => x.abort()); };
$("clear").onclick = () => {
  if (running) return;
  jobs.length = 0;
  $("list").innerHTML = "";
  $("overall").hidden = true;
  $("notice").hidden = true;
  refreshUI();
};

const picks = $("picks");
["dragenter", "dragover"].forEach(ev => document.addEventListener(ev, e => { e.preventDefault(); picks.classList.add("over"); }));
document.addEventListener("dragleave", e => { if (!e.relatedTarget) picks.classList.remove("over"); });
document.addEventListener("drop", async e => {
  e.preventDefault();
  picks.classList.remove("over");
  addItems(await collectDropped(e.dataTransfer));
});

// Default folder name = today's date; editable. The field appears when the box is ticked.
(function () {
  const d = new Date();
  const p = n => String(n).padStart(2, "0");
  const def = "Upload " + d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate());
  $("folderName").placeholder = def;
  $("folderName").value = def;
  $("useFolder").onchange = () => {
    $("folderName").hidden = !$("useFolder").checked;
    if ($("useFolder").checked) { $("folderName").focus(); $("folderName").select(); }
  };
})();
refreshUI();

/* ---------- laptop-to-phone browser ---------- */
let browsePath = "";
let browseLoaded = false;
let selectedDrive = "";
let libraryView = "browse";
const selectedDownloadItems = new Map();
const browseCache = new Map();
const browseScrollPositions = new Map();
let browseItemsData = [];
let browseRequestId = 0;
if ("scrollRestoration" in history) history.scrollRestoration = "manual";

function browseStateKey(drive, path) {
  const normalizedPath = String(path || "").replaceAll("\\", "/").replace(/^\/+|\/+$/g, "").toLowerCase();
  return drive.toUpperCase() + "/" + normalizedPath;
}

function scrollBrowsePathToEnd() {
  const pathLabel = $("browsePath");
  requestAnimationFrame(() => { pathLabel.scrollLeft = pathLabel.scrollWidth; });
}

function clearBrowseDriveState(drive) {
  const prefix = drive.toUpperCase() + "/";
  for (const key of browseCache.keys()) {
    if (key.startsWith(prefix)) browseCache.delete(key);
  }
  for (const key of browseScrollPositions.keys()) {
    if (key.startsWith(prefix)) browseScrollPositions.delete(key);
  }
}

function invalidateBrowseCacheForPath(drive, path) {
  const normalizedPath = String(path || "").replaceAll("\\", "/").replace(/^\/+|\/+$/g, "").toLowerCase();
  const parentPath = normalizedPath.includes("/") ? normalizedPath.slice(0, normalizedPath.lastIndexOf("/")) : "";
  const parentKey = browseStateKey(drive, parentPath);
  browseCache.delete(parentKey);
  if (!normalizedPath) return;

  const targetKey = browseStateKey(drive, normalizedPath);
  const descendantPrefix = targetKey + "/";
  for (const key of browseCache.keys()) {
    if (key === targetKey || key.startsWith(descendantPrefix)) browseCache.delete(key);
  }
  for (const key of browseScrollPositions.keys()) {
    if (key === targetKey || key.startsWith(descendantPrefix)) browseScrollPositions.delete(key);
  }
}

function csrfHeaders() {
  return { "Content-Type": "application/json", "X-CSRFToken": document.querySelector('meta[name="csrf-token"]')?.content || "" };
}

function loginRedirect() {
  const next = new URL(window.location.href);
  next.searchParams.set("mode", "phone");
  window.location.assign("/login?next=" + encodeURIComponent(next.pathname + next.search + next.hash));
}

function browseUrl(drive, path) {
  const url = new URL(window.location.href);
  url.searchParams.set("mode", "phone");
  if (drive) url.searchParams.set("drive", drive);
  else url.searchParams.delete("drive");
  if (path) url.searchParams.set("path", String(path).replaceAll("\\", "/"));
  else url.searchParams.delete("path");
  return url.pathname + url.search + url.hash;
}

function writeBrowseHistory(drive, path, replace = false) {
  const state = { sbmBrowse: { drive, path: String(path || "").replaceAll("\\", "/") } };
  const url = browseUrl(drive, path);
  if (replace) history.replaceState(state, "", url);
  else history.pushState(state, "", url);
}

function navigateBrowse(drive, path, options = {}) {
  const targetPath = String(path || "").replaceAll("\\", "/").replace(/^\/+|\/+$/g, "");
  const sameLocation = browseStateKey(drive, targetPath) === browseStateKey(selectedDrive, browsePath);
  if (!sameLocation) resetBrowseFilters();
  if (browseLoaded) {
    browseScrollPositions.set(browseStateKey(selectedDrive, browsePath), window.scrollY);
  }
  if (options.clearDriveCache) clearBrowseDriveState(drive);
  selectedDrive = drive;
  $("drivePicker").value = drive;
  if (!sameLocation) writeBrowseHistory(drive, targetPath);
  return loadBrowse(targetPath, { rememberCurrent: false, resetScroll: options.resetScroll });
}

function restoreBrowseFromHistory() {
  const params = new URLSearchParams(window.location.search);
  if (params.get("mode") !== "phone") {
    showTransferMode("upload");
    return;
  }
  showTransferMode("download");

  const drives = [...$("drivePicker").options].map(option => option.value);
  const requestedDrive = params.get("drive") || "";
  const drive = drives.find(candidate => candidate.toLowerCase() === requestedDrive.toLowerCase()) || drives[0];
  if (!drive) return;
  const path = params.get("path") || "";
  if (browseLoaded && browseStateKey(drive, path) !== browseStateKey(selectedDrive, browsePath)) resetBrowseFilters();
  if (browseLoaded) browseScrollPositions.set(browseStateKey(selectedDrive, browsePath), window.scrollY);
  selectedDrive = drive;
  $("drivePicker").value = drive;
  if (drive !== requestedDrive) writeBrowseHistory(drive, path, true);
  loadBrowse(path, { rememberCurrent: false });
}

function updateDownloadSelection() {
  const count = selectedDownloadItems.size;
  const visiblePaths = new Set(getVisibleBrowseItems().map(item => item.path));
  const hiddenCount = [...selectedDownloadItems.keys()].filter(path => !visiblePaths.has(path)).length;
  $("selectionSummary").textContent = count
    ? count + " item" + (count === 1 ? "" : "s") + " selected" + (hiddenCount ? ` (${hiddenCount} hidden by filters)` : "")
    : "Nothing selected";
  $("downloadSelected").disabled = count === 0;
  $("downloadSelected").textContent = count ? "Save " + count + " item" + (count === 1 ? "" : "s") + " to phone" : "Save to phone";
  $("shareSelected").disabled = count === 0 || libraryView !== "browse";
}

function getVisibleBrowseItems() {
  const query = $("browseSearch").value.trim().toLocaleLowerCase();
  const typeFilter = $("browseTypeFilter").value;
  const sortOrder = $("browseSort").value;
  const afterValue = $("browseModifiedAfter").value;
  const beforeValue = $("browseModifiedBefore").value;
  const after = afterValue ? new Date(`${afterValue}T00:00:00`).getTime() : null;
  const before = beforeValue ? new Date(`${beforeValue}T23:59:59.999`).getTime() : null;
  const minValue = $("browseMinSize").value;
  const maxValue = $("browseMaxSize").value;
  const minBytes = minValue === "" ? null : Number(minValue) * 1024 * 1024;
  const maxBytes = maxValue === "" ? null : Number(maxValue) * 1024 * 1024;
  const nameCompare = (left, right) => left.name.localeCompare(right.name, undefined, { sensitivity: "base", numeric: true });
  const filtered = browseItemsData.filter(item => {
    if (query && !item.name.toLocaleLowerCase().includes(query)) return false;
    if (typeFilter !== "all" && item.type !== typeFilter) return false;
    const modified = Number(item.modified_at || 0);
    if (after !== null && modified < after) return false;
    if (before !== null && modified > before) return false;
    if (minBytes !== null || maxBytes !== null) {
      if (item.type === "directory" || item.size == null) return false;
      if (minBytes !== null && item.size < minBytes) return false;
      if (maxBytes !== null && item.size > maxBytes) return false;
    }
    return true;
  });
  filtered.sort((left, right) => {
    if ((left.type === "directory") !== (right.type === "directory")) return left.type === "directory" ? -1 : 1;
    if (sortOrder === "modified_newest") return (right.modified_at || 0) - (left.modified_at || 0) || nameCompare(left, right);
    if (sortOrder === "modified_oldest") return (left.modified_at || 0) - (right.modified_at || 0) || nameCompare(left, right);
    if (sortOrder === "size_largest" && left.type !== "directory") return (right.size || 0) - (left.size || 0) || nameCompare(left, right);
    return nameCompare(left, right);
  });
  return filtered;
}

function resetBrowseFilters() {
  $("browseSearch").value = "";
  $("browseTypeFilter").value = "all";
  $("browseSort").value = "name";
  $("browseModifiedAfter").value = "";
  $("browseModifiedBefore").value = "";
  $("browseMinSize").value = "";
  $("browseMaxSize").value = "";
}

function renderBrowseItems() {
  const container = $("browseItems");
  const visibleItems = getVisibleBrowseItems();
  container.replaceChildren();
  browseMediaItems = visibleItems
    .filter(item => item.type === "image" || item.type === "video")
    .map(item => ({ ...item, drive: selectedDrive }));

  if (!visibleItems.length) {
    const empty = document.createElement("p");
    empty.className = "empty-folder";
    empty.textContent = browseItemsData.length ? "No items match these filters." : "This folder is empty.";
    container.append(empty);
    updateDownloadSelection();
    return;
  }

  for (const item of visibleItems) {
    const row = document.createElement("div");
    row.className = "browse-row";
    row.tabIndex = 0;
    row.setAttribute("role", "group");
    row.setAttribute("aria-label", item.type === "directory" ? "Folder " + item.name : "File " + item.name);

    const entry = document.createElement("div");
    entry.className = "browse-entry";
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.className = "browse-select";
    checkbox.checked = selectedDownloadItems.has(item.path);
    checkbox.setAttribute("aria-label", "Select " + item.name);
    checkbox.addEventListener("change", () => {
      if (checkbox.checked) selectedDownloadItems.set(item.path, item);
      else selectedDownloadItems.delete(item.path);
      updateDownloadSelection();
    });
    const name = document.createElement("span");
    name.className = "browse-name";
    name.textContent = item.name;
    const meta = document.createElement("span");
    meta.className = "browse-meta";
    meta.textContent = item.type === "directory" ? "Folder" : fmtSize(item.size);
    entry.append(name, meta);

    if (item.type === "image") {
      const thumb = document.createElement("img");
      thumb.className = "browse-thumb"; thumb.loading = "lazy"; thumb.alt = ""; thumb.src = item.thumbnail;
      row.append(thumb);
    } else {
      const kind = document.createElement("span");
      kind.className = "browse-kind";
      kind.setAttribute("aria-hidden", "true");
      kind.textContent = item.type === "directory" ? "▰" : item.type === "video" ? "▶" : "◇";
      row.append(kind);
    }
    const favorite = document.createElement("button");
    favorite.type = "button";
    favorite.className = "favorite-button";
    updateFavoriteButton(favorite, item);
    favorite.addEventListener("click", event => {
      event.stopPropagation();
      setFavorite(item, favorite);
    });
    row.append(entry, favorite);
    if (canRenameItems) row.append(createRenameButton(item, row));
    if (canDeleteFiles) row.append(createDeleteButton(item, row));
    row.append(checkbox);

    row.addEventListener("click", event => {
      if (event.target.closest("button, input, a")) return;
      openBrowseItem(item);
    });
    row.addEventListener("keydown", event => {
      if ((event.key === "Enter" || event.key === " ") && event.target === row) {
        event.preventDefault();
        openBrowseItem(item);
      }
    });
    container.append(row);
  }
  updateDownloadSelection();
}

async function loadBrowse(path = browsePath, options = {}) {
  const targetPath = String(path || "").replaceAll("\\", "/").replace(/^\/+|\/+$/g, "");
  const targetKey = browseStateKey(selectedDrive, targetPath);
  const currentKey = browseStateKey(selectedDrive, browsePath);
  if (options.rememberCurrent !== false && browseLoaded) {
    browseScrollPositions.set(currentKey, window.scrollY);
  }
  if (options.resetScroll) browseScrollPositions.delete(targetKey);
  const requestId = ++browseRequestId;
  $("browseStatus").textContent = "Loading files…";
  $("browseItems").replaceChildren();
  try {
    let data = options.force ? null : browseCache.get(targetKey);
    if (!data) {
      const response = await fetch("/api/browse?" + new URLSearchParams({ drive: selectedDrive, path: targetPath }));
      if (response.status === 401) return loginRedirect();
      if (!response.ok) throw new Error("Could not read this folder (" + response.status + ")");
      data = await response.json();
      if (requestId !== browseRequestId) return;
      browseCache.set(targetKey, data);
    }
    if (requestId !== browseRequestId) return;
    browsePath = data.path || "";
    browseItemsData = data.items || [];
    const pathLabel = $("browsePath");
    pathLabel.textContent = selectedDrive + (browsePath ? "\\" + browsePath.replaceAll("/", "\\") : "\\");
    pathLabel.title = pathLabel.textContent;
    scrollBrowsePathToEnd();
    $("browseUp").disabled = !browsePath;
    selectedDownloadItems.clear();
    renderBrowseItems();
    $("browseStatus").textContent = "";
    browseLoaded = true;
    const restoredScroll = options.resetScroll ? 0 : (browseScrollPositions.get(browseStateKey(selectedDrive, browsePath)) || 0);
    requestAnimationFrame(() => {
      if (requestId === browseRequestId && browseStateKey(selectedDrive, browsePath) === targetKey) {
        window.scrollTo(0, restoredScroll);
      }
    });
  } catch (error) {
    if (requestId === browseRequestId) $("browseStatus").textContent = error.message || "Could not load files.";
  }
}

function renderFavoriteItems(items) {
  favoriteMediaItems = items.filter(item => item.available && (item.type === "image" || item.type === "video"));
  const container = $("favoriteItems");
  container.replaceChildren();
  $("favoriteCount").textContent = items.length ? String(items.length) : "";
  if (!items.length) {
    const empty = document.createElement("p");
    empty.className = "empty-folder";
    empty.textContent = "No favorites yet. Star a file or folder while browsing.";
    container.append(empty);
    return;
  }
  for (const item of items) {
    const row = document.createElement("div");
    row.className = "browse-row favorite-row" + (item.available ? "" : " unavailable");
    row.tabIndex = 0;
    row.setAttribute("role", "group");
    row.setAttribute("aria-label", `${item.available ? "Favorite" : "Unavailable favorite"}: ${item.name}, ${item.drive}`);
    if (item.type === "image" && item.thumbnail) {
      const thumb = document.createElement("img");
      thumb.className = "browse-thumb"; thumb.loading = "lazy"; thumb.alt = ""; thumb.src = item.thumbnail;
      row.append(thumb);
    } else {
      const icon = document.createElement("span");
      icon.className = "favorite-kind";
      icon.setAttribute("aria-hidden", "true");
      icon.textContent = item.type === "directory" ? "▰" : item.type === "video" ? "▶" : "∙";
      row.append(icon);
    }
    const entry = document.createElement("div");
    entry.className = "browse-entry favorite-entry";
    const name = document.createElement("span"); name.className = "browse-name"; name.textContent = item.name;
    const meta = document.createElement("span"); meta.className = "browse-meta";
    meta.textContent = item.available
      ? `${item.drive} · ${item.type === "directory" ? "Folder" : item.size == null ? "File" : fmtSize(item.size)}`
      : `${item.drive} · Unavailable`;
    entry.append(name, meta);
    row.append(entry);

    const favorite = document.createElement("button");
    favorite.type = "button"; favorite.className = "favorite-button is-favorite";
    favorite.textContent = "★"; favorite.title = "Remove from favorites";
    favorite.setAttribute("aria-label", `Remove ${item.name} from favorites`);
    favorite.setAttribute("aria-pressed", "true");
    favorite.addEventListener("click", async event => {
      event.stopPropagation();
      await setFavorite(item, favorite);
    });
    row.append(favorite);
    if (canRenameItems && item.available) row.append(createRenameButton(item, row));
    if (canDeleteFiles && item.available) row.append(createDeleteButton(item, row));
    row.addEventListener("click", event => {
      if (event.target.closest("button, input, a") || !item.available) return;
      activateFavorite(item);
    });
    row.addEventListener("keydown", event => {
      if ((event.key === "Enter" || event.key === " ") && event.target === row && item.available) {
        event.preventDefault(); activateFavorite(item);
      }
    });
    container.append(row);
  }
}

function createDeleteButton(item, row) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "delete-button";
  button.textContent = "×";
  const kind = item.type === "directory" ? "folder" : "file";
  button.title = `Delete ${kind}`;
  button.setAttribute("aria-label", `Delete ${kind} ${item.name}`);
  button.addEventListener("click", event => {
    event.stopPropagation();
    deleteFile(item, row, button);
  });
  return button;
}

function createRenameButton(item, row) {
  const kind = item.type === "directory" ? "folder" : "file";
  const button = document.createElement("button");
  button.type = "button";
  button.className = "rename-button";
  button.textContent = "✎";
  button.title = `Rename ${kind}`;
  button.setAttribute("aria-label", `Rename ${kind} ${item.name}`);
  button.addEventListener("click", event => {
    event.stopPropagation();
    renamePath(item, row, button);
  });
  return button;
}

async function renamePath(item, row, button) {
  const drive = item.drive || selectedDrive;
  const kind = item.type === "directory" ? "folder" : "file";
  const currentName = item.name;
  const newName = window.prompt(`Rename ${kind}:\n${drive}\\${item.path.replaceAll("/", "\\")}`, currentName);
  if (newName === null || !newName.trim() || newName.trim() === currentName) return;
  button.disabled = true;
  const currentView = libraryView;
  try {
    const response = await fetch("/api/rename", {
      method: "POST",
      headers: csrfHeaders(),
      body: JSON.stringify({ drive, path: item.path, new_name: newName.trim() }),
    });
    if (response.status === 401) return loginRedirect();
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || `Could not rename this ${kind}.`);
    invalidateBrowseCacheForPath(drive, item.path);
    if (result.new_path) invalidateBrowseCacheForPath(drive, result.new_path);
    if (item.type !== "directory") {
      const wasSelected = selectedDownloadItems.has(item.path);
      selectedDownloadItems.delete(item.path);
      if (wasSelected && result.new_path) {
        selectedDownloadItems.set(result.new_path, { ...item, name: newName.trim(), path: result.new_path });
      }
      updateDownloadSelection();
    }
    if (currentView === "favorites") await loadFavorites();
    else if (drive === selectedDrive) await loadBrowse(browsePath, { force: true });
    const status = currentView === "favorites" ? $("favoritesStatus") : $("browseStatus");
    status.textContent = result.warning || `Renamed ${kind} ${currentName} to ${newName.trim()}.`;
  } catch (error) {
    const status = currentView === "favorites" ? $("favoritesStatus") : $("browseStatus");
    status.textContent = error.message || `Could not rename this ${kind}.`;
    if (button.isConnected) button.disabled = false;
  }
}

async function deleteFile(item, row, button) {
  const drive = item.drive || selectedDrive;
  const fullPath = drive + "\\" + item.path.replaceAll("/", "\\");
  const kind = item.type === "directory" ? "folder and all its contents" : "file";
  if (!window.confirm(`Permanently delete this ${kind}?\n\n${fullPath}\n\nThis cannot be undone.`)) return;
  const deletingFromPreview = row === null;
  const currentView = libraryView;
  button.disabled = true;
  try {
    const response = await fetch("/api/delete", {
      method: "POST",
      headers: csrfHeaders(),
      body: JSON.stringify({ drive, path: item.path }),
    });
    if (response.status === 401) return loginRedirect();
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || `Could not delete this ${item.type === "directory" ? "folder" : "file"}.`);
    invalidateBrowseCacheForPath(drive, item.path);
    selectedDownloadItems.delete(item.path);
    updateDownloadSelection();
    if (row) row.remove();
    if (deletingFromPreview) $("closePreview").click();
    const status = currentView === "favorites" ? $("favoritesStatus") : $("browseStatus");
    const confirmation = `Deleted ${item.name}${item.type === "directory" ? " and its contents" : ""}. Recorded under ${result.deleted_by}.`;
    if (deletingFromPreview) {
      if (currentView === "favorites") await loadFavorites();
      else if (drive === selectedDrive) await loadBrowse(browsePath);
    } else if (currentView === "favorites") {
      await loadFavorites();
    }
    status.textContent = confirmation;
  } catch (error) {
    const status = currentView === "favorites" ? $("favoritesStatus") : $("browseStatus");
    status.textContent = error.message || `Could not delete this ${item.type === "directory" ? "folder" : "file"}.`;
    if (button.isConnected) button.disabled = false;
  }
}

function activateFavorite(item) {
  if (item.type === "directory") {
    showLibraryView("browse");
    navigateBrowse(item.drive, item.path);
  } else if (item.type === "image" || item.type === "video") {
    selectedDrive = item.drive;
    $("drivePicker").value = selectedDrive;
    openPreview(item, favoriteMediaItems);
  } else {
    saveOne(item);
  }
}

async function loadFavorites() {
  $("favoritesStatus").textContent = "Loading favorites…";
  try {
    const response = await fetch("/api/favorites");
    if (response.status === 401) return loginRedirect();
    if (!response.ok) throw new Error("Could not load favorites (" + response.status + ")");
    const data = await response.json();
    renderFavoriteItems(data.items || []);
    $("favoritesStatus").textContent = "";
  } catch (error) {
    $("favoritesStatus").textContent = error.message || "Could not load favorites.";
  }
}

function showLibraryView(view) {
  libraryView = view;
  const favorites = view === "favorites";
  $("browseControls").hidden = favorites;
  $("favoritesPanel").hidden = !favorites;
  $("browseTab").classList.toggle("active", !favorites);
  $("favoritesTab").classList.toggle("active", favorites);
  $("browseTab").setAttribute("aria-selected", String(!favorites));
  $("favoritesTab").setAttribute("aria-selected", String(favorites));
  updateDownloadSelection();
  if (favorites) loadFavorites();
}

function updateFavoriteButton(button, item) {
  if (button.id === "previewFavorite") {
    updatePreviewFavoriteControl(item);
    return;
  }
  button.textContent = item.favorite ? "★" : "☆";
  button.classList.toggle("is-favorite", Boolean(item.favorite));
  button.setAttribute("aria-pressed", String(Boolean(item.favorite)));
  button.setAttribute("aria-label", (item.favorite ? "Remove " : "Add ") + item.name + " " + (item.favorite ? "from" : "to") + " favorites");
  button.title = item.favorite ? "Remove from favorites" : "Add to favorites";
}

async function setFavorite(item, button) {
  button.disabled = true;
  try {
    const response = await fetch("/api/favorites", {
      method: "POST",
      headers: csrfHeaders(),
      body: JSON.stringify({ drive: item.drive || selectedDrive, path: item.path, favorite: !item.favorite }),
    });
    if (response.status === 401) return loginRedirect();
    if (!response.ok) throw new Error("Could not update favorite (" + response.status + ")");
    const result = await response.json();
    item.favorite = result.favorite;
    updateFavoriteButton(button, item);
    loadFavorites();
  } catch (error) {
    $("browseStatus").textContent = error.message || "Could not update favorite.";
  } finally {
    button.disabled = false;
  }
}

function openBrowseItem(item) {
  if (item.type === "directory") navigateBrowse(selectedDrive, item.path);
  else if (item.type === "image" || item.type === "video") openPreview(item, browseMediaItems);
  else saveOne(item);
}

function showTransferMode(mode) {
  const uploading = mode === "upload";
  $("uploadMode").hidden = !uploading;
  $("downloadMode").hidden = uploading;
  $("uploadTab").classList.toggle("active", uploading);
  $("downloadTab").classList.toggle("active", !uploading);
  $("uploadTab").setAttribute("aria-selected", String(uploading));
  $("downloadTab").setAttribute("aria-selected", String(!uploading));
  if (!uploading && !browseLoaded) loadDrives();
}

async function loadDrives() {
  $("browseStatus").textContent = "Finding fixed drives…";
  try {
    const response = await fetch("/api/drives");
    if (response.status === 401) return loginRedirect();
    if (!response.ok) throw new Error("Could not list drives (" + response.status + ")");
    const data = await response.json();
    const picker = $("drivePicker"); picker.replaceChildren();
    for (const drive of data.drives) {
      const option = document.createElement("option"); option.value = drive.id; option.textContent = drive.label; picker.append(option);
    }
    if (!data.drives.length) throw new Error("No accessible fixed drives were found.");
    const params = new URLSearchParams(window.location.search);
    const requestedDrive = params.get("drive") || "";
    selectedDrive = data.drives.find(drive => drive.id.toLowerCase() === requestedDrive.toLowerCase())?.id || data.drives[0].id;
    picker.value = selectedDrive;
    const requestedPath = params.get("path") || "";
    writeBrowseHistory(selectedDrive, requestedPath, true);
    await loadBrowse(requestedPath, { rememberCurrent: false });
  } catch (error) { $("browseStatus").textContent = error.message || "Could not find drives."; }
}

function previewKey(item) {
  return (item.drive || selectedDrive) + "|" + item.path;
}

function updatePreviewNavigation() {
  const hasPrevious = previewMediaIndex > 0;
  const hasNext = previewMediaIndex >= 0 && previewMediaIndex < previewMediaItems.length - 1;
  $("previousMedia").hidden = previewMediaItems.length < 2;
  $("nextMedia").hidden = previewMediaItems.length < 2;
  $("previousMedia").disabled = !hasPrevious;
  $("nextMedia").disabled = !hasNext;
}

function previewMediaUrl(item) {
  const url = new URL("/api/preview", window.location.href);
  url.searchParams.set("drive", item.drive || selectedDrive);
  url.searchParams.set("path", item.path);
  return url.toString();
}

function previewStatus(message) {
  const statusId = libraryView === "favorites" ? "favoritesStatus" : "browseStatus";
  $(statusId).textContent = message;
}

function recordPreviewAudit(item, requestId) {
  fetch("/api/audit/preview", {
    method: "POST",
    headers: csrfHeaders(),
    body: JSON.stringify({ drive: item.drive || selectedDrive, path: item.path }),
  }).then(response => {
    if (response.status === 401) {
      loginRedirect();
      throw new Error("Please sign in again to preview this video.");
    }
    if (!response.ok) throw new Error("The preview could not be recorded (" + response.status + ").");
  }).catch(error => {
    if (requestId === previewRequestId && !$("previewModal").hidden) {
      previewStatus(error.message || "The preview could not be recorded.");
    }
  });
}

function updateImageZoomControls() {
  const controls = $("previewZoomControls");
  const state = imageZoomState;
  controls.hidden = !state;
  if (!state) return;
  const zoomText = `${Math.round(state.scale * 100)}%`;
  $("zoomReset").textContent = state.scale === 1 ? "1x" : zoomText;
  $("zoomReset").setAttribute("aria-label", `Reset zoom, currently ${zoomText}`);
  $("zoomOut").disabled = state.scale <= 1.01;
  $("zoomIn").disabled = state.scale >= MAX_IMAGE_ZOOM - 0.01;
}

function clampImageOffset(state, x, y, scale = state.scale) {
  const stage = $("previewContent");
  const maxX = Math.max(0, (state.image.offsetWidth * scale - stage.clientWidth) / 2);
  const maxY = Math.max(0, (state.image.offsetHeight * scale - stage.clientHeight) / 2);
  return {
    x: Math.max(-maxX, Math.min(maxX, x)),
    y: Math.max(-maxY, Math.min(maxY, y)),
  };
}

function applyImageZoom(scale, x, y) {
  const state = imageZoomState;
  if (!state) return;
  state.scale = Math.max(1, Math.min(MAX_IMAGE_ZOOM, scale));
  if (state.scale <= 1.01) {
    state.scale = 1;
    x = 0;
    y = 0;
  }
  const bounded = clampImageOffset(state, x, y);
  state.x = bounded.x;
  state.y = bounded.y;
  state.image.style.transform = state.scale === 1
    ? ""
    : `translate(${state.x}px, ${state.y}px) scale(${state.scale})`;
  state.image.classList.toggle("is-zoomed", state.scale > 1);
  updateImageZoomControls();
}

function zoomImageAt(nextScale, clientX, clientY) {
  const state = imageZoomState;
  if (!state) return;
  const stage = $("previewContent");
  const rect = stage.getBoundingClientRect();
  const focalX = (clientX ?? rect.left + rect.width / 2) - rect.left - rect.width / 2;
  const focalY = (clientY ?? rect.top + rect.height / 2) - rect.top - rect.height / 2;
  const scale = Math.max(1, Math.min(MAX_IMAGE_ZOOM, nextScale));
  const imageX = (focalX - state.x) / state.scale;
  const imageY = (focalY - state.y) / state.scale;
  applyImageZoom(scale, focalX - imageX * scale, focalY - imageY * scale);
  if (scale > 1 && !state.sourceRequested) loadFullResolutionImage(state);
}

function loadFullResolutionImage(state) {
  state.sourceRequested = true;
  const url = new URL("/api/image-preview/source", window.location.href);
  url.searchParams.set("drive", state.item.drive || selectedDrive);
  url.searchParams.set("path", state.item.path);
  const sourceImage = new Image();
  state.sourceImage = sourceImage;
  sourceImage.onload = () => {
    if (imageZoomState !== state) return;
    state.image.src = sourceImage.src;
    state.sourceImage = null;
  };
  sourceImage.onerror = () => {
    if (imageZoomState !== state || state.sourceFailed) return;
    state.sourceFailed = true;
    state.sourceImage = null;
    previewStatus("Full-resolution zoom could not load; using the fast preview.");
  };
  sourceImage.src = url.toString();
}

function bindImageZoom(item, image) {
  const content = $("previewContent");
  imageZoomState = {
    item, image, scale: 1, x: 0, y: 0,
    sourceRequested: false, sourceFailed: false, gesture: null,
    lastTapAt: 0, mousePan: null,
  };
  content.classList.add("image-preview-active");
  image.classList.add("preview-zoomable");

  image.addEventListener("load", () => {
    if (imageZoomState === null || imageZoomState.image !== image) return;
    applyImageZoom(imageZoomState.scale, imageZoomState.x, imageZoomState.y);
  });

  image.addEventListener("touchstart", event => {
    const state = imageZoomState;
    if (!state || state.image !== image) return;
    if (event.touches.length >= 2) {
      const first = event.touches[0], second = event.touches[1];
      const stageRect = content.getBoundingClientRect();
      const centerX = (first.clientX + second.clientX) / 2 - stageRect.left - stageRect.width / 2;
      const centerY = (first.clientY + second.clientY) / 2 - stageRect.top - stageRect.height / 2;
      const distance = Math.hypot(first.clientX - second.clientX, first.clientY - second.clientY);
      state.gesture = {
        type: "pinch", distance, scale: state.scale, x: state.x, y: state.y,
        imageX: (centerX - state.x) / state.scale,
        imageY: (centerY - state.y) / state.scale,
      };
      previewTouchStart = null;
      event.preventDefault();
    } else if (event.touches.length === 1) {
      const touch = event.touches[0];
      state.gesture = {
        type: state.scale > 1 ? "pan" : "tap",
        clientX: touch.clientX, clientY: touch.clientY,
        x: state.x, y: state.y, moved: false, startedAt: performance.now(),
      };
    }
  }, { passive: false });

  image.addEventListener("touchmove", event => {
    const state = imageZoomState;
    if (!state || state.image !== image || !state.gesture) return;
    const gesture = state.gesture;
    if (event.touches.length >= 2) {
      if (gesture.type !== "pinch") return;
      const first = event.touches[0], second = event.touches[1];
      const stageRect = content.getBoundingClientRect();
      const centerX = (first.clientX + second.clientX) / 2 - stageRect.left - stageRect.width / 2;
      const centerY = (first.clientY + second.clientY) / 2 - stageRect.top - stageRect.height / 2;
      const distance = Math.hypot(first.clientX - second.clientX, first.clientY - second.clientY);
      const scale = Math.max(1, Math.min(MAX_IMAGE_ZOOM, gesture.scale * distance / Math.max(1, gesture.distance)));
      applyImageZoom(scale, centerX - gesture.imageX * scale, centerY - gesture.imageY * scale);
      if (scale > 1 && !state.sourceRequested) loadFullResolutionImage(state);
      event.preventDefault();
      return;
    }
    if (event.touches.length === 1 && state.scale > 1 && gesture.type !== "pinch") {
      const touch = event.touches[0];
      const dx = touch.clientX - gesture.clientX;
      const dy = touch.clientY - gesture.clientY;
      if (Math.abs(dx) + Math.abs(dy) > 3) gesture.moved = true;
      gesture.type = "pan";
      applyImageZoom(state.scale, gesture.x + dx, gesture.y + dy);
      event.preventDefault();
    }
  }, { passive: false });

  image.addEventListener("touchend", event => {
    const state = imageZoomState;
    if (!state || state.image !== image) return;
    if (event.touches.length === 1 && state.scale > 1 && state.gesture?.type === "pinch") {
      const touch = event.touches[0];
      state.gesture = { type: "pan", clientX: touch.clientX, clientY: touch.clientY, x: state.x, y: state.y, moved: false };
      return;
    }
    if (event.touches.length) return;
    const gesture = state.gesture;
    state.gesture = null;
    if (!gesture || gesture.type !== "tap" || gesture.moved || event.changedTouches.length !== 1) return;
    const touch = event.changedTouches[0];
    if (Math.hypot(touch.clientX - gesture.clientX, touch.clientY - gesture.clientY) > 14) {
      state.lastTapAt = 0;
      return;
    }
    const now = performance.now();
    if (now - state.lastTapAt < 320) {
      state.lastTapAt = 0;
      zoomImageAt(state.scale > 1 ? 1 : 2.25, touch.clientX, touch.clientY);
    } else {
      state.lastTapAt = now;
    }
  }, { passive: true });

  image.addEventListener("touchcancel", () => {
    if (imageZoomState?.image === image) imageZoomState.gesture = null;
  }, { passive: true });

  image.addEventListener("wheel", event => {
    if (!imageZoomState || imageZoomState.image !== image) return;
    event.preventDefault();
    zoomImageAt(imageZoomState.scale * (event.deltaY < 0 ? 1.2 : 1 / 1.2), event.clientX, event.clientY);
  }, { passive: false });

  image.addEventListener("pointerdown", event => {
    const state = imageZoomState;
    if (!state || state.image !== image || event.pointerType !== "mouse" || state.scale <= 1 || event.button !== 0) return;
    state.mousePan = { pointerId: event.pointerId, clientX: event.clientX, clientY: event.clientY, x: state.x, y: state.y };
    image.setPointerCapture(event.pointerId);
    event.preventDefault();
  });
  image.addEventListener("pointermove", event => {
    const state = imageZoomState;
    if (!state?.mousePan || state.mousePan.pointerId !== event.pointerId) return;
    applyImageZoom(state.scale, state.mousePan.x + event.clientX - state.mousePan.clientX,
      state.mousePan.y + event.clientY - state.mousePan.clientY);
  });
  const clearMousePan = event => {
    if (imageZoomState?.mousePan?.pointerId === event.pointerId) imageZoomState.mousePan = null;
  };
  image.addEventListener("pointerup", clearMousePan);
  image.addEventListener("pointercancel", clearMousePan);
  updateImageZoomControls();
}

function clearPreviewMedia() {
  const content = $("previewContent");
  if (imageZoomState?.sourceImage) {
    imageZoomState.sourceImage.onload = null;
    imageZoomState.sourceImage.onerror = null;
    imageZoomState.sourceImage.removeAttribute("src");
  }
  imageZoomState = null;
  content.classList.remove("image-preview-active");
  $("previewZoomControls").hidden = true;
  const video = content.querySelector("video");
  if (video) {
    video.pause();
    video.removeAttribute("src");
    video.load();
  }
  content.replaceChildren();
}

function loadVideoPreview(item, requestId) {
  setActivePreviewItem(item);
  const media = document.createElement("video");
  media.controls = true;
  media.preload = "metadata";
  media.src = previewMediaUrl(item);
  // Leave playsinline unset: iPhone Safari opens its native player when Play is tapped.
  media.addEventListener("webkitbeginfullscreen", () => { previewVideoFullscreen = true; });
  media.addEventListener("webkitendfullscreen", () => { previewVideoFullscreen = false; });
  media.addEventListener("error", () => {
    if (requestId !== previewRequestId) return;
    previewStatus("This video could not be played. It may use a format Safari does not support.");
  }, { once: true });
  $("previewContent").replaceChildren(media);
  recordPreviewAudit(item, requestId);
}

async function openPreview(item, mediaItems = []) {
  previewMediaItems = mediaItems.length ? mediaItems : [item];
  previewMediaIndex = previewMediaItems.findIndex(candidate => previewKey(candidate) === previewKey(item));
  if (previewMediaIndex < 0) {
    previewMediaItems = [item];
    previewMediaIndex = 0;
  }
  const modal = $("previewModal");
  const deleteButton = $("previewDelete");
  if (deleteButton) deleteButton.disabled = false;
  previewReturnFocus = document.activeElement;
  lockPreviewBackground();
  modal.hidden = false;
  clearPreviewMedia();
  previewVideoFullscreen = false;
  setActivePreviewItem(item);
  updatePreviewNavigation();
  updatePreviewFavoriteControl(item);
  if (!document.fullscreenElement && document.fullscreenEnabled && typeof modal.requestFullscreen === "function") {
    try {
      const fullscreenRequest = modal.requestFullscreen({ navigationUI: "hide" });
      if (fullscreenRequest?.catch) fullscreenRequest.catch(() => {});
    } catch (_) {
      // Keep the viewport-filling preview if native fullscreen is unavailable.
    }
  }
  $("closePreview").focus({ preventScroll: true });
  await loadPreviewItem(item);
}

function updatePreviewFavoriteControl(item) {
  const button = $("previewFavorite");
  if (!button) return;
  const favorite = Boolean(item?.favorite);
  button.classList.toggle("is-favorite", favorite);
  button.setAttribute("aria-pressed", String(favorite));
  button.setAttribute("aria-label", favorite ? "Remove from favorites" : "Add to favorites");
  button.title = favorite ? "Remove from favorites" : "Add to favorites";
}

function setActivePreviewItem(item) {
  previewItem = item;
  updatePreviewFavoriteControl(item);
  $("previewName").textContent = previewMediaItems.length > 1
    ? `${item.name} · ${previewMediaIndex + 1} of ${previewMediaItems.length}` : item.name;
  $("savePreview").onclick = () => saveOne(item);
  if ($("previewDelete")) {
    $("previewDelete").setAttribute("aria-label", "Delete " + item.name);
    $("previewDelete").title = item.type === "directory" ? "Delete folder" : "Delete file";
  }
}

async function loadPreviewItem(item) {
  const requestId = ++previewRequestId;
  clearPreviewMedia();
  try {
    if (item.type === "video") {
      loadVideoPreview(item, requestId);
      return;
    }
    const drive = item.drive || selectedDrive;
    const response = await fetch("/api/audit/preview", { method: "POST", headers: csrfHeaders(), body: JSON.stringify({ drive, path: item.path }) });
    if (response.status === 401) return loginRedirect();
    if (!response.ok) throw new Error("Preview could not be opened (" + response.status + ")");
    const result = await response.json();
    if (requestId !== previewRequestId) return;
    setActivePreviewItem(item);
    const content = $("previewContent");
    const media = document.createElement("img");
    media.alt = item.name;
    media.draggable = false;
    bindImageZoom(item, media);
    media.src = result.url;
    content.append(media);
  } catch (error) {
    if (requestId === previewRequestId) $("browseStatus").textContent = error.message || "Could not open preview.";
  }
}

function movePreviewMedia(direction) {
  const nextIndex = previewMediaIndex + direction;
  if (nextIndex < 0 || nextIndex >= previewMediaItems.length) return;
  previewMediaIndex = nextIndex;
  updatePreviewNavigation();
  const item = previewMediaItems[previewMediaIndex];
  setActivePreviewItem(item);
  loadPreviewItem(item);
}

async function saveOne(item) {
  try {
    const drive = item.drive || selectedDrive;
    const response = await fetch("/api/download/ticket", { method: "POST", headers: csrfHeaders(), body: JSON.stringify({ drive, path: item.path }) });
    if (response.status === 401) return loginRedirect();
    if (!response.ok) throw new Error("Download could not be prepared (" + response.status + ")");
    const ticket = await response.json(); window.location.assign(ticket.url);
  } catch (error) { $("browseStatus").textContent = error.message || "Could not start the download."; }
}

$("previousMedia").addEventListener("click", () => movePreviewMedia(-1));
$("nextMedia").addEventListener("click", () => movePreviewMedia(1));
$("zoomIn").addEventListener("click", () => {
  if (imageZoomState) zoomImageAt(imageZoomState.scale * 1.5);
});
$("zoomOut").addEventListener("click", () => {
  if (imageZoomState) zoomImageAt(imageZoomState.scale / 1.5);
});
$("zoomReset").addEventListener("click", () => {
  if (imageZoomState) zoomImageAt(1);
});
$("previewFavorite").addEventListener("click", () => {
  if (previewItem) setFavorite(previewItem, $("previewFavorite"));
});
if ($("previewDelete")) {
  $("previewDelete").addEventListener("click", () => {
    if (canDeleteFiles && previewItem) deleteFile(previewItem, null, $("previewDelete"));
  });
}
$("closePreview").addEventListener("click", () => {
  const modal = $("previewModal");
  const wasFullscreen = document.fullscreenElement === modal;
  previewRequestId++;
  clearPreviewMedia();
  modal.hidden = true;
  previewMediaItems = [];
  previewMediaIndex = -1;
  previewItem = null;
  previewVideoFullscreen = false;
  updatePreviewNavigation();
  const restorePage = () => {
    unlockPreviewBackground();
    if (previewReturnFocus?.isConnected) previewReturnFocus.focus({ preventScroll: true });
    previewReturnFocus = null;
  };
  if (wasFullscreen && typeof document.exitFullscreen === "function") {
    try {
      const exitRequest = document.exitFullscreen();
      if (exitRequest?.then) {
        exitRequest.then(restorePage, restorePage);
        return;
      }
    } catch (_) {
      // Restore page state even if the browser cannot leave fullscreen cleanly.
    }
  }
  restorePage();
});
$("previewModal").addEventListener("click", event => { if (event.target === $("previewModal")) $("closePreview").click(); });
$("previewModal").addEventListener("keydown", event => {
  if (event.key === "ArrowLeft" && previewMediaItems.length > 1) { event.preventDefault(); movePreviewMedia(-1); }
  if (event.key === "ArrowRight" && previewMediaItems.length > 1) { event.preventDefault(); movePreviewMedia(1); }
  if (imageZoomState && (event.key === "+" || event.key === "=")) { event.preventDefault(); zoomImageAt(imageZoomState.scale * 1.5); }
  if (imageZoomState && event.key === "-") { event.preventDefault(); zoomImageAt(imageZoomState.scale / 1.5); }
  if (imageZoomState && event.key === "0") { event.preventDefault(); zoomImageAt(1); }
  if (event.key === "Escape") {
    const video = $("previewContent").querySelector("video");
    if (video && (document.fullscreenElement === video || previewVideoFullscreen || video.webkitDisplayingFullscreen)) return;
    event.preventDefault(); $("closePreview").click();
  }
});
document.addEventListener("fullscreenchange", () => {
  const modal = $("previewModal");
  if (modal.hidden) return;
  const video = $("previewContent").querySelector("video");
  if (video) {
    previewVideoFullscreen = document.fullscreenElement === video || Boolean(video.webkitDisplayingFullscreen);
    // Video fullscreen is a presentation change, not a request to close SBM's preview.
    return;
  }
  if (document.fullscreenElement !== modal) $("closePreview").click();
});
let previewTouchStart = null;
$("previewContent").addEventListener("touchstart", event => {
  if (event.touches.length !== 1 || (imageZoomState && imageZoomState.scale > 1.01)) {
    previewTouchStart = null;
    return;
  }
  if (previewMediaItems.length > 1) previewTouchStart = event.touches[0].clientX;
}, { passive: true });
$("previewContent").addEventListener("touchend", event => {
  if (previewTouchStart === null || !event.changedTouches.length) return;
  const delta = event.changedTouches[0].clientX - previewTouchStart;
  previewTouchStart = null;
  if (imageZoomState && imageZoomState.scale > 1.01) return;
  if (Math.abs(delta) >= 45) movePreviewMedia(delta < 0 ? 1 : -1);
}, { passive: true });

$("uploadTab").addEventListener("click", () => showTransferMode("upload"));
$("downloadTab").addEventListener("click", () => showTransferMode("download"));
$("browseTab").addEventListener("click", () => showLibraryView("browse"));
$("favoritesTab").addEventListener("click", () => showLibraryView("favorites"));
document.querySelectorAll("[data-library-layout]").forEach(button => {
  button.addEventListener("click", () => setLibraryLayout(button.dataset.libraryLayout));
});
setLibraryLayout(libraryLayout, false);
window.addEventListener("resize", scrollBrowsePathToEnd);
document.querySelectorAll("#browseSearch, #browseModifiedAfter, #browseModifiedBefore, #browseMinSize, #browseMaxSize").forEach(input => {
  input.addEventListener("input", renderBrowseItems);
});
document.querySelectorAll("#browseTypeFilter, #browseSort").forEach(select => {
  select.addEventListener("change", renderBrowseItems);
});
$("clearBrowseFilters").addEventListener("click", () => {
  resetBrowseFilters();
  renderBrowseItems();
  $("browseSearch").focus();
});
$("drivePicker").addEventListener("change", () => {
  navigateBrowse($("drivePicker").value, "", { clearDriveCache: true, resetScroll: true });
  selectedDownloadItems.clear();
});
$("refreshFiles").addEventListener("click", () => loadBrowse(browsePath, { force: true }));
$("browseHome").addEventListener("click", () => navigateBrowse(selectedDrive, ""));
$("browseUp").addEventListener("click", () => {
  const parts = browsePath.split("/").filter(Boolean);
  parts.pop();
  navigateBrowse(selectedDrive, parts.join("/"));
});
window.addEventListener("popstate", restoreBrowseFromHistory);
$("downloadSelected").addEventListener("click", async () => {
  const selected = [...selectedDownloadItems.values()];
  if (!selected.length) return;
  if (selected.length === 1 && selected[0].type !== "directory") {
    await saveOne(selected[0]);
    return;
  }

  const button = $("downloadSelected");
  button.disabled = true;
  button.textContent = "Preparing ZIP…";
  $("browseStatus").textContent = "Preparing a ZIP for download…";
  try {
    const response = await fetch("/api/download/archive", {
      method: "POST",
      headers: csrfHeaders(),
      body: JSON.stringify({ drive: selectedDrive, base: browsePath, paths: selected.map(item => item.path) }),
    });
    if (response.status === 401) return loginRedirect();
    if (!response.ok) throw new Error("Could not prepare the ZIP (" + response.status + ")");
    const archive = await response.json();
    $("browseStatus").textContent = "Starting download…";
    window.location.assign(archive.url);
  } catch (error) {
    $("browseStatus").textContent = error.message || "Could not prepare the download.";
  } finally {
    button.disabled = false;
    updateDownloadSelection();
  }
});

async function copyText(value) {
  try {
    await navigator.clipboard.writeText(value);
  } catch (_) {
    const input = document.createElement("textarea");
    input.value = value; input.style.position = "fixed"; input.style.opacity = "0";
    document.body.append(input); input.select(); document.execCommand("copy"); input.remove();
  }
}

function openShareDialog() {
  const selected = [...selectedDownloadItems.values()];
  if (!selected.length) return;
  $("shareSelectionSummary").textContent = `${selected.length} selected item${selected.length === 1 ? "" : "s"} from ${selectedDrive}. Selected folders include their current contents.`;
  $("shareDialogStatus").textContent = "The link grants read-only access to these items.";
  $("createdShareLink").hidden = true;
  $("sharePasscode").value = "";
  $("createShare").disabled = false;
  $("createShare").textContent = "Create link";
  $("shareDialog").showModal();
}

async function createShareFromSelection(event) {
  event.preventDefault();
  const button = $("createShare");
  button.disabled = true;
  $("shareDialogStatus").textContent = "Creating a secure link…";
  try {
    const response = await fetch("/api/share-links", {
      method: "POST",
      headers: csrfHeaders(),
      body: JSON.stringify({
        expires_in_days: Number($("shareExpiry").value),
        passcode: $("sharePasscode").value,
        items: [...selectedDownloadItems.values()].map(item => ({drive: selectedDrive, path: item.path})),
      }),
    });
    if (response.status === 401) return loginRedirect();
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "Could not create a share link.");
    $("shareLinkValue").value = result.url;
    $("createdShareLink").hidden = false;
    $("shareDialogStatus").textContent = `Link expires ${new Date(result.expires_at).toLocaleString()}. Save it now; SBM stores only a hash of the secret.`;
    $("createShare").textContent = "Link created";
    await copyText(result.url);
    $("shareLinksPanel").open = true;
    await loadShareLinks();
  } catch (error) {
    $("shareDialogStatus").textContent = error.message || "Could not create a share link.";
    button.disabled = false;
  }
}

async function loadShareLinks() {
  const status = $("shareLinksStatus");
  status.textContent = "Loading links…";
  try {
    const response = await fetch("/api/share-links");
    if (response.status === 401) return loginRedirect();
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || "Could not load share links.");
    renderShareLinks(data.shares || []);
    status.textContent = "";
  } catch (error) { status.textContent = error.message || "Could not load share links."; }
}

function renderShareLinks(shares) {
  const container = $("shareLinksList");
  container.replaceChildren();
  if (!shares.length) {
    const empty = document.createElement("p"); empty.className = "hint";
    empty.textContent = "You have not created any share links yet."; container.append(empty); return;
  }
  for (const share of shares) {
    const card = document.createElement("article"); card.className = "share-link-row";
    const heading = document.createElement("div"); heading.className = "share-link-heading";
    const title = document.createElement("strong");
    title.textContent = share.entries.map(entry => `${entry.name} (${entry.drive})`).join(", ");
    const state = document.createElement("span"); state.className = `share-state ${share.status}`; state.textContent = share.status;
    heading.append(title, state);
    const info = document.createElement("p"); info.className = "hint";
    info.textContent = `Expires ${new Date(share.expires_at).toLocaleString()} · ${share.views} views · ${share.previews} previews · ${share.downloads} file downloads${share.has_passcode ? " · passcode protected" : ""}`;
    const actions = document.createElement("div"); actions.className = "share-link-actions";
    if (share.status === "active") {
      const copy = document.createElement("button"); copy.type = "button"; copy.textContent = "Copy replacement link";
      copy.title = "Rotates the secret and invalidates the previously copied link";
      copy.addEventListener("click", async () => {
        copy.disabled = true;
        try {
          const response = await fetch(`/api/share-links/${share.id}/refresh`, {method:"POST", headers:csrfHeaders(), body:"{}"});
          const result = await response.json(); if (!response.ok) throw new Error(result.error || "Could not refresh link.");
          await copyText(result.url); $("shareLinksStatus").textContent = "A replacement link was copied. The previous link no longer works.";
        } catch (error) { $("shareLinksStatus").textContent = error.message; }
        copy.disabled = false;
      });
      const revoke = document.createElement("button"); revoke.type = "button"; revoke.textContent = "Revoke";
      revoke.addEventListener("click", async () => {
        if (!window.confirm("Revoke this link now? Anyone using it will lose access.")) return;
        revoke.disabled = true;
        try {
          const response = await fetch(`/api/share-links/${share.id}/revoke`, {method:"POST", headers:csrfHeaders(), body:"{}"});
          const result = await response.json(); if (!response.ok) throw new Error(result.error || "Could not revoke link.");
          await loadShareLinks();
        } catch (error) { $("shareLinksStatus").textContent = error.message; revoke.disabled = false; }
      });
      actions.append(copy, revoke);
    }
    const details = document.createElement("details"); details.className = "share-activity";
    const summary = document.createElement("summary"); summary.textContent = "Recent activity"; details.append(summary);
    details.addEventListener("toggle", async () => {
      if (!details.open || details.dataset.loaded) return;
      details.dataset.loaded = "true";
      const response = await fetch(`/api/share-links/${share.id}/events`);
      const result = await response.json();
      const list = document.createElement("ul");
      for (const event of (result.events || [])) {
        const line = document.createElement("li");
        line.textContent = `${event.action} · ${event.drive || ""} ${event.path || ""} · ${new Date(event.created_at).toLocaleString()}`;
        list.append(line);
      }
      if (!list.childElementCount) { const line = document.createElement("li"); line.textContent = "No recipient activity yet."; list.append(line); }
      details.append(list);
    });
    card.append(heading, info, actions, details); container.append(card);
  }
}

$("shareSelected").addEventListener("click", openShareDialog);
$("shareForm").addEventListener("submit", createShareFromSelection);
for (const id of ["shareDialogClose", "cancelShare"]) {
  $(id).addEventListener("click", () => $("shareDialog").close());
}
$("copyShareLink").addEventListener("click", async () => {
  await copyText($("shareLinkValue").value);
  $("shareDialogStatus").textContent = "Share link copied.";
});
$("shareLinksPanel").addEventListener("toggle", () => {
  if ($("shareLinksPanel").open) loadShareLinks();
});

if (new URLSearchParams(location.search).get("mode") === "phone") showTransferMode("download");
