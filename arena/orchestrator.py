"""AI 助理：使用者在網頁上的每個請求都交給 Agent 處理（使用者決定，2026-10-28，為了證明 Agentic 系統可行）。

Agent 透過工具完成請求，工具就是 operations 裡原本的操作。程式守住底線：
- 每種請求只提供用得到的工具，清單以外的呼叫一律退回；
- 按鈕帶來的參數（棋局、座位、玩家的那一步…）是鎖定的，Agent 用不同的值呼叫就退回、不執行；
- 完成與否由程式檢查（done）；模型出錯、次數用完或沒完成時，由原本的程式補完還沒做的部分（fallback），
  畫面上提示使用者，同時記成 ModelRun（kind 為 req_<請求>），用來量 Agent 處理請求的成功率與秒數。
Agent 只看得到工具回傳的摘要，摘要只含玩家本來就看得到的資訊（撲克的底牌、洗牌種子都不會交給它）。
請求本身不成立（例如不合法的一步）時，操作丟出的 ValueError 直接傳回 views，照原本的方式回覆錯誤。
"""
import json
import logging
import time

from . import agent, games, narrator, operations, realtime
from .models import ModelRun

log = logging.getLogger(__name__)

REQUEST_STEPS = 4  # 每個請求最多呼叫模型幾次
SYSTEM_PROMPT = """你是益智遊戲平台的 AI 助理。使用者在網頁上的每個操作都交給你處理。
請用提供的工具完成使用者的請求：工具參數要照請求裡的值填，只做請求要求的事。
需要的工具都呼叫完、請求完成後，直接回覆「完成」，不要再呼叫工具。"""
# 畫面上的提示（寫給玩家看，不用 Agent、Ollama 等字眼）
NOTICES = {"error": "AI 助理目前連不上 AI 伺服器，這次已改用一般方式完成。",
           "fallback": "AI 助理這次沒有完成，已改用一般方式完成。"}


def _tool(name, description, **params):
    """工具定義；params 是 {參數: (JSON 型別, 說明)}，全部必填。"""
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": {k: {"type": t, "description": d} for k, (t, d) in params.items()},
                       "required": list(params)}}}


def _same(got, want):
    """Agent 填的參數是否就是請求的值（大小寫、空白、12 與 12.0 不計較）。"""
    if want in (None, ""):
        return got in (None, "")
    if isinstance(want, int):
        try:
            return float(got) == want
        except (TypeError, ValueError):
            return False
    return str(got).strip().lower() == str(want).strip().lower()


def _chat(messages, tools, model=None):
    config = narrator.model_config(model)
    body = {"model": config["name"], "stream": False, "think": config["think"],
            "tools": tools, "messages": messages, "options": {"temperature": 0.1, "num_predict": 300}}
    return narrator.chat(body)["message"]


class Request:
    """一種請求。ctx 是這次請求的資料（module、game、params…），工具執行的結果也存在裡面。"""
    kind = ""            # ModelRun 記成 req_<kind>
    game_scoped = True   # 對局的請求：只有 module.agentic_requests 的遊戲才交給 Agent；頁面不分遊戲，一律交給 Agent
    auto_finish = True   # 完成條件一達成就結束，不必再問模型一次
    review = False       # 復盤的請求：AI 助理也用最聰明的模型（narrator.review_model，2026-11-16；本機 AI 模式除外），其他用預設模型
    tools = []

    def task(self, ctx):
        """告訴 Agent 使用者做了什麼。"""
        raise NotImplementedError

    def locked(self, ctx):
        """{工具: {參數: 請求的值}}；Agent 必須照填。"""
        return {}

    def call(self, ctx, name, args):
        """執行工具（參數已檢查），回傳給 Agent 的摘要。"""
        raise NotImplementedError

    def done(self, ctx):
        raise NotImplementedError

    def fallback(self, ctx):
        """原本的做法：補完 Agent 還沒做的部分（已經做過的不重做）。"""
        raise NotImplementedError

    def respond(self, ctx):
        raise NotImplementedError

    def execute(self, ctx, name, args, run):
        if name not in {t["function"]["name"] for t in self.tools}:
            run["rejected"] += 1
            return f"這個請求不能使用 {name}，沒有執行。"
        for key, want in self.locked(ctx).get(name, {}).items():
            if not _same(args.get(key), want):
                run["rejected"] += 1
                return f"{key} 必須是 {want}（使用者的請求），這次沒有執行。"
        return self.call(ctx, name, args)


