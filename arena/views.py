"""所有遊戲共用的頁面與 API：/<遊戲>/ 與 /api/<遊戲>/...；遊戲本身的規則都透過 GameModule。

每個請求都交給 AI 助理（orchestrator.handle）處理（使用者決定，2026-10-28）；這裡只解析 HTTP、驗證輸入格式，
再把結果交給模板或轉成 JSON。回應都多一個 handled：AI 助理沒完成時，畫面依它的 notice 提示使用者。
"""
import json

from django.contrib import messages
from django.db import Error
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from . import agent, games, health, narrator, operations, orchestrator, realtime
from .base import EVIDENCE_TYPES
from .models import AiNote, Game, display_name
from .operations import RESULTS

QUESTION_MAX_LENGTH = 200


def _module(game_key):
    try:
        return games.get(game_key)
    except KeyError:
        raise Http404(f"沒有 {game_key} 這個遊戲")


def _read_json(request):
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        raise ValueError("請求內容不是有效的 JSON")
    if not isinstance(data, dict):
        raise ValueError("請求內容必須是 JSON 物件")
    return data


def _error(exc):
    return JsonResponse({"error": str(exc)}, status=400)


def _agent_options(data, module):
    """請求中指定的 Agent 模型與每手查證次數；不支援時丟出 ValueError。"""
    config = narrator.model_config(data.get("model"))
    if not config.get("agent", True):
        raise ValueError(f"{config['label']} 太慢，不適合擔任 Agent 棋手")
    steps = int(data.get("steps") or module.default_steps)
    if not agent.MIN_STEPS <= steps <= agent.MAX_STEPS:
        raise ValueError(f"每手查證次數必須在 {agent.MIN_STEPS} 到 {agent.MAX_STEPS} 之間")
    return config["name"], steps


@operations.retry_deadlock
def _game(request, module, game_id, watch=False):
    """這位使用者看得到的對局（自己的；舊對局只給管理員），別人的一律當成不存在。
    watch：也包括觀戰中的對局（只有打開對局用；觀戰的人不能下棋、不能用 AI 教練）。"""
    found = Game.watchable_by(request.user) if watch else Game.visible_to(request.user)
    return get_object_or_404(found, pk=game_id, game_type=module.key)


@operations.retry_deadlock
def _with_user(request, ctx):
    """請求的帳號，以及他在這盤坐的座位（真人對戰時每個人的畫面、復盤都從自己的座位看）。"""
    ctx = {**ctx, "user": request.user}
    if "game" in ctx:
        ctx["seat"] = ctx["game"].seat_of(request.user)
    return ctx


def _json(request, kind, ctx):
    """交給 AI 助理處理，回傳 JSON；請求不成立（ValueError，例如不合法的一步）時回覆錯誤。"""
    try:
        data, handled = orchestrator.handle(kind, _with_user(request, ctx))
    except ValueError as exc:
        return _error(exc)
    except Error as exc:
        if not operations.is_deadlock(exc):
            raise
        return JsonResponse({"error": "暫時無法取得最新狀態，操作可能已完成，請重新整理確認，請勿重複送出。"}, status=503)
    # ai_problem：AI 伺服器目前的問題（health，2026-10-30），沒有問題時是 None，畫面據此顯示或收起說明
    return JsonResponse({**data, "handled": handled, "ai_problem": health.current()})


def _page(request, template, kind, ctx):
    data, handled = orchestrator.handle(kind, _with_user(request, ctx))
    return render(request, template, {**data, "handled": handled, "ai_problem": health.current()})


# ---- 頁面 ----

def home(request):
    return _page(request, "arena/home.html", "home", {"params": {}})


def history(request):
    game_key = request.GET.get("game", "")
    result = request.GET.get("result", "")
    room = request.GET.get("room", "")
    # room：房間頁「對戰紀錄」只列這個房間打完的每一盤（2026-11-16）；0＝不篩選
    params = {"game": game_key if game_key in games.GAMES else "", "result": result if result in RESULTS else "",
              "page": request.GET.get("page") or 1, "room": int(room) if room.isdigit() else 0}
    return _page(request, "arena/history.html", "history", {"params": params})


def guide(request):
    return _page(request, "arena/guide.html", "guide", {"params": {}})


