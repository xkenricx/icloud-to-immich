(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

  // ---------- small storage helpers (never let storage errors break the page) ----------
  const store = {
    get(k) { try { return localStorage.getItem(k); } catch (_) { return null; } },
    set(k, v) { try { localStorage.setItem(k, v); } catch (_) { /* private mode etc. */ } },
    del(k) { try { localStorage.removeItem(k); } catch (_) { /* ignore */ } },
  };

  // ---------- access key: from the link, else remembered from last time ----------
  let TOKEN = new URLSearchParams(location.hash.slice(1)).get("t") || store.get("i2i-key") || "";

  // ---------- this browser's private session on the server ----------
  // Each browser gets its own session (own Immich + iCloud sign-in), so several
  // people can use one server at once. crypto.getRandomValues works on plain
  // http:// home-network addresses (randomUUID doesn't).
  const newId = () => Array.from(crypto.getRandomValues(new Uint8Array(16)),
    (b) => b.toString(16).padStart(2, "0")).join("");
  let SID = store.get("i2i-sid");
  if (!/^[A-Za-z0-9_-]{16,64}$/.test(SID || "")) { SID = newId(); store.set("i2i-sid", SID); }
  const myRuns = () => { try { return JSON.parse(store.get("i2i-runs") || "[]"); } catch (_) { return []; } };
  function rememberRun(id) {
    if (!id) return;
    const runs = myRuns();
    if (!runs.includes(id)) { runs.unshift(id); store.set("i2i-runs", JSON.stringify(runs.slice(0, 10))); }
  }
  let immichMode = "account";   // "account" (email + password) or "key" (API key)

  let S = null;              // latest server snapshot
  let editingImmich = false;
  let lastActive = null;
  let deletePreview = null;  // {count, bytes}
  let scopeTimer = null, scopePending = true, scopeReady = false;
  let autoScanned = false, stopped = false, failCount = 0, prefilled = false;
  let lastIcloudStatus = null, scanErr = "", scanAskedAt = 0;

  // ---------- helpers ----------
  async function api(path, body, token = TOKEN) {
    if (path === "/api/state") path += `?runs=${encodeURIComponent(myRuns().join(","))}`;
    const r = await fetch(path, {
      method: body === undefined ? "GET" : "POST",
      headers: { "X-Token": token, "X-Session": SID, "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const data = await r.json().catch(() => ({}));
    if (r.status === 403) { const e = new Error("bad-key"); e.badKey = true; throw e; }
    if (!r.ok) throw new Error(data.error || `Something went wrong (${r.status}).`);
    return data;
  }
  const size = (n) => {
    if (!n) return "0 MB";
    const u = ["B", "KB", "MB", "GB", "TB"]; let i = 0;
    while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
    return `${n.toFixed(i >= 3 ? 1 : 0)} ${u[i]}`;
  };
  const num = (n) => (n ?? 0).toLocaleString();
  const dur = (s) => {
    if (!isFinite(s) || s <= 0) return "";
    if (s < 90) { const n = Math.max(1, Math.round(s)); return `${n} second${n === 1 ? "" : "s"}`; }
    if (s < 5400) return `${Math.round(s / 60)} minutes`;
    return `${(s / 3600).toFixed(1)} hours`;
  };
  const pct = (a, b) => (b ? Math.min(100, (100 * a) / b) : 0);
  const show = (el, on) => { el.hidden = !on; };
  const iso = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  const escapeHtml = (s) => String(s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  function bindForm(form, fn) {
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const btn = form.querySelector("button[type=submit]");
      const err = form.querySelector("[data-err]");
      err.textContent = ""; btn.disabled = true;
      const old = btn.textContent; btn.textContent = "Working…";
      try { await fn(Object.fromEntries(new FormData(form))); await poll(); }
      catch (x) { err.textContent = x.badKey ? "That access key didn't work." : x.message; }
      finally { btn.disabled = false; btn.textContent = old; }
    });
  }
  async function act(btn, errEl, fn) {
    if (errEl) errEl.textContent = "";
    btn.disabled = true;
    try { await fn(); await poll(); }
    catch (x) { if (errEl) errEl.textContent = x.message; else alert(x.message); }
    finally { btn.disabled = false; }
  }

  // ---------- access-key gate ----------
  function showGate(message) {
    show($("gate"), true); show($("wizard"), false);
    const err = $("f-gate").querySelector("[data-err]");
    err.textContent = message || "";
    $("foot").textContent = "";
  }
  bindForm($("f-gate"), async (v) => {
    let key = (v.key || "").trim();
    const m = key.match(/#t=([^&\s]+)/);           // they pasted the whole link: fine
    if (m) key = m[1];
    if (!key) throw new Error("Paste the access key first.");
    await api("/api/state", undefined, key);       // throws bad-key if wrong
    TOKEN = key;
    store.set("i2i-key", key);
    history.replaceState(null, "", `#t=${key}`);   // makes the address bookmarkable
    show($("gate"), false); show($("wizard"), true);
  });

  // ---------- 1 & 2: Immich + iCloud ----------
  bindForm($("f-immich"), async (v) => {
    const body = immichMode === "key" ? { url: v.url, api_key: v.api_key }
      : { url: v.url, email: v.email, password: v.password };
    await api("/api/immich", body);
    if (immichMode === "account") store.set("i2i-immich-email", v.email.trim());
    $("f-immich").querySelector("[name=password]").value = "";
    editingImmich = false;
  });
  $("immich-toggle").onclick = () => {
    immichMode = immichMode === "key" ? "account" : "key";
    show($("immich-account"), immichMode === "account");
    show($("immich-key"), immichMode === "key");
    $("immich-toggle").textContent = immichMode === "key"
      ? "Sign in with your Immich email and password instead"
      : "Sign in with Google or another service instead of a password? Use an API key";
    $("f-immich").querySelector("[data-err]").textContent = "";
  };
  $("immich-change").onclick = () => { editingImmich = true; render(); };
  let lastAppleId = "";
  bindForm($("f-signin"), async (v) => {
    lastAppleId = (v.apple_id || "").trim();
    await api("/api/icloud/signin", v);
    $("f-signin").reset();
  });
  // Apple sends a new code on every sign-in, so "start over" is how you get one.
  $("code-restart").onclick = () => act($("code-restart"), $("f-code").querySelector("[data-err]"), async () => {
    await api("/api/icloud/restart", {});
    $("f-code").reset();
    $("f-signin").querySelector("[data-err]").textContent = "";
    if (lastAppleId) $("f-signin").apple_id.value = lastAppleId;
    setTimeout(() => $("f-signin").password.focus(), 50);
  });
  bindForm($("f-code"), async (v) => { await api("/api/icloud/code", v); $("f-code").reset(); });

  // ---------- 2b: signed in, but Apple hasn't opened iCloud Photos yet ----------
  // Real runs: right after a good code Apple can still be preparing the library, and a
  // minute later it's ready. The sign-in stays; check again instead of asking for a code.
  const AUTO_CHECKS = 10, CHECK_EVERY = 30;        // about 5 minutes of automatic checks
  let checkingPhotos = false;
  async function checkPhotos() {
    if (checkingPhotos) return;
    checkingPhotos = true;
    $("photos-retry-err").textContent = "";
    render();
    try { await api("/api/icloud/retry", {}); }
    catch (x) { $("photos-retry-err").textContent = x.message; }
    finally { checkingPhotos = false; await poll(); }
  }
  $("photos-retry").onclick = checkPhotos;
  $("photos-restart").onclick = () => act($("photos-restart"), $("photos-retry-err"), async () => {
    await api("/api/icloud/restart", {});
    if (lastAppleId) $("f-signin").apple_id.value = lastAppleId;
    setTimeout(() => $("f-signin").password.focus(), 50);
  });

  // ---------- 2: or Google Photos, from a Takeout export ----------
  let sourceSynced = false;            // the server has been told this browser's last choice
  let googleLooked = false, googleFound = null;
  const MONTH_NAMES = ["January", "February", "March", "April", "May", "June", "July",
    "August", "September", "October", "November", "December"];
  const niceDate = (isoDay) => isoDay
    ? new Date(isoDay + "T12:00:00").toLocaleDateString([], { dateStyle: "medium" }) : "";

  document.querySelectorAll("input[name=source]").forEach((r) => r.addEventListener("change", async () => {
    store.set("i2i-source", r.value);
    try { await api("/api/source", { kind: r.value }); await poll(); }
    catch (x) { alert(x.message); }
  }));

  async function lookForGoogle() {
    googleLooked = true;
    try { googleFound = await api("/api/google/find", {}); } catch (_) { googleFound = { found: [] }; }
    renderGoogleFound();
  }
  function renderGoogleFound() {
    const box = $("google-found"), input = $("f-google").folder;
    const found = (googleFound && googleFound.found) || [];
    // The steps matter most before there's an export; not for someone carrying on.
    $("google-how").open = !found.length && !pastGoogle();
    if (!found.length) { box.innerHTML = ""; render(); return; }
    const line = (f) => {
      const what = f.unzipped ? "unzipped export"
        : `${f.zips} zip file${f.zips === 1 ? "" : "s"}, ${size(f.bytes)}`;
      return `<label class="choice"><input type="radio" name="gfolder" value="${escapeHtml(f.path)}">` +
        `<span><b>${escapeHtml(f.path)}</b><small>${what}${f.exported ? `, exported ${escapeHtml(niceDate(f.exported))}` : ""}</small></span></label>`;
    };
    box.innerHTML = `<p>Found ${found.length === 1 ? "your export" : "these exports"}:</p>` + found.map(line).join("");
    box.querySelectorAll("input[name=gfolder]").forEach((r) => r.addEventListener("change", () => { input.value = r.value; }));
    if (found.length === 1) {
      box.querySelector("input[name=gfolder]").checked = true;
      if (!input.value) input.value = found[0].path;
    }
    render();
  }
  $("google-look").onclick = () => act($("google-look"), $("f-google").querySelector("[data-err]"), lookForGoogle);
  bindForm($("f-google"), async (v) => { await api("/api/google/open", { folder: v.folder || "" }); });
  // Photos in both iCloud and Google Photos: switch between them without signing out.
  // The iCloud sign-in and the chosen Takeout files are kept, and each keeps its own progress.
  for (const [id, kind] of [["to-google", "google"], ["to-icloud", "icloud"]]) {
    $(id).onclick = () => act($(id), null, async () => {
      store.set("i2i-source", kind);
      await api("/api/source", { kind });
    });
  }
  $("google-change").onclick = () => act($("google-change"), null, async () => {
    await api("/api/google/close", {});
    googleLooked = false; monthsShown = false; pageFiles = null;
  });

  // ---------- 2 (Google): Takeout files chosen on this computer ----------
  // The zips stay here. zip.js reads their file list and Google's small info files now,
  // and each photo only when the copy asks for it (one at a time, in pieces), so nothing
  // has to be copied to the server first. This page must stay open while it copies.
  if (window.zip && zip.configure) zip.configure({ useWebWorkers: false });
  let pageFiles = null;                      // zip name -> {file, entries: Map(path -> zip.js entry)}
  let serving = false, gFolderSet = false;
  let pausedSeenAt = 0, lastAutoResume = 0;  // a "page went quiet" pause, as this page saw it
  let autoTries = 0, autoBase = -1;          // tries since the copy last moved on, and where it was
  let pageToken = "";                        // the server only gives work to the page holding this
  const PIECE = 8 << 20;                     // bytes per upload request
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  function pickProgress(text, frac) {
    show($("g-pick-run"), text !== null);
    if (text !== null) {
      $("g-pick-text").textContent = text;
      $("g-pick-bar").style.width = `${Math.round(Math.min(1, frac || 0) * 100)}%`;
    }
  }
  // Saved progress from an earlier Google run, if this browser has one.
  function pastGoogle() {
    return ((S && S.past) || []).find((r) => r.kind === "google") || null;
  }
  function missingParts(names) {
    const byStamp = {};
    for (const n of names) {
      // Same pattern as ZIP_NAME in takeout.py: an optional extra number, and " (1)" from saving twice.
      const m = /^takeout-(\d{8}T\d{6}Z)((?:-\d+)?)-(\d+)(?: \(\d+\))?\.zip$/i.exec(n);
      if (m) (byStamp[m[1] + m[2]] = byStamp[m[1] + m[2]] || new Set()).add(Number(m[3]));
    }
    const out = [];
    for (const [stamp, nums] of Object.entries(byStamp)) {
      for (let i = 1; i <= Math.max(...nums); i++) if (!nums.has(i)) out.push(`takeout-${stamp}-${String(i).padStart(3, "0")}.zip`);
    }
    return out;
  }

  async function useTakeoutFiles(files) {
    const err = $("g-pick-err");
    err.textContent = "";
    const zips = files.filter((f) => /\.zip$/i.test(f.name));
    if (!zips.length) {
      err.textContent = files.some((f) => /\.(tgz|gz)$/i.test(f.name))
        ? "These are .tgz files, which this app can't read. Ask Google for a new export and choose the .zip file type."
        : "Choose the .zip files from your Google Takeout (takeout-…-001.zip, -002.zip, …).";
      return;
    }
    const missing = missingParts(zips.map((f) => f.name));
    show($("g-pick-warn"), missing.length > 0);
    $("g-pick-warn").textContent = missing.length
      ? `Some parts look missing: ${missing.join(", ")}. Photos in those parts won't be found. If you have them, choose all the parts together.` : "";
    $("g-choose").disabled = $("g-repick-btn").disabled = true;
    try {
      const chosen = {}, entries = [];
      for (const [i, f] of zips.entries()) {
        pickProgress(`Reading the list of files in ${f.name} (${i + 1} of ${zips.length})…`, i / zips.length);
        let list;
        try { list = await new zip.ZipReader(new zip.BlobReader(f)).getEntries(); }
        catch (_) { throw new Error(`${f.name} isn't a complete zip file. It may still be downloading, or the download was cut off: download that part again.`); }
        const map = new Map();
        for (const e of list) {
          if (e.directory) continue;
          map.set(e.filename, e);
          if (e.filename.replace(/\\/g, "/").includes("Google Photos/")) {
            entries.push({ zip: f.name, path: e.filename, size: e.uncompressedSize,
              mtime: e.lastModDate ? e.lastModDate.getTime() : 0 });
          }
        }
        chosen[f.name] = { file: f, entries: map };
      }
      const res = await api("/api/google/browser/open", { zips: zips.map((f) => ({ name: f.name, size: f.size })), entries });
      if (res.attached) pageToken = res.page;   // the same files again: carry on, even mid-copy
      else {                                     // new files: send Google's info files once
        const need = res.need || [];
        for (let i = 0; i < need.length; i += 250) {
          // A percentage, not "x of 33,000": that count is Google's info files, and a
          // third number next to the file and photo counts only confuses.
          pickProgress(`Reading photo details… ${Math.floor((100 * i) / need.length)}%`, i / need.length);
          const items = [];
          for (const n of need.slice(i, i + 250)) {
            const e = chosen[n.zip] && chosen[n.zip].entries.get(n.path);
            if (e) items.push({ zip: n.zip, path: n.path, text: await e.getData(new zip.TextWriter()) });
          }
          await api("/api/google/browser/json", { items });
        }
        pickProgress("Getting your photos ready…", 1);
        pageToken = (await api("/api/google/browser/ready", {})).page;
      }
      pageFiles = chosen;
      serveFiles();
      await poll();
    } catch (x) {
      err.textContent = x.message;
    } finally {
      pickProgress(null);
      $("g-choose").disabled = $("g-repick-btn").disabled = false;
      $("g-files").value = "";
    }
  }

  // While copying, the server asks for one file at a time; read it from the zip and send it.
  async function serveFiles() {
    if (serving) return;
    serving = true;
    try {
      while (pageFiles && !stopped) {
        let res = null;
        try { res = await api("/api/google/browser/next", { page: pageToken }); }
        catch (x) {
          if (x.badKey || /No Takeout files/.test(x.message)) break;
          await sleep(2000);
          continue;
        }
        if (res.replaced) { pageFiles = null; render(); break; }   // another tab took over
        if (res.request) await sendFile(res.request);
      }
    } finally { serving = false; }
  }
  async function sendFile(req) {
    const z = pageFiles && pageFiles[req.zip];
    const entry = z && z.entries.get(req.path);
    if (!entry) {
      await api("/api/google/browser/done", { rid: req.rid, error: "it isn't in the files chosen in this page" }).catch(() => {});
      return;
    }
    let offset = 0, parts = [], have = 0, sendFailed = false;
    const flush = async () => {
      if (!have) return;
      const blob = new Blob(parts), n = have;
      parts = []; have = 0;
      let r;
      try {
        r = await fetch(`/api/google/browser/chunk?rid=${encodeURIComponent(req.rid)}&offset=${offset}`, {
          method: "POST", body: blob,
          headers: { "X-Token": TOKEN, "X-Session": SID, "Content-Type": "application/octet-stream" } });
      } catch (x) { sendFailed = true; throw x; }
      if (!r.ok) { sendFailed = true; throw new Error(`sending it failed (${r.status})`); }
      offset += n;
    };
    try {
      await entry.getData(new WritableStream({
        async write(chunk) { parts.push(chunk); have += chunk.byteLength; if (have >= PIECE) await flush(); },
        async close() { await flush(); },
      }));
      await api("/api/google/browser/done", { rid: req.rid });
    } catch (x) {
      // "access": the browser lost the file or the network for a moment (the computer going
      // to sleep, a frozen background tab, Wi-Fi). The server pauses the copy instead of
      // failing the photo. Anything else is the zip itself.
      const name = (x && x.name) || "", msg = String((x && x.message) || x);
      const access = sendFailed || ["NotReadableError", "NotFoundError", "AbortError", "TypeError"].includes(name)
        || /network|failed to fetch|load failed|could not be read/i.test(msg);
      await api("/api/google/browser/done", { rid: req.rid, error: msg, kind: access ? "access" : "zip" }).catch(() => {});
    }
  }

  $("g-choose").onclick = () => $("g-files").click();
  $("g-repick-btn").onclick = () => $("g-files").click();
  $("g-files").onchange = () => useTakeoutFiles([...$("g-files").files]);
  const dropOk = () => S && S.source === "google" && !$("src-google").hidden
    && (!S.google.ready || (S.google.browser && !pageFiles)) && !$("g-choose").disabled;
  document.addEventListener("dragover", (e) => { if (dropOk()) { e.preventDefault(); e.dataTransfer.dropEffect = "copy"; } });
  document.addEventListener("drop", (e) => {
    if (!dropOk()) return;
    e.preventDefault();
    useTakeoutFiles([...((e.dataTransfer && e.dataTransfer.files) || [])]);
  });

  // Keep the screen on while copying from this computer (browsers allow it on https and localhost).
  let wakeLock = null;
  async function keepAwake(on) {
    try {
      if (on && !wakeLock && navigator.wakeLock && !document.hidden) {
        wakeLock = await navigator.wakeLock.request("screen");
        wakeLock.addEventListener("release", () => { wakeLock = null; });
      } else if (!on && wakeLock) {
        const w = wakeLock; wakeLock = null; await w.release();
      }
    } catch (_) { /* not supported or not allowed here: the note asks to keep it awake */ }
  }

  // ---------- 5 (Google): which months are safe to delete by hand ----------
  let monthsShown = false, lastMonthsAt = null;
  async function showMonths() {
    const res = await api("/api/google/months", {});
    monthsShown = true;
    const months = res.months || [], safe = months.filter((m) => m.safe);
    const years = {};
    months.forEach((m) => { (years[m.month.slice(0, 4)] = years[m.month.slice(0, 4)] || []).push(m); });
    // A month can be fully copied but still wait: a photo from the very end of the month
    // next to it isn't in Immich yet, and Google may show that photo in this month.
    const waiting = months.filter((m) => !m.safe && m.in_immich === m.total && !res.undated_pending);
    $("months-list").innerHTML = Object.keys(years).sort().reverse().map((y) =>
      `<div class="year"><b>${y}</b>` + years[y].map((m) => {
        const name = MONTH_NAMES[Number(m.month.slice(5)) - 1];
        const full = m.in_immich === m.total;
        const tip = m.safe ? `${name} ${y}: all ${num(m.total)} in Immich, safe to delete`
          : full ? `${name} ${y}: all ${num(m.total)} in Immich, but the month next to it isn't finished yet`
            : `${name} ${y}: ${num(m.in_immich)} of ${num(m.total)} in Immich, not yet`;
        const label = m.safe ? "" : full ? " · waiting" : ` ${num(m.in_immich)}/${num(m.total)}`;
        return `<span class="m${m.safe ? " safe" : ""}" title="${tip}">${m.safe ? "✓ " : ""}${name.slice(0, 3)}${label}</span>`;
      }).join("") + "</div>").join("");
    const undated = res.undated_pending
      ? ` <b>${num(res.undated_pending)}</b> photo${res.undated_pending === 1 ? "" : "s"} in the export ` +
        `${res.undated_pending === 1 ? "has" : "have"} no date (Google didn't include ${res.undated_pending === 1 ? "its" : "their"} info file), ` +
        "so they could belong to any month. Until they're in Immich too, no month is marked safe. Copy them in step 4 first."
      : "";
    $("months-summary").innerHTML = (!safe.length
      ? (undated ? "No month is safe to delete yet." : "No month is fully confirmed in Immich yet. Copy your photos in step 4 first.")
      : safe.length === months.length
        ? `All ${num(months.length)} months are safe to delete in Google Photos.`
        : `<b>${num(safe.length)}</b> of ${num(months.length)} months are safe to delete in Google Photos (marked ✓, in green). ` +
          "The others still have photos that aren't confirmed in Immich: copy them in step 4 first.") + undated +
      (waiting.length ? " A month marked <b>waiting</b> is fully copied, but the month next to it isn't yet, and photos " +
        "from the very start or end of a month can show up in the month next to it in Google Photos." : "");
    const when = res.exported ? `on ${niceDate(res.exported)}` : "";
    $("months-warn").innerHTML = `<b>Before you delete:</b> this export was made ${when || "some time ago"}. ` +
      "Photos you added to Google Photos after that aren't in Immich, even ones from an older month. " +
      "Deleting in Google Photos also removes the photos from your phone's Google Photos app, from shared albums, " +
      "and from anyone you share your library with (partner sharing).";
    show($("months"), true);
  }
  $("months-show").onclick = () => act($("months-show"), $("months-err"), showMonths);

  // ---------- 3: what to move ----------
  function fillYears(first, last) {
    const y0 = Number((first || iso(new Date())).slice(0, 4));
    const y1 = Math.max(Number((last || iso(new Date())).slice(0, 4)), new Date().getFullYear());
    for (const id of ["from-y", "to-y"]) {
      const sel = $(id); if (sel.options.length) continue;
      for (let y = y0; y <= y1; y++) sel.add(new Option(String(y), String(y)));
    }
    for (const id of ["from-m", "to-m"]) {
      const sel = $(id); if (sel.options.length) continue;
      MONTHS.forEach((m, i) => sel.add(new Option(m, String(i + 1).padStart(2, "0"))));
    }
    $("from-y").value = String(y0); $("from-m").value = "01";
    $("to-y").value = String(y1); $("to-m").value = "12";
  }

  function chosen() { return (document.querySelector("input[name=mode]:checked") || {}).value || "recent"; }

  function readScope() {
    const mode = chosen();
    if (mode === "all") return { mode: "all" };
    if (mode === "older_than") return { mode: "older_than", days: Number($("age").value) };
    if (mode === "period") {
      const start = `${$("from-y").value}-${$("from-m").value}-01`;
      const ty = Number($("to-y").value), tm = Number($("to-m").value);
      const end = iso(new Date(ty, tm, 0));            // last day of the "to" month
      if (start > end) return { error: "The start month is after the end month." };
      return { mode: "range", start, end };
    }
    const d = new Date(); d.setDate(d.getDate() - 30);
    return { mode: "range", start: iso(d), end: "" };   // recent: last 30 days
  }

  function remember() {
    store.set("i2i-choice", JSON.stringify({
      mode: chosen(), age: $("age").value, shared: $("f-shared").checked,
      fy: $("from-y").value, fm: $("from-m").value, ty: $("to-y").value, tm: $("to-m").value,
    }));
  }

  function restoreChoice(sum) {
    fillYears(sum.library_first, sum.library_last);
    let c = null;
    try { c = JSON.parse(store.get("i2i-choice") || "null"); } catch (_) { c = null; }
    // First time ever: default to the small "try it first" selection.
    let mode = c?.mode || (sum.verified || sum.deleted ? "all" : "recent");
    if (c) {
      if (c.age) $("age").value = c.age;
      if (typeof c.shared === "boolean") $("f-shared").checked = c.shared;
      for (const [k, id] of [["fy", "from-y"], ["fm", "from-m"], ["ty", "to-y"], ["tm", "to-m"]]) {
        if (c[k] && [...$(id).options].some((o) => o.value === c[k])) $(id).value = c[k];
      }
    }
    const radio = document.querySelector(`input[name=mode][value=${mode}]`);
    (radio || document.querySelector("input[name=mode][value=recent]")).checked = true;
  }

  function scopeChanged() {
    clearTimeout(scopeTimer);
    scopePending = true;
    deletePreview = null;
    render();
    scopeTimer = setTimeout(async () => {
      const sc = readScope();
      $("scope-err").textContent = sc.error || "";
      if (sc.error) return;                 // stays pending: copying stays blocked
      sc.shared_library = $("f-shared").checked;
      remember();
      try { await api("/api/scope", sc); scopePending = false; await poll(); }
      catch (x) { $("scope-err").textContent = x.message; }
    }, 250);
  }
  document.querySelectorAll("input[name=mode]").forEach((r) => r.addEventListener("change", scopeChanged));
  $("f-shared").addEventListener("change", scopeChanged);
  // Touching a menu also selects the option it belongs to.
  const owner = { age: "older_than", "from-m": "period", "from-y": "period", "to-m": "period", "to-y": "period" };
  Object.keys(owner).forEach((id) => $(id).addEventListener("change", () => {
    document.querySelector(`input[name=mode][value=${owner[id]}]`).checked = true;
    scopeChanged();
  }));
  $("rescan").onclick = () => act($("rescan"), $("scope-err"), () => api("/api/scan", {}));
  $("scan-start").onclick = () => act($("scan-start"), $("scan-err"), async () => {
    scanErr = ""; autoScanned = true; scanAskedAt = Date.now();
    await api("/api/scan", {});
  });

  // ---------- 4: copy ----------
  $("copy-start").onclick = () => act($("copy-start"), $("copy-err"), () => api("/api/transfer", {}));
  $("copy-stop").onclick = () => act($("copy-stop"), null, () => api("/api/stop", {}));

  // ---------- 5: delete ----------
  $("del-preview").onclick = () => act($("del-preview"), $("del-err"), async () => {
    deletePreview = await api("/api/delete/preview", {});
    $("del-word").value = "";
    $("del-go").disabled = true;
  });
  $("del-word").addEventListener("input", () => {
    $("del-go").disabled = $("del-word").value.trim().toUpperCase() !== "DELETE";
  });
  $("del-go").onclick = () => act($("del-go"), $("del-err"), async () => {
    await api("/api/delete", { confirm: $("del-word").value, count: deletePreview.count });
    deletePreview = null;
  });

  // ---------- 6: finish ----------
  $("quit").onclick = async () => {
    if (S && S.busy && !confirm("Something is still running. Stop it and sign out?")) return;
    try { await api("/api/quit", {}); } catch (_) { /* desktop: the app is closing */ }
    stopped = true;
    if (S && S.mode === "server") {
      const again = document.createElement("button");
      again.type = "button"; again.textContent = "Start again"; again.className = "primary";
      again.onclick = () => location.reload();
      setTimeout(() => $("bye").appendChild(again), 0);
    }
    document.querySelectorAll("#wizard .step").forEach((s) => s.classList.add("locked"));
    $("s-finish").classList.remove("locked");
    $("quit").hidden = true; $("bye").hidden = false;
  };

  // ---------- render ----------
  function setStep(id, st) {
    const el = $(id);
    el.classList.toggle("locked", st === "locked");
    el.classList.toggle("active", st === "active");
    el.classList.toggle("done", st === "done");
    el.querySelector("h2").dataset.n = el.dataset.n;
  }

  function render() {
    if (!S) return;
    const server = S.mode === "server";
    const p = S.progress || {};
    const sum = S.summary;
    const job = p.job, running = S.busy;

    const immichDone = S.immich.connected && !editingImmich;
    const google = S.source === "google";
    const icloudDone = !google && S.icloud.status === "signed_in";
    const googleDone = google && S.google.ready;
    const sourceDone = icloudDone || googleDone;
    const scanned = S.scanned;
    const copyRunning = running && job === "transferring";
    const deleteRunning = running && job === "deleting";
    const anyVerified = sum && sum.verified > 0;
    const copyComplete = sum && sum.in_scope > 0 && sum.pending === 0 && sum.failed === 0;

    // which step is highlighted
    const ready = immichDone && sourceDone;
    const states = {
      "s-immich": immichDone ? "done" : "active",
      "s-source": !immichDone ? "locked" : sourceDone ? "done" : "active",
      "s-library": !ready ? "locked" : !scanned ? "active" : anyVerified ? "done" : "active",
      "s-copy": !(ready && scanned) ? "locked" : copyComplete && !copyRunning ? "done" : "active",
      "s-delete": !(ready && anyVerified) || copyRunning ? "locked" : "active",
      "s-finish": !sourceDone && S.icloud.status === "signed_out" && !S.immich.connected ? "locked" : "",
    };
    const order = ["s-immich", "s-source", "s-library", "s-copy", "s-delete"];
    const active = order.filter((id) => states[id] === "active").pop() || "s-finish";
    order.forEach((id) => { if (states[id] === "active" && id !== active) states[id] = ""; });
    Object.entries(states).forEach(([id, st]) => setStep(id, st));
    if (active !== lastActive) {
      lastActive = active;
      $(active).scrollIntoView({ behavior: "smooth", block: "nearest" });
      const first = $(active).querySelector("input[type=email], input[name=url], input[name=code], input[name=api_key], input[name=folder]");
      if (first && !first.closest("[hidden]")) setTimeout(() => first.focus(), 300);
    }

    // Welcome back: earlier progress, until the photos are connected again
    // Welcome back: earlier progress, until the photos are connected again. Someone with
    // photos in both iCloud and Google Photos has a run for each: say where each one stands.
    const pasts = (S.past || []).slice(0, 3);
    const past = pasts[0];
    show($("welcome"), !!past && !sourceDone);
    if (past) {
      const line = (r) => {
        const when = new Date(r.when).toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
        const who = r.account ? escapeHtml(r.account) : (r.kind === "google" ? "your Google Photos export" : "iCloud");
        return `<b>${who}</b> (last activity ${escapeHtml(when)}): <b>${num(r.copied)}</b> safely in Immich` +
          (r.remaining ? `, <b>${num(r.remaining)}</b> not copied yet.` : ", nothing left to copy.") +
          (r.freed ? ` ${num(r.freed)} freed from iCloud.` : "");
      };
      const hasGoogle = pasts.some((r) => r.kind === "google");
      $("welcome").innerHTML = `<b>Welcome back.</b> Your progress is saved. ` +
        (pasts.length > 1 ? `<br>${pasts.map(line).join("<br>")}<br>` : line(past) + " ") +
        (pasts.length > 1 ? "Choose which one to carry on with in step 2. " : "Carry on below. ") +
        (hasGoogle ? "For Google Photos, choose your Takeout files again. " : "") + "Nothing will be copied twice.";
    }

    // Header and wording follow where the photos come from
    $("title-src").textContent = google ? "Google Photos" : "iCloud";
    document.title = google ? "Google Photos to Immich" : "iCloud to Immich";
    $("lede").textContent = google
      ? "Copy your Google Photos library into your own Immich server from a Google Takeout export, and check that every file arrived intact. Then see which months are safe to delete from Google Photos."
      : "Copy your iCloud photos and videos into your own Immich server and check that every file arrived intact. Then, only if you want to, free up the space in iCloud and on your iPhone.";
    $("scan-what").textContent = google ? "Reading your Google Photos export…" : "Reading your iCloud library…";
    $("scan-note").textContent = google ? "This takes a few seconds, up to a minute for a very large export."
      : "This takes about a minute per 2,000 photos.";
    $("scan-start").textContent = google ? "Read my Google Photos export" : "Read my iCloud library";
    $("mode-all-desc").textContent = google ? "Your whole Google Photos export." : "Your whole iCloud photo library.";

    // 1 Immich: pre-fill the address (and email) so nobody retypes them
    if (!prefilled) {
      prefilled = true;
      const f = $("f-immich");
      const url = store.get("i2i-immich-url") || S.default_immich_url || "";
      if (url && !f.url.value) f.url.value = url;
      const email = store.get("i2i-immich-email") || "";
      if (email && !f.email.value) f.email.value = email;
    }
    show($("f-immich"), !immichDone);
    show($("immich-ok"), immichDone);
    if (S.immich.connected) {
      store.set("i2i-immich-url", S.immich.url);   // the cleaned-up address Immich accepted
      $("immich-desc").textContent = `Signed in to Immich at ${S.immich.url} as ${S.immich.user}`;
    }

    // 2 Where the photos are. This browser's last choice wins once, on the first load.
    if (!sourceSynced) {
      sourceSynced = true;
      const want = store.get("i2i-source");
      if ((want === "google" || want === "icloud") && want !== S.source && !sourceDone && !running) {
        api("/api/source", { kind: want }).then(poll).catch(() => {});
      }
    }
    document.querySelectorAll("input[name=source]").forEach((r) => { r.checked = r.value === S.source; });
    // Not while partway through an Apple sign-in (code sent, or waiting for Photos).
    const midSignIn = !google && ["needs_2fa", "photos_waiting"].includes(S.icloud.status);
    show($("source-pick"), !sourceDone && !midSignIn);
    $("source-title").textContent = icloudDone || midSignIn ? "Sign in to iCloud" : googleDone ? "Your Google Photos export"
      : "Where are your photos now?";
    show($("src-icloud"), !google);
    show($("src-google"), google);
    if (google) {
      const fromHere = googleDone && !!S.google.browser;
      const missing = (fromHere && S.google.missing_parts) || [];
      show($("google-setup"), !googleDone);
      show($("google-ok"), googleDone);
      show($("g-repick"), fromHere && !pageFiles);
      show($("g-missing"), missing.length > 0);
      $("g-missing").textContent = missing.length
        ? `Some parts look missing: ${missing.join(", ")}. Photos in those parts aren't included.` : "";
      show($("google-old-immich"), S.immich.connected && !S.immich.keeps_info);
      // Coming back: the browser can't reopen the files by itself, so say plainly that
      // the same files need choosing again (and which), instead of first-time steps.
      const back = pastGoogle();
      const last = back && back.takeout;
      $("g-choose").textContent = back ? "Choose your Takeout files again" : "Choose your Takeout files";
      $("g-pick-note").textContent = back
        ? `Choose the same Takeout files as last time, every part` +
          (last && last.zips ? ` (${num(last.zips)} zip file${last.zips === 1 ? "" : "s"}${last.exported ? `, exported ${niceDate(last.exported)}` : ""})` : "") +
          `. Your browser can't reopen them by itself once the page has been closed. Photos already in Immich aren't copied again. Keep this page open until the copy is done.`
        : "Select every part (takeout-…-001.zip, -002.zip, …), or drag them onto this page. They stay on this computer: the app reads each photo from them while it copies, so there's nothing to move first. Keep this page open until the copy is done.";
      if (fromHere && pageFiles && !serving) serveFiles();
      if (!googleDone && !googleLooked && immichDone) lookForGoogle();
      const found = (googleFound && googleFound.found) || [];
      $("g-folder-sum").textContent = server ? "Or use a folder on your server" : "Or use a folder on this computer";
      if (googleFound && !gFolderSet) { gFolderSet = true; $("g-folder").open = found.length > 0; }
      $("f-google").folder.placeholder = server ? `${S.google.root}/your-name` : "For example C:\\Users\\you\\Downloads";
      $("google-hint").textContent = server
        ? (found.length ? "" : `Nothing in ${S.google.root} yet. To use a server folder instead of choosing files above, map a folder to ${S.google.root} in your compose file and put the zips there (a folder per person is fine). Then the copy keeps going with this page closed.`)
        : (found.length ? "" : "No Takeout zip files in your Downloads folder. If you saved them somewhere else, type that folder here.");
      if (googleDone) {
        const g = S.google;
        const what = g.zips ? `${num(g.zips)} zip file${g.zips === 1 ? "" : "s"}` : "an unzipped export";
        $("google-desc").textContent = `Using ${what} ${fromHere ? "from this computer" : `in ${g.folder}`}` +
          `${g.exported ? `, exported ${niceDate(g.exported)}` : ""}: ${num(g.files)} photo and video files.`;
      }
    }
    show($("f-signin"), !google && S.icloud.status === "signed_out");
    // Apple ended the sign-in during a copy: say so where they'll sign in again.
    const signinErr = $("f-signin").querySelector("[data-err]");
    if (S.icloud.status === "signed_out" && p.phase === "error" && /sign-in has expired/.test(p.message || "")) {
      if (!signinErr.textContent) signinErr.textContent = p.message;
    }
    show($("f-code"), !google && S.icloud.status === "needs_2fa");
    const waitingForPhotos = !google && S.icloud.status === "photos_waiting";
    show($("photos-wait"), waitingForPhotos);
    if (waitingForPhotos) {
      const checks = S.icloud.checks || 0, ago = S.icloud.checked_ago ?? 0;
      const auto = checks < AUTO_CHECKS;
      $("photos-wait-why").textContent = S.icloud.error || "";
      $("photos-retry").disabled = checkingPhotos;
      $("photos-retry").textContent = checkingPhotos ? "Checking…" : "Check again";
      $("photos-wait-auto").textContent = checkingPhotos
        ? "Checking with Apple. This can take up to a minute."
        : auto
          ? `The app checks again by itself in ${Math.max(0, CHECK_EVERY - ago)} seconds (check ${checks + 1} of ${AUTO_CHECKS}). Keep this page open. No new code is needed.`
          : "Still not ready. Try Check again in a few minutes: you stay signed in, so no new code is needed.";
      if (auto && !checkingPhotos && ago >= CHECK_EVERY && !document.hidden) checkPhotos();
    }
    show($("icloud-ok"), icloudDone);
    // No switching mid-copy (the server refuses too): finish or pause first.
    $("to-google").disabled = $("to-icloud").disabled = running;
    $("to-google").title = $("to-icloud").title = running ? "Pause or finish the copy first" : "";
    $("code-hint").innerHTML = S.icloud.delivery === "sms"
      ? "Apple sent a 6-digit code to your phone by text message. Type it below."
      : "Apple is asking you to confirm it's you. On your iPhone, iPad or Mac, tap <b>Allow</b>, then type the 6-digit code it shows.";
    if (icloudDone) {
      $("icloud-desc").textContent = `Signed in as ${S.icloud.apple_id}. ${num(S.icloud.library)} photos and videos in iCloud` +
        (S.icloud.shared ? `, ${num(S.icloud.shared)} of them in the Shared Library.` : ".");
    }

    // 3 Library: read it automatically after every new sign-in or newly opened export.
    // (Once per page load wasn't enough: signing in again on an already-open page after
    // a server restart never started a scan, and the page sat on "Reading…".)
    const connectedAs = icloudDone ? "icloud" : googleDone ? `google:${S.google.folder}` : null;
    if (connectedAs && connectedAs !== lastIcloudStatus) autoScanned = false;
    lastIcloudStatus = connectedAs;
    const scanning = running && job === "scanning";
    if (ready && !scanned && !running && !autoScanned) {
      autoScanned = true;
      scanErr = ""; scanAskedAt = Date.now();
      api("/api/scan", {}).then(poll).catch((x) => { scanErr = x.message; render(); });
    }
    // "Reading…" only while a scan is really running; otherwise say what's wrong
    // and offer a button, so the page can never look busy while nothing happens.
    const scanFailed = !running && job === "scanning" && p.phase === "error";
    show($("scan-run"), scanning);
    const stalled = autoScanned && Date.now() - scanAskedAt > 5000;   // asked, but nothing started
    show($("scan-idle"), ready && !scanned && !scanning && (scanFailed || !!scanErr || stalled));
    $("scan-err").textContent = scanFailed ? `Reading your library stopped: ${p.message}`
      : scanErr ? `Couldn't start reading your library: ${scanErr}` : "";
    if (scanning) {
      // After the photos come the albums (iCloud) and saving the list: each stage has its
      // own bar and time left, so a big library never looks stuck at 100%.
      const d = p.detail || {};
      if (p.stage === "albums") {
        $("scan-what").textContent = "Reading your albums…";
        $("scan-note").textContent = d.counting ? "Counting the photos in your albums…"
          : d.album ? `Album ${num(d.index)} of ${num(d.albums)}: ${d.album}${d.size ? ` (${num(d.seen)} of ${num(d.size)})` : ""}`
          : "Then the list is saved and your choices appear.";
      } else if (p.stage === "saving") {
        $("scan-what").textContent = "Saving the list…";
        $("scan-note").textContent = "Your choices appear in a moment.";
      }
      const unit = p.stage === "albums" ? (d.by === "photos" ? " photos" : " albums") : "";
      const left = p.stage_eta ? ` · about ${dur(p.stage_eta)} left` : "";
      $("scan-count").textContent = p.total ? `${num(p.done)} of ${num(p.total)}${unit}${left}` : "";
      $("scan-bar").style.width = `${pct(p.done, p.total)}%`;
    }
    show($("scope"), scanned && !!sum);
    // iCloud Shared Library: offered only when there is one; never deleted in step 5
    const sharedLib = !!sum && !google && sum.library_shared > 0;
    show($("shared-row"), sharedLib);
    show($("del-shared"), sharedLib);
    if (sharedLib) $("shared-count").textContent = num(sum.library_shared);
    if (sum && !scopeReady) {        // first summary: set up the menus, then send the choice
      scopeReady = true;
      restoreChoice(sum);
      scopeChanged();
    }
    if (sum) {
      const st = [
        [num(sum.in_scope), "photos & videos"], [size(sum.bytes), "to copy"],
        [num(sum.live), "Live Photos"], [num(sum.edited), "edited"],
      ];
      // Split, so it's clear when something really copies over: uploaded by this app,
      // versus found already in Immich (checked, not uploaded again).
      // Both show (even at 0) once anything is in Immich, so the split is always visible.
      if (sum.verified) st.push([num(sum.copied || 0), "copied to Immich"]);
      if (sum.verified) st.push([num(sum.verified - (sum.copied || 0)), "already in Immich"]);
      if (sum.deleted) st.push([num(sum.deleted), "freed from iCloud"]);
      $("stats").innerHTML = st.map(([a, b]) => `<div class="stat"><b>${a}</b><span>${b}</span></div>`).join("");
      $("stats").style.opacity = scopePending ? 0.45 : 1;
      // Google: step 2 counted every photo and video file, which is more than there are
      // photos. Say where the difference went, so nothing looks lost.
      const rep = google && S.google.report;
      const extra = rep ? rep.files - rep.items : 0;
      const other = rep ? rep.other_files || 0 : 0;
      show($("files-line"), extra > 0 || other > 0);
      if (extra > 0 || other > 0) {
        const bits = [];
        const one = (n, a, b) => `${num(n)} ${n === 1 ? a : b}`;
        if (rep.album_copies) bits.push(one(rep.album_copies, "is an extra copy", "are extra copies") + " Google puts in album folders, counted once");
        if (rep.with_photo) bits.push(one(rep.with_photo, "is a Live Photo video or edited version", "are Live Photo videos and edited versions") + ", kept with their photo");
        if (rep.trashed_skipped) bits.push(one(rep.trashed_skipped, "was in Google's trash, so it's skipped", "were in Google's trash, so they're skipped"));
        let text = extra > 0 ? `Your export has ${num(rep.files)} photo and video files for ${num(rep.items)} photos and videos: ${bits.join("; ")}.` : "";
        if (other > 0) {
          // Named, never skipped silently: types Immich doesn't take (or that aren't photos).
          const types = Object.entries(rep.other_types || {}).sort((a, b) => b[1] - a[1])
            .slice(0, 6).map(([t, n]) => `${t} ×${num(n)}`).join(", ");
          text += `${text ? " " : ""}${one(other, "other file isn't", "other files aren't")} a photo or video type Immich takes, so ${other === 1 ? "it isn't" : "they aren't"} copied: ${types}.`;
        }
        $("files-line").textContent = text;
      }
      const range = sum.in_scope && sum.first ? `From ${sum.first} to ${sum.last}. ` : "";
      $("albums-line").textContent = !sum.in_scope ? `Nothing in ${google ? "your Google export" : "iCloud"} matches this choice. Try another one.`
        : range + (sum.albums.length ? `These albums will be recreated in Immich: ${sum.albums.join(", ")}.`
          : "No albums in this selection.");
    }

    // 4 Copy
    $("copy-what").textContent = google
      ? "Nothing is deleted in this step. Each file is read from your Google export, uploaded to Immich, and checked to be an exact copy of what Google gave you. Live Photos keep their motion, edited photos keep the original underneath, albums are recreated, and captions and locations you added in Google Photos come along. Photos already in your Immich are checked, not uploaded again."
      : "Nothing is deleted in this step. Each file is downloaded from iCloud, uploaded to Immich, and checked to be an exact copy. Live Photos keep their motion, edited photos keep the original underneath, and your albums are recreated. Photos that are already in your Immich (for example from immich-go) are checked, not uploaded again.";
    const fromThisComputer = google && !!S.google.browser;
    $("copy-note").textContent = fromThisComputer
      ? "Copying from this computer: keep this page open, and this computer awake, until it finishes. If it stops, choose the same Takeout files again in step 2 and click Continue. Nothing is copied twice."
      : server
        ? "You can close this page while it copies: it keeps going on your server. Come back to this address any time to see how it's doing."
        : `Keep the app's window open, and your computer awake, until it finishes. If it stops, just start it again and it carries on where it left off.`;
    keepAwake(fromThisComputer && copyRunning && !!pageFiles);
    const remaining = sum ? sum.pending + sum.failed : 0;
    show($("copy-start-row"), !copyRunning && scanned);
    $("copy-start").textContent = !sum ? "Start copying"
      : scopePending ? "Updating…"
      : sum.in_scope && !remaining ? "All copied"
      : sum.verified && sum.pending ? `Continue: copy the remaining ${num(remaining)}`
      : sum.failed && !sum.pending ? `Try the ${num(sum.failed)} that failed again`
      : `Copy ${num(sum.in_scope)} photos & videos`;
    const needFiles = fromThisComputer && !pageFiles && remaining > 0;
    $("copy-start").disabled = !sum || remaining === 0 || scopePending || needFiles;
    const pickFirst = "Choose your Takeout files again in step 2 first.";
    if (needFiles) $("copy-err").textContent = pickFirst;
    else if ($("copy-err").textContent === pickFirst) $("copy-err").textContent = "";
    // The copy paused because this page went quiet (the computer slept, a frozen tab, the
    // network dropped) and the page is back with its files: carry on by itself. Wait 20 s
    // after seeing the pause, so it doesn't retry while the computer is still going to
    // sleep, and at most once a minute after that.
    const pausedForPage = fromThisComputer && !running && job === "transferring" && p.phase === "error"
      && p.pause_reason === "page";
    if (!pausedForPage) pausedSeenAt = 0;
    else if (!pausedSeenAt) pausedSeenAt = Date.now();
    if (pausedForPage && pageFiles && serving && remaining > 0 && !scopePending
        && Date.now() - pausedSeenAt > 20000 && Date.now() - lastAutoResume > 60000) {
      // Only 3 tries in a row that copy nothing: if the zips stay unreadable (a drive that
      // went away), it stops and waits for a person instead of failing a photo a minute.
      const done = sum ? sum.verified : 0;
      if (done > autoBase) autoTries = 0;
      if (autoTries < 3) {
        autoTries += 1; autoBase = done; lastAutoResume = Date.now();
        api("/api/transfer", {}).then(poll).catch(() => {});
      }
    }
    show($("copy-run"), copyRunning);
    if (copyRunning) {
      const albums = p.phase === "albums";
      // A fresh page (tab closed and reopened) has no files to send: say so here too,
      // or the copy just looks frozen.
      const waiting = fromThisComputer && !pageFiles && !albums;
      // The whole choice, counting what earlier runs already did, so Continue carries on
      // from where it was ("1,493 of 25,293") instead of starting again at 0.
      const doneAll = (p.base_done || 0) + p.done, totalAll = p.base_total || p.total;
      const bytesDone = (p.base_bytes || 0) + p.bytes_done, bytesAll = (p.base_bytes || 0) + p.bytes_total;
      $("copy-bar").style.width = `${albums ? 100 : pct(bytesDone, bytesAll)}%`;
      $("copy-count").textContent = albums ? "Recreating your albums" : `${num(doneAll)} of ${num(totalAll)}`;
      $("copy-bytes").textContent = `${size(bytesDone)} of ${size(bytesAll)}`;
      $("copy-split").textContent = sum
        ? `${num(sum.copied || 0)} copied to Immich · ${num(sum.verified - (sum.copied || 0))} already in Immich` +
          (sum.failed ? ` · ${num(sum.failed)} didn't copy` : "")
        : "";
      const left = p.rate ? (p.bytes_total - p.bytes_done) / p.rate : 0;
      $("copy-eta").textContent = waiting ? "waiting for your files" : p.rate && left ? `about ${dur(left)} left` : "starting…";
      $("copy-current").textContent = waiting
        ? "Waiting for your Takeout files: choose them again in step 2 to carry on. Without them it pauses after a couple of minutes, and Continue picks it up later. Nothing is lost."
        : p.current ? `Now copying: ${p.current}` : "";
    }
    const copyFinished = !running && job === "transferring";
    show($("copy-result"), !!sum && !copyRunning && (copyFinished || sum.verified > 0));
    if (sum && !copyRunning) {
      let msg = `<span class="tick">✓</span> <b>${num(sum.verified + sum.deleted)}</b> of ${num(sum.in_scope)} are safely in Immich.`;
      // Over every run, not just the last one, matching the tiles in step 3.
      const copiedAll = sum.copied || 0, alreadyAll = sum.verified - copiedAll;
      if (alreadyAll > 0) msg += ` ${num(copiedAll)} copied by this app, and ${num(alreadyAll)} ${alreadyAll === 1 ? "was" : "were"} already there, so ${alreadyAll === 1 ? "it was" : "they were"} checked but not uploaded again.`;
      if (sum.failed) msg += ` <span class="err">${num(sum.failed)} didn't copy.</span> They're still in ${google ? "Google Photos" : "iCloud"}, and you can try them again.`;
      if (copyFinished && p.phase === "stopped") msg = `Paused. ${msg} Click the button above to carry on.`;
      if (copyFinished && p.phase === "error") msg = `<span class="err">${escapeHtml(p.message)}</span><br>${msg}`;
      // Photos in both places: once one is done, point to the other. Each keeps its own
      // progress, and anything already in Immich is checked, not uploaded twice.
      if (copyComplete) msg += `<br>Also have photos in ${google ? "iCloud" : "Google Photos"}? Click <b>Switch to ${google ? "iCloud" : "Google Photos"}</b> in step 2. Photos already in Immich won't be uploaded twice.`;
      $("copy-result").innerHTML = msg;
    }
    show($("copy-next"), !!copyComplete && !copyRunning);
    const fails = S.failures || [];
    show($("fail-box"), fails.length > 0 && !copyRunning);
    $("fail-sum").textContent = `Show the ones that didn't copy (${fails.length}${fails.length === 50 ? "+" : ""})`;
    $("fail-list").innerHTML = fails.map((f) =>
      `<li>${escapeHtml(f.filename)} (${(f.taken || "").slice(0, 10)}): ${escapeHtml(f.error || "")}</li>`).join("");

    // 5 Delete: automatic for iCloud; for Google, a guide to deleting by hand
    const handDelete = google || S.can_delete === false;
    show($("del-google"), handDelete);
    show($("del-icloud"), !handDelete);
    $("months-show").disabled = !anyVerified || copyRunning;
    if (handDelete && monthsShown && copyFinished && lastMonthsAt !== p.started) {
      lastMonthsAt = p.started;                 // a copy just finished: refresh the months
      showMonths().catch(() => {});
    }
    show($("del-preview"), !deleteRunning);
    $("del-preview").disabled = !anyVerified || copyRunning || scopePending;
    show($("del-confirm"), !!deletePreview && !deleteRunning && deletePreview.count > 0);
    if (deletePreview) {
      $("del-summary").textContent = deletePreview.count
        ? `${num(deletePreview.count)} photos and videos (${size(deletePreview.bytes)}) are confirmed in Immich and would be deleted from iCloud and all your Apple devices.`
        : "";
      $("del-err").textContent = deletePreview.count ? "" : "Nothing in your current choice has been copied yet, so there's nothing to delete.";
    }
    show($("del-run"), deleteRunning);
    if (deleteRunning) {
      $("del-bar").style.width = `${pct(p.done, p.total)}%`;
      $("del-count").textContent = `${num(p.done)} of ${num(p.total)}${p.current ? ` · ${p.current}` : ""}`;
    }
    const delFinished = !running && job === "deleting";
    show($("del-done"), delFinished);
    if (delFinished) {
      const c = p.counts || {};
      let m = `<span class="tick">✓</span> Deleted <b>${num(c.deleted)}</b> from iCloud.`;
      if (c.skipped) m += ` ${num(c.skipped)} were kept because they're no longer confirmed in Immich.`;
      if (c.failed) m += ` <span class="err">${num(c.failed)} couldn't be deleted.</span>`;
      if (p.phase === "error") m = `<span class="err">${escapeHtml(p.message)}</span><br>` + m;
      $("del-result").innerHTML = m;
    }

    // 6 Finish
    $("finish-text").textContent = server
      ? `Signs you out of Immich${google ? "" : " and iCloud"} in this browser. Anyone else using the app isn't affected. It also signs you out by itself after 20 minutes with the page closed, but never while it's reading your library or copying, and not until 2 hours after a read finishes${google && S.google.browser ? ", or 12 hours while a copy waits for this computer to wake up" : ""}.`
      : google
        ? "Closes the app. Your progress is saved: open the app again any time and it carries on where it left off. Your Google export stays where it is."
        : "Signs you out of iCloud, deletes the temporary sign-in data and closes the app. Your progress is saved: open the app again any time and it carries on where it left off.";
    if (!$("quit").hidden) $("quit").textContent = server ? "Sign out" : "Sign out and close";
    // Only once something has actually been copied, never during sign-in or a copy.
    show($("tip"), !!sum && sum.verified + sum.deleted > 0 && !running);
    $("bye").innerHTML = server
      ? "<b>Signed out.</b> "
      : "<b>All done.</b> You can close this tab.";

    // log + footer
    $("log").textContent = (p.log || []).join("\n");
    $("foot").textContent = `iCloud to Immich ${S.version}` +
      (server ? " · running on your server · tip: bookmark this page" : " · running on this computer");
  }

  // ---------- polling ----------
  async function poll() {
    if (stopped) return;
    try {
      const snap = await api("/api/state");
      if (stopped) return;            // signed out while this request was on its way
      S = snap;
      failCount = 0;
      rememberRun(S.run_id);
      if (!$("gate").hidden || $("wizard").hidden) {
        show($("gate"), false); show($("wizard"), true);
        store.set("i2i-key", TOKEN);              // works: remember it for next time
      }
      render();
    } catch (x) {
      if (x.badKey) {
        store.del("i2i-key");
        return showGate(TOKEN ? "The saved access key didn't work. It may have changed. Paste the current one." : "");
      }
      if (++failCount > 3) {
        $("foot").textContent = S && S.mode === "server"
          ? "Can't reach the app right now. It may be updating: reload in a minute."
          : "Lost contact with the app. Is its window still open?";
      }
    }
  }

  // Opening the link from the logs on a page that's already showing the key screen
  // only changes the part after "#", which doesn't reload the page. Pick it up anyway.
  window.addEventListener("hashchange", () => {
    const t = new URLSearchParams(location.hash.slice(1)).get("t");
    if (t && t !== TOKEN) { TOKEN = t; stopped = false; poll(); }
  });

  if (!TOKEN) showGate("");
  else poll();
  // Every second while the page is visible. While it's in a background tab, keep
  // checking in every 15 s (browsers may stretch that to once a minute): that's what
  // tells the app someone still has it open, so the 20-minute idle sign-out only
  // happens once the page is really closed.
  let lastPoll = 0;
  setInterval(() => {
    if (!TOKEN || !$("gate").hidden) return;
    const every = document.hidden ? 15000 : 1000;
    if (Date.now() - lastPoll >= every - 50) { lastPoll = Date.now(); poll(); }
  }, 1000);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && TOKEN && $("gate").hidden) { lastPoll = Date.now(); poll(); }
  });
})();
