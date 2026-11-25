"""Nerveseed Hermes plugin: the only Nerveseed code inside Hermes (credential scope). Stdlib only, thin shell.
1. intercept: EVERY inbound message of the dedicated Nerveseed Telegram group is diverted. The main agent never sees
   it, so no session exists there and `hermes send` has nothing to mirror into. The owner's messages go to replies/.
2. channel check: asks your own bot (read-only getChat, getChatMemberCount, getChatMember) that the group exists and
   holds exactly you and the bot, and writes channel.json. Without a fresh ok there, the courier sends nothing.
3. relay: llm/req/<id>.json -> ctx.llm.complete (your model, no overrides, no tools) -> llm/resp/, under hard caps.
4. web search, off by default: search.py, the one place a Hermes tool (web_search) is called.
"""
import asyncio, contextlib, fcntl, json, logging, os, re, stat, sys, threading, time
from contextlib import contextmanager

log = logging.getLogger("nerveseed")
BASE = os.path.expanduser("~/.nerveseed")          # shared with the sandboxed process: everything there is untrusted
CONF = os.path.expanduser("~/.config/nerveseed")   # written by the user, this plugin and the courier only
CAP_CALLS, CAP_TOKENS, CAP_EUR, EUR_PER_USD = 36, 400_000, 3.00, 0.95   # per day; Hermes 0.22/0.23 report no cost_usd
MAX_TOKENS, MAX_CHARS, MAX_MSGS, CHECK_S = 1500, 40_000, 3, 60
PURPOSES = {"think", "work", "compose"}
ID_RE = re.compile(r"[0-9a-f]{1,32}")
BOT_READS = ("get_chat_info", "get_chat_member_count", "get_chat_member")     # the only bot calls ever made, all reads
KILL_RE = re.compile(r"\b(?:stop+|halt)\s+nerveseed\b|\bnerveseed\s+(?:stop+|halt|aus)\b|^\s*/stop(?:@\w+)?\b", re.I)


