"""seed.db: events, agenda (+ append-only log), cycles, candidates, deliveries, feedback, trust, kv (N2 architecture §2).

Rules enforced here (not in the caller):
- an agenda item can only be closed (done/dropped) with evidence text; expiry counts as evidence ("expired");
- every agenda change is appended to agenda_log (who: llm | rule | user) — this is the continuity record;
- trust level is capped at MAX_TRUST_LEVEL (0.1: 1 = draft) whatever the stored value says.
"""
import json
import os
import re
import sqlite3
import time

MAX_TRUST_LEVEL = 1          # 0 read, 1 draft. Levels 2 (act with yes) and 3 (act alone) are not built in 0.1.
DOMAINS = ("briefing", "inbox", "deadlines", "team", "system", "personal", "other")
AGENDA_KINDS = ("thread", "commitment", "watch", "intention", "hypothesis", "preference")
OPEN_STATES = ("open", "waiting", "drafted", "delivered", "snoozed")
CLOSED_STATES = ("done", "dropped")
FEEDBACK_REWARD = {"up": 1.0, "egal": -0.1, "lassdas": -1.0, "none": -0.05}
DIARY_LINE = re.compile(r"^(- \d\d:\d\d · [^—]+ — ).*( \[([^\]]*)\])$")    # presence diary: time, verb, text, [refs]

SCHEMA = """
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, ts REAL NOT NULL, source TEXT NOT NULL, kind TEXT NOT NULL,
  ref TEXT, digest TEXT, sha TEXT, salience REAL DEFAULT 0, consumed_by INTEGER);
CREATE UNIQUE INDEX IF NOT EXISTS ev_ref ON events(source, kind, ref) WHERE ref IS NOT NULL;
CREATE TABLE IF NOT EXISTS agenda(id INTEGER PRIMARY KEY, kind TEXT NOT NULL, domain TEXT NOT NULL, title TEXT NOT NULL,
  body TEXT DEFAULT '', status TEXT NOT NULL DEFAULT 'open', created_at REAL, updated_at REAL, due_at REAL,
  next_look_at REAL, expires_at REAL, origin_events TEXT DEFAULT '[]', close_evidence TEXT, attempts INTEGER DEFAULT 0,
  last_feedback TEXT);
CREATE TABLE IF NOT EXISTS agenda_log(id INTEGER PRIMARY KEY, agenda_id INTEGER, ts REAL, cycle_id INTEGER,
  change TEXT, by TEXT);
CREATE TABLE IF NOT EXISTS cycles(id INTEGER PRIMARY KEY, ts REAL, trigger TEXT, woke_llm INTEGER DEFAULT 0,
  gate_score REAL, n_events INTEGER, n_open INTEGER, eur REAL DEFAULT 0, outcome TEXT);
CREATE TABLE IF NOT EXISTS candidates(id INTEGER PRIMARY KEY, cycle_id INTEGER, agenda_id INTEGER, domain TEXT,
  kind TEXT, title TEXT, why_now TEXT, llm_value REAL, urgency REAL, x TEXT, sampled REAL, decision TEXT, reason TEXT);
CREATE TABLE IF NOT EXISTS deliveries(id INTEGER PRIMARY KEY, candidate_ids TEXT, ts_queued REAL, ts_sent REAL,
  channel TEXT, target_ref TEXT, text_sha TEXT, text TEXT, status TEXT, platform_message_id TEXT);
CREATE TABLE IF NOT EXISTS feedback(id INTEGER PRIMARY KEY, delivery_id INTEGER, ts REAL, value TEXT, reward REAL,
  source TEXT);
CREATE TABLE IF NOT EXISTS signals(id INTEGER PRIMARY KEY, delivery_id INTEGER, agenda_id INTEGER, ts REAL, kind TEXT,
  value REAL, detail TEXT);
CREATE TABLE IF NOT EXISTS outcomes(id INTEGER PRIMARY KEY, decider TEXT, decision_kind TEXT, decision_ref INTEGER,
  ts REAL, reward REAL, signals TEXT, closed_at REAL);
CREATE TABLE IF NOT EXISTS verdicts(id INTEGER PRIMARY KEY, cycle_id INTEGER, decider TEXT, active INTEGER, what TEXT,
  ref INTEGER, yes INTEGER, score REAL, std REAL, why TEXT, ts REAL);
CREATE TABLE IF NOT EXISTS actions(id INTEGER PRIMARY KEY, cycle_id INTEGER, agenda_id INTEGER, class TEXT, verb TEXT,
  target TEXT, status TEXT, result_handle TEXT, detail TEXT, ts REAL);
CREATE TABLE IF NOT EXISTS trust(domain TEXT PRIMARY KEY, level INTEGER, since REAL, history TEXT DEFAULT '[]');
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT);
"""


