"""平台的操作：開局、下棋、復盤、提問、各頁面的資料。

這些是 AI 助理（arena/orchestrator.py）的工具，也是它沒完成時的退回做法；views 只負責解析 HTTP 與輸出。
從 views.py 搬過來時行為不變（2026-10-28）；唯一的差別是開局與玩家下棋拆成「存檔」和「AI 行動」兩步，
讓 AI 助理一步一步呼叫，所以會多存一次檔。
"""
import re
import secrets
import time
import threading
from contextlib import contextmanager
from collections import Counter
from datetime import timedelta
from pathlib import Path

from django.contrib.staticfiles import finders
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Max, Q
from django.urls import reverse
from django.utils import timezone

from . import agent, games, narrator, poker_cache
from .base import ESTIMATE, RULE
from .db_retry import is_deadlock, retry_deadlock
from .models import GUEST_MARK, AiNote, ChatMessage, Game, GamePlayer, GameSpectator, ModelRun, Presence, display_name

MOVE_REF_RE = re.compile(r"第\s*(\d{1,3})\s*[手步](?!牌)")  # 撲克的「第 3 手牌」不是第 3 步
WHOLE_GAME_RE = re.compile("策略|風格|習慣|整體|整盤|表現|打法|下法")  # 關於整盤的提問（AI 助理沒查完時的備用查法）


def _lock_current(game):
    game.refresh_from_db(from_queryset=Game.objects.select_for_update())


def settings_of(game, seat=None):
    """交給遊戲模組的設定：存檔的設定加上只在伺服器的 secret（撲克的洗牌種子）。
    seat 是從哪個座位看（viewer）：撲克的提問只用這個座位看得到的牌（真人對戰時不一定是 1 號位）。"""
    settings = {**game.settings, "secret": game.secret}
    if seat is not None:
        settings["viewer"] = seat
    if game.settings.get("table") and game.pk:  # 撲克開放牌桌：畫面上的真人寫使用者名稱（成員代號 → 名稱）
        settings["names"] = {p.seat: display_name(p.user) for p in game.player_rows() if p.user}
    return settings


def replay_game(module, game, actions=None):
    return poker_cache.replay(module, game.pk, settings_of(game), game.actions if actions is None else actions)


def _public(module, state, moves):
    """AI 思路送到網頁前先過濾：撲克這手牌還沒結束時遮住含底牌的思路。"""
    return module.public_notes(state, moves)


def _set_outcome(module, game, state):
    result = module.outcome(state)
    if result:
        game.winner, game.draw = result


def _ai_turns(module, game, state, model, steps, seat):
    """輪到 AI 的座位時一直由 Agent 行動，直到輪到任何一位真人或對局結束。回傳 (局面, AI 行動清單)；
    畫面（frame）是 seat 看到的樣子。"""
    moves = []
    humans = game.human_seats()
    while not module.outcome(state) and module.to_move(state) not in humans:
        actor = module.to_move(state)
        if actor is None:  # 撲克開放牌桌一手結束：等 table_advance 補人、發牌
            break  # 不能叫 seat：seat 是看畫面的真人，畫面要用他的座位（否則撲克會露出 AI 的底牌）
        result = agent.agent_move(module, state, game.actions, model, steps)
        state = module.apply(state, result["action"])
        game.actions.append(result["action"])
        moves.append({"index": len(game.actions) - 1, "seat": actor, "action": result["action"],
                      "facts": result["facts"], "narration": result["narration"], "fallback": result["fallback"],
                      "run": result["run"], "frame": module.frame(state, seat)})
    _set_outcome(module, game, state)
    return state, moves


def _save_and_hide(module, game, state, moves):
    """存檔後回傳可以送到網頁的 AI 行動（思路已過濾）。"""
    game.save(update_fields=["actions", "winner", "draw", "updated_at"])
    for m in moves:
        # 此時已鎖住並驗證原始步序。若舊版留下未對應行動的筆記，使用本次實際落子資料。
        AiNote.objects.update_or_create(game=game, index=m["index"], defaults={
            "seat": m["seat"], "facts": m["facts"], "narration": m["narration"]})
        run = m.pop("run")
        if run:  # 不需要模型的步驟（例如第一手）沒有紀錄
            ModelRun.record("agent", module.key, run, game, m["index"])
    return _public(module, state, moves)


def narrate(module, facts, model, game=None, index=None):
    """請語言模型說明，同時記下這次用模型的秒數與結果（ModelRun）。復盤的說明不管 model 是什麼，一律用最聰明的模型（本機 AI 模式除外）。"""
    if facts["kind"] in narrator.REVIEW_KINDS:
        model = narrator.review_model(model)
    start = time.perf_counter()
    result = narrator.narrate(facts, model, module)
    seconds = round(time.perf_counter() - start, 2)
    if result["source"] == "llm":
        outcome = "ok"
    else:
        outcome = "error" if result["note"].startswith(narrator.UNAVAILABLE) else "fallback"
    ModelRun.record(facts["kind"], module.key, {"model": model, "seconds": seconds, "model_seconds": seconds,
                                                "calls": 1, "outcome": outcome, "problem": result.get("note", "")},
                    game, index)
    return result


def _frames(module, game, seat):
    state = module.new_state(settings_of(game))
    frames = [module.frame(state, seat)]
    for action in game.actions:
        state = module.apply(state, action)
        frames.append(module.frame(state, seat))
    return state, frames


# ---- 頁面 ----

def _asset_version(*paths):
    """靜態檔最後修改時間，加在網址後面（?v=）。改了 JS 或 CSS 之後，瀏覽器一定會拿新版，不會沿用快取的舊檔。"""
    return int(max(Path(finders.find(p)).stat().st_mtime for p in paths))


RESULTS = {"win": "你贏", "loss": "對手贏", "draw": "和局", "ended": "不計勝負", "unfinished": "未完成"}
HOME_RESUME = 3  # 首頁「繼續上次的對局」最多幾盤
HOME_RECENT = 5  # 首頁「最近對局」最多幾盤
HISTORY_PAGE_SIZE = 20


def _site_context(nav):
    """首頁、對局紀錄、怎麼玩共用：上方導覽列目前在哪一頁，以及靜態檔版本號。"""
    icons = [g.icon for g in games.GAMES.values()]
    version = _asset_version("arena/style.css", "arena/prefs.js", "arena/lobby.css", "arena/lobby.js", *icons)
    return {"nav": nav, "games": games.GAMES.values(), "asset_version": version}


def _result(game, user):
    if game.ended:
        return "ended"
    if game.draw:
        return "draw"
    if game.winner:
        return "win" if game.winner == game.seat_of(user) else "loss"
    return "unfinished"


def _played_games(user, **filters):
    """這位使用者看得到、而且玩家至少下過一步的對局，最近下的在前（首頁與對局紀錄都用這個）。

    打開對局頁時如果 AI 先行動（例如撲克），對局一建立就存檔；玩家一步都沒下就離開的不列出，
    否則每打開一次撲克頁就多一盤「未完成」。AI 的每一步都有一筆 AiNote，所以行動數多於 AiNote 數就是玩家下過。
    真人對戰的房間一律列出（2026-11-13）：房間是特地開的或加入的，按「開始」前一步都沒下，
    不列出的話房主或朋友一離開房間頁就回不去了（使用者回報）。房主在開始前關掉的房間不列出（closed_room）。
    """
    qs = Game.visible_to(user).filter(game_type__in=list(games.GAMES), **filters).prefetch_related("players__user")
    ai_counts = dict(AiNote.objects.filter(game__in=qs).values("game").annotate(n=Count("id")).values_list("game", "n"))
    return [g for g in qs if (g.pvp and not closed_room(g)) or (not g.pvp and len(g.actions) > ai_counts.get(g.id, 0))]


def active_rooms(user):
    """這位使用者坐在座位上、還沒結束的真人對戰房間，最近有動靜的在前（2026-11-13 使用者要求：
    「在其他頁面也要確保能夠回去」，每一頁頂端的「回到房間」用這個）。觀戰中的房間不算自己的。"""
    if not user.is_authenticated:
        return []
    mine = Q(players__user=user, players__left=False) | Q(owner=user)  # 撲克開放牌桌的房主可能沒上桌（2026-11-16）
    rooms = (Game.objects.filter(mine, mode="pvp", game_type__in=list(games.GAMES), winner__isnull=True,
                                 draw=False, ended=False).distinct().order_by("-updated_at").prefetch_related("players"))
    return [{"id": g.id, "name": games.get(g.game_type).name, "status": _room_status(g) or "對戰中",
             "url": f"{reverse('arena:play', args=[g.game_type])}?resume={g.id}"} for g in rooms]


def _room_status(game):
    """還沒開始的真人對戰房間在清單上的說明；已經開始或不是房間時是空字串。"""
    if not game.pvp or game.finished or game.started:
        return ""
    if game.waiting:
        return f"等朋友加入（房間編號 {game.room_code}）"
    return "等房主按「開始」" if game.started_at is None else "倒數中"


def _card(game, user):
    """對局清單的一列：遊戲、時間、玩家執哪一方、對手、結果、手數，以及復盤／接著下的連結。"""
    module = games.get(game.game_type)
    result = _result(game, user)
    url = reverse("arena:play", args=[module.key])
    seat = game.seat_of(user)
    opponents = [display_name(p.user) for p in game.players.all() if p.user and p.user_id != user.id] if game.pvp else []
    room = _room_status(game)
    return {"id": game.id, "module": module, "when": game.updated_at, "steps": len(game.actions),
            # 撲克玩家固定 1 號位，寫「執 1 號位」沒有意義
            "seat": module.seat_names.get(seat, "") if len(module.seat_choices) > 1 else "",
            "pvp": game.pvp, "opponents": "、".join(opponents), "room": room,
            "result": result, "result_text": RESULTS[result], "review_url": f"{url}?review={game.id}",
            "resume_url": f"{url}?resume={game.id}" if result == "unfinished" else "",
            "resume_label": "回到房間" if room else "繼續下",
            # 房主可以關閉還沒按開始的房間（2026-11-13）
            "close_url": reverse("arena:close_room", args=[game.id])
            if room and game.owner_id == user.id and game.started_at is None else "",
            # 真人對戰不能單方面「不計勝負」，否則快輸的一方按了就能讓輸棋不算；要結束就認輸
            "end_url": reverse("arena:end_game", args=[game.id]) if result == "unfinished" and not game.pvp else ""}


