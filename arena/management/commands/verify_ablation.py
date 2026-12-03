"""查證的對照實驗（使用者要求，2026-11-27）：同一個模型、同一批局面，比較 Agent 有沒有查證工具時下的棋。

三種條件，系統提示、溫度、查證次數都一樣，只差模型拿得到哪些工具（agent.agent_move 的 tools）：
- full：完整查證（現況）；none：只能呼叫 play_move；candidates：只給 list_candidates 與 play_move。
另外算一條不用模型的下限 random（候選點裡隨機挑一點）。引擎自己的選擇依定義不會被復盤標出問題，不用算。

評分用復盤的同一套標準（五子棋 engine.judge_move，review 也是逐手呼叫它）：關鍵時刻／小失誤／建議／沒問題；
次數用完由引擎代下的手記成 fallback，不拿引擎那一步當模型的答案。
這個標準就是引擎，所以「照抄引擎」一定拿滿分，量的是離平台標準多遠，不是棋力；因此另外讓 full 和 none 整盤對下（--games）。

局面從資料庫的人機對局抽（輪到 AI、需要模型決定的局面，不重複），一半是必須處理戰術的局面，一半是平穩局面（再分開局、中局、終局）。
每一手存成 ModelRun（kind ablation_<條件>），明細與摘要寫到 logs/對照實驗/。跑的時候會佔用 AI 伺服器：只在沒人使用網站時跑，也不要和測試同時跑。
目前只做五子棋（SCORERS）；其他遊戲要先寫它的評分。
"""
import csv
import json
import math
import random
import statistics
from collections import Counter, defaultdict
from datetime import datetime

from django.conf import settings
from django.core.management.base import BaseCommand

from arena import agent, narrator
from arena import games as registry
from arena.models import Game, ModelRun

CONDITIONS = {"full": None, "none": [], "candidates": ["list_candidates"]}
LEVELS = ("key", "minor", "suggest", "ok", "fallback")  # 由重到輕；fallback＝模型沒下成、由引擎代下
PHASES = ((0, "開局"), (10, "中局"), (25, "終局"))  # 盤上的子數從多少起算哪一段
OUT_DIR = settings.LOCAL_DIR / "logs" / "對照實驗"


class Unreachable(Exception):
    """呼叫不到模型：伺服器的問題，不是模型的表現，不能算進結果。"""


def _gomoku_score(module, state, action):
    """五子棋：這一手在復盤標準下的級別與問題類型。"""
    from gomoku import engine
    from gomoku.module import cell
    found = engine.judge_move(state.board, *cell(action), module.to_move(state), state.rules)
    return (found["level"], found["type"]) if found else ("ok", "")


def _gomoku_tactical(module, state):
    """這個局面有沒有必須處理的戰術（能連五、要擋連五、有或要擋連續衝四）：engine.choose_move 的理由。"""
    from gomoku import engine
    reason = engine.choose_move(state.board, module.to_move(state), state.rules)["reason"]
    return reason in ("win", "block_five", "vcf", "defend_vcf", "no_defense")


def _gomoku_random(module, state, rng):
    from gomoku import engine
    return engine.coord(*rng.choice(engine.candidates(state.board, module.to_move(state), state.rules)))


SCORERS = {"gomoku": (_gomoku_score, _gomoku_tactical, _gomoku_random)}


def phase_of(stones):
    return [name for start, name in PHASES if stones >= start][-1]


def candidate_positions(module, game_key):
    """資料庫人機對局裡，輪到 AI、而且需要模型決定的局面（module.forced 為 None），去掉重複。
    回傳 [{"settings", "actions", "game_id"}]，依對局與手數排序。"""
    seen, found = set(), []
    for game in Game.objects.filter(game_type=game_key, mode="ai").order_by("id"):
        game_settings = module.clean_settings(game.settings)
        state, actions = module.new_state(game_settings), []
        for action in game.actions:
            if module.outcome(state) or action == "resign":
                break
            if module.to_move(state) != game.human_seat and module.forced(state) is None:
                key = (json.dumps(game_settings, sort_keys=True), tuple(actions))
                if key not in seen:
                    seen.add(key)
                    found.append({"settings": game_settings, "actions": list(actions), "game_id": game.id})
            state = module.apply(state, action)
            actions.append(action)
    return found


def sample_positions(module, game_key, count, seed):
    """一半戰術局面、一半平穩局面（平穩的再平均分到開局、中局、終局）；不夠時全取，摘要寫出資料庫有幾個。"""
    _, tactical_of, _ = SCORERS[game_key]
    groups = defaultdict(list)
    for p in candidate_positions(module, game_key):
        p["tactical"] = tactical_of(module, module.replay(p["settings"], p["actions"]))
        p["phase"] = phase_of(len(p["actions"]))
        groups["戰術" if p["tactical"] else p["phase"]].append(p)
    quiet = count // 2
    quotas = {"戰術": count - quiet}
    for i, (_, name) in enumerate(PHASES):
        quotas[name] = quiet // len(PHASES) + (1 if i < quiet % len(PHASES) else 0)
    rng = random.Random(seed)
    picked = []
    for name, quota in quotas.items():
        pool = groups.get(name, [])
        picked += rng.sample(pool, min(quota, len(pool)))
    return picked, {name: {"資料庫": len(groups.get(name, [])), "要抽": quota} for name, quota in quotas.items()}


