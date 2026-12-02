import json
import random
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings

from arena.tests import AdminClient
from arena import agent
from arena import tests as arena_tests
from arena.base import CONDITIONAL
from arena.models import AiNote, Game

from . import cards
from .module import EQUITY_FILE, MODULE, STYLES, HoldemModule
from .rules import HUMAN, MEMBER, Table


def settings_for(players=2, stack=1000, seed=1, ai_mode="agent_bots"):
    return {"players": players, "ai_mode": ai_mode, "stack": stack, "sb": 10, "bb": 20, "secret": {"seed": seed}}


def find_seed(players, test, limit=3000):
    """找一個第一手牌符合條件的種子（牌序由種子決定，測試要的牌型用找的，不改內部狀態）。"""
    for seed in range(limit):
        t = MODULE.new_state(settings_for(players, seed=seed))
        if test(t):
            return seed, t
    raise AssertionError("找不到符合條件的種子")


def fake_chat(*replies):
    queue = list(replies)

    def chat(messages, config, tools):
        return {"content": "", "tool_calls": [{"function": {"name": n, "arguments": a}} for n, a in queue.pop(0)]}
    return chat


class CardTests(SimpleTestCase):
    # 還沒表態的對手不一定留下來（2026-12-01）：equity_vs 的 stay 是每位對手留下來的機率

    def test_equity_with_everyone_staying_is_unchanged(self):
        # stay 全部 1.0 要和原本完全一樣，否則所有舊的分析數字都會變
        hole, r = ["As", "Ad"], cards.limit_range({"As", "Ad"}, 0.5)
        a = cards.equity_vs(hole, [], [r, r], 300, random.Random(5))
        b = cards.equity_vs(hole, [], [r, r], 300, random.Random(5), stay=[1.0, 1.0])
        self.assertEqual(a, b)

    def test_an_opponent_who_never_stays_does_not_lower_equity(self):
        # 一定會棄牌的對手不能把勝率拉低
        hole, r = ["7c", "2d"], cards.limit_range({"7c", "2d"}, 0.5)
        alone = cards.equity_vs(hole, [], [r], 400, random.Random(9))
        with_ghost = cards.equity_vs(hole, [], [r, r], 400, random.Random(9), stay=[1.0, 0.0])
        self.assertAlmostEqual(alone, with_ghost, delta=0.05)

    def test_nobody_staying_means_you_win(self):
        r = cards.limit_range({"7c", "2d"}, 0.5)
        self.assertEqual(cards.equity_vs(["7c", "2d"], [], [r, r], 50, random.Random(1), stay=[0.0, 0.0]), 1.0)

    def test_hand_categories_rank_in_order(self):
        hands = [
            "As Kd 9c 7h 4s 3d 2c",  # 高牌
            "As Ad 9c 7h 4s 3d 2c",  # 一對
            "As Ad 9c 9h 4s 3d 2c",  # 兩對
            "As Ad Ac 7h 4s 3d 2c",  # 三條
            "5s 4d 3c 2h As Kd 9c",  # 順子（A2345，最小的順子）
            "Ks Qs 9s 7s 2s 3d 4c",  # 同花
            "As Ad Ac 7h 7s 3d 2c",  # 葫蘆
            "As Ad Ac Ah 4s 3d 2c",  # 四條
            "5h 4h 3h 2h Ah Kd 9c",  # 同花順
        ]
        ranks = [cards.evaluate(h.split()) for h in hands]
        self.assertEqual([r[0] for r in ranks], list(range(9)))
        self.assertEqual(ranks, sorted(ranks))

    def test_short_boards_can_be_evaluated(self):
        # 推估對手範圍時會看公共牌本身（3–4 張）的牌型；兩對或四條的公共牌沒有踢腳，曾讓伺服器出錯（2026-10-11）
        ev = lambda h: cards.evaluate(h.split())
        self.assertEqual(ev("7c 3d 7s 3c"), (2, 7, 3, 0))
        self.assertEqual(ev("9c 9d 9s 9h"), (7, 9, 0))
        self.assertEqual(ev("Kc Kd Ks")[0], 3)
        from .module import fits
        self.assertTrue(fits("bet", ["Ah", "7d"], ["7c", "3d", "7s", "3c"]))  # 葫蘆，牌力來自底牌
        self.assertFalse(fits("bet", ["Qh", "Jd"], ["7c", "3d", "7s", "3c"]))  # 只有公共牌的兩對

    def test_kickers_and_wheel(self):
        ev = lambda h: cards.evaluate(h.split())
        self.assertLess(ev("5s 4d 3c 2h As Kd 9c"), ev("6s 5d 4c 3h 2s Kd 9c"))  # A2345 < 23456
        self.assertGreater(ev("As Ad Kc 7h 4s 3d 2c"), ev("Ah Ac Qc 7d 4h 3s 2d"))  # 同一對比踢腳
        self.assertEqual(ev("As Ad Kc 7h 4s 3d 2c"), ev("Ah Ac Kd 7c 4h 3s 2d"))  # 花色不影響大小
        self.assertEqual(cards.describe(ev("As Ad Ac 7h 7s 3d 2c")), "葫蘆（A 帶 7）")

    def test_aces_against_kings_is_about_82_percent(self):
        # 牌型判斷錯了，所有勝率與復盤都會錯；AA 對 KK 是公認的約 82%
        rng = random.Random(3)
        deck = [c for c in cards.DECK if c not in ("As", "Ah", "Kc", "Kd")]
        wins = 0.0
        for _ in range(4000):
            board = rng.sample(deck, 5)
            a, k = cards.evaluate(["As", "Ah"] + board), cards.evaluate(["Kc", "Kd"] + board)
            wins += 1 if a > k else 0.5 if a == k else 0
        self.assertAlmostEqual(wins / 4000, 0.82, delta=0.02)

    def test_equity_depends_on_the_assumed_range(self):
        # 勝率是「在假設下」的結果：對手範圍越緊，同一手牌的勝率越低，所以假設一定要列出來
        loose = cards.equity(["As", "Kd"], [], [1.0], 3000, random.Random(1))
        tight = cards.equity(["As", "Kd"], [], [0.05], 3000, random.Random(1))
        self.assertAlmostEqual(cards.equity(["As", "Ah"], [], [1.0], 4000, random.Random(2)), 0.85, delta=0.02)
        self.assertGreater(loose, tight + 0.1)