def home_context(user):
    played = _played_games(user)
    unfinished = [g for g in played if not g.finished]
    return {**_site_context("home"), "rooms": room_list(user),
            "resume": [_card(g, user) for g in unfinished[:HOME_RESUME]],
            "more_unfinished": max(0, len(unfinished) - HOME_RESUME),
            "recent": [_card(g, user) for g in played if g.finished][:HOME_RECENT]}


def _statistics(played, user):
    stats = []
    for module in games.GAMES.values():
        count = Counter(_result(g, user) for g in played if g.game_type == module.key)
        finished = count["win"] + count["loss"] + count["draw"]
        stats.append({"module": module, "win": count["win"], "loss": count["loss"], "draw": count["draw"],
                      "finished": finished, "rate": round(100 * count["win"] / finished) if finished else None})
    return stats


def history_context(user, game_key, result, page, room=0):
    """room：房間裡某一盤的編號（房間頁的「對戰紀錄」，2026-11-16 使用者要求「改成對戰紀錄按鈕，雙方都能復盤」），
    只列出同一個房間打完的每一盤；每一盤照舊用 visible_to，所以雙方各自看得到、復盤自己坐的那一盤，
    沒坐過的人（觀戰、外人）一盤也看不到，也不能用編號探別人的房間。"""
    played = _played_games(user)
    stats = [] if room else _statistics(played, user)
    if game_key:
        played = [g for g in played if g.game_type == game_key]
    anchor = Game.watchable_by(user).filter(pk=room, mode="pvp").exclude(room_code="").first() if room else None
    if room:
        played = [g for g in played if anchor and g.room_code == anchor.room_code and g.finished]
    if result:
        played = [g for g in played if _result(g, user) == result]
    page = Paginator(played, HISTORY_PAGE_SIZE).get_page(page)
    return {**_site_context("history"), "page": page, "cards": [_card(g, user) for g in page],
            "game_key": game_key, "result": result, "results": RESULTS, "room": room,
            "stats": stats, "any_finished": any(s["finished"] for s in stats)}


def guide_context():
    return _site_context("guide")


def join_context(user):
    """房間列表頁（2026-11-18 使用者要求「新增房間列表 房間預設公開」，原本的「加入真人對戰」頁）。"""
    return {**_site_context("join"), "rooms": room_list(user)}


def room_list(user):
    """房間列表：每個房間（房間編號）現在的那一盤，還沒結束、而且房間裡有人在線上（Presence.ONLINE 內有活動）的才列出，
    沒人管的舊房間不會一直留在列表上。上鎖的房間照樣列出、標鎖頭（使用者決定），加入或觀戰時要輸入密碼。
    自己在裡面的房間排前面，其他依最近有動靜的先後。"""
    latest = (Game.objects.filter(mode="pvp").exclude(room_code="").order_by().values("room_code")
              .annotate(last=Max("id")).values("last"))
    rooms = (Game.objects.filter(pk__in=latest, game_type__in=list(games.GAMES), ended=False, winner__isnull=True,
                                 draw=False).select_related("owner").prefetch_related("players", "spectators")
             .order_by("-updated_at"))
    online = set(Presence.objects.filter(last_seen__gte=timezone.now() - Presence.ONLINE, user__isnull=False)
                 .values_list("user_id", flat=True))
    rows = []
    for game in rooms:
        people = {p.user_id for p in game.players.all() if p.user_id and not p.left}
        watching = {s.user_id for s in game.spectators.all()}
        members = people | watching | ({game.owner_id} if game.owner_id else set())
        if not members & online:
            continue
        module = games.get(game.game_type)
        if open_table(game):
            seats = f"牌桌 {len(replay_game(module, game).occupant)}／{game.settings.get('players')} 人"
        else:
            seats = f"座位 {sum(1 for p in game.players.all() if p.user_id or p.ai)}／{len(game.players.all())} 人"
        mine = user.id in members
        rows.append({"code": game.room_code, "module": module, "owner": display_name(game.owner) if game.owner else "",
                     "seats": seats, "watching": len(watching), "locked": bool(game.room_password), "mine": mine,
                     "status": "對戰中" if game.started_at is not None
                     else "等人加入" if game.waiting else "等房主按「開始」",
                     "url": f"{reverse('arena:play', args=[module.key])}?{'resume' if game.seat_of(user) is not None else 'watch'}={game.id}"})
    return sorted(rows, key=lambda r: not r["mine"])


def play_context(module):
    return {"module": module, "local_ai": narrator.local_server(),  # 設定面板說明復盤用哪個模型
            "asset_version": _asset_version("arena/style.css", "arena/play.css", "arena/prefs.js",
                                             "arena/app.js", module.board_script, module.icon),
            "config": {"key": module.key, "name": module.name, "seatNames": module.seat_names,
                       "coordPattern": module.coord_pattern, "defaultSteps": module.default_steps,
                       "minSteps": agent.MIN_STEPS, "maxSteps": agent.MAX_STEPS, "stepWord": module.step_word,
                       "pickHumanSeats": module.pvp_pick_seats,
                       # 房主在房間大廳換遊戲用（2026-11-15）
                       "games": [{"key": m.key, "name": m.name, "pickSeats": m.pvp_pick_seats, "seats": list(m.seat_names)}
                                 for m in games.GAMES.values()]}}


# ---- 對局 ----

def list_games(module, user):
    return {"games": [g.summary() for g in Game.visible_to(user).filter(game_type=module.key)[:30]]}


def start_game(module, seat, settings, user, mode="ai", *, locked=False):
    """建立並存下新對局（開局的人是 user），回傳 (對局, 開局畫面)。AI 先行動的部分由 run_ai_turns 處理。
    真人對戰（mode="pvp"）：其他真人座位先空著，產生房間密碼等對手加入（join_game）。"""
    settings = _table_settings(module, mode, settings)
    game = Game(game_type=module.key, owner=user, human_seat=seat, settings=settings, secret=module.new_secret(),
                mode=mode)
    if mode == "pvp":
        seats = [] if open_table(game) else _pvp_seats(module, seat, settings)
        game.room_code = Game.new_room_code()
        if locked:  # 第一次存檔就上鎖，不能先公開再由瀏覽器送第二個請求。
            game.room_password = _random_room_password()
    state = module.new_state(settings_of(game))
    game.save()
    if open_table(game):  # 牌桌一開始是空的（2026-11-16），開房的人先在觀戰席，自己按「上桌」
        GameSpectator.objects.create(game=game, user=user)
        return game, module.frame(state, None)
    if mode == "pvp":
        _seat_players(game, seats, seat, user)
    return game, module.frame(state, seat)


def _pvp_seats(module, seat, settings):
    seats = module.pvp_seats(settings)
    if seat not in seats or len(seats) < 2:
        raise ValueError("真人對戰至少要有兩個真人座位，而且要包含你的座位")
    return seats


def _seat_players(game, seats, seat, user):
    """真人對戰的座位：開房的人坐 seat，其他真人座位空著等人加入。"""
    GamePlayer.objects.bulk_create([GamePlayer(game=game, seat=s, user=user if s == seat else None,
                                               joined_at=timezone.now() if s == seat else None) for s in seats])


@retry_deadlock
@transaction.atomic
def change_room(module, game, user, seat, settings):
    """房主在房間裡改設定或換遊戲（2026-11-08 先開房、等人時能改；2026-11-15 使用者要求「房主可以自由選擇」：
    朋友坐下後也能改，也能換別的遊戲）。module 是改完的遊戲（換遊戲時和 game.game_type 不同）。
    同一個房間（編號、房間密碼不變），設定、座位、撲克的洗牌種子換成新的，回傳 (對局, 開局畫面)。
    座位照新的設定重排：房主坐 seat，其他已經坐下的人留在原本的座位號碼（2026-11-22），沒有那個座位才依序坐進剩下的真人座位，坐不下的改成觀戰。
    只在按「開始」之前（_lobby）。"""
    _lock_current(game)
    if not game.pvp or game.owner_id != user.id:
        raise ValueError("只有房主能改房間設定")
    settings = _table_settings(module, "pvp", settings)
    table = bool(settings.get("table"))
    seats = [] if table else _pvp_seats(module, seat, settings)
    _lobby(game)
    if table:  # 撲克開放牌桌（2026-11-16）：同樣是撲克時留下還坐得下的人，換成撲克時牌桌是空的
        game = _change_table(module, game, settings)
        seat = game.seat_of(user)  # 房主的成員代號（坐在桌上）或 None（在觀戰席）
        return game, module.frame(replay_game(module, game), seat)
    # 觀戰中的房主（2026-11-18）改完設定照樣觀戰；從撲克開放牌桌換過來時照舊坐 seat（牌桌的房主預設在觀戰席）
    watching = not open_table(game) and game.seat_of(user) is None
    friends = [(p.seat, p.user) for p in game.players.exclude(user=user).filter(user__isnull=False).select_related("user")]
    ai_seats = [p.seat for p in game.players.filter(ai=True)]  # 房主請 AI 坐的座位（2026-11-18）改設定後照樣由 AI 坐
    game.players.all().delete()
    if not watching:
        GameSpectator.objects.filter(game=game, user=user).delete()  # 從撲克的觀戰席換過來的房主
    game.game_type, game.human_seat, game.settings, game.secret = module.key, seat, settings, module.new_secret()
    game.actions, game.table = [], {}  # 撲克牌桌的入座紀錄不帶到別的遊戲
    game.save(update_fields=["game_type", "human_seat", "settings", "secret", "actions", "table", "updated_at"])
    _seat_players(game, seats, None if watching else seat, user)
    game.players.filter(seat__in=ai_seats, user__isnull=True).update(ai=True)
    if not game.players.filter(ai=False).exists():  # 不能全是 AI：留一個座位給真人
        game.players.filter(seat=max(ai_seats)).update(ai=False)
    # 每個人先回到原本的座位號碼（2026-11-22 使用者決定：換遊戲、改設定不對調先後手；四種棋的 1 號位都是先手），
    # 那個座位沒有了或被佔了（例如從撲克牌桌換過來，座位是成員代號）才依序坐進剩下的座位，坐不下的改成觀戰
    free = {p.seat: p for p in game.players.filter(user__isnull=True, ai=False)}
    later = []
    for old_seat, friend in friends:
        place = free.pop(old_seat, None)
        if place is None:
            later.append(friend)
            continue
        place.user, place.joined_at = friend, timezone.now()
        place.save()
    rest = [free[s] for s in sorted(free)]
    for place, friend in zip(rest, later):
        place.user, place.joined_at = friend, timezone.now()
        place.save()
    for friend in later[len(rest):]:
        GameSpectator.objects.get_or_create(game=game, user=friend)
    return game, module.frame(module.new_state(settings_of(game)), None if watching else seat)


