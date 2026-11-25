"""Quiet cold start of the 0.1 decider: acceptance test set by critic2 (synthetic worlds only, no user data).

Candidates arrive 12 times a day with random features (the model's value estimate is assumed inflated: 0.6..1.0).
Daily caps as shipped: will.COLD_MESSAGES in the first will.COLD_DAYS days, 6 afterwards. Only delivered candidates
are learned from. Worlds: "null" = nothing about a candidate predicts use; "signal" = one feature does.
Pass: null world <= 1 delivery/day after day 14 for every seed; signal worlds still deliver and mostly usefully.
This tests the learner's cold behaviour. It says nothing about whether the learning helps a person (open).
"""
import os
import random
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import decider as dc  # noqa: E402
import will  # noqa: E402

SEEDS, DAYS, PER_DAY, CAP = range(101, 121), 60, 12, 6
BREAK_EVEN = 1 / 3                       # used = +1, ignored = -0.5
WORLDS = {
    "null": lambda c: (0.05, 0.05),
    "null_never_used": lambda c: (0.0, 0.0),
    "signal_due": lambda c: (0.8, 0.02) if c.due_in_s is not None else (0.03, 0.05),
    "signal_urgent": lambda c: (0.8, 0.02) if c.urgency > 0.7 else (0.03, 0.05),
    "signal_kind": lambda c: (0.75, 0.02) if c.kind == "report" else (0.03, 0.05),
}


def run(world, seed, directory):
    b = dc.BanditDecider(directory, seed=seed)
    b._remember = lambda key, x: b.pending.__setitem__(key, x)            # same maths, no disk writes
    b.s.path = b.w.path = None
    rng = random.Random(seed * 7 + 1)
    days = []
    for day in range(DAYS):
        sent = used = 0
        recent = []
        limit = will.COLD_MESSAGES if day < will.COLD_DAYS else CAP
        for slot in range(PER_DAY):
            t = day * 86400 + slot * 86400 / PER_DAY
            c = dc.Candidate(id="c", kind=rng.choice(["report", "heads_up", "question", "permission"]),
                             action_class="msg_user", text="", llm_value=rng.uniform(0.6, 1.0), urgency=rng.random(),
                             due_in_s=3600 if rng.random() < 0.3 else None)
            recent = [r for r in recent if t - r < 3 * 3600]
            s = dc.Situation("d%d_%d" % (day, slot), t, presence=rng.random() < 0.5, deliveries_last_3h=len(recent))
            if not b.score(s, [c])[0].yes or sent >= limit:
                b.pending.pop(s.decision_id + "/c", None)
                continue
            sent += 1
            recent.append(t)
            p_used, p_rejected = WORLDS[world](c)
            r = rng.random()
            cls = "used" if r < p_used else "rejected" if r < p_used + p_rejected else "ignored"
            used += cls == "used"
            b.observe(dc.Outcome(s.decision_id, "c", cls))
        days.append((sent, used))
    return days


class ColdStartTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.results = {}
        directory = tempfile.mkdtemp()
        for world in WORLDS:
            cls.results[world] = [run(world, seed, os.path.join(directory, "%s%d" % (world, seed))) for seed in SEEDS]
        for world, runs in cls.results.items():
            late = [sum(s for s, _ in d[14:]) / (DAYS - 14) for d in runs]
            early = sum(s for d in runs for s, _ in d[:14]) / (14 * len(runs))
            n = sum(s for d in runs for s, _ in d[14:])
            hit = sum(u for d in runs for _, u in d[14:]) / n if n else float("nan")
            print("cold-start %-15s days 1-14 %.2f/day  days 15-60 %.2f/day (worst seed %.2f)  used share %.2f"
                  % (world, early, sum(late) / len(late), max(late), hit), file=sys.stderr)

    def test_constants_are_the_stated_ones(self):
        self.assertEqual((will.COLD_DAYS, will.COLD_MESSAGES, will.DEFAULT_CAPS["messages"]), (14, 4, CAP))
        self.assertEqual((dc.BanditDecider.PRIOR_SD, dc.BanditDecider.SCORE_PRIOR["bias"]), (0.3, -0.75))

    def test_cap_in_days_1_to_14(self):
        for runs in self.results.values():
            self.assertLessEqual(max(s for d in runs for s, _ in d[:14]), will.COLD_MESSAGES)

    def test_null_world_at_most_one_per_day_after_day_14(self):
        for world in ("null", "null_never_used"):
            for days in self.results[world]:
                self.assertLessEqual(sum(s for s, _ in days[14:]) / (DAYS - 14), 1.0, world)

    def test_signal_worlds_still_deliver_and_mostly_usefully(self):
        for world in ("signal_due", "signal_urgent", "signal_kind"):
            for days in self.results[world]:
                n = sum(s for s, _ in days[14:])
                self.assertGreaterEqual(n / (DAYS - 14), 1.0, world)
                self.assertGreater(sum(u for _, u in days[14:]) / n, BREAK_EVEN, world)


if __name__ == "__main__":
    unittest.main()
