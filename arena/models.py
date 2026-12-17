import logging
import platform
import secrets
import urllib.parse
from datetime import timedelta

from django.conf import settings
from django.db import models
from django.utils import timezone

from .db_retry import retry_deadlock

USER_MODEL = settings.AUTH_USER_MODEL  # Game 有一個欄位叫 settings，類別裡面不能直接用 settings.AUTH_USER_MODEL


class Game(models.Model):
    """一盤對局（任何遊戲）。actions 由伺服器逐步驗證後才寫入，因此一定是合法的紀錄。"""

    game_type = models.CharField(max_length=20)  # 遊戲模組的 key，例如 "gomoku"
    # 開局的人（2026-11-05 加帳號）；空的＝加帳號之前的舊對局，只有管理員（superuser）看得到（使用者決定）
    owner = models.ForeignKey(USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="games")
    # 玩家的座位；五子棋 1＝黑、2＝白。真人對戰時是房主最後坐的座位，房主觀戰時不變（只供參考，認座位用 seat_of）
    human_seat = models.PositiveSmallIntegerField()
    # 真人對戰（2026-11-05，docs/交接.md 4.10）：pvp 時真人的座位在 GamePlayer，對手用房間密碼加入
    MODES = {"ai": "和 AI 對戰", "pvp": "真人對戰"}
    mode = models.CharField(max_length=4, default="ai")
    room_code = models.CharField(max_length=8, blank=True, db_index=True)  # 房間編號（畫面上 2026-11-18 起叫編號）
    # 房間鎖（使用者要求，2026-11-18）：空的＝公開；有值時不在房間裡的人要輸入這個密碼才能加入或觀戰。
    # 房主要把它傳給朋友，所以存原文；只給房主看（game_detail），不放進 summary，也不經過 AI 助理的參數
    room_password = models.CharField(max_length=12, blank=True, default="")
    settings = models.JSONField(default=dict)  # 各遊戲的設定，例如圍棋的棋盤大小
    actions = models.JSONField(default=list)  # 各遊戲記法的字串，例如五子棋 "H8"
    secret = models.JSONField(default=dict, blank=True)  # 只在伺服器的資料（撲克的洗牌種子），絕不送到網頁
    winner = models.PositiveSmallIntegerField(null=True, blank=True)  # 獲勝的座位
    draw = models.BooleanField(default=False)
    # 玩家按「結束（不計勝負）」：對局停在這裡，不算輸贏、不進戰績、不能再下，仍可復盤（使用者要求，2026-10-21）
    ended = models.BooleanField(default=False)
    # 真人對戰的開始時間（使用者要求，2026-11-13）：房主按「開始」時記成「現在＋倒數秒數」，到了這個時間才能下。
    # 空的＝房主還沒按開始；和 AI 的對局不用
    started_at = models.DateTimeField(null=True, blank=True)
    # 撲克開放牌桌（2026-11-16）的隊列：{"queue": [{"token": 成員代號} 或 {"ai": "agent"／"bot"}],
    # "leaving": [這手結束後要下桌的座位]}。誰坐哪裡不在這裡，在 actions 的入座、下桌（重播得出來）
    table = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at"]

    @classmethod
    def visible_to(cls, user):
        """這位使用者看得到的對局：自己和 AI 下的、真人對戰裡坐了一個座位的；沒有擁有者的舊對局只給管理員看。
        真人對戰只看座位，不看房主（2026-11-18 房主可以觀戰）：觀戰中的房主和其他觀戰的人一樣，
        這盤不算他的（不進戰績、不能復盤），房主的操作改用 watchable_by 找對局，再由 operations 檢查是不是房主。"""
        mine = (models.Q(owner=user) & ~models.Q(mode="pvp")) | models.Q(players__user=user)
        if user.is_superuser:
            mine |= models.Q(owner__isnull=True)
        return cls.objects.filter(pk__in=cls.objects.filter(mine).values("pk"))  # 子查詢避免 join 造成重複

    @classmethod
    def watchable_by(cls, user):
        """看得到的對局，再加上用房間密碼進來觀戰的（2026-11-08）。只用在打開對局與即時同步：
        清單、戰績、下棋、AI 教練仍用 visible_to，觀戰的對局不算是自己的。"""
        watching = cls.objects.filter(spectators__user=user).values("pk") if user.is_authenticated else []
        return cls.objects.filter(models.Q(pk__in=cls.visible_to(user).values("pk")) | models.Q(pk__in=watching))

    @property
    def pvp(self):
        return self.mode == "pvp"

    def player_rows(self):
        if "players" in getattr(self, "_prefetched_objects_cache", {}):
            return self.players.all()
        return self.players.select_related("user__profile")

    def human_seats(self):
        """真人坐的座位；其他座位由 AI 行動（真人對戰裡房主請 AI 坐的座位也是，2026-11-18）。"""
        if self.pvp:
            return {p.seat for p in self.players.all() if not p.ai}
        return {self.human_seat}

    def seat_of(self, user):
        """這位使用者坐哪個座位；和 AI 的對局只有一位真人。不在這盤裡時是 None。"""
        if not self.pvp:
            return self.human_seat
        return next((p.seat for p in self.players.all() if p.user_id == user.id), None)

    def in_room(self, user):
        """這位使用者現在在不在這個房間（坐著、觀戰，或開放牌桌上下過桌但還沒離開房間）。
        開放牌桌打過牌後離開房間的人（GamePlayer.left）仍看得到這一盤、能復盤，但不在房間裡。"""
        player = next((p for p in self.players.all() if p.user_id == user.id), None)
        if player is not None:
            return not player.left
        if "spectators" in getattr(self, "_prefetched_objects_cache", {}):
            return any(s.user_id == user.id for s in self.spectators.all())
        return self.spectators.filter(user=user).exists()

    @property
    def waiting(self):
        """真人對戰還有空的真人座位：等對手用房間密碼加入，還不能開始下。"""
        return self.pvp and any(p.user_id is None and not p.ai for p in self.players.all())

    @property
    def started(self):
        """可以開始下了：真人對戰要房主按了「開始」而且倒數結束；和 AI 的對局一開局就算開始。"""
        return not self.pvp or (self.started_at is not None and self.started_at <= timezone.now())

    def starts_in(self):
        """倒數還剩幾秒（網頁照這個倒數，不用自己的時鐘對伺服器的時間）；還沒按開始時是 None。"""
        if self.started_at is None:
            return None
        return round(max(0.0, (self.started_at - timezone.now()).total_seconds()), 2)

    @staticmethod
    def new_room_code():
        """房間密碼：6 個字，不用容易看錯的 0／O、1／I／L。"""
        letters = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
        while True:
            code = "".join(secrets.choice(letters) for _ in range(6))
            if not Game.objects.filter(room_code=code).exists():
                return code

    @property
    def finished(self):
        return bool(self.winner or self.draw or self.ended)

    def next_round_id(self):
        """同一個房間的下一盤（使用者要求，2026-11-15：打完回到房間）。房間＝房間密碼相同的一串對局，
        每一盤打完由 operations._open_next_round 用同一組密碼開下一盤。沒有下一盤時是 None。"""
        if not self.pvp or not self.room_code:
            return None
        return (Game.objects.filter(mode="pvp", room_code=self.room_code, id__gt=self.id).order_by("id")
                .values_list("id", flat=True).first())

    def current_round(self):
        """同一個房間現在的那一盤（最新開的，可能已經換了遊戲）：{"id", "game_type"}；這一盤就是最新的時是 None。
        房間頁的網址停在打完的那一盤時（打完到回到房間之間重新整理、上一頁），網頁據此回到房間現在的那一盤，
        而不是把打完的那盤當成復盤打開（2026-11-16 使用者回報：AI 教練出現在房間裡）。"""
        if not self.pvp or not self.room_code:
            return None
        return (Game.objects.filter(mode="pvp", room_code=self.room_code, id__gt=self.id).order_by("-id")
                .values("id", "game_type").first())

    @retry_deadlock
    def summary(self):
        data = {"id": self.id, "version": self.updated_at.isoformat(timespec="microseconds"),
                "game_type": self.game_type, "human_seat": self.human_seat, "mode": self.mode,
                "settings": self.settings, "winner": self.winner, "draw": self.draw, "ended": self.ended,
                "action_count": len(self.actions), "created_at": self.created_at.isoformat()}
        if self.pvp:
            # 畫面上的名字都是使用者名稱，不是登入用的帳號（2026-11-20）
            data["players"] = {p.seat: display_name(p.user) if p.user else None
                               for p in self.player_rows()}
            data["ai_seats"] = [p.seat for p in self.players.all() if p.ai]  # 房主請 AI 坐的座位（2026-11-18）
            # 房主的使用者名稱：房主可能在觀戰（2026-11-18），網頁不能再用 human_seat 認房主
            data["owner"] = display_name(self.owner) if self.owner else None
            # 房間的玩家列表也列出觀戰的人（2026-11-13 使用者要求「房間內要有玩家列表」），依進來的先後
            spectators = getattr(self, "_prefetched_objects_cache", {}).get("spectators")
            if spectators is None:
                spectators = self.spectators.select_related("user__profile").order_by("joined_at", "id")
            data["spectators"] = [display_name(s.user) for s in spectators]
            data["waiting"] = self.waiting
            # 開始前都顯示（2026-11-15）：座位坐滿了，別人還是可以用密碼進來觀戰、等下一盤
            data["room_code"] = self.room_code if self.started_at is None and not self.ended else ""
            data["next_round"] = self.next_round_id() if self.finished else None
            data["current_round"] = self.current_round() if self.finished else None
            data["starts_in"] = self.starts_in()
            data["closed"] = self.ended and self.started_at is None  # 房主在開始前關閉了房間（2026-11-13）
            data["locked"] = bool(self.room_password)  # 房間上鎖了（密碼本身只給房主，見 operations.game_detail）
            if self.settings.get("table"):  # 撲克開放牌桌：隊列、這手結束要下桌的座位、已經離開房間的成員
                data["table"] = {"owner": display_name(self.owner) if self.owner else None,
                                 "queue": self.table.get("queue", []), "leaving": self.table.get("leaving", []),
                                 "away": [p.seat for p in self.players.all() if p.left]}
        return data


