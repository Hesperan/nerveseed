"""egress — THE privacy choke point (plans/N2b_plugin_delta.md §4).

The only module that turns Nerveseed state into bytes for the uplink (hosted mind API). Every frame is built by a
typed builder and checked by `validate()`; uplink.py runs the same `validate()` again in its own process.
No schema has a free-text field: strings are enum members, ids or HMAC refs. Vectors = exactly VEC_DIM float16.
Raw chat / message / reply text has no path out of this module. Opt-in content sharing is NOT built in 0.1.
Standard library only.
"""
import hashlib
import hmac
import json
import math
import re
import struct

SCHEMA = 1
VEC_DIM = 64
MAX_FRAME = 256 * 1024
MAX_LIST = 200

ID_RE = re.compile(r"^(ev|dc|cd|tp)_[0-9a-f]{1,32}$")
REF_RE = re.compile(r"^hs_[0-9a-f]{32}$")
SAFE_RE = re.compile(r"^[a-z0-9_:.-]{1,64}$")  # every string in every frame must match this (test b)

SOURCES = {"telegram", "cli", "desktop", "cron", "memory", "inbox", "cron_output", "reply", "pulse", "other"}
EVENT_KINDS = {"session_start", "session_end", "user_message", "assistant_message", "cron_run", "memory_entry",
               "file", "reply", "commitment", "other"}
# K3 (critic2) + server rule S1: private and work sessions produce no frame at all, not even a labelled tick.
CATEGORIES = {"ok", "system"}
PRESENCE = {"active", "idle", "away", "unknown"}
CAND_KINDS = {"thread", "commitment", "watch", "intention", "hypothesis", "preference", "report", "nudge",
              "question", "draft", "other"}
ACTION_CLASSES = {"a", "b", "c"}  # wire form of policy classes A/B/C
OUTCOME_CLASSES = {"rejected", "used", "neutral", "ignored"}
INTENTS = {"positive", "neutral", "question", "not_now", "stop", "done_already", "none"}


class EgressError(ValueError):
    pass


# --- field types ----------------------------------------------------------------------------------------------
def _enum(values):
    def check(v, path):
        if not isinstance(v, str) or v not in values:
            raise EgressError(f"{path}: not an allowed value")
        return v
    return check


def _id(v, path):
    if not isinstance(v, str) or not ID_RE.match(v):
        raise EgressError(f"{path}: bad id")
    return v


def _ref(v, path):
    if not isinstance(v, str) or not REF_RE.match(v):
        raise EgressError(f"{path}: bad session ref")
    return v


def _num(lo, hi):
    def check(v, path):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not lo <= v <= hi:
            raise EgressError(f"{path}: number out of range")
        return v
    return check


def _int(lo, hi):
    def check(v, path):
        if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
            raise EgressError(f"{path}: int out of range")
        return v
    return check


def _bool(v, path):
    if not isinstance(v, bool):
        raise EgressError(f"{path}: not bool")
    return v


def _vec(v, path):
    if not isinstance(v, list) or len(v) != VEC_DIM:
        raise EgressError(f"{path}: vector must have {VEC_DIM} values")
    for i, x in enumerate(v):
        _num(-65504.0, 65504.0)(x, f"{path}[{i}]")
    return v


def _event_rule(check):
    def c(v, path):
        check(v, path)
        if v.get("vec") is not None and v.get("category") != "ok":
            raise EgressError(f"{path}: vector only for category ok")
        return v
    return c


def _opt(check):
    def c(v, path):
        return None if v is None else check(v, path)
    setattr(c, "optional", True)
    return c


def _obj(fields):
    def check(v, path):
        if not isinstance(v, dict):
            raise EgressError(f"{path}: not an object")
        extra = set(v) - set(fields)
        if extra:
            raise EgressError(f"{path}: unknown field(s) {sorted(extra)}")
        for k, f in fields.items():
            if k not in v and not getattr(f, "optional", False):
                raise EgressError(f"{path}.{k}: missing")
            if k in v:
                f(v[k], f"{path}.{k}")
        return v
    return check


