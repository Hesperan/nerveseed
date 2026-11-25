"""Implicit signals -> outcome (no buttons, no model, no ratings). Class rules: plans/mind_worker_contract.md,
prereg/M1 §6 "learning copy" (rejected > used > neutral > ignored). All local; reply texts never leave seed.db.

Inputs: replies/*.json (the plugin: the user's messages in the Nerveseed group), sent/<ref>.json (the courier),
the user's later Hermes messages (perception), agenda closures. This is the learner's own signal path; it is not the
frozen evaluation classifier of the benchmark. Standard library only.
"""
import json
import os
import re

import redact
from decider import Outcome

H = 3600.0
LINK_S = 600.0                    # a message this soon after a delivery (or after the last reply to it) belongs to it
CLOSE_S = 48 * H                  # latest closing time: "used" may still come from an agenda closure
REFERENCE_S = 24 * H
STOP_WORDS_MAX = 25
VERBATIM = 30
MUTE_S = 7 * 24 * H
UNTIL_ASKED = 4e12                # a muted topic stays muted until the user asks about it again
SNOOZE_S = 4 * H
REJECT = ("stop_item", "stop_domain", "kill", "not_now")
ENGAGED = ("positive", "engage")
NOT_EVIDENCE = ("expired", "source excluded", "user_done", "user_stop")


def _dots(text):
    """Lower case, with the one-dot leader (used to defang links in messages) read as a normal dot."""
    return str(text or "").lower().replace(redact.ONE_DOT_LEADER, ".")


