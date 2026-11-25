"""Perception: turn changes in Hermes' own chat store into events (N2 architecture §3). Read-only, no LLM.

Per watched Hermes home (default profile = ~/.hermes, named profile = ~/.hermes/profiles/<name>):
  state.db       new messages the user wrote in their own chats (telegram, cli, desktop, tui); opened mode=ro.
                 With tools.read_session, one task may also read the session(s) it came from (read_session below)
                 Hermes 0.23.x stores CLI / TUI / Desktop chats as source 'local'; SURFACE maps them back
  memories/      MEMORY.md, USER.md: new entries          -- off unless opted in
  inbox dir      files the user drops for Nerveseed       -- off unless opted in
Never read (frozen filter N1 §2.1, presence K1, critic2 D4):
  cron sessions, cron output files, jobs.json; cron deliveries mirrored into a chat and the user's replies to them
  (also replies that quote a delivery); messages the bot only observed in a group; rows Hermes writes under the user's
  name (own_words below); assistant, tool and system rows are never turned into events (read_session shows assistant
  text to one report call, never tool or system rows); other profiles; auth / env files.
What looks private/intimate or employer-related yields a bare activity tick (time only): no text, no session id.
Detection is heuristic (word lists + configured words), at two levels:
  session   its title, chat name or chat id matches: excluded for good, and what was stored from it earlier is purged
            with everything derived from it;
  message   its text matches: that message, and every message of the session in the HOLD_S after it (each new match
            starts the time again). A match in an answer also removes the user messages it answers. Other messages of
            the session stay.
Content of an allowed source is redacted before it is stored.
"""
import hashlib
import os
import re
import sqlite3
import stat
import time

import redact

CHAT_SOURCES = ("telegram", "cli", "desktop", "tui")                  # the user's own chats; anything else is ignored
CRON_PREFIXES = ("[Cron delivery:", '[Cronjob "')                    # cron/scheduler_delivery.py, 0.22 and 0.23.4
# a user's reply that quotes a scheduled delivery: Hermes 0.23.4 names it, 0.22 quotes the delivery's header
CRON_REPLY = re.compile(r'\[Replying to(?: an earlier scheduled cron delivery|[^"\n]{0,40}: "\s*'
                        r'(?:Cronjob Response: |\[Cron delivery:|\[Cronjob "))')
# the surface of a chat row: Hermes 0.23.x re-labels CLI / TUI / Desktop chats 'local' (Desktop is created as 'gui')
# and keeps the surface in created_source; every other label stays as it is
SURFACE = ("CASE WHEN s.source='gui' THEN 'desktop' WHEN s.source='local' AND s.created_source IN ('gui','desktop') "
           "THEN 'desktop' WHEN s.source='local' AND s.created_source IN ('cli','tui') THEN s.created_source "
           "ELSE s.source END")
# openings of rows Hermes writes under role 'user' (its agent/context_compressor.py _SYNTHETIC_USER_ROW_PREFIXES and
# title_generator _MACHINE_PREFIXES, process and delegation notices, the webhook mirror); it also marks many of its
# rows in messages.display_kind
MACHINE_PREFIXES = ("[System:", "[System note:", "[SYSTEM]", "[Runtime note:", "[CONTEXT", "[PRIOR CONTEXT",
                    "[Planning state preserved", "[Your active task list", "[IMPORTANT:", "[ASYNC ",
                    "[Webhook delivery:", "A background fan-out of ", "A background subagent you dispatched",
                    "Cronjob Response:")
STEER_OPEN, STEER_CLOSE = "[OUT-OF-BAND USER MESSAGE", "[/OUT-OF-BAND USER MESSAGE]"      # your mid-turn message
PRIVATE_WORDS = (r"\b(?:privat\w*|private|intim\w*|pers[oö]nlich\w*|therap\w+|diagnos\w+|arzt\w*|ärzt\w+|doctor|"
                 r"beziehungs?\w*|sex\w*|tagebuch)\b")
# generic only: the user adds the employer's name and own work words in config (sources.work_words)
WORK_WORDS = (r"\b(?:service[- ]?desk\w*|helpdesk\w*|arbeitgeber\w*|arbeitszeit\w*|stundenzettel\w*|timesheet\w*|"
              r"employer\w*|payroll\w*|gehaltsabrechnung\w*)\b")