class RuleTests(SimpleTestCase):
    def test_heads_up_button_posts_small_blind_and_acts_first_only_preflop(self):
        t = Table(2, 1000, 10, 20, 4)
        other = 3 - t.button
        self.assertEqual((t.sb_seat, t.bb_seat, t.to_act), (t.button, other, t.button))
        t.apply("call")
        t.apply("check")
        self.assertEqual((len(t.board), t.to_act), (3, other))

    def test_minimum_raise_and_stack_cap(self):
        t = Table(3, 1000, 10, 20, 4)
        self.assertEqual(t.legal()["raise"], (40, 1000))
        for bad in ("raise 30", "raise 1001"):
            with self.assertRaisesRegex(ValueError, "40 到 1000"):
                t.copy().apply(bad)

    def test_short_all_in_does_not_reopen_raising(self):
        # 不足額的全下只讓已行動的人補齊，不能再加注（否則籌碼少的人可以替別人重開下注）
        t = Table(3, 1000, 10, 20, 4)
        first, second, third = t.to_act, t.next_seat(t.to_act, t.seats), None
        third = t.next_seat(second, t.seats)
        t.stacks[third] = 130  # 已下大盲 20，全下總共 150：只比 100 多 50，不到最小加注 80
        t.apply("raise 100")
        t.apply("call")
        t.apply("allin")
        self.assertEqual((t.to_act, t.current), (first, 150))
        legal = t.legal()
        self.assertEqual((legal["call"], legal["raise"], legal["allin"]), (True, None, False))
        with self.assertRaises(ValueError):
            t.copy().apply("raise 300")

    def test_side_pots_follow_each_players_contribution(self):
        t = Table(3, 1000, 10, 20, 4)
        t.total = {1: 100, 2: 300, 3: 300}
        t.folded = set()
        self.assertEqual(t.side_pots(), [(300, [1, 2, 3]), (400, [2, 3])])
        t.folded = {3}  # 棄牌的人投入的籌碼還在池裡，但不能贏
        self.assertEqual(t.side_pots(), [(300, [1, 2]), (400, [2])])

    def test_short_stack_can_only_win_the_main_pot(self):
        t = Table(3, 1000, 10, 20, 4)
        t.hole = {1: ["As", "Ah"], 2: ["Ks", "Kh"], 3: ["7c", "2d"]}
        t.board = ["Ad", "Kd", "9c", "5h", "3s"]
        t.total, t.stacks, t.folded = {1: 100, 2: 300, 3: 300}, {1: 0, 2: 0, 3: 0}, set()
        t._showdown()
        self.assertEqual(t.winnings, {1: 300, 2: 400})
        self.assertIn("玩家（1 號位）以三條 A 贏得 300", t.hand_result)

    def test_split_pot_gives_the_odd_chip_left_of_the_button(self):
        t = Table(3, 1000, 10, 20, 4)
        t.button = 3
        t.hole = {1: ["2c", "3d"], 2: ["2d", "3c"], 3: ["7c", "8d"]}
        t.board = ["As", "Ks", "Qh", "Jd", "Tc"]  # 公共牌就是順子，三人平分
        # 棄牌的 3 號位投了 1，底池 201 除不盡（原本寫成 1 號位多投 1，那 1 是沒人跟到的退回，不是零頭）
        t.total, t.stacks, t.folded = {1: 100, 2: 100, 3: 1}, {1: 0, 2: 0, 3: 0}, {3}
        t._showdown()
        self.assertEqual(t.winnings, {1: 101, 2: 100})

    def test_chips_nobody_called_are_returned_not_won(self):
        # 2026-11-22 例行檢查、使用者決定寫成「退回」：玩家 All in 2050，對手最多只跟到 2000，
        # 多出的 50 沒人跟、退回給他，原本卻寫「玩家（1 號位）以一對 K 贏得 50」，輸了的人看起來像贏了一部分，
        # 「贏得」標籤和贏下手數的統計也把這手算成他贏。籌碼照樣回到他身上，分池的計算不變
        t = Table(3, 1000, 10, 20, 4)
        t.hole = {1: ["Jc", "8h"], 2: ["Tc", "Kc"], 3: ["7c", "2d"]}
        t.board = ["4c", "9d", "Qd", "Kd", "Ks"]
        t.total, t.stacks, t.folded = {1: 2050, 2: 2000, 3: 20}, {1: 0, 2: 0, 3: 980}, {3}
        t._showdown()
        self.assertEqual(t.winnings, {2: 4020})  # 1 號位沒有贏
        self.assertEqual(t.stacks, {1: 50, 2: 4020, 3: 980})
        self.assertIn("2 號位以三條 K 贏得 4020", t.hand_result)
        self.assertIn("沒人跟注的 50 退回給玩家（1 號位）", t.hand_result)
        self.assertNotIn("玩家（1 號位）以", t.hand_result)

    def test_two_to_sixteen_players_and_a_full_table_plays_out(self):
        # 使用者要求 2 到 16 人（含玩家，2026-12-01 從 10 人放寬）；16 人桌要發得出 32 張不重複的底牌，打到攤牌籌碼不能多也不能少
        for bad in (1, 17):
            with self.assertRaisesRegex(ValueError, "2 到 16 人"):
                MODULE.clean_settings({"players": bad})
        t = MODULE.new_state(settings_for(16, seed=3))
        dealt = [c for hole in t.hole.values() for c in hole]
        self.assertEqual((len(set(dealt)), len(t.roles)), (32, 16))
        while not t.hand_over:
            t = MODULE.apply(t, "check" if t.legal()["check"] else "call")
        self.assertEqual(len(set(dealt + t.board)), 37)
        self.assertEqual(sum(t.stacks.values()), 16 * 1000)

    def test_leaving_between_hands_takes_the_current_chips(self):
        # 使用者要求可以離場：帶走目前的籌碼、牌局結束，之後不能再有任何行動
        t = Table(2, 1000, 10, 20, 4)
        t.apply("fold")  # 先行動的人棄牌，這手牌結束
        chips = t.stacks[HUMAN]
        t.apply("leave")
        winner, text = t.result()
        self.assertIn(f"帶走 {chips} 籌碼（起始 1000，", text)
        self.assertEqual(winner, HUMAN if chips > 1000 else 3 - HUMAN)
        with self.assertRaisesRegex(ValueError, "已經離場"):
            t.copy().apply("deal")

    def test_leaving_mid_hand_folds_and_forfeits_chips_already_bet(self):
        seed = next(s for s in range(100) if Table(3, 1000, 10, 20, s).to_act != HUMAN
                    and Table(3, 1000, 10, 20, s).bb_seat == HUMAN)
        t = Table(3, 1000, 10, 20, seed)
        with self.assertRaisesRegex(ValueError, "輪到你"):
            t.copy().apply("leave")  # 還沒輪到玩家
        while t.to_act != HUMAN:
            t.apply("call")
        t.apply("leave")
        self.assertIn("帶走 980 籌碼（起始 1000，輸 20）", t.result()[1])  # 大盲 20 留在底池

    def test_session_ends_when_the_player_busts(self):
        t = MODULE.new_state(settings_for(3))
        t.hand_over, t.stacks = True, {1: 0, 2: 1700, 3: 1300}
        self.assertEqual(MODULE.outcome(t), (2, False))


class TableSizeTests(SimpleTestCase):
    """依人數的入池經驗值（2026-12-01）：人越少該玩越多牌。引擎範圍、機器人、整體評論共用這一份。"""

    def test_vpip_is_the_midpoint_and_falls_as_the_table_grows(self):
        from .module import table_factor, vpip
        self.assertAlmostEqual(vpip(2), 0.65)
        self.assertAlmostEqual(vpip(6), 0.26)
        self.assertAlmostEqual(vpip(16), 0.14)
        self.assertAlmostEqual(vpip(8), (0.26 + 0.20) / 2)  # 中間的人數線性內插
        rates = [vpip(n) for n in range(2, 17)]
        self.assertEqual(rates, sorted(rates, reverse=True))
        self.assertAlmostEqual(table_factor(6), 1.0)

    def test_overall_comment_works_above_ten_players(self):
        # 原本的查表只到 10 人，11 人以上會找不到而出錯
        players, low, high, verdict = MODULE._vpip_verdict({"players": 12}, 0.5)
        self.assertEqual((players, low, high, verdict), (12, 0.10, 0.18, "loose"))


def first_in_rate(players, decide, hands=40):
    """每手牌第一個行動的人主動入池（不是棄牌或過牌）的比例。"""
    entered = 0
    for seed in range(hands):
        t = MODULE.new_state(settings_for(players, seed=seed))
        entered += decide(t, t.to_act) not in ("fold", "check")
    return entered / hands


class TableSizeStrategyTests(SimpleTestCase):
    """AI 要適應 2–16 人（使用者要求，2026-12-01）：改前引擎在 4–16 人都只玩約 13%、兩人對打每手都跟，
    機器人完全不看人數。人越少該玩越多牌，人越多越少。"""
    SIZES = (2, 4, 6, 10, 16)

    def check(self, rates):
        from .module import VPIP_RANGES
        self.assertGreater(rates[2], rates[4], rates)
        self.assertGreater(rates[4], rates[6], rates)
        self.assertGreaterEqual(rates[6] + 0.05, rates[10], rates)
        self.assertGreaterEqual(rates[10] + 0.05, rates[16], rates)
        for n in self.SIZES:
            low, high = next((lo, hi) for m, lo, hi in VPIP_RANGES if n <= m)
            self.assertTrue(0.5 * low <= rates[n] <= 1.5 * high, (n, rates))

    def test_engine_plays_more_hands_at_short_tables(self):
        # 量法是整桌平均（每個位置第一次決定時有沒有入池），和經驗範圍、整體評論檢查玩家的方式一樣。
        # 設計文件原本寫「只量每手第一個行動的人」，那是最早行動、最該緊的位置，16 人桌 40 手常常一次都不會入池（2026-12-01 改）
        hands = {2: 80, 4: 30, 6: 20, 10: 12, 16: 10}
        rates = {}
        for n in self.SIZES:
            entered = decided = 0
            for seed in range(hands[n]):
                t, seen = MODULE.new_state(settings_for(n, seed=500 + seed)), set()
                while t.street == 0 and not t.hand_over:
                    seat, action = t.to_act, MODULE.engine_move(t)["action"]
                    if seat not in seen:
                        seen.add(seat)
                        decided += 1
                        entered += action not in ("fold", "check")
                    t = MODULE.apply(t, action)
            rates[n] = entered / decided
        self.check(rates)

    def test_style_bots_adjust_to_the_table_size(self):
        def tag(t, seat):
            t.roles[seat] = "tag"
            return MODULE._bot(t, seat)["action"]
        self.check({n: first_in_rate(n, tag) for n in self.SIZES})

    def test_the_new_assumption_is_listed_as_conditional(self):
        t = MODULE.new_state(settings_for(16, seed=2))
        points = MODULE._assumption_points(t, t.to_act, MODULE.analysis(t, t.to_act))
        text = " ".join(p for kind, p in points if kind == CONDITIONAL)
        self.assertIn("16 人桌", text)
        self.assertIn("留下來", text)

    def test_analysis_is_not_shared_between_table_sizes(self):
        # 分析的快取原本只用種子、行動和座位當索引：同一個種子的 2 人桌和 4 人桌會拿到彼此的結果，
        # 引擎甚至回傳不能過牌時的「過牌」（2026-12-01 量入池率時發現）
        seed = next(s for s in range(200) if MODULE.new_state(settings_for(2, seed=s)).to_act
                    == MODULE.new_state(settings_for(4, seed=s)).to_act)
        two, four = MODULE.new_state(settings_for(2, seed=seed)), MODULE.new_state(settings_for(4, seed=seed))
        MODULE._cache.clear()
        fresh = MODULE.analysis(four, four.to_act)["ev"]
        MODULE._cache.clear()
        MODULE.analysis(two, two.to_act)
        self.assertEqual(MODULE.analysis(four, four.to_act)["ev"], fresh)

    def test_table_size_counts_only_players_dealt_in(self):
        # 開放牌桌有空位、有人輸光時，人數是這手牌實際發到牌的人
        t = MODULE.new_state(settings_for(6, seed=4))
        t.hole = {s: c for s, c in list(t.hole.items())[:3]}
        self.assertEqual(MODULE._hand_size(t), 3)