def exact_binomial_p(k, n):
    """雙尾精確二項檢定（p = 0.5）：McNemar 的不一致配對、整盤對下的勝場都用它。"""
    if n == 0:
        return 1.0
    tail = sum(math.comb(n, i) for i in range(min(k, n - k) + 1)) / 2 ** n
    return min(1.0, 2 * tail)


def summarize_positions(rows):
    """各條件的級別比例（全部／戰術／平穩）、代下、被退回與成本，以及 full 對其他條件的 McNemar（有沒有關鍵失誤）。"""
    by = defaultdict(list)
    for r in rows:
        by[r["cond"]].append(r)
    result = {"conditions": {}}
    for cond, items in by.items():
        entry = {}
        for label, subset in (("全部", items), ("戰術局面", [r for r in items if r["tactical"]]),
                              ("平穩局面", [r for r in items if not r["tactical"]])):
            levels = Counter(r["level"] for r in subset)
            entry[label] = {"n": len(subset), **{lv: round(levels[lv] / len(subset), 3) if subset else None
                                                for lv in LEVELS}}
        entry["平均被退回"] = round(statistics.mean(r["rejected"] for r in items), 3)
        entry["平均呼叫次數"] = round(statistics.mean(r["calls"] for r in items), 2)
        entry["每手秒數中位數"] = round(statistics.median(r["seconds"] for r in items), 2)
        result["conditions"][cond] = entry
    level = {(r["pos"], r["round"], r["cond"]): r["level"] for r in rows}
    key = {k: lv == "key" for k, lv in level.items()}
    for other in ("none", "candidates", "random"):
        both = [(p, rd) for p, rd, c in level if c == "full" and (p, rd, other) in level]
        # 任一方是引擎代下的配對不算（2026-12-03 審查修正）：代下的那一步是引擎的，算成「沒有關鍵失誤」
        # 會讓代下多的條件看起來比較少犯錯；排除了幾對另外寫出來
        pairs = [(p, rd) for p, rd in both
                 if "fallback" not in (level[(p, rd, "full")], level[(p, rd, other)])]
        only_full = sum(key[(p, rd, "full")] and not key[(p, rd, other)] for p, rd in pairs)
        only_other = sum(key[(p, rd, other)] and not key[(p, rd, "full")] for p, rd in pairs)
        result[f"McNemar full 對 {other}"] = {
            "配對數": len(pairs), "排除的代下配對": len(both) - len(pairs),
            "只有 full 犯關鍵失誤": only_full, f"只有 {other} 犯關鍵失誤": only_other,
            "雙尾 p": round(exact_binomial_p(only_full, only_full + only_other), 4)}
    return result