MEMORY_FILES = ("MEMORY.md", "USER.md")
MEMORY_SEP = "\n§\n"
MAX_FILE_BYTES = 64 * 1024
HOLD_S = 30 * 60               # after a matching message, its session's messages stay time-only (talk goes on)
FORBIDDEN_NAMES = re.compile(r"(?i)(^|/)(auth\.json|\.env|.*\.key|.*\.pem|id_[a-z0-9]+|credentials?.*)$")


def _sha(s):
    return hashlib.sha256(s.encode("utf-8", "replace")).hexdigest()[:16]


def salience(kind, text=""):
    base = {"user_msg": 0.6, "assistant_msg": 0.25, "cron_run": 0.4, "memory_changed": 0.5, "file_added": 0.5,
            "session_started": 0.2}.get(kind, 0.1)
    t = (text or "").lower()
    if re.search(r"\b(frist|deadline|abgabe|fällig|due|bis (morgen|heute|montag|dienstag|mittwoch|donnerstag|freitag)"
                 r"|termin|meeting|rechnung|invoice|dringend|urgent|asap)\b", t):
        base += 0.2
    if re.search(r"\d{1,2}\.\d{1,2}\.(\d{2,4})?", t):
        base += 0.1
    if "?" in t:
        base += 0.05
    return round(min(base, 1.0), 3)


def open_ro(db_path, tries=3):
    """Read-only connection; retries on transient lock / I/O errors (Hermes does the same)."""
    last = None
    for i in range(tries):
        try:
            con = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True, timeout=2)
            con.row_factory = sqlite3.Row
            con.execute("SELECT 1 FROM sessions LIMIT 1")
            return con
        except sqlite3.OperationalError as e:
            last = e
            time.sleep(0.2 * (i + 1))
    raise last


class Rules:
    """Which sessions are excluded from content. Extra patterns come from the user's config; the defaults stay."""

    def __init__(self, private=(), work=(), allow_work=False):
        self.private = [re.compile(x, re.I) for x in (PRIVATE_WORDS,) + tuple(private)]
        self.work = [re.compile(x, re.I) for x in (WORK_WORDS,) + tuple(work)]
        self.allow_work = bool(allow_work)

    def classify(self, *texts):
        """"private" | "work" | "ok" over title, chat name, chat id and message texts."""
        for category, patterns in (("private", self.private), ("work", self.work)):
            if category == "work" and self.allow_work:
                continue
            if any(p.search(str(t)) for t in texts if t for p in patterns):
                return category
        return "ok"


def is_cron_delivery(text):
    return str(text or "").lstrip().startswith(CRON_PREFIXES)


def is_cron_reply(text):
    return bool(CRON_REPLY.search(str(text or "")))


def own_words(role, text, display_kind=None):
    """What a person (or, for role 'assistant', the answer) wrote in a stored row; None for a row Hermes wrote itself.
    A message the user sends while the agent works arrives wrapped ("steer"): the wrapper goes, the words stay."""
    if display_kind not in (None, "", "steer"):
        return None
    if role != "user":
        return text
    start = str(text or "").lstrip()
    if start.startswith(STEER_OPEN):
        inside = start.split("\n", 1)[-1].rsplit(STEER_CLOSE, 1) if "\n" in start else []
        return (inside[0].strip() or None) if len(inside) == 2 else None
    return None if start.startswith(MACHINE_PREFIXES) else text