class HeadsUpOpenTests(SimpleTestCase):
    """單挑小盲多半直接加注（使用者選的做法 A，2026-12-01）：單挑時小盲就是按鈕、翻牌後最後說話，一般打法多半加注開池；
    改前引擎只在勝率高於平分時才考慮加注，小盲 74% 只補到大盲（跛入）。例外只在這個情境，其他地方仍然不詐唬。"""

    def first_actions(self, players, hands=40):
        result = []
        for seed in range(hands):
            t = MODULE.new_state(settings_for(players, seed=500 + seed))
            result.append((t, MODULE.engine_move(t)["action"]))
        return result

    def test_small_blind_raises_most_hands_heads_up(self):
        firsts = self.first_actions(2)
        raised = sum(a.split()[0] in ("raise", "allin") for _, a in firsts) / len(firsts)
        self.assertGreaterEqual(raised, 0.6)  # 改前 26%（200 手）
        # 前 75% 以外的牌不硬加注：還是交給原本的期望值（跛入），不是每手都加
        self.assertLess(raised, 0.95)

    def test_the_exception_is_only_for_the_unopened_heads_up_small_blind(self):
        # 三人以上、或單挑大盲面對跛入時，勝率沒高於平分仍然不考慮加注（不詐唬）
        cases = [t for t, _ in self.first_actions(3, hands=30)]
        for seed in range(30):
            t = MODULE.new_state(settings_for(2, seed=500 + seed))
            cases.append(MODULE.apply(t, "call"))  # 小盲跛入，輪到大盲
        checked = 0
        for t in cases:
            a = MODULE.analysis(t, t.to_act)
            if a["equity"] < a["fair"]:
                checked += 1
                self.assertFalse([k for k in a["ev"] if k.split()[0] in ("raise", "allin")], a["ev"])
        self.assertGreater(checked, 10)

    def test_the_assumption_is_written_as_conditional(self):
        seed, t = find_seed(2, lambda t: 0.3 < cards.top_fraction(*t.hole[t.to_act]) <= 0.75
                            and MODULE.analysis(t, t.to_act)["equity"] < MODULE.analysis(t, t.to_act)["fair"])
        a = MODULE.analysis(t, t.to_act)
        self.assertTrue(any(k.startswith("raise") for k in a["ev"]), a["ev"])
        points = MODULE._candidate_points(t, t.to_act)
        text = " ".join(p for kind, p in points if kind == CONDITIONAL)
        self.assertIn("前 75%", text)
        self.assertIn("經驗值", text)
        self.assertNotIn("引擎只在勝率高於平分時才考慮加注，不詐唬。", text)  # 例外要寫出來，不能留下和實際相反的說法

    def test_limping_a_good_heads_up_hand_gets_the_heads_up_title(self):
        # 原本的標題「牌力領先」用在勝率沒高於一半的牌不準確
        moments = []
        for seed in range(40):
            s = settings_for(2, seed=500 + seed)
            if MODULE.new_state(s).to_act == HUMAN:  # 玩家是小盲，跛入
                moments += [m for m in MODULE.review(s, ["call"], HUMAN) if m["level"] in ("key", "minor")]
        for m in moments:
            if m["title"] == "單挑小盲可以直接加注":
                self.assertIn("前 75%", " ".join(p["text"] for p in m["points"]))
        self.assertIn("單挑小盲可以直接加注", {m["title"] for m in moments})


class EquityTableTests(TestCase):
    client_class = AdminClient

    def test_table_covers_every_starting_hand_and_ranks_them_sensibly(self):
        # 使用者要求的起手牌勝率表：169 種起手牌都要有，數字要和牌型判斷一致（AA 最強、不同花的小牌最弱）
        ref = MODULE.reference
        self.assertIsNotNone(ref, "沒有 holdem/preflop_equity.json，請跑 manage.py poker_equity_table")
        keys = [r["key"] for r in ref["rows"]]
        self.assertEqual((len(keys), len(set(keys))), (169, 169))
        self.assertEqual(keys[0], "AA")
        self.assertIn(keys[-1], ("32o", "42o", "72o", "52o", "62o", "43o"))
        data = json.loads(EQUITY_FILE.read_text(encoding="utf-8"))
        aa = next(r for r in data["rows"] if r["hand"] == "AA")
        self.assertAlmostEqual(aa["win"], 0.85, delta=0.01)  # 公認約 85%
        self.assertTrue(all(r["win"] + r["tie"] <= 1 for r in data["rows"]))

    def test_only_poker_pages_show_the_table(self):
        self.assertIn('id="reference-panel"', self.client.get("/holdem/").content.decode())
        self.assertNotIn('id="reference-panel"', self.client.get("/gomoku/").content.decode())


class HiddenInformationTests(SimpleTestCase):
    def test_frame_hides_other_hole_cards_until_showdown(self):
        t = MODULE.new_state(settings_for(6, seed=8))
        frame = json.dumps(MODULE.frame(t, HUMAN))
        for seat, hole in t.hole.items():
            for c in hole:
                self.assertEqual(f'"{c}"' in frame, seat == HUMAN, (seat, c))
        # 牌型也是底牌資訊：攤牌前只有自己的座位有
        names = {s["seat"]: s["hand_name"] for s in MODULE.frame(t, HUMAN)["seats"]}
        self.assertTrue(names[HUMAN])
        self.assertFalse(any(name for seat, name in names.items() if seat != HUMAN))
        while not t.hand_over:  # 大家都跟注或過牌到攤牌
            t = MODULE.apply(t, "check" if t.legal()["check"] else "call")
        shown = {s["seat"]: s["cards"] for s in MODULE.frame(t, HUMAN)["seats"]}
        self.assertEqual(shown, t.hole)

    def test_agent_tools_do_not_depend_on_opponents_hole_cards(self):
        # 分析只能用決策當下看得到的資訊：把對手的底牌換掉，Agent 查到的事實必須一模一樣
        seed, t = find_seed(3, lambda t: t.to_act != HUMAN)
        swapped = t.copy()
        others = [s for s in t.hole if s != t.to_act]
        spare = [c for c in t.deck if c not in t.deck[:5]]
        swapped.hole = {**t.hole, **{s: spare[2 * i:2 * i + 2] for i, s in enumerate(others)}}
        for tool in ("find_threats", "list_candidates"):
            a = HoldemModule().run_tool(t, tool, {})
            b = HoldemModule().run_tool(swapped, tool, {})
            self.assertEqual(a, b, tool)


def flop_after_limp(seed):
    """單挑、對手在按鈕位跛入、玩家過牌看翻牌之後的局面（翻牌後玩家先行動）。"""
    t = MODULE.new_state(settings_for(2, seed=seed))
    if t.button == HUMAN:
        return None
    return MODULE.apply(MODULE.apply(t, "call"), "check")


def flop_seed(test, limit=400):
    for seed in range(limit):
        t = flop_after_limp(seed)
        if t and test(t):
            return seed, t
    raise AssertionError("找不到符合條件的種子")