class GamePlayer(models.Model):
    """真人對戰的一個真人座位。user 是空的＝還在等人用房間密碼加入（2026-11-05）。"""

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="players")
    # 座位號碼；撲克開放牌桌（2026-11-16）是成員代號（holdem.rules.MEMBER＋帳號編號），所以不是 SmallInteger
    seat = models.PositiveIntegerField()
    user = models.ForeignKey(USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="seats")
    joined_at = models.DateTimeField(null=True, blank=True)
    left = models.BooleanField(default=False)  # 開放牌桌：打過牌後離開了房間（紀錄留著給他復盤）
    # 房主請 AI 坐這個座位（使用者要求，2026-11-18「5個遊戲都可以讓ai進來」）：不算真人座位，輪到時由 AI 行動；user 一定是空的
    ai = models.BooleanField(default=False)

    class Meta:
        ordering = ["seat"]
        constraints = [models.UniqueConstraint(fields=["game", "seat"], name="unique_arena_player_seat")]


class GameSpectator(models.Model):
    """真人對戰的觀戰者（使用者要求，2026-11-08）：有房間密碼或邀請連結的人按「觀戰」就記一筆。
    沒有座位：畫面只有所有人都看得到的資訊（撲克的底牌要攤牌才看得到），不能下棋，也不能用 AI 教練。"""

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="spectators")
    user = models.ForeignKey(USER_MODEL, on_delete=models.CASCADE, related_name="watching")
    joined_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["game", "user"], name="unique_arena_spectator")]