class OneStep(Request):
    """只要呼叫一個工具就完成的請求（載入頁面資料、結束對局、復盤…）。"""

    def __init__(self, kind, tool, task, op, params=None, game_scoped=True, summary=None, review=False):
        self.kind, self.task_text, self.op, self.game_scoped, self.review = kind, task, op, game_scoped, review
        self.params = params or {}  # {參數: (JSON 型別, 說明, ctx["params"] 的 key)}
        self.summary = summary or (lambda data: "完成。")
        self.tools = [_tool(tool, task, **{k: (t, d) for k, (t, d, _) in self.params.items()})]

    def task(self, ctx):
        return self.task_text.format(**ctx["params"])

    def locked(self, ctx):
        return {self.tools[0]["function"]["name"]: {k: ctx["params"][src] for k, (_, _, src) in self.params.items()}}

    def call(self, ctx, name, args):
        ctx["data"] = self.op(ctx)
        return self.summary(ctx["data"])

    def done(self, ctx):
        return "data" in ctx

    def fallback(self, ctx):
        if not self.done(ctx):
            ctx["data"] = self.op(ctx)

    def respond(self, ctx):
        return ctx["data"]


GAME_ID = ("integer", "棋局編號", "game_id")
GAME_KEY = ("string", "遊戲代號", "game")
PLAYER = ("string", "房間裡的使用者名稱", "player")


class NewGame(Request):
    """「新對局」：存下新對局，再讓 AI 的座位行動到輪到玩家（例如撲克或玩家執白）。"""
    kind = "new_game"
    tools = [_tool("start_game", "建立新對局並存檔", game=GAME_KEY[:2], seat=("integer", "玩家的座位"),
                   mode=("string", "對手：ai（和 AI 對戰）或 pvp（真人對戰）")),
             _tool("run_ai_turns", "讓 AI 的座位行動，直到輪到玩家或對局結束", game_id=GAME_ID[:2])]

    def task(self, ctx):
        p = ctx["params"]
        return (f"使用者在{ctx['module'].name}（遊戲代號 {p['game']}）按了「新對局」，選擇座位 {p['seat']}，"
                f"對手是 {p['mode']}。請建立對局，再讓 AI 行動到輪到玩家。")

    def locked(self, ctx):
        p = ctx["params"]
        locked = {"start_game": {"game": p["game"], "seat": p["seat"], "mode": p["mode"]}}
        if "game" in ctx:  # 還沒建立時由 call 回覆「還沒建立對局」
            locked["run_ai_turns"] = {"game_id": ctx["game"].id}
        return locked

    def call(self, ctx, name, args):
        if name == "start_game":
            if "game" in ctx:
                return f"第 {ctx['game'].id} 盤已經建立，不重複建立。"
            self._start(ctx)
            return f"已建立第 {ctx['game'].id} 盤。"
        if "game" not in ctx:
            return "還沒建立對局，沒有執行。"
        self._ai(ctx)
        return _turn_summary(ctx)

    def _start(self, ctx):
        p = ctx["params"]
        ctx["game"], ctx["frame"] = operations.start_game(ctx["module"], p["seat"], p["settings"], ctx["user"],
                                                          p["mode"], locked=ctx.get("locked", False))

    def _ai(self, ctx):
        p = ctx["params"]
        ctx["ai_moves"] = operations.run_ai_turns(ctx["module"], ctx["game"], p["model"], p["steps"], p["seat"])

    def done(self, ctx):
        return "ai_moves" in ctx

    def fallback(self, ctx):
        if "game" not in ctx:
            self._start(ctx)
        if "ai_moves" not in ctx:
            self._ai(ctx)

    def respond(self, ctx):
        data = {"game": ctx["game"].summary(), "my_seat": ctx["params"]["seat"], "frame": ctx["frame"],
                "ai_moves": ctx["ai_moves"]}
        if ctx["game"].room_password:  # 僅建立房間的房主收到，不放進工具參數或摘要
            data["room_password"] = ctx["game"].room_password
        return data


