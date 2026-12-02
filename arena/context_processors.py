"""每一頁的模板都拿得到的資料（config/settings.py 的 TEMPLATES 登記）。"""
from . import operations
from .models import display_name


def viewer_name(request):
    """登入的人在畫面上的名稱（models.display_name，遊客加「（遊客）」）。play.html 的 viewer-name 要和玩家列表的名稱
    一模一樣，app.js 才標得出「你」，所以模板不自己拼 user.profile.name。"""
    user = getattr(request, "user", None)
    return {"viewer_name": display_name(user)} if user is not None and user.is_authenticated else {}


def active_room(request):
    """頂端的「回到房間」（2026-11-13 使用者要求：回到首頁或其他頁面後，要能回到自己開的或加入的房間）。
    只讀資料、不是使用者按的請求，所以不經過 AI 助理（和 request.user 一樣是畫面的一部分）。
    active_room 是最近有動靜的一間，more_rooms 是另外還有幾間。"""
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return {}
    rooms = operations.active_rooms(user)
    return {"active_room": rooms[0] if rooms else None, "more_rooms": max(0, len(rooms) - 1)}


def game_catalog(request):
    """設定視窗（_settings_dialog.html，2026-12-02）用的選項目錄：每個遊戲的我執與開局設定欄位。
    設定存在瀏覽器（prefs.js），這裡只是範本資料，不是新的請求，所以不經過 AI 助理（和 active_room 同性質）。"""
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        return {}
    from . import games
    return {"game_catalog": [
        {"key": module.key, "name": module.name, "seats": [[seat, name] for seat, name in module.seat_choices],
         "fields": [{"name": f["name"], "label": f["label"], "options": [[v, t] for v, t in f["options"]],
                     "default": f.get("default"), "pvp_only": bool(f.get("pvp_only"))} for f in module.settings_fields]}
        for module in games.GAMES.values()]}