@require_POST
def end_game(request, game_id):
    """首頁、對局紀錄清單上的「結束」按鈕（表單送出）；結束後回到原本的頁面。"""
    game = get_object_or_404(Game.visible_to(request.user), pk=game_id)
    if not game.finished:
        try:
            _, handled = orchestrator.handle("end_form", _with_user(request, {"game": game, "params": {"game_id": game.id}}))
        except ValueError as exc:  # 真人對戰不能「不計勝負」
            handled = {"notice": str(exc)}
        if handled.get("notice"):  # 轉址後的頁面才看得到，所以放進 messages
            messages.warning(request, handled["notice"])
    target = request.POST.get("next", "")
    if not url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()}):
        target = reverse("arena:home")
    return redirect(target)


def join(request, code=""):
    """加入真人對戰（2026-11-05）：邀請連結 /join/<房間密碼>/ 先顯示確認頁，按「加入」才坐進座位
    （用 GET 直接加入的話，別的網站放一張圖片就能讓你坐進陌生的對局）。"""
    error = ""
    if request.method == "POST":
        code = request.POST.get("code", "")
        watch = request.POST.get("action") == "watch"  # 「觀戰」按鈕（2026-11-08）；其他都是「加入」
        try:
            # 房間鎖的密碼（2026-11-18）放在 params 外面：params 會寫進給模型的任務說明
            data, handled = orchestrator.handle("watch" if watch else "join", _with_user(request, {
                "params": {"code": code.strip().upper()}, "room_password": request.POST.get("password", "")}))
        except ValueError as exc:
            error = str(exc)
        else:
            if handled.get("notice"):
                messages.warning(request, handled["notice"])
            play_url = reverse("arena:play", args=[data["module"].key])
            # 有人坐下或開始觀戰：房間裡的人馬上看到（玩家列表也列出觀戰的人，2026-11-13）
            realtime.notify(data["game"])
            if data["seat"] is None:  # 觀戰；按「加入」但座位已經坐滿也改成觀戰（2026-11-13），網頁據 full 說明原因
                return redirect(f"{play_url}?watch={data['game'].id}" + ("" if watch else "&full=1"))
            return redirect(f"{play_url}?resume={data['game'].id}")
    data, handled = orchestrator.handle("join_page", _with_user(request, {"params": {}}))
    return render(request, "arena/join.html", {**data, "handled": handled, "ai_problem": health.current(),
                                               "code": code.strip().upper(), "error": error})


OPEN_QUERIES = ("resume", "watch", "review")  # 對局頁打開某一盤的網址參數（app.js 的 opening）


def _opening(request, module):
    """直接打開 /<遊戲>/?resume=<編號>（或 watch、review）時先確認這盤打得開（2026-11-20 使用者回報：對方把房間網址貼進瀏覽器，
    頁面「無法打開對局：伺服器發生錯誤（404）」、棋盤空白）。看得到但網址上的遊戲不對（房主換了遊戲）就轉到對的遊戲頁；
    不在房間裡的人轉到這個房間的加入確認頁（加入、觀戰照舊要按按鈕送 POST，上鎖照舊要密碼，網址本身不讓人進房間）；
    看不到的對局轉走並說明原因。不用轉時回傳 None。這是存取檢查（和 _game 一樣），不經過 AI 助理。"""
    query = next((q for q in OPEN_QUERIES if q in request.GET), None)
    if query is None:
        return None
    raw = request.GET[query]
    game_id = int(raw) if raw.isdigit() else None
    user = request.user

    def inside(game):
        """打得開：看得到，而且進行中的真人對戰要人還在房間裡（房主一律算）。撲克牌桌打過牌後離開房間的人
        （GamePlayer.left）看得到那一盤，但已經不在房間裡，要重新加入，否則頁面打開了、即時同步卻連不上。"""
        return (game is not None and Game.watchable_by(user).filter(pk=game.pk).exists()
                and (not game.pvp or game.finished or game.owner_id == user.id or game.in_room(user)))

    game = Game.objects.filter(pk=game_id).first() if game_id else None
    if inside(game):
        if game.game_type == module.key or game.game_type not in games.GAMES:
            return None
        return redirect(f"{reverse('arena:play', args=[game.game_type])}?{request.GET.urlencode()}")
    room = game if game is not None and game.pvp and game.room_code else None
    now = operations._latest_round(room.room_code) if room else None
    if now is not None and not now.finished:
        if now.pk != game.pk and inside(now):  # 後來才進房間的人貼了舊的一盤
            mode = "resume" if now.seat_of(user) is not None else "watch"
            return redirect(f"{reverse('arena:play', args=[now.game_type])}?{mode}={now.id}")
        messages.info(request, "你還不在這個房間裡：請按「加入」或「觀戰」。")
        return redirect("arena:join_code", code=now.room_code)
    if room is not None:  # 房主關掉的房間（目前那一盤 ended）
        messages.warning(request, "這個房間已經關閉了，可以從房間列表找其他房間。")
        return redirect("arena:join")
    # 別人和 AI 的對局與不存在的編號說法一樣，不透露那盤存不存在
    messages.warning(request, "找不到這盤對局：可能不是你的對局，或網址打錯了。")
    return redirect("arena:home")