class ReviewTests(SimpleTestCase):
    def test_folding_aces_to_a_raise_is_a_key_moment_with_the_reminder(self):
        seed, t = find_seed(2, lambda t: t.button != HUMAN and cards.top_fraction(*t.hole[HUMAN]) <= 0.01)
        moments = MODULE.review(settings_for(2, seed=seed), ["raise 60", "fold"], HUMAN)
        self.assertEqual([(m["index"], m["played"], m["level"]) for m in moments], [(1, "fold", "key")])
        texts = [p["text"] for p in moments[0]["points"]]
        self.assertTrue(any("單手輸贏不等於決策好壞" in x for x in texts))
        self.assertTrue(any(p["evidence"] == CONDITIONAL and "假設" in p["text"] for p in moments[0]["points"]))
        self.assertNotEqual(moments[0]["best"], "fold")

    def test_calling_an_all_in_with_trash_is_a_key_moment(self):
        # 2026-12-01 起兩人桌的對手範圍依人數放寬（加注過的人前 38%），10♠2♦ 這種牌跟注的損失剛好低於關鍵門檻；
        # 改用最爛的 3% 起手牌，「拿爛牌硬跟 All in」的意思不變
        seed, t = find_seed(2, lambda t: t.button != HUMAN and cards.top_fraction(*t.hole[HUMAN]) >= 0.97)
        moments = MODULE.review(settings_for(2, seed=seed), ["allin", "call"], HUMAN)
        self.assertEqual([(m["played"], m["best"], m["level"]) for m in moments], [("call", "fold", "key")])

    def test_all_in_bluff_with_trash_is_evaluated(self):
        # 使用者要求加注與 All in 也要評估：拿爛牌對加注者 All in，對手只要用最強的牌跟，就虧很多
        seed, t = find_seed(2, lambda t: t.button != HUMAN and cards.top_fraction(*t.hole[HUMAN]) >= 0.9)
        moments = MODULE.review(settings_for(2, seed=seed), ["raise 60", "allin"], HUMAN)
        self.assertEqual([(m["played"], m["best"], m["title"]) for m in moments], [("allin", "fold", "All in 風險太高")])

    def test_checking_a_monster_misses_value(self):
        # 牌力領先時只過牌，對手不用付錢；要列出「少賺了」，建議下注讓對手多付。
        # 2026-12-01 起兩人桌對手跛入的範圍放寬，大盲翻牌前過牌也可能被列「建議：可以加注」；這裡只看翻牌那一步
        seed, t = flop_seed(lambda t: cards.evaluate(t.hole[HUMAN] + t.board)[0] >= 3)
        moments = [m for m in MODULE.review(settings_for(2, seed=seed), ["call", "check", "check"], HUMAN) if m["index"] >= 2]
        self.assertEqual(len(moments), 1)
        m = moments[0]
        self.assertEqual((m["index"], m["played"]), (2, "check"))
        self.assertIn("少賺", m["title"])
        self.assertTrue(m["best"].startswith(("raise", "allin")))

    def test_reading_a_raise_turns_a_fold_into_a_precise_stop_loss(self):
        # 使用者要求依對手的動作判斷是否比你大：中等的一對，被對手加注後勝率要下降，這時棄牌要記為精準止損
        def middle_pair(t):
            mine = cards.evaluate(t.hole[HUMAN] + t.board)
            return (mine[0] == 1 and mine[0] > cards.evaluate(t.board)[0]
                    and mine[1] < max(cards.value(c) for c in t.board))
        for seed in range(400):
            t = flop_after_limp(seed)
            if not (t and middle_pair(t)):
                continue
            # 2026-12-01 起兩人桌按鈕跛入的範圍依人數放寬到前 88%，對手只加到 160 時中對子棄牌多半算棄太早；
            # 加到 400 才是「對手的動作顯示牌可能比你大、該止損」的情境
            t = MODULE.apply(MODULE.apply(t, "raise 40"), "raise 400")
            naive_equity = MODULE._naive_call(t)[0]
            read_equity = MODULE.analysis(t, HUMAN)["equity"]
            moments = MODULE.review(settings_for(2, seed=seed), ["call", "check", "raise 40", "raise 400", "fold"], HUMAN)
            if moments and moments[-1]["level"] == "good":
                self.assertLess(read_equity, naive_equity)
                self.assertEqual((moments[-1]["index"], moments[-1]["title"]), (4, "精準止損：對手的動作顯示牌可能比你大"))
                return
        self.fail("中等的一對被加注後，從來沒有被記為精準止損")

    def test_a_small_difference_is_a_suggestion_not_a_mistake(self):
        # 使用者要求「建議」：差距比小失誤門檻小（但超過模擬誤差）時，不說你錯，只推薦更好的打法
        seed, t = flop_seed(lambda t: True)
        fake = {"equity": 0.6, "pot": 200, "to_call": 0, "legal": t.legal(HUMAN), "best": "raise 100",
                "ev": {"check": 100.0, "raise 100": 107.0}, "pot_odds": 0.0, "ev_call": 0.0, "fair": 0.5,
                "expected": 1.0}
        with patch.object(MODULE, "analysis", return_value=fake):
            m = MODULE._judge(t, 2, "check")
        self.assertEqual((m["level"], m["title"]), ("suggest", "建議：可以加注到 100，讓對手多付一點"))
        self.assertTrue(any("不算失誤" in p["text"] for p in m["points"]))
        fake["ev"]["raise 100"] = 103.0  # 只差 3：在模擬誤差內，什麼都不列
        with patch.object(MODULE, "analysis", return_value=fake):
            self.assertIsNone(MODULE._judge(t, 2, "check"))

    def test_overall_comment_counts_the_players_style(self):
        # 整體評論的打法統計：主動入池、翻牌前加注、攤牌、贏下的手數都要照紀錄算對
        seed, t = find_seed(2, lambda t: t.button == HUMAN)  # 單挑：玩家是按鈕，翻牌前先說話
        s = settings_for(2, seed=seed)
        text = " ".join(x for _, x in MODULE.overall_points(s, ["raise 60", "fold", "deal"], HUMAN))
        self.assertIn("你打完了 1 手牌：主動入池（翻牌前跟注或加注）1 手（100%），翻牌前加注 1 手（100%），打到攤牌 0 手，贏下 1 手。", text)
        self.assertIn("籌碼：起始 1000，現在 1020（+20）。", text)
        # 2026-11-16 情境測試：只打 1 手就寫「你這盤 100%，偏鬆」，連照引擎打的玩家也被說偏鬆。
        # 和對手觀察同一個門檻（MIN_STYLE_HANDS），手數太少就照實說樣本太少
        self.assertIn("只打了 1 手，樣本太少，看不出打法傾向（至少要 5 手）。", text)
        self.assertNotIn("偏鬆", text)

    def test_overall_comment_judges_the_style_once_there_are_enough_hands(self):
        # 好壞由程式依人數判斷後寫進事實，不交給語言模型自己評價
        s = settings_for(2, stack=4000, seed=5)
        t, actions = MODULE.new_state(s), []
        while t.hand_no <= MODULE.MIN_STYLE_HANDS and not MODULE.outcome(t):
            if t.hand_over:
                if t.hand_no == MODULE.MIN_STYLE_HANDS:
                    break
                action = "deal"
            elif t.to_act == HUMAN:  # 玩家每手翻牌前都加注（一定算主動入池），之後過牌或跟注
                legal = t.legal()
                action = f"raise {legal['raise'][0]}" if t.street == 0 and legal["raise"] else                     "check" if legal["check"] else "call"
            else:
                action = (MODULE.forced(t) or MODULE.engine_move(t))["action"]
            t = MODULE.apply(t, action)
            actions.append(action)
        text = " ".join(x for _, x in MODULE.overall_points(s, actions, HUMAN))
        self.assertIn(f"你打完了 {MODULE.MIN_STYLE_HANDS} 手牌", text)
        self.assertIn("2 人桌一般建議主動入池約 50%–80%（經驗值，不是這盤算出來的）；你這盤 100%，偏鬆（玩太多手）。", text)

    def test_every_problem_is_listed_with_a_level(self):
        # 使用者要求問題全部列出（不再只列 5 個），分成關鍵時刻與小失誤
        s = settings_for(6, seed=5)
        t, actions = MODULE.new_state(s), []
        while t.hand_no <= 6 and not MODULE.outcome(t):
            if t.hand_over:
                action = "deal"
            elif t.to_act == HUMAN:  # 玩家一律跟注或過牌：該加注、該棄牌的時候都會出問題
                action = "check" if t.legal()["check"] else "call"
            else:
                action = (MODULE.forced(t) or MODULE.engine_move(t))["action"]
            t = MODULE.apply(t, action)
            actions.append(action)
        moments = MODULE.review(s, actions, HUMAN)
        self.assertGreater(len(moments), 5)
        self.assertTrue({m["level"] for m in moments} <= {"key", "minor", "suggest", "good"})
        self.assertEqual([m["index"] for m in moments], sorted(m["index"] for m in moments))

    def test_engine_playing_every_seat_is_never_flagged_at_sixteen(self):
        # 16 人桌也一樣：問題檢查和引擎用同一套標準（2026-12-01）
        s = settings_for(16, seed=11)
        t, actions = MODULE.new_state(s), []
        while t.hand_no <= 2 and not MODULE.outcome(t):
            action = "deal" if t.hand_over else (MODULE.forced(t) or MODULE.engine_move(t))["action"]
            t = MODULE.apply(t, action)
            actions.append(action)
        self.assertEqual([m for m in MODULE.review(s, actions, HUMAN) if m["level"] != "good"], [])

    def test_engine_playing_every_seat_is_never_flagged(self):
        # 問題檢查的標準就是引擎的決策標準；引擎替玩家做的決定不能被挑錯
        s = settings_for(4, seed=11)
        t, actions = MODULE.new_state(s), []
        while t.hand_no <= 3 and not MODULE.outcome(t):
            if t.hand_over:
                action = "deal"
            else:
                action = (MODULE.forced(t) or MODULE.engine_move(t))["action"]
            t = MODULE.apply(t, action)
            actions.append(action)
        self.assertGreater(actions.count("fold") + actions.count("call"), 3)
        self.assertEqual([m for m in MODULE.review(s, actions, HUMAN) if m["level"] != "good"], [])


