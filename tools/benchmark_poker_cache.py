"""Offline open-table replay benchmark. No database or network access."""
import argparse
import statistics
import time
from concurrent.futures import ThreadPoolExecutor

from arena import poker_cache
from holdem.module import MODULE


def percentile95(values):
    return sorted(values)[max(0, (95 * len(values) + 99) // 100 - 1)]


def timed(fn):
    start = time.perf_counter()
    fn()
    return (time.perf_counter() - start) * 1000


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--actions", type=int, default=5200)
    args = parser.parse_args()
    settings = {"table": True, "players": 16, "secret": {"seed": 42}}
    state = MODULE.new_state(settings)
    for action in [f"sit {seat} agent" for seat in range(1, 17)] + ["deal"]:
        state.apply(action)
    while len(state.actions) < args.actions:
        action = "deal" if state.hand_over else "check" if state.legal()["check"] else "call"
        state.apply(action)
    actions = list(state.actions)
    cold = [timed(lambda: MODULE.replay(settings, actions)) for _ in range(3)]
    poker_cache.replay(MODULE, 0, settings, actions[:-30])
    warm = [timed(lambda end=end: poker_cache.replay(MODULE, 0, settings, actions[:end]))
            for end in range(len(actions) - 29, len(actions) + 1)]
    actual = poker_cache.replay(MODULE, 0, settings, actions)
    assert MODULE.frame(actual, None) == MODULE.frame(state, None)
    for room in range(12):
        poker_cache.replay(MODULE, room + 1, settings, actions[:-1])

    def room_request(room):
        return timed(lambda: poker_cache.replay(MODULE, room + 1, settings, actions))

    with ThreadPoolExecutor(max_workers=12) as pool:
        load = list(pool.map(room_request, range(12)))
    print(f"16 seats / {len(actions)} actions: cold median {statistics.median(cold):.2f} ms")
    print(f"warm p95 {percentile95(warm):.2f} ms; 12-room p95 {percentile95(load):.2f} ms")


if __name__ == "__main__":
    main()
