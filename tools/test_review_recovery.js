// Run with node tools/test_review_recovery.js. No browser or network required.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync("arena/static/arena/app.js", "utf8");
const section = (start, end) => {
  const from = source.indexOf(start);
  const to = source.indexOf(end, from);
  assert(from >= 0 && to > from);
  return source.slice(from, to);
};
const plain = vm.runInNewContext(section("const TAKEOVER_RE", "function plainNote") + "\nplainFacts");
for (const title of ["建議：Pikafish 推薦炮八平五", "建議：Pikafish 推薦 炮八平五",
                     "建議：引擎推薦炮八平五", "建議：Stockfish 推薦 炮八平五"]) {
  assert.equal(plain(title), "建議：可以改下 炮八平五");
}
assert.equal(plain("是 Pikafish 比較推薦的走法"), "是比較推薦的走法");
let timers = [], requests = 0, opens = 0;
const context = {
  state: { round: 1, gameId: 7, pvp: false, actions: ["a"] },
  recoverTimer: null, recoverKey: null, recovering: null,
  setTimeout(fn, delay) { const timer = { fn, delay }; timers.push(timer); return timer; },
  clearTimeout(timer) { if (timer) timer.cancelled = true; },
  roomStarted: () => true, agentOptions: () => ({}),
  api: async () => { requests++; return { refresh: true }; },
  openGame: async () => { opens++; }, setStatus: () => {},
};
vm.createContext(context);
vm.runInContext(section("function recoverTurn(data", "let pendingUpdate") + "\nthis.run = recoverTurn;", context);
(async () => {
  const data = { needs_ai: true, ai_active: true, game: { action_count: 1 } };
  context.run(data);
  context.run(data);
  assert.equal(timers.length, 1);
  assert.equal(timers[0].delay, 10000);
  await timers[0].fn();
  assert.equal(requests, 1);
  assert.equal(opens, 1);
  timers = [];
  context.state.pvp = true;
  context.state.owner = true;
  context.state.startsAt = 123;
  context.api = async () => ({ resumed: false, retry_after: 2 });
  context.run({ needs_ai: true, game: { action_count: 1, starts_in: 1 } });
  await timers[0].fn();
  assert.equal(timers[1].delay, 2000);
  timers[1].fn();
  assert.equal(timers[2].delay, 0);
  context.state.startsAt = null;
  await timers[2].fn();
  let reloads = 0;
  const element = { addEventListener() {}, prepend() {}, classList: { add() {} }, hidden: true };
  let handOver = false;
  const ui = {
    state: { pvp: true, over: false, watching: false, actions: [], frames: [], gameId: 7 },
    coachLocked() { return this.state.pvp && !this.state.over; },
    STEP: "手", seatName: String, actionText: String, entry: () => element,
    showResult() {}, factsText: () => "", $: () => element, updateCoachPreview() {}, setUnread() {},
    draw() {}, updateButtons() {}, setStatus() {}, setThinkingStatus() {},
    currentFrame: () => ({ hand: 1, hand_over: handOver }),
    agentOptions: () => ({}), applyAiMoves: async () => {}, statusAfterMove() {},
    flushPendingUpdate: async () => {}, reloadNotes: async () => { reloads++; },
    api: async () => ({ action: "a", frame: {}, ai_moves: [] }),
  };
  vm.createContext(ui);
  vm.runInContext(section("function addNote(note, live)", "function updateCoachPreview") +
    section("async function playAction(action)", "// 「結束（不計勝負）」") +
    "\nthis.note = addNote; this.play = playAction;", ui);
  const note = { index: 0, seat: 1, hidden: true, facts: { points: [] } };
  // coachLocked is a global function in the application.
  ui.coachLocked = () => ui.state.pvp && !ui.state.over;
  ui.note(note, true);
  assert(!ui.state.hiddenNotes);
  ui.state.hiddenNotes = true;
  await ui.play("a");
  assert.equal(reloads, 0);
  ui.state.pvp = false;
  ui.state.hiddenNotes = false;
  ui.note(note, true);
  assert(ui.state.hiddenNotes);
  await ui.play("a");
  assert.equal(reloads, 0);
  handOver = true;
  await ui.play("a");
  assert.equal(reloads, 1);
  console.log("Review title and recovery simulation passed");
})().catch(error => { console.error(error); process.exitCode = 1; });
