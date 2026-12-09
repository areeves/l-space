// Records a short demo of l-space through Swagger UI, with a visible cursor and captions.
//
//   npm install --no-save playwright && npx playwright install chromium   (once)
//   node scripts/demo/record.mjs                 # headless, writes demo/l-space-demo.webm
//   HEADED=1 node scripts/demo/record.mjs        # watch it happen in a real browser window
//
// Needs a running l-space (make up) with the sample library imported and a password set
// for the account below. Settings come from the environment:
//   L_SPACE_URL (http://localhost:8000), DEMO_USER (owner), DEMO_PASSWORD (required),
//   DEMO_QUESTION, SKIP_ASK=1 (no model running), OUT_DIR (demo), PACE (1.0; 0.5 is twice as fast)
//
// The mouse here is Playwright's: it sends real mouse events to the page, but in a headless
// browser there is no pointer to see, so the page gets a drawn cursor that follows those events.

import { chromium } from "playwright";
import { readdirSync, renameSync, statSync } from "node:fs";
import { join } from "node:path";

const BASE = process.env.L_SPACE_URL ?? "http://localhost:8000";
const USER = process.env.DEMO_USER ?? "owner";
const PASSWORD = process.env.DEMO_PASSWORD;
const QUESTION = process.env.DEMO_QUESTION ?? "Which narrators do I listen to the most?";
const SKIP_ASK = process.env.SKIP_ASK === "1";
const OUT_DIR = process.env.OUT_DIR ?? "demo";
const PACE = Number(process.env.PACE ?? "1");
const SIZE = { width: 1280, height: 720 };

if (!PASSWORD) {
  console.error("Set DEMO_PASSWORD to the password of " + USER);
  process.exit(1);
}

// A cursor, a click ripple and a caption bar, drawn above the page. Injected before every load.
const OVERLAY = `
(() => {
  const ready = () => {
    if (document.getElementById("__demo_cursor")) return;
    const style = document.createElement("style");
    style.textContent = \`
      #__demo_cursor { position: fixed; left: 0; top: 0; width: 22px; height: 22px; z-index: 2147483647;
        pointer-events: none; transform: translate(-3px, -2px); transition: transform 80ms; }
      #__demo_cursor.down { transform: translate(-3px, -2px) scale(0.85); }
      .__demo_ripple { position: fixed; width: 36px; height: 36px; margin: -18px 0 0 -18px;
        border-radius: 50%; border: 3px solid #e8590c; z-index: 2147483646; pointer-events: none;
        animation: __demo_ripple 500ms ease-out forwards; }
      @keyframes __demo_ripple { from { transform: scale(0.3); opacity: 1 } to { transform: scale(1.4); opacity: 0 } }
      #__demo_caption { position: fixed; left: 50%; bottom: 28px; transform: translateX(-50%);
        max-width: 80%; padding: 14px 26px; border-radius: 10px; z-index: 2147483645;
        background: rgba(20, 24, 32, 0.92); color: #fff; pointer-events: none;
        font: 600 22px/1.35 system-ui, -apple-system, "Segoe UI", sans-serif; text-align: center;
        opacity: 0; transition: opacity 300ms; }
      #__demo_caption.show { opacity: 1; }
      #__demo_card { position: fixed; inset: 0; z-index: 2147483644; display: flex; flex-direction: column;
        align-items: center; justify-content: center; gap: 18px; background: #14181f; color: #fff;
        font-family: system-ui, -apple-system, "Segoe UI", sans-serif; opacity: 0; transition: opacity 400ms;
        pointer-events: none; }
      #__demo_card.show { opacity: 1; }
      #__demo_card h1 { font-size: 64px; margin: 0; letter-spacing: -1px; }
      #__demo_card p { font-size: 26px; margin: 0; color: #c9d1d9; max-width: 900px; text-align: center; }
    \`;
    document.head.appendChild(style);
    const cursor = document.createElement("div");
    cursor.id = "__demo_cursor";
    cursor.innerHTML = '<svg width="22" height="22" viewBox="0 0 22 22"><path d="M3 2 L3 18 L7.5 13.8 L10.5 20.5 L13.4 19.2 L10.4 12.6 L16.5 12.6 Z" fill="#111" stroke="#fff" stroke-width="1.5" stroke-linejoin="round"/></svg>';
    document.body.appendChild(cursor);
    const caption = document.createElement("div");
    caption.id = "__demo_caption";
    document.body.appendChild(caption);
    const card = document.createElement("div");
    card.id = "__demo_card";
    document.body.appendChild(card);
    const at = window.__demo_pos || { x: -50, y: -50 };
    cursor.style.left = at.x + "px"; cursor.style.top = at.y + "px";
    document.addEventListener("mousemove", (e) => {
      cursor.style.left = e.clientX + "px"; cursor.style.top = e.clientY + "px";
      window.__demo_pos = { x: e.clientX, y: e.clientY };
    }, true);
    document.addEventListener("mousedown", (e) => {
      cursor.classList.add("down");
      const r = document.createElement("div");
      r.className = "__demo_ripple"; r.style.left = e.clientX + "px"; r.style.top = e.clientY + "px";
      document.body.appendChild(r); setTimeout(() => r.remove(), 600);
    }, true);
    document.addEventListener("mouseup", () => cursor.classList.remove("down"), true);
  };
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", ready);
  else ready();
})();
`;