def play(request, game_key):
    module = _module(game_key)
    moved = _opening(request, module)
    if moved is not None:
        return moved
    return _page(request, "arena/play.html", "play_page", {"module": module, "params": {"game": module.key}})


# ---- API ----

@require_GET
def api_models(request, game_key):
    module = _module(game_key)
    return _json(request, "models", {"module": module, "params": {"game": module.key}})


@require_http_methods(["GET", "POST"])
def api_games(request, game_key):
    module = _module(game_key)
    if request.method == "GET":
        return _json(request, "list_games", {"module": module, "params": {"game": module.key}})
    try:
        data = _read_json(request)
        seat = int(data["seat"])
        if seat not in module.seat_names:
            raise ValueError(f"座位必須是 {'、'.join(map(str, module.seat_names))} 其中之一")
        settings = module.clean_settings(data.get("settings") or {})
        mode = data.get("mode") or "ai"
        if mode not in Game.MODES:
            raise ValueError("對手只能是 AI 或真人")
        locked = data.get("locked", False)
        if not isinstance(locked, bool) or (locked and mode != "pvp"):
            raise ValueError("只有真人房間可以上鎖，請指定是否上鎖")
        if mode == "ai" and settings.get("humans"):  # 撲克自選的真人座位只用在真人對戰
            raise ValueError("和 AI 對戰時只有你一位真人；要和朋友一起玩請選真人對戰")
        model, steps = _agent_options(data, module)
    except (ValueError, KeyError, TypeError) as exc:
        return _error(exc)
    params = {"game": module.key, "seat": seat, "settings": settings, "mode": mode, "model": model, "steps": steps}
    return _json(request, "new_game", {"module": module, "locked": locked, "params": params})


@require_GET
def api_game_detail(request, game_key, game_id):
    module = _module(game_key)
    game = _game(request, module, game_id, watch=True)
    return _json(request, "detail", {"module": module, "game": game, "live": request.GET.get("live") == "1",
                                     "params": {"game_id": game.id}})


@operations.retry_deadlock
def _can_resume(game, user):
    return not game.pvp or (game.in_room(user) and
                            (game.owner_id == user.id or game.seat_of(user) is not None))


@require_POST
def api_resume_ai(request, game_key, game_id):
    """重啟後只允許原對局玩家或房主接續指定進度的 AI 回合。"""
    module = _module(game_key)
    game = _game(request, module, game_id, watch=True)
    try:
        if not _can_resume(game, request.user):
            raise ValueError("只有在場玩家或房主能接續對局")
        data = _read_json(request)
        model, steps = _agent_options(data, module)
        expected = int(data["count"])
    except (KeyError, TypeError, ValueError) as exc:
        return _error(exc)
    if expected != len(game.actions) or game.finished:
        return JsonResponse({"resumed": False, "refresh": True})
    active = operations.ai_active(game.pk)
    if not game.started and game.started_at is not None:
        return JsonResponse({"resumed": False, "active": active, "retry_after": min(3, max(1, game.starts_in()))})
    if not game.started:
        return JsonResponse({"resumed": False, "active": active})
    with operations.claim_ai(game.pk) as claimed:
        if not claimed:
            return JsonResponse({"resumed": False, "active": True})
        # 取得執行權前可能已有人完成回合或離開房間。
        game = _game(request, module, game_id, watch=True)
        if game.game_type != module.key or expected != len(game.actions) or game.finished:
            return JsonResponse({"resumed": False, "refresh": True})
        if not _can_resume(game, request.user):
            return _error(ValueError("只有在場玩家或房主能接續對局"))
        if not game.started:
            return JsonResponse({"resumed": False, "active": False,
                                 **({"retry_after": min(3, max(1, game.starts_in()))}
                                    if game.started_at is not None else {})})
        response = _json(request, "resume_ai", {"game": game, "module": module,
                          "params": {"game_id": game.id, "count": expected, "model": model, "steps": steps}})
    if game.pvp and response.status_code == 200:
        realtime.notify(game)
    return response