def _turn_summary(ctx):
    """給 Agent 的 AI 行動摘要：只說幾步、接下來輪到誰，不含任何底牌或思路。"""
    game = ctx["game"]
    end = "對局已結束" if game.finished else "還在等對手加入" if game.waiting else "輪到玩家"
    return f"AI 行動了 {len(ctx['ai_moves'])} 步，{end}。"


class Move(Request):
    """玩家下了一步：存下這一步，再讓 AI 的座位行動到又輪到玩家。"""
    kind = "move"
    tools = [_tool("play_human_move", "驗證並存下玩家的這一步", game_id=GAME_ID[:2], action=("string", "玩家的行動")),
             _tool("run_ai_turns", "讓 AI 的座位行動，直到輪到玩家或對局結束", game_id=GAME_ID[:2])]

    def task(self, ctx):
        p = ctx["params"]
        return (f"使用者在{ctx['module'].name}第 {p['game_id']} 盤下了「{p['action']}」。"
                "請存下這一步，再讓 AI 行動到又輪到玩家。")

    def locked(self, ctx):
        p = ctx["params"]
        return {"play_human_move": {"game_id": p["game_id"], "action": p["action"]},
                "run_ai_turns": {"game_id": p["game_id"]}}

    def call(self, ctx, name, args):
        if name == "play_human_move":
            if "frame" in ctx:
                return "這一步已經存下，不重複存。"
            self._move(ctx)
            return f"已存下第 {len(ctx['game'].actions)} {ctx['module'].step_word}。"
        if "frame" not in ctx:
            return "要先存下玩家的這一步，沒有執行。"
        self._ai(ctx)
        return _turn_summary(ctx)

    def _move(self, ctx):
        ctx["frame"] = operations.play_human_move(ctx["module"], ctx["game"], ctx["params"]["action"], ctx["seat"], ctx["user"])

    def _ai(self, ctx):
        p = ctx["params"]
        ctx["ai_moves"] = operations.run_ai_turns(ctx["module"], ctx["game"], p["model"], p["steps"], ctx["seat"])

    def done(self, ctx):
        return "ai_moves" in ctx

    def fallback(self, ctx):
        if "frame" not in ctx:
            self._move(ctx)
        if "ai_moves" not in ctx:
            self._ai(ctx)

    def respond(self, ctx):
        game = ctx["game"]
        return {"action": ctx["params"]["action"], "frame": ctx["frame"], "ai_moves": ctx["ai_moves"],
                "winner": game.winner, "draw": game.draw,
                "next_round": operations.retry_deadlock(game.next_round_id)() if game.finished else None}  # 真人對戰打完回到房間


MAX_ACTION_QUERIES = 3  # 一次提問最多查幾步的 explain_action


