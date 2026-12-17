"""對局併發、復原、長局推送的回歸測試，不呼叫遠端模型。"""
import json
from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.contrib.auth.models import User
from django.db import DatabaseError, Error, IntegrityError, connections, transaction
from django.db.models.query import QuerySet
from django.test import RequestFactory, SimpleTestCase, TestCase, TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone
from autobahn.exception import Disconnected

from . import agent, operations, orchestrator, poker_cache, realtime, views
from .games import GOMOKU, HOLDEM
from .models import AiNote, Game, GamePlayer, GameSpectator, ModelRun


class ConsumerEncodingTests(SimpleTestCase):
    def test_driver_error_deadlock_and_unrelated_error(self):
        deadlock = Error("40001", "transaction was deadlocked (1205)")
        self.assertTrue(operations.is_deadlock(deadlock))
        self.assertFalse(operations.is_deadlock(Error("40001", "other failure")))
        self.assertFalse(operations.is_deadlock(Error("23000", "duplicate key (1205) (2627)")))
        self.assertFalse(operations.is_deadlock(Error("40001", "row 1205 changed")))
        self.assertTrue(operations.is_deadlock(DatabaseError("1205")))
        self.assertTrue(operations.is_deadlock(Error("[40001] deadlock victim (1205)")))
        self.assertTrue(operations.is_deadlock(Error("('40001', 'deadlock victim (1205)')")))
        self.assertFalse(operations.is_deadlock(Error("('23000', 'duplicate (1205) (2627)')")))
        self.assertFalse(operations.is_deadlock(ValueError("1205")))
        with patch.object(operations.time, "sleep"), patch.object(
                operations, "_lock_current", side_effect=[deadlock, None]) as lock:
            operations.retry_deadlock(lock)(None)
            self.assertEqual(lock.call_count, 2)
        with patch.object(operations.time, "sleep") as sleep:
            def fail():
                raise Error("40001", "other failure")
            with self.assertRaises(Error):
                operations.retry_deadlock(fail)()
            sleep.assert_not_called()

    def test_driver_error_ws_read_and_chat(self):
        consumer = realtime.GameConsumer()
        consumer.scope = {"user": None}
        consumer.game_id = 1
        consumer.close = lambda **kwargs: None
        deadlock = Error("40001", "deadlock (1205)")
        with patch.object(realtime, "seat_for", side_effect=deadlock):
            self.assertEqual(consumer._seat(), (None, None))
        consumer._closed = False
        with patch.object(consumer, "_seat", return_value=(object(), 1)), patch.object(
                operations, "chat_messages", side_effect=deadlock):
            consumer.chat_changed(None)
        self.assertTrue(consumer._closed)
        consumer._closed = False
        with patch.object(realtime, "seat_for", side_effect=Error("other")):
            with self.assertRaises(Error):
                consumer._seat()

    def test_seat_deadlock_closes_but_other_database_errors_propagate(self):
        consumer = realtime.GameConsumer()
        consumer.scope = {"user": None}
        consumer.game_id = 1
        consumer.close = lambda **kwargs: None
        with patch.object(realtime, "seat_for", side_effect=DatabaseError("1205")):
            self.assertEqual(consumer._seat(), (None, None))
        self.assertTrue(consumer._closed)
        with patch.object(realtime, "seat_for", side_effect=DatabaseError("other")):
            with self.assertRaises(DatabaseError):
                consumer._seat()

    def test_disconnect_stops_multipart_sends(self):
        consumer = realtime.GameConsumer()
        with patch.object(consumer, "send_json", side_effect=Disconnected("closed")) as send:
            consumer._send_bounded({"text": "棋" * 100000})
            consumer.chat_changed(None)
            send.assert_called_once()
        self.assertTrue(consumer._closed)

    def test_unrelated_send_error_propagates(self):
        consumer = realtime.GameConsumer()
        with patch.object(consumer, "send_json", side_effect=ValueError("bad")):
            with self.assertRaises(ValueError):
                consumer._send_legacy({"type": "update"})