class Command(BaseCommand):
    help = "查證的對照實驗：同一批局面比較完整查證、不查證、只看候選三種條件，結果寫到 logs/對照實驗/"

    def add_arguments(self, parser):
        parser.add_argument("--game", default="gomoku", choices=sorted(SCORERS))
        parser.add_argument("--positions", type=int, default=60, help="抽幾個局面（預設 60，一半戰術、一半平穩）")
        parser.add_argument("--rounds", type=int, default=3, help="每個局面、每個條件跑幾次（預設 3，溫度不是 0）")
        parser.add_argument("--games", type=int, default=0, help="完整查證對不查證整盤對下幾盤（先後手輪流；預設 0）")
        parser.add_argument("--model", help="模型（預設 OLLAMA_MODEL）")
        parser.add_argument("--steps", type=int, help="查證次數（預設該遊戲的預設值）")
        parser.add_argument("--seed", type=int, default=2026, help="抽局面、開局與隨機下限的種子")

    def handle(self, *args, game, positions, rounds, games, model, steps, seed, **options):
        module = registry.get(game)
        config = narrator.model_config(model)
        steps = steps or module.default_steps
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        summary = {"game": game, "model": config["name"], "server": narrator.server_label(), "steps": steps,
                   "rounds": rounds, "seed": seed, "started_at": stamp}
        if positions:
            summary["positions"] = self.position_test(module, game, config, positions, rounds, steps, seed, stamp)
        if games and "stopped" not in summary.get("positions", {}):
            summary["games"] = self.game_test(module, game, config, games, steps, seed, stamp)
        path = OUT_DIR / f"{game}-{stamp}-摘要.json"
        path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.stdout.write(f"摘要已寫入 {path}")

    def move(self, module, game, state, actions, config, steps, condition):
        r = agent.agent_move(module, state, actions, config["name"], steps, CONDITIONS[condition])
        if r["run"]:
            ModelRun.record(f"ablation_{condition}", game, r["run"], index=len(actions))
            if r["run"]["outcome"] == "error":
                raise Unreachable(r["run"]["problem"])
        return r

    def position_test(self, module, game, config, count, rounds, steps, seed, stamp):
        score, _, random_move = SCORERS[game]
        picked, pools = sample_positions(module, game, count, seed)
        self.stdout.write(f"抽到 {len(picked)} 個局面：{json.dumps(pools, ensure_ascii=False)}")
        rng, rows = random.Random(seed), []
        result = {"pools": pools}
        path = OUT_DIR / f"{game}-{stamp}-局面.csv"
        with open(path, "w", encoding="utf-8-sig", newline="") as f:  # 含 BOM，Excel 直接開不會亂碼
            out = csv.writer(f)
            out.writerow(["局面", "來源對局", "子數", "階段", "戰術", "條件", "第幾次", "下的", "級別", "問題類型",
                          "結果", "被退回", "呼叫次數", "秒數", "查證過程"])
            try:
                for i, p in enumerate(picked):
                    state = module.replay(p["settings"], p["actions"])
                    base = [i, p["game_id"], len(p["actions"]), p["phase"], int(p["tactical"])]
                    done, lines = [], []  # 一個局面全部條件跑完才算進結果：中途停止時，三組的局面才會一樣
                    for rnd in range(rounds):
                        action = random_move(module, state, rng)
                        level, kind = score(module, state, action)
                        done.append({"pos": i, "cond": "random", "round": rnd, "level": level,
                                     "tactical": p["tactical"], "rejected": 0, "calls": 0, "seconds": 0.0})
                        lines.append(base + ["random", rnd, action, level, kind, "", 0, 0, 0, ""])
                        for condition in CONDITIONS:
                            r = self.move(module, game, state, p["actions"], config, steps, condition)
                            run = r["run"] or {"outcome": "forced", "rejected": 0, "calls": 0, "seconds": 0.0}
                            level, kind = ("fallback", "") if r["fallback"] else score(module, state, r["action"])
                            done.append({"pos": i, "cond": condition, "round": rnd, "level": level,
                                         "tactical": p["tactical"], "rejected": run["rejected"],
                                         "calls": run["calls"], "seconds": run["seconds"]})
                            lines.append(base + [condition, rnd, r["action"], level, kind, run["outcome"],
                                                 run["rejected"], run["calls"], run["seconds"],
                                                 (r["narration"] or {}).get("text", "")])
                    rows += done
                    out.writerows(lines)
                    f.flush()
                    self.stdout.write(f"  局面 {i + 1}/{len(picked)} 完成")
            except Unreachable as exc:
                result["stopped"] = str(exc)
                self.stderr.write(f"停止：呼叫不到模型（{exc}）。已完成的局面照樣寫進摘要。")
        if rows:
            result.update(summarize_positions(rows))
        result["detail_file"] = path.name
        self.stdout.write(json.dumps(result, ensure_ascii=False, indent=2))
        return result

    def game_test(self, module, game, config, count, steps, seed, stamp):
        """full 對 none 整盤對下（自由規則）：開局取資料庫對局的前 4 手，每個開局下兩盤，先後手互換。"""
        rng = random.Random(seed)
        openings = sorted({tuple(p["actions"][:4]) for p in candidate_positions(module, game)
                           if len(p["actions"]) >= 4})
        openings = rng.sample(openings, min(len(openings), (count + 1) // 2))
        defaults = module.clean_settings({})
        tally, played = Counter(), 0
        result = {}
        path = OUT_DIR / f"{game}-{stamp}-對下.csv"
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            out = csv.writer(f)
            out.writerow(["盤", "開局", "黑棋", "白棋", "勝方", "手數", "黑棋代下", "白棋代下", "棋譜"])
            try:
                for opening in openings:
                    for black, white in (("full", "none"), ("none", "full")):
                        if played >= count:
                            break
                        sides = {1: black, 2: white}
                        actions = list(opening)
                        state = module.replay(defaults, actions)
                        takeovers = Counter()
                        while module.outcome(state) is None:
                            seat = module.to_move(state)
                            r = self.move(module, game, state, actions, config, steps, sides[seat])
                            takeovers[seat] += r["fallback"]
                            state = module.apply(state, r["action"])
                            actions.append(r["action"])
                        winner, draw = module.outcome(state)
                        won = "和局" if draw else sides[winner]
                        tally[won] += 1
                        played += 1
                        out.writerow([played, " ".join(opening), black, white, won, len(actions),
                                      takeovers[1], takeovers[2], " ".join(actions)])
                        f.flush()
                        self.stdout.write(f"  對下 {played}/{count}：黑 {black}、白 {white}，{won}")
            except Unreachable as exc:
                result["stopped"] = str(exc)
                self.stderr.write(f"停止：呼叫不到模型（{exc}）。已下完的對局照樣寫進摘要。")
        decided = tally["full"] + tally["none"]
        result.update({"盤數": played, "完整查證勝": tally["full"], "不查證勝": tally["none"], "和局": tally["和局"],
                       "雙尾 p": round(exact_binomial_p(tally["full"], decided), 4), "detail_file": path.name})
        self.stdout.write(json.dumps(result, ensure_ascii=False, indent=2))
        return result