class Ask(Request):
    """復盤提問：由 Agent 決定要查哪些局面與哪幾步（以前用正規表示式猜），查到的事實再交給語言模型回答。
    2026-11-19 情境測試：問「我哪一步最差」時，Agent 一次呼叫 explain_action 把每一步都查一遍（14 到 35 次），
    事實多到 30–90 則、等 40–240 秒，還讓研究用伺服器的模型出錯一次。所以改成：整盤的失誤用 list_problems 一次查到
    （和復盤的問題檢查同一份、依嚴重程度排序），explain_action 一次提問最多查 MAX_ACTION_QUERIES 步，超過的不執行。"""
    kind = "ask"
    auto_finish = False  # 要查多少由 Agent 決定
    review = True
    tools = [_tool("explain_position", "查詢使用者正在看的局面；focus 是問題提到的位置或行動（例如座標），沒有就填空字串",
                   focus=("string", "問題提到的位置或行動")),
             _tool("explain_action", f"查詢這盤棋第 n 步（從 1 起算）的分析；一次提問最多查 {MAX_ACTION_QUERIES} 步",
                   n=("integer", "第幾步")),
             _tool("list_problems", "列出問題檢查找到的使用者失誤，依嚴重程度排序（整盤一次查完）；"
                                    "問「哪一步最差」「輸在哪裡」這類整盤的問題時用，不要逐步查"),
             _tool("game_overview", "整盤的總結：結果、問題檢查的統計、最常出現的問題，以及使用者整盤下法的統計"
                                    "（例如進攻和防守各幾手）；問策略、風格、整體表現、習慣這類關於整盤的問題時用")]

    def task(self, ctx):
        p = ctx["params"]
        side = ctx["module"].seat_names.get(ctx["seat"])  # 「我這一步」指的是使用者自己那一方的步（2026-11-16 情境測試）
        return (f"使用者在{ctx['module'].name}第 {p['game_id']} 盤（共 {len(ctx['game'].actions)} 步）復盤，"
                + (f"使用者是{side}，" if side else "")
                + f"正在看第 {p['at']} 步之後的局面，問：「{p['question']}」。"
                "請用工具查出回答這個問題需要的分析（可以查不只一項），查完回覆「完成」。"
                f"整盤的問題（例如哪一步最差）先用 list_problems；問策略、風格、整體表現時用 game_overview；"
                f"explain_action 最多查 {MAX_ACTION_QUERIES} 步。")

    def call(self, ctx, name, args):
        module, game, at, seat = ctx["module"], ctx["game"], ctx["params"]["at"], ctx["seat"]
        try:
            if name == "explain_position":
                points = operations.position_points(module, game, at, module.question_focus(str(args.get("focus", ""))),
                                                    seat)
            elif name == "list_problems":
                points = operations.problem_points(module, game, seat)
            elif name == "game_overview":
                points = operations.overview_points(module, game, seat)
            else:
                if ctx.get("action_queries", 0) >= MAX_ACTION_QUERIES:
                    return (f"這次提問已經查了 {MAX_ACTION_QUERIES} 步，不再查更多，沒有執行。"
                            "要找整盤最嚴重的失誤請用 list_problems，否則請用已經查到的分析。")
                points = operations.action_points(module, game, int(args.get("n")), seat)
                ctx["action_queries"] = ctx.get("action_queries", 0) + 1  # 查不到的（例如超出步數）不算
        except (TypeError, ValueError) as exc:
            return f"查不到：{exc}"
        found = ctx.setdefault("points", [])
        for p in points:
            if p not in found:
                found.append(p)
        return "\n".join(f"[{p['evidence']}] {p['text']}" for p in points) or "沒有找到相關的分析。"

    def done(self, ctx):
        return bool(ctx.get("points"))

    def fallback(self, ctx):
        if not self.done(ctx):
            p = ctx["params"]
            ctx["points"] = operations.ask_points_by_rules(ctx["module"], ctx["game"], p["question"], p["at"],
                                                           ctx["seat"])

    def respond(self, ctx):
        p = ctx["params"]
        return operations.answer(ctx["module"], ctx["game"], p["question"], p["at"], ctx["points"], p["model"],
                                 ctx["seat"])


def _game(ctx):
    return ctx["game"]


def _detail(ctx):
    game = _game(ctx)
    return {**operations.game_detail(ctx["module"], game, ctx["seat"], ctx["user"], live=ctx.get("live", False)),
            "chat": operations.chat_messages(game, ctx["seat"], ctx["user"])}


def _resume_ai(ctx):
    game, module, p = _game(ctx), ctx["module"], ctx["params"]
    game.refresh_from_db()
    if game.game_type != module.key:
        raise ValueError("房間已換遊戲")
    if game.pvp and (not game.in_room(ctx["user"]) or
                     (game.owner_id != ctx["user"].id and game.seat_of(ctx["user"]) is None)):
        raise ValueError("座位已變更")
    if len(game.actions) == p["count"] and not game.finished and game.started and not game.waiting:
        if operations.open_table(game):
            operations.table_advance(module, game, 0, p["model"], p["steps"], ctx["seat"])
        operations.run_ai_turns(module, game, p["model"], p["steps"], ctx["seat"], expected=p["count"])
    return {"resumed": len(game.actions) != p["count"]}


def _join(ctx):
    """用房間密碼加入真人對戰；座位坐滿時改成觀戰（seat 是 None）。
    坐滿了也不會自動開始：由房主按「開始」（_start_room，2026-11-13）。"""
    # 房間鎖的密碼放在 ctx["room_password"]，不放在 params：params 會寫進給模型的任務說明（2026-11-18）
    game, seat = operations.join_game(ctx["params"]["code"], ctx["user"], ctx.get("room_password", ""))
    return {"game": game, "module": games.get(game.game_type), "seat": seat}


def _room_lock(ctx):
    """房主上鎖或解鎖（2026-11-18）。密碼在 ctx["room_password"]（不給模型看）；回傳的密碼只給房主。"""
    game = operations.set_room_lock(_game(ctx), ctx["user"], ctx["params"]["lock"] == "lock", ctx.get("room_password", ""))
    return {"game": game.summary(), "room_password": game.room_password}