@require_POST
def api_room_settings(request, game_key, game_id):
    """房主在開始前改房間設定（2026-11-08）：同一個房間、同一組房間密碼，換成新的設定重新開局。
    game_type 換成別的遊戲時（2026-11-15），設定與座位照新遊戲檢查。"""
    module = _module(game_key)
    game = _game(request, module, game_id, watch=True)  # 房主可能在觀戰（2026-11-18）
    try:
        data = _read_json(request)
        target = _module(data.get("game_type") or module.key)
        seat = int(data["seat"])
        if seat not in target.seat_names:
            raise ValueError(f"座位必須是 {'、'.join(map(str, target.seat_names))} 其中之一")
        settings = target.clean_settings(data.get("settings") or {})
    except (ValueError, KeyError, TypeError) as exc:
        return _error(exc)
    response = _json(request, "room_settings", {"module": module, "game": game,
                                                "params": {"game_id": game.id, "seat": seat, "settings": settings,
                                                           "game_type": target.key}})
    if response.status_code == 200:
        realtime.notify(game)  # 觀戰中的人跟著換成新的棋盤
    return response


@require_POST
def api_room_lock(request, game_key, game_id):
    """房主幫房間上鎖或解鎖（2026-11-18）：{"lock": true/false, "password": "..."}，上鎖時密碼空白就隨機產生。
    成功後通知房間裡的人（房間列表與房間頁的鎖頭）。"""
    module = _module(game_key)
    game = _game(request, module, game_id, watch=True)  # 房主可能在觀戰
    try:
        data = _read_json(request)
        password = str(data.get("password") or "")
    except (ValueError, TypeError) as exc:
        return _error(exc)
    response = _json(request, "room_lock", {"module": module, "game": game, "room_password": password,
                                            "params": {"game_id": game.id, "lock": "lock" if data.get("lock") else "unlock"}})
    if response.status_code == 200:
        realtime.notify(game)
    return response


@require_POST
def api_room_start(request, game_key, game_id):
    """房主按「開始」（2026-11-13）：倒數後開始。AI 助理先通知大家顯示倒數，倒數完 AI 的座位才行動，
    所以這個請求至少要等倒數的秒數才回來；其他人的畫面靠 WebSocket 更新。"""
    module = _module(game_key)
    game = _game(request, module, game_id, watch=True)  # 房主可能在觀戰
    try:
        model, steps = _agent_options(_read_json(request), module)
    except (ValueError, KeyError, TypeError) as exc:
        return _error(exc)
    response = _json(request, "start", {"module": module, "game": game,
                                        "params": {"game_id": game.id, "model": model, "steps": steps}})
    if response.status_code == 200:
        realtime.notify(game)  # AI 的座位在倒數後行動了的話，大家看到那幾步
    return response


def _closed(request, module, game, kind):
    """關閉房間（2026-11-13）：交給 AI 助理，成功時通知房間裡的人（朋友、觀戰的人看到房間已關閉）。"""
    result = orchestrator.handle(kind, _with_user(request, {"module": module, "game": game,
                                                             "params": {"game_id": game.id}}))
    realtime.notify(game)
    return result


@require_POST
def api_room_close(request, game_key, game_id):
    """房間頁的「關閉房間」：只有房主、只在按開始之前。"""
    module = _module(game_key)
    game = _game(request, module, game_id, watch=True)  # 房主可能在觀戰
    try:
        data, handled = _closed(request, module, game, "close_room")
    except ValueError as exc:
        return _error(exc)
    return JsonResponse({**data, "handled": handled, "ai_problem": health.current()})


@require_POST
def close_room(request, game_id):
    """首頁、對局紀錄清單上的「關閉房間」（表單送出）；關閉後回到原本的頁面。"""
    game = get_object_or_404(Game.watchable_by(request.user), pk=game_id)
    try:
        _, handled = _closed(request, _module(game.game_type), game, "close_room")
    except ValueError as exc:
        handled = {"notice": str(exc)}
    if handled.get("notice"):
        messages.warning(request, handled["notice"])
    target = request.POST.get("next", "")
    if not url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()}):
        target = reverse("arena:home")
    return redirect(target)


