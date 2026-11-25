"""Relay client (with the real plugin Relay and a fake model), bandit, MindClient with a fake worker, DeciderSet."""
import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "plugin")]

import decider as dc  # noqa: E402
import llmclient  # noqa: E402
import nerveseed as ns  # noqa: E402

WORKER = '''
import json, sys, time
MODE = open(__file__ + ".mode").read().strip()
for line in sys.stdin:
    r = json.loads(line)
    open(__file__ + ".seen", "a").write(line)
    out = {"id": r["id"], "ok": True}
    if r["op"] == "hello":
        out.update(proto=1, trained=True)
    elif MODE == "untrained" and r["op"] in ("wake", "score"):
        out = {"id": r["id"], "ok": False, "err": "untrained"}
    elif MODE == "hang" and r["op"] in ("wake", "score"):
        time.sleep(30)
    elif MODE == "die" and r["op"] in ("wake", "score"):
        sys.exit(3)
    elif MODE == "garbage" and r["op"] in ("wake", "score"):
        print("not json", flush=True); continue
    elif r["op"] == "wake":
        out.update(yes=False, score=-0.4, std=0.1, why="mean -0.4")
    elif r["op"] == "score":
        out["verdicts"] = [{"id": c["id"], "yes": True, "score": 0.9, "std": 0.1, "why": "x"} for c in r["candidates"]]
    elif r["op"] == "observe":
        out["reward"] = 1.0
    print(json.dumps(out), flush=True)
    if r["op"] == "shutdown":
        break
'''


class State(dict):
    def set(self, k, v):
        self[k] = v


class RelayClientTest(unittest.TestCase):
    def setUp(self):
        self.base, self.conf = tempfile.mkdtemp(), tempfile.mkdtemp()
        self.ledgers = []
        self.client = llmclient.RelayClient(self.base, timeout=5, sleep=lambda s: time.sleep(0.01),
                                            on_ledger=self.ledgers.append)
        self.model = types.SimpleNamespace(calls=[])

        def complete(messages, **kw):
            self.model.calls.append(messages)
            return types.SimpleNamespace(text="antwort", usage=types.SimpleNamespace(
                total_tokens=50, input_tokens=40, output_tokens=10, cost_usd=0.001))
        self.model.complete = complete
        self.relay = ns.Relay(self.model, State(), base=self.base, conf=self.conf)

    def serve(self):
        done = threading.Event()

        def loop():
            while not done.wait(0.01):
                self.relay.poll_once()
        t = threading.Thread(target=loop, daemon=True)
        t.start()
        self.addCleanup(lambda: (done.set(), t.join(3)))

    def test_roundtrip_through_the_real_relay(self):
        self.serve()
        self.assertEqual(self.client.complete("think", "sys", "u" * 90_000, 5000), "antwort")
        msgs = self.model.calls[0]
        self.assertEqual([m["role"] for m in msgs], ["system", "user"])
        self.assertLessEqual(sum(len(m["content"]) for m in msgs), llmclient.MAX_CHARS)
        self.assertEqual(self.ledgers[-1]["calls"], 1)
        self.assertEqual(os.listdir(os.path.join(self.base, "llm", "resp")), [])
        self.assertEqual((llmclient.MAX_CHARS, llmclient.MAX_TOKENS), (ns.MAX_CHARS, ns.MAX_TOKENS))
        self.assertEqual(set(llmclient.PURPOSES), ns.PURPOSES)

    def test_cap_reaches_the_caller(self):
        self.relay.state["ledger"] = {"day": time.strftime("%Y-%m-%d"), "calls": 36, "tokens": 0, "eur": 0,
                                      "refused": []}
        self.serve()
        with self.assertRaises(llmclient.LLMError) as e:
            self.client.complete("think", "s", "u")
        self.assertEqual(e.exception.reason, "cap")
        self.assertEqual(self.model.calls, [])

    def test_no_relay_timeout_withdraws_the_request(self):
        c = llmclient.RelayClient(self.base, timeout=0.05, sleep=lambda s: time.sleep(0.01))
        with self.assertRaises(llmclient.LLMError) as e:
            c.complete("work", "s", "u")
        self.assertEqual(e.exception.reason, "timeout")
        self.assertEqual(os.listdir(os.path.join(self.base, "llm", "req")), [])

    def test_stop_before_and_while_waiting(self):
        flag = []
        c = llmclient.RelayClient(self.base, timeout=5, sleep=lambda s: flag.append(1), stopped=lambda: bool(flag))
        with self.assertRaises(llmclient.LLMError) as e:
            c.complete("work", "s", "u")
        self.assertEqual(e.exception.reason, "stop")
        self.assertEqual(os.listdir(os.path.join(self.base, "llm", "req")), [])
        with self.assertRaises(llmclient.LLMError):
            c.complete("work", "s", "u")
        with self.assertRaises(ValueError):
            c.complete("send", "s", "u")


def sit(**kw):
    d = dict(decision_id="dc_1", ts=1_800_000_000.0, presence=True)
    d.update(kw)
    return dc.Situation(**d)


def cand(i="cd_1", **kw):
    d = dict(id=i, kind="report", action_class="msg_user", text="t", llm_value=0.9, urgency=0.5)
    d.update(kw)
    return dc.Candidate(**d)


