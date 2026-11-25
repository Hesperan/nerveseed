"""A reply to a message must not bring the same message back at once (rc11 did: the reply moves next_look_at, and
the triggers never read it). End to end with a fake model and a fake `hermes`, plus the predicate itself.
All names, ids and texts are invented. Standard library only.
"""
import json
import os
import sys
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "test")]

import test_e2e as e2e  # noqa: E402  (sets the other paths)
from presence import triggers  # noqa: E402

H = 3600.0
NOW = e2e.NOON


class Quiet(e2e.Model):
    """think finds nothing to tell, so only the rule-made reminder can speak."""

    def complete(self, messages, **kw):
        if kw["purpose"].split("-")[1] != "think":
            return super().complete(messages, **kw)
        return types.SimpleNamespace(text=json.dumps({"agenda": [], "candidates": []}), usage=types.SimpleNamespace(
            total_tokens=10, input_tokens=5, output_tokens=5, cost_usd=0.0))


class ReplyToAReminderTest(unittest.TestCase):
    def setUp(self):
        self.w = e2e.World(self)
        self.w.model.__class__ = Quiet
        self.w.say("erinnere mich am 3.11. an die Miete")          # due the next morning
        self.w.step()
        self.w.courier()
        self.assertEqual(self.reminders(), 1)

    def reminders(self):
        return self.w.sent_text().count("(fällig ")

    def run_for(self, seconds, every=600):
        for _ in range(int(seconds // every)):
            self.w.step(every)
            self.w.courier()

    def answer(self, text):
        self.w.step(30)
        replied = self.w.t[0]
        self.w.reply(text, mid="7")
        self.run_for(360, every=120)
        return replied

    def test_without_a_reply_it_is_sent_once(self):
        self.run_for(10 * H)
        self.assertEqual(self.reminders(), 1)

    def test_not_now_is_quiet_then_comes_back_once(self):
        replied = self.answer("nicht jetzt")
        self.assertEqual(self.reminders(), 1)                      # rc11: 2, within seconds
        self.assertIn("nochmal darauf zurück", self.w.sent_text())
        self.run_for(replied + 4 * H - 120 - self.w.t[0], every=120)
        self.assertEqual(self.reminders(), 1)
        self.run_for(20 * 60, every=120)
        self.assertEqual(self.reminders(), 2)
        self.run_for(6 * H)
        self.assertEqual(self.reminders(), 2)

    def test_not_now_twice(self):
        replied = self.answer("nicht jetzt")
        self.run_for(replied + 4 * H - self.w.t[0], every=120)
        for _ in range(10):                                        # stop at the moment it comes back
            if self.reminders() == 2:
                break
            self.run_for(120, every=120)
        self.assertEqual(self.reminders(), 2)
        replied = self.answer("später")
        self.assertEqual(self.reminders(), 2)                      # rc11: 3
        self.run_for(replied + 4 * H + 600 - self.w.t[0], every=120)
        self.assertEqual(self.reminders(), 3)

    def test_that_is_wrong_is_not_sent_again(self):
        self.answer("stimmt nicht")
        self.assertEqual(self.reminders(), 1)                      # rc11: 2, within seconds
        self.run_for(12 * H)
        self.assertEqual(self.reminders(), 1)


class PredicateTest(unittest.TestCase):
    def item(self, **kw):
        base = {"id": 1, "kind": "commitment", "origin": "user", "status": "delivered", "created_at": NOW - 48 * H,
                "updated_at": NOW - 30 * H, "told_at": None, "next_look_at": NOW - 48 * H, "due_at": NOW + H}
        return dict(base, **kw)

    def eligible(self, item, at=NOW):
        return triggers.eligible(item, {"now": at, "present": True, "open_questions": 0})

    def test_untouched_item_is_due(self):
        self.assertIn("T1", self.eligible(self.item(status="open")))

    def test_snoozed_until_next_look(self):
        it = self.item(status="snoozed", told_at=NOW - 2 * H, updated_at=NOW - H, next_look_at=NOW + 3 * H)
        self.assertEqual(self.eligible(it), [])
        self.assertIn("T1", self.eligible(it, at=NOW + 3 * H + 1))

    def test_corrected_item_stays_quiet_until_told_again(self):
        it = self.item(status="open", told_at=NOW - 30 * H, updated_at=NOW - 26 * H, next_look_at=NOW - 26 * H)
        self.assertEqual(self.eligible(it), [])                    # neither due (T1) nor stalled (T3)
        it.update(updated_at=NOW - H, due_at=NOW + 2 * H)
        self.assertEqual(self.eligible(it), [])                    # a later change alone does not re-open it
        it.update(told_at=NOW - H, updated_at=NOW)                 # told again, then changed: normal again
        self.assertIn("T1", self.eligible(it))


if __name__ == "__main__":
    unittest.main()
