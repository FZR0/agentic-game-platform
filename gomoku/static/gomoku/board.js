"use strict";

// 五子棋棋盤元件：只負責畫圖與座標換算，對局流程在 arena/app.js。
// frame 由伺服器提供：board 是 225 個字元（由第 1 列往上、每列 A 到 O；. 空、B 黑、W 白），last 是最後一手。
window.GameBoard = (() => {
  const SIZE = 15;
  const COLS = "ABCDEFGHIJKLMNO";
  const PAD = 36;
  const STARS = [[3, 3], [11, 3], [7, 7], [3, 11], [11, 11]];
  const SEAT_STONE = { 1: "B", 2: "W" };

  let CELL = 0;
  const toPixel = (x, y, canvas) => [PAD + x * CELL, PAD + (SIZE - 1 - y) * CELL];
  const parse = (name) => [COLS.indexOf(name[0]), Number(name.slice(1)) - 1];
  const nameOf = (x, y) => COLS[x] + (y + 1);

  function stone(ctx, canvas, name, color, alpha = 1, scale = 1) {
    const [px, py] = toPixel(...parse(name), canvas);
    ctx.globalAlpha = alpha;
    ctx.beginPath();
    ctx.arc(px, py, CELL * 0.44 * scale, 0, Math.PI * 2);
    const r = CELL * 0.46 * scale;
    const shade = ctx.createRadialGradient(px - r * .35, py - r * .4, 0, px, py, r);
    shade.addColorStop(0, color === "B" ? "#49515b" : "#ffffff");
    shade.addColorStop(.62, color === "B" ? "#1b2129" : "#f5f4ed");
    shade.addColorStop(1, color === "B" ? "#090d12" : "#cdcac2");
    ctx.fillStyle = shade;
    ctx.fill();
    ctx.strokeStyle = color === "B" ? "#0c1018" : "#948873";
    ctx.lineWidth = 1;
    ctx.stroke();
    ctx.globalAlpha = 1;
  }

  function ring(ctx, canvas, name, color, dash) {
    const [px, py] = toPixel(...parse(name), canvas);
    ctx.save();
    ctx.setLineDash(dash);
    ctx.lineWidth = 3;
    ctx.strokeStyle = color;
    ctx.beginPath();
    ctx.arc(px, py, CELL * 0.5, 0, Math.PI * 2);
    ctx.stroke();
    ctx.restore();
  }

  // 黑棋禁手點（伺服器在 frame.forbidden 列出）：畫禁止符號，這一點不能下
  function banMark(ctx, canvas, name) {
    const [px, py] = toPixel(...parse(name), canvas);
    const r = CELL * 0.3;
    ctx.save();
    ctx.strokeStyle = "#d93025";
    ctx.lineWidth = 2.5;
    ctx.beginPath();
    ctx.arc(px, py, r, 0, Math.PI * 2);
    ctx.moveTo(px - r * Math.SQRT1_2, py - r * Math.SQRT1_2);
    ctx.lineTo(px + r * Math.SQRT1_2, py + r * Math.SQRT1_2);
    ctx.stroke();
    ctx.restore();
  }

  // 說明中的座標：用十字線拉出所在的行列，再畫一圈，找點比較容易
  function spot(ctx, canvas, name) {
    const [px, py] = toPixel(...parse(name), canvas);
    ctx.save();
    ctx.strokeStyle = "rgba(26, 115, 232, 0.55)";
    ctx.lineWidth = 3;
    ctx.beginPath();
    ctx.moveTo(PAD, py);
    ctx.lineTo(canvas.width - PAD, py);
    ctx.moveTo(px, PAD);
    ctx.lineTo(px, canvas.height - PAD);
    ctx.stroke();
    ctx.restore();
    ring(ctx, canvas, name, "#1a73e8", []);
  }

  // 先選再確認（2026-12-02）：選好、還沒確認的一手畫成半透明的子，加上橘色的行列線和外圈，
  // 手機上手指蓋住的地方也看得出選在哪一行哪一列；和說明座標的藍色標示分開
  function chosenMark(ctx, canvas, name, color) {
    const [px, py] = toPixel(...parse(name), canvas);
    ctx.save();
    ctx.strokeStyle = "rgba(230, 120, 0, 0.6)";
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.moveTo(PAD, py);
    ctx.lineTo(canvas.width - PAD, py);
    ctx.moveTo(px, PAD);
    ctx.lineTo(px, canvas.height - PAD);
    ctx.stroke();
    ctx.restore();
    stone(ctx, canvas, name, color, 0.7);
    ring(ctx, canvas, name, "#e67800", []);
  }

  // 新落下的一子放大進場（動畫）；系統要求減少動態時不播。局面一律是伺服器給的 frame
  // 「新的一子」是玩家剛點、還在等伺服器的那一子，或局面上的最後一手；同一子只播一次，伺服器確認時不再重播
  const DROP_MS = 180;
  const REDUCED = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
  let popped = null;
  let first = true; // 剛打開頁面時的棋子不播
  let since = -Infinity;
  let pending = 0;
  let lastCall = null;

  function draw(canvas, view) {
    const newest = view.pending || view.frame.last;
    if (newest !== popped || first) {
      since = !first && !REDUCED ? performance.now() : -Infinity;
      popped = newest;
      first = false;
    }
    lastCall = [canvas, view];
    const p = (performance.now() - since) / DROP_MS;
    render(canvas, view, p < 1 ? 0.5 + 0.5 * (1 - (1 - p) ** 3) : 1);
    if (p < 1 && !pending) {
      pending = requestAnimationFrame(() => {
        pending = 0;
        draw(...lastCall);
      });
    }
  }

  function render(canvas, view, grow) {
    const ctx = canvas.getContext("2d");
    CELL = (canvas.width - PAD * 2) / (SIZE - 1);
    const wood = ctx.createLinearGradient(0, 0, canvas.width, canvas.height);
    wood.addColorStop(0, "#f0cd98");
    wood.addColorStop(1, "#d4a466");
    ctx.fillStyle = wood;
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.strokeStyle = "#5a4320";
    ctx.fillStyle = "#5a4320";
    ctx.lineWidth = 1;
    for (let i = 0; i < SIZE; i++) {
      const p = PAD + i * CELL;
      ctx.beginPath();
      ctx.moveTo(PAD, p);
      ctx.lineTo(canvas.width - PAD, p);
      ctx.moveTo(p, PAD);
      ctx.lineTo(p, canvas.height - PAD);
      ctx.stroke();
    }
    for (const [x, y] of STARS) {
      const [px, py] = toPixel(x, y, canvas);
      ctx.beginPath();
      ctx.arc(px, py, 4, 0, Math.PI * 2);
      ctx.fill();
    }
    ctx.font = "bold 17px system-ui, sans-serif"; // 座標字放大（2026-12-02）：手機上畫布縮成一半左右，14px 只剩 7px 看不清楚
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    for (let i = 0; i < SIZE; i++) {
      const [px] = toPixel(i, 0, canvas);
      const [, py] = toPixel(0, i, canvas);
      ctx.fillText(COLS[i], px, canvas.height - PAD / 2 + 4);
      ctx.fillText(String(i + 1), PAD / 2 - 4, py);
    }

    const { frame } = view;
    for (let i = 0; i < frame.board.length; i++) {
      const c = frame.board[i];
      const name = nameOf(i % SIZE, Math.floor(i / SIZE));
      if (c !== ".") stone(ctx, canvas, name, c, 1, name === popped ? grow : 1);
    }
    for (const name of frame.forbidden || []) banMark(ctx, canvas, name);
    if (view.showNumbers) {
      ctx.font = "bold 15px system-ui, sans-serif";
      view.actions.forEach((name, i) => {
        if (name === "resign") return; // 認輸不是棋子，沒有位置
        const [px, py] = toPixel(...parse(name), canvas);
        const last = i === view.actions.length - 1;
        ctx.fillStyle = last ? "#e8453c" : i % 2 === 0 ? "#f8f8f8" : "#111111";
        ctx.fillText(String(i + 1), px, py + 1);
      });
    } else if (frame.last) {
      const [px, py] = toPixel(...parse(frame.last), canvas);
      ctx.fillStyle = "#e8453c";
      ctx.beginPath();
      ctx.arc(px, py, 5, 0, Math.PI * 2);
      ctx.fill();
    }
    // 認輸沒有棋盤座標，不可用來計算棋子的漸層中心。
    if (view.pending && view.pending !== "resign") {
      stone(ctx, canvas, view.pending, SEAT_STONE[view.hoverSeat], 1, view.pending === popped ? grow : 1);
    }
    if (view.hover) stone(ctx, canvas, view.hover, SEAT_STONE[view.hoverSeat], 0.4);
    if (view.chosen) chosenMark(ctx, canvas, view.chosen, SEAT_STONE[view.hoverSeat]);
    if (view.marks) {
      stone(ctx, canvas, view.marks.played, SEAT_STONE[view.marks.seat], 0.45);
      ring(ctx, canvas, view.marks.played, "#d93025", []);
      ring(ctx, canvas, view.marks.best, "#1e8e3e", [6, 4]);
    }
    if (view.spot) spot(ctx, canvas, view.spot);
  }

  // 滑鼠位置對應的交叉點名稱，棋盤外回傳 null
  function pointAt(canvas, event) {
    const rect = canvas.getBoundingClientRect();
    const px = (event.clientX - rect.left) * (canvas.width / rect.width);
    const py = (event.clientY - rect.top) * (canvas.height / rect.height);
    const x = Math.round((px - PAD) / CELL);
    const y = SIZE - 1 - Math.round((py - PAD) / CELL);
    return x >= 0 && x < SIZE && y >= 0 && y < SIZE ? nameOf(x, y) : null;
  }

  function canPlay(frame, name) {
    const [x, y] = parse(name);
    return frame.board[y * SIZE + x] === "." && !(frame.forbidden || []).includes(name);
  }

  // 開局（還沒建立存檔時用來畫空棋盤）：黑棋先下
  const emptyFrame = () => ({ board: ".".repeat(SIZE * SIZE), last: null, to_move: 1 });

  return {
    draw, pointAt, canPlay, emptyFrame,
    actionText: (action) => (action === "resign" ? "認輸" : action),
    extraActions: [{ action: "resign", label: "認輸", confirm: "確定要認輸嗎？這盤會算對方贏。" }],
  };
})();