class HermesSource:
    def __init__(self, home, name="default", cloud_ok=True, exclude_profiles=(), max_rows=200, rules=None,
                 memory=False):
        self.home = os.path.abspath(home)
        self.name = name
        self.cloud_ok = bool(cloud_ok)
        self.exclude_profiles = set(exclude_profiles)
        self.max_rows = max_rows
        self.rules = rules or Rules()
        self.memory = bool(memory)

    @property
    def db_path(self):
        return os.path.join(self.home, "state.db")

    def watch_paths(self):
        paths = [self.db_path, self.db_path + "-wal"] + ([os.path.join(self.home, "memories")] if self.memory else [])
        return [p for p in paths if os.path.exists(p)]

    # ---------------------------------------------------------------- state.db
    def read_state(self, wm):
        """wm: {"message_id": last seen, "excluded": {session id: category}, "hold": {session id: [until, category]}}.
        Returns (events, new_wm, purged): purged holds session ids (excluded as a whole) and (session id, message id)
        pairs (a message to remove after all). Excluded and held messages carry time and source only."""
        wm = dict(wm or {})
        excluded = dict(wm.get("excluded") or {})
        hold = dict(wm.get("hold") or {})
        out, purged = [], []
        if not os.path.exists(self.db_path):
            return out, wm, purged
        try:                                               # closed Hermes = no -wal file: nothing new anyway, and
            con = open_ro(self.db_path)                    # the sandbox does not let this process create one
        except sqlite3.OperationalError:
            return out, wm, purged
        try:
            ex = tuple(self.exclude_profiles) or ("\x00",)
            if "message_id" not in wm:                     # first start: do not replay history, begin at the end
                wm["message_id"] = con.execute("SELECT COALESCE(MAX(id),0) FROM messages").fetchone()[0]
            last = int(wm["message_id"])
            # Upper bound, read before the rows: every statement is its own read, and Hermes may write between two.
            # What arrives after this line stays above the new watermark and is read in the next pulse.
            top = con.execute("SELECT COALESCE(MAX(id),0) FROM messages").fetchone()[0]
            rows = con.execute(
                "SELECT m.id, m.session_id, m.role, m.content, m.timestamp, %s AS source, s.title, s.display_name, "
                "s.chat_id, s.end_reason, m.display_kind FROM messages m JOIN sessions s ON s.id=m.session_id WHERE "
                "m.id>? AND m.id<=? AND m.role IN ('user','assistant') AND COALESCE(m.active,1)=1 AND "
                "COALESCE(m.observed,0)=0 AND %s IN (%s) AND COALESCE(s.end_reason,'')<>'cron_complete' AND "
                "COALESCE(s.profile_name,'') NOT IN (%s) ORDER BY m.id LIMIT ?"
                % (SURFACE, SURFACE, ",".join("?" * len(CHAT_SOURCES)), ",".join("?" * len(ex))),
                (last, top) + CHAT_SOURCES + ex + (self.max_rows,)).fetchall()
            for r in rows:                                 # first: a matching title or chat excludes the session
                sid = r["session_id"]
                if sid not in excluded:
                    category = self.rules.classify(r["title"], r["display_name"], r["chat_id"])
                    if category != "ok":
                        excluded[sid] = category
                        purged.append(sid)
            by_id, hidden = {}, {}
            for r in rows:
                last = max(last, int(r["id"]))
                sid, text = r["session_id"], r["content"] or ""
                category = self._message_category(hold, sid, text, r["timestamp"])    # every row, also assistant
                if r["role"] == "assistant" and category != "ok":        # what it answers goes too
                    for mid in self._turn(con, sid, int(r["id"])):
                        hidden[mid] = category
                        purged.append((sid, mid))
                if r["role"] != "user" or is_cron_delivery(text) or is_cron_reply(text) \
                        or self._answers_cron(con, sid, int(r["id"])):
                    continue
                text = own_words("user", text, r["display_kind"])      # None: Hermes wrote this row, not the user
                if text is None:
                    continue
                ev = dict(source=r["source"], kind="user_msg", ts=r["timestamp"],
                          category=excluded.get(sid) or category)
                by_id[int(r["id"])] = ev
                if ev["category"] != "ok":
                    ev.update(kind="activity", ref="%s:act:%d" % (self.name, r["id"]), digest="", salience=0.0)
                else:
                    shown = redact.redact(text) if self.cloud_ok else "(%d chars)" % len(text)
                    ev.update(ref="%s:%s:%d" % (self.name, sid, r["id"]), session=sid, sha=_sha(text),
                              digest="[%s] %s" % (r["source"], shown), text=text if self.cloud_ok else "",
                              salience=salience("user_msg", text if self.cloud_ok else ""))
                out.append(ev)
            for mid, category in hidden.items():
                ev = by_id.get(mid)
                if ev:
                    ev.update(kind="activity", ref="%s:act:%d" % (self.name, mid), digest="", salience=0.0,
                              category=category)
                    for key in ("session", "text", "sha"):
                        ev.pop(key, None)
            wm["message_id"] = last
            if len(rows) < self.max_rows:                  # skip what the filter left out, so it is not rescanned
                wm["message_id"] = max(last, top)
        finally:
            con.close()
        wm["excluded"] = excluded
        wm["hold"] = hold
        return out, wm, purged

    def _message_category(self, hold, session_id, text, ts):
        """Category of one message; keeps `hold` (a matching message hides what follows it for HOLD_S)."""
        category = self.rules.classify(text)
        until, held = hold.get(session_id) or (0.0, "ok")
        if category != "ok":
            hold[session_id] = [max(until, ts + HOLD_S), category]
            return category
        if ts <= until:
            return held
        hold.pop(session_id, None)
        return "ok"

    @staticmethod
    def _turn(con, session_id, answer_id):
        """The user messages that the row `answer_id` answers: those after the last finished answer before it."""
        return [r[0] for r in con.execute(
            "SELECT id FROM messages WHERE session_id=? AND role='user' AND id<? AND id>COALESCE((SELECT MAX(id) "
            "FROM messages WHERE session_id=? AND id<? AND role='assistant' AND COALESCE(content,'')<>'' AND "
            "COALESCE(tool_calls,'') IN ('','[]','null')),0)", (session_id, answer_id, session_id, answer_id))]

    def read_session(self, session_id, excluded=(), limit=30, chars=6000):
        """The text of one session an agenda item came from, for the report call of that task only
        (tools.read_session). user / assistant rows, also older ones; the filters above, applied to the whole session;
        secrets and personal patterns masked. Returns (lines, category); a session excluded as a whole gives no
        line."""
        if session_id in excluded:
            return [], dict(excluded).get(session_id, "private")
        if not self.cloud_ok or not os.path.exists(self.db_path):
            return [], "ok"
        try:
            con = open_ro(self.db_path)
        except sqlite3.OperationalError:
            return [], "ok"
        try:
            s = con.execute("SELECT %s AS source, s.title, s.display_name, s.chat_id, s.end_reason, s.profile_name "
                            "FROM sessions s WHERE s.id=?" % SURFACE, (session_id,)).fetchone()
            if not s or s["source"] not in CHAT_SOURCES or s["end_reason"] == "cron_complete" \
                    or (s["profile_name"] or "") in self.exclude_profiles:
                return [], "ok"
            rows = con.execute("SELECT id, role, content, timestamp, display_kind FROM messages WHERE session_id=? "
                               "AND role IN ('user','assistant') AND COALESCE(active,1)=1 AND "
                               "COALESCE(observed,0)=0 ORDER BY id",
                               (session_id,)).fetchall()
            category = self.rules.classify(s["title"], s["display_name"], s["chat_id"])
            if category != "ok":
                return [], category
            if rows and is_cron_delivery(rows[0]["content"]):
                return [], "ok"
            kept, cron, hold = [], False, {}                        # kept: (message id, line)
            for r in rows:
                text = r["content"] or ""
                if self._message_category(hold, session_id, text, r["timestamp"]) != "ok":
                    if r["role"] == "assistant":
                        gone = set(self._turn(con, session_id, r["id"]))
                        kept = [x for x in kept if x[0] not in gone]
                    continue
                if is_cron_delivery(text):                          # the delivery and what answers it stay out
                    cron = True
                    continue
                if r["role"] == "user":
                    cron = is_cron_reply(text) or self._answers_cron(con, session_id, r["id"])
                text = own_words(r["role"], text, r["display_kind"])
                if not cron and text:
                    kept.append((r["id"], "%s: %s" % (r["role"], redact.redact(text, 1500))))
        finally:
            con.close()
        lines = [line for _, line in kept][-limit:]
        while lines and sum(map(len, lines)) > chars:
            lines.pop(0)
        return lines, "ok"

    @staticmethod
    def _answers_cron(con, session_id, message_id):
        """True if the session began with a cron delivery, or the last non-user turn before this one was one."""
        first = con.execute("SELECT content FROM messages WHERE session_id=? AND role IN ('user','assistant') "
                            "ORDER BY id LIMIT 1", (session_id,)).fetchone()
        if first and is_cron_delivery(first[0]):
            return True
        prev = con.execute("SELECT content FROM messages WHERE session_id=? AND id<? AND (role='assistant' OR "
                           "content LIKE '[Cron%') ORDER BY id DESC LIMIT 1", (session_id, message_id)).fetchone()
        return bool(prev and is_cron_delivery(prev[0]))

    # ---------------------------------------------------------------- memories
    def read_memory(self, seen):
        """seen: dict file -> list of entry hashes. Returns (events, new_seen). First sight records without events."""
        seen = {k: list(v) for k, v in (seen or {}).items()}
        out = []
        if not self.memory:
            return out, seen
        for fn in MEMORY_FILES:
            p = os.path.join(self.home, "memories", fn)
            text = _read_small(p)
            if text is None:
                continue
            entries = [e.strip() for e in text.split(MEMORY_SEP) if e.strip()]
            hashes = [_sha(e) for e in entries]
            if fn in seen:
                old = set(seen[fn])
                for e, h in zip(entries, hashes):
                    if h not in old and self.rules.classify(e) == "ok":
                        out.append(dict(source="memory", kind="memory_changed", ref="%s:%s:%s" % (self.name, fn, h),
                                        category="ok",
                                        digest=("[%s] " % fn) + (redact.redact(e) if self.cloud_ok else "(new entry)"),
                                        salience=salience("memory_changed", e if self.cloud_ok else ""), sha=h))
            seen[fn] = hashes
        return out, seen


