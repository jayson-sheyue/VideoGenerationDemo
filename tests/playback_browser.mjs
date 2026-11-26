// Controlled browser regression: real decodable media, no generation API calls.
// PLAYWRIGHT_MODULE=/path/to/playwright/index.mjs VIDEO_FIXTURE=/tmp/clip.mp4 node tests/playback_browser.mjs
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
const { chromium } = await import(
  process.env.PLAYWRIGHT_MODULE || "playwright"
);
const bytes = await readFile(process.env.VIDEO_FIXTURE);
const browser = await chromium.launch({ headless: true, channel: "chrome" });
const context = await browser.newContext({
  viewport: { width: 1440, height: 1000 },
});
const page = await context.newPage();
const errors = [],
  requests = [];
let generated = 0,
  slow = false,
  corrupt = false,
  failDirect = false,
  detailsDone = false,
  ready = true;
page.on("pageerror", (e) => errors.push(e.message));
const stamp = "2026-11-26T12:00:00Z";
const jobs = ["alpha", "beta", "gamma", "delta"].map((id) => ({
  id,
  status: "completed",
  mode: "generate",
  model: "gemini-omni-1.2-flash",
  generate_task: "text_to_video",
  created_at: stamp,
  updated_at: stamp,
  library: {},
  duration_sec: 4,
  playback_ready: true,
  video_url: `/api/jobs/${id}/video`,
  video_uri: `gs://example/${id}.mp4`,
  request: { prompt: `Video ${id}`, mode: "generate" },
  meta: {},
}));
await page.route("**/api/generate", async (route) => {
  generated++;
  await route.fulfill({ status: 500 });
});
await page.route("**/api/jobs**", async (route) => {
  const url = new URL(route.request().url());
  const [, , , id, op] = url.pathname.split("/");
  if (url.pathname === "/api/jobs")
    return route.fulfill({ json: { jobs, storage_ok: true } });
  if (!op) {
    await new Promise((resolve) => setTimeout(resolve, 1800));
    detailsDone = true;
    return route.fulfill({ json: jobs.find((j) => j.id === id) });
  }
  if (op === "playback")
    return route.fulfill({
      json: {
        ready,
        state: ready ? "ready" : "preparing",
        smooth_url: `/api/jobs/${id}/stream?quality=smooth`,
        original_url: `/api/jobs/${id}/stream?quality=original`,
        direct_url: `/api/jobs/${id}/video`,
      },
    });
  if (op === "poster") return route.fulfill({ status: 404 });
  if (!["stream", "video"].includes(op)) return route.fulfill({ status: 404 });
  requests.push({
    id,
    op,
    quality: url.searchParams.get("quality"),
    detailsDone,
  });
  if (failDirect && op === "video") return route.fulfill({ status: 502 });
  if (corrupt && op === "stream") return route.fulfill({ status: 502 });
  if (slow) await new Promise((resolve) => setTimeout(resolve, 1000));
  const range = route.request().headers().range;
  let start = 0,
    end = bytes.length - 1;
  if (range) {
    const m = /^bytes=(\d+)-(\d*)$/.exec(range);
    if (m) {
      start = +m[1];
      if (m[2]) end = Math.min(+m[2], end);
    }
  }
  return route.fulfill({
    status: range ? 206 : 200,
    body: bytes.subarray(start, end + 1),
    headers: {
      "Content-Type": "video/mp4",
      "Accept-Ranges": "bytes",
      "Cache-Control": "private, max-age=3600",
      ...(range
        ? { "Content-Range": `bytes ${start}-${end}/${bytes.length}` }
        : {}),
    },
  });
});
const recent = (id) =>
  page.locator("#recentItems button").filter({ hasText: `Video ${id}` });
try {
  await page.goto(process.env.TEST_URL || "http://127.0.0.1:8087");
  await recent("alpha").waitFor();
  await recent("alpha").click();
  await page.waitForFunction(
    () => document.getElementById("player").readyState >= 2,
  );
  assert.equal(
    requests[0].detailsDone,
    false,
    "media must not wait for task metadata",
  );
  assert.equal(requests[0].quality, "smooth");
  const firstFrame = await page
    .locator("#player")
    .getAttribute("data-first-frame-ms");
  await page.locator("#player").evaluate((v) => {
    v.dataset.retained = "yes";
    v.muted = true;
    return v.play();
  });
  await page.waitForFunction(
    () => document.getElementById("player").currentTime > 0.1,
  );
  await recent("beta").click();
  await page.waitForFunction(
    () => document.getElementById("player").readyState >= 2,
  );
  await recent("alpha").click();
  assert.equal(
    await page.locator("#player").getAttribute("data-retained"),
    "yes",
  );
  assert.equal(await page.locator("#player").evaluate((v) => v.paused), true);
  await page.locator("#playbackQuality").selectOption("original");
  await page.waitForFunction(() =>
    document.getElementById("player").src.includes("quality=original"),
  );
  await page.locator("#playbackQuality").selectOption("smooth");
  await page.waitForFunction(() =>
    document.getElementById("player").src.includes("quality=smooth"),
  );
  // A slow selection that finishes late cannot replace the final selection.
  slow = true;
  await recent("gamma").click();
  await recent("delta").click();
  await recent("alpha").click();
  await page.waitForTimeout(2100);
  assert.match(await page.locator("#player").getAttribute("src"), /alpha/);
  assert.deepEqual(
    await page
      .locator("video")
      .evaluateAll((vs) => vs.filter((v) => !v.paused).map((v) => v.id)),
    [],
  );
  slow = false;
  // Failure of the application transport gets one direct-storage fallback.
  corrupt = true;
  await recent("gamma").click();
  await page.waitForFunction(
    () =>
      document.getElementById("player").readyState >= 2 &&
      document.getElementById("player").src.includes("/gamma/video"),
  );
  // Both routes failing presents a visible retry instead of a permanent spinner.
  failDirect = true;
  await page.locator("#playbackQuality").selectOption("original");
  await page.waitForFunction(
    () => !document.getElementById("playbackError").hidden,
  );
  corrupt = false;
  failDirect = false;
  await page.locator("#retryPlayback").click();
  await page.waitForFunction(() =>
    document.getElementById("player").src.includes("/gamma/stream"),
  );
  await page.getByRole("button", { name: "Portfolio", exact: true }).click();
  assert.equal(
    await page.locator(".work-card video").count(),
    0,
    "gallery must not load videos for thumbnails",
  );
  await page.locator(".work-card .card-open").first().click();
  await page.waitForFunction(() => !document.getElementById("player").paused);
  await page
    .getByRole("button", { name: "Close", exact: true })
    .first()
    .click();
  assert.equal(await page.locator("#player").evaluate((v) => v.paused), true);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.locator(".work-card .card-open").first().click();
  assert.equal(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
    true,
  );
  await page.screenshot({
    path: "/tmp/omni-playback-mobile.png",
    fullPage: true,
  });
  assert.deepEqual(errors, []);
  assert.equal(generated, 0);
  console.log(
    JSON.stringify({
      pass: true,
      firstFrameMs: firstFrame,
      checks:
        "early media, real playback, A-B-A reuse, original/smooth, late results, fallback/retry, static covers, modal stop, mobile, zero generation",
    }),
  );
} finally {
  await browser.close();
}
