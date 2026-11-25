"""Nerveseed 0.1: the local process (`seedd`) and its command line. Runs under sandbox/seed.sb without network.

  seedd.py run | status | agenda | diary [YYYY-MM-DD] | stop | resume | doctor | setup

Loop: every tick it moves messages (courier records, the user's replies, held messages); every pulse (one fixed
interval, no clock triggers) it perceives, runs the will loop once and closes outcomes. While a STOP file exists it
does nothing. Config: ~/.config/nerveseed/config.json (the process cannot write it). Standard library only.
"""
import copy
import fcntl
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path[:0] = [HERE]
if os.environ.get("NERVESEED_PRESENCE"):                  # development: presence package outside the install
    sys.path.insert(0, os.environ["NERVESEED_PRESENCE"])

import decider as deciding  # noqa: E402
import llmclient  # noqa: E402
import perception  # noqa: E402
import presence  # noqa: E402
import reads  # noqa: E402
import redact  # noqa: E402
from signals import Signals  # noqa: E402
from store import Store  # noqa: E402
from will import DEFAULT_CAPS, RELAY_CALLS, Will, in_quiet  # noqa: E402

VERSION = "0.1.0"
BASE = os.path.expanduser("~/.nerveseed")
CONF = os.path.expanduser("~/.config/nerveseed")
TICK_S = 2.0
DEFAULTS = {
    "mode": "live",                      # "live" | "shadow" (nothing leaves; would-be messages go to shadow/)
    "lang": "de",
    "pulse_s": 60,
    "quiet": ["01:00", "08:00"],         # hold only: no action is ever triggered by a time of day
    "hermes_home": "~/.hermes",
    "profile": "default",
    "sources": {"cloud_ok": True, "memory": False, "inbox": None, "private_words": [], "work_words": []},
    "opt_in": {"work_sessions": False, "system_sessions": False, "other_sources": False},
    # read-only tools for one prepared task (reads.py). All false = no read, no extra model call, no search.
    "tools": {"read_session": True, "web_search": False, "allow_keyless_metasearch": False},
    "caps":{k: DEFAULT_CAPS[k] for k in ("think", "work", "compose", "messages")},
    "window_s": 43200,
    "digest": True,                      # waiting reports / heads-ups leave as one list; False = one per message
    "mind": {"enabled": False, "active": False, "hosted": False,
             "python": "", "worker": "", "state": "", "weights": ""},
}
COURIER_TEMPLATE = '''# Nerveseed courier: the one place a message may go. Your OWN new Telegram group with exactly you and your bot.
# Nothing may have been written in that group before the plugin is active. Topics and direct chats are refused.
target = "telegram:-100XXXXXXXXXX"
owner = "YOUR_NUMERIC_TELEGRAM_USER_ID"
hermes = "{hermes}"
profile = "default"
'''


class ConfigError(ValueError):
    pass