def _start_room(ctx):
    """房主按「開始」：記下開始時間，先通知房間裡每個人（含觀戰）顯示倒數，
    倒數結束後再讓 AI 的座位行動到輪到真人（撲克可能是 AI 先說話）。"""
    p = ctx["params"]
    game = operations.start_room(_game(ctx), ctx["user"])
    with operations.ai_in_flight(game.pk):
        realtime.notify(game)
        operations.wait_for_start(game)
        if operations.open_table(game):  # 撲克開放牌桌：倒數完發第一手
            operations.table_advance(ctx["module"], game, 0, p["model"], p["steps"], ctx["seat"])
        else:
            operations.run_ai_turns(ctx["module"], game, p["model"], p["steps"], ctx["seat"])
    return {"game": game.summary()}


def _close_room(ctx):
    game = operations.close_room(_game(ctx), ctx["user"])
    return {"game": game.summary()}


def _send_chat(ctx):
    return operations.send_chat(_game(ctx), ctx["user"], ctx["seat"], ctx["params"]["text"])


def _watch(ctx):
    game, seat = operations.watch_game(ctx["params"]["code"], ctx["user"], ctx.get("room_password", ""))
    return {"game": game, "module": games.get(game.game_type), "seat": seat}


def _change_room(ctx):
    p = ctx["params"]
    module = games.get(p["game_type"])  # 房主可以換別的遊戲（2026-11-15）
    game, frame = operations.change_room(module, _game(ctx), ctx["user"], p["seat"], p["settings"])
    seat = operations.retry_deadlock(game.seat_of)(ctx["user"])  # 房主可能在觀戰
    return {"game": game.summary(), "my_seat": seat, "frame": frame}


# 房間大廳（2026-11-15）：換座位、請人離開、轉讓房主、離開房間
def _move_player(ctx):
    p = ctx["params"]
    game = operations.move_player(ctx["module"], _game(ctx), ctx["user"], p["player"], p["seat"] or None)
    return {"game": game.summary()}


def _room_ai(ctx):
    p = ctx["params"]
    game = operations.set_ai_seat(ctx["module"], _game(ctx), ctx["user"], p["seat"], p["ai"] == "add")
    return {"game": game.summary()}


def _kick(ctx):
    return {"game": operations.kick_player(_game(ctx), ctx["user"], ctx["params"]["player"]).summary()}


def _transfer_host(ctx):
    return {"game": operations.transfer_host(ctx["module"], _game(ctx), ctx["user"], ctx["params"]["player"]).summary()}


# 撲克開放牌桌（2026-11-16）：上桌／排隊、下桌／觀眾、補 AI、一手結束後補人發牌、房主結束牌局
def _table(ctx):
    p = ctx["params"]
    game, advance = operations.table_action(ctx["module"], _game(ctx), ctx["user"], p["op"], p["kind"], p["seat"])
    if advance:  # 牌桌在等人時排進來的人馬上補進去、發牌
        operations.table_advance(ctx["module"], game, None, p["model"], p["steps"], ctx["seat"])
    return {"game": game.summary()}


def _table_deal(ctx):
    p = ctx["params"]
    operations.table_advance(ctx["module"], _game(ctx), p["hand"], p["model"], p["steps"], ctx["seat"])
    return {"game": _game(ctx).summary()}


def _table_end(ctx):
    return {"game": operations.table_end(_game(ctx), ctx["user"]).summary()}


def _leave_room(ctx):
    return {"game": operations.leave_room(ctx["module"], _game(ctx), ctx["user"]).summary()}


