from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.utils import timezone

from . import review_jobs
from .models import Game


class ReviewJobTests(SimpleTestCase):
    def test_game_thresholds(self):
        self.assertEqual([review_jobs.threshold(key) for key in ("chess", "weiqi", "gomoku", "xiangqi", "holdem")],
                         [50, 50, 80, 80, 80])

    def setUp(self):
        self.ctx = {"user": SimpleNamespace(pk=1), "seat": 1,
                    "game": SimpleNamespace(pk=2, game_type="gomoku", actions=["a"], updated_at=timezone.now())}
        review_jobs._jobs.clear()
        self.addCleanup(review_jobs._jobs.clear)

    @patch("arena.review_jobs._pool.submit")
    def test_dedup_and_scope(self, submit):
        token = review_jobs.start(self.ctx)
        self.assertEqual(token, review_jobs.start(self.ctx))
        submit.assert_called_once()
        self.assertEqual(review_jobs.poll(token, self.ctx)["status"], "queued")
        for changed in ({**self.ctx, "seat": 2}, {**self.ctx, "user": SimpleNamespace(pk=3)}):
            self.assertEqual(review_jobs.poll(token, changed)["status"], "error")
        self.ctx["game"].actions.append("b")
        self.assertEqual(review_jobs.poll(token, self.ctx)["status"], "error")

    @patch("arena.review_jobs._pool.submit")
    @patch("arena.review_jobs.orchestrator.handle", return_value=({"moments": [], "overall": ""}, {"by": "direct"}))
    def test_completion(self, handle, submit):
        token = review_jobs.start(self.ctx)
        review_jobs._run(token, self.ctx)
        self.assertEqual(review_jobs.poll(token, self.ctx)["status"], "done")
        handle.assert_called_once_with("review", self.ctx)

    @patch("arena.review_jobs._pool.submit")
    @patch("arena.review_jobs.orchestrator.handle", side_effect=ValueError("failure"))
    def test_failure_can_retry(self, handle, submit):
        token = review_jobs.start(self.ctx)
        review_jobs._run(token, self.ctx)
        self.assertEqual(review_jobs.poll(token, self.ctx)["status"], "error")
        self.assertNotEqual(token, review_jobs.start(self.ctx))

    @patch("arena.review_jobs._pool.submit")
    def test_expiry_and_restart(self, submit):
        token = review_jobs.start(self.ctx)
        review_jobs._jobs[token].update(status="done", time=0)
        self.assertEqual(review_jobs.poll(token, self.ctx)["status"], "error")
        self.assertEqual(review_jobs.poll("missing", self.ctx)["status"], "error")


class ReviewEndpointTests(TestCase):
    def test_chess_background_threshold(self):
        owner = User.objects.create_user(username="threshold-owner")
        game = Game.objects.create(owner=owner, game_type="chess", human_seat=1, ended=True, actions=["a"] * 50)
        self.client.force_login(owner)
        with patch("arena.review_jobs._pool.submit"):
            response = self.client.get(f"/api/chess/games/{game.pk}/review/", {"background": 1})
        self.assertEqual(response.status_code, 202)

    def test_permissions_rechecked_on_poll(self):
        owner = User.objects.create_user(username="review-owner")
        other = User.objects.create_user(username="review-other")
        game = Game.objects.create(owner=owner, game_type="gomoku", human_seat=1, ended=True, actions=["a"] * 80)
        self.client.force_login(owner)
        path = f"/api/gomoku/games/{game.pk}/review/"
        with patch("arena.review_jobs._pool.submit"):
            response = self.client.get(path, {"background": "1"})
        self.assertEqual(response.status_code, 202)
        token = response.json()["job"]
        self.client.force_login(other)
        self.assertEqual(self.client.get(path, {"job": token}).status_code, 404)


class ReviewWorkerTests(TransactionTestCase):
    def test_worker_completes(self):
        from time import monotonic, sleep

        user = User.objects.create_user(username="worker-test")
        game = Game.objects.create(owner=user, game_type="gomoku", human_seat=1, ended=True)
        ctx = {"user": user, "game": game, "seat": 1}
        with patch("arena.review_jobs.orchestrator.handle", return_value=({"moments": [], "overall": ""}, {"by": "direct"})), \
                patch("arena.review_jobs.health.current", return_value=None):
            token = review_jobs.start(ctx)
            deadline = monotonic() + 10
            while monotonic() < deadline:
                result = review_jobs.poll(token, ctx)
                if result["status"] in ("done", "error"):
                    break
                sleep(0.02)
            self.assertEqual(result["status"], "done")