def load_config(conf=CONF):
    cfg = copy.deepcopy(DEFAULTS)
    path = os.path.join(conf, "config.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            user = json.load(f)
        for key, value in user.items():
            if key not in cfg:
                raise ConfigError("unknown setting %r" % key)
            if isinstance(cfg[key], dict):
                extra = set(value) - set(cfg[key])
                if extra:
                    raise ConfigError("unknown setting %s.%s" % (key, sorted(extra)[0]))
                cfg[key].update(value)
            else:
                cfg[key] = value
    if cfg["mind"]["hosted"]:
        raise ConfigError("mind.hosted: the hosted mind and its uplink are not built into 0.1")
    if not all(isinstance(v, bool) for v in cfg["tools"].values()):
        raise ConfigError("tools.* must be true or false")
    for key, cap in cfg["caps"].items():
        if not isinstance(cap, int) or not 0 <= cap <= DEFAULT_CAPS[key]:
            raise ConfigError("caps.%s can only be lowered (max %d)" % (key, DEFAULT_CAPS[key]))
    if cfg["pulse_s"] < 10:
        raise ConfigError("pulse_s must be at least 10")
    return cfg


class Host:
    def __init__(self, base=BASE, conf=CONF, config=None, clock=time.time, llm=None, seed=None):
        self.base, self.conf, self.clock = base, conf, clock
        self.cfg = config or load_config(conf)
        os.makedirs(base, mode=0o700, exist_ok=True)
        for d in ("llm/req", "llm/resp", "outbox", "sent", "replies", "work", "run", "log", "state", "shadow",
                  "deciders"):
            os.makedirs(os.path.join(base, d), mode=0o700, exist_ok=True)
        self.store = Store(os.path.join(base, "seed.db"), clock=clock)
        self.diary = presence.Diary(base, lang=self.cfg["lang"], redact=redact.redact)
        src = self.cfg["sources"]
        optins = presence.policy.opt_ins(self.cfg)
        rules = perception.Rules(private=src["private_words"], work=src["work_words"],
                                 allow_work="work_sessions" in optins)
        home = os.path.expanduser(self.cfg["hermes_home"])
        self.source = perception.HermesSource(home, name=self.cfg["profile"], cloud_ok=src["cloud_ok"], rules=rules,
                                              memory=src["memory"])
        self.inbox = os.path.expanduser(src["inbox"]) if src["inbox"] and "other_sources" in optins else None
        if self.inbox and os.path.commonpath([os.path.realpath(self.inbox), os.path.realpath(base)]) \
                == os.path.realpath(base):                      # own result files (web text) are never perceived
            self.inbox = None
        mind_cfg, mind = self.cfg["mind"], None
        if mind_cfg["enabled"]:
            mind = deciding.MindClient(os.path.expanduser(mind_cfg["python"]), os.path.expanduser(mind_cfg["worker"]),
                                       os.path.expanduser(mind_cfg["state"] or os.path.join(base, "mind")),
                                       os.path.expanduser(mind_cfg["weights"]) or None,
                                       log_path=os.path.join(base, "log", "mind.log"))
        self.deciders = deciding.DeciderSet(deciding.BanditDecider(os.path.join(base, "deciders"), seed=seed), mind,
                                            "mind" if mind and mind_cfg["active"] else "bandit", log=self._log_verdict)
        self.llm = llm or llmclient.RelayClient(base, stopped=self.stopped, on_ledger=self.ledger)
        self.search = reads.SearchClient(base, stopped=self.stopped)
        reader = reads.Reads(self.source, self.store, self.inbox, self.search,
                             lambda a: presence.policy.may_act_alone(a, self.stopped(), optins=optins),
                             words=src["private_words"] + src["work_words"])
        self.will = Will(self.store, self.deciders, self.llm, presence, self.diary, base, self.cfg, clock=clock,
                         stop=self.stopped, set_stop=self.set_stop, reader=reader)
        self.signals = Signals(self.store, self.deciders, self.will, base, self.cfg)
        self.next_pulse = 0.0

    # ------------------------------------------------------------------ STOP, records
    def stop_files(self):
        return [p for p in (os.path.join(self.base, "STOP"), os.path.join(self.conf, "STOP")) if os.path.lexists(p)]

    def stopped(self):
        return bool(self.stop_files())

    def set_stop(self, reason):
        path = os.path.join(self.base, "STOP")
        if not os.path.lexists(path):
            with open(path, "x", encoding="utf-8") as f:
                f.write(reason[:200] + "\n")
            self.will.log("stopped", reason)

    def ledger(self, led):
        self.store.put("ledger", led)
        history = self.store.get("cost_by_day") or {}
        history[led["day"]] = {k: led[k] for k in ("calls", "tokens", "eur")}
        self.store.put("cost_by_day", history)

    def _log_verdict(self, what, ref, v, active):
        self.store.db.execute("INSERT INTO verdicts(decider,active,what,ref,yes,score,std,why,ts) "
                              "VALUES(?,?,?,?,?,?,?,?,?)", (v.decider, int(active), what + (":fallback" if v.fallback
                              else ""), str(ref), int(v.yes), v.score, v.std, v.why, self.clock()))

    # ------------------------------------------------------------------ perception
    def perceive(self):
        state, wm, purged = self.source.read_state(self.store.get("wm:state"))
        for gone in purged:                                # a whole session, or one message of it
            sid, mid = gone if isinstance(gone, tuple) else (gone, None)
            self.store.purge_events("%s:%s:%s" % (self.source.name, sid, "" if mid is None else mid),
                                    exact=mid is not None)
        memory, seen = self.source.read_memory(self.store.get("wm:memory"))
        files = []
        if self.inbox:
            files, inbox_seen = perception.read_dir(self.inbox, "inbox", "file_added", self.store.get("wm:inbox"), True)
            self.store.put("wm:inbox", inbox_seen)
        for e in state + memory + files:
            if e.get("category", "ok") != "ok":
                continue                                       # excluded sessions leave no row at all
            e["id"] = self.store.add_event(e["source"], e["kind"], e.get("ref"), e.get("digest", ""), e.get("sha"),
                                           e.get("salience", 0.0), e.get("ts"))
        fresh = [e for e in state + memory + files if e.get("id")]
        self.signals.user_messages([e for e in state if e.get("ts")])
        self.will.commitments(fresh)
        self.store.put("wm:state", wm)
        self.store.put("wm:memory", seen)
        self.deciders.perceive([self._mind_event(e) for e in state])
        return len(fresh)

    def _mind_event(self, e):
        category = e.get("category", "ok")                 # anything the worker does not know it treats as private
        out = {"id": e["ref"], "ts": e["ts"], "source": e["source"], "session": e.get("session", ""),
               "kind": "user_msg" if e["kind"] in ("user_msg", "activity") else e["kind"], "category": category}
        if category == "ok" and e.get("text"):
            out["text"] = redact.redact(e["text"], 4000, personal=False)
        return out

    # ------------------------------------------------------------------ loop
    def tick(self):
        """One short step. Returns what the pulse did, if one ran."""
        if self.stopped():                                  # remembered: a stop soon after a message rejects it
            since = min(os.lstat(p).st_mtime for p in self.stop_files())
            if self.store.get("stop_at") != since:
                self.store.put("stop_at", since)
            return "stop"
        self.signals.confirm_sent()
        self.signals.replies()
        if self.stopped():
            return "stop"
        self.will.release()
        if self.clock() < self.next_pulse:
            return None
        self.next_pulse = self.clock() + self.cfg["pulse_s"]
        self.perceive()
        result = self.will.cycle()
        self.signals.close_due(stop_at=self.store.get("stop_at"))
        self.diary.write_agenda(self.will.items(100), self.clock())
        self.store.put("last_pulse", {"ts": self.clock(), "result": result})
        return result

    def run(self, ticks=None):
        lock = open(os.path.join(self.base, "run", "seedd.lock"), "a")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SystemExit("seedd is already running")
        if hasattr(self.llm, "sweep"):
            self.llm.sweep()
        self.search.sweep()
        n = 0
        while ticks is None or n < ticks:
            n += 1
            try:
                self.tick()
            except Exception as e:                             # keep running; the class name only, no content
                self.diary.write({"ts": self.clock(), "verb": "held_back", "text": "error %s" % type(e).__name__})
                print("seedd: error %s" % type(e).__name__, file=sys.stderr, flush=True)
                time.sleep(30)
            time.sleep(TICK_S)


# ---------------------------------------------------------------------- command line
def _read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def status(base=BASE, conf=CONF, now=None):
    """Plain facts from the local files; no content."""
    now = time.time() if now is None else now
    cfg = load_config(conf)
    out = ["Nerveseed %s  mode %s" % (VERSION, cfg["mode"])]
    stops = [d for d in (base, conf) if os.path.lexists(os.path.join(d, "STOP"))]
    out.append("STOP: %s" % ("yes (%s)" % ", ".join(stops) if stops else "no"))
    out.append("read-only tools: chat sessions %s, web search %s" % tuple(
        "on" if cfg["tools"][k] else "off" for k in ("read_session", "web_search")))
    check = _read_json(os.path.join(conf, "channel.json"))
    age = now - check.get("ts", 0)
    out.append("channel: %s" % ("ok, checked %d s ago" % age if check.get("ok") and age < 180 else
                                "not ready (plugin not running, or the group check failed)"))
    if os.path.exists(os.path.join(base, "seed.db")):
        store = Store(os.path.join(base, "seed.db"))
        for day, c in sorted((store.get("cost_by_day") or {}).items())[-7:]:
            cost = ", %.2f EUR (estimate from Hermes)" % c["eur"] if c["eur"] else ""   # 0.22 / 0.23 report none
            out.append("model calls %s: %d of %d, %d tokens%s" % (day, c["calls"], RELAY_CALLS, c["tokens"], cost))
        today = time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1))
        held = store.db.execute("SELECT COUNT(*) FROM deliveries WHERE status IN ('queued','held')").fetchone()[0]
        out.append("agenda: %d open   messages today: %d   held: %d   quiet now: %s"
                   % (store.count_open(), len(store.deliveries_since(today)), held,
                      "yes" if in_quiet(now, cfg["quiet"]) else "no"))
        last = store.get("last_pulse")
        out.append("last pulse: %s" % ("%d s ago (%s)" % (now - last["ts"], last["result"]) if last else "never"))
    return "\n".join(out)