def _list(item):
    def check(v, path):
        if not isinstance(v, list) or len(v) > MAX_LIST:
            raise EgressError(f"{path}: bad list")
        for i, x in enumerate(v):
            item(x, f"{path}[{i}]")
        return v
    return check


TS = _num(1.5e9, 4.0e9)
SECS = _num(0, 3.2e7)

EVENT = _event_rule(_obj({"event_id": _id, "ts": TS, "source": _enum(SOURCES), "session_ref": _opt(_ref),
                          "kind": _enum(EVENT_KINDS), "category": _enum(CATEGORIES), "cron_linked": _bool,
                          "vec": _opt(_vec)}))
CANDIDATE = _obj({"id": _id, "kind": _enum(CAND_KINDS), "action_class": _enum(ACTION_CLASSES), "vec": _opt(_vec),
                  "llm_value": _num(0, 1), "urgency": _num(0, 1), "age_s": SECS, "due_in_s": _opt(_num(-3.2e7, 3.2e7))})
SIGNALS = _obj({"replied": _bool, "latency_s": _opt(SECS), "intent": _enum(INTENTS), "continued": _bool,
                "referenced_later": _bool, "max_sim": _opt(_num(-1, 1)), "world_changed": _bool})

ENDPOINTS = {
    "events": _obj({"events": _list(EVENT)}),
    "wake": _obj({"decision_id": _id, "ts": TS, "presence": _enum(PRESENCE), "budget_left": _num(0, 1),
                  "n_open": _int(0, 10000), "n_due": _int(0, 10000), "deliveries_last_3h": _int(0, 100)}),
    "score": _obj({"decision_id": _id, "ts": TS, "presence": _enum(PRESENCE), "candidates": _list(CANDIDATE)}),
    "outcomes": _obj({"decision_id": _id, "candidate_id": _opt(_id), "outcome": _enum(OUTCOME_CLASSES),
                      "reward": _num(-1, 1.2), "signals": SIGNALS, "closed_at": TS}),
    "hints": _obj({"ts": TS}),
    "delete_me": _obj({"confirm": _bool}),
}

FRAME = {"schema", "endpoint", "body"}


def _walk_strings(v):
    if isinstance(v, str):
        yield v
    elif isinstance(v, dict):
        for k, x in v.items():
            yield k
            yield from _walk_strings(x)
    elif isinstance(v, list):
        for x in v:
            yield from _walk_strings(x)


def validate(frame):
    """Raise EgressError unless `frame` is exactly an allowed frame. Returns the frame."""
    if not isinstance(frame, dict) or set(frame) != FRAME:
        raise EgressError("frame: must have exactly schema, endpoint, body")
    if frame["schema"] != SCHEMA:
        raise EgressError("frame: wrong schema")
    ep = frame["endpoint"]
    if ep not in ENDPOINTS:
        raise EgressError("frame: unknown endpoint")
    ENDPOINTS[ep](frame["body"], ep)
    for s in _walk_strings(frame):
        if not SAFE_RE.match(s):
            raise EgressError("frame: string outside the safe alphabet")
    return frame


def encode(frame):
    """validate + serialise. The only way to get bytes for the uplink."""
    data = json.dumps(validate(frame), separators=(",", ":"), sort_keys=True).encode()
    if len(data) > MAX_FRAME:
        raise EgressError("frame: too large")
    return data


def decode(data):
    """uplink side: parse + validate again (independent second check)."""
    if not isinstance(data, (bytes, bytearray)) or len(data) > MAX_FRAME:
        raise EgressError("frame: too large")
    try:
        frame = json.loads(data)
    except ValueError as e:
        raise EgressError("frame: not json") from e
    return validate(frame)


# --- helpers for builders ------------------------------------------------------------------------------------
def f16(x):
    """Round to float16 precision (what the server stores)."""
    return struct.unpack("<e", struct.pack("<e", float(x)))[0]


def vec(values):
    if values is None:
        return None
    v = [f16(x) for x in values]
    if len(v) != VEC_DIM:
        raise EgressError("vector must be projected to VEC_DIM before egress")
    return v


