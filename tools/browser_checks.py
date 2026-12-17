"""執行 python manage.py test tools.browser_checks，需 Node、Playwright 和 Chromium。

用 Django 測試資料庫產生實際的頁面、局面和認輸結果，讓無頭瀏覽器重播。
不啟動網站、外網通道或真實模型。瀏覽器測試不列入一般 Python 測試套件。
"""
import json
import subprocess
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from arena import games, operations, orchestrator


class BrowserChecks(TestCase):
    @patch.object(orchestrator, "_chat", side_effect=OSError("offline"))
    def test_game_controls(self, _chat):
        host = User.objects.create_user("host")
        guest = User.objects.create_user("guest")
        self.client.force_login(host)
        fixtures = {}
        for key in ("gomoku", "weiqi", "chess", "xiangqi"):
            module = games.get(key)
            game, _ = operations.start_game(module, 1, module.clean_settings({}), host, "pvp")
            lobby = operations.game_detail(module, game, 1, host)
            operations.join_game(game.room_code, guest)
            game.refresh_from_db()
            joined = operations.game_detail(module, game, 1, host)
            game.started_at = timezone.now() - timedelta(seconds=10)
            game.save(update_fields=["started_at"])
            url = f"/api/{key}/games/{game.pk}/"
            detail = self.client.get(url).json()
            response = self.client.post(url + "move/", {"action": "resign"}, content_type="application/json")
            self.assertEqual(response.status_code, 200)
            result = response.json()
            self.assertEqual(result["winner"], 2)
            self.assertTrue(result["next_round"])
            fixtures[key] = dict(lobby=lobby, joined=joined, detail=detail, result=result)

        for key, module in games.GAMES.items():
            fixtures.setdefault(key, {})["html"] = self.client.get(f"/{key}/").content.decode()
        poker = games.get("holdem")
        config = poker.clean_settings({"players": 6})
        # 固定發牌順序，讓 1 號位先行動，能測跟注、加注和棄牌。
        table = poker.new_state({**config, "secret": {"seed": 1}})
        self.assertEqual(poker.to_move(table), 1)
        fixtures["holdem"]["frame"] = poker.frame(table, 1)
        fixtures["holdem"]["moves"] = {
            action: poker.frame(poker.apply(table, action), 1)
            for action in ("call", "raise 40", "fold", "allin")
        }
        subprocess.run(["node", str(Path(__file__).with_suffix(".js"))], cwd=settings.BASE_DIR,
                       input=json.dumps(fixtures), encoding="utf-8", check=True, timeout=100)
