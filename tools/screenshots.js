// README screenshots: the real wizard page (app/static) with its API answered by sample data.
// Run: npm i playwright && node tools/screenshots.js
const { chromium } = require("playwright");
const fs = require("fs");
const path = require("path");

const STATIC = path.join(__dirname, "..", "app", "static");
const OUT = path.join(__dirname, "..", "docs", "images");
fs.mkdirSync(OUT, { recursive: true });

const base = {
  mode: "server", version: "0.1.8", busy: false, scanned: false, summary: null,
  progress: {}, failures: [], past: [], run_id: "demo", default_immich_url: "",
  immich: { connected: false }, icloud: { status: "signed_out" },
};
const immichOn = { connected: true, url: "http://192.168.1.10:2283", user: "alex@example.com" };
const icloudOn = { status: "signed_in", apple_id: "alex@example.com", library: 18432 };
const summary = (o = {}) => ({
  in_scope: 18432, bytes: 96.4 * 1024 ** 3, live: 6210, edited: 1384, verified: 0, deleted: 0,
  pending: 18432, failed: 0, first: "2014-06-02", last: "2026-12-10",
  library_first: "2014-06-02", library_last: "2026-12-10",
  albums: ["Family", "Summer 2025", "Pets", "Hiking", "Recipes"], ...o,
});

const scenes = {
  "1-sign-in": { ...base },
  "3-choose": { ...base, immich: immichOn, icloud: icloudOn, scanned: true, summary: summary(), choice: "all" },
  "4-copying": {
    ...base, immich: immichOn, icloud: icloudOn, scanned: true, busy: true, choice: "all",
    summary: summary({ verified: 7215, pending: 11217 }),
    progress: {
      job: "transferring", phase: "copying", done: 7215, total: 18432,
      bytes_done: 38.1 * 1024 ** 3, bytes_total: 96.4 * 1024 ** 3, rate: 7.4 * 1024 ** 2,
      current: "IMG_4821.HEIC",
    },
  },
  "5-free-up-space": {
    ...base, immich: immichOn, icloud: icloudOn, scanned: true, choice: "all",
    summary: summary({ verified: 18432, pending: 0 }),
    progress: { job: "transferring", phase: "done" },
    preview: { count: 18432, bytes: 96.4 * 1024 ** 3 },
  },
};

(async () => {
  const browser = await chromium.launch();
  for (const [name, scene] of Object.entries(scenes)) {
    for (const theme of ["light", "dark"]) {
      const ctx = await browser.newContext({ viewport: { width: 860, height: 900 }, deviceScaleFactor: 2, colorScheme: theme });
      const page = await ctx.newPage();
      if (scene.choice) await page.addInitScript((c) => localStorage.setItem("i2i-choice", JSON.stringify({ mode: c })), scene.choice);
      await page.route("http://demo.local/**", async (route) => {
        const u = new URL(route.request().url());
        if (u.pathname.startsWith("/api/")) {
          const body = u.pathname === "/api/state" ? scene
            : u.pathname === "/api/delete/preview" ? scene.preview : {};
          return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) });
        }
        const file = path.join(STATIC, u.pathname === "/" ? "index.html" : u.pathname);
        const type = file.endsWith(".css") ? "text/css" : file.endsWith(".js") ? "text/javascript" : "text/html";
        return route.fulfill({ status: 200, contentType: type, body: fs.readFileSync(file) });
      });
      await page.goto("http://demo.local/#t=demo");
      await page.waitForTimeout(1200);
      let target = "#s-immich";
      if (name === "1-sign-in") {
        await page.fill("input[name=url]", "192.168.1.10:2283");
        await page.fill("input[name=email]", "alex@example.com");
        await page.fill("#f-immich input[name=password]", "password");
        await page.evaluate(() => document.activeElement.blur());
      }
      if (name === "3-choose") target = "#s-library";
      if (name === "4-copying") target = "#s-copy";
      if (name === "5-free-up-space") {
        target = "#s-delete";
        await page.click("#del-preview");
        await page.waitForTimeout(400);
        await page.fill("#del-word", "DELETE");
        await page.evaluate(() => document.activeElement.blur());
      }
      await page.waitForTimeout(600);
      // Shot 1: page header + step 1. Others: just that step, with a margin.
      const clip = await page.evaluate(([sel, withHeader]) => {
        const abs = (el) => { const r = el.getBoundingClientRect(); return { top: r.top + scrollY, bottom: r.bottom + scrollY, left: r.left, right: r.right }; };
        const s = abs(document.querySelector(sel));
        const top = withHeader ? 0 : s.top - 10;
        const pad = 24;
        return { x: Math.max(0, s.left - pad), y: top, width: s.right - s.left + 2 * pad, height: s.bottom + 10 - top };
      }, [target, name === "1-sign-in"]);
      await page.screenshot({ path: path.join(OUT, `${name}-${theme}.png`), clip, fullPage: true });
      await ctx.close();
    }
  }
  await browser.close();
  console.log(fs.readdirSync(OUT).join("\n"));
})();
