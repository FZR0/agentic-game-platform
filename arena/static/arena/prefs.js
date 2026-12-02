"use strict";

// 使用者的偏好設定（2026-12-02，使用者要求「右上角的自己點開要有設定」）：外觀（跟著系統／淺色／深色）、
// 各遊戲的預設設定、房間預設。全部存在這台電腦的瀏覽器（localStorage），所以不需要新的請求、也不改資料庫；
// 換電腦或瀏覽器要重新設定。base.html 與 play.html 都載入；app.js 只透過 window.Prefs 讀預設值。
// 頭像選單（_account_menu.html）點外面或按 Esc 收起的程式也在這裡（原本在 base.html，play.html 也要用）。
window.Prefs = (() => {
  const THEME_KEY = "arena.theme";
  const ROOM_KEY = "arena.room.defaults";
  const gameKey = (key) => `arena.defaults.${key}`;

  // localStorage 可能不能用（私密視窗、封鎖網站資料）：讀不到就當沒設定，寫不進去就算了
  const read = (key) => { try { return localStorage.getItem(key); } catch (e) { return null; } };
  const write = (key, value) => { try { localStorage.setItem(key, value); } catch (e) { /* 寫不進去就不記 */ } };
  const readJson = (key) => { try { return JSON.parse(read(key)) || null; } catch (e) { return null; } };

  const catalogEl = document.getElementById("game-catalog");
  const catalog = catalogEl ? JSON.parse(catalogEl.textContent) : [];
  const gameOf = (key) => catalog.find((g) => g.key === key);
  // 對局頁的遊戲（play.html 的 game-config）；設定視窗打開時先選它
  const pageGame = (() => {
    try { return JSON.parse(document.getElementById("game-config")?.textContent || "null")?.key || null; } catch (e) { return null; }
  })();

  function theme() {
    const value = read(THEME_KEY);
    return value === "light" || value === "dark" ? value : "system";
  }

  function setTheme(value) {
    write(THEME_KEY, value);
    if (value === "light" || value === "dark") document.documentElement.dataset.theme = value;
    else delete document.documentElement.dataset.theme;
  }

  // {seat, settings: {欄位: 值}}；沒設定過是 null。「對手」不在預設裡：預設真人的話每次打開遊戲頁都會開一個房間
  const gameDefaults = (key) => readJson(gameKey(key));

  function roomDefaults() {
    const saved = readJson(ROOM_KEY) || {};
    return {
      game: gameOf(saved.game) ? saved.game : catalog[0]?.key,
      lock: saved.lock === "random" ? "random" : "open",
      equity_table: saved.equity_table === "hide" ? "hide" : "show",
    };
  }

  // ---- 設定視窗 ----
  const dialog = document.getElementById("settings-dialog");
  const $ = (id) => document.getElementById(id);

  function select(options, value) {
    const el = document.createElement("select");
    for (const [v, text] of options) el.append(new Option(text, String(v)));
    if (value !== undefined && value !== null && options.some(([v]) => String(v) === String(value))) el.value = String(value);
    return el;
  }

  function labelled(text, control) {
    const label = document.createElement("label");
    label.append(document.createTextNode(text), control);
    return label;
  }

  function saved() {
    $("prefs-saved").textContent = "已存在這台電腦的瀏覽器。換電腦或瀏覽器要重新設定。";
  }

  // 一個遊戲的欄位：我執（只有一個選項的遊戲不列）＋每個開局設定；只用在真人房間的欄位（例如撲克的勝率表）放在「房間預設」
  function renderGameFields(key) {
    const game = gameOf(key);
    const box = $("prefs-game-fields");
    box.replaceChildren();
    if (!game) return;
    const current = gameDefaults(key) || {};
    const save = () => {
      const settings = {};
      box.querySelectorAll("select[data-field]").forEach((el) => { settings[el.dataset.field] = el.value; });
      const seat = box.querySelector("select[data-seat]");
      write(gameKey(key), JSON.stringify({ seat: seat ? seat.value : null, settings }));
      saved();
    };
    if (game.seats.length > 1) {
      const seat = select(game.seats, current.seat);
      seat.dataset.seat = "1";
      box.append(labelled("我執", seat));
    }
    for (const field of game.fields) {
      if (field.pvp_only) continue;
      const el = select(field.options, current.settings?.[field.name] ?? field.default);
      el.dataset.field = field.name;
      box.append(labelled(field.label, el));
    }
    box.querySelectorAll("select").forEach((el) => el.addEventListener("change", save));
  }

  function openDialog() {
    if (!dialog) return;
    document.querySelectorAll("details.account-menu[open]").forEach((menu) => { menu.open = false; });
    dialog.querySelectorAll("input[name=theme]").forEach((input) => { input.checked = input.value === theme(); });
    const games = catalog.map((g) => [g.key, g.name]);
    const here = gameOf(pageGame) ? pageGame : catalog[0]?.key;
    $("prefs-game").replaceWith(Object.assign(select(games, here), { id: "prefs-game" }));
    $("prefs-game").addEventListener("change", () => renderGameFields($("prefs-game").value));
    renderGameFields(here);
    const room = roomDefaults();
    $("prefs-room-game").replaceWith(Object.assign(select(games, room.game), { id: "prefs-room-game" }));
    $("prefs-room-lock").value = room.lock;
    $("prefs-room-equity").value = room.equity_table;
    dialog.showModal();
  }

  if (dialog) {
    dialog.querySelectorAll("input[name=theme]").forEach((input) => {
      input.addEventListener("change", () => { setTheme(input.value); saved(); });
    });
    dialog.addEventListener("change", (event) => {
      if (!["prefs-room-game", "prefs-room-lock", "prefs-room-equity"].includes(event.target.id)) return;
      write(ROOM_KEY, JSON.stringify({
        game: $("prefs-room-game").value, lock: $("prefs-room-lock").value, equity_table: $("prefs-room-equity").value,
      }));
      saved();
      updateCreateRoomLinks();
    });
    // 點對話框外面（::backdrop）也關閉
    dialog.addEventListener("click", (event) => { if (event.target === dialog) dialog.close(); });
  }
  document.querySelectorAll("[data-open-settings]").forEach((button) => button.addEventListener("click", openDialog));

  // 首頁的「建立對戰房間」：照房間預設的遊戲開
  function updateCreateRoomLinks() {
    const game = roomDefaults().game;
    if (!game) return;
    document.querySelectorAll("a[data-create-room]").forEach((link) => { link.href = `/${game}/?room=new`; });
  }
  updateCreateRoomLinks();

  // ---- 頭像選單：點外面或按 Esc 收起（2026-12-01） ----
  document.addEventListener("click", (event) => {
    document.querySelectorAll("details.account-menu[open]").forEach((menu) => { if (!menu.contains(event.target)) menu.open = false; });
  });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    document.querySelectorAll("details.account-menu[open]").forEach((menu) => { menu.open = false; menu.querySelector("summary").focus(); });
  });

  return { theme, setTheme, gameDefaults, roomDefaults };
})();