class ChatMessage(models.Model):
    """真人對戰房間的聊天訊息（使用者要求，2026-11-13）。對局結束後留著，打開這盤還看得到，但不能再發言。
    房主按「開始」之前，玩家和觀戰的人在同一個聊天室（lobby）；按了之後玩家留在 players，
    觀戰的人換到 spectators，兩邊互相看不到，觀戰的人就不能在聊天室替其中一方出主意。"""

    ROOMS = {"lobby": "開始前", "players": "玩家", "spectators": "觀戰者"}
    MAX_LENGTH = 200
    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="chat")
    user = models.ForeignKey(USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    name = models.CharField(max_length=150)  # 發言當時的使用者名稱（遊客升級改名後，舊訊息仍照原本的名稱）
    room = models.CharField(max_length=10)
    text = models.CharField(max_length=MAX_LENGTH)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]

    def to_dict(self, user):
        return {"id": self.id, "name": self.name, "room": self.room, "text": self.text,
                # 帶時區的 ISO 時間，網頁換成看的人所在的時區（伺服器的 TIME_ZONE 是 UTC；2026-11-22 原本直接送「時:分」，差 8 小時）
                "mine": self.user_id == user.id, "at": self.created_at.isoformat()}


class AiNote(models.Model):
    """AI 某一步的思路事實與說明，復盤時可以回看。

    獨立成一張表：背景產生說明時只更新這一列，不會蓋掉同時間剛寫入的行動。
    """

    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="ai_notes")
    index = models.PositiveIntegerField()  # 這一步在 Game.actions 中的位置，從 0 起算
    seat = models.PositiveSmallIntegerField()  # 哪一個座位的 AI；撲克有多位 AI 時用來區分
    facts = models.JSONField()
    narration = models.JSONField(null=True, blank=True)  # Agent 的查證過程，或語言模型成功改寫後的說明

    class Meta:
        ordering = ["index"]
        constraints = [models.UniqueConstraint(fields=["game", "index"], name="unique_arena_note_per_action")]

    def to_dict(self):
        return {"index": self.index, "seat": self.seat, "facts": self.facts, "narration": self.narration}