def session_ref(key: bytes, session_id: str) -> str:
    """HMAC of a Hermes session id with the local per-user key; the key never leaves the machine."""
    return "hs_" + hmac.new(key, session_id.encode(), hashlib.sha256).hexdigest()[:32]


def make_id(prefix, n):
    return f"{prefix}_{int(n):x}"


def frame(endpoint, body):
    return {"schema": SCHEMA, "endpoint": endpoint, "body": body}


def event_frame(events, key):
    """events: dicts from seedd with keys id, ts, source, session_id, kind, category, cron_linked, cloud_ok, vec.
    Text fields that may be present on the input dicts are ignored by construction (only listed keys are read).
    Events whose category is private, work or unknown are dropped."""
    out = []
    for e in events:
        if e.get("category") not in CATEGORIES:
            continue
        share_vec = e.get("category") == "ok" and bool(e.get("cloud_ok"))
        out.append({
            "event_id": make_id("ev", e["id"]), "ts": float(e["ts"]),
            "source": e["source"] if e.get("source") in SOURCES else "other",
            "session_ref": session_ref(key, e["session_id"]) if e.get("session_id") else None,
            "kind": e["kind"] if e.get("kind") in EVENT_KINDS else "other",
            "category": e["category"],
            "cron_linked": bool(e.get("cron_linked")),
            "vec": vec(e.get("vec")) if share_vec else None,
        })
    return frame("events", {"events": out})


def wake_frame(decision_id, ts, presence, budget_left, n_open, n_due, deliveries_last_3h):
    return frame("wake", {"decision_id": make_id("dc", decision_id), "ts": float(ts),
                          "presence": presence if presence in PRESENCE else "unknown",
                          "budget_left": max(0.0, min(1.0, float(budget_left))), "n_open": int(n_open),
                          "n_due": int(n_due), "deliveries_last_3h": int(deliveries_last_3h)})


def score_frame(decision_id, ts, presence, candidates):
    """candidates: dicts with id, kind, action_class, category, vec (already projected), llm_value, urgency, age_s,
    due_in_s. Only candidates built from allowed sources (category ok) are sent. Their text is NOT read here."""
    out = []
    for c in candidates:
        if c.get("category") != "ok":
            continue
        out.append({"id": make_id("cd", c["id"]), "kind": c["kind"] if c.get("kind") in CAND_KINDS else "other",
                    "action_class": str(c.get("action_class", "")).lower() if str(c.get("action_class", "")).lower()
                    in ACTION_CLASSES else "c",
                    "vec": vec(c.get("vec")) if c.get("vec") is not None else None,
                    "llm_value": max(0.0, min(1.0, float(c.get("llm_value", 0)))),
                    "urgency": max(0.0, min(1.0, float(c.get("urgency", 0)))),
                    "age_s": max(0.0, float(c.get("age_s", 0))),
                    "due_in_s": None if c.get("due_in_s") is None else float(c["due_in_s"])})
    return frame("score", {"decision_id": make_id("dc", decision_id), "ts": float(ts),
                           "presence": presence if presence in PRESENCE else "unknown", "candidates": out})


def outcome_frame(decision_id, candidate_id, outcome, reward, signals, closed_at):
    """signals: local results (labels/scores only). Reply text / message text are not read."""
    s = {"replied": bool(signals.get("replied")),
         "latency_s": None if signals.get("latency_s") is None else max(0.0, float(signals["latency_s"])),
         "intent": signals.get("intent") if signals.get("intent") in INTENTS else "none",
         "continued": bool(signals.get("continued")), "referenced_later": bool(signals.get("referenced_later")),
         "max_sim": None if signals.get("max_sim") is None else max(-1.0, min(1.0, float(signals["max_sim"]))),
         "world_changed": bool(signals.get("world_changed"))}
    return frame("outcomes", {"decision_id": make_id("dc", decision_id),
                              "candidate_id": None if candidate_id is None else make_id("cd", candidate_id),
                              "outcome": outcome if outcome in OUTCOME_CLASSES else "neutral",
                              "reward": max(-1.0, min(1.2, float(reward))), "signals": s,
                              "closed_at": float(closed_at)})
