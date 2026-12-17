"""Bounded in-process checkpoints for open tables. Private state never leaves memory."""
import hashlib
import json
from collections import OrderedDict
from threading import Lock

_entries = OrderedDict()
_lock = Lock()
MAX_TABLES = 16
MAX_ACTIONS = 20000


def replay(module, game_id, settings, actions):
    if not settings.get("table") or module.key != "holdem" or len(actions) > MAX_ACTIONS:
        return module.replay(settings, actions)
    # Includes seed, viewer and names. A changed identity cannot reuse a checkpoint.
    identity = hashlib.sha256(json.dumps(settings, sort_keys=True, ensure_ascii=True).encode()).digest()
    key = (game_id, identity)
    prefix = tuple(actions)
    with _lock:
        entry = _entries.get(key)
        if entry and prefix[:len(entry[0])] == entry[0]:
            _entries.move_to_end(key)
            previous, cached = entry
            state = cached.copy()
        else:
            previous, state = (), None
    if state is None:
        state = module.replay(settings, prefix)
    else:
        for action in prefix[len(previous):]:
            if module.outcome(state):
                raise ValueError("對局已結束，不能再繼續")
            state = module.apply(state, action)
    with _lock:
        current = _entries.get(key)
        if not current or len(current[0]) <= len(prefix) or current[0][:len(prefix)] != prefix:
            _entries[key] = (prefix, state.copy())
            _entries.move_to_end(key)
        while len(_entries) > MAX_TABLES:
            _entries.popitem(last=False)
    return state