def _change_table(module, game, settings):
    """房間換成撲克開放牌桌或改牌桌設定（在 change_room 的鎖裡）：原本就是牌桌時，座位號碼還在新人數內的照樣坐著
    （真人、AI 都是），其他人改成觀戰；從別的遊戲換過來時牌桌是空的，房間裡的人都到觀戰席。"""
    keep = []
    if game.settings.get("table") and game.game_type == module.key:
        old = replay_game(module, game)
        keep = [f"sit {s} {w}" for s, w in sorted(old.occupant.items()) if s <= settings["players"]]
    seated = {int(a.split()[2]) for a in keep if a.split()[2].isdigit()}
    for p in game.players.all():
        if p.user_id and p.seat not in seated:
            GameSpectator.objects.get_or_create(game=game, user_id=p.user_id)
    game.players.exclude(seat__in=seated).delete()
    game.game_type, game.settings, game.secret = module.key, settings, module.new_secret()
    game.actions, game.table = keep, {}
    game.save(update_fields=["game_type", "settings", "secret", "actions", "table", "updated_at"])
    return game


# ---- 房間大廳：打完回到房間、換座位、請人離開、轉讓房主（使用者要求，2026-11-15）----
# 房間＝房間密碼相同的一串對局。每一盤打完（有勝負或和局）就用同一組密碼、同樣的座位與觀戰者開下一盤，
# 還沒按「開始」的那一盤就是房間大廳：可以換座位、改設定、換遊戲、請人離開、轉讓房主、離開房間。
# 每一盤各自是一筆對局，戰績、復盤照舊一盤一盤算；聊天跨盤保留（chat_messages）。

def _latest_round(code):
    """這組房間密碼目前的那一盤（最新開的）。"""
    code = code.strip().upper()
    return Game.objects.filter(mode="pvp", room_code=code).order_by("-id").first() if code else None


def _open_next_round(game):
    """一盤真人對戰打完時開下一盤（回到房間）：同一組密碼、同一位房主、同樣的設定與座位、觀戰的人照樣觀戰，
    撲克換新的洗牌種子。房主在開始前關掉的房間（ended）不開；已經開過就不重開。回傳下一盤或 None。"""
    table = open_table(game) and game.ended and game.started_at is not None
    if not game.pvp or not (game.winner or game.draw or table) or game.next_round_id():
        return None
    module = games.get(game.game_type)
    if table:
        return _next_table(module, game)
    with transaction.atomic():
        nxt = Game.objects.create(game_type=game.game_type, owner=game.owner, human_seat=game.human_seat, mode="pvp",
                                  settings=game.settings, secret=module.new_secret(), room_code=game.room_code,
                                  room_password=game.room_password)
        GamePlayer.objects.bulk_create([GamePlayer(game=nxt, seat=p.seat, user=p.user, joined_at=p.joined_at, ai=p.ai)
                                        for p in GamePlayer.objects.filter(game=game)])
        GameSpectator.objects.bulk_create([GameSpectator(game=nxt, user_id=s.user_id)
                                           for s in GameSpectator.objects.filter(game=game)])
    return nxt


def _next_table(module, game):
    """撲克開放牌桌結束後的下一盤（回到房間大廳）：坐在桌上的人照樣坐著（離場、輸光的人除外），
    房間裡沒上桌的人觀戰，離開房間的人不帶過去。"""
    state, seated, others = _table_people(module, game)
    keep = [f"sit {s} {w}" for s, w in sorted(state.occupant.items()) if s not in state.gone and state.stacks[s] > 0]
    with transaction.atomic():
        nxt = Game.objects.create(game_type=game.game_type, owner=game.owner, human_seat=game.human_seat, mode="pvp",
                                  settings=game.settings, secret=module.new_secret(), room_code=game.room_code,
                                  room_password=game.room_password, actions=keep)
        tokens = {int(a.split()[2]) for a in keep if a.split()[2].isdigit()}
        GamePlayer.objects.bulk_create([GamePlayer(game=nxt, seat=t, user_id=t - module.member_token_base,
                                                   joined_at=timezone.now()) for t in sorted(tokens)])
        sitting = {t - module.member_token_base for t in tokens}
        GameSpectator.objects.bulk_create([GameSpectator(game=nxt, user_id=u)
                                           for u in list(seated.values()) + others if u not in sitting])
    return nxt


def _lobby(game):
    """房間大廳的操作只能在按「開始」之前；對局中只能下棋、聊天、認輸。"""
    if not game.pvp:
        raise ValueError("只有真人對戰的房間能這樣做")
    if closed_room(game):
        raise ValueError("房主已經關閉這個房間了")
    if game.finished or game.started_at is not None:
        raise ValueError("這一盤已經開始了，要等打完回到房間才能換座位、改設定")


def _member(game, name):
    """房間裡（坐在座位上或觀戰中）叫這個使用者名稱的帳號；不在房間裡時丟出 ValueError。
    用使用者名稱找（網頁只知道名稱，不知道別人的帳號）；名稱不會重複（Profile.name 唯一），所以不會找錯人。
    網頁送來的是畫面上的名稱（遊客多了「（遊客）」），所以比對 display_name。"""
    names = {name, name.removesuffix(GUEST_MARK)}
    for rows in (game.players, game.spectators):
        for row in rows.filter(user__profile__name__in=names).select_related("user__profile"):
            if display_name(row.user) == name:
                return row.user
    raise ValueError(f"{name} 不在這個房間裡")


def _fixed_host_seat(module):
    """撲克的房主固定坐 1 號位（只有他能開下一手、離場），換座位不能動那個位子，轉讓房主時新房主換過去。"""
    return module.pvp_pick_seats


@retry_deadlock
@transaction.atomic
def move_player(module, game, actor, name, seat):
    """換座位（2026-11-15）：seat 是要坐的座位，None 是改成觀戰。
    每個人都能自己坐到空的座位或起身觀戰；房主還能替別人換：坐到有人的座位時兩人交換
    （被換的人坐到對方原本的位置，對方原本在觀戰就改成觀戰）。房主也可以觀戰（2026-11-18 使用者決定：
    原本規定房主要一直坐著，使用者說這是錯的規則）；只有舊版撲克的房主固定 1 號位。回傳對局。"""
    _lock_current(game)
    if game.game_type != module.key:
        raise ValueError("房間已換遊戲")
    _lobby(game)
    if open_table(game):
        raise ValueError("德州撲克的座位是隨機的，請用「上桌」「下桌」")
    target = _member(game, name)
    host = game.owner_id == actor.id
    if target.id != actor.id and not host:
        raise ValueError("只有房主能幫別人換座位")
    places = {p.seat: p for p in game.players.select_for_update()}
    current = next((s for s, p in places.items() if p.user_id == target.id), None)
    if seat == current:
        return game
    if seat is not None and seat not in places:
        raise ValueError("沒有這個真人座位")
    if seat is not None and places[seat].ai:
        raise ValueError("這個座位由 AI 坐；要坐的話請房主先請 AI 離座")
    occupant = places[seat].user_id if seat is not None else None
    if occupant and not host:
        raise ValueError("這個座位已經有人了")
    if _fixed_host_seat(module) and game.human_seat in (seat, current):
        raise ValueError("房主固定坐 1 號位（開下一手、離場都由房主決定）；要換房主請用「轉讓房主」")
    # 換完後誰坐哪裡：目標坐 seat；原本坐 seat 的人換到目標原本的位置（目標原本在觀戰就改成觀戰）
    moved = {target.id: seat}
    if occupant:
        moved[occupant] = current
    if current is not None:
        places[current].user_id, places[current].joined_at = occupant, timezone.now() if occupant else None
        places[current].save()
    if seat is not None:
        places[seat].user_id, places[seat].joined_at = target.id, timezone.now()
        places[seat].save()
    for user_id, place in moved.items():
        if place is None:
            GameSpectator.objects.get_or_create(game=game, user_id=user_id)
        else:
            GameSpectator.objects.filter(game=game, user_id=user_id).delete()
    if moved.get(game.owner_id) is not None:  # 房主改成觀戰時 human_seat 不變
        game.human_seat = moved[game.owner_id]
    game.save(update_fields=["human_seat", "updated_at"])
    return game


@retry_deadlock
@transaction.atomic
def set_ai_seat(module, game, actor, seat, on):
    """房主請 AI 坐空的座位，或請 AI 離座（使用者要求，2026-11-18「5個遊戲都可以讓ai進來」；
    使用者決定做法是房主在空位補 AI，撲克開放牌桌照舊用「補 AI」）。只在開始前（_lobby）。
    AI 用觸發它行動的請求帶的模型設定（開始時是房主的，之後是下了一步的那個人的），和撲克牌桌的 AI 一樣。
    至少要留一個座位給真人：全是 AI 的話開始那個請求要一路下到終局。回傳對局。"""
    _lock_current(game)
    if game.game_type != module.key:
        raise ValueError("房間已換遊戲")
    _lobby(game)
    if game.owner_id != actor.id:
        raise ValueError("只有房主能請 AI 入座")
    if open_table(game):
        raise ValueError("德州撲克的牌桌請用「補 AI」")
    if _fixed_host_seat(module):
        raise ValueError("這個遊戲的房間不能請 AI 入座")
    place = game.players.select_for_update().filter(seat=seat).first()
    if place is None:
        raise ValueError("沒有這個座位")
    if on:
        if place.ai:
            return game
        if place.user_id is not None:
            raise ValueError("這個座位已經有人了；要請 AI 坐的話，先把他換到別的座位或改成觀戰")
        if not game.players.filter(ai=False).exclude(pk=place.pk).exists():
            raise ValueError("至少要留一個座位給真人")
        place.ai = True
    else:
        if not place.ai:
            raise ValueError("這個座位不是 AI")
        place.ai = False
    place.save(update_fields=["ai"])
    game.save(update_fields=["updated_at"])
    return game