class ResumeClaimTests(SimpleTestCase):
    def test_concurrent_resume_claim_and_cleanup(self):
        game = SimpleNamespace(pk=81234, id=81234, actions=["a"], finished=False, started=True,
                               started_at=None, pvp=False, game_type="gomoku", refresh_from_db=Mock())
        module = SimpleNamespace(key="gomoku")
        entered, release = Event(), Event()

        def dispatch(*args):
            entered.set()
            if not release.wait(10):
                raise TimeoutError("test dispatch timed out")
            return views.JsonResponse({"resumed": True})

        def request():
            req = RequestFactory().post("/")
            req.user = None
            return views.api_resume_ai(req, "gomoku", game.pk)

        with patch.object(views, "_module", return_value=module), patch.object(views, "_game", return_value=game), \
                patch.object(views, "_read_json", return_value={"count": 1}), \
                patch.object(views, "_agent_options", return_value=("test", 2)), \
                patch.object(views, "_json", side_effect=dispatch) as send:
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(request)
                try:
                    self.assertTrue(entered.wait(10))
                    second = pool.submit(request).result(timeout=10)
                    self.assertEqual(json.loads(second.content)["active"], True)
                finally:
                    release.set()
                self.assertTrue(json.loads(first.result(timeout=10).content)["resumed"])
            self.assertEqual(send.call_count, 1)
            self.assertFalse(operations.ai_active(game.pk))
            send.side_effect = RuntimeError("interrupted")
            with self.assertRaises(RuntimeError):
                request()
            self.assertFalse(operations.ai_active(game.pk))
            send.reset_mock()
            stale = SimpleNamespace(**{**vars(game), "actions": ["a", "b"]})
            with patch.object(views, "_game", side_effect=[game, stale]):
                response = request()
            self.assertTrue(json.loads(response.content)["refresh"])
            send.assert_not_called()
            self.assertFalse(operations.ai_active(game.pk))


class PokerCacheTests(SimpleTestCase):
    def test_checkpoint_identity_prefix_and_isolation(self):
        settings = {"table": True, "players": 2, "secret": {"seed": 42}, "names": {1001: "A"}}
        actions = ["sit 1 1001", "sit 2 agent", "deal"]
        first = poker_cache.replay(HOLDEM, 90001, settings, actions[:2])
        first.occupant.clear()
        state = poker_cache.replay(HOLDEM, 90001, settings, actions)
        cold = HOLDEM.replay(settings, actions)
        self.assertEqual(HOLDEM.frame(state, 1001), HOLDEM.frame(cold, 1001))
        for changed in ({**settings, "viewer": 1002}, {**settings, "names": {1001: "B"}},
                        {**settings, "secret": {"seed": 43}}):
            actual = poker_cache.replay(HOLDEM, 90001, changed, actions)
            self.assertEqual(HOLDEM.frame(actual, 1001), HOLDEM.frame(HOLDEM.replay(changed, actions), 1001))
        rollback = poker_cache.replay(HOLDEM, 90001, settings, actions[:1])
        self.assertEqual(rollback.occupant, HOLDEM.replay(settings, actions[:1]).occupant)


class LongIndexTests(TestCase):
    def test_long_indices_and_unique_note(self):
        game = Game.objects.create(game_type="holdem", human_seat=1)
        AiNote.objects.create(game=game, index=40000, seat=1, facts={})
        ModelRun.objects.create(game=game, index=40000, kind="agent", game_type="holdem", model="test", seconds=0)
        with self.assertRaises(IntegrityError), transaction.atomic():
            AiNote.objects.create(game=game, index=40000, seat=1, facts={})


class LongRoomLoadTests(TransactionTestCase):
    def test_twelve_room_write_and_push(self):
        from time import perf_counter

        users = [User.objects.create_user(username=f"load-seat-{i}") for i in range(16)]
        tokens = [HOLDEM.member_token(user) for user in users]
        settings = {"table": True, "players": 16}
        state = HOLDEM.new_state({**settings, "secret": {"seed": 42}})
        for action in [f"sit {i + 1} {token}" for i, token in enumerate(tokens)] + ["deal"]:
            state.apply(action)
        while len(state.actions) < 5200:
            state.apply("deal" if state.hand_over else "check" if state.legal()["check"] else "call")
        action = "deal" if state.hand_over else "check" if state.legal()["check"] else "call"
        self.assertFalse(state.hand_over)
        actor = tokens.index(state.occupant[state.to_act])
        games = []
        for room in range(12):
            game = Game.objects.create(owner=users[0], game_type="holdem", mode="pvp", human_seat=tokens[0],
                                       room_code=f"LOAD{room:02}", settings=settings, secret={"seed": 42},
                                       actions=state.actions, started_at=timezone.now() - timedelta(seconds=10))
            GamePlayer.objects.bulk_create([GamePlayer(game=game, user=user, seat=token)
                                            for user, token in zip(users, tokens)])
            games.append(game.pk)
            operations.replay_game(HOLDEM, game)

        def request(game_id):
            start = perf_counter()
            try:
                consumer = realtime.GameConsumer()
                consumer.game_id = game_id
                consumer.scope = {"query_string": b"sync=2", "user": users[actor]}
                messages = []
                consumer.base_send = lambda message: messages.append(message["text"])
                consumer.game_changed(None)
                game = Game.objects.get(pk=game_id)
                operations.play_human_move(HOLDEM, game, action, tokens[actor], users[actor])
                consumer.game_changed(None)
                updates = [json.loads(message) for message in messages]
                self.assertEqual(updates[-1]["actions"], [action])
                self.assertEqual(updates[-1]["offset"], 5200)
                return (perf_counter() - start) * 1000
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=12) as pool:
            elapsed = sorted(pool.map(request, games))
        for saved in Game.objects.filter(pk__in=games):
            self.assertEqual(len(saved.actions), 5201)
        print(f"Isolated {connections['default'].vendor}: 12 rooms, 16 seats, 5200 actions, "
              f"read/write/push p95 {elapsed[-1]:.2f} ms")