@contextmanager
def folder(root, *parts):
    """Directory fd at or below `root`, never through a symlink."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK         # a planted pipe must not block
    fd = os.open(root, flags)
    try:
        for p in parts:
            fd, old = os.open(p, flags, dir_fd=fd), fd
            os.close(old)
        yield fd
    finally:
        os.close(fd)


def put(fd, name, obj):
    """Atomic JSON write into directory fd: fresh temp file, no symlink is followed."""
    tmp = ".%s.%d.tmp" % (name, os.getpid())
    with contextlib.suppress(FileNotFoundError):
        os.unlink(tmp, dir_fd=fd)
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd), "w") as f:
        json.dump(obj, f)
    os.replace(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)


def take(fd, name, limit):
    """Read and remove one request; only a regular, single-link, small file. Raises ValueError / OSError."""
    try:
        with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), "rb") as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > limit:
                raise ValueError("not a plain small file")
            return json.loads(f.read(limit))
    finally:
        os.unlink(name, dir_fd=fd)


def stopped(base=BASE, conf=CONF):
    return any(os.path.lexists(os.path.join(d, "STOP")) for d in (base, conf))


def set_stop(base=BASE):
    with folder(base) as fd, contextlib.suppress(FileExistsError):
        os.close(os.open("STOP", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd))


def channel(conf=CONF):
    """(group chat id, owner user id) from the user-owned courier.toml; a group of its own only, never a topic."""
    try:
        with open(os.path.join(conf, "courier.toml")) as f:
            text = f.read(4096)
    except OSError:
        return None, None
    chat = re.search(r'^target\s*=\s*"telegram:(-\d{5,20})"\s*$', text, re.M)
    owner = re.search(r'^owner\s*=\s*"(\d{3,20})"\s*$', text, re.M)
    return chat and chat.group(1), owner and owner.group(1)


def intercept(event, base=BASE, conf=CONF, clock=time.time):
    """Never raises. None = not our group, untouched. Anything in our group is skipped, whatever else fails."""
    try:
        chat, owner = channel(conf)
        src = event.source
        if not chat or getattr(src.platform, "value", src.platform) != "telegram" or str(src.chat_id) != chat:
            return None
    except Exception:
        return None
    try:
        user, text = str(src.user_id or ""), str(event.text or "")[:4000]
        kill = bool(KILL_RE.search(text))
        if kill or (user and owner and user != owner):          # kill phrase, or a third person in the group
            set_stop(base)
        if user and user == owner:
            msg, now = re.sub(r"\W", "", str(event.message_id or ""))[:32], clock()
            reply_to = getattr(event, "reply_to_message_id", None)
            with folder(base, "replies") as fd:
                put(fd, "%d-%s.json" % (now * 1000, msg), {"ts": now, "message_id": msg, "stop": kill,
                    "reply_to": None if reply_to is None else str(reply_to)[:32], "text": text})
    except Exception:
        log.warning("nerveseed: could not record a message of its group", exc_info=True)
    return {"action": "skip", "reason": "nerveseed"}


def check_channel(runner, chat, owner, timeout=15):
    """True only if the chat exists, is a plain group, and its two members are the owner and this bot."""
    adapter = next(a for p, a in runner.adapters.items() if getattr(p, "value", p) == "telegram")

    def ask(name, *args):
        if name not in BOT_READS:
            raise PermissionError(name)
        method = getattr(adapter if name == "get_chat_info" else adapter._bot, name)
        return asyncio.run_coroutine_threadsafe(method(*args), runner._gateway_loop).result(timeout)
    info = ask("get_chat_info", chat)
    if info.get("error") or info.get("type") != "group" or info.get("is_forum"):
        return False
    if ask("get_chat_member_count", int(chat)) != 2:
        return False
    status = ask("get_chat_member", int(chat), int(owner)).status
    return str(getattr(status, "value", status)) in ("creator", "administrator", "member")


def publish_status(runner, conf=CONF, clock=time.time):
    chat, owner = channel(conf)
    ok = False
    try:
        ok = bool(chat and owner) and check_channel(runner, chat, owner)
    except Exception as e:                                  # fail closed; no ids in the log
        log.warning("nerveseed: channel check failed (%s)", type(e).__name__)
    with folder(conf) as fd:
        put(fd, "channel.json", {"chat": chat, "ok": ok, "ts": clock()})


def config_ok(cfg):
    """No capability grant at all: no model override, gateway injection, platform actions or tool override."""
    e = (((cfg or {}).get("plugins") or {}).get("entries") or {}).get("nerveseed") or {}
    flags = list(e.items()) + list((e.get("llm") or {}).items())
    return not (e.get("granted_capabilities") or any(str(k).startswith("allow") and v for k, v in flags))


def check_request(req):
    """Exactly {id, purpose, messages, max_tokens}; returns error text or None."""
    if not isinstance(req, dict) or set(req) != {"id", "purpose", "messages", "max_tokens"}:
        return "fields"
    if not isinstance(req["id"], str) or not ID_RE.fullmatch(req["id"]) or req["purpose"] not in PURPOSES:
        return "id/purpose"
    m, mt = req["messages"], req["max_tokens"]
    if type(mt) is not int or not 1 <= mt <= MAX_TOKENS:
        return "max_tokens"
    if not isinstance(m, list) or not 1 <= len(m) <= MAX_MSGS:
        return "messages"
    for x in m:
        if not isinstance(x, dict) or set(x) != {"role", "content"} or x["role"] not in ("system", "user") \
                or not isinstance(x["content"], str):
            return "message shape"
    return "too long" if sum(len(x["content"]) for x in m) > MAX_CHARS else None


class Relay:
    def __init__(self, llm, state, base=BASE, conf=CONF, clock=time.time):
        self.llm, self.state, self.base, self.conf, self.clock = llm, state, base, conf, clock

    def handle(self, req):
        today = time.strftime("%Y-%m-%d", time.localtime(self.clock()))
        led = self.state.get("ledger") or {}                   # lives in Hermes' plugin state, not in BASE
        if led.get("day") != today:
            led = {"day": today, "calls": 0, "tokens": 0, "eur": 0.0, "refused": []}
        err = check_request(req)
        if err:                                                # a second refusal within 1 h -> STOP
            led["refused"] = [t for t in led["refused"] if t > self.clock() - 3600] + [self.clock()]
            if len(led["refused"]) >= 2:
                set_stop(self.base)
            out = {"ok": False, "error": "refused: " + err}
        elif stopped(self.base, self.conf):
            out = {"ok": False, "error": "stop"}
        elif led["calls"] >= CAP_CALLS or led["tokens"] >= CAP_TOKENS or led["eur"] >= CAP_EUR:
            out = {"ok": False, "error": "cap"}
        else:
            led["calls"] += 1
            self.state.set("ledger", led)                      # book the call before it runs
            try:
                r = self.llm.complete(req["messages"], max_tokens=req["max_tokens"], timeout=150,
                                      purpose="nerveseed-" + req["purpose"])
                u = r.usage                                    # no usage reported -> count a pessimistic estimate
                led["tokens"] += int(u.total_tokens or 0) or \
                    sum(len(m["content"]) for m in req["messages"]) // 3 + req["max_tokens"]
                led["eur"] += float(u.cost_usd or 0) * EUR_PER_USD
                out = {"ok": True, "text": str(r.text), "usage": {"input": u.input_tokens or 0,
                       "output": u.output_tokens or 0, "cost_usd": u.cost_usd}}
            except Exception as e:                             # provider error: report, never raise into Hermes
                out = {"ok": False, "error": type(e).__name__}
        self.state.set("ledger", led)
        return dict(out, ledger={k: led[k] for k in ("day", "calls", "tokens", "eur")})

    def poll_once(self):
        with folder(self.base, "llm", "req") as req_fd, folder(self.base, "llm", "resp") as resp_fd:
            for name in sorted(os.listdir(req_fd)):
                rid = name[:-5]
                if not name.endswith(".json") or not ID_RE.fullmatch(rid):
                    continue
                try:
                    try:
                        req = take(req_fd, name, 6 * MAX_CHARS)
                    except ValueError:
                        req = None
                    if isinstance(req, dict) and req.get("id") != rid:
                        req = None
                    put(resp_fd, name, dict(self.handle(req), id=rid))
                except Exception:
                    log.warning("nerveseed: relay failed for one request", exc_info=True)


def run(make_relay, done, period=1.0, make_search=None):
    """Works only inside a running gateway, and in one process at a time (flock). The model, state and tool handles
    are first touched there (Hermes' own plugin validator registers plugins without them)."""
    relay, searcher, lock, checked = None, None, None, 0.0
    while not done.wait(period):
        try:
            ref = getattr(sys.modules.get("gateway.run"), "_gateway_runner_ref", None)
            runner = ref() if ref else None
            if runner is None:
                continue
            relay = relay or make_relay()
            if lock is None:
                with folder(relay.base, "run") as fd:
                    f = os.open("relay.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=fd)
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    os.close(f)
                    continue
                lock = f
            due = relay.clock() - checked >= CHECK_S
            if due:
                checked = relay.clock()
                publish_status(runner, relay.conf, relay.clock)
            relay.poll_once()
            if make_search:                                          # after the relay: its failure stays its own
                searcher = searcher or make_search(relay)
                if due:
                    searcher.publish()
                searcher.poll_once()
        except Exception:
            log.warning("nerveseed: relay loop error", exc_info=True)
            done.wait(30)
    if lock is not None:
        os.close(lock)


def register(ctx):
    ctx.register_hook("pre_gateway_dispatch", lambda event=None, **_: intercept(event))   # first: the safety part
    for d in ("llm/req", "llm/resp", "tool/req", "tool/resp", "replies", "run"):
        os.makedirs(os.path.join(BASE, d), mode=0o700, exist_ok=True)
    os.makedirs(CONF, mode=0o700, exist_ok=True)
    from hermes_cli.config import load_config_readonly
    if not config_ok(load_config_readonly()):
        set_stop(BASE)
        log.error("nerveseed: relay off, STOP set: remove capability grants / allow_* flags from this plugin's entry")
        return
    done = threading.Event()
    ctx.on_unload(done.set)

    def make_search(relay):
        from hermes_cli import __version__
        from .search import Searcher
        return Searcher(ctx.dispatch_tool, ctx.state, load_config_readonly, relay.base, relay.conf, __version__)
    threading.Thread(target=run, args=(lambda: Relay(ctx.llm, ctx.state), done, 1.0, make_search),
                     name="nerveseed-relay", daemon=True).start()