@retry_deadlock
@transaction.atomic
def kick_player(game, actor, name):
    """房主請人離開房間（2026-11-15）：空出他的座位或拿掉觀戰。使用者決定被請出去的人可以再用房間密碼回來。"""
    _lock_current(game)
    _lobby(game)
    if game.owner_id != actor.id:
        raise ValueError("只有房主能請人離開房間")
    target = _member(game, name)
    if target.id == actor.id:
        raise ValueError("不能請自己離開；要離開請按「離開房間」")
    _remove_from_room(game, target)
    game.save(update_fields=["updated_at"])
    return game


def _remove_from_room(game, user):
    if open_table(game):  # 撲克開放牌桌（只在開始前）：坐在桌上就先下桌，排隊的也拿掉
        module = games.get(game.game_type)
        token = module.member_token(user)
        state = replay_game(module, game)
        seat = state.seat_of_token(token)
        if seat is not None:
            _table_apply(module, game, state, f"stand {seat}")
        game.table = {**game.table, "queue": [e for e in game.table.get("queue", []) if e.get("token") != token]}
        game.save(update_fields=["actions", "table", "updated_at"])
        GamePlayer.objects.filter(game=game, user=user).delete()
        GameSpectator.objects.filter(game=game, user=user).delete()
        return
    GamePlayer.objects.filter(game=game, user=user).update(user=None, joined_at=None)
    GameSpectator.objects.filter(game=game, user=user).delete()


@retry_deadlock
@transaction.atomic
def transfer_host(module, game, actor, name):
    """房主把房主交給房間裡的另一個人（2026-11-15；2026-11-18 起觀戰的人也可以，房主不一定坐著）。
    舊版撲克的新房主換到 1 號位，原房主坐到他原本的位置，所以只能交給坐著的人。"""
    _lock_current(game)
    if game.game_type != module.key:
        raise ValueError("房間已換遊戲")
    _lobby(game)
    if game.owner_id != actor.id:
        raise ValueError("只有房主能轉讓房主")
    target = _member(game, name)
    if target.id == actor.id:
        raise ValueError("你已經是房主了")
    seat = game.seat_of(target)
    if seat is None and _fixed_host_seat(module) and not open_table(game):
        raise ValueError(f"{name} 在觀戰；要先請他坐下，才能把房主交給他")
    if _fixed_host_seat(module):
        GamePlayer.objects.filter(game=game, seat=seat).update(user=actor, joined_at=timezone.now())
        GamePlayer.objects.filter(game=game, seat=game.human_seat).update(user=target, joined_at=timezone.now())
    elif not open_table(game) and seat is not None:
        game.human_seat = seat
    game.owner = target
    game.save(update_fields=["owner", "human_seat", "updated_at"])
    return game


@retry_deadlock
@transaction.atomic
def leave_room(module, game, user):
    """離開房間（2026-11-15）：觀戰的人隨時可以走；坐在座位上的人只能在開始前離開（對局中要認輸）。
    房主離開時，房主交給房間裡的下一個人：先找坐在座位上的人（座位號碼小的先），再找觀戰的人（先進來的先）；
    房間裡沒有別人才關閉房間（2026-11-18 使用者要求：「就算對局桌沒有人，只要房間內有人房間就能繼續存在」）。
    觀戰中的房主也一樣要交出去。舊版撲克的房主固定 1 號位，只交給坐著的人。回傳對局。"""
    _lock_current(game)
    if game.game_type != module.key:
        raise ValueError("房間已換遊戲")
    if not game.pvp:
        raise ValueError("只有真人對戰的房間能離開")
    if open_table(game):
        return _leave_table_room(module, game, user)
    seat = game.seat_of(user)
    if seat is None and (game.owner_id != user.id or game.finished):
        GameSpectator.objects.filter(game=game, user=user).delete()
        return game
    if seat is not None:
        if game.finished:
            return game
        if game.started_at is not None:
            raise ValueError("對局進行中不能離開房間；要結束請認輸")
        _lobby(game)
    if game.owner_id == user.id:
        if _fixed_host_seat(module):
            heirs = list(game.players.exclude(user=user).filter(user__isnull=False).order_by("seat"))
            if not heirs:
                return _close_empty_room(game)
            heir = heirs[0]
            game.owner_id = heir.user_id
            GamePlayer.objects.filter(game=game, seat=game.human_seat).update(user=heir.user_id,
                                                                                joined_at=heir.joined_at)
            heir.user, heir.joined_at = None, None
            heir.save()
            game.save(update_fields=["owner", "human_seat", "updated_at"])
            return game
        heirs = _heirs(game, user)
        if not heirs:
            return _close_empty_room(game)
        game.owner_id = heirs[0]
        place = game.players.filter(user_id=heirs[0]).first()
        if place:
            game.human_seat = place.seat
    _remove_from_room(game, user)
    game.save(update_fields=["owner", "human_seat", "updated_at"])
    return game


def _heirs(game, user):
    """房主離開時可以接手的人（帳號編號），依序：坐在座位上的人（座位號碼小的先）、觀戰的人（先進來的先）。"""
    seated = game.players.exclude(user=user).filter(user__isnull=False).order_by("seat").values_list("user_id", flat=True)
    watching = game.spectators.exclude(user=user).order_by("joined_at", "id").values_list("user_id", flat=True)
    return list(dict.fromkeys([*seated, *watching]))


def _close_empty_room(game):
    """房間裡沒有別人了：和房主在開始前關閉房間一樣（closed_room）。開始後一定還有坐著的人，不會走到這裡。"""
    game.ended = True
    game.save(update_fields=["ended", "updated_at"])
    return game


def _leave_table_room(module, game, user):
    """撲克開放牌桌離開房間（2026-11-16）：坐在桌上要先下桌（開始前直接幫他下桌）；排隊的拿掉。
    打過牌的人留著成員紀錄（left）給他復盤。房主離開時交給房間裡的下一個人，沒有人了：開始前關閉房間，開始後結束牌局。"""
    with transaction.atomic():
        game = Game.objects.select_for_update().get(pk=game.pk)
        if game.finished:
            GameSpectator.objects.filter(game=game, user=user).delete()
            return game
        token = module.member_token(user)
        state = replay_game(module, game)
        seat = state.seat_of_token(token)
        if seat is not None:
            if game.started_at is not None:
                raise ValueError("你還在牌桌上：先按「觀眾」或「離場」下桌，才能離開房間")
            _table_apply(module, game, state, f"stand {seat}")
        game.table = {**game.table, "queue": [e for e in game.table.get("queue", []) if e.get("token") != token]}
        GameSpectator.objects.filter(game=game, user=user).delete()
        if game.started_at is None:
            GamePlayer.objects.filter(game=game, user=user).delete()
        else:
            GamePlayer.objects.filter(game=game, user=user).update(left=True)
        if game.owner_id == user.id:
            _, seated, others = _table_people(module, game)
            heirs = [u for u in list(seated.values()) + others if u != user.id]
            if heirs:
                game.owner_id = heirs[0]
            else:
                game.ended = True  # 沒有人了：開始前等於關閉房間，開始後等於結束牌局
        game.save(update_fields=["actions", "table", "ended", "owner", "updated_at"])
    return game


@retry_deadlock
@transaction.atomic
def watch_game(code, user, password=""):
    """用房間密碼觀戰（2026-11-08）：記成觀戰者，回傳 (對局, 座位)。本來就坐在這盤的人照樣用自己的座位，
    座位是 None 表示觀戰。等人中、對戰中、已結束都能看。"""
    game = _latest_round(code)  # 房間打過好幾盤時是目前那一盤（2026-11-15）
    if game is None:
        raise ValueError("找不到這個房間編號，請確認有沒有打錯")
    _lock_current(game)
    if closed_room(game):
        raise ValueError("房主已經關閉這個房間了")
    _check_password(game, user, password)
    if open_table(game):
        return _enter_table_room(game, user)
    seat = game.seat_of(user)
    if seat is None:
        _, created = GameSpectator.objects.get_or_create(game=game, user=user)
        if created:
            game.save(update_fields=["updated_at"])
    return game, seat


def _enter_table_room(game, user):
    """進入撲克開放牌桌的房間（加入或觀戰都一樣）：上過桌的人回到房間（取消 left），其他人到觀戰席。回傳 (對局, 座位)。"""
    player = game.players.filter(user=user).first()
    if player:
        if player.left:
            player.left = False
            player.save(update_fields=["left"])
        return game, player.seat
    GameSpectator.objects.get_or_create(game=game, user=user)
    game.save(update_fields=["updated_at"])
    return game, None


START_COUNTDOWN = 3  # 房主按「開始」後倒數幾秒才能下（使用者要求，2026-11-13）


@retry_deadlock
@transaction.atomic
def start_room(game, user):
    """房主按「開始」（使用者要求，2026-11-13：建立房間後由房主按開始，而且要等三秒）。
    座位都坐滿才能按；開始時間記成現在＋倒數，到了那個時間 play_human_move、run_ai_turns 才接受。回傳更新後的對局。"""
    _lock_current(game)
    if not game.pvp or game.owner_id != user.id:
        raise ValueError("只有開房的人能按「開始」")
    if game.finished:
        raise ValueError("這盤已經結束了")
    if game.started_at is not None:
        raise ValueError("已經按過開始了")
    if game.waiting:
        raise ValueError("還有座位空著，朋友都加入後才能開始")
    if open_table(game):
        module = games.get(game.game_type)
        if len(replay_game(module, game).occupant) < 2:
            raise ValueError("牌桌上要有兩個人以上（可以補 AI）才能開始")
    # 條件式更新：同時按兩次（例如兩個分頁）只有一次算數，倒數不會被往後延
    if not Game.objects.filter(pk=game.pk, started_at__isnull=True, ended=False).update(
            started_at=timezone.now() + timedelta(seconds=START_COUNTDOWN), updated_at=timezone.now()):
        raise ValueError("已經按過開始了")
    game.refresh_from_db()
    return game


