"""egress choke point tests (plans/N2b_plugin_delta.md §4 a–e). Standard library only."""
import json
import os
import random
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import egress as eg  # noqa: E402

KEY = b"k" * 32
CANARY = "CANARY-7f3a-secret-Acme-Rechnung"
T = 1_800_000_000.0


def rvec(seed=0):
    r = random.Random(seed)
    return [r.uniform(-1, 1) for _ in range(eg.VEC_DIM)]


def events(n=5):
    return [{"id": i + 1, "ts": T + i, "source": "telegram", "session_id": f"sess-{CANARY}-{i}",
             "kind": "user_message", "category": "ok" if i % 2 == 0 else "private", "cron_linked": i == 3,
             "cloud_ok": i != 2, "vec": rvec(i), "text": CANARY, "title": CANARY, "chat_id": "555000111"}
            for i in range(n)]


def cands():
    return [{"id": 7, "kind": "report", "action_class": "A", "category": "ok", "vec": rvec(9), "llm_value": 0.7,
             "urgency": 0.2,
             "age_s": 3600, "due_in_s": None, "text": CANARY, "why_now": CANARY}]


def all_frames():
    return [eg.event_frame(events(), KEY),
            eg.wake_frame(11, T, "active", 0.8, 5, 1, 2),
            eg.score_frame(12, T, "idle", cands()),
            eg.outcome_frame(12, 7, "used", 0.6, {"replied": True, "latency_s": 120, "intent": "positive",
                                                  "continued": True, "referenced_later": False, "max_sim": 0.4,
                                                  "world_changed": False, "reply_text": CANARY}, T + 99),
            eg.frame("hints", {"ts": T}), eg.frame("delete_me", {"confirm": True})]


class EgressTest(unittest.TestCase):
    def test_a_canary_never_in_bytes(self):
        for f in all_frames():
            data = eg.encode(f)
            for needle in (CANARY, "CANARY", "555000111", "sess-", "Acme"):
                self.assertNotIn(needle.encode(), data)

    def test_b_every_string_safe_alphabet(self):
        for f in all_frames():
            for s in eg._walk_strings(json.loads(eg.encode(f))):
                self.assertRegex(s, eg.SAFE_RE)

    def test_c_d_vec_only_for_ok_and_cloud_ok(self):
        out = eg.event_frame(events(), KEY)["body"]["events"]
        self.assertEqual([e["event_id"] for e in out], ["ev_1", "ev_3", "ev_5"])   # private ones are not there
        self.assertIsNotNone(out[0]["vec"])           # ok + cloud_ok
        self.assertIsNone(out[1]["vec"])              # ok but cloud_ok off
        self.assertTrue(all(len(e["vec"]) == 64 for e in out if e["vec"]))
        sys_ev = dict(events(1)[0], category="system")
        self.assertIsNone(eg.event_frame([sys_ev], KEY)["body"]["events"][0]["vec"])
        bad = eg.event_frame(events(1), KEY)
        bad["body"]["events"][0]["category"] = "system"
        with self.assertRaises(eg.EgressError):       # vector with a non-ok category
            eg.encode(bad)

    def test_g_private_work_unknown_leave_no_trace(self):
        evs = [dict(events(1)[0], id=i + 1, category=c, session_id="s-%d" % i)
               for i, c in enumerate(("private", "work", "intimate", None))]
        self.assertEqual(eg.event_frame(evs, KEY)["body"]["events"], [])
        cs = [dict(cands()[0], category=c) for c in ("private", "work", None)]
        self.assertEqual(eg.score_frame(1, T, "active", cs)["body"]["candidates"], [])
        for word in ("private", "work"):
            f = eg.event_frame(events(1), KEY)
            f["body"]["events"][0].update(category=word, vec=None)
            with self.assertRaises(eg.EgressError):
                eg.encode(f)
        for fr in all_frames():
            data = eg.encode(fr)
            for needle in (b'"private"', b'"work"'):
                self.assertNotIn(needle, data)
        self.assertEqual(eg.outcome_frame(1, 2, "used", 1.2, {}, T)["body"]["reward"], 1.2)
        self.assertEqual(eg.outcome_frame(1, 2, "used", 5, {}, T)["body"]["reward"], 1.2)
        eg.encode(eg.outcome_frame(1, 2, "used", 1.2, {}, T))

    def test_e_validate_refuses_unknown_field_and_bad_shapes(self):
        good = eg.wake_frame(1, T, "active", 1, 0, 0, 0)
        bad = json.loads(json.dumps(good)); bad["body"]["note"] = "hello"
        with self.assertRaises(eg.EgressError):
            eg.encode(bad)
        bad = json.loads(json.dumps(good)); bad["extra"] = 1
        with self.assertRaises(eg.EgressError):
            eg.encode(bad)
        sc = eg.score_frame(2, T, "active", cands()); sc["body"]["candidates"][0]["vec"] = rvec()[:32]
        with self.assertRaises(eg.EgressError):
            eg.encode(sc)
        ev = eg.event_frame(events(1), KEY); ev["body"]["events"][0]["kind"] = "Lass das bitte"
        with self.assertRaises(eg.EgressError):
            eg.encode(ev)
        with self.assertRaises(eg.EgressError):
            eg.vec([0.1] * 384)                        # raw encoder space never leaves

    def test_decode_is_independent_second_check(self):
        data = eg.encode(eg.wake_frame(3, T, "away", 0.5, 1, 1, 0))
        self.assertEqual(eg.decode(data)["endpoint"], "wake")
        tampered = data.replace(b'"away"', b'"I am away, mail Kim"')
        with self.assertRaises(eg.EgressError):
            eg.decode(tampered)
        with self.assertRaises(eg.EgressError):
            eg.decode(b"x" * (eg.MAX_FRAME + 1))

    def test_nan_bool_and_range(self):
        f = eg.wake_frame(4, T, "active", 0.5, 1, 1, 0)
        for k, v in (("n_open", True), ("budget_left", float("nan")), ("ts", 1.0)):
            g = json.loads(json.dumps(f)); g["body"][k] = v
            with self.assertRaises(eg.EgressError):
                eg.validate(g)

    def test_session_ref_stable_and_keyed(self):
        a = eg.session_ref(KEY, "s1")
        self.assertEqual(a, eg.session_ref(KEY, "s1"))
        self.assertNotEqual(a, eg.session_ref(b"x" * 32, "s1"))
        self.assertRegex(a, eg.REF_RE)

    def test_fuzz_random_strings_refused(self):
        r = random.Random(1)
        for _ in range(300):
            s = "".join(chr(r.randint(32, 0x2FF)) for _ in range(r.randint(1, 30)))
            f = eg.wake_frame(5, T, "active", 0.5, 1, 1, 0); f["body"]["presence"] = s
            with self.assertRaises(eg.EgressError):
                eg.validate(f)


if __name__ == "__main__":
    unittest.main()