class AgentTests(SimpleTestCase):
    def sample(self):
        actions = MODULE.benchmark_samples[0]
        return MODULE.replay(MODULE.clean_settings({}), actions), actions

    def test_bots_act_without_the_model_and_the_agent_seat_does_not(self):
        t, _ = self.sample()
        self.assertEqual(t.roles[t.to_act], "agent")
        self.assertIsNone(MODULE.forced(t))
        bot_turn = MODULE.new_state(MODULE.clean_settings({}))
        self.assertIn(bot_turn.roles[bot_turn.to_act], ("tag", "lag", "station", "rock"))
        self.assertIsNotNone(MODULE.forced(bot_turn)["action"])

    def test_agent_and_bots_never_see_the_players_hole_cards(self):
        # 公平：AI 決策時拿到的所有文字（系統提示、局面描述、每一個工具結果）都不能出現玩家的底牌
        for actions in MODULE.benchmark_samples:  # 翻牌前、翻牌、轉牌各一個輪到 Agent 的局面
            t = MODULE.replay(MODULE.clean_settings({}), actions)
            sent = []

            def recording(messages, config, tools, queue=[
                    [("find_threats", {})], [("list_candidates", {})], [("check_move", {"action": "raise 100"})],
                    [("play_move", {"action": "check", "reason": "在這些假設下過牌"})]]):
                sent.extend(str(m.get("content", "")) for m in messages)
                return {"content": "", "tool_calls": [{"function": {"name": n, "arguments": a}} for n, a in queue.pop(0)]}

            with patch("arena.agent._chat", side_effect=recording):
                r = agent.agent_move(MODULE, t, actions, "qwen3:8b", 5)
            text = "\n".join(sent) + json.dumps(r["facts"], ensure_ascii=False)
            self.assertIn(cards.show_all(t.hole[2]), text)  # Agent 看得到自己的牌（確認有記錄到內容）
            for c in t.hole[HUMAN]:
                self.assertNotIn(cards.show(c), text, (actions, c))
        t = MODULE.new_state(MODULE.clean_settings({}))
        while not t.hand_over:
            bot = MODULE.forced(t)
            if bot:
                facts = " ".join(text for _, text in bot["points"])
                for c in t.hole[HUMAN]:
                    self.assertNotIn(cards.show(c), facts)
            t = MODULE.apply(t, bot["action"] if bot else ("check" if t.legal()["check"] else "call"))

    def test_agent_uses_conditional_facts_and_cannot_fold_a_free_check(self):
        t, actions = self.sample()
        self.assertEqual(MODULE.rejection(t, "fold"), "可以免費過牌，不能棄牌")
        self.assertEqual(MODULE.rejection(t, "leave"), "AI 不能離場")
        with patch("arena.agent._chat", side_effect=fake_chat(
                [("list_candidates", {})], [("play_move", {"action": "fold", "reason": "不玩"})],
                [("play_move", {"action": "check", "reason": "在這些假設下過牌"})])):
            r = agent.agent_move(MODULE, t, actions, "qwen3:8b", 4)
        self.assertEqual((r["action"], r["fallback"]), ("check", False))
        self.assertTrue(any(p["evidence"] == CONDITIONAL for p in r["facts"]["points"]))
        self.assertIn("被退回", r["narration"]["text"])