def _room_action(request, game_key, game_id, kind, seat=False):
    """房間大廳的操作（2026-11-15）：換座位、請人離開、轉讓房主、離開房間。觀戰的人也要能坐下、離開，所以用 watch=True；
    player 沒填就是自己。成功後通知房間裡的人（被請出去的人的即時連線會收到 left）。"""
    module = _module(game_key)
    game = _game(request, module, game_id, watch=True)
    try:
        data = _read_json(request)
        params = {"game_id": game.id, "player": str(data.get("player") or display_name(request.user))}
        if seat:
            params["seat"] = int(data.get("seat") or 0)  # 0＝改成觀戰
    except (ValueError, KeyError, TypeError) as exc:
        return _error(exc)
    response = _json(request, kind, {"module": module, "game": game, "params": params})
    if response.status_code == 200:
        realtime.notify(game)
    return response


def _table_request(request, game_key, game_id, kind):
    """撲克開放牌桌（2026-11-16）：table＝上桌／排隊、下桌／觀眾、補 AI；table_deal＝一手結束後補人發牌（房間裡的網頁送）；
    table_end＝房主結束牌局。觀戰的人也要能排隊、送發牌，所以用 watch=True。成功後通知房間裡的人。"""
    module = _module(game_key)
    game = _game(request, module, game_id, watch=True)
    try:
        data = _read_json(request)
        model, steps = _agent_options(data, module)
        params = {"game_id": game.id, "model": model, "steps": steps}
        if kind == "table":
            params.update(op=str(data.get("op", "")), kind=str(data.get("kind") or ""), seat=int(data.get("seat") or 0))
        elif kind == "table_deal":
            params["hand"] = int(data.get("hand", 0))
    except (ValueError, KeyError, TypeError) as exc:
        return _error(exc)
    response = _json(request, kind, {"module": module, "game": game, "params": params})
    if response.status_code == 200:
        realtime.notify(game)
    return response


@require_POST
def api_table(request, game_key, game_id):
    return _table_request(request, game_key, game_id, "table")


@require_POST
def api_table_deal(request, game_key, game_id):
    return _table_request(request, game_key, game_id, "table_deal")


@require_POST
def api_table_end(request, game_key, game_id):
    return _table_request(request, game_key, game_id, "table_end")


@require_POST
def api_room_seat(request, game_key, game_id):
    return _room_action(request, game_key, game_id, "room_seat", seat=True)


@require_POST
def api_room_ai(request, game_key, game_id):
    """房主請 AI 坐空的座位或離座（2026-11-18）：{"seat": N, "on": true/false}。成功後通知房間裡的人。"""
    module = _module(game_key)
    game = _game(request, module, game_id, watch=True)  # 房主可能在觀戰
    try:
        data = _read_json(request)
        params = {"game_id": game.id, "seat": int(data["seat"]), "ai": "add" if data.get("on") else "remove"}
    except (ValueError, KeyError, TypeError) as exc:
        return _error(exc)
    response = _json(request, "room_ai", {"module": module, "game": game, "params": params})
    if response.status_code == 200:
        realtime.notify(game)
    return response


@require_POST
def api_room_kick(request, game_key, game_id):
    return _room_action(request, game_key, game_id, "kick")


@require_POST
def api_room_host(request, game_key, game_id):
    return _room_action(request, game_key, game_id, "transfer_host")


@require_POST
def api_room_leave(request, game_key, game_id):
    return _room_action(request, game_key, game_id, "leave_room")


@require_POST
def api_room_chat(request, game_key, game_id):
    """房間聊天室發言（2026-11-13）：坐在座位上的人與觀戰的人都能說話（看得到這盤就行，watch=True）。"""
    module = _module(game_key)
    game = _game(request, module, game_id, watch=True)
    try:
        text = operations.clean_chat_text(_read_json(request)["text"])  # 空的、太長的不必交給 AI 助理
    except (ValueError, KeyError, TypeError) as exc:
        return _error(exc)
    response = _json(request, "chat", {"module": module, "game": game, "params": {"game_id": game.id, "text": text}})
    if response.status_code == 200:
        realtime.notify_chat(game)
    return response