REQUESTS = {r.kind: r for r in [
    OneStep("resume_ai", "resume_ai", "請接續第 {game_id} 盤第 {count} 步後尚未完成的 AI 回合。",
            _resume_ai, params={"game_id": GAME_ID, "count": ("integer", "目前步數", "count")}),
    OneStep("home", "load_home", "使用者打開了首頁，請載入首頁的資料（未完成的對局、最近對局、戰績）。",
            lambda ctx: operations.home_context(ctx["user"]), game_scoped=False),
    OneStep("history", "load_history", "使用者打開了對局紀錄，篩選條件：遊戲「{game}」、結果「{result}」、房間（某一盤的編號，0 是不篩選）{room}、第 {page} 頁。請載入這一頁。",
            lambda ctx: operations.history_context(ctx["user"], ctx["params"]["game"], ctx["params"]["result"],
                                                   ctx["params"]["page"], ctx["params"]["room"]),
            game_scoped=False,
            params={"game": ("string", "遊戲代號，沒有篩選就填空字串", "game"),
                    "result": ("string", "結果，沒有篩選就填空字串", "result"),
                    "room": ("integer", "房間裡某一盤的編號，沒有篩選就填 0", "room"),
                    "page": ("integer", "第幾頁", "page")}),
    OneStep("guide", "load_guide", "使用者打開了「怎麼玩」頁面，請載入各遊戲的規則。",
            lambda ctx: operations.guide_context(), game_scoped=False),
    OneStep("play_page", "open_game_page", "使用者打開了遊戲「{game}」的對局頁，請載入這個遊戲的頁面設定。",
            lambda ctx: operations.play_context(ctx["module"]), game_scoped=False, params={"game": GAME_KEY}),
    OneStep("end_form", "end_game", "使用者在對局清單上按了第 {game_id} 盤的「結束（不計勝負）」，請結束這盤。",
            lambda ctx: operations.end_game(_game(ctx)) or {}, game_scoped=False, params={"game_id": GAME_ID}),
    OneStep("models", "load_models", "使用者打開了遊戲「{game}」的設定，請載入可以選的 AI 模型與狀態。",
            lambda ctx: narrator.models_status(ctx["module"].key), params={"game": GAME_KEY}),
    OneStep("list_games", "list_games", "使用者要看遊戲「{game}」的對局清單，請載入。",
            lambda ctx: operations.list_games(ctx["module"], ctx["user"]), params={"game": GAME_KEY}),
    OneStep("detail", "load_game", "使用者要打開第 {game_id} 盤（復盤或接著下），請載入這盤棋。",
            _detail, params={"game_id": GAME_ID}),
    OneStep("end", "end_game", "使用者在對局頁按了第 {game_id} 盤的「結束（不計勝負）」，請結束這盤。",
            lambda ctx: operations.end_game(_game(ctx)) or {"game": _game(ctx).summary()}, params={"game_id": GAME_ID}),
    OneStep("review", "review_game", "使用者按了第 {game_id} 盤的「復盤」，請檢查這盤棋的問題。",
            lambda ctx: operations.review(ctx["module"], _game(ctx), ctx["seat"]), params={"game_id": GAME_ID},
            summary=lambda data: f"找到 {len(data['moments'])} 個問題。", review=True),
    OneStep("note", "explain_note", "使用者要看第 {game_id} 盤第 {index} 步 AI 的思路說明，請產生說明。",
            lambda ctx: operations.narrate_note(ctx["module"], ctx["note"], ctx["params"]["model"]),
            params={"game_id": GAME_ID, "index": ("integer", "第幾步（從 0 起算）", "index")}),
    OneStep("narrate", "explain_facts", "使用者要看一段分析的白話說明，請產生說明。",
            lambda ctx: operations.narrate(ctx["module"], ctx["params"]["facts"], ctx["params"]["model"]), review=True),
    # 真人對戰（2026-11-05）：輸入房間密碼的頁面，與按下「加入」
    OneStep("join_page", "open_join_page", "使用者打開了「房間列表」頁面（加入或觀戰真人對戰），請載入頁面。",
            lambda ctx: operations.join_context(ctx["user"]), game_scoped=False),
    OneStep("join", "join_game", "使用者輸入房間編號「{code}」要加入真人對戰，請讓他加入。", _join, game_scoped=False,
            params={"code": ("string", "房間編號", "code")}, summary=lambda data: f"已加入第 {data['game'].id} 盤。"),
    # 觀戰與房主改房間設定（2026-11-08）
    OneStep("watch", "watch_game", "使用者輸入房間編號「{code}」要觀戰，請讓他進去看。", _watch, game_scoped=False,
            params={"code": ("string", "房間編號", "code")}, summary=lambda data: f"可以觀戰第 {data['game'].id} 盤。"),
    OneStep("room_settings", "change_room",
            "房主在開始前改了第 {game_id} 盤的房間設定（遊戲 {game_type}，座位 {seat}），請套用到這個房間。",
            _change_room, params={"game_id": GAME_ID, "seat": ("integer", "房主的座位", "seat"),
                                  "game_type": ("string", "遊戲代號", "game_type")},
            summary=lambda data: f"第 {data['game']['id']} 盤的設定已更新。"),
    # 房間大廳（2026-11-15）
    OneStep("room_seat", "move_player", "第 {game_id} 盤的房間裡，要把 {player} 換到座位 {seat}（0 是改成觀戰），請照做。",
            _move_player, params={"game_id": GAME_ID, "player": PLAYER, "seat": ("integer", "座位，0 是改成觀戰", "seat")},
            summary=lambda data: "座位已更新。"),
    OneStep("kick", "kick_player", "房主要請 {player} 離開第 {game_id} 盤的房間，請照做。", _kick,
            params={"game_id": GAME_ID, "player": PLAYER}, summary=lambda data: "已經請他離開房間。"),
    OneStep("transfer_host", "transfer_host", "房主要把第 {game_id} 盤房間的房主交給 {player}，請照做。", _transfer_host,
            params={"game_id": GAME_ID, "player": PLAYER}, summary=lambda data: "房主已經轉讓。"),
    OneStep("leave_room", "leave_room", "使用者要離開第 {game_id} 盤的房間，請照做。", _leave_room,
            params={"game_id": GAME_ID}, summary=lambda data: "已經離開房間。"),
    OneStep("table", "table_action",
            "第 {game_id} 盤的德州撲克牌桌，使用者要做牌桌操作「{op}」（AI 種類「{kind}」、座位或隊列第幾個 {seat}），請照做。",
            _table, params={"game_id": GAME_ID, "op": ("string", "牌桌操作：sit、unqueue、stand、add_ai、remove_ai", "op"),
                            "kind": ("string", "補哪種 AI：agent 或 bot，沒有就填空字串", "kind"),
                            "seat": ("integer", "座位或隊列第幾個，沒有就填 0", "seat")},
            summary=lambda data: "牌桌已更新。"),
    OneStep("table_deal", "deal_next_hand", "第 {game_id} 盤的德州撲克第 {hand} 手牌結束了，請補人並發下一手。",
            _table_deal, params={"game_id": GAME_ID, "hand": ("integer", "剛結束的是第幾手", "hand")},
            summary=lambda data: "已經補人、發牌。"),
    OneStep("table_end", "end_table", "房主要結束第 {game_id} 盤的德州撲克牌局（不計勝負），請照做。", _table_end,
            params={"game_id": GAME_ID}, summary=lambda data: "牌局已結束。"),
    # 房主按開始、房間聊天室（2026-11-13）
    OneStep("start", "start_room", "房主按了第 {game_id} 盤的「開始」，請開始這盤真人對戰（倒數後開始，AI 的座位倒數完再行動）。",
            _start_room, params={"game_id": GAME_ID}, summary=lambda data: f"第 {data['game']['id']} 盤已開始。"),
    OneStep("close_room", "close_room", "房主要關閉第 {game_id} 盤還沒開始的房間，請關閉。", _close_room,
            params={"game_id": GAME_ID}, summary=lambda data: f"第 {data['game']['id']} 盤的房間已關閉。"),
    # 房主請 AI 入座或離座（2026-11-18，撲克開放牌桌以外的真人對戰）
    OneStep("room_ai", "set_ai_seat", "房主要在第 {game_id} 盤的房間 {ai} 座位 {seat} 的 AI（add 請 AI 坐、remove 請 AI 離座），請照做。",
            _room_ai, params={"game_id": GAME_ID, "seat": ("integer", "座位", "seat"),
                              "ai": ("string", "add 請 AI 坐、remove 請 AI 離座", "ai")},
            summary=lambda data: "座位已更新。"),
    # 房間鎖（2026-11-18）：密碼不在參數裡（不給模型看），lock 是 "lock" 或 "unlock"
    OneStep("room_lock", "set_room_lock", "房主要把第 {game_id} 盤的房間設成 {lock}（lock 上鎖、unlock 解鎖），請照做。",
            _room_lock, params={"game_id": GAME_ID, "lock": ("string", "lock 上鎖、unlock 解鎖", "lock")},
            summary=lambda data: "房間鎖已更新。"),
    OneStep("chat", "send_chat", "使用者在第 {game_id} 盤的房間聊天室送出訊息「{text}」，請照原文送出這則訊息。",
            _send_chat, params={"game_id": GAME_ID, "text": ("string", "訊息原文", "text")},
            summary=lambda data: "訊息已送出。"),
    NewGame(), Move(), Ask(),
]}