def doctor(base=BASE, conf=CONF):
    checks = []
    try:
        cfg = load_config(conf)
        checks.append((True, "config.json is valid"))
    except (ConfigError, ValueError, OSError) as e:
        return [(False, "config.json: %s" % e)]
    toml = os.path.join(conf, "courier.toml")
    text = open(toml, encoding="utf-8").read() if os.path.exists(toml) else ""
    checks.append(('target = "telegram:-' in text and "XXXX" not in text, "courier.toml names your own group"))
    checks.append((bool(text) and not os.stat(toml).st_mode & 0o022, "courier.toml is not writable by others"))
    db = os.path.join(os.path.expanduser(cfg["hermes_home"]), "state.db")
    checks.append((os.path.exists(db), "Hermes chat store found"))
    check = _read_json(os.path.join(conf, "channel.json"))
    checks.append((bool(check.get("ok")) and time.time() - check.get("ts", 0) < 180,
                   "plugin is running and the group holds only you and your bot"))
    checks.append((sys.platform != "darwin" or os.path.exists("/usr/bin/sandbox-exec"), "macOS sandbox available"))
    checks.append((os.path.exists(os.path.join(HERE, "sandbox", "seed.sb")), "sandbox profile present"))
    checks.append((bool(cfg["sources"]["work_words"]) or cfg["opt_in"]["work_sessions"],
                   "you named your employer / work words (sources.work_words) so those chats stay excluded"))
    if cfg["tools"]["web_search"]:
        found = _read_json(os.path.join(conf, "search.json"))      # written by the plugin inside Hermes
        fresh = time.time() - found.get("ts", 0) < 180
        checks.append((bool(found.get("ok")) and fresh, "web search ready" if found.get("ok") and fresh else
                       "web search refused: %s" % (found.get("why") if fresh else "no check from the plugin yet")))
    return checks