ROOM_PASSWORD_MAX = 12  # 房間密碼最多幾個字（和 Game.room_password 的 max_length 一樣）


def _check_password(game, user, password):
    """房間鎖（2026-11-18）：上鎖的房間，不在房間裡的人要輸入正確的密碼才能加入或觀戰（使用者決定觀戰也要）。
    已經在房間裡的人（坐著、觀戰）與房主不必再輸入，重新整理、從清單回到房間都照常。"""
    if not game.room_password or game.owner_id == user.id or game.in_room(user):
        return
    if not password:
        raise ValueError("這個房間上了鎖，請輸入房間密碼")
    # 轉成 bytes 再比：compare_digest 遇到含中文的字串會丟出 TypeError，頁面變成 500（2026-11-20 審核 #20 發現；
    # 房主可以設中文密碼，用中文輸入法打錯也會遇到）
    if not secrets.compare_digest(password.strip().encode(), game.room_password.encode()):
        raise ValueError("房間密碼不對，請向房主確認")


def _random_room_password():
    return "".join(secrets.choice("ABCDEFGHJKMNPQRSTUVWXYZ23456789") for _ in range(6))


@retry_deadlock
@transaction.atomic
def set_room_lock(game, user, lock, password=""):
    """房主幫房間上鎖或解鎖（2026-11-18 使用者要求「房間預設公開 房主可自行設定房間是否上鎖 密碼可以自己設定或是隨機」）。
    lock 為真時用 password，沒填就隨機產生（和房間編號同一組不容易看錯的字）；解鎖時清掉密碼。
    開始後也能改：鎖只管之後誰能進來，不影響已經在房間裡的人。回傳更新後的對局。"""
    _lock_current(game)
    if not game.pvp or game.owner_id != user.id:
        raise ValueError("只有房主能幫房間上鎖")
    if game.finished:
        raise ValueError("這一盤已經結束了，請在房間現在的這一盤設定")
    password = password.strip() if lock else ""
    if lock and not password:
        password = _random_room_password()
    if len(password) > ROOM_PASSWORD_MAX or any(c.isspace() for c in password):
        raise ValueError(f"房間密碼最多 {ROOM_PASSWORD_MAX} 個字，不能有空白")
    game.room_password = password
    game.save(update_fields=["room_password", "updated_at"])
    return game


def closed_room(game):
    """房主在開始前關掉的房間（使用者要求，2026-11-13）：記成「結束（不計勝負）」而且從沒開始過。"""
    return game.pvp and game.ended and game.started_at is None


@retry_deadlock
@transaction.atomic
def close_room(game, user):
    """房主關閉還沒開始的房間（2026-11-13 使用者要求「房主要能夠關閉房間」）：記成結束（不計勝負），
    不進戰績，房間密碼與邀請連結都不能再加入或觀戰，清單與頂端的「回到房間」也不再列出。
    開始以後不能關：快輸的一方關掉就能讓輸棋不算（和真人對戰不能「不計勝負」同一個理由），要結束請認輸。"""
    _lock_current(game)
    if not game.pvp or game.owner_id != user.id:
        raise ValueError("只有開房的人能關閉房間")
    if game.finished:
        raise ValueError("這個房間已經結束了")
    # 條件式更新：和按「開始」同時發生時只有一個算數
    if not Game.objects.filter(pk=game.pk, started_at__isnull=True, ended=False).update(ended=True,
                                                                                       updated_at=timezone.now()):
        raise ValueError("已經開始了，不能關閉房間；要結束請認輸")
    game.refresh_from_db()
    return game


def wait_for_start(game):
    """等到倒數結束（AI 的座位要等倒數完才行動，和真人一樣）。
    原本睡 starts_in() 的秒數，那是給網頁看的、四捨五入到小數兩位的值，約四成會早醒幾毫秒，
    接著 run_ai_turns 看到還沒開始就不行動，撲克由 AI 先說話的牌桌就整個卡住（2026-11-15 修正）。
    所以用沒有四捨五入的剩餘時間，再多等一點，醒來時一定已經開始。"""
    if game.started_at is None:
        return
    left = (game.started_at - timezone.now()).total_seconds()
    if left > 0:
        time.sleep(left + 0.05)


@retry_deadlock
@transaction.atomic
def join_game(code, user, password=""):
    """用房間密碼加入真人對戰：坐進第一個空的真人座位。回傳 (對局, 座位)。已經在這盤裡就直接回傳原本的座位。
    座位都坐滿時改成觀戰（使用者要求，2026-11-13），座位是 None。"""
    game = _latest_round(code)  # 房間打過好幾盤時是目前那一盤（2026-11-15）
    if game is None:
        raise ValueError("找不到這個房間編號，請確認有沒有打錯")
    _lock_current(game)
    if closed_room(game):
        raise ValueError("房主已經關閉這個房間了")
    _check_password(game, user, password)
    if open_table(game):
        return _enter_table_room(game, user)
    seat = game.seat_of(user)
    if seat is not None:
        return game, seat
    if game.finished:
        raise ValueError("這盤已經結束了")
    # 只有座位還空著時才寫入（條件式更新）：兩個人同時按「加入」時，先讀再存的話後存的會蓋掉先存的，
    # 被蓋掉的人以為加入了其實沒有座位（2026-11-05 審核 #10 時發現）。沒搶到就換下一個空位
    for empty in game.players.filter(user__isnull=True, ai=False).order_by("seat"):
        if GamePlayer.objects.filter(pk=empty.pk, user__isnull=True, ai=False).update(user=user, joined_at=timezone.now()):
            game.save(update_fields=["updated_at"])
            return game, empty.seat
    GameSpectator.objects.get_or_create(game=game, user=user)
    game.save(update_fields=["updated_at"])
    return game, None


# ---- 撲克開放牌桌（使用者要求「補入式」，2026-11-16；docs/交接.md 4.10 第 14 項）----
# 牌桌一開始是空的：開始前每個人自己上桌（座位隨機）、房主補 AI；兩個以上就能開始。
# 開始後不能直接上桌，要排隊（queue），一手牌結束時才補進去；桌上的人按「觀眾」，這手結束後下桌（leaving）。
# 一手結束後由房間裡的網頁等 TABLE_DELAY 秒送 deal（table_advance）：先讓要下桌、籌碼輸光、離場的人下桌，
# 再把排隊的人補進隨機空位，有兩個以上有籌碼的人就發下一手。不計勝負，房主按「結束牌局」才結束（table_end）。
# 誰坐哪裡記在 actions 的 "sit N 誰"／"stand N"（重播得出來）；真人在 GamePlayer 的 seat 是成員代號（module.member_token），
# 不是座位號碼，所以換位子不用改 GamePlayer，上過桌的人一直看得到這一盤、能復盤。

TABLE_DELAY = 5  # 一手牌結束後幾秒補人、發下一手（使用者同意，2026-11-16）


def open_table(game):
    return game.pvp and bool(game.settings.get("table"))


def _table_settings(module, mode, settings):
    """真人對戰的撲克改用開放牌桌：設定加上 table，拿掉舊的固定真人座位。"""
    if mode == "pvp" and getattr(module, "open_table", False):
        settings = {k: v for k, v in settings.items() if k != "humans"}
        settings["table"] = True
    if mode != "pvp":  # 只有真人房間的設定（撲克的勝率表，2026-11-18）：和 AI 對局時不受影響
        pvp_only = {f["name"] for f in module.settings_fields if f.get("pvp_only")}
        settings = {k: v for k, v in settings.items() if k not in pvp_only}
    return settings


def _random_empty(state):
    empty = [s for s in state.seats if s not in state.occupant]
    return secrets.choice(empty) if empty else None  # 座位隨機（使用者要求）


def _make_member(game, user_id, token):
    """上過桌的人記成這一盤的成員（GamePlayer 的 seat 是成員代號）：之後下桌了也看得到這一盤、能復盤。"""
    GamePlayer.objects.update_or_create(game=game, user_id=user_id,
                                        defaults={"seat": token, "left": False, "joined_at": timezone.now()})
    GameSpectator.objects.filter(game=game, user_id=user_id).delete()


def _to_spectator(game, user_id):
    """開始前下桌：還沒打過牌，不留成員紀錄，改成觀戰。"""
    GamePlayer.objects.filter(game=game, user_id=user_id).delete()
    GameSpectator.objects.get_or_create(game=game, user_id=user_id)


def _table_apply(module, game, state, action):
    state = module.apply(state, action)  # 不合法會丟出 ValueError
    game.actions.append(action)
    return state


def _stand_gone(module, game, state):
    """開放牌桌：按了「離場」（leave N）的人在這手牌結束時馬上下桌、回到觀戰席。
    2026-11-18 使用者回報：原本要等 table_advance 發下一手才下桌，桌上只剩一個人時不會發牌，
    畫面一直顯示他還坐在桌上、沒有「排隊上桌」，也不能離開房間。"""
    if open_table(game) and getattr(state, "hand_over", False):
        for s in sorted(set(state.gone) & set(state.occupant)):
            state = _table_apply(module, game, state, f"stand {s}")
    return state


