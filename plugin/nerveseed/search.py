"""Nerveseed web search relay: the one Hermes tool Nerveseed uses. Runs inside Hermes, outside the sandbox.
The sandboxed process writes tool/req/<id>.json = {"id", "query"}; only this code lets a query leave: no STOP,
tools.web_search true in the user's config.json (default off), only the provider the user configured in Hermes (no
keyless service unless allowed), the filter passed, the daily cap booked first. Stdlib only.
"""
import json, logging, os, re, threading, time, unicodedata

from . import folder, put, set_stop, stopped, take

log = logging.getLogger("nerveseed")
TOOL = "web_search"                                              # the only tool name this code can ever dispatch
CAP_DAY, MAX_RESULTS, TIMEOUT_S, MAX_REFUSED = 10, 5, 30, 3
ID_RE, PUNCT = re.compile(r"[0-9a-f]{1,32}"), "-.,'?+"
KEYED = ("exa", "parallel", "firecrawl", "keenable", "tavily")   # vendors with an anonymous tier; key <NAME>_API_KEY
PRIVATE_WORDS = (r"\b(?:privat\w*|private|intim\w*|pers[oö]nlich\w*|therap\w+|diagnos\w+|arzt\w*|ärzt\w+|doctor|"
                 r"beziehungs?\w*|sex\w*|tagebuch)\b")           # the two lists of perception.py (a test compares)
WORK_WORDS = (r"\b(?:service[- ]?desk\w*|helpdesk\w*|arbeitgeber\w*|arbeitszeit\w*|stundenzettel\w*|timesheet\w*|"
              r"employer\w*|payroll\w*|gehaltsabrechnung\w*)\b")
# domain-like words, and forms the diary would mask as a credential
BLOCK = re.compile(r"(?i)www\.|[^\W_]\.(?=[^\W\d_]{2}|xn--)|\b(?:authorization|bearer|basic)\s+[\w.\-]{12,}")


def check_query(q, words=()):
    """None if the query may leave, else the reason (words: the user's patterns). It cannot recognise names."""
    if not isinstance(q, str) or q != unicodedata.normalize("NFKC", q):
        return "text"
    parts = q.split(" ")
    if not 3 <= len(q) <= 120 or len(parts) > 12 or "" in parts:
        return "length"
    if any(not (c.isalnum() or c == " " or c in PUNCT) for c in q):
        return "character"
    if sum(c.isdigit() for c in q) > 8 or re.search(r"\d{6}", q):
        return "digits"
    if any(len(w) > 24 or len(w) >= 12 and any(map(str.isdigit, w)) and any(map(str.isalpha, w)) for w in parts):
        return "long token"
    if BLOCK.search(q):
        return "link or credential form"
    try:
        patterns = [re.compile(p, re.I) for p in (PRIVATE_WORDS, WORK_WORDS) + tuple(words)]
    except (re.error, TypeError):
        return "word list"
    joined = re.sub(r"[-.,'?+]", "", q)
    return "private or work word" if any(p.search(q) or p.search(joined) for p in patterns) else None