def setup(conf=CONF):
    """Write config templates that do not exist yet. Never touches Hermes."""
    os.makedirs(conf, mode=0o700, exist_ok=True)
    hermes = next((p for p in (os.path.expanduser("~/.local/bin/hermes"), "/opt/homebrew/bin/hermes",
                               "/usr/local/bin/hermes") if os.path.exists(p)), "/ABSOLUTE/PATH/TO/hermes")
    written = []
    for name, body in (("config.json", json.dumps(DEFAULTS, indent=2) + "\n"),
                       ("courier.toml", COURIER_TEMPLATE.format(hermes=hermes))):
        path = os.path.join(conf, name)
        if not os.path.exists(path):
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(body)
            written.append(path)
    return written


def main(argv, base=BASE, conf=CONF):
    cmd = argv[0] if argv else "status"
    if cmd == "run":
        Host(base, conf).run()
    elif cmd == "status":
        print(status(base, conf))
    elif cmd in ("agenda", "diary"):
        name = "AGENDA.md" if cmd == "agenda" else \
            os.path.join("diary", (argv[1] if len(argv) > 1 else time.strftime("%Y-%m-%d")) + ".md")
        path = os.path.join(base, os.path.normpath("/" + name).lstrip("/"))
        print(open(path, encoding="utf-8").read() if os.path.exists(path) else "nothing yet")
    elif cmd == "stop":
        os.makedirs(conf, mode=0o700, exist_ok=True)
        open(os.path.join(conf, "STOP"), "a").close()
        print("Stopped. No model calls, no messages, until `nerveseed resume`.")
    elif cmd == "resume":
        for d in (base, conf):
            if os.path.lexists(os.path.join(d, "STOP")):
                os.unlink(os.path.join(d, "STOP"))
        print("Resumed.")
    elif cmd == "doctor":
        checks = doctor(base, conf)
        for ok, what in checks:
            print(("ok    " if ok else "FAIL  ") + what)
        return 0 if all(ok for ok, _ in checks) else 1
    elif cmd == "setup":
        for path in setup(conf):
            print("wrote " + path)
        print("Next: fill courier.toml, install the plugin (see INSTALL.md), restart the Hermes gateway, "
              "then `nerveseed doctor`.")
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
