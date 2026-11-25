"""Small learned scorer: one Bayes-linear model with Thompson sampling (N2 architecture §5).

Same update formulas as the prototype bandit (wirt_v11/wirt.py class Bandit.lerne, bandit.py):
  prior  w ~ N(m0, s0^2 I);  P = posterior covariance, h = P^-1 mu;  observation y = w.x + noise(sigma^2)
  P <- P - (P x)(P x)^T / (sigma^2 + x^T P x);   h <- h + x * y / sigma^2;   mu = P h
Used twice in 0.1: the wake gate (should the LLM be woken now?) and the candidate scorer (deliver this now?).
Whether this learning helps a person is OPEN (RESEARCH_RECORD §2) — we measure it, we do not claim it.
Standard library only.
"""
import json
import math
import os
import random
import secrets


def _mv(M, v):
    return [sum(r[j] * v[j] for j in range(len(v))) for r in M]


def _dot(a, b):
    return sum(p * q for p, q in zip(a, b))


class Thompson:
    def __init__(self, names, path=None, s0=1.0, sigma=0.5, prior=None, seed=None):
        """names: feature names (last one should be 'bias'); prior: dict name -> prior mean (default 0)."""
        self.names = tuple(names)
        self.d = len(self.names)
        self.path = path
        self.sigma = float(sigma)
        self.rng = random.Random(seed if seed is not None else secrets.randbits(32))
        state = None
        if path and os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                state = json.load(f)
            if tuple(state.get("names", ())) != self.names:      # feature set changed: archive, start fresh
                os.replace(path, path + ".other-features.%d" % int(state.get("n", 0)))
                state = None
        if state:
            self.P, self.h, self.n = state["P"], state["h"], int(state["n"])
        else:
            s2 = float(s0) ** 2
            m0 = [float((prior or {}).get(k, 0.0)) for k in self.names]
            self.P = [[s2 if i == j else 0.0 for j in range(self.d)] for i in range(self.d)]
            self.h = [v / s2 for v in m0]
            self.n = 0
        self.mu = _mv(self.P, self.h)

    def vector(self, feats):
        """dict -> list in feature order; missing features are 0, unknown keys are an error (no silent drift)."""
        unknown = set(feats) - set(self.names)
        if unknown:
            raise KeyError("unknown features: %s" % sorted(unknown))
        return [float(feats.get(k, 0.0)) for k in self.names]

    def mean(self, x):
        return _dot(self.mu, x)

    def sample(self, x):
        var = max(_dot(_mv(self.P, x), x), 0.0)
        return _dot(self.mu, x) + math.sqrt(var) * self.rng.gauss(0.0, 1.0)

    def learn(self, x, y):
        s2 = self.sigma ** 2
        Px = _mv(self.P, x)
        den = s2 + _dot(x, Px)
        for r in range(self.d):
            for c in range(self.d):
                self.P[r][c] -= Px[r] * Px[c] / den
        self.h = [hv + xv * (float(y) / s2) for hv, xv in zip(self.h, x)]
        self.mu = _mv(self.P, self.h)
        self.n += 1
        self.save()

    def save(self):
        if not self.path:
            return
        tmp = self.path + ".new"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"names": list(self.names), "P": self.P, "h": self.h, "n": self.n}, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)

    def summary(self):
        return {"n": self.n, "weights": {k: round(v, 3) for k, v in zip(self.names, self.mu)}}