@retry_deadlock
def table_action(module, game, user, op, kind="", seat=0):
    """開放牌桌的操作（除了 deal、end）。回傳 (對局, 要不要接著補人發牌)：開始後牌桌在等人時排進來的人馬上補進去。
    op：sit（上桌；開始後是排隊）、unqueue（離開隊列；房主帶 seat＝隊列第幾個，拿掉排隊的 AI）、
    stand（下桌；開始後是「觀眾」，這手結束才下桌，再按一次取消）、add_ai（房主補 AI，kind 是 agent 或 bot）、
    remove_ai（房主請 seat 號位的 AI 下桌，開始後同樣這手結束才下桌）。"""
    if not open_table(game):
        raise ValueError("只有真人對戰的德州撲克牌桌能這樣做")
    with transaction.atomic():
        game = Game.objects.select_for_update().get(pk=game.pk)
        host = game.owner_id == user.id
        if not open_table(game):
            raise ValueError("牌桌已切換遊戲")
        if closed_room(game):
            raise ValueError("房主已經關閉這個房間了")
        if game.finished:
            raise ValueError("這一盤已經結束了")
        if not game.in_room(user):
            raise ValueError("你不在這個房間裡")
        started = game.started_at is not None
        state = replay_game(module, game)
        token = module.member_token(user)
        mine = state.seat_of_token(token)
        queue, leaving = list(game.table.get("queue", [])), list(game.table.get("leaving", []))
        if op in ("add_ai", "remove_ai") or (op == "unqueue" and seat):
            if not host:
                raise ValueError("只有房主能補 AI 或請 AI 下桌")
        if op == "sit":
            if mine is not None:
                raise ValueError("你已經在牌桌上了")
            if not started:
                place = _random_empty(state)
                if place is None:
                    raise ValueError("牌桌已經坐滿了")
                _table_apply(module, game, state, f"sit {place} {token}")
                _make_member(game, user.id, token)
            elif any(e.get("token") == token for e in queue):
                raise ValueError("你已經在隊列裡了")
            else:
                queue.append({"token": token, "name": display_name(user)})
        elif op == "unqueue":
            if seat:
                if not 1 <= seat <= len(queue):
                    raise ValueError("隊列裡沒有這一位")
                queue.pop(seat - 1)
            elif any(e.get("token") == token for e in queue):
                queue = [e for e in queue if e.get("token") != token]
            else:
                raise ValueError("你不在隊列裡")
        elif op == "add_ai":
            if kind not in ("agent", "bot"):
                raise ValueError("只能補 Agent AI 或機器人")
            if not started:
                place = _random_empty(state)
                if place is None:
                    raise ValueError("牌桌已經坐滿了")
                _table_apply(module, game, state,
                             f"sit {place} {'agent' if kind == 'agent' else module.table_bot_role(state)}")
            else:
                queue.append({"ai": kind})
        elif op in ("stand", "remove_ai"):
            target = mine if op == "stand" else seat
            if op == "stand" and target is None:
                raise ValueError("你不在牌桌上")
            if op == "remove_ai" and (target not in state.occupant or isinstance(state.occupant[target], int)):
                raise ValueError("這個座位不是 AI")
            if target in leaving:  # 再按一次：取消，留在牌桌上
                leaving.remove(target)
            elif not started or state.hand_over:
                _table_apply(module, game, state, f"stand {target}")
                if op == "stand" and not started:
                    _to_spectator(game, user.id)
            else:
                leaving.append(target)
        else:
            raise ValueError(f"看不懂的牌桌操作：{op}")
        game.table = {"queue": queue, "leaving": leaving}
        game.save(update_fields=["table", "actions", "updated_at"])
        waiting = started and game.started and state.hand_over and len(state.live()) < 2 and bool(queue)
    return game, waiting


def table_advance(module, game, hand, model, steps, seat):
    """一手牌結束後（或剛按完開始）補人、發下一手（網頁等 TABLE_DELAY 秒後送來，hand 是它看到的那一手）。
    已經發過了（別人先送到）、這手還沒結束、還沒開始時什麼都不做。發牌後 AI 的座位行動到輪到真人。回傳 AI 行動。"""
    if not open_table(game):
        raise ValueError("只有真人對戰的德州撲克牌桌能這樣做")
    if not _deal(module, game, hand):
        return []
    return run_ai_turns(module, game, model, steps, seat)


@retry_deadlock
@transaction.atomic
def _deal(module, game, hand):
    _lock_current(game)
    if not open_table(game) or game.finished or not game.started:
        return False
    state = replay_game(module, game)
    if not state.hand_over or (hand is not None and state.hand_no != hand):
        return False
    leaving = set(game.table.get("leaving", []))
    for s in sorted(state.occupant):  # 按了「觀眾」、房主請下桌的 AI、離場或籌碼輸光的人下桌
        if s in leaving or s in state.gone or state.stacks[s] == 0:
            state = _table_apply(module, game, state, f"stand {s}")
    rest = []
    for entry in game.table.get("queue", []):
        place = _random_empty(state)
        token = entry.get("token")
        if place is None:
            rest.append(entry)  # 坐滿了：繼續排隊
            continue
        if token is not None:
            if state.seat_of_token(token) is not None:
                continue
            state = _table_apply(module, game, state, f"sit {place} {token}")
            _make_member(game, token - module.member_token_base, token)
        else:
            who = "agent" if entry.get("ai") == "agent" else module.table_bot_role(state)
            state = _table_apply(module, game, state, f"sit {place} {who}")
    game.table = {"queue": rest, "leaving": []}
    if len(state.live()) >= 2:
        state = _table_apply(module, game, state, "deal")
    game.save(update_fields=["table", "actions", "updated_at"])
    return True



@retry_deadlock
@transaction.atomic
def table_end(game, user):
    """房主結束牌局（不計勝負）：記成結束，所有人回到房間大廳（下一盤照樣坐著）。回傳結束的這一盤。"""
    _lock_current(game)
    if not open_table(game) or game.owner_id != user.id:
        raise ValueError("只有房主能結束牌局")
    if game.started_at is None:
        raise ValueError("還沒開始；不玩了可以「關閉房間」")
    if not Game.objects.filter(pk=game.pk, ended=False, winner__isnull=True).update(ended=True,
                                                                                   updated_at=timezone.now()):
        raise ValueError("這一盤已經結束了")
    game.refresh_from_db()
    _open_next_round(game)
    return game


def _table_people(module, game):
    """開放牌桌房間裡的人：(坐在桌上的 {座位: 帳號編號}, 在房間裡沒上桌的帳號編號)。"""
    state = replay_game(module, game)
    seated = {s: w - module.member_token_base for s, w in state.occupant.items() if isinstance(w, int)}
    members = [p.user_id for p in game.players.all() if not p.left and p.user_id not in seated.values()]
    watching = [s.user_id for s in game.spectators.all()]
    return state, seated, list(dict.fromkeys(members + watching))


def play_human_move(module, game, action, seat, user=None):
    return _play_human_move(module, game, action, seat, user, tuple(game.actions))


@retry_deadlock
@transaction.atomic
def _play_human_move(module, game, action, seat, user, original):
    """seat 的真人行動：伺服器驗證後存檔，回傳這一步之後的畫面。不合法時丟出 ValueError。"""
    _lock_current(game)
    if game.game_type != module.key or original != tuple(game.actions):
        raise ValueError("局面已更新，請確認最新局面後再行動")
    if user is not None and game.pvp and (seat is None or game.seat_of(user) != seat or not game.in_room(user)):
        raise ValueError("座位已變更，請重新進入房間")
    if game.finished:
        raise ValueError("這盤棋已經結束")
    if game.waiting:
        raise ValueError("還在等對手加入，對手加入後才能開始")
    if not game.started:
        raise ValueError("房主還沒按「開始」" if game.started_at is None else "倒數還沒結束，請稍等")
    state = replay_game(module, game)
    if not module.may_act(state, action, seat):
        raise ValueError("現在不是你的回合")
    state = module.apply(state, action)  # 不合法會丟出 ValueError
    game.actions.append(action)
    state = _stand_gone(module, game, state)
    _set_outcome(module, game, state)
    game.save(update_fields=["actions", "winner", "draw", "updated_at"])
    _open_next_round(game)  # 真人對戰打完了：回到房間（2026-11-15）
    return module.frame(state, seat)


# 同程序的同一盤共用計算鎖，資料庫另驗證行動序列，避免跨程序重複寫入。
_ai_locks = [threading.Lock() for _ in range(257)]
_active_lock = threading.Lock()
_active_ai = Counter()


@contextmanager
def ai_in_flight(game_id):
    with _active_lock:
        _active_ai[game_id] += 1
    try:
        yield
    finally:
        with _active_lock:
            _active_ai[game_id] -= 1
            if not _active_ai[game_id]:
                del _active_ai[game_id]


def ai_active(game_id):
    with _active_lock:
        return bool(_active_ai[game_id])


@contextmanager
def claim_ai(game_id):
    with _active_lock:
        claimed = not _active_ai[game_id]
        if claimed:
            _active_ai[game_id] += 1
    try:
        yield claimed
    finally:
        if claimed:
            with _active_lock:
                _active_ai[game_id] -= 1
                if not _active_ai[game_id]:
                    del _active_ai[game_id]


def run_ai_turns(module, game, model, steps, seat, *, expected=None):
    with ai_in_flight(game.pk), _ai_locks[game.pk % len(_ai_locks)]:
        game.refresh_from_db()
        if expected is not None and len(game.actions) != expected:
            return []
        if game.game_type != module.key or game.finished or game.waiting or not game.started:
            return []
        before = game.actions.copy()
        state = replay_game(module, game, before)
        state, moves = _ai_turns(module, game, state, model, steps, seat)
        if not moves and len(game.actions) == len(before):
            return []
        state = _stand_gone(module, game, state)
        actions = game.actions
        return _save_ai_result(module, game, state, before, actions, moves)


@retry_deadlock
@transaction.atomic
def _save_ai_result(module, game, state, before, actions, moves):
    _lock_current(game)
    if game.finished or game.game_type != module.key or game.actions != before:
        return []
    game.actions = actions
    _set_outcome(module, game, state)
    moves = _save_and_hide(module, game, state, [m.copy() for m in moves])
    _open_next_round(game)
    return moves