@override_settings(OLLAMA_URL="http://127.0.0.1:9", OLLAMA_TIMEOUT=2)
class GameApiTests(TestCase):
    client_class = AdminClient

    def setUp(self):
        # Ollama 不在時 Agent 改由引擎代下；直接讓模型呼叫失敗，不必等 Windows 拒絕連線（每次約 2 秒）
        patcher = patch("arena.agent._chat", side_effect=OSError("模型沒有回應"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def post(self, url, body):
        return self.client.post(url, json.dumps(body), content_type="application/json")

    def start(self, players=6):
        """開一桌、而且第一手牌要等玩家決定（還沒結束），回傳 (回應, 對局)。"""
        for seed in range(30):
            with patch.object(MODULE, "new_secret", return_value={"seed": seed}):
                r = self.post("/api/holdem/games/", {"seat": 1, "settings": {"players": players}})
            if not r.json()["frame"]["hand_over"] and not (r.json()["ai_moves"] and r.json()["ai_moves"][-1]["frame"]["hand_over"]):
                return r, Game.objects.get(pk=r.json()["game"]["id"])
        raise AssertionError("找不到第一手要玩家決定的種子")

    def assert_no_ai_cards(self, body, game):
        state = MODULE.replay({**game.settings, "secret": game.secret}, game.actions)
        for seat, hole in state.hole.items():
            if seat != HUMAN:
                for c in hole:
                    self.assertNotIn(f'"{c}"', body, (seat, c))
                    self.assertNotIn(cards.show(c), body, (seat, c))

    def test_ai_hole_cards_never_reach_the_request_agent(self):
        # 每個請求都交給 AI 助理（2026-10-28）：它看到的工具摘要不能含 AI 的底牌，否則可能寫進回覆或紀錄
        seen = []
        latest = lambda: Game.objects.latest("id").id  # noqa: E731
        values = {"start_game": {"game": "holdem", "seat": 1, "mode": "ai"}, "run_ai_turns": {"game_id": latest},
                  "play_human_move": {"game_id": latest, "action": "call"}, "load_game": {"game_id": latest}}
        with patch("arena.orchestrator._chat", side_effect=arena_tests.obedient(seen, values)), \
                self.assertLogs("arena", "INFO") as logs:  # 運行紀錄寫的是同樣的工具摘要，也不能有底牌
            r, game = self.start()
            self.assertEqual(r.json()["handled"]["by"], "agent")
            frame = r.json()["ai_moves"][-1]["frame"] if r.json()["ai_moves"] else r.json()["frame"]
            action = "check" if frame["legal"]["check"] else "call"
            values["play_human_move"]["action"] = action
            self.post(f"/api/holdem/games/{game.id}/move/", {"action": action})
            self.client.get(f"/api/holdem/games/{game.id}/")
        game.refresh_from_db()
        state = MODULE.replay({**game.settings, "secret": game.secret}, game.actions)
        text = "\n".join(seen + logs.output)
        self.assertNotIn("seed", text)
        for seat, hole in state.hole.items():
            if seat != HUMAN:
                for c in hole:
                    self.assertNotIn(cards.show(c), text, (seat, c))
                    self.assertNotRegex(text, rf"\b{c}\b", (seat, c))

    def test_ai_hole_cards_never_reach_the_page_during_the_hand(self):
        r, game = self.start()
        self.assertNotIn("seed", r.content.decode())  # 洗牌種子只在伺服器
        self.assert_no_ai_cards(r.content.decode(), game)
        self.assertTrue(all(m.get("hidden") for m in r.json()["ai_moves"]))
        detail = self.client.get(f"/api/holdem/games/{game.id}/").content.decode()
        self.assert_no_ai_cards(detail, game)
        note = AiNote.objects.filter(game=game).first()
        narrate = self.post(f"/api/holdem/games/{game.id}/notes/{note.index}/narrate/", {})
        self.assertEqual(narrate.status_code, 400)

    def test_notes_become_visible_when_the_hand_ends(self):
        r, game = self.start()
        r = self.post(f"/api/holdem/games/{game.id}/move/", {"action": "fold"}).json()
        self.assertTrue(r["ai_moves"][-1]["frame"]["hand_over"] if r["ai_moves"] else r["frame"]["hand_over"])
        notes = self.client.get(f"/api/holdem/games/{game.id}/").json()["notes"]
        self.assertTrue(notes and not any(n.get("hidden") for n in notes))

    def test_a_session_plays_several_hands_and_saves_legal_actions(self):
        r, game = self.start(players=2)
        frame = r.json()["ai_moves"][-1]["frame"] if r.json()["ai_moves"] else r.json()["frame"]
        for _ in range(40):
            if frame["result"]:
                break
            action = "deal" if frame["hand_over"] else "check" if frame["legal"]["check"] else "call"
            r = self.post(f"/api/holdem/games/{game.id}/move/", {"action": action})
            self.assertEqual(r.status_code, 200, r.content)
            data = r.json()
            frame = data["ai_moves"][-1]["frame"] if data["ai_moves"] else data["frame"]
        game.refresh_from_db()
        self.assertGreaterEqual(game.actions.count("deal"), 2)
        MODULE.replay({**game.settings, "secret": game.secret}, game.actions)

    def test_leaving_ends_the_session_and_shows_all_notes(self):
        r, game = self.start()
        r = self.post(f"/api/holdem/games/{game.id}/move/", {"action": "離場"})
        self.assertEqual(r.status_code, 200, r.content)
        game.refresh_from_db()
        self.assertTrue(game.finished)
        self.assertEqual(game.actions[-1], "leave")
        self.assertIn("你離場，帶走", r.json()["frame"]["result"])
        detail = self.client.get(f"/api/holdem/games/{game.id}/").json()
        self.assertFalse(any(n.get("hidden") for n in detail["notes"]))  # 牌局結束，思路可以完整看
        review = self.client.get(f"/api/holdem/games/{game.id}/review/").json()["moments"]
        self.assertNotIn(len(game.actions) - 1, [m["index"] for m in review])  # 離場本身不評

    def test_illegal_action_is_rejected(self):
        r, game = self.start()
        bad = self.post(f"/api/holdem/games/{game.id}/move/", {"action": "raise 5"})
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(Game.objects.get(pk=game.id).actions, game.actions)


@override_settings(OLLAMA_URL="http://127.0.0.1:9", OLLAMA_TIMEOUT=2)
class SeatListTests(TestCase):
    """手機的座位清單（2026-12-01）：牌桌在手機上縮成一半，座位字只剩 6–7px，完整資訊改列在牌桌下方。
    清單只用 frame 的資料，所以一手牌進行中不能有別人的底牌或牌型。"""
    client_class = AdminClient

    def test_play_page_has_the_seat_list_container(self):
        with patch.object(agent, "_chat", side_effect=OSError("測試不連模型")):
            self.assertContains(self.client.get("/holdem/"), 'id="board-info"')

    def test_sixteen_player_frame_hides_other_cards_during_the_hand(self):
        t = MODULE.new_state(settings_for(16, seed=8))
        for s in MODULE.frame(t, HUMAN)["seats"]:
            if s["seat"] != HUMAN:
                self.assertIn(s["cards"], ([None, None], []))
                self.assertFalse(s["hand_name"])


class PvpTableTests(TestCase):
    """真人對戰的開放牌桌（使用者要求「補入式」，2026-11-16；取代 2026-11-05 開桌的人自選真人座位）：
    牌桌一開始是空的，大家自己上桌（座位隨機）、房主補 AI；開始後要排隊，一手結束才補進去；
    「觀眾」這手結束才下桌、「離場」先棄牌放棄籌碼，兩種都還在房間裡；不計勝負，房主結束。
    每位真人只看得到自己的底牌：畫面、復盤都從請求的人「當時」坐的座位算。"""

    def setUp(self):
        from django.contrib.auth.models import User
        from django.test import Client
        self.users = {name: User.objects.create_user(name, password="x") for name in ("alice", "bob", "carol")}
        self.clients = {}
        for name, user in self.users.items():
            self.clients[name] = Client()
            self.clients[name].force_login(user)
        for target in ("arena.agent._chat", "arena.orchestrator._chat"):
            patcher = patch(target, side_effect=OSError("測試不連模型"))
            patcher.start()
            self.addCleanup(patcher.stop)

    def post(self, who, url, body):
        return self.clients[who].post(url, json.dumps(body), content_type="application/json")

    def table(self, who, game, op, **extra):
        return self.post(who, f"/api/holdem/games/{game.id}/table/", {"op": op, **extra})

    def token(self, name):
        return MODULE.member_token(self.users[name])

    def state(self, game):
        game.refresh_from_db()
        return MODULE.replay({**game.settings, "secret": game.secret}, game.actions)

    def open_room(self, seed=3, players=4, sit=("alice", "bob")):
        """alice 開房（撲克），bob 用密碼進來；sit 裡的人上桌。"""
        with patch.object(MODULE, "new_secret", return_value={"seed": seed}):
            r = self.post("alice", "/api/holdem/games/", {"seat": 1, "mode": "pvp", "settings": {"players": players}})
        self.assertEqual(r.status_code, 200, r.content)
        game = Game.objects.get(pk=r.json()["game"]["id"])
        self.clients["bob"].post("/join/", {"code": game.room_code})
        for name in sit:
            self.assertEqual(self.table(name, game, "sit").status_code, 200)
        return game

    def start(self, game):
        # 房主按「開始」；測試不等三秒倒數。倒數完伺服器發第一手
        with patch("arena.operations.START_COUNTDOWN", 0):
            r = self.post("alice", f"/api/holdem/games/{game.id}/start/", {})
        self.assertEqual(r.status_code, 200, r.content)
        game.refresh_from_db()
        return game

    def finish_hand(self, game, bodies=None):
        """桌上的真人一直過牌或跟注，打完這一手。bodies 收集每個人看到的回應。"""
        names = {self.token(n): n for n in self.users}
        for _ in range(60):
            state = self.state(game)
            if state.hand_over:
                return state
            who = names[MODULE.to_move(state)]
            body = self.post(who, f"/api/holdem/games/{game.id}/move/",
                             {"action": "check" if state.legal()["check"] else "call"})
            self.assertEqual(body.status_code, 200, body.content)
            if bodies is not None:
                bodies.append((who, body.content.decode() + self.clients[who].get(f"/api/holdem/games/{game.id}/").content.decode()))
        self.fail("這一手沒有打完")

    def test_the_table_starts_empty_and_people_sit_at_random_seats(self):
        with patch.object(MODULE, "new_secret", return_value={"seed": 3}):
            game = Game.objects.get(pk=self.post("alice", "/api/holdem/games/",
                                                 {"seat": 1, "mode": "pvp", "settings": {"players": 4}}).json()["game"]["id"])
        self.assertEqual(self.state(game).occupant, {})  # 開房時牌桌是空的，開房的人在觀戰席
        self.assertTrue(game.in_room(self.users["alice"]))
        self.assertIsNone(game.seat_of(self.users["alice"]))
        self.assertEqual(self.post("alice", f"/api/holdem/games/{game.id}/start/", {}).status_code, 400)
        self.clients["bob"].post("/join/", {"code": game.room_code})
        with patch("arena.operations.secrets.choice", side_effect=lambda seats: seats[-1]):  # 座位由伺服器隨機挑
            self.table("alice", game, "sit")
            self.table("bob", game, "sit")
        self.assertEqual(self.state(game).occupant, {4: self.token("alice"), 3: self.token("bob")})
        self.assertEqual(self.table("bob", game, "sit").status_code, 400)  # 已經在桌上
        self.table("bob", game, "stand")  # 開始前下桌：回到觀戰席，不留成員紀錄
        self.assertEqual(self.state(game).occupant, {4: self.token("alice")})
        self.assertIsNone(game.seat_of(self.users["bob"]))
        self.assertTrue(game.in_room(self.users["bob"]))

    def test_only_the_host_adds_ai_and_the_table_starts_with_two(self):
        game = self.open_room(sit=("alice",))
        self.assertEqual(self.post("alice", f"/api/holdem/games/{game.id}/start/", {}).status_code, 400)  # 一個人不能開始
        self.assertEqual(self.table("bob", game, "add_ai", kind="agent").status_code, 400)
        self.assertEqual(self.table("alice", game, "add_ai", kind="agent").status_code, 200)
        self.assertEqual(self.table("alice", game, "add_ai", kind="bot").status_code, 200)
        roles = list(self.state(game).roles.values())
        self.assertIn("agent", roles)
        self.assertTrue(any(r in STYLES for r in roles))
        ai_seat = next(s for s, w in self.state(game).occupant.items() if w == "agent")
        self.assertEqual(self.table("alice", game, "remove_ai", seat=ai_seat).status_code, 200)
        self.assertNotIn(ai_seat, self.state(game).occupant)

    def test_a_human_never_sees_the_other_humans_hole_cards_during_the_hand(self):
        game = self.start(self.open_room())
        bodies = []
        state = self.finish_hand(game, bodies)
        seat_of = {n: state.seat_of_token(self.token(n)) for n in ("alice", "bob")}
        for who, body in bodies:
            other = seat_of["bob" if who == "alice" else "alice"]
            if other not in state.shown:  # 攤牌亮出的牌大家都看得到
                for c in state.hole[other]:
                    self.assertNotIn(f'"{c}"', body, (who, other, c))

    def test_after_the_start_people_queue_and_are_seated_when_the_hand_ends(self):
        game = self.start(self.open_room())
        self.clients["carol"].post("/join/", {"code": game.room_code})
        self.assertEqual(self.table("carol", game, "sit").status_code, 200)  # 開始後不能直接上桌：排隊
        self.assertIsNone(self.state(game).seat_of_token(self.token("carol")))
        self.table("carol", game, "unqueue")
        game.refresh_from_db()
        self.assertEqual(game.table["queue"], [])
        self.table("carol", game, "sit")
        state = self.finish_hand(game)
        self.assertIsNone(state.seat_of_token(self.token("carol")))  # 這手還在打時不補
        r = self.post("bob", f"/api/holdem/games/{game.id}/deal/", {"hand": state.hand_no})
        self.assertEqual(r.status_code, 200, r.content)
        state = self.state(game)
        self.assertIsNotNone(state.seat_of_token(self.token("carol")))
        self.assertEqual((state.hand_no, state.stacks[state.seat_of_token(self.token("carol"))] + state.total[
            state.seat_of_token(self.token("carol"))]), (2, 2000))  # 補進去拿起始籌碼，馬上發下一手
        actions = len(game.actions)
        self.post("alice", f"/api/holdem/games/{game.id}/deal/", {"hand": 1})  # 別人的網頁晚到：不會再發一次
        game.refresh_from_db()
        self.assertEqual(len(game.actions), actions)

    def test_the_watch_button_leaves_the_table_only_after_the_hand(self):
        game = self.start(self.open_room())
        self.assertEqual(self.table("bob", game, "stand").status_code, 200)  # 按「觀眾」：這手照打
        bob = self.state(game).seat_of_token(self.token("bob"))
        game.refresh_from_db()
        self.assertEqual(game.table["leaving"], [bob])
        state = self.finish_hand(game)
        self.post("alice", f"/api/holdem/games/{game.id}/deal/", {"hand": state.hand_no})
        state = self.state(game)
        self.assertIsNone(state.seat_of_token(self.token("bob")))  # 下一手前離開牌桌
        self.assertEqual(state.hand_no, 1)  # 只剩一人：不發牌，等人補進來
        self.assertTrue(game.in_room(self.users["bob"]))  # 還在房間（觀戰席）
        self.assertTrue(Game.visible_to(self.users["bob"]).filter(pk=game.pk).exists())  # 打過的牌留著給他看
        r = self.table("bob", game, "sit")  # 牌桌在等人：排進來就馬上補進去、發牌
        self.assertEqual(r.status_code, 200, r.content)
        state = self.state(game)
        self.assertIsNotNone(state.seat_of_token(self.token("bob")))
        self.assertEqual(state.hand_no, 2)

    def test_leaving_mid_hand_folds_gives_up_the_chips_and_stays_in_the_room(self):
        game = self.start(self.open_room())
        state = self.state(game)
        names = {self.token(n): n for n in ("alice", "bob")}
        who = names[MODULE.to_move(state)]
        other = "bob" if who == "alice" else "alice"
        mine, theirs = state.seat_of_token(self.token(who)), state.seat_of_token(self.token(other))
        self.assertEqual(self.post(who, f"/api/holdem/games/{game.id}/move/", {"action": f"leave {theirs}"}).status_code, 400)
        self.assertEqual(self.post(other, f"/api/holdem/games/{game.id}/move/", {"action": f"leave {theirs}"}).status_code,
                         400)  # 一手牌進行中要輪到自己才能離場
        r = self.post(who, f"/api/holdem/games/{game.id}/move/", {"action": f"leave {mine}"})
        self.assertEqual(r.status_code, 200, r.content)
        state = self.state(game)
        self.assertEqual(state.stacks[mine], 0)
        self.assertTrue(state.hand_over)  # 單挑時離場的人棄牌，這手由對方拿下
        # 2026-11-18 使用者回報：桌上只剩一人時不會發下一手，離場的人原本一直「坐在」桌上，
        # 沒有「排隊上桌」、也離不開房間。這手一結束就要下桌，不必等發牌
        self.assertIsNone(state.seat_of_token(self.token(who)))
        self.assertTrue(game.in_room(self.users[who]))
        self.assertFalse(game.finished)  # 不計勝負：牌局不會因為只剩一人就結束
        r = self.table(who, game, "sit")  # 回到觀戰席後可以再排隊；牌桌在等人，馬上補進去發牌
        self.assertEqual(r.status_code, 200, r.content)
        state = self.state(game)
        self.assertIsNotNone(state.seat_of_token(self.token(who)))
        self.assertEqual(state.hand_no, 2)

    def test_a_folded_player_who_leaves_stands_up_when_someone_else_ends_the_hand(self):
        # 三人桌：先棄牌再離場，這手還在打；由別人的行動結束這手時，離場的人要馬上下桌
        game = self.open_room()
        self.clients["carol"].post("/join/", {"code": game.room_code})
        self.table("carol", game, "sit")
        game = self.start(game)
        names = {self.token(n): n for n in ("alice", "bob", "carol")}
        state = self.state(game)
        who = names[MODULE.to_move(state)]
        mine = state.seat_of_token(self.token(who))
        self.assertEqual(self.post(who, f"/api/holdem/games/{game.id}/move/", {"action": "fold"}).status_code, 200)
        self.assertEqual(self.post(who, f"/api/holdem/games/{game.id}/move/", {"action": f"leave {mine}"}).status_code,
                         200)  # 已經棄牌：不必等輪到自己
        self.assertEqual(self.state(game).occupant.get(mine), self.token(who))  # 這手還在打：先留在桌上
        state = self.finish_hand(game)
        self.assertIsNone(state.seat_of_token(self.token(who)))
        self.assertEqual(len(state.live()), 2)  # 另外兩人照常等下一手

    def test_the_host_ends_the_table_without_a_result_and_everyone_returns_to_the_room(self):
        game = self.start(self.open_room())
        self.clients["carol"].post("/join/", {"code": game.room_code})
        self.assertEqual(self.post("bob", f"/api/holdem/games/{game.id}/end_table/", {}).status_code, 400)
        self.assertEqual(self.post("alice", f"/api/holdem/games/{game.id}/end_table/", {}).status_code, 200)
        game.refresh_from_db()
        self.assertTrue(game.ended)
        self.assertIsNone(game.winner)  # 不計勝負，不進戰績
        nxt = Game.objects.get(pk=game.next_round_id())
        self.assertEqual(nxt.room_code, game.room_code)
        seated = set(self.state(nxt).occupant.values())
        self.assertEqual(seated, {self.token("alice"), self.token("bob")})  # 桌上的人照樣坐著
        self.assertTrue(nxt.in_room(self.users["carol"]))
        self.assertIsNone(nxt.started_at)

    def test_the_host_switches_games_after_the_start_by_ending_the_table_first(self):
        # 2026-11-20 使用者回報「為什麼房間在德州撲克時不能切遊戲」：棋類下完會回到房間大廳，撲克開放牌桌沒有終局，
        # 開始後就一直換不了。使用者決定：只有撲克牌桌放寬，房主換遊戲＝先「結束牌局」（不計勝負）、再在回到的那一盤換
        # （網頁 app.js::switchGame 送這兩個請求）。換遊戲本身照舊只在開始前，否則手上的籌碼、正在打的這手牌會無聲消失；
        # 棋類開始後也照舊不能換，快輸的一方才不能換遊戲逃掉。房間（編號、上鎖的密碼、桌上的人、觀戰的人）要整個保留
        from gomoku.module import MODULE as GOMOKU
        game = self.open_room()
        self.clients["carol"].post("/join/", {"code": game.room_code})  # carol 在觀戰席
        self.assertEqual(self.post("alice", f"/api/holdem/games/{game.id}/lock/", {"lock": True, "password": "pw2026"})
                         .status_code, 200)
        game = self.start(game)
        switch = {"game_type": "gomoku", "seat": 1, "settings": {}}
        refused = self.post("alice", f"/api/holdem/games/{game.id}/room/", switch)
        self.assertEqual(refused.status_code, 400)
        self.assertIn("已經開始", refused.json()["error"])
        self.assertEqual(self.post("alice", f"/api/holdem/games/{game.id}/end_table/", {}).status_code, 200)
        nxt = Game.objects.get(pk=Game.objects.get(pk=game.id).next_round_id())
        self.assertEqual(self.post("bob", f"/api/holdem/games/{nxt.id}/room/", switch).status_code, 400)  # 只有房主
        r = self.post("alice", f"/api/holdem/games/{nxt.id}/room/", switch)
        self.assertEqual(r.status_code, 200, r.content)
        nxt.refresh_from_db()
        self.assertEqual((nxt.game_type, nxt.room_code, nxt.room_password), ("gomoku", game.room_code, "pw2026"))
        self.assertEqual({p.seat: p.user.username for p in nxt.players.all()}, {1: "alice", 2: "bob"})
        self.assertEqual(nxt.summary()["spectators"], ["carol"])
        # 再換回撲克（還是開始前）：同一個房間，牌桌是空的，大家到觀戰席自己上桌
        r = self.post("alice", f"/api/gomoku/games/{nxt.id}/room/", {"game_type": "holdem", "seat": 1, "settings": {}})
        self.assertEqual(r.status_code, 200, r.content)
        nxt.refresh_from_db()
        self.assertEqual((nxt.game_type, nxt.room_code, nxt.room_password), ("holdem", game.room_code, "pw2026"))
        self.assertEqual(self.state(nxt).occupant, {})
        self.assertEqual(sorted(nxt.summary()["spectators"]), ["alice", "bob", "carol"])
        # 棋類開始後照樣不能換
        from arena.tests import start_now
        self.assertEqual(self.post("alice", f"/api/holdem/games/{nxt.id}/room/", switch).status_code, 200)
        self.assertEqual(self.post("bob", f"/api/gomoku/games/{nxt.id}/seat/", {"seat": 2}).status_code, 200)
        board = Game.objects.get(pk=nxt.id)
        start_now(board)
        self.assertEqual(board.game_type, GOMOKU.key)
        self.assertEqual(self.post("alice", f"/api/gomoku/games/{board.id}/room/",
                                   {"game_type": "holdem", "seat": 1, "settings": {}}).status_code, 400)

    def test_the_review_says_who_ended_the_table(self):
        # 2026-11-16 情境測試：房主結束牌局，bob 的整體評論卻寫「是你選擇結束」
        game = self.start(self.open_room())
        self.finish_hand(game)
        self.post("alice", f"/api/holdem/games/{game.id}/end_table/", {})
        first = {name: self.clients[name].get(f"/api/holdem/games/{game.id}/review/").json()["overall"]["points"][0]["text"]
                 for name in ("alice", "bob")}
        self.assertEqual(first, {"alice": "這場開放牌桌由你結束；開放牌桌不計勝負。",
                                 "bob": "這場開放牌桌由房主結束；開放牌桌不計勝負。"})

    def test_a_member_who_left_the_room_can_still_review(self):
        game = self.start(self.open_room())
        self.table("bob", game, "stand")
        state = self.finish_hand(game)
        self.post("alice", f"/api/holdem/games/{game.id}/deal/", {"hand": state.hand_no})
        self.assertEqual(self.post("bob", f"/api/holdem/games/{game.id}/leave/", {}).status_code, 200)
        game.refresh_from_db()
        self.assertFalse(game.in_room(self.users["bob"]))
        from arena import operations
        self.assertFalse([r for r in operations.active_rooms(self.users["bob"]) if r["id"] == game.id])
        self.post("alice", f"/api/holdem/games/{game.id}/end_table/", {})
        r = self.clients["bob"].get(f"/api/holdem/games/{game.id}/review/")
        self.assertEqual(r.status_code, 200, r.content)

    def test_ai_mode_rejects_extra_human_seats(self):
        r = self.post("alice", "/api/holdem/games/", {"seat": 1, "settings": {"players": 4, "humans": [1, 3]}})
        self.assertEqual(r.status_code, 400)


class OpenTableViewTests(SimpleTestCase):
    """開放牌桌換過位子的人（2026-11-16）：畫面、復盤都看他「當時」坐的座位。
    同一個座位前一手是別人坐的，新坐下的人看那一手時不能看到別人的底牌，反過來也一樣。"""

    def test_changing_seats_never_reveals_someone_elses_hole_cards(self):
        a, b, c = MEMBER + 1, MEMBER + 2, MEMBER + 3
        settings = {**MODULE.clean_settings({"players": 3, "table": True}), "secret": {"seed": 11}}
        t, states = MODULE.new_state(settings), []
        for action in (f"sit 1 {a}", f"sit 2 {c}", "deal"):
            t = MODULE.apply(t, action)
        states.append(t)
        while not t.hand_over:
            t = MODULE.apply(t, "fold" if not t.legal()["check"] else "check")
        hand1_a = list(states[0].hole[1])
        for action in ("stand 1", f"sit 1 {b}", "deal"):
            t = MODULE.apply(t, action)
        hand2_b = list(t.hole[1])
        for code in hand1_a:  # b 看第一手（1 號位當時是 a）：看不到 a 的牌
            self.assertNotIn(code, MODULE.frame(states[0], b)["seats"][0]["cards"])
        self.assertEqual(MODULE.frame(states[0], a)["seats"][0]["cards"], hand1_a)  # a 看得到自己當時的牌
        self.assertEqual(MODULE.frame(t, b)["seats"][0]["cards"], hand2_b)
        self.assertNotEqual(MODULE.frame(t, a)["seats"][0]["cards"], hand2_b)  # a 已經下桌，看不到 b 的牌
        self.assertIsNone(MODULE.frame(t, a)["my_table_seat"])

    def test_nobody_at_an_open_table_is_called_the_player(self):
        # 2026-11-22 例行檢查：開放牌桌的 1 號位坐的是鬆兇機器人，它的思路卻寫「玩家（1 號位）棄牌」
        # （機器人名稱更寫成「玩家（1 號位）（鬆兇機器人）」）。開放牌桌沒有固定的「玩家」，一律寫座位號碼
        a = MEMBER + 1
        settings = {**MODULE.clean_settings({"players": 3, "table": True}), "secret": {"seed": 11}}
        t = MODULE.new_state(settings)
        for action in ("sit 1 lag", f"sit 2 {a}", "sit 3 agent", "deal"):
            t = MODULE.apply(t, action)
        texts = []
        while not t.hand_over:  # 機器人（forced）與引擎代下（engine_move）的思路事實
            move = MODULE.forced(t) or MODULE.engine_move(t)
            texts += [text for _, text in move["points"]]
            t = MODULE.apply(t, move["action"])
        self.assertTrue(texts)
        for text in texts:
            self.assertNotIn("玩家（1 號位）", text)

    def test_the_seat_changes_between_hands_only(self):
        a = MEMBER + 1
        settings = {**MODULE.clean_settings({"players": 3, "table": True}), "secret": {"seed": 11}}
        t = MODULE.new_state(settings)
        for action in (f"sit 1 {a}", "sit 2 agent", "deal"):
            t = MODULE.apply(t, action)
        with self.assertRaises(ValueError):
            MODULE.apply(t, "sit 3 tag")  # 一手牌進行中不能補人
        with self.assertRaises(ValueError):
            MODULE.apply(t, "stand 2")
        self.assertIsNone(t.result())  # 開放牌桌不計勝負
        self.assertFalse(MODULE.may_act(t, "sit 3 agent", a))  # 入座只由伺服器的牌桌操作送出
        self.assertEqual(MODULE.rejection(t, "stand 1"), "AI 不能換座位")



class PvpLeaveRuleTests(SimpleTestCase):
    """真人對戰 1 號位以外的真人離場（"leave N"，2026-11-16）的規則：放棄籌碼算輸，不能靠離場保住領先。"""

    def table(self):
        return MODULE.new_state({**settings_for(2, stack=2000, seed=5), "humans": [1, 2]})

    def test_leaving_between_hands_hands_the_game_to_the_host_even_when_ahead(self):
        t = self.table()
        while not t.hand_over:
            t = MODULE.apply(t, "fold" if t.to_act == 1 and not t.legal()["check"] else
                             ("check" if t.legal()["check"] else "call"))
        self.assertGreater(t.stacks[2], t.stacks[1])  # 2 號位領先（1 號位一直棄牌）
        self.assertEqual(MODULE.to_move(t), 1)  # 兩手之間輪到開桌的人發牌，2 號位照樣能離場
        self.assertTrue(MODULE.may_act(t, "leave 2", 2))
        self.assertFalse(MODULE.may_act(t, "leave 2", 1))  # 開桌的人不能替別人離場
        t = MODULE.apply(t, "leave 2")
        self.assertEqual(MODULE.outcome(t), (1, False))

    def test_mid_hand_the_leaver_must_wait_for_their_turn_and_folds(self):
        t = self.table()
        other = 2 if t.to_act == 1 else 1
        if other == 2:
            with self.assertRaises(ValueError):
                MODULE.apply(t, "leave 2")
            t = MODULE.apply(t, "call")
        t = MODULE.apply(t, "leave 2")
        self.assertTrue(t.hand_over)  # 單挑時 2 號位棄牌，這手牌由 1 號位拿下
        self.assertEqual(MODULE.outcome(t), (1, False))
        self.assertEqual(MODULE.rejection(t, "leave 2"), "AI 不能離場")


class OpponentStyleTests(SimpleTestCase):
    """撲克的對手觀察：只用對手做過的動作算入池率與加注比例，依經驗範圍判斷鬆緊、主動或被動，再給常見的應對。"""

    def hands(self, policy, n):
        """兩位真人的單挑：policy(牌局, 座位) 決定動作，打 n 手牌，回傳 (設定, 行動)。"""
        settings = {**settings_for(2, stack=4000, seed=5), "humans": [1, 2]}
        t, actions = MODULE.new_state(settings), []
        while t.hand_no <= n and not t.result():
            action = "deal" if t.hand_over else policy(t, t.to_act)
            if t.hand_over and t.hand_no == n:
                break
            t = MODULE.apply(t, action)
            actions.append(action)
        return settings, actions

    def test_a_player_who_enters_every_pot_is_called_loose(self):
        def policy(t, seat):
            legal = t.legal()
            if seat == 2:
                return "call" if legal["call"] else "check"  # bob 每手都跟，從不加注
            if t.street == 0 and legal["raise"]:
                return f"raise {legal['raise'][0]}"  # alice 翻牌前都加注，所以 bob 每手都要花錢才能玩
            return "check" if legal["check"] else "call"
        settings, actions = self.hands(policy, 8)
        text = " ".join(p for _, p in MODULE.opponent_points(settings, actions, 2, "bob（2 號位）"))
        self.assertIn("偏鬆", text)
        self.assertIn("平均牌力比較弱", text)
        self.assertIn("大多只跟注", text)

    def test_too_few_hands_say_so_instead_of_judging(self):
        def policy(t, seat):
            return "call" if t.legal()["call"] else "check"
        settings, actions = self.hands(policy, 2)
        text = " ".join(p for _, p in MODULE.opponent_points(settings, actions, 2, "bob（2 號位）"))
        self.assertIn("樣本太少", text)
        self.assertNotIn("偏鬆", text)