class ModelRun(models.Model):
    """每用一次語言模型就記一筆：哪個模型、哪台伺服器、花多久、有沒有成功（使用者要求，2026-10-19）。
    manage.py model_report 依這張表整理各模型的差異。

    Agent 每一手（含改由引擎代下的）、AI 思路說明、問題說明、整體評論、提問、測速都記；
    不需要模型的步驟（第一手、唯一合法步、撲克的風格機器人）不記。對局刪掉後紀錄仍保留，統計不會變。
    """

    KINDS = {"agent": "Agent 下棋", "benchmark": "測速", "ai_move": "AI 思路說明", "review": "問題說明",
             "overall": "整體評論", "ask": "提問", "opponent": "對手觀察",
             # 查證的對照實驗（manage.py verify_ablation，2026-11-27）：同一批局面，三種工具條件
             "ablation_full": "對照實驗：完整查證", "ablation_none": "對照實驗：不查證",
             "ablation_candidates": "對照實驗：只看候選",
             # AI 助理處理的使用者請求（arena/orchestrator.py，2026-10-28）
             "req_home": "請求：首頁", "req_history": "請求：對局紀錄", "req_guide": "請求：怎麼玩",
             "req_play_page": "請求：對局頁", "req_end_form": "請求：清單結束對局", "req_models": "請求：模型清單",
             "req_list_games": "請求：對局清單", "req_detail": "請求：打開對局", "req_end": "請求：結束對局",
             "req_review": "請求：復盤", "req_note": "請求：AI 思路說明", "req_narrate": "請求：說明",
             "req_resume_ai": "請求：接續 AI 回合",
             "req_new_game": "請求：新對局", "req_move": "請求：下棋", "req_ask": "請求：提問",
             "req_join_page": "請求：加入對戰頁", "req_join": "請求：加入對戰",  # 真人對戰（2026-11-05）
             # 房間大廳（2026-11-15）
             "req_room_seat": "請求：換座位", "req_kick": "請求：請人離開房間", "req_transfer_host": "請求：轉讓房主",
             "req_leave_room": "請求：離開房間", "req_table": "請求：撲克牌桌操作", "req_table_deal": "請求：撲克補人發牌",
             "req_table_end": "請求：結束撲克牌局"}
    # ok：模型完成了（Agent 自己決定、說明通過檢查）；fallback：模型有回應但沒完成（次數內沒決定、說明沒通過檢查）；
    # error：呼叫不到模型（連不上、逾時、伺服器暫停呼叫、HTTP 錯誤）。error 反映的是伺服器，不算進模型的成功率與秒數。
    OUTCOMES = {"ok": "成功", "fallback": "沒完成", "error": "呼叫失敗"}

    created_at = models.DateTimeField(default=timezone.now)  # 匯入的舊紀錄只知道是哪一盤，用對局的開始時間
    kind = models.CharField(max_length=20)  # KINDS 的 key
    game_type = models.CharField(max_length=20)
    game = models.ForeignKey(Game, null=True, blank=True, on_delete=models.SET_NULL, related_name="model_runs")
    index = models.PositiveIntegerField(null=True, blank=True)  # Agent：第幾步（從 0 起算）；提問：問的是第幾步之後
    model = models.CharField(max_length=100)
    server = models.CharField(max_length=100, blank=True)  # Ollama 伺服器的主機；空的＝加這張表之前匯入的舊紀錄，不明
    machine = models.CharField(max_length=100, blank=True)  # 跑網站的電腦：Agent 工具的引擎在這台算，本機 Ollama 也在這台
    seconds = models.FloatField()  # 總秒數；Agent 是到它做出決定或放棄為止，含引擎工具的時間，不含引擎代下
    model_seconds = models.FloatField(null=True, blank=True)  # 其中等模型回應的秒數
    calls = models.PositiveSmallIntegerField(null=True, blank=True)  # 呼叫模型幾次
    steps = models.PositiveSmallIntegerField(null=True, blank=True)  # Agent 的查證次數上限（玩家設定）
    rejected = models.PositiveSmallIntegerField(null=True, blank=True)  # Agent 想下卻被退回的次數
    outcome = models.CharField(max_length=10)  # OUTCOMES 的 key
    problem = models.TextField(blank=True)  # 沒成功的原因

    @classmethod
    def record(cls, kind, game_type, run, game=None, index=None):
        """存一筆紀錄。run 是 agent.agent_move 回傳的 run，或欄位相同的 dict（model、seconds、outcome…）。
        同時寫進運行紀錄（config/settings.py 的 LOGGING），沒成功的用 WARNING。"""
        where = f"{game_type}" + (f" 第 {game.pk} 盤" if game else "") + (f" 第 {index + 1} 步" if index is not None else "")
        logging.getLogger(__name__).log(
            logging.INFO if run["outcome"] == "ok" else logging.WARNING,
            "%s（%s）：%s，%.1f 秒，模型 %s，呼叫 %s 次，被退回 %s 次%s", cls.KINDS.get(kind, kind), where,
            cls.OUTCOMES.get(run["outcome"], run["outcome"]), run["seconds"], run["model"], run.get("calls"),
            run.get("rejected"), f"；原因：{run['problem']}" if run.get("problem") else "")
        return cls.objects.create(kind=kind, game_type=game_type, game=game, index=index,
                                  server=urllib.parse.urlsplit(settings.OLLAMA_URL).hostname or "",
                                  machine=platform.node(), **run)