def handle(kind, ctx):
    """處理一個請求，回傳 (結果, handled)。ctx["user"] 是送出請求的帳號（views 放進去）。handled 是 {"by": "agent"|"fallback"|"direct", "seconds", ...}，
    fallback 時另有給玩家看的 notice。"""
    spec = REQUESTS[kind]
    module = ctx.get("module")
    if spec.game_scoped and not module.agentic_requests:
        log.info("請求 %s（%s）：這個遊戲還沒交給 AI 助理，直接用原本的程式處理", kind, module.key)
        spec.fallback(ctx)
        return spec.respond(ctx), {"by": "direct"}
    start = time.perf_counter()
    run = {"model": narrator.review_model() if spec.review else narrator.model_config()["name"],
           "steps": REQUEST_STEPS, "calls": 0, "model_seconds": 0.0, "rejected": 0, "outcome": "ok", "problem": ""}
    try:
        outcome, problem = _run_agent(spec, ctx, run)
    except ValueError as exc:
        # 請求本身不成立（例如不合法的一步）：Agent 照請求呼叫了工具，是請求的問題，照原本的方式回覆錯誤
        _record(kind, module, ctx, run, start, "ok", f"請求不成立：{exc}")
        raise
    if outcome != "ok":
        log.warning("請求 %s：AI 助理沒有完成（%s），改用原本的程式補完", kind, problem)
        try:
            spec.fallback(ctx)
        except ValueError:
            _record(kind, module, ctx, run, start, outcome, problem)
            raise
    _record(kind, module, ctx, run, start, outcome, problem)
    handled = {"by": "agent" if outcome == "ok" else "fallback", "seconds": run["seconds"]}
    if outcome != "ok":
        handled.update(notice=NOTICES[outcome], problem=problem)
    return spec.respond(ctx), handled


