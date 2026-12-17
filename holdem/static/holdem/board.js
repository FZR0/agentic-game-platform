"use strict";

// 德州撲克牌桌元件：只負責畫牌桌與產生動作按鈕，對局流程在 arena/app.js。
// frame 由伺服器提供，只含玩家看得到的牌：seats[].cards 是 ["As", "Kd"]（看得到）、[null, null]（背面）或 []（沒有牌）；
// legal 只在輪到玩家時才有（to_call、check、call、raise: [最少, 最多]、allin、pot、bet、current、bb）。
window.GameBoard = (() => {
  const SUIT = { s: "♠", h: "♥", d: "♦", c: "♣" };
  const SUIT_CODE = { "♠": "s", "♥": "h", "♦": "d", "♣": "c" };
  const RED = new Set(["h", "d"]);
  // 大牌桌（2026-12-02，使用者要求「人數多時字的大小不變、不遮住其他字、版面不跑掉」）：
  // 畫布照實際顯示的大小畫（內部解析度＝顯示寬度×裝置像素比），字、牌、名牌都是固定的螢幕像素，不再跟著縮放；
  // 牌桌的大小跟著可用寬度。名牌有三級（完整／精簡／最小），選放得下的最大一級：先算出每個座位的外框
  //（含底牌、莊家鈕、自己的牌型標籤），兩兩不相交、都在畫布內、也不壓到中間的公共牌，才採用。
  const BIG_TABLE = 10; // 11 人以上用寬桌
  const LEVELS = {
    // bw、bh：名牌大小；back、face：別人的牌背面、亮出時的比例（牌面 40×56 為 1）；字級都不小於 11px
    // dealer：莊家鈕半徑；dealerOff：莊家鈕圓心離名牌邊緣多遠（最小級貼在名牌角上）
    full: { bw: 124, bh: 52, font: 13, line: 16, back: 0.75, face: 0.9, dealer: 10, dealerOff: 4 },
    compact: { bw: 78, bh: 36, font: 12, line: 0, back: 0.5, face: 0.65, dealer: 8, dealerOff: 4 },
    mini: { bw: 30, bh: 30, font: 12, line: 0, back: 0, face: 0, dealer: 7, dealerOff: -2 }, // 別人的牌（含攤牌亮出的）看座位清單
  };
  const MY_CARDS = 56 + 25; // 自己的底牌（40×56）加上面的「目前：牌型」標籤
  let G = { W: 640, H: 540, cx: 320, cy: 290, srx: 255, sry: 185, frx: 225, fry: 155, level: "full", L: LEVELS.full };

  // 寬 width、n 人時的版面。牌桌的基本比例：10 人以下 640:540，11 人以上 16:10。
  // 放不下時先讓牌桌變高一點再降級：完整、精簡最多高 25%；最小級可以高到寬度的 1.6 倍（手機上往下捲就看得到）。
  // 字級固定，所以窄螢幕是用「顯示比較少的內容、牌桌變高」換取不重疊，而不是把字縮小
  function geometry(width, n) {
    const W = Math.max(280, Math.round(width));
    const base = Math.round(W / (n > BIG_TABLE ? 1.6 : 640 / 540));
    const heights = (limit) => {
      const list = [];
      for (let h = base; h <= Math.max(base, limit); h = Math.ceil(h * 1.08)) list.push(h);
      return list;
    };
    for (const level of ["full", "compact"]) {
      for (const H of heights(base * 1.25)) {
        const g = place(W, H, n, level);
        if (g.fits) return g;
      }
    }
    let last = null;
    for (const H of heights(W * (n > BIG_TABLE ? 2 : 1.6))) {
      last = place(W, H, n, "mini");
      if (last.fits) return last;
    }
    return last; // 最小級高到 1.6 倍也放不下（量過 280px 寬 16 人仍放得下）時，照最高的那個畫
  }

  // 依名牌等級排座位：座位排在橢圓上，自己在正下方、順時針；回傳每個座位的位置與外框，以及放不放得下
  function place(W, H, n, level) {
    const L = LEVELS[level];
    const otherCard = 56 * Math.max(L.back, L.face);
    const dealerOut = L.dealerOff + L.dealer; // 莊家鈕超出名牌的寬度
    const side = L.bw / 2 + dealerOut + 4; // 外側還要留莊家鈕
    const top = L.bh / 2 + 3 + otherCard;
    const srx = W / 2 - side;
    const sry = (H - 8 - top - L.bh / 2) / 2;
    const cx = W / 2;
    const cy = 4 + top + sry;
    const boxes = [];
    // 自己在正下方；自己的牌和「目前：牌型」比較寬，兩旁至少空 30°，其他人平均分剩下的弧（人少時就是平均分）
    const gap = Math.max((2 * Math.PI) / n, Math.PI / 6);
    for (let i = 0; i < n; i++) {
      const angle = Math.PI / 2 + (i === 0 ? 0 : gap + ((i - 1) * (2 * Math.PI - 2 * gap)) / Math.max(1, n - 1));
      const x = cx + srx * Math.cos(angle);
      const y = cy + sry * Math.sin(angle);
      const me = i === 0;
      const cardsTop = y - L.bh / 2 - 3 - (me ? MY_CARDS : otherCard);
      const half = Math.max(L.bw / 2, me ? 55 : (40 * Math.max(L.back, L.face) * 2 + 4) / 2);
      // 莊家鈕畫在名牌外側（左半邊的座位畫在左邊），才不會朝中間撞到公共牌或旁邊的人
      const dealer = L.bw / 2 + dealerOut;
      const outerLeft = x < cx - 1;
      boxes.push({ x, y, l: Math.min(x - half, outerLeft ? x - dealer : x), r: Math.max(x + half, outerLeft ? x : x + dealer),
        t: cardsTop, b: y + L.bh / 2 });
    }
    // 中間的底池文字與五張公共牌（五張牌寬 224px；畫布窄於 420px 時公共牌縮成 0.8 倍，見 boardScale）
    const halfMiddle = W < 420 ? 96 : 114;
    const middle = { l: cx - halfMiddle, r: cx + halfMiddle, t: cy - 70, b: cy + 24 };
    const hit = (a, b) => a.l < b.r && b.l < a.r && a.t < b.b && b.t < a.b;
    let fits = srx > 0 && sry > 70;
    for (let i = 0; fits && i < n; i++) {
      const a = boxes[i];
      if (a.l < 0 || a.r > W || a.t < 0 || a.b > H || hit(a, middle)) fits = false;
      for (let j = i + 1; fits && j < n; j++) if (hit(a, boxes[j])) fits = false;
    }
    // 絨布至少放得下五張公共牌；很窄的螢幕上座位會壓在桌緣上
    return { W, H, cx, cy, srx, sry, frx: Math.max(srx * 0.86, 124), fry: Math.max(sry * 0.8, 70), level, L, boxes, fits };
  }

  const rankText = (card) => (card[0] === "T" ? "10" : card[0]);
  // 說明中的「A♠」「10♦」→ 內部記法 "As"、"Td"
  const codeOf = (text) => (text ? (text.startsWith("10") ? "T" : text[0]) + SUIT_CODE[text.slice(-1)] : null);

  function actionText(action) {
    if (!action) return "";
    if (action.startsWith("raise ")) return `加注到 ${action.split(" ")[1]}`;
    if (action.startsWith("leave ")) return `${action.split(" ")[1]} 號位離場`;
    return { fold: "棄牌", check: "過牌", call: "跟注", allin: "All in", deal: "下一手", leave: "離場" }[action] ?? action;
  }

  function roundRect(ctx, x, y, w, h, r) {
    ctx.beginPath();
    ctx.moveTo(x + r, y);
    ctx.arcTo(x + w, y, x + w, y + h, r);
    ctx.arcTo(x + w, y + h, x, y + h, r);
    ctx.arcTo(x, y + h, x, y, r);
    ctx.arcTo(x, y, x + w, y, r);
    ctx.closePath();
  }

  function card(ctx, x, y, code, highlight, scale = 1) {
    const w = 40 * scale;
    const h = 56 * scale;
    roundRect(ctx, x, y, w, h, 5);
    if (code) {
      ctx.fillStyle = "#ffffff";
      ctx.fill();
      ctx.strokeStyle = "#888888";
      ctx.lineWidth = 1;
      ctx.stroke();
      ctx.fillStyle = RED.has(code[1]) ? "#d93025" : "#111111";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.font = `bold ${Math.round(17 * scale)}px system-ui, sans-serif`;
      ctx.fillText(rankText(code), x + w / 2, y + h * 0.33);
      ctx.font = `${Math.round(20 * scale)}px system-ui, sans-serif`;
      ctx.fillText(SUIT[code[1]], x + w / 2, y + h * 0.72);
    } else {
      ctx.fillStyle = "#3b5bdb";
      ctx.fill();
      ctx.strokeStyle = "#dbe4ff";
      ctx.lineWidth = 2;
      ctx.stroke();
    }
    if (highlight) {
      ctx.save();
      ctx.strokeStyle = "#1a73e8";
      ctx.lineWidth = 4;
      roundRect(ctx, x - 4, y - 4, w + 8, h + 8, 7);
      ctx.stroke();
      ctx.restore();
    }
  }

  // 自己坐的座位（畫在正下方、底牌畫大）：開放牌桌（2026-11-16）是 frame.my_table_seat，觀戰的人沒有；
  // 其他情況是名稱寫「你」的座位（和 AI 對戰時是 1 號位），找不到時 1 號位在下方
  const mySeat = (frame) => (frame?.table ? frame.my_table_seat : frame?.seats?.find((s) => s.name === "你")?.seat) ?? null;

  function seatPosition(i) {
    const box = G.boxes[i];
    return [box.x, box.y];
  }

  // ---- 動畫 ----
  // 換到新的 frame（AI 行動、發牌、復盤逐步翻）時播一小段動畫：新的公共牌翻開、下注的籌碼滑向底池、
  // 剛行動的座位閃一下、贏家發亮並把底池收過去。只改畫法，局面一律是伺服器給的 frame。
  // 一步之內的順序：剛行動的座位閃一下 → 籌碼滑進底池 → 公共牌翻開（翻牌三張連著翻，轉牌、河牌各隔一下）→ 贏家發亮、收底池
  const FLIP_MS = 320; // 一張公共牌翻開
  const DEAL_GAP_MS = 90; // 翻牌的三張之間
  const STREET_GAP_MS = 380; // 一次發完好幾條街（例如 All in 後直接發完）時，轉牌、河牌之間停一下
  const CHIP_MS = 420; // 籌碼滑向底池
  const FLASH_MS = 700; // 剛行動的座位閃一下
  const WIN_MS = 1300; // 贏家發亮、底池滑過去
  const REDUCED = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches; // 系統要求減少動態時不播
  let shown = null; // 正在顯示的 frame
  let before = null; // 上一個 frame，用來比較哪裡變了；換了一手牌或往回翻就不比較
  let plan = null; // timeline(before, shown)
  let since = 0; // 換到 shown 的時間
  let pending = 0; // requestAnimationFrame 的編號
  let lastCall = null; // 最近一次 draw 的參數，動畫進行中用來重畫

  const ease = (x) => 1 - (1 - Math.min(1, Math.max(0, x))) ** 3;

  // 同一手牌往下一步（不是往回翻）才播動畫
  const forward = (prev, next) => prev && next.seats?.length && prev.hand === next.hand
    && next.board.length >= prev.board.length
    && next.seats.every((s) => s.total >= (prev.seats.find((o) => o.seat === s.seat)?.total ?? 0));

  // 這一步的時間表：哪些座位的籌碼要滑進底池、每張新公共牌什麼時候開始翻、翻完的時間
  function timeline(prev, next) {
    const closed = prev.street !== next.street || (next.hand_over && !prev.hand_over); // 這一輪下注結束，注收進底池
    const chips = [];
    for (const s of next.seats) {
      const old = prev.seats.find((o) => o.seat === s.seat);
      if (!old) continue;
      const added = s.total - old.total;
      const amount = closed ? old.bet + added : added;
      if (amount > 0) chips.push({ seat: s.seat, amount });
    }
    const flips = [];
    let at = chips.length ? CHIP_MS : 0;
    for (let i = prev.board.length; i < next.board.length; i++) {
      if (i > prev.board.length) at += i <= 2 ? DEAL_GAP_MS : STREET_GAP_MS;
      flips.push({ index: i, start: at });
    }
    return { chips, flips, end: flips.length ? at + FLIP_MS : chips.length ? CHIP_MS : 0 };
  }

  // 給 app.js：這一步的動畫要多久，下一個 AI 行動要等它播完才出現
  const stepDelay = (prev, next) => (forward(prev, next) && !REDUCED ? timeline(prev, next).end : 0);

  let observed = null; // 已經在看大小變化的畫布

  // 根字級相對 16px 的倍率（style.css 依文字大小設定改根字級）
  // 牌桌的放大倍率：至少是文字大小的倍率（根字級 / 16），最多再放大 POKER_ZOOM 倍
  //（2026-12-02 使用者：「德州撲克的介面實在是太小了」：名牌字原本 13px，比頁面的字小一大截）。
  // 再放大會讓名牌降級（精簡級看不到名字、最小級連籌碼都沒有；641–1439px 也沒有座位清單），或要把牌桌拉高才放得下
  //（拉高會超出畫面、被下方固定的按鈕列蓋住；牌桌寬度是照視窗高度算的）時，就少放大一點，最少是文字大小的倍率；
  // 怎樣都要拉高才放得下就照最大倍率，交給 geometry（1280×800 開著 AI 教練的 6 人桌實測：約 1.14 倍、完整名牌）
  const POKER_ZOOM = 1.15;
  let zoomCache = null;
  function tableZoom(width, n) {
    const base = (parseFloat(getComputedStyle(document.documentElement).fontSize) || 16) / 16;
    const key = `${width}|${n}|${base}`;
    if (zoomCache?.key === key) return zoomCache.zoom;
    // 先找不拉高牌桌時能達到的最高名牌等級，再取這個等級裡最大的倍率（例如 552px 寬的 6 人桌：放大到底是最小級、
    // 連籌碼都看不到，少放大一點就是精簡級）
    const rank = { full: 3, compact: 2, mini: 1 };
    const max = base * POKER_ZOOM;
    let zoom = max;
    let best = 0;
    for (let z = max; z >= base - 1e-9; z -= 0.01) {
      const g = geometry(width / z, n);
      const unstretched = g.H === Math.round(g.W / (n > BIG_TABLE ? 1.6 : 640 / 540));
      if (unstretched && rank[g.level] > best) { best = rank[g.level]; zoom = z; }
    }
    zoomCache = { key, zoom };
    return zoom;
  }

  function draw(canvas, view) {
    if (observed !== canvas && window.ResizeObserver) {
      observed = canvas;
      const redraw = () => { if (lastCall) render(lastCall[0], lastCall[1], before ? performance.now() - since : Infinity); };
      new ResizeObserver(redraw).observe(canvas);
      window.addEventListener("resize", redraw); // 改文字大小時畫布寬度可能不變，prefs.js 會發 resize
    }
    if (view.frame !== shown) {
      before = forward(shown, view.frame) && !REDUCED ? shown : null;
      plan = before ? timeline(before, view.frame) : null;
      shown = view.frame;
      since = performance.now();
    }
    lastCall = [canvas, view];
    const elapsed = before ? performance.now() - since : Infinity;
    render(canvas, view, elapsed);
    const until = plan ? Math.max(FLASH_MS, plan.end + (view.frame.hand_over ? WIN_MS : 0)) : 0;
    if (elapsed < until + 50 && !pending) {
      pending = requestAnimationFrame(() => {
        pending = 0;
        draw(...lastCall);
      });
    }
  }

  // 公共牌翻開：先是背面變窄，再翻成正面，同時從上方落下一點
  function flipCard(ctx, x, y, code, highlight, progress, scale = 1) {
    if (progress >= 1) {
      card(ctx, x, y, code, highlight, scale);
      return;
    }
    if (progress <= 0) return;
    const t = ease(progress);
    ctx.save();
    ctx.translate(x + 20 * scale, y + 28 * scale - 14 * (1 - t));
    ctx.scale(Math.max(0.05, Math.abs(1 - 2 * t)), 1);
    card(ctx, -20 * scale, -28 * scale, t >= 0.5 ? code : null, false, scale);
    ctx.restore();
  }

  function chip(ctx, x, y, amount, alpha) {
    ctx.save();
    ctx.globalAlpha = alpha;
    // 一小疊籌碼（2026-12-01 牌桌質感）：三層往上錯開，每層有白色邊紋
    for (let k = 2; k >= 0; k--) {
      const cy = y + k * 3;
      ctx.beginPath();
      ctx.arc(x, cy, 9, 0, Math.PI * 2);
      ctx.fillStyle = "#fbbc04";
      ctx.fill();
      ctx.lineWidth = 2;
      ctx.strokeStyle = "#b06000";
      ctx.stroke();
      ctx.setLineDash([3, 4]);
      ctx.lineWidth = 1.5;
      ctx.strokeStyle = "rgba(255,255,255,0.85)";
      ctx.beginPath();
      ctx.arc(x, cy, 6.5, 0, Math.PI * 2);
      ctx.stroke();
      ctx.setLineDash([]);
    }
    ctx.fillStyle = "#ffffff";
    ctx.font = "bold 13px system-ui, sans-serif";
    ctx.textAlign = "left";
    ctx.fillText(String(amount), x + 13, y + 1);
    ctx.restore();
  }

  function ring(ctx, x, y, w, h, grow, color, alpha, width = 4) {
    ctx.save();
    ctx.globalAlpha = alpha;
    ctx.lineWidth = width;
    ctx.strokeStyle = color;
    roundRect(ctx, x - w / 2 - grow, y - h / 2 - grow, w + grow * 2, h + grow * 2, 10 + grow);
    ctx.stroke();
    ctx.restore();
  }

  // 牌桌（2026-12-01 牌桌質感）：四周暗一點的背景、中間亮邊緣暗的絨布、木頭桌緣加一圈亮邊、絨布上一圈淡淡的壓線
  function drawTable(ctx) {
    const { W, H, cx, cy } = G;
    const [rx, ry] = [G.frx, G.fry];
    const room = ctx.createRadialGradient(cx, cy, 60, cx, cy, W * 0.62);
    room.addColorStop(0, "#203049");
    room.addColorStop(1, "#0e1521");
    ctx.fillStyle = room;
    ctx.fillRect(0, 0, W, H);
    ctx.save();
    ctx.shadowColor = "rgba(0,0,0,0.55)";
    ctx.shadowBlur = 24;
    ctx.shadowOffsetY = 8;
    ctx.beginPath();
    ctx.ellipse(cx, cy, rx + 7, ry + 7, 0, 0, Math.PI * 2);
    const rail = ctx.createLinearGradient(0, cy - ry, 0, cy + ry);
    rail.addColorStop(0, "#52647e");
    rail.addColorStop(1, "#28384e");
    ctx.fillStyle = rail;
    ctx.fill();
    ctx.restore();
    ctx.beginPath();
    ctx.ellipse(cx, cy, rx + 6, ry + 6, 0, 0, Math.PI * 2);
    ctx.lineWidth = 1.5;
    ctx.strokeStyle = "rgba(255,255,255,0.22)";
    ctx.stroke();
    ctx.beginPath();
    ctx.ellipse(cx, cy, rx - 6, ry - 6, 0, 0, Math.PI * 2);
    const felt = ctx.createRadialGradient(cx, cy - 20, 20, cx, cy, rx);
    felt.addColorStop(0, "#168669");
    felt.addColorStop(1, "#08493f");
    ctx.fillStyle = felt;
    ctx.fill();
    ctx.lineWidth = 2;
    ctx.strokeStyle = "rgba(0,0,0,0.3)";
    ctx.stroke();
    ctx.beginPath();
    ctx.ellipse(cx, cy, Math.max(20, rx - 34), Math.max(20, ry - 30), 0, 0, Math.PI * 2);
    ctx.lineWidth = 1;
    ctx.strokeStyle = "rgba(255,255,255,0.08)";
    ctx.stroke();
  }

  // 座位的狀態文字：這一輪的動作（過牌、跟注、加注…）；這一輪還沒動作就寫這手牌已經下注的總額；All in 的人一律寫 All in。
  // 攤牌時亮出的別人的牌，直接寫牌型。畫布和手機的座位清單共用（2026-12-01）
  function seatStatus(s, me) {
    const shownHand = s.seat !== me && s.hand_name ? s.hand_name : "";
    if (s.won) return [`贏得 ${s.won}`, shownHand].filter(Boolean).join("・");
    if (s.folded) return "已棄牌";
    if (shownHand) return shownHand;
    if (s.allin) return `All in（共 ${s.total}）`;
    if (s.last) return s.last === "跟注" && s.bet ? `跟注 ${s.bet}` : s.last; // 下注收進底池後 bet 是 0，只寫「跟注」
    return s.total ? `已下注 ${s.total}` : "";
  }

  // 手機的座位清單（2026-12-01，使用者選的做法）：牌桌在手機上縮成一半，座位字只剩 6–7px，
  // 完整資訊改列在牌桌下方（style.css 只在 640px 以下顯示）。只用 frame 裡的資料，所以和畫布一樣不會多露牌；
  // 名稱是使用者取的，一律用 textContent
  function renderSeats(frame, container) {
    const me = mySeat(frame);
    const span = (className, text) => Object.assign(document.createElement("span"), { className, textContent: text });
    const rows = (frame.seats || []).map((s) => {
      const li = document.createElement("li");
      li.dataset.seat = s.seat;
      const turn = (frame.acting ?? frame.to_move) === s.seat && !frame.hand_over;
      li.classList.toggle("turn", turn);
      li.classList.toggle("me", s.seat === me);
      li.classList.toggle("folded", Boolean(s.folded || s.out));
      li.classList.toggle("won", Boolean(s.won));
      li.classList.toggle("empty", Boolean(s.empty));
      const cardsBox = span("seat-cards", "");
      for (const code of s.cards || []) {
        if (!code) continue; // 背面朝上的牌不寫
        cardsBox.append(span(RED.has(code[1]) ? "red" : "", `${rankText(code)}${SUIT[code[1]]}`), " ");
      }
      const name = s.empty ? "空位" : [s.name, s.role].filter(Boolean).join("・");
      const chips = s.empty ? "" : s.out ? "籌碼輸光" : `籌碼 ${s.stack}`;
      li.append(span("seat-no", String(s.seat)), span("seat-name", name), span("seat-chips", chips),
        span("seat-status", s.empty ? "" : seatStatus(s, me)), cardsBox);
      return li;
    });
    container.replaceChildren(...rows);
    container.hidden = !rows.length;
  }

  function render(canvas, view, elapsed) {
    const { frame } = view;
    const n = frame.seats?.length || 0;
    // 顯示寬度取不到（牌桌還沒顯示）時當成 640；寬桌時讓 CSS 給牌桌更多寬度（style.css 的 .wide-table）
    canvas.classList.toggle("wide-table", n > BIG_TABLE);
    canvas.classList.add("poker-table"); // style.css 讓牌桌比方形棋盤寬（牌桌比例 640:540，不是正方形）
    // 文字大小（2026-12-02，設定視窗的小／中／大）：整張牌桌照倍率放大畫（tableZoom），
    // 版面在除以倍率後的寬度上算，所以「不重疊、不出界」的檢查照樣成立，放不下時一樣是降級名牌而不是縮字
    const width = canvas.clientWidth || 640;
    const zoom = tableZoom(width, Math.max(n, 2));
    G = geometry(width / zoom, Math.max(n, 2));
    const dpr = window.devicePixelRatio || 1;
    const [pw, ph] = [Math.round(G.W * zoom * dpr), Math.round(G.H * zoom * dpr)];
    if (canvas.width !== pw || canvas.height !== ph) { // 改大小會清空畫布，只在不同時才設
      canvas.width = pw;
      canvas.height = ph;
    }
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr * zoom, 0, 0, dpr * zoom, 0, 0);
    const spot = codeOf(view.spot);
    drawTable(ctx);

    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillStyle = "#f1f3f4";
    if (!n) {
      ctx.font = "18px system-ui, sans-serif";
      ctx.fillText("發牌中…", G.cx, G.cy);
      return;
    }
    ctx.font = "15px system-ui, sans-serif";
    ctx.fillText(`第 ${frame.hand} 手牌　${frame.street}　底池 ${frame.pot}`, G.cx, G.cy - 58);
    const bs = G.W < 420 ? 0.8 : 1; // 窄畫布的公共牌縮成 0.8 倍（牌面數字仍有 14px），兩旁的座位才擠得進去
    for (let i = 0; i < 5; i++) {
      const code = frame.board[i];
      const x = G.cx - 2.5 * 46 * bs + i * 46 * bs + 3 * bs;
      const flip = plan?.flips.find((f) => f.index === i);
      const progress = flip ? (elapsed - flip.start) / FLIP_MS : 1;
      if (!code || progress <= 0) {
        roundRect(ctx, x, G.cy - 36 * bs, 40 * bs, 56 * bs, 5);
        ctx.setLineDash([4, 3]);
        ctx.strokeStyle = "rgba(255,255,255,0.22)";
        ctx.lineWidth = 1;
        ctx.stroke();
        ctx.setLineDash([]);
      }
      if (code) flipCard(ctx, x, G.cy - 36 * bs, code, code === spot, progress, bs);
    }

    // 座位：底牌一律放在自己座位框的正上方，不伸進牌桌中間，才不會擋到公共牌與底池。
    // 名牌等級 G.level 由 geometry 依可用空間決定（完整：名稱＋籌碼＋狀態；精簡：座位號・籌碼＋狀態；最小：座位號）
    const { L, level } = G;
    const [bw, bh] = [L.bw, L.bh]; // 和 geometry 算外框用的尺寸一樣，量過不重疊的才是實際畫出來的
    const places = {};
    const won = frame.hand_over && !(before && before.hand_over); // 這一步剛結束這手牌
    const me = mySeat(frame);
    const offset = Math.max(0, frame.seats.findIndex((s) => s.seat === me)); // 自己的座位轉到正下方
    const plateRadius = level === "mini" ? bh / 2 : 10;
    frame.seats.forEach((s, i) => {
      const [x, y] = seatPosition((i - offset + n) % n);
      places[s.seat] = [x, y];
      if (s.empty) { // 開放牌桌的空位
        ctx.globalAlpha = 0.45;
        roundRect(ctx, x - bw / 2, y - bh / 2, bw, bh, plateRadius);
        ctx.setLineDash([5, 4]);
        ctx.lineWidth = 1;
        ctx.strokeStyle = "#9aa0a6";
        ctx.stroke();
        ctx.setLineDash([]);
        ctx.fillStyle = "#f1f3f4";
        ctx.font = `${L.font}px system-ui, sans-serif`;
        ctx.fillText(level === "full" ? `${s.seat} 號位　空位` : level === "compact" ? `${s.seat}・空位` : String(s.seat), x, y);
        ctx.globalAlpha = 1;
        return;
      }
      const old = before?.seats.find((o) => o.seat === s.seat);
      const turn = (frame.acting ?? frame.to_move) === s.seat && !frame.hand_over;
      const fading = s.folded && old && !old.folded ? 1 - 0.4 * ease(elapsed / 300) : s.folded ? 0.6 : 1;
      ctx.globalAlpha = s.out ? 0.35 : fading;
      roundRect(ctx, x - bw / 2, y - bh / 2, bw, bh, plateRadius);
      if (turn) {
        ctx.fillStyle = "#c5f688";
      } else {
        const plate = ctx.createLinearGradient(0, y - bh / 2, 0, y + bh / 2);
        plate.addColorStop(0, "#344860");
        plate.addColorStop(1, "#172334");
        ctx.fillStyle = plate;
      }
      ctx.save();
      ctx.shadowColor = "rgba(0,0,0,0.35)";
      ctx.shadowBlur = 12;
      ctx.shadowOffsetY = 3;
      ctx.fill();
      ctx.restore();
      ctx.lineWidth = turn ? 3 : 1;
      ctx.strokeStyle = s.won ? "#fbbc04" : turn ? "#f9ab00" : "#555555";
      ctx.stroke();
      ctx.fillStyle = turn ? "#202124" : "#f1f3f4";
      const label = s.seat === me ? "你" : String(s.seat);
      const chips = s.out ? "輸光" : String(s.stack);
      const status = seatStatus(s, me);
      const statusColor = s.won ? "#e37400" : turn ? "#5f6368" : "#fde68a";
      if (level === "full") {
        ctx.font = `bold ${L.font}px system-ui, sans-serif`;
        ctx.fillText([s.name, s.role].filter(Boolean).join("　"), x, y - L.line, bw - 8);
        ctx.font = `${L.font}px system-ui, sans-serif`;
        ctx.fillText(s.out ? "籌碼輸光" : `籌碼 ${s.stack}${s.allin ? "（All in）" : ""}`, x, y, bw - 8);
        if (status) {
          ctx.fillStyle = statusColor;
          ctx.font = `${L.font - 1}px system-ui, sans-serif`;
          ctx.fillText(status, x, y + L.line, bw - 8);
        }
      } else if (level === "compact") {
        ctx.font = `bold ${L.font}px system-ui, sans-serif`;
        ctx.fillText(`${label}・${chips}`, x, y - (status ? 7 : 0), bw - 6);
        if (status) {
          ctx.fillStyle = statusColor;
          ctx.font = "11px system-ui, sans-serif";
          ctx.fillText(status, x, y + 9, bw - 6);
        }
      } else {
        ctx.font = `bold ${L.font}px system-ui, sans-serif`;
        ctx.fillText(label, x, y + 1);
      }
      // 自己的牌 40×56；別人的牌：背面依等級縮小（最小級不畫背面），亮出時大一點才看得清楚牌面
      const shown = s.cards.some(Boolean);
      const scale = s.seat === me ? 1 : shown ? L.face : L.back;
      const [w, h] = [40 * scale, 56 * scale];
      const top = y - bh / 2 - 3 - h;
      if (scale) s.cards.forEach((code, k) => card(ctx, x - w - 2 + k * (w + 4), top, code, code && code === spot, scale));
      ctx.globalAlpha = 1;
      if (s.seat === me && s.hand_name) {
        // 自己目前的牌型：寫在自己的底牌上方
        const text = `目前：${s.hand_name}`;
        ctx.font = "bold 13px system-ui, sans-serif";
        const tw = ctx.measureText(text).width + 16;
        roundRect(ctx, x - tw / 2, top - 25, tw, 22, 11);
        ctx.fillStyle = "#fde68a";
        ctx.fill();
        ctx.fillStyle = "#202124";
        ctx.fillText(text, x, top - 13);
      }
      if (s.button) {
        const off = bw / 2 + L.dealerOff;
        const [dx, dy] = [x < G.cx - 1 ? x - off : x + off, y - bh / 2 + 4]; // 外側，和 place 的外框一致
        ctx.beginPath();
        ctx.arc(dx, dy, L.dealer, 0, Math.PI * 2);
        ctx.fillStyle = "#ffffff";
        ctx.fill();
        ctx.fillStyle = "#202124";
        ctx.font = `bold ${Math.max(11, L.dealer + 2)}px system-ui, sans-serif`;
        ctx.fillText("D", dx, dy + 1);
      }
      // 剛行動的座位閃一下
      if (frame.last_seat === s.seat && elapsed < FLASH_MS) {
        ring(ctx, x, y, bw, bh, 3, "#fbbc04", 1 - elapsed / FLASH_MS);
      }
      // 贏家發亮：公共牌翻完之後，兩圈往外擴散的光
      if (won && s.won) {
        for (let k = 0; k < 2; k++) {
          const p = (elapsed - (plan?.end ?? 0) - k * 400) / 800;
          if (p > 0 && p < 1) ring(ctx, x, y, bw, bh, 4 + 14 * ease(p), "#fbbc04", 1 - p, 3);
        }
      }
    });

    // 籌碼動畫畫在最上層：這一步下的注（換街時連同上一輪的注）先滑進底池；公共牌翻完後，底池滑向贏家
    if (!plan) return;
    const pot = [G.cx, G.cy - 58];
    for (const { seat, amount } of plan.chips) {
      const p = elapsed / CHIP_MS;
      if (p < 1) {
        const [x, y] = places[seat];
        const t = ease(p);
        chip(ctx, x + (pot[0] - x) * t * 0.85, y + (pot[1] - y) * t * 0.85, amount, 1 - 0.5 * t);
      }
    }
    if (won) {
      const p = (elapsed - plan.end - 250) / (WIN_MS - 500); // 先停一下讓人看到攤牌，再把底池收給贏家
      if (p > 0 && p < 1) {
        const t = ease(p);
        for (const s of frame.seats.filter((x) => x.won)) {
          const [x, y] = places[s.seat];
          chip(ctx, pot[0] + (x - pot[0]) * t, pot[1] + (y - pot[1]) * t, s.won, 1);
        }
      }
    }
  }

  function button(label, onClick, enabled, className = "") {
    const b = document.createElement("button");
    b.type = "button";
    b.textContent = label;
    b.className = className;
    b.disabled = !enabled;
    b.addEventListener("click", onClick);
    return b;
  }

  // 依局面產生動作按鈕。第一排是決定：棄牌（紅）、過牌或跟注（藍）、加注到 X、All in；
  // 第二排是加注金額：最小、半個底池、一個底池或自己輸入（按 Enter 直接加注）。一手結束後只有「下一手」。
  // live：牌局在進行（已開始、沒結束、不是復盤、沒在等伺服器），不管輪到誰；離場不一定要輪到自己
  function renderControls(frame, container, enabled, playAction, live = enabled) {
    container.replaceChildren();
    if (!frame || frame.result) return;
    // 離場（使用者要求）：一手牌之間直接結束；一手牌進行中等於先棄牌。放在最右邊，免得誤按。
    // 送什麼由伺服器決定（frame.leave_action）：開桌的人（1 號位）結束牌局；真人對戰的其他真人放棄籌碼離開，
    // 牌局由其他人繼續（2026-11-16 補上，之前他們沒有這個按鈕、走不了）；觀戰的人與已經離場的人沒有
    const host = frame.leave_action === "leave";
    const leave = button("離場", () => {
      const ask = host
        ? (frame.hand_over ? "確定要離場嗎？會帶走目前的籌碼，結束這場牌局。"
          : "確定要離場嗎？這手牌會直接棄牌，已經下的注不會退回。")
        : (frame.table ? "確定要離場嗎？你會下桌到觀戰席，剩下的籌碼放棄（再上桌時重新拿起始籌碼）。"
          : "確定要離場嗎？剩下的籌碼會放棄、這場牌局算你輸，其他人會繼續玩。")
          + (frame.hand_over || !frame.legal ? "" : "這手牌會直接棄牌。");
      if (window.confirm(ask)) playAction(frame.leave_action);
    }, live && Boolean(frame.leave_now), "leave");
    leave.hidden = !frame.leave_action;
    if (frame.hand_over) {
      // 開放牌桌（2026-11-16）下一手由伺服器自動發，沒有「下一手」按鈕
      if (frame.table) container.append(leave);
      else if (frame.to_move === 1) container.append(button("下一手", () => playAction("deal"), enabled, "primary"), leave);
      return;
    }
    const legal = frame.legal;
    if (!legal) {
      // 沒輪到自己：已經棄牌（或輸光）的真人對戰玩家仍可以離場
      if (!host && frame.leave_now) container.append(leave);
      return;
    }
    if (legal.call) container.append(button("棄牌", () => playAction("fold"), enabled, "fold"));
    container.append(legal.check
      ? button("過牌", () => playAction("check"), enabled, "call")
      : button(`跟注 ${legal.to_call}`, () => playAction("call"), enabled, "call"));
    let sizes = null;
    if (legal.raise) {
      const [low, high] = legal.raise;
      const clamp = (v) => Math.min(high, Math.max(low, Math.round(v / 10) * 10));
      const potSize = (f) => clamp(legal.current + f * (legal.pot + legal.to_call));
      const input = document.createElement("input");
      Object.assign(input, { type: "number", min: String(low), max: String(high), step: "10", value: String(low) });
      input.className = "raise-amount";
      input.disabled = !enabled;
      input.setAttribute("aria-label", "加注到的金額");
      const amount = () => clamp(Number(input.value) || low);
      const commit = () => playAction(amount() >= high ? "allin" : `raise ${amount()}`);
      const raise = button("", commit, enabled, "raise");
      const show = () => { raise.textContent = `加注到 ${amount()}`; };
      input.addEventListener("input", show);
      input.addEventListener("keydown", (event) => {
        if (event.key === "Enter" && !input.disabled) commit();
      });
      show();
      container.append(raise);
      sizes = document.createElement("div");
      sizes.className = "raise-sizes";
      for (const [label, value] of [["最小", low], ["½ 底池", potSize(0.5)], ["1 底池", potSize(1)]]) {
        sizes.append(button(label, () => { input.value = String(value); show(); }, enabled));
      }
      sizes.append(input);
    }
    if (legal.allin) {
      container.append(button("All in", () => {
        if (window.confirm("確定要 All in 嗎？")) playAction("allin");
      }, enabled));
    }
    container.append(leave);
    if (sizes) container.append(sizes);
  }

  // 勝率表用：玩家目前起手牌的代號，例如 AA、AKs（同花）、AKo（不同花）
  const ORDER = "23456789TJQKA";
  function referenceKey(frame) {
    const cards = frame?.seats?.find((s) => s.seat === mySeat(frame))?.cards;
    if (!cards || cards.length !== 2 || cards.includes(null)) return null;
    const [a, b] = [...cards].sort((x, y) => ORDER.indexOf(y[0]) - ORDER.indexOf(x[0]));
    if (a[0] === b[0]) return a[0] + b[0];
    return a[0] + b[0] + (a[1] === b[1] ? "s" : "o");
  }

  const turnHint = (frame) => {
    if (frame.hand_over) {
      return frame.table ? `${frame.hand_result}幾秒後自動發下一手。` : `${frame.hand_result}按「下一手」繼續，或按「離場」結束牌局。`;
    }
    const mine = frame.seats?.find((s) => s.seat === mySeat(frame))?.hand_name;
    const parts = [frame.legal?.call ? `要跟注 ${frame.legal.to_call}（底池 ${frame.pot}）` : "", mine ? `你目前是${mine}` : ""];
    return parts.filter(Boolean).join("；");
  };

  return {
    draw,
    pointAt: () => null, // 撲克不用點牌桌，動作都在按鈕
    canPlay: () => false,
    emptyFrame: () => ({ seats: [], board: [], pot: 0, to_move: 0, hand_over: false }),
    actionText,
    turnHint,
    stepDelay,
    referenceKey,
    renderControls,
    renderSeats,
    layout: geometry,
    zoom: tableZoom, // 量測用：zoom(顯示寬度, 人數) 回傳牌桌實際的放大倍率 // 量測用（2026-12-02）：layout(顯示寬度, 人數) 回傳選到的名牌等級與每個座位的外框
    extraActions: [],
  };
})();