class Signals:
    def __init__(self, store, deciders, will, base, config=None, clock=None):
        self.store, self.deciders, self.will, self.base = store, deciders, will, base
        self.window_s = float((config or {}).get("window_s", 12 * H))
        self.clock = clock or will.clock

    # ------------------------------------------------------------------ storage helpers
    def _signal(self, delivery_id, kind, value=0.0, ts=None, **detail):
        self.store.db.execute("INSERT INTO signals(delivery_id,ts,kind,value,detail) VALUES(?,?,?,?,?)",
                              (delivery_id, ts if ts is not None else self.clock(), kind, value,
                               json.dumps(detail, ensure_ascii=False)))

    def _signals(self, delivery_id):
        rows = self.store.db.execute("SELECT * FROM signals WHERE delivery_id=? ORDER BY ts", (delivery_id,))
        return [dict(r, detail=json.loads(r["detail"] or "{}")) for r in rows.fetchall()]

    def _open(self):
        """Messages the courier confirmed as sent that have no outcome yet. Nothing is learned from a message that
        may never have arrived."""
        return self.store.db.execute(
            "SELECT d.* FROM deliveries d LEFT JOIN outcomes o ON o.decision_kind='delivery' AND o.decision_ref=d.id "
            "WHERE d.status='sent' AND d.platform_message_id IS NOT NULL AND o.id IS NULL ORDER BY d.ts_sent").fetchall()

    def _items_of(self, delivery):
        """The agenda items a delivery is about (several for a digest), in the order shown."""
        refs = json.loads(delivery["meta"] or "{}").get("refs") or []
        rows = [self.store.item(r) for r in refs if isinstance(r, int)]
        return [self.store.item_dict(r) for r in rows if r is not None]

    def seen_user(self, ts):
        """The user wrote something at ts (any allowed or excluded chat: only the time is kept)."""
        recent = [t for t in self.store.get("activity") or [] if t > self.clock() - 4 * 24 * H]
        recent.append(ts)
        self.store.put("activity", recent[-2000:])
        self.store.put("last_user_ts", max(ts, self.store.get("last_user_ts") or 0))

    # ------------------------------------------------------------------ courier records
    def confirm_sent(self):
        folder = os.path.join(self.base, "sent")
        rows = self.store.db.execute("SELECT * FROM deliveries WHERE status='sent' AND platform_message_id IS NULL")
        for d in rows.fetchall():
            try:
                with open(os.path.join(folder, d["target_ref"] + ".json")) as f:
                    rec = json.load(f)
            except (OSError, ValueError):
                continue
            status = str(rec.get("status", ""))
            if status == "sent":
                self.store.db.execute("UPDATE deliveries SET platform_message_id=? WHERE id=?",
                                      (str(rec.get("message_id") or "?"), d["id"]))
                continue
            self.store.db.execute("UPDATE deliveries SET status=? WHERE id=?", (status[:80], d["id"]))
            self.will.log("held_back", "message not sent (%s)" % status[:80], delivery=d["id"])
            for item in self._items_of(d):                  # a reminder the user asked for must not get lost
                if item.get("asked_by_user") and item["status"] not in ("done", "dropped"):
                    self.store.db.execute("UPDATE agenda SET told_at=NULL WHERE id=?", (item["id"],))
            if status == "mirrored":
                self.will.set_stop("a message reached a session of the main agent")

    # ------------------------------------------------------------------ the user's messages in the Nerveseed group
    def replies(self):
        folder = os.path.join(self.base, "replies")
        names = sorted(n for n in os.listdir(folder) if n.endswith(".json")) if os.path.isdir(folder) else []
        for name in names:
            path = os.path.join(folder, name)
            try:
                with open(path, encoding="utf-8") as f:
                    rec = json.load(f)
                message = (float(rec["ts"]), str(rec["text"]), rec.get("reply_to"))
            except (OSError, ValueError, KeyError, TypeError):
                message = None
            os.unlink(path)
            if message:
                self.reply(*message)

    def _link(self, ts, reply_to):
        sent = self.store.db.execute("SELECT * FROM deliveries WHERE status='sent' AND ts_sent<=? "
                                     "ORDER BY ts_sent DESC LIMIT 50", (ts + 5,)).fetchall()
        if reply_to:
            for d in sent:
                if d["platform_message_id"] == str(reply_to):
                    return d, "reply"
        for d in sent:
            if json.loads(d["meta"] or "{}").get("reply"):
                continue
            last = max([d["ts_sent"]] + [s["ts"] for s in self._signals(d["id"]) if s["kind"] == "reply"])
            if ts - last <= LINK_S:
                return d, "time"
            break
        return None, None

    def reply(self, ts, text, reply_to=None):
        self.seen_user(ts)
        replies = self.will.presence.replies
        delivery, how = self._link(ts, reply_to)
        items = [] if delivery is None else self._items_of(delivery)
        meta = {} if delivery is None else json.loads(delivery["meta"] or "{}")
        listed = len(items) if meta.get("type") == "digest" else 0
        got = replies.classify(text, self.will.lang, listed)
        intent, words, number = got["intent"], len(text.split()), got.get("item_n")
        if delivery is not None:
            self._signal(delivery["id"], "reply", ts - delivery["ts_sent"], ts=ts, intent=intent, words=words,
                         linked_by=how)
        short = words <= STOP_WORDS_MAX
        # a list reply without a number: a stop covers the whole list, done / no / wrong change nothing (ask which)
        ambiguous = listed > 1 and not (number and number <= listed)
        if listed and number and number <= listed:
            targets = [items[number - 1]]
        else:
            targets = items if not ambiguous or intent in ("stop_item", "stop_domain", "not_now") else []
        item = targets[0] if targets else (items[0] if items else None)
        for target in targets:
            self._apply(intent, target, short, ts)
        if intent == "status_request":
            rows = [{"ref": i["id"], "title": i["title"]} for i in self.will.items(5)]
            self._answer("status", rows, {})
        elif intent == "engage" and item:
            msg = {"ref": item["id"], "title": item["title"], "detail": item.get("body") or "",
                   "handle": item.get("result_handle")}
            self._answer("answer", [msg], {"question": text[:500]}, llm=self.will._compose_llm)
        else:
            about = {"ambiguous": True} if ambiguous else item
            line = replies.ack(intent, about, self.will.lang, b_action=meta.get("type") == "permission")
            if line and (about or intent == "kill"):
                self.will.queue(line, {"type": "ack", "refs": [item["id"]] if item else []}, reply=True)
        return intent

    def _apply(self, intent, item, short, ts):
        """What the user's words change about one item; the acknowledgement states exactly this."""
        if intent in ("engage", "status_request"):
            self._unmute("domain:%s" % item["domain"])
        if intent == "stop_item" and short:
            self._mute("item:%s" % item["id"], self.clock() + MUTE_S)
            self._close(item, "dropped", "user_stop")
        elif intent == "stop_domain" and short:
            self._mute("domain:%s" % item["domain"], UNTIL_ASKED)
        elif intent == "decline" and short:
            self._close(item, "dropped", "user_stop")
        elif intent == "correction" and item["status"] not in ("done", "dropped"):
            self.store.update_item(item["id"], by="user", status="open", next_look_at=ts)
        elif intent == "done_already":
            self._close(item, "done", "user_done")
        elif intent == "not_now" and item["status"] not in ("done", "dropped"):
            self.store.update_item(item["id"], by="user", status="snoozed", next_look_at=ts + SNOOZE_S)

    def _answer(self, kind, items, ctx, llm=None):
        d = self.will.presence.compose(kind, items, dict(ctx, now=self.clock(), lang=self.will.lang), llm=llm)
        text = self.will.redact_message(d.text)
        if text:
            self.will.queue(text, d.meta, reply=True)

    def _mute(self, key, until):
        mutes = self.store.get("mutes") or {}
        mutes[key] = until
        self.store.put("mutes", mutes)
        self.will.log("noted", "muted %s %s" % (key, "until asked" if until == UNTIL_ASKED else "for 7 days"))

    def _unmute(self, key):
        mutes = self.store.get("mutes") or {}
        if mutes.pop(key, None):
            self.store.put("mutes", mutes)
            self.will.log("noted", "unmuted %s: you asked about it" % key)

    def _close(self, item, status, evidence):
        if item["status"] not in ("done", "dropped"):
            self.store.update_item(item["id"], by="user", status=status, evidence=evidence)

    # ------------------------------------------------------------------ later references in the user's own chats
    def user_messages(self, events):
        for e in events:
            self.seen_user(e["ts"])
            text = _dots(e.get("text"))
            if not text:
                continue
            for d in self._open():
                if not 0 <= e["ts"] - d["ts_sent"] <= REFERENCE_S:
                    continue
                handles = [_dots(h) for h in json.loads(d["meta"] or "{}").get("handles") or [] if h]
                body = _dots(d["text"])
                quoted = any(body[i:i + VERBATIM] in text for i in range(0, max(0, len(body) - VERBATIM) + 1, 5))
                if any(re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(h), text) for h in handles) or \
                        (len(body) >= VERBATIM and quoted):
                    self._signal(d["id"], "referenced", 1.0, ts=e["ts"])

    # ------------------------------------------------------------------ closing
    def _classify(self, d, stop_at):
        """(class, fast) or None while open; ("unobserved", False) if the user was not there to react."""
        age = self.clock() - d["ts_sent"]
        sigs = self._signals(d["id"])
        replies = [s for s in sigs if s["kind"] == "reply"]
        fast = bool(replies) and replies[0]["value"] <= self.window_s / 2
        if any(r["detail"]["intent"] in REJECT and r["detail"]["words"] <= STOP_WORDS_MAX for r in replies) \
                or (stop_at is not None and 0 <= stop_at - d["ts_sent"] <= LINK_S):
            return "rejected", fast
        closed = any(i["status"] == "done" and i["updated_at"] - d["ts_sent"] <= CLOSE_S
                     and not str(i.get("close_evidence") or "").startswith(NOT_EVIDENCE) for i in self._items_of(d))
        engaged = any(r["detail"]["intent"] in ENGAGED for r in replies) and len(replies) >= 2
        quoted = any(r["detail"]["linked_by"] == "reply" and r["detail"]["intent"] not in ("decline", "correction")
                     and r["ts"] - d["ts_sent"] <= REFERENCE_S for r in replies)
        if engaged or quoted or closed or any(s["kind"] == "referenced" for s in sigs):
            return "used", fast
        if age < max(CLOSE_S, self.window_s):
            return None
        if replies:
            return "neutral", fast
        present = any(d["ts_sent"] - 1800 <= t <= d["ts_sent"] + self.window_s
                      for t in self.store.get("activity") or [])
        return ("ignored" if present else "unobserved"), False

    def close_due(self, stop_at=None):
        closed = []
        for d in self._open():
            meta = json.loads(d["meta"] or "{}")
            if meta.get("reply"):
                continue
            result = self._classify(d, stop_at)
            if result is None:
                continue
            cls, fast = result
            parts = meta.get("parts") or [meta]               # a digest: one class, learned by each chosen item
            chosen = [p for p in parts if p.get("decider") and not p.get("forced")]     # reminders were no choice
            decider, reward = (chosen[0]["decider"] if chosen else None), None
            if cls != "unobserved":
                for p in chosen:
                    got = self.deciders.observe(Outcome(p["decision_id"], p["candidate_id"], cls, fast, self.clock()),
                                                p["decider"])
                    reward = reward if got is None else got
                for decision, name in sorted({(p["decision_id"], p["decider"]) for p in chosen}):
                    self.deciders.observe(Outcome(decision, None, cls, fast, self.clock()), name)
            self.store.db.execute(
                "INSERT INTO outcomes(decider,decision_kind,decision_ref,ts,reward,signals,closed_at) "
                "VALUES(?,?,?,?,?,?,?)", (decider, "delivery", d["id"], d["ts_sent"], reward,
                                          json.dumps({"class": cls, "fast": fast}), self.clock()))
            closed.append((d["id"], cls))
        return closed