def game_detail(module, game, seat, user=None, *, live=False):
    """打開一盤棋：seat 看到的每一步畫面與 AI 思路。my_seat 告訴網頁這位使用者坐哪裡（真人對戰時不一定是開局的座位）。
    is_owner：user 是不是房主（房主可以轉讓，2026-11-15，所以網頁不能自己猜）。"""
    if live and game.pvp and not game.finished:
        state = replay_game(module, game)
        return {**view_info(game, module, seat, user), "actions": game.actions, "notes": [],
                "frames": [module.frame(state, seat)], "needs_ai": needs_ai(module, game, state)}
    state, frames = _frames(module, game, seat)
    notes = _public(module, state, [n.to_dict() for n in game.ai_notes.filter(index__lt=len(game.actions))])
    return {**view_info(game, module, seat, user), "actions": game.actions, "frames": frames, "notes": notes,
            "needs_ai": needs_ai(module, game, state)}


def needs_ai(module, game, state):
    if game.finished or game.waiting or (game.pvp and game.started_at is None):
        return False
    if open_table(game) and state.hand_over and state.hand_no == 0:
        return len(state.live()) >= 2
    actor = module.to_move(state)
    return actor is not None and actor not in game.human_seats()


def view_info(game, module, seat, user):
    detail = {"game": game.summary(), "my_seat": seat, "is_owner": user is not None and game.owner_id == user.id}
    detail["ai_active"] = ai_active(game.pk)
    if detail["is_owner"] and game.pvp:  # 房間鎖的密碼只給房主（要傳給朋友），2026-11-18
        detail["room_password"] = game.room_password
    if open_table(game) and user is not None:  # 撲克開放牌桌：觀戰中的人也要知道自己在不在隊列裡
        detail["my_token"] = module.member_token(user)
    return detail


def coach_allowed(game):
    """真人對戰還沒結束時不能用 AI 教練（復盤、提問、AI 說明），否則就是幫其中一方作弊（使用者決定，2026-11-05）。"""
    if game.pvp and not game.finished:
        raise ValueError("真人對戰進行中不能使用 AI 教練，對局結束後就可以復盤")


# ---- 房間聊天室（使用者要求，2026-11-13）----

def _chat_room(game, seat):
    """這位使用者現在發言進哪個聊天室：房主按開始前大家同一個；按了之後玩家與觀戰的人分開。"""
    if game.started_at is None:
        return "lobby"
    return "players" if seat is not None else "spectators"


def clean_chat_text(text):
    text = " ".join(str(text).split())  # 換行、連續空白縮成一個空白
    if not text:
        raise ValueError("訊息是空的")
    if len(text) > ChatMessage.MAX_LENGTH:
        raise ValueError(f"訊息最多 {ChatMessage.MAX_LENGTH} 個字")
    return text


@retry_deadlock
def chat_messages(game, seat, user):
    """這位使用者看得到的聊天：開始前的訊息大家都看得到，開始後只看得到自己那一邊（玩家或觀戰者）的。
    跨盤保留（使用者決定，2026-11-15）：同一個房間到這一盤為止的每一盤訊息都列出；已經結束的那幾盤，
    玩家與觀戰者兩邊的訊息都公開（打完了，不會再替其中一方出主意）。從對局紀錄打開某一盤，看得到到那一盤為止的聊天。"""
    if not game.pvp:
        return []
    side = "players" if seat is not None else "spectators"
    messages = ChatMessage.objects.filter(game__mode="pvp", game__room_code=game.room_code,
                                          game_id__lte=game.id).select_related("game")
    return [m.to_dict(user) for m in messages if m.room in ("lobby", side) or m.game.finished]


@retry_deadlock
@transaction.atomic
def send_chat(game, user, seat, text):
    """在房間的聊天室發言：坐在座位上的人與觀戰的人才能說話；對局結束後只能看。回傳這則訊息。"""
    if not game.pvp:
        raise ValueError("只有真人對戰的房間有聊天室")
    if seat is None and not game.spectators.filter(user=user).exists():
        raise ValueError("你不在這個房間裡")
    if game.finished:
        raise ValueError("對局已經結束，聊天室只能看、不能再發言")
    message = ChatMessage.objects.create(game=game, user=user, name=display_name(user), room=_chat_room(game, seat),
                                         text=clean_chat_text(text))
    return message.to_dict(user)


@transaction.atomic
def end_game(game):
    """「結束（不計勝負）」：對局停在這裡，不算輸贏、不進戰績、不能再下，仍可復盤（使用者要求，2026-10-21）。
    真人對戰不行：快輸的一方按了就能讓輸棋不算，要結束請認輸（撲克由開桌的人離場）。"""
    _lock_current(game)
    if game.finished:
        raise ValueError("這盤棋已經結束")
    if game.pvp:
        raise ValueError("真人對戰不能「不計勝負」，要結束請認輸")
    game.ended = True
    game.save(update_fields=["ended", "updated_at"])


def narrate_note(module, note, model):
    """AI 某一步的說明。模型成功改寫後存起來，之後（例如復盤時）直接回傳同一段說明。"""
    coach_allowed(note.game)
    state = module.replay(settings_of(note.game), note.game.actions)
    visible = _public(module, state, [note.to_dict()])
    if not visible or visible[0].get("hidden"):
        raise ValueError("這一步的思路含底牌，這手牌結束後才能看")
    if note.narration:
        return note.narration
    result = narrate(module, note.facts, model, note.game, note.index)
    if result["source"] == "llm":  # 範本說明不存，Ollama 恢復後還能再試
        note.narration = result
        note.save(update_fields=["narration"])
    return result


LEVEL_NAMES = {"key": "關鍵時刻", "minor": "小失誤", "suggest": "建議", "good": "做得好的地方"}


def _main_evidence(moment):
    """一則問題主要的證據種類：規則確認以外最常見的那種（例如撲克是條件式計算）。"""
    kinds = Counter(p["evidence"] for p in moment["points"] if p["evidence"] != RULE)
    return kinds.most_common(1)[0][0] if kinds else RULE


def _overall(module, game, moments, seat):
    """整體評論的事實（使用者要求，2026-10-11）：結果、各級別的數量、最常出現的問題、做得好的地方，加上遊戲自己的統計。
    語言模型只根據這些事實寫評論，跟其他說明一樣經過 narrator.check_text。"""
    state = replay_game(module, game)
    result = module.outcome(state)
    if result:
        winner, draw = result
        who = "真人" if winner in game.human_seats() else "AI"
        # 寫明玩家是哪一方、是贏是輸：只寫「白棋（AI）贏了」時，模型回答「我是贏還是輸」只說得出白棋獲勝（2026-11-16 情境測試）
        mine = f"你（{module.seat_names[seat]}）" if seat in module.seat_names else "你"
        verdict = ("和局" if draw else f"{mine}贏了" if winner == seat
                   else f"{mine}輸了，{module.seat_names[winner]}（{who}）贏了")
        detail = module.frame(state, seat).get("result")
        if detail and detail.startswith(verdict):  # 「和局：逼和…」本身就說了和局，不要寫成「和局（和局：逼和…）」
            verdict, detail = detail, None
        points = [(RULE, f"結果：{verdict}" + (f"（{detail}）" if detail else "") + "。")]
    elif game.ended:
        # 真人對戰由房主結束（撲克開放牌桌），別人看到「是你選擇結束」就寫錯了（2026-11-16 情境測試）
        owner_seat = game.seat_of(game.owner) if game.pvp and game.owner else None
        by = "你" if not game.pvp or owner_seat == seat else "房主"
        points = [(RULE, f"這場開放牌桌由{by}結束；開放牌桌不計勝負。" if open_table(game)
                   else f"這盤沒有下完，是{by}選擇結束、不計勝負。")]
    else:
        points = [(RULE, "這盤還沒有下完。")]
    points.append((RULE, f"這盤一共 {len(game.actions)} {module.step_word}。"))
    counts = Counter(m["level"] for m in moments)
    # 失誤和建議分開寫（2026-11-17 使用者回報兩盤一樣的棋、整體評論卻不一樣）：只寫「建議 1 個」時，
    # 模型把它讀成「有 1 個問題要檢討」，沒有失誤也寫「建議檢討失誤」「表現不理想」
    mistakes = "、".join(f"{LEVEL_NAMES[level]} {counts[level]} 個" for level in ("key", "minor") if counts[level])
    found = mistakes or "沒有失誤"
    if counts["suggest"]:
        found += f"；另有建議 {counts['suggest']} 個（建議不是失誤，只是引擎比較推薦的下法）"
    if counts["good"]:
        found += f"；做得好的地方 {counts['good']} 個"
    points.append((RULE, f"問題檢查的結果：{found}。"))
    if result and not result[1] and result[0] != seat and not mistakes and game.actions[-1] == "resign":
        points.append((RULE, "問題檢查沒有找到你的失誤；這盤是你認輸結束的。"))  # 輸是認輸決定的，模型不能自己說成下得不好
    for levels, label, top in ((("key", "minor"), "最常出現的問題", 3), (("good",), "做得好的地方", 2)):
        group = [m for m in moments if m["level"] in levels]
        for pattern, n in Counter(m.get("pattern", m["title"]) for m in group).most_common(top):
            # 列出的三步是最嚴重的三步，不是最早的三步（2026-11-19 情境測試：圍棋列「第 2、4、6 手」，
            # 損失 32 目的第 14 手沒列出來，模型就把第 2 手說成最差的一步）
            same = sorted((m for m in group if m.get("pattern", m["title"]) == pattern), key=_severity)
            steps = "、".join(f"第 {m['index'] + 1} {module.step_word}" for m in same[:3])
            points.append((_main_evidence(same[0]), f"{label}：「{pattern}」{n} 次（{steps}）。"))
    points += module.overall_points(settings_of(game), game.actions, seat)
    return {"kind": "overall", "points": [{"evidence": e, "text": t} for e, t in points]}


def _severity(moment):
    """問題的嚴重程度排序：關鍵時刻在前；同一級裡規則或求解確認的錯誤（沒有損失數字）在前，其次損失大的在前，再依步數。
    損失只在同一盤、同一種遊戲裡比較，單位一樣（目、百分之一個兵、勝率、籌碼）。"""
    return (0 if moment["level"] == "key" else 1, "loss" in moment, -moment.get("loss", 0), moment["index"])