const sleep = (ms) => new Promise((r) => setTimeout(r, ms * PACE));

const browser = await chromium.launch({ headless: !process.env.HEADED });
const context = await browser.newContext({
  viewport: SIZE,
  recordVideo: { dir: OUT_DIR, size: SIZE },
});
await context.addInitScript(OVERLAY);
const page = await context.newPage();

let mouse = { x: SIZE.width / 2, y: SIZE.height / 2 };

// Smoothly scroll an element to the middle of the screen if it is not comfortably in view.
async function bringIntoView(locator) {
  await locator.waitFor();
  const moved = await locator.evaluate((el, h) => {
    const r = el.getBoundingClientRect();
    if (r.top >= 70 && r.bottom <= h - 130) return false;
    el.scrollIntoView({ behavior: "smooth", block: r.height > h * 0.6 ? "start" : "center" });
    return true;
  }, SIZE.height);
  if (moved) await sleep(900);
}

// Glide to the middle of an element (scrolling it into view first) at a steady speed.
async function moveTo(locator) {
  await bringIntoView(locator);
  const box = await locator.boundingBox();
  if (!box) throw new Error("Not visible: " + locator);
  const x = box.x + box.width / 2;
  const y = box.y + box.height / 2;
  const distance = Math.hypot(x - mouse.x, y - mouse.y);
  const steps = Math.max(8, Math.round(distance / 12));
  await page.mouse.move(x, y, { steps });
  mouse = { x, y };
  await sleep(250);
}

async function click(locator) {
  await moveTo(locator);
  await page.mouse.down();
  await sleep(90);
  await page.mouse.up();
  await sleep(400);
}

async function type(locator, text) {
  await click(locator);
  await locator.pressSequentially(text, { delay: 55 * PACE });
  await sleep(300);
}

async function caption(text, holdMs = 2200) {
  await page.evaluate((t) => {
    const el = document.getElementById("__demo_caption");
    if (t) el.textContent = t; // keep the old text while it fades out
    el.classList.toggle("show", Boolean(t));
  }, text);
  if (text) await sleep(holdMs);
}

async function card(title, subtitle, holdMs = 3000) {
  await page.evaluate(([t, s]) => {
    const el = document.getElementById("__demo_card");
    el.innerHTML = t ? `<h1>${t}</h1><p>${s}</p>` : "";
    el.classList.toggle("show", Boolean(t));
  }, [title, subtitle]);
  await sleep(title ? holdMs : 500);
}