class EvidenceRequired(ValueError):
    pass


class Store:
    def __init__(self, path, clock=time.time):
        self.path = path
        self.clock = clock
        d = os.path.dirname(os.path.abspath(path))
        os.makedirs(d, mode=0o700, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=10, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA secure_delete=ON")          # purged text is overwritten, not only unlinked
        self.db.executescript(SCHEMA)
        self._migrate()
        os.chmod(path, 0o600)

    def _migrate(self):
        """v1 columns (presence interface): agenda.told_at, deliveries.meta (JSON). Add if missing."""
        for table, col, decl in (("agenda", "told_at", "REAL"), ("agenda", "meta", "TEXT DEFAULT '{}'"),
                                 ("deliveries", "meta", "TEXT DEFAULT '{}'")):
            cols = {r[1] for r in self.db.execute("PRAGMA table_info(%s)" % table)}
            if col not in cols:
                self.db.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, col, decl))

    # ------------------------------------------------------------------ kv
    def get(self, key, default=None):
        r = self.db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(r["value"]) if r else default

    def put(self, key, value):
        self.db.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, json.dumps(value)))

    # ------------------------------------------------------------------ events
    def add_event(self, source, kind, ref=None, digest="", sha=None, salience=0.0, ts=None):
        """Idempotent per (source, kind, ref). Returns the new id, or None if already known."""
        try:
            cur = self.db.execute("INSERT INTO events(ts,source,kind,ref,digest,sha,salience) VALUES(?,?,?,?,?,?,?)",
                                  (ts if ts is not None else self.clock(), source, kind, ref, digest, sha, salience))
            return cur.lastrowid
        except sqlite3.IntegrityError:
            return None

    def unconsumed_events(self, limit=30):
        return self.db.execute("SELECT * FROM events WHERE consumed_by IS NULL ORDER BY salience DESC, ts DESC LIMIT ?",
                               (limit,)).fetchall()

    def count_unconsumed(self):
        return self.db.execute("SELECT kind, COUNT(*) n, MAX(salience) s FROM events WHERE consumed_by IS NULL "
                               "GROUP BY kind").fetchall()

    def consume(self, ids, cycle_id):
        self.db.executemany("UPDATE events SET consumed_by=? WHERE id=?", [(cycle_id, i) for i in ids])

    # ------------------------------------------------------------------ agenda
    def _log(self, agenda_id, change, by, cycle_id=None):
        self.db.execute("INSERT INTO agenda_log(agenda_id,ts,cycle_id,change,by) VALUES(?,?,?,?,?)",
                        (agenda_id, self.clock(), cycle_id, change, by))

    def add_item(self, kind, domain, title, body="", due_at=None, expires_at=None, next_look_at=None,
                 origin_events=(), by="llm", cycle_id=None):
        if kind not in AGENDA_KINDS:
            raise ValueError("agenda kind %r" % kind)
        domain = domain if domain in DOMAINS else "other"
        now = self.clock()
        cur = self.db.execute(
            "INSERT INTO agenda(kind,domain,title,body,status,created_at,updated_at,due_at,next_look_at,expires_at,"
            "origin_events) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (kind, domain, title[:200], body[:2000], "open", now, now, due_at,
             next_look_at if next_look_at is not None else now, expires_at, json.dumps(list(origin_events))))
        self._log(cur.lastrowid, "created", by, cycle_id)
        return cur.lastrowid

    def item(self, agenda_id):
        return self.db.execute("SELECT * FROM agenda WHERE id=?", (agenda_id,)).fetchone()

    def update_item(self, agenda_id, by="llm", cycle_id=None, evidence=None, **fields):
        allowed = {"status", "body", "title", "due_at", "next_look_at", "expires_at", "attempts", "last_feedback",
                   "told_at"}
        bad = set(fields) - allowed
        if bad:
            raise ValueError("fields %s" % sorted(bad))
        it = self.item(agenda_id)
        if it is None:
            raise KeyError(agenda_id)
        st = fields.get("status")
        if st is not None and st not in OPEN_STATES + CLOSED_STATES:
            raise ValueError("status %r" % st)
        if st in CLOSED_STATES:
            if not (evidence and str(evidence).strip()):
                raise EvidenceRequired("closing agenda item %d needs evidence" % agenda_id)
            fields["close_evidence"] = str(evidence)[:500]
        if not fields:
            return
        fields["updated_at"] = self.clock()
        cols = ", ".join("%s=?" % k for k in fields)
        self.db.execute("UPDATE agenda SET %s WHERE id=?" % cols, list(fields.values()) + [agenda_id])
        self._log(agenda_id, json.dumps({k: v for k, v in fields.items() if k != "updated_at"}, ensure_ascii=False),
                  by, cycle_id)

    def expire_items(self, cycle_id=None):
        now = self.clock()
        rows = self.db.execute("SELECT id FROM agenda WHERE status IN (%s) AND expires_at IS NOT NULL AND expires_at<=?"
                               % ",".join("?" * len(OPEN_STATES)), OPEN_STATES + (now,)).fetchall()
        for r in rows:
            self.update_item(r["id"], by="rule", cycle_id=cycle_id, evidence="expired", status="dropped")
        return len(rows)

    def open_items(self, limit=20, due_only=False):
        now = self.clock()
        q = "SELECT * FROM agenda WHERE status IN (%s)" % ",".join("?" * len(OPEN_STATES))
        args: list = list(OPEN_STATES)
        if due_only:
            q += " AND COALESCE(next_look_at, 0) <= ?"
            args.append(now)
        q += " ORDER BY (due_at IS NULL), due_at, next_look_at LIMIT ?"
        args.append(limit)
        return self.db.execute(q, args).fetchall()

    def due_commitments(self):
        now = self.clock()
        return self.db.execute("SELECT * FROM agenda WHERE kind='commitment' AND status IN ('open','waiting','snoozed')"
                               " AND due_at IS NOT NULL AND due_at<=?", (now,)).fetchall()

    def item_dict(self, row):
        """Agenda row + its meta fields (origin, result_handle, result_at, needs, asked_at, asked_count) as a dict."""
        d = dict(row)
        d.update(json.loads(d.pop("meta", None) or "{}"))
        return d

    def set_meta(self, agenda_id, **fields):
        it = self.item(agenda_id)
        if it is None:
            raise KeyError(agenda_id)
        meta = json.loads(it["meta"] or "{}")
        meta.update(fields)
        self.db.execute("UPDATE agenda SET meta=? WHERE id=?", (json.dumps(meta, ensure_ascii=False), agenda_id))

    def purge_events(self, ref_prefix, exact=False):
        """Drop what was stored from a source that is now excluded (exact: from this one message), and what was derived
        from it: every agenda item that rests on one of its events (open or closed), see _forget_item."""
        like = ref_prefix.replace("!", "!!").replace("%", "!%").replace("_", "!_") + ("" if exact else "%")
        ids = {r["id"] for r in self.db.execute("SELECT id FROM events WHERE ref LIKE ? ESCAPE '!'", (like,))}
        if not ids:
            return 0
        self.db.executemany("DELETE FROM events WHERE id=?", [(i,) for i in ids])
        for r in self.db.execute("SELECT id, origin_events FROM agenda").fetchall():
            if ids & set(json.loads(r["origin_events"] or "[]")):
                self._forget_item(r["id"])
        self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")      # and older page versions leave the write-ahead log
        return len(ids)

    def _forget_item(self, agenda_id):
        """Remove an item's text everywhere it was copied: the item and its history, its candidates, its result files,
        the messages that carry it (one still waiting, here or in the outbox, does not leave) and the diary lines that
        refer to any of these."""
        base = os.path.dirname(os.path.abspath(self.path))
        handle = json.loads(self.item(agenda_id)["meta"] or "{}").get("result_handle")
        if handle:
            others = {json.loads(r["meta"] or "{}").get("result_handle")
                      for r in self.db.execute("SELECT meta FROM agenda WHERE id<>?", (agenda_id,))}
            name = re.compile(r"\d{4}-\d\d-\d\d_(%s(?:-\d+)?)\.md" % re.escape(handle))
            for folder in (os.path.join(base, "work"), os.path.join(base, "work", "drafts")):
                for n in os.listdir(folder) if os.path.isdir(folder) else []:
                    m = name.fullmatch(n)
                    if m and m.group(1) not in others:
                        os.unlink(os.path.join(folder, n))
        refs = {"#%d" % agenda_id}
        refs |= {"a%d" % r["id"] for r in self.db.execute("SELECT id FROM actions WHERE agenda_id=?", (agenda_id,))}
        mine = {r["id"] for r in self.db.execute("SELECT id FROM candidates WHERE agenda_id=?", (agenda_id,))}
        for d in self.db.execute("SELECT id, candidate_ids, target_ref, status, meta FROM deliveries").fetchall():
            meta = json.loads(d["meta"] or "{}")
            about = set(meta.get("refs") or []) | {(meta.get("item") or {}).get("ref")}      # also answers about it
            if agenda_id not in about and not mine & {int(c) for c in json.loads(d["candidate_ids"] or "[]")}:
                continue
            refs.add("d%d" % d["id"])
            status = "purged" if d["status"] in ("queued", "held") else d["status"]
            for folder in ("outbox", "shadow"):
                for n in ("%s.json" % d["target_ref"], "draft-%s.json" % d["target_ref"]):
                    path = os.path.join(base, folder, n)
                    if os.path.lexists(path):
                        os.unlink(path)
                        status = "purged"
            meta.pop("item", None)
            meta["handles"] = []
            self.db.execute("UPDATE deliveries SET text='', text_sha=NULL, status=?, meta=? WHERE id=?",
                            (status, json.dumps(meta, ensure_ascii=False), d["id"]))
            self.db.execute("UPDATE signals SET detail='' WHERE delivery_id=?", (d["id"],))
        self._forget_diary(os.path.join(base, "diary"), refs)
        self.db.execute("UPDATE candidates SET title='(removed)', why_now='' WHERE agenda_id=?", (agenda_id,))
        self.db.execute("UPDATE actions SET detail=NULL WHERE agenda_id=?", (agenda_id,))
        self.db.execute("UPDATE agenda SET title='(removed)', body='', due_at=NULL, meta='{}', status='dropped', "
                        "close_evidence='source excluded', updated_at=? WHERE id=?", (self.clock(), agenda_id))
        self.db.execute("UPDATE agenda_log SET change='(removed)' WHERE agenda_id=?", (agenda_id,))
        self._log(agenda_id, "removed: source excluded", "rule")

    @staticmethod
    def _forget_diary(folder, refs):
        """A diary line with one of these references keeps its time, verb and references; its text goes."""
        def blank(m):
            return m.group(1) + "(removed)" + m.group(2) if refs & set(m.group(3).split()) else m.group(0)
        for n in os.listdir(folder) if os.path.isdir(folder) else []:
            path = os.path.join(folder, n)
            if not n.endswith(".md") or os.path.islink(path):
                continue
            with open(path, encoding="utf-8") as f:
                old = f.read()
            new = "\n".join(DIARY_LINE.sub(blank, line) for line in old.split("\n"))
            if new != old:
                fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(new)
                os.replace(path + ".tmp", path)

    def events_by_id(self, ids):
        ids = [int(i) for i in ids]
        if not ids:
            return []
        return self.db.execute("SELECT * FROM events WHERE id IN (%s) ORDER BY ts" % ",".join("?" * len(ids)),
                               ids).fetchall()

    def count_open(self):
        return self.db.execute("SELECT COUNT(*) FROM agenda WHERE status IN (%s)" % ",".join("?" * len(OPEN_STATES)),
                               OPEN_STATES).fetchone()[0]

    # ------------------------------------------------------------------ cycles / candidates
    def new_cycle(self, trigger):
        return self.db.execute("INSERT INTO cycles(ts,trigger) VALUES(?,?)", (self.clock(), trigger)).lastrowid

    def finish_cycle(self, cycle_id, **f):
        cols = ", ".join("%s=?" % k for k in f)
        self.db.execute("UPDATE cycles SET %s WHERE id=?" % cols, list(f.values()) + [cycle_id])

    def add_candidate(self, cycle_id, c, x, sampled, decision, reason=""):
        return self.db.execute(
            "INSERT INTO candidates(cycle_id,agenda_id,domain,kind,title,why_now,llm_value,urgency,x,sampled,decision,"
            "reason) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (cycle_id, c.get("agenda_id"), c["domain"], c["kind"], c["title"][:200], c.get("why_now", "")[:400],
             c.get("value", 0.0), c.get("urgency", 0.0), json.dumps(x), sampled, decision, reason)).lastrowid

    def candidate(self, cid):
        return self.db.execute("SELECT * FROM candidates WHERE id=?", (cid,)).fetchone()

    def bundled_candidates(self):
        return self.db.execute("SELECT * FROM candidates WHERE decision='bundle' ORDER BY id").fetchall()

    def set_decision(self, cid, decision, reason=""):
        self.db.execute("UPDATE candidates SET decision=?, reason=? WHERE id=?", (decision, reason, cid))

    # ------------------------------------------------------------------ deliveries / feedback
    def add_delivery(self, candidate_ids, channel, target_ref, text, text_sha, meta=None):
        return self.db.execute(
            "INSERT INTO deliveries(candidate_ids,ts_queued,channel,target_ref,text_sha,text,status,meta) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (json.dumps(list(candidate_ids)), self.clock(), channel, target_ref, text_sha, text, "queued",
             json.dumps(meta or {}, ensure_ascii=False))).lastrowid

    def delivery(self, did):
        return self.db.execute("SELECT * FROM deliveries WHERE id=?", (did,)).fetchone()

    def mark_sent(self, did, platform_message_id=None, status="sent"):
        self.db.execute("UPDATE deliveries SET ts_sent=?, status=?, platform_message_id=? WHERE id=?",
                        (self.clock(), status, platform_message_id, did))

    def deliveries_since(self, ts):
        return self.db.execute("SELECT * FROM deliveries WHERE status='sent' AND ts_sent>=? ORDER BY ts_sent",
                               (ts,)).fetchall()

    def add_feedback(self, delivery_id, value, source="gateway"):
        if value not in FEEDBACK_REWARD:
            raise ValueError("feedback %r" % value)
        if self.db.execute("SELECT 1 FROM feedback WHERE delivery_id=?", (delivery_id,)).fetchone():
            return None                                      # first reaction counts; later ones are ignored
        return self.db.execute("INSERT INTO feedback(delivery_id,ts,value,reward,source) VALUES(?,?,?,?,?)",
                               (delivery_id, self.clock(), value, FEEDBACK_REWARD[value], source)).lastrowid

    def unanswered_deliveries(self, older_than_s):
        cut = self.clock() - older_than_s
        return self.db.execute("SELECT d.* FROM deliveries d LEFT JOIN feedback f ON f.delivery_id=d.id "
                               "WHERE d.status='sent' AND f.id IS NULL AND d.ts_sent<=?", (cut,)).fetchall()

    def domain_feedback(self, domain, since):
        rows = self.db.execute(
            "SELECT f.value, COUNT(*) n FROM feedback f JOIN deliveries d ON d.id=f.delivery_id "
            "JOIN candidates c ON c.id IN (SELECT value FROM json_each(d.candidate_ids)) "
            "WHERE c.domain=? AND f.ts>=? GROUP BY f.value", (domain, since)).fetchall()
        return {r["value"]: r["n"] for r in rows}

    # ------------------------------------------------------------------ trust
    def trust_level(self, domain):
        r = self.db.execute("SELECT level FROM trust WHERE domain=?", (domain,)).fetchone()
        level = int(r["level"]) if r else 1
        return max(0, min(level, MAX_TRUST_LEVEL))

    def set_trust(self, domain, level, by="user"):
        level = max(0, min(int(level), MAX_TRUST_LEVEL))
        r = self.db.execute("SELECT history FROM trust WHERE domain=?", (domain,)).fetchone()
        hist = json.loads(r["history"]) if r else []
        hist.append({"ts": self.clock(), "level": level, "by": by})
        self.db.execute("INSERT INTO trust(domain,level,since,history) VALUES(?,?,?,?) ON CONFLICT(domain) DO UPDATE "
                        "SET level=excluded.level, since=excluded.since, history=excluded.history",
                        (domain, level, self.clock(), json.dumps(hist)))
        return level
