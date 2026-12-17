// 由 browser_checks.py 傳入測試對局。所有 HTTP 和 WebSocket 都留在測試瀏覽器內。
const assert = require("node:assert/strict");
const fs = require("node:fs");
const { chromium } = require("playwright");
const fixtures = JSON.parse(fs.readFileSync(0, "utf8"));

async function check(browser, key, width) {
  const f = fixtures[key];
  const page = await browser.newPage({
    viewport: { width, height: 844 }, hasTouch: width < 600, isMobile: width < 600,
  });
  page.setDefaultTimeout(4000);
  const errors = [], moves = [];
  page.on("pageerror", error => errors.push(error.message));
  page.on("dialog", dialog => dialog.accept());
  await page.addInitScript(() => {
    window.WebSocket = class {
      constructor() { window.testSocket = this; }
      close() {}
    };
  });
  let detail = f.detail;
  let reviews = 0;
  await page.route("**/*", route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path === "/" + key + "/") return route.fulfill({ contentType: "text/html;charset=utf-8", body: f.html });
    if (path.startsWith("/static/")) {
      const file = path.slice(8);
      return route.fulfill({ path: file.split("/")[0] + "/static/" + file });
    }
    if (path.endsWith("/models/")) return route.fulfill({ json: { online: false, models: [] } });
    if (path.endsWith("/move/")) {
      const { action } = request.postDataJSON();
      moves.push(action);
      if (f.moves) return route.fulfill({ json: { action, frame: f.moves[action], ai_moves: [] } });
      return route.fulfill({ json: f.result });
    }
    if (path.endsWith("/review/")) {
      if (++reviews === 1) return route.fulfill({ status: 503, json: { error: "offline" } });
      return route.fulfill({ json: { moments: [] } });
    }
    if (path.endsWith("/games/")) {
      return route.fulfill({ json: { game: { id: 1, settings: {} }, frame: f.frame, ai_moves: [] } });
    }
    if (path.endsWith("/lock/")) return route.fulfill({ json: { game: { locked: true } } });
    if (path.endsWith("/room/")) return route.fulfill({ status: 400, json: { error: "不能換座位" } });
    if (path.endsWith("/games/1/")) return route.fulfill({ json: detail });
    return route.abort();
  });
  const open = () => page.goto("http://arena.invalid/" + key + "/?resume=1");
  const click = selector => page.locator(selector).click();
  if (key === "holdem") {
    await page.goto("http://arena.invalid/holdem/");
    await page.locator("#board-info li").first().waitFor({ state: "attached" });
    assert.equal(await page.locator("#board-info li").count(), 6);
    await click("#more-toggle");
    await click("#reference-toggle");
    await page.locator("#reference-panel").waitFor();
    for (const [selector, action] of [
      [".call", "call"], [".raise", "raise 40"], [".fold", "fold"], ['button:text-is("All in")', "allin"],
    ]) {
      await page.reload();
      await click("#game-actions " + selector);
      await page.waitForFunction(() => state.actions.length === 1 && !state.busy);
      assert.equal(moves.at(-1), action);
    }
  } else {
    await open();
    await page.waitForFunction(() => window.testSocket && !document.querySelector("#secondary-actions button").disabled);
    await click("#more-toggle");
    await click("#secondary-actions button");
    await page.waitForFunction(() => state.over && !state.busy);
    assert.deepEqual(moves, ["resign"]);
    assert.match(await page.locator("#game-status").textContent(), /獲勝/);
  }

  if (key === "gomoku") {
    await page.goto("http://arena.invalid/gomoku/");
    await click("#more-toggle");
    await click("#secondary-actions button");
    await page.waitForFunction(() => state.over && !state.busy);
    assert.deepEqual(moves, ["resign", "resign"]);
    detail = f.lobby;
    await open();
    await click("#room-options");
    // 上鎖請求還沒完成時收到另一位玩家入座的推送。
    await page.route("**/lock/", async route => {
      await page.evaluate(data => {
        const socket = window.testSocket;
        socket.onmessage({ target: socket, data: JSON.stringify({ ...data, type: "update" }) });
      }, f.joined);
      assert.ok(await page.locator("#human-seat").isDisabled());
      await route.fallback();
    });
    await click("#room-lock-apply");
    await page.waitForFunction(() => !document.querySelector("#start-room").disabled);
    await click("#room-options");
    await page.locator("#human-seat").selectOption("2");
    await page.waitForFunction(() => document.querySelector("#game-status").textContent.includes("無法更新"));
    assert.equal(await page.locator("#human-seat").inputValue(), "1");

    detail = { ...f.detail, game: { ...f.detail.game, mode: "ai", winner: 2 } };
    await open();
    await click("#retry-review");
    await page.waitForFunction(() => document.querySelector("#review-summary").textContent.includes("沒有找到問題"));
    assert.equal(reviews, 2);
    assert.ok(await page.locator("#retry-review").isHidden());
  }
  assert.deepEqual(errors, []);
  await page.close();
  console.log(key, width, "OK");
}

(async () => {
  const browser = await chromium.launch({ headless: true, executablePath: process.env.CHROMIUM_PATH });
  try {
    for (const width of [1366, 390]) {
      for (const key of Object.keys(fixtures)) await check(browser, key, width);
    }
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