def settings(conf):
    """(tools table, own word patterns) from the user's config.json; unreadable = everything off."""
    try:
        with open(os.path.join(conf, "config.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        src = cfg.get("sources") or {}
        words = list(src.get("private_words") or []) + list(src.get("work_words") or [])
        return dict(cfg.get("tools") or {}), words
    except (OSError, ValueError, TypeError, AttributeError):
        return {}, []


def ring_keyless(name):  # Hermes 0.22: without the user's key = the vendor's anonymous tier or the ring (fails over)
    from plugins.web._common import provider_env, use_keyless
    key = provider_env(name.upper() + "_API_KEY")
    return not key if name == "firecrawl" else use_keyless(name, key)   # firecrawl: the ring or its anonymous cloud


def provider_problem(hermes, allow_keyless, keyless=ring_keyless):
    """None if a search goes only to the provider the user configured in Hermes, else why not."""
    web = hermes.get("web") or {}
    if "web" in ((hermes.get("agent") or {}).get("disabled_toolsets") or []):
        return "the web toolset is disabled in Hermes"
    if allow_keyless:
        return None
    name = str(web.get("search_backend") or web.get("backend") or "").strip().lower()
    if not name:
        return "no web search provider configured in Hermes (web.search_backend)"
    if name == "nous" or web.get("use_gateway") and not web.get("search_backend"):
        return "the managed Nous route can pass a search on to a second provider (set a direct web.search_backend)"
    if name in ("ddgs", "searxng"):
        return "%s asks several search engines (needs tools.allow_keyless_metasearch)" % name
    if web.get("keyless_rescue", True) is not False and web.get("keyless_fallback", True) is not False:
        return "Hermes would retry a failed search on keyless services (set web.keyless_rescue: false)"
    return "%s would use the keyless services here (no key)" % name if name in KEYED and keyless(name) else None


def clean(raw):
    """Hermes' answer -> at most MAX_RESULTS {title, url, description}, control characters removed."""
    data = json.loads(raw)
    if data.get("success") is not True:
        raise ValueError("search failed")
    out = []
    for hit in ((data.get("data") or {}).get("web") or [])[:MAX_RESULTS]:
        row = {k: "".join(" " if unicodedata.category(c)[0] == "C" else c for c in str(hit.get(k) or ""))[:n]
               for k, n in (("title", 150), ("url", 300), ("description", 300))}
        if not row["url"].startswith(("https://", "http://")) or " " in row["url"]:
            row["url"] = ""
        out.append(row)
    return out


class Searcher:
    def __init__(self, dispatch, state, hermes_config, base, conf, version="", clock=time.time, keyless=ring_keyless):
        self.dispatch, self.state, self.hermes_config, self.version = dispatch, state, hermes_config, str(version)
        self.base, self.conf, self.clock, self.keyless = base, conf, clock, keyless

    def problem(self, tools):
        if not self.version.startswith("0.22."):                 # the provider checks were read in 0.22 only
            return "web search works with Hermes 0.22 only (this is %s)" % (self.version or "unknown")
        try:
            return provider_problem(self.hermes_config(), tools.get("allow_keyless_metasearch") is True, self.keyless)
        except Exception as e:                                   # cannot check = no search
            return "cannot check the provider (%s)" % type(e).__name__

    def handle(self, rid, req):
        today = time.strftime("%Y-%m-%d", time.localtime(self.clock()))
        led = self.state.get("search_ledger") or {}              # in Hermes' plugin state, not in BASE
        if led.get("day") != today:
            led = {"day": today, "n": 0, "shape": [], "refused": []}
        tools, words = settings(self.conf)
        error, results = None, []
        if not isinstance(req, dict) or set(req) != {"id", "query"} or req["id"] != rid:
            error = self.strike(led, "shape", 2, "shape")
        elif stopped(self.base, self.conf):
            error = "stop"
        elif tools.get("web_search") is not True:
            error = "off"
        elif self.problem(tools):
            error = "provider: " + str(self.problem(tools))
        elif check_query(req["query"], words):
            error = self.strike(led, "refused", MAX_REFUSED, check_query(req["query"], words))
        elif led["n"] >= CAP_DAY:
            error = "cap"
        else:
            led["n"] += 1
            self.state.set("search_ledger", led)                 # booked before the call
            try:
                self.record(req["query"])
                results = self.search(req["query"])
            except Exception as e:                               # class name only: messages may echo the query
                error = type(e).__name__
        self.state.set("search_ledger", led)
        return {"id": rid, "ok": error is None, "error": error, "results": results}

    def strike(self, led, kind, limit, why):
        led[kind] = [t for t in led[kind] if t > self.clock() - 3600] + [self.clock()]
        if len(led[kind]) >= limit:
            set_stop(self.base)
        return "refused: " + why

    def record(self, query):
        """The user's own record of what left, where the sandboxed process cannot write. No record, no search."""
        with folder(self.conf) as fd:
            f = os.open("search_log.txt", os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600, dir_fd=fd)
            with os.fdopen(f, "a", encoding="utf-8") as out:
                out.write("%s\t%s\n" % (time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(self.clock())), query))

    def search(self, query):
        box = {}

        def call():
            try:
                box["raw"] = self.dispatch(TOOL, {"query": query, "limit": MAX_RESULTS})
            except Exception as e:
                box["error"] = e
        worker = threading.Thread(target=call, name="nerveseed-search", daemon=True)
        worker.start()
        worker.join(TIMEOUT_S)
        if "raw" not in box:
            raise box.get("error") or TimeoutError()
        return clean(box["raw"])

    def publish(self):
        """For `nerveseed doctor`: whether a search could run, and why not."""
        tools = settings(self.conf)[0]
        on = tools.get("web_search") is True
        why = self.problem(tools) if on else None
        with folder(self.conf) as fd:
            put(fd, "search.json", {"on": on, "ok": on and why is None, "why": why, "ts": self.clock()})

    def poll_once(self):
        with folder(self.base, "tool", "req") as req_fd, folder(self.base, "tool", "resp") as resp_fd:
            for name in sorted(os.listdir(req_fd)):
                rid = name[:-5]
                if not name.endswith(".json") or not ID_RE.fullmatch(rid):
                    continue
                try:
                    try:
                        req = take(req_fd, name, 2048)
                    except ValueError:
                        req = None
                    put(resp_fd, name, self.handle(rid, req))
                except Exception:
                    log.warning("nerveseed: search relay failed for one request", exc_info=True)