class ConsumerPayloadTests(SimpleTestCase):
    def test_sync_consumer_sends_bounded_encoded_messages(self):
        consumer = realtime.GameConsumer()
        sent = []
        consumer.base_send = lambda message: sent.append(message["text"])
        consumer._send_bounded({"type": "update", "items": [0] * 30000})
        self.assertEqual(len(sent), 1)
        self.assertLess(len(sent[0].encode()), 96000)
        sent.clear()
        data = {"type": "update", "items": ["棋"] * 30000}
        consumer._send_bounded(data)
        self.assertTrue(all(len(message.encode()) < 100000 for message in sent))
        parts = [json.loads(message) for message in sent]
        self.assertTrue(parts[-1]["last"])
        self.assertEqual(json.loads("".join(part["text"] for part in parts)), data)

    def test_legacy_format_and_upgrade(self):
        consumer = realtime.GameConsumer()
        sent = []
        consumer.base_send = lambda message: sent.append(json.loads(message["text"]))
        consumer.close = lambda **kwargs: sent.append(kwargs)
        consumer._send_legacy({"type": "update", "frames": [1], "actions": []})
        self.assertEqual(sent[0]["frames"], [1])
        consumer._send_legacy({"type": "update", "frames": ["x" * 900000]})
        self.assertEqual(sent[1]["type"], "upgrade")
        self.assertEqual(sent[2]["code"], 1009)