def _record(kind, module, ctx, run, start, outcome, problem):
    run.update(outcome=outcome, problem=problem, seconds=round(time.perf_counter() - start, 2),
               model_seconds=round(run["model_seconds"], 2))
    game = ctx.get("game")
    params = ctx["params"]
    ModelRun.record(f"req_{kind}", module.key if module else "platform", run, game if game and game.pk else None,
                    params.get("at", params.get("index")))


def _run_agent(spec, ctx, run):
    """Agent 迴圈，回傳 (outcome, problem)：ok／error（呼叫不到模型）／fallback（沒完成）。"""
    messages = [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": spec.task(ctx)}]
    for _ in range(REQUEST_STEPS):
        started = time.perf_counter()
        run["calls"] += 1
        try:
            message = _chat(messages, spec.tools, run["model"])
        except (OSError, ValueError, KeyError) as exc:
            return "error", f"{agent.UNREACHABLE}：{exc}"
        finally:
            run["model_seconds"] += time.perf_counter() - started
        calls = message.get("tool_calls") or []
        messages.append({"role": "assistant", "content": message.get("content", ""), "tool_calls": calls})
        if not calls:
            log.info("AI 助理（%s）說完成了：%s", spec.kind, (message.get("content") or "")[:200])
            break  # Agent 認為完成了
        for call in calls:
            name = call.get("function", {}).get("name", "")
            args = call.get("function", {}).get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    args = {}
            if not isinstance(args, dict):
                args = {}
            rejected = run["rejected"]
            result = spec.execute(ctx, name, args, run)
            # 工具摘要只有玩家看得到的內容（撲克沒有底牌），可以照寫
            log.log(logging.WARNING if run["rejected"] > rejected else logging.INFO, "AI 助理（%s）呼叫 %s %s → %s",
                    spec.kind, name, json.dumps(args, ensure_ascii=False), result)
            messages.append({"role": "tool", "tool_name": name, "content": result})
        if spec.auto_finish and spec.done(ctx):
            break
    if spec.done(ctx):
        return "ok", ""
    return "fallback", f"{REQUEST_STEPS} 次內沒有完成" if run["calls"] >= REQUEST_STEPS else "Agent 說完成了，但請求還沒完成"
