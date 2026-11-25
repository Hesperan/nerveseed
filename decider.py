"""Deciders: wake the model now? Do / say this candidate now? (N2 §5.3 + §14, plans/mind_worker_contract.md v1)

BanditDecider  scorer.Thompson on a few hand features: the local baseline and the fallback.
MindClient     JSON lines to the local mind worker (optional, separate venv, off by default).
DeciderSet     one active decider plus shadows that score the same candidates (logged only). If the active one fails,
               the bandit decides that call, logged as fallback. A decider learns only from outcomes of decisions it
               made. The hosted mind (and its uplink) is NOT built into 0.1.
No feature uses the time of day. Whether this learning helps a person is open; we measure it. Standard library only.
"""
import json
import os
import selectors
import subprocess
import time
from dataclasses import asdict, dataclass
from typing import Optional

from scorer import Thompson

REWARD = {"rejected": -1.0, "used": 1.0, "neutral": 0.1, "ignored": -0.5}       # mind contract / M1 learning copy
FAST_BONUS = 0.2
NOTHING_REWARD = -0.05                                   # a wake that led to nothing worth saying or doing


def reward_of(cls, fast=False):
    return REWARD[cls] + (FAST_BONUS if fast and cls == "used" else 0.0)


@dataclass
class Situation:
    decision_id: str
    ts: float
    presence: bool = False
    budget_left: float = 1.0
    n_open: int = 0
    n_due: int = 0
    n_new: int = 0
    max_salience: float = 0.0
    deliveries_last_3h: int = 0


@dataclass
class Candidate:
    id: str
    kind: str                       # presence message type
    action_class: str               # presence policy action
    text: str                       # title + why now (local only)
    llm_value: float = 0.0
    urgency: float = 0.0
    age_s: float = 0.0
    due_in_s: Optional[float] = None


@dataclass
class Verdict:
    yes: bool
    score: float
    std: float
    why: str                        # aggregates only, never content
    decider: str = ""
    fallback: bool = False


@dataclass
class Outcome:
    decision_id: str                # the wake decision
    candidate_id: str               # None for the wake itself
    cls: str
    fast: bool = False
    closed_at: float = 0.0


def _clip(x):
    return max(0.0, min(1.0, float(x)))


class BanditDecider:
    name = "bandit"
    WAKE = ("due", "new", "salience", "open", "presence", "budget", "recent", "bias")
    SCORE = ("value", "urgency", "due_soon", "age", "report", "heads_up", "question", "other_kind", "presence",
             "recent", "bias")
    # waking costs a capped model call but interrupts nobody, so the prior leans towards thinking
    WAKE_PRIOR = {"due": 1.0, "new": 0.3, "salience": 0.4, "budget": 0.1, "recent": -0.2, "bias": 0.4}
    # starts quiet: a middling candidate has a clearly negative prior mean and the prior is narrow (s0)
    SCORE_PRIOR = {"value": 0.6, "urgency": 0.4, "due_soon": 0.5, "recent": -0.3, "bias": -0.75}
    PRIOR_SD = 0.3

    def __init__(self, directory, seed=None):
        os.makedirs(directory, mode=0o700, exist_ok=True)
        self.dir = directory
        self.w = Thompson(self.WAKE, os.path.join(directory, "wake.json"), s0=self.PRIOR_SD, prior=self.WAKE_PRIOR,
                          seed=seed)
        self.s = Thompson(self.SCORE, os.path.join(directory, "score.json"), s0=self.PRIOR_SD, prior=self.SCORE_PRIOR,
                          seed=seed)
        self.pending_path = os.path.join(directory, "pending.json")
        try:
            with open(self.pending_path) as f:
                self.pending = json.load(f)
        except (OSError, ValueError):
            self.pending = {}

    def _remember(self, key, x):
        self.pending[key] = x
        while len(self.pending) > 500:
            self.pending.pop(next(iter(self.pending)))
        tmp = self.pending_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.pending, f)
        os.replace(tmp, self.pending_path)

    def _verdict(self, model, x, forced=""):
        sample, mean = model.sample(x), model.mean(x)
        return Verdict(bool(forced) or sample > 0, sample, abs(sample - mean),
                       forced or "mean %.2f n %d" % (mean, model.n), self.name)

    def wake(self, sit):
        x = self.w.vector({"due": _clip(sit.n_due), "new": _clip(sit.n_new / 5), "salience": _clip(sit.max_salience),
                           "open": _clip(sit.n_open / 20), "presence": float(sit.presence),
                           "budget": _clip(sit.budget_left), "recent": _clip(sit.deliveries_last_3h / 3), "bias": 1.0})
        self._remember(sit.decision_id, x)
        return self._verdict(self.w, x, forced="due" if sit.n_due > 0 else "")

    def score(self, sit, candidates):
        out = []
        for c in candidates:
            known = c.kind if c.kind in ("report", "heads_up", "question") else "other_kind"
            feats = {"value": _clip(c.llm_value), "urgency": _clip(c.urgency),
                     "due_soon": float(c.due_in_s is not None and c.due_in_s <= 86400), "age": _clip(c.age_s / 604800),
                     "presence": float(sit.presence), "recent": _clip(sit.deliveries_last_3h / 3), "bias": 1.0}
            feats[known] = 1.0
            x = self.s.vector(feats)
            self._remember(sit.decision_id + "/" + c.id, x)
            out.append(self._verdict(self.s, x))
        return out

    def observe(self, out):
        key = out.decision_id if out.candidate_id is None else out.decision_id + "/" + out.candidate_id
        x = self.pending.pop(key, None)
        if x is None:
            return None
        reward = NOTHING_REWARD if out.cls == "nothing" else reward_of(out.cls, out.fast)
        (self.w if out.candidate_id is None else self.s).learn(x, reward)
        return reward

    def perceive(self, events):
        return None