class LoginRecord(models.Model):
    """每次登入一筆：誰、從哪個 IP、用什麼瀏覽器（使用者要求，2026-11-05：管理員後台要看得到登入 IP）。"""

    user = models.ForeignKey(USER_MODEL, on_delete=models.CASCADE, related_name="login_records")
    ip = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = verbose_name_plural = "登入紀錄"


class Presence(models.Model):
    """每個瀏覽器（session）最後一次在網站上活動的時間（使用者要求，2026-11-05：後台要看得到目前有誰在瀏覽）。
    arena.accounts.PresenceMiddleware 寫入；ONLINE 之內有活動的算「目前在線」。沒登入的訪客 user 是空的。"""

    ONLINE = timedelta(minutes=5)

    session_key = models.CharField(max_length=40, unique=True)
    user = models.ForeignKey(USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="presences")
    ip = models.GenericIPAddressField(null=True, blank=True)
    path = models.CharField(max_length=200, blank=True)
    user_agent = models.CharField(max_length=300, blank=True)
    first_seen = models.DateTimeField(default=timezone.now)
    last_seen = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-last_seen"]
        verbose_name = verbose_name_plural = "瀏覽中的訪客"

    @classmethod
    def online(cls):
        return cls.objects.filter(last_seen__gte=timezone.now() - cls.ONLINE)


class Profile(models.Model):
    """帳號的使用者名稱（2026-11-20 使用者要求「帳號類別要有三個：使用者名稱、帳號、密碼」）。
    - 帳號＝User.username，只用來登入；使用者名稱＝name，畫面上、房間玩家列表、聊天、房間列表都顯示這個。
      分開之後，別人看得到你的名稱，卻不知道你登入用的帳號。
    - 名稱不能和別人重複（使用者決定）：房間的換座位、請人離開、轉讓房主用名稱找人（operations._member），
      也不會有人取一樣的名稱冒充別人。
    - 每個帳號都有一筆：accounts.create_profile 在建立帳號時自動建立（預設＝帳號），舊帳號由 migration 0013 補上。"""

    user = models.OneToOneField(USER_MODEL, on_delete=models.CASCADE, related_name="profile")
    name = models.CharField("使用者名稱", max_length=150, unique=True)

    class Meta:
        verbose_name = verbose_name_plural = "使用者名稱"

    def __str__(self):
        return self.name


GUEST_MARK = "（遊客）"  # 遊客自己取的名稱後面加這個（使用者決定，2026-11-27），別人看得出是沒有密碼的暫時帳號


def display_name(user):
    """畫面上顯示的使用者名稱。沒有 Profile 的帳號（不經過 save 建立的，例如 bulk_create）退回帳號。
    遊客（沒有可用密碼，accounts.is_guest）的名稱後面加「（遊客）」；舊遊客的名稱本來就是「遊客-XXXXXX」，不再加。
    升級成正式帳號後就不加。註冊、升級、遊客取名都不能用「（遊客）」結尾（accounts.check_name），所以不會和別人顯示得一樣。"""
    try:
        name = user.profile.name
    except Profile.DoesNotExist:
        name = user.username
    if not user.has_usable_password() and not name.startswith("遊客-"):
        name += GUEST_MARK
    return name