class ConcurrentWrites(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_move_and_room_lock_use_independent_connections(self):
        host = User.objects.create_user("owner")
        guest = User.objects.create_user("guest")

        def submit(pk, barrier, lock):
            try:
                game = Game.objects.get(pk=pk)
                barrier.wait(timeout=10)
                if lock:
                    operations.set_room_lock(game, host, True)
                else:
                    operations.play_human_move(GOMOKU, game, "H8", 1, guest)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            for _ in range(15):
                game, _ = operations.start_game(GOMOKU, 2, {}, host, "pvp")
                operations.join_game(game.room_code, guest)
                game.started_at = timezone.now()
                game.save(update_fields=["started_at"])
                barrier = Barrier(2)
                tasks = [pool.submit(submit, game.pk, barrier, lock) for lock in (True, False)]
                for task in tasks:
                    task.result(timeout=30)
                game.refresh_from_db()
                self.assertTrue(game.room_password)
                self.assertEqual(game.actions, ["H8"])


class StabilityTests(TestCase):
    def test_with_user_retries_seat_read_only(self):
        seat_of = Game.seat_of
        calls = []

        def flaky_seat(game, user):
            calls.append(1)
            if len(calls) == 1:
                raise Error("40001", "deadlock victim (1205)")
            return seat_of(game, user)

        with patch.object(Game, "seat_of", flaky_seat), patch.object(operations.time, "sleep"):
            ctx = views._with_user(SimpleNamespace(user=self.host), {"game": self.game})
        self.assertEqual(ctx["seat"], self.game.human_seat)
        self.assertEqual(len(calls), 2)

    def test_summary_nested_read_exhaustion_is_bounded(self):
        self.game.ended = True
        for error, expected in ((Error("40001", "deadlock (1205)"), 3), (Error("23000", "bad"), 1)):
            with patch.object(Game, "next_round_id", side_effect=error) as read, \
                    patch.object(operations.time, "sleep"):
                with self.assertRaises(Error):
                    self.game.summary()
                self.assertEqual(read.call_count, expected)

    def test_exhausted_summary_does_not_repeat_committed_write(self):
        fetch = QuerySet._fetch_all
        attempts = []

        def failing_fetch(query):
            if query.model is GameSpectator and query.query.order_by == ("joined_at", "id"):
                attempts.append(1)
                raise Error("40001", "deadlock victim (1205)")
            return fetch(query)

        def direct(kind, ctx):
            spec = orchestrator.REQUESTS[kind]
            spec.fallback(ctx)
            return spec.respond(ctx), {"by": "direct"}

        with patch.object(QuerySet, "_fetch_all", failing_fetch), patch.object(operations.time, "sleep"), \
                patch.object(orchestrator, "handle", side_effect=direct), \
                patch.object(operations, "set_room_lock", wraps=operations.set_room_lock) as write, \
                patch("arena.views.realtime.notify") as notify:
            response = self.client.post(f"/api/gomoku/games/{self.game.pk}/lock/", {"lock": True},
                                        content_type="application/json")
        self.assertEqual(response.status_code, 503)
        self.assertIn("請勿重複送出", response.json()["error"])
        self.assertEqual(len(attempts), 3)
        write.assert_called_once()
        notify.assert_not_called()
        self.game.refresh_from_db()
        self.assertTrue(self.game.room_password)

    def test_post_write_summary_retries_without_repeating_room_mutations(self):
        host = self.host
        guest = User.objects.create_user(username="room-guest")
        game, _ = operations.start_game(GOMOKU, 1, {}, host, "pvp")
        operations.join_game(game.room_code, guest)
        fetch = QuerySet._fetch_all
        failures = []

        def flaky_fetch(query):
            if query.model is GameSpectator and query.query.order_by == ("joined_at", "id") and not failures:
                failures.append(1)
                raise Error("40001", "deadlock victim (1205)")
            return fetch(query)

        def direct(kind, ctx):
            spec = orchestrator.REQUESTS[kind]
            spec.fallback(ctx)
            return spec.respond(ctx), {"by": "direct"}

        cases = [(host, "lock", {"lock": True}, "set_room_lock"),
                 (guest, "seat", {"seat": 0}, "move_player"),
                 (guest, "leave", {}, "leave_room")]
        for user, endpoint, payload, mutation in cases:
            self.client.force_login(user)
            failures.clear()
            with patch.object(QuerySet, "_fetch_all", flaky_fetch), patch.object(operations.time, "sleep"), \
                    patch.object(orchestrator, "handle", side_effect=direct), \
                    patch.object(operations, mutation, wraps=getattr(operations, mutation)) as write, \
                    patch("arena.views.health.current", return_value=None), patch("arena.views.realtime.notify") as notify:
                response = self.client.post(f"/api/gomoku/games/{game.pk}/{endpoint}/", payload,
                                            content_type="application/json")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(failures, [1])
            write.assert_called_once()
            notify.assert_called_once()
        game.refresh_from_db()
        self.assertTrue(game.room_password)
        self.assertFalse(game.players.filter(user=guest).exists())
        self.assertFalse(game.spectators.filter(user=guest).exists())

    def test_resume_during_countdown_and_lobby(self):
        path = f"/api/gomoku/games/{self.game.pk}/resume_ai/"
        self.game.started_at = None
        self.game.save(update_fields=["started_at"])
        with patch("arena.views._json") as dispatch:
            lobby = self.client.post(path, {"count": 0}, content_type="application/json").json()
            self.assertNotIn("retry_after", lobby)
            self.game.started_at = timezone.now() + timedelta(seconds=5)
            self.game.save(update_fields=["started_at"])
            countdown = self.client.post(path, {"count": 0}, content_type="application/json").json()
            self.assertEqual(countdown["retry_after"], 3)
            dispatch.assert_not_called()

    def setUp(self):
        self.host = User.objects.create_user("host")
        self.client.force_login(self.host)
        self.game, _ = operations.start_game(GOMOKU, 1, {}, self.host, "pvp")
        operations.set_ai_seat(GOMOKU, self.game, self.host, 2, True)
        self.game.started_at = timezone.now()
        self.game.save(update_fields=["started_at"])

    def test_stale_move_preserves_lock_and_queue_and_cannot_replay(self):
        stale = Game.objects.get(pk=self.game.pk)
        operations.set_room_lock(self.game, self.host, True)
        Game.objects.filter(pk=self.game.pk).update(table={"queue": [1]})
        operations.play_human_move(GOMOKU, self.game, "H8", 1)
        with self.assertRaises(ValueError):
            operations.play_human_move(GOMOKU, stale, "I8", 1)
        self.game.refresh_from_db()
        self.assertTrue(self.game.room_password)
        self.assertEqual(self.game.table, {"queue": [1]})
        self.assertEqual(self.game.actions, ["H8"])

    @staticmethod
    def decision(*args):
        return dict(action="H9", facts={"points": []}, narration=None, fallback=False, run=None)

    def test_move_deadlock_after_save_rechecks_original(self):
        self.game.started_at = timezone.now() - timedelta(seconds=10)
        self.game.save(update_fields=["started_at"])
        with patch.object(operations.time, "sleep"), patch.object(
                operations, "_open_next_round", side_effect=[Error("('40001', 'deadlock (1205)')"), None]):
            operations.play_human_move(GOMOKU, self.game, "H8", 1)
        self.game.refresh_from_db()
        self.assertEqual(self.game.actions, ["H8"])

    def test_ai_deadlock_after_save_keeps_run_data(self):
        self.game.started_at = timezone.now() - timedelta(seconds=10)
        self.game.save(update_fields=["started_at"])
        operations.play_human_move(GOMOKU, self.game, "H8", 1)
        save = operations._save_and_hide
        calls = []

        def fail_once(*args):
            result = save(*args)
            calls.append(1)
            if len(calls) == 1:
                raise DatabaseError("1205")
            return result

        with patch.object(operations.time, "sleep"), patch.object(
                operations.agent, "agent_move", side_effect=self.decision), patch.object(
                operations, "_save_and_hide", side_effect=fail_once):
            operations.run_ai_turns(GOMOKU, self.game, None, 2, 1)
        self.game.refresh_from_db()
        self.assertEqual(self.game.actions, ["H8", "H9"])
        self.assertEqual(len(calls), 2)

    def test_ai_does_not_overwrite_other_writes_during_thinking(self):
        operations.play_human_move(GOMOKU, self.game, "H8", 1)

        def concurrent(*args):
            Game.objects.filter(pk=self.game.pk).update(table={"leaving": [2]})
            return self.decision()

        with patch.object(agent, "agent_move", side_effect=concurrent):
            operations.run_ai_turns(GOMOKU, self.game, None, 2, 1)
        self.game.refresh_from_db()
        self.assertEqual(self.game.table, {"leaving": [2]})
        self.assertEqual(self.game.actions, ["H8", "H9"])
        self.assertEqual(self.game.ai_notes.get().index, 1)

    def test_ai_result_discarded_if_position_changed(self):
        operations.play_human_move(GOMOKU, self.game, "H8", 1)

        def concurrent(*args):
            Game.objects.filter(pk=self.game.pk).update(actions=["H8", "I8"])
            return self.decision()

        with patch.object(agent, "agent_move", side_effect=concurrent):
            self.assertEqual(operations.run_ai_turns(GOMOKU, self.game, None, 2, 1), [])
        self.assertFalse(self.game.ai_notes.exists())
        self.assertEqual(self.game.actions, ["H8", "I8"])

    @patch.object(orchestrator, "_chat", side_effect=OSError("offline"))
    def test_interrupted_ai_turn_resumes_once(self, _chat):
        solo, _ = operations.start_game(GOMOKU, 1, {}, self.host)
        for game in (solo, self.game):
            operations.play_human_move(GOMOKU, game, "H8", 1)
            path = f"/api/gomoku/games/{game.id}/"
            self.assertTrue(self.client.get(path + "?live=1").json()["needs_ai"])
            with patch.object(agent, "agent_move", side_effect=self.decision) as move:
                for _ in range(2):
                    response = self.client.post(path + "resume_ai/", {"count": 1}, content_type="application/json")
                    self.assertEqual(response.status_code, 200)
                self.assertEqual(move.call_count, 1)
            game.refresh_from_db()
            self.assertEqual(game.actions, ["H8", "H9"])
            self.assertEqual(game.ai_notes.count(), 1)

    def test_deadlock_retry_is_bounded(self):
        with patch.object(operations.time, "sleep") as sleep:
            for number, attempts in ((1205, 3), (999, 1)):
                with patch.object(operations, "_lock_current", side_effect=DatabaseError(str(number))) as lock:
                    with self.assertRaises(DatabaseError):
                        operations._deal(HOLDEM, self.game, 0)
                    self.assertEqual(lock.call_count, attempts)
            self.assertEqual(sleep.call_count, 2)

    def test_resume_fast_path_and_marker_cleanup(self):
        self.game.started_at = timezone.now() - timedelta(seconds=10)
        self.game.save(update_fields=["started_at"])
        operations.play_human_move(GOMOKU, self.game, "H8", 1)
        path = f"/api/gomoku/games/{self.game.pk}/resume_ai/"
        with self.assertRaises(ValueError):
            with operations.ai_in_flight(self.game.pk):
                with operations.ai_in_flight(self.game.pk):
                    with patch("arena.views._json") as dispatch:
                        response = self.client.post(path, {"count": 1}, content_type="application/json")
                        self.assertTrue(response.json()["active"])
                        dispatch.assert_not_called()
                self.assertTrue(operations.ai_active(self.game.pk))
                raise ValueError("interrupted")
        self.assertFalse(operations.ai_active(self.game.pk))
        with patch("arena.views._json") as dispatch:
            response = self.client.post(path, {"count": 0}, content_type="application/json")
            self.assertTrue(response.json()["refresh"])
            dispatch.assert_not_called()

    def test_bounded_fragments_reassemble(self):
        consumer = realtime.GameConsumer()
        parts = []
        consumer.send_json = parts.append
        data = {"type": "update", "text": "棋局" * 100000}
        consumer._send_bounded(data)
        self.assertTrue(parts[-1]["last"])
        self.assertTrue(all(len(json.dumps(p)) < 100000 for p in parts))
        self.assertEqual(json.loads("".join(p["text"] for p in parts)), data)

    def test_rejected_reason_logs_category_not_prompt(self):
        with self.assertLogs("arena.agent", level="INFO") as logged:
            result = agent._narration(GOMOKU, "選 H9", [("引擎估計", "H8")], [],
                                      {"name": "mock", "label": "mock"}, 0)
        self.assertIsNone(result["key"])
        self.assertNotIn("H9", str(logged.output))

    def test_long_table_delta_reconnect_and_privacy(self):
        game, _ = operations.start_game(HOLDEM, 1, {"players": 12}, self.host, "pvp")
        token = HOLDEM.member_token(self.host)
        game.actions = [f"sit 1 {token}"] + [f"sit {i} agent" for i in range(2, 13)] + ["deal"]
        game.started_at = timezone.now()
        state = HOLDEM.replay(operations.settings_of(game), game.actions)
        self.assertEqual(HOLDEM.public_notes(state, [{"index": -1}, {"index": 999}]), [])
        consumer = realtime.GameConsumer()
        consumer.seat = token
        sizes = []
        for _ in range(510):
            action = "deal" if state.hand_over else "check" if state.legal()["check"] else "call"
            state = HOLDEM.apply(state, action)
            game.actions.append(action)
            update = consumer.live_update(HOLDEM, game, self.host)
            if sizes:
                self.assertEqual(update["actions"], [action])
            sizes.append(len(json.dumps(update)))
        self.assertLess(max(sizes), 96000)
        self.assertEqual(update["frame"], HOLDEM.frame(state, token))
        spectator = realtime.GameConsumer()
        spectator.seat = None
        snapshot = spectator.live_update(HOLDEM, game, self.host)
        self.assertEqual(snapshot["offset"], 0)
        self.assertEqual(snapshot["frame"], HOLDEM.frame(state, None))
        self.assertLess(len(json.dumps(snapshot)), 96000)
        game.game_type = HOLDEM.key
        for seat in (token, None):
            connection = realtime.GameConsumer()
            connection.game_id = game.pk
            connection.scope = {"query_string": b"sync=2", "user": self.host}
            sent = []
            connection.send = lambda **kwargs: sent.append(json.loads(kwargs["text_data"]))
            with patch.object(realtime, "seat_for", return_value=(game, seat)):
                connection.game_changed(None)
                connection.game_changed(None)
            self.assertEqual(sent[0]["offset"], 0)
            self.assertEqual(sent[0]["frame"], HOLDEM.frame(state, seat))
            self.assertEqual(sent[1]["offset"], len(game.actions))
            self.assertEqual(sent[1]["actions"], [])
            other_seat = None if seat is not None else token
            with patch.object(realtime, "seat_for", return_value=(game, other_seat)):
                connection.game_changed(None)
            self.assertEqual(sent[2]["offset"], 0)
            self.assertEqual(sent[2]["frame"], HOLDEM.frame(state, other_seat))
        print(f"12 seats / 510 updates: max {max(sizes)} bytes, reconnect {len(json.dumps(snapshot))} bytes")