class MindClient:
    """Talks to mind01/worker.py. Every method returns None when the worker cannot answer (-> fallback)."""
    name = "mind"
    TIMEOUT = {"hello": 30.0, "perceive": 5.0, "wake": 2.0, "score": 2.0, "observe": 2.0, "save": 5.0,
               "shutdown": 2.0}

    def __init__(self, python, worker, state, weights=None, log_path=None, clock=time.monotonic):
        self.python, self.worker, self.state, self.weights = python, worker, state, weights
        self.log_path, self.clock = log_path, clock
        self.proc, self.started_at, self.seq, self.buf = None, None, 0, b""

    def available(self):
        return all(p and os.path.exists(p) for p in (self.python, self.worker))

    def _kill(self):
        if self.proc:
            self.proc.kill()
            self.proc.wait()
            for pipe in (self.proc.stdin, self.proc.stdout):
                pipe.close()
        self.proc, self.buf = None, b""

    def _start(self):
        if not self.available() or (self.started_at is not None and self.clock() - self.started_at < 3600):
            return False                                  # restart at most once per hour
        self.started_at = self.clock()
        argv = [self.python, "-I", "-B", self.worker, "--state", self.state]
        if self.weights:
            argv += ["--weights", self.weights]
        err = open(self.log_path, "ab") if self.log_path else subprocess.DEVNULL
        try:
            self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err, cwd="/",
                                         env={"HOME": os.path.expanduser("~"), "PATH": "/usr/bin:/bin",
                                              "HF_HUB_OFFLINE": "1", "ORT_DISABLE_TELEMETRY": "1"})
        except OSError:
            return False
        finally:
            if self.log_path:
                err.close()
        os.set_blocking(self.proc.stdin.fileno(), False)
        return self._call("hello", {}) is not None

    def _call(self, op, fields):
        self.seq += 1
        line = (json.dumps({"v": 1, "id": self.seq, "op": op, **fields}, ensure_ascii=False) + "\n").encode()
        if len(line) > 1_000_000:
            return None
        deadline = self.clock() + self.TIMEOUT[op]
        sel = selectors.DefaultSelector()
        try:
            sel.register(self.proc.stdin, selectors.EVENT_WRITE)
            while line:
                if not sel.select(max(0.0, deadline - self.clock())):
                    raise TimeoutError
                line = line[os.write(self.proc.stdin.fileno(), line):]
            sel.unregister(self.proc.stdin)
            sel.register(self.proc.stdout, selectors.EVENT_READ)
            while b"\n" not in self.buf:
                if not sel.select(max(0.0, deadline - self.clock())):
                    raise TimeoutError
                chunk = os.read(self.proc.stdout.fileno(), 65536)
                if not chunk or len(self.buf) > 1_000_000:
                    raise EOFError
                self.buf += chunk
            raw, self.buf = self.buf.split(b"\n", 1)
            out = json.loads(raw)
            if out.get("id") != self.seq:
                raise ValueError("out of order")
        except (OSError, EOFError, ValueError, TimeoutError, AttributeError):
            self._kill()
            return None
        finally:
            sel.close()
        return out if out.get("ok") is True else None

    def request(self, op, fields):
        if self.proc is None and not self._start():
            return None
        return self._call(op, fields)

    def perceive(self, events):
        for i in range(0, len(events), 64):
            self.request("perceive", {"events": events[i:i + 64]})

    @staticmethod
    def _verdict(d):
        try:
            return Verdict(bool(d["yes"]), float(d["score"]), float(d["std"]), str(d.get("why", ""))[:120], "mind")
        except (KeyError, TypeError, ValueError):
            return None

    def wake(self, sit):
        fields = {k: v for k, v in asdict(sit).items() if k not in ("n_new", "max_salience")}
        out = self.request("wake", fields)
        return None if out is None else self._verdict(out)

    def score(self, sit, candidates):
        out = self.request("score", {"decision_id": sit.decision_id, "ts": sit.ts, "presence": sit.presence,
                                     "deliveries_last_3h": sit.deliveries_last_3h,
                                     "candidates": [asdict(c) for c in candidates]})
        if out is None:
            return None
        got = {str(v.get("id")): self._verdict(v) for v in out.get("verdicts", []) if isinstance(v, dict)}
        verdicts = [got.get(c.id) for c in candidates]
        return None if any(v is None for v in verdicts) else verdicts

    def observe(self, out):
        fields = {"decision_id": out.decision_id, "cls": out.cls, "fast": out.fast, "closed_at": out.closed_at}
        if out.candidate_id is not None:
            fields["candidate_id"] = out.candidate_id
        res = self.request("observe", fields) if out.cls in REWARD else None
        return None if res is None else res.get("reward")

    def close(self):
        if self.proc:
            self._call("shutdown", {})
            self._kill()