def _read_small(p):
    """Regular file only, no symlink, ≤ MAX_FILE_BYTES; None otherwise."""
    try:
        st = os.lstat(p)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_FILE_BYTES or FORBIDDEN_NAMES.search(p):
        return None
    fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as f:
        return f.read(MAX_FILE_BYTES).decode("utf-8", "replace")


def read_dir(path, source, kind, seen, cloud_ok, name="local"):
    """New regular files in `path` (one level). seen: list of 'name:mtime'. First sight records without events."""
    out = []
    try:
        names = sorted(os.listdir(path))
    except OSError:
        return out, seen
    first = seen is None
    seen = set(seen or [])
    now = set()
    for n in names:
        if n.startswith(".") or FORBIDDEN_NAMES.search(n):
            continue
        p = os.path.join(path, n)
        try:
            st = os.lstat(p)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        key = "%s:%d" % (n, int(st.st_mtime))
        now.add(key)
        if first or key in seen:
            continue
        text = _read_small(p) if cloud_ok else None
        dig = "[%s] %s" % (n[:80], redact.redact(text or "") if cloud_ok else "(%d bytes)" % st.st_size)
        out.append(dict(source=source, kind=kind, ref="%s:%s" % (name, key), digest=dig, ts=st.st_mtime,
                        salience=salience(kind, text or "")))
    return out, sorted(now)