class BanditTest(unittest.TestCase):
    def test_due_always_wakes_and_learning_persists(self):
        d = tempfile.mkdtemp()
        b = dc.BanditDecider(d, seed=1)
        self.assertTrue(b.wake(sit(n_due=1)).yes)
        for i in range(60):
            s = sit(decision_id="dc_%d" % i)
            b.score(s, [cand()])
            b.observe(dc.Outcome(s.decision_id, "cd_1", "rejected"))
        again = dc.BanditDecider(d, seed=2)
        yes = sum(again.score(sit(decision_id="x%d" % i), [cand()])[0].yes for i in range(50))
        self.assertLess(yes, 10)
        self.assertIsNone(again.observe(dc.Outcome("unknown", "cd_9", "used")))

    def test_rewards(self):
        self.assertEqual([dc.reward_of(c) for c in ("rejected", "used", "neutral", "ignored")], [-1, 1, 0.1, -0.5])
        self.assertAlmostEqual(dc.reward_of("used", True), 1.2)
        self.assertEqual(dc.reward_of("ignored", True), -0.5)

    def test_starts_quiet_but_speaks_for_strong_candidates(self):
        b = dc.BanditDecider(tempfile.mkdtemp(), seed=7)

        def rate(**kw):
            return sum(b.score(sit(decision_id="d%d" % i), [cand(**kw)])[0].yes for i in range(400)) / 400
        self.assertLess(rate(llm_value=0.4, urgency=0.2), 0.3)
        self.assertGreater(rate(llm_value=1.0, urgency=0.9, due_in_s=3600), 0.75)

    def test_no_time_of_day_feature(self):
        names = dc.BanditDecider.WAKE + dc.BanditDecider.SCORE
        self.assertFalse([n for n in names if any(w in n for w in ("hour", "time", "weekday", "night", "morning"))])


class MindTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.worker = os.path.join(self.d, "worker.py")
        with open(self.worker, "w") as f:
            f.write(WORKER)
        self.logged = []

    def mind(self, mode):
        with open(self.worker + ".mode", "w") as f:
            f.write(mode)
        m = dc.MindClient(sys.executable, self.worker, os.path.join(self.d, "state"),
                          log_path=os.path.join(self.d, "mind.log"))
        m.TIMEOUT = dict(dc.MindClient.TIMEOUT, wake=1.0, score=1.0)
        self.addCleanup(m.close)
        return m

    def dset(self, mind, active):
        return dc.DeciderSet(dc.BanditDecider(os.path.join(self.d, "b"), seed=3), mind, active,
                             log=lambda *a: self.logged.append(a))

    def test_ok_wire_format(self):
        m = self.mind("ok")
        self.assertFalse(m.wake(sit()).yes)
        self.assertTrue(m.score(sit(), [cand()])[0].yes)
        self.assertEqual(m.observe(dc.Outcome("dc_1", "cd_1", "used", True, 1.0)), 1.0)
        m.perceive([{"id": i, "ts": 1.0, "source": "telegram", "session": "s", "kind": "user_msg",
                     "category": "ok", "text": "x"} for i in range(70)])
        with open(self.worker + ".seen") as f:
            seen = [json.loads(x) for x in f]
        self.assertEqual([r["op"] for r in seen], ["hello", "wake", "score", "observe", "perceive", "perceive"])
        self.assertTrue(all(r["v"] == 1 for r in seen))
        self.assertEqual(set(seen[1]) - {"v", "id", "op"}, {"decision_id", "ts", "presence", "budget_left", "n_open",
                                                           "n_due", "deliveries_last_3h"})
        self.assertEqual(set(seen[2]["candidates"][0]), {"id", "kind", "action_class", "text", "llm_value", "urgency",
                                                         "age_s", "due_in_s"})

    def test_failures_fall_back_to_bandit(self):
        for mode in ("untrained", "hang", "die", "garbage"):
            self.logged = []
            s = self.dset(self.mind(mode), "mind")
            t0 = time.time()
            v = s.wake(sit(n_due=1))
            self.assertEqual((v.decider, v.fallback, v.yes), ("bandit", True, True), mode)
            vs, other = s.score(sit(), [cand()])
            self.assertEqual((vs[0].decider, vs[0].fallback, other), ("bandit", True, {}), mode)
            self.assertLess(time.time() - t0, 12, mode)

    def test_missing_worker_is_bandit_only(self):
        m = dc.MindClient("/nonexistent/python", "/nonexistent/worker.py", self.d)
        self.assertIsNone(m.wake(sit()))
        self.assertTrue(self.dset(m, "mind").wake(sit(n_due=2)).fallback)
        self.assertEqual(self.dset(None, "bandit").score(sit(), [cand()])[1], {})

    def test_shadow_scores_the_same_candidates_and_never_decides(self):
        s = self.dset(self.mind("ok"), "bandit")
        vs, other = s.score(sit(), [cand("cd_1"), cand("cd_2")])
        self.assertEqual([v.decider for v in vs], ["bandit", "bandit"])
        self.assertEqual([v.decider for v in other["mind"]], ["mind", "mind"])
        self.assertEqual([(a[1], a[2].decider, a[3]) for a in self.logged],
                         [("cd_1", "bandit", True), ("cd_2", "bandit", True), ("cd_1", "mind", False),
                          ("cd_2", "mind", False)])

    def test_active_mind_with_bandit_shadow(self):
        s = self.dset(self.mind("ok"), "mind")
        vs, other = s.score(sit(), [cand()])
        self.assertEqual((vs[0].decider, vs[0].fallback, list(other)), ("mind", False, ["bandit"]))


if __name__ == "__main__":
    unittest.main()