class DeciderSet:
    def __init__(self, bandit, mind=None, active="bandit", log=None):
        """active: "bandit" | "mind". The other one (if present) runs as a shadow on the same inputs."""
        if active not in ("bandit", "mind"):
            raise ValueError("active decider %r" % active)
        self.bandit, self.mind, self.active = bandit, mind, active
        self.log = log or (lambda what, ref, verdict, active: None)

    def _both(self, method, *args):
        chosen = self.mind if self.active == "mind" and self.mind else self.bandit
        failed, result = None, getattr(chosen, method)(*args)
        if result is None:                                   # only the mind can fail: the bandit decides this call
            failed, chosen = chosen, self.bandit
            result = getattr(chosen, method)(*args)
        if self.active == "mind" and chosen is self.bandit:
            for v in result if isinstance(result, list) else [result]:
                v.fallback = True
        others = [d for d in (self.bandit, self.mind) if d is not None and d is not chosen and d is not failed]
        return result, [(d, getattr(d, method)(*args)) for d in others]

    def wake(self, sit):
        verdict, shadows = self._both("wake", sit)
        self.log("wake", sit.decision_id, verdict, True)
        for _, v in shadows:
            if v is not None:
                self.log("wake", sit.decision_id, v, False)
        return verdict

    def score(self, sit, candidates):
        """Returns (verdicts that count, {decider name: verdicts} of the shadows)."""
        verdicts, shadows = self._both("score", sit, candidates)
        for c, v in zip(candidates, verdicts):
            self.log("score", c.id, v, True)
        other = {}
        for d, vs in shadows:
            if vs is not None:
                other[d.name] = vs
                for c, v in zip(candidates, vs):
                    self.log("score", c.id, v, False)
        return verdicts, other

    def observe(self, out, decider_name):
        d = self.mind if decider_name == "mind" else self.bandit
        return None if d is None else d.observe(out)

    def perceive(self, events):
        if self.mind:
            self.mind.perceive(events)
