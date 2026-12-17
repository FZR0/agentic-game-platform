"""Bounded, process-local review jobs. Tokens expire and cannot survive a restart."""
import logging
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from time import monotonic
from uuid import uuid4

from django.db import close_old_connections, connections

from . import health, orchestrator

THRESHOLD = 80
GAME_THRESHOLDS = {"chess": 50, "weiqi": 50}
TTL = 1800
CAPACITY = 32
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="review")
_lock = Lock()
_jobs = OrderedDict()


def threshold(game_type):
    return GAME_THRESHOLDS.get(game_type, THRESHOLD)


def version(game):
    return (game.updated_at, len(game.actions))


def _prune(now):
    for token, job in list(_jobs.items()):
        if job["status"] in ("done", "error") and now - job["time"] > TTL:
            del _jobs[token]


def _run(token, ctx):
    close_old_connections()
    try:
        with _lock:
            _jobs[token]["status"] = "running"
        data, handled = orchestrator.handle("review", ctx)
        result = {**data, "handled": handled, "ai_problem": health.current()}
        with _lock:
            _jobs[token].update(status="done", result=result, time=monotonic())
    except Exception:
        logging.getLogger(__name__).exception("背景復盤失敗，對局 %s", ctx["game"].pk)
        with _lock:
            _jobs[token].update(status="error", time=monotonic())
    finally:
        connections.close_all()


def start(ctx):
    game = ctx["game"]
    key = (ctx["user"].pk, game.pk, game.game_type, ctx["seat"], version(game))
    with _lock:
        _prune(monotonic())
        for token, job in _jobs.items():
            if job["key"] == key and job["status"] != "error":
                return token
        if len(_jobs) >= CAPACITY:
            for token, job in list(_jobs.items()):
                if job["status"] in ("done", "error"):
                    del _jobs[token]
                    break
            else:
                raise ValueError("復盤工作繁忙，請稍後重試")
        token = uuid4().hex
        _jobs[token] = {"key": key, "status": "queued", "time": monotonic()}
        try:
            _pool.submit(_run, token, ctx)
        except RuntimeError:
            del _jobs[token]
            raise ValueError("復盤服務暫時無法使用，請稍後重試")
        return token


def poll(token, ctx):
    game = ctx["game"]
    key = (ctx["user"].pk, game.pk, game.game_type, ctx["seat"], version(game))
    with _lock:
        _prune(monotonic())
        job = _jobs.get(token)
        if not job or job["key"] != key:
            return {"status": "error", "error": "復盤工作已失效或對局已更新，請重新復盤"}
        if job["status"] == "done":
            return {"status": "done", **job["result"]}
        if job["status"] == "error":
            return {"status": "error", "error": "復盤分析失敗，請重試"}
        return {"status": job["status"], "job": token}