@require_POST
def api_game_move(request, game_key, game_id):
    """玩家行動：伺服器驗證後存檔，再由 AI 的座位行動，直到又輪到玩家。"""
    module = _module(game_key)
    game = _game(request, module, game_id)
    try:
        if game.finished:
            raise ValueError("這盤棋已經結束")
        data = _read_json(request)
        model, steps = _agent_options(data, module)
        if "count" in data and int(data["count"]) != len(game.actions):
            raise ValueError("局面已更新，請確認最新局面後再行動")
        action = module.normalize(data["action"])
        if action is None:
            raise ValueError(f"行動格式不對：{data['action']}")
    except (ValueError, KeyError, TypeError) as exc:
        return _error(exc)
    with operations.ai_in_flight(game.pk):
        response = _json(request, "move", {"module": module, "game": game,
                                           "params": {"game_id": game.id, "action": action, "model": model, "steps": steps}})
    if game.pvp and response.status_code == 200:
        realtime.notify(game)  # 同一盤的其他真人馬上看到這一步（WebSocket）
    return response


@require_POST
def api_game_end(request, game_key, game_id):
    """對局頁的「結束（不計勝負）」。"""
    module = _module(game_key)
    game = _game(request, module, game_id)
    return _json(request, "end", {"module": module, "game": game, "params": {"game_id": game.id}})


@require_POST
def api_note_narrate(request, game_key, game_id, index):
    """產生 AI 某一步的說明。模型成功改寫後存起來，之後（例如復盤時）直接回傳同一段說明。"""
    module = _module(game_key)
    note = get_object_or_404(AiNote, game=_game(request, module, game_id), index=index)
    try:
        operations.coach_allowed(note.game)
        model = narrator.model_config(_read_json(request).get("model"))["name"]
    except (ValueError, TypeError) as exc:
        return _error(exc)
    return _json(request, "note", {"module": module, "game": note.game, "note": note,
                          "params": {"game_id": note.game_id, "index": index, "model": model}})


@require_GET
def api_game_review(request, game_key, game_id):
    module = _module(game_key)
    game = _game(request, module, game_id)
    try:
        operations.coach_allowed(game)  # 真人對戰進行中不能復盤：先擋下，不必呼叫 AI 助理
    except ValueError as exc:
        return _error(exc)
    from . import review_jobs
    ctx = _with_user(request, {"module": module, "game": game, "params": {"game_id": game.id}})
    if "job" in request.GET:
        return JsonResponse(review_jobs.poll(request.GET["job"], ctx))
    if request.GET.get("background") == "1" and len(game.actions) >= review_jobs.threshold(module.key):
        try:
            token = review_jobs.start(ctx)
        except ValueError as exc:
            return _error(exc)
        return JsonResponse({"status": "queued", "job": token}, status=202)
    return _json(request, "review", {"module": module, "game": game, "params": {"game_id": game.id}})


@require_POST
def api_game_ask(request, game_key, game_id):
    """復盤提問：由 AI 助理決定要查哪些局面與步數（引擎分析），再請語言模型依事實回答。"""
    module = _module(game_key)
    game = _game(request, module, game_id)
    try:
        operations.coach_allowed(game)
        data = _read_json(request)
        question = str(data["question"]).strip()
        at = int(data["at"])
        model = narrator.model_config(data.get("model"))["name"]
        if not question or len(question) > QUESTION_MAX_LENGTH:
            raise ValueError(f"問題必須是 1 到 {QUESTION_MAX_LENGTH} 個字")
        if not 0 <= at <= len(game.actions):
            raise ValueError("局面超出這盤棋的步數")
    except (ValueError, KeyError, TypeError) as exc:
        return _error(exc)
    return _json(request, "ask", {"module": module, "game": game,
                         "params": {"game_id": game.id, "question": question, "at": at, "model": model}})


@require_POST
def api_narrate(request, game_key):
    module = _module(game_key)
    try:
        data = _read_json(request)
        facts = data["facts"]
        model = narrator.model_config(data.get("model"))["name"]
        if facts["kind"] not in narrator.INTROS:
            raise ValueError("未知的說明類型")
        for p in facts["points"]:
            if p["evidence"] not in EVIDENCE_TYPES or not isinstance(p["text"], str):
                raise ValueError("事實格式錯誤")
    except (ValueError, KeyError, TypeError) as exc:
        return _error(exc)
    return _json(request, "narrate", {"module": module, "params": {"facts": facts, "model": model}})