def problem_points(module, game, seat):
    """提問用：這位玩家在整盤棋的失誤，依嚴重程度排序（2026-11-19 情境測試：問「我哪一步最差」時，
    AI 助理把每一手都查一遍，一次拿到 30 到 90 則事實，要等 40 到 240 秒，還讓研究用伺服器的模型出錯一次）。
    和復盤的「問題檢查」是同一份結果。"""
    coach_allowed(game)
    moments = module.review(settings_of(game), game.actions, seat)
    mistakes = sorted((m for m in moments if m["level"] in ("key", "minor")), key=_severity)
    suggests = sum(m["level"] == "suggest" for m in moments)
    extra = f"；另有建議 {suggests} 個（建議不是失誤，只是引擎比較推薦的下法）" if suggests else ""
    if not mistakes:
        return [{"evidence": RULE, "text": f"問題檢查沒有找到你的失誤{extra}。"}]
    points = [{"evidence": RULE, "text": f"問題檢查找到你的失誤 {len(mistakes)} 個{extra}；"
                                        "以下依嚴重程度排序（關鍵時刻在前，同一級裡損失大的在前）。"}]
    for rank, m in enumerate(mistakes[:5], 1):
        best = f"，建議{module.step_text(m['best'])}" if m.get("best") else ""
        points.append({"evidence": _main_evidence(m),
                       "text": f"排第 {rank}：第 {m['index'] + 1} {module.step_word}（{LEVEL_NAMES[m['level']]}，{m['title']}），"
                               f"實際{module.step_text(m['played'])}{best}。"})
    return points


def overview_points(module, game, seat):
    """提問用：整盤的總結。2026-11-27 使用者問「你認為我下棋的策略是什麼」，AI 只查了正在看的那一步，
    回答「引擎目前無法判斷你的策略」。這裡給整體評論的事實（結果、問題檢查的統計、最常出現的問題、遊戲自己的統計）
    加上這位玩家整盤下法的統計（module.style_points）。"""
    coach_allowed(game)
    moments = module.review(settings_of(game), game.actions, seat)
    points = _overall(module, game, moments, seat)["points"]
    return points + [{"evidence": e, "text": t} for e, t in module.style_points(settings_of(game), game.actions, seat)]


def _steps_text(module, indexes):
    steps = [str(i + 1) for i in indexes]
    first = f"第一次在第 {steps[0]} {module.step_word}"
    return first + (f"，之後在第 {'、'.join(steps[1:6])} {module.step_word}" + ("等" if len(steps) > 6 else "")
                    if len(steps) > 1 else "")


def opponents(module, game, seat):
    """對手觀察（使用者要求，2026-11-05）：真人對戰結束後，用同一套復盤檢查每位對手（其他真人）的每一步，
    整理成「對手的傾向、在第幾步出現跡象、知道後可以怎麼應對」。

    傾向來自 module.review 對對手座位找到的問題（關鍵時刻與小失誤，證據種類照原本的），依類型分組；
    應對建議來自 module.opponent_tips（程式寫好的經驗做法，標成電腦估計）；撲克另有打法統計（module.opponent_points）。
    和 AI 的對局不做：AI 的每一步就是引擎的選擇，復盤標準一致時本來就找不到問題。"""
    if not game.pvp:
        return []
    names = {p.seat: display_name(p.user) for p in game.players.all() if p.user}
    result = []
    for opp in sorted(game.human_seats() - {seat}):
        # 撲克開放牌桌的真人換過座位（opp 是成員代號，2026-11-16），只寫名稱
        who = f"{names.get(opp, '對手')}（{module.seat_names[opp]}）" if opp in module.seat_names else names.get(opp, "對手")
        found = [m for m in module.review(settings_of(game), game.actions, opp) if m["level"] in ("key", "minor")]
        groups = {}
        for m in found:
            groups.setdefault(m.get("pattern", m["title"]), []).append(m)
        points = []
        # 關鍵時刻那類的習慣先講，再依次數多寡
        severity = lambda kv: (all(m["level"] != "key" for m in kv[1]), -len(kv[1]), kv[1][0]["index"])  # noqa: E731
        for pattern, items in sorted(groups.items(), key=severity):
            points.append((_main_evidence(items[0]), f"{who}出現「{pattern}」{len(items)} 次："
                                                      f"{_steps_text(module, [m['index'] for m in items])}。"))
            tip = module.opponent_tips.get(pattern)
            if tip:
                points.append((ESTIMATE, f"應對建議（經驗做法，不是這盤算出來的）：{tip}"))
        points += module.opponent_points(settings_of(game), game.actions, opp, who)
        if not points:
            points = [(RULE, f"電腦檢查了{who}的每一步，沒有找到明顯的失誤或固定的習慣。")]
        result.append({"seat": opp, "name": names.get(opp, ""),
                       "facts": {"kind": "opponent", "points": [{"evidence": e, "text": t} for e, t in points]},
                       "signs": [{"index": m["index"], "title": m["title"], "level": m["level"],
                                  "played": m["played"], "best": m["best"]} for m in found]})
    return result


def review(module, game, seat):
    """seat 這位真人的復盤（真人對戰時每個人從自己的座位看），真人對戰另有對手觀察。"""
    coach_allowed(game)
    moments = module.review(settings_of(game), game.actions, seat)
    overall = _overall(module, game, moments, seat)
    rivals = opponents(module, game, seat)
    for m in moments:
        m["facts"] = {"kind": "review", "points": m.pop("points")}
    return {"moments": moments, "overall": overall, "opponents": rivals}


# ---- 提問 ----

def position_points(module, game, at, focus, seat):
    """第 at 步之後的局面事實（seat 看得到的）；focus 是 module.question_focus 找到的座標或行動。"""
    coach_allowed(game)
    state = module.replay(settings_of(game, seat), game.actions[:at])
    over = module.outcome(state)
    if over or (game.ended and at == len(game.actions)):
        # 終局（2026-11-16 情境測試）：原本只有「這時對局已經結束（白棋獲勝）」，模型答不出「我是贏還是輸」
        # 「我為什麼輸」「輸了幾目」。改用整體評論的事實：玩家是哪一方、輸贏與終局說明（圍棋的目數），
        # 以及問題檢查找到的問題在第幾步；都是引擎與規則的結果，和復盤的「問題檢查」同一份。
        # 「結束（不計勝負）」的最後局面也一樣，否則問「誰贏了」時事實裡沒有說這盤不計勝負。
        moments = module.review(settings_of(game), game.actions, seat)
        points = _overall(module, game, moments, seat)["points"]
        if not over:  # 不計勝負：棋停在一半，接著附上停下來時的局面
            return points + module.explain_position(state, focus, None)
        if game.actions[-1] == "resign":  # 認輸（四種棋都叫 resign）：附上認輸前的局面，問「認輸時真的輸定了嗎」才有依據
            points += module.explain_action(settings_of(game, seat), game.actions, len(game.actions))
        return points
    next_action = game.actions[at] if at < len(game.actions) else None
    points = module.explain_position(state, focus, next_action)
    # 實際的下一步是 AI 下的：同樣附上 AI 的分析（問「AI 第 N 手」時，那一步常常就是正在看的局面的下一步）
    return points + (_ai_note_points(module, game, at + 1, points) if next_action else [])


def action_points(module, game, n, seat):
    """第 n 步（從 1 起算）的事實（seat 看得到的）。"""
    coach_allowed(game)
    if not 1 <= n <= len(game.actions):
        raise ValueError(f"這盤只有 {len(game.actions)} {module.step_word}")
    points = module.explain_action(settings_of(game, seat), game.actions, n)
    return points + _ai_note_points(module, game, n, points)


def _ai_note_points(module, game, n, points):
    """第 n 步（從 1 起算）是 AI 下的：AI 當時查到的分析（2026-11-19 情境測試：撲克問「AI 第 23 手的想法」只拿到「它跟注了」一則，
    答不出 AI 用了什麼假設、算出多少期望值）。含底牌的思路在那手牌結束前照樣不給（_public）；points 裡已有的不重複。"""
    note = game.ai_notes.filter(index=n - 1).first()
    if not note:
        return []
    public = _public(module, replay_game(module, game), [note.to_dict()])[0]
    if public.get("hidden"):
        return []
    seen = {p["text"] for p in points}
    # 引擎代下的研究紀錄（「Agent 沒有完成這一手…」）是給研究者看的，不交給模型改寫給玩家
    mine = [p for p in public["facts"]["points"] if p["text"] not in seen and not p["text"].startswith("Agent ")]
    if not mine:
        return []
    return [{"evidence": RULE, "text": f"第 {n} {module.step_word}是 AI 下的；以下是 AI 下這一步時查到的分析。"}] + mine


def ask_points_by_rules(module, game, question, at, seat):
    """原本的做法：用正規表示式從問題找出座標與「第 N 手」，再查那些事實。"""
    points = position_points(module, game, at, module.question_focus(question), seat)
    # 玩家常用「第 N 手」（撲克「第 N 步」）指稱；第 at+1 步就是上面的「實際下一步」，不重複。
    # 終局也要查（2026-11-22）：復盤預設停在最後局面，原本這時直接回傳，問「第 7 手為什麼不好」只拿到終局事實
    refs = []
    for s in MOVE_REF_RE.findall(question):
        n = int(s)
        if 1 <= n <= len(game.actions) and n != at + 1 and n not in refs:
            refs.append(n)
    for n in refs[:2]:
        points += [p for p in action_points(module, game, n, seat) if p not in points]  # 認輸那一步終局已附上
    if WHOLE_GAME_RE.search(question):
        points += [p for p in overview_points(module, game, seat) if p not in points]
    return points


def answer(module, game, question, at, points, model, seat=None):
    """依查到的事實請語言模型回答提問。seat 是提問的人坐的座位：寫進給模型的說明，「我這一步」才不會被當成對方的那一步
    （2026-11-16 情境測試：執白棋的玩家問「我這一步哪裡不好」，模型回答的是黑棋的上一步）。"""
    facts = {"kind": "ask", "question": question, "points": points}
    if seat in module.seat_names:
        facts["player"] = module.seat_names[seat]
    return {**narrate(module, facts, model, game, at), "facts": facts}