// Swagger UI's block for one route, e.g. operation("get", "/library/series-gaps").
// Matched by the path text, which is sturdier than Swagger's generated ids.
function operation(method, path) {
  return page.locator(`.opblock-${method}`).filter({
    has: page.locator(".opblock-summary-path", { hasText: new RegExp(`^${path}$`) }),
  }).first();
}

async function tryRoute(method, path, { fill, note } = {}) {
  const op = operation(method, path);
  await click(op.locator(".opblock-summary").first());
  if (note) await caption(note, 1800);
  await click(op.getByRole("button", { name: "Try it out" }));
  if (fill) await fill(op);
  await click(op.getByRole("button", { name: "Execute" }));
  const body = op.locator(".responses-wrapper .live-responses-table .response-col_description pre").first();
  await body.waitFor({ timeout: 180_000 }); // a slow CPU-only model can take a while
  await moveTo(body);
  await sleep(1500);
  return body;
}

try {
  await page.goto(`${BASE}/docs`);
  await page.locator(".swagger-ui .information-container").waitFor();
  await card("l-space", "Ask questions about your own audiobook library,<br>and get answers checked against your data.", 3500);
  await card("", "");

  await caption("The API is the client: Swagger UI at /docs");
  await caption("");

  // Log in through the Authorize dialog (OAuth2 password flow).
  await click(page.getByRole("button", { name: /Authorize/ }).first());
  const modal = page.locator(".modal-ux");
  await type(modal.locator("#oauth_username"), USER);
  await type(modal.locator("#oauth_password"), PASSWORD);
  await click(modal.locator("button.modal-btn.authorize"));
  await sleep(800);
  await click(modal.locator("button.modal-btn.btn-done"));
  await caption("Logged in with a bearer token. Each account sees only its own books.");
  await caption("");

  await tryRoute("get", "/library/series-gaps", {
    note: "Exact queries run as plain SQL: no model involved",
  });
  await caption("Book 3 of the Ashfall Cycle is missing", 2500);
  await caption("");

  if (!SKIP_ASK) {
    const answer = await tryRoute("post", "/ask", {
      note: "Now a question in plain English",
      fill: async (op) => {
        const box = op.locator("textarea.body-param__text");
        await click(box);
        await page.keyboard.press("ControlOrMeta+A");
        await page.keyboard.press("Backspace");
        await box.pressSequentially(JSON.stringify({ question: QUESTION }, null, 2), { delay: 30 * PACE });
        await sleep(400);
      },
    });
    // Scroll the JSON so the plan, the rows and "grounded" pass by under the captions.
    const scrollTo = (body, word) => body.evaluate((pre, w) => {
      const i = pre.textContent.indexOf(w);
      const line = pre.textContent.slice(0, i).split("\n").length;
      const lh = parseFloat(getComputedStyle(pre).lineHeight) || 16;
      pre.scrollTo({ top: Math.max(0, (line - 3) * lh), behavior: "smooth" });
    }, word);
    await caption("The model picks a plan; code counts the rows", 2800);
    await scrollTo(answer, '"grounded"');
    await sleep(800);
    await caption("The wording is checked against those rows: grounded: true", 2800);
    await caption("");
  }

  await card("l-space", "Local-first · free tools only · Docker<br>github.com/areeves/l-space", 3500);
} finally {
  await page.close();
  await context.close();
  await browser.close();
}

// Playwright names the video after the page; give it a stable name.
const video = readdirSync(OUT_DIR)
  .filter((f) => f.endsWith(".webm") && f !== "l-space-demo.webm")
  .sort((a, b) => statSync(join(OUT_DIR, a)).mtimeMs - statSync(join(OUT_DIR, b)).mtimeMs);
if (video.length) {
  renameSync(join(OUT_DIR, video.at(-1)), join(OUT_DIR, "l-space-demo.webm"));
  console.log(`Wrote ${join(OUT_DIR, "l-space-demo.webm")}`);
  console.log(`For MP4: ffmpeg -i ${OUT_DIR}/l-space-demo.webm -c:v libx264 -preset veryfast -crf 20 -pix_fmt yuv420p ${OUT_DIR}/l-space-demo.mp4`);
}