# ---------------------------------------------------------------- rule-made commitments ("erinnere mich am 28.12.")
_REMIND = re.compile(r"(?i)\b(erinner\w*\s+mich|remind\s+me|nicht vergessen|don'?t\s+forget)\b")
_DATE = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(\d{2,4})?(?:\s+(?:um\s+)?(\d{1,2})(?::(\d{2}))?\s*(?:uhr)?)?", re.I)


def commitment_from_text(text, now):
    """Returns (title, due_ts) if the user asks to be reminded and names a date; else None. Rule, no LLM."""
    if not text or not _REMIND.search(text):
        return None
    m = _DATE.search(text)
    if not m:
        return None
    d, mo = int(m.group(1)), int(m.group(2))
    lt = time.localtime(now)
    y = int(m.group(3)) if m.group(3) else lt.tm_year
    if y < 100:
        y += 2000
    hh = int(m.group(4)) if m.group(4) else 9
    mm = int(m.group(5)) if m.group(5) else 0
    try:
        due = time.mktime((y, mo, d, hh, mm, 0, 0, 0, -1))
    except (OverflowError, ValueError):
        return None
    if not m.group(3) and due < now - 86400:
        due = time.mktime((y + 1, mo, d, hh, mm, 0, 0, 0, -1))
    return redact.redact(text, 160), due
