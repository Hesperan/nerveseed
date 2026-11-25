"""What a private / work hit removes, and what it leaves: per message with a 30 minute hold, the whole turn when the
answer matches, whole sessions only by title or chat; derived data and diary lines go with it. End to end with the
fake model of test_e2e; all names and data are invented.
"""
import hashlib
import json
import os
import sqlite3
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path[:0] = [ROOT, os.path.join(ROOT, "plugin"), os.path.join(ROOT, "test")]

from test_e2e import World  # noqa: E402  (sets up the presence package path)
import perception  # noqa: E402
from test_perception import add_msg, add_session, make_home  # noqa: E402

def diary(base):
    d = os.path.join(base, "diary")
    return "".join(open(os.path.join(d, n), encoding="utf-8").read() for n in sorted(os.listdir(d)))


HIT = "CANARY-HIT das ist privat, bitte nur fuer mich"
AFTER = "CANARY-AFTER und dann hat sie noch etwas gesagt?"


def everything(base):
    """Every byte Nerveseed holds: all files under its folder and all rows of its database."""
    blob = []
    for folder, _, names in os.walk(base):
        for n in names:
            p = os.path.join(folder, n)
            if os.path.isfile(p):
                with open(p, "rb") as f:
                    blob.append(f.read().decode("utf-8", "replace"))
    con = sqlite3.connect(os.path.join(base, "seed.db"))
    for (table,) in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
        blob.append(json.dumps(con.execute("SELECT * FROM %s" % table).fetchall(), default=str))
    con.close()
    return "\n".join(blob)


class OneMessage(unittest.TestCase):
    def test_one_private_message_does_not_wipe_unrelated_items(self):
        w = World(self)
        w.say("Der Bericht muss bis Freitag fertig sein?")
        w.step()
        items = w.rows("SELECT id, title, status FROM agenda")
        events = w.rows("SELECT id, digest FROM events")
        self.assertTrue(items and events and w.files("work"))
        w.t[0] += 3600
        w.say(HIT)
        w.step()
        w.say(AFTER)                                           # same talk, no listed word: held back too
        w.step()
        self.assertEqual(w.rows("SELECT id, title, status FROM agenda WHERE id<=?", items[-1]["id"]), items)
        self.assertEqual(w.rows("SELECT id, digest FROM events WHERE id<=?", events[-1]["id"]), events)
        self.assertEqual(len(w.rows("SELECT * FROM events")), len(events))
        self.assertTrue(w.files("work"))
        w.t[0] += perception.HOLD_S
        w.say("Das Angebot fuer den Zaun bis Montag?")
        w.step()
        later = w.rows("SELECT digest FROM events ORDER BY id DESC LIMIT 1")[0]["digest"]
        self.assertIn("Zaun", later)
        held = everything(w.base) + json.dumps(w.model.calls)  # every model request went through this list
        for text in (HIT, AFTER):
            self.assertNotIn(text.split()[0], held)
            self.assertNotIn(perception._sha(text), held)
            self.assertNotIn(hashlib.sha256(text.encode()).hexdigest(), held)

    def test_the_llm_spool_never_sees_it_even_in_the_same_pulse(self):
        w = World(self)
        w.say("Der Bericht muss bis Freitag fertig sein?")
        w.say(HIT)
        w.say(AFTER)
        w.step()
        self.assertTrue(w.model.calls)
        blob = json.dumps(w.model.calls)
        self.assertIn("Bericht", blob)
        self.assertNotIn("CANARY", blob + everything(w.base))


class TurnOfAnAnswer(unittest.TestCase):
    def test_a_private_answer_removes_what_it_answers_also_if_already_stored(self):
        w = World(self)
        w.say("Der Bericht muss bis Freitag fertig sein?")
        w.step()
        kept = w.rows("SELECT id, title FROM agenda")
        add_msg(w.home, "s1", "assistant", "Alles klar.", t=w.t[0])
        w.t[0] += 3600
        w.say("CANARY-TURN wie war der Termin gestern bis Montag?")
        w.step()
        self.assertIn("CANARY-TURN", everything(w.base))                  # stored: nothing matched yet
        mine = [r for r in w.rows("SELECT * FROM agenda") if r["id"] > kept[-1]["id"]]
        self.assertTrue(mine)
        add_msg(w.home, "s1", "assistant", "", t=w.t[0])                  # a tool call in between
        con = sqlite3.connect(os.path.join(w.home, "state.db"))
        con.execute("UPDATE messages SET tool_calls='[{}]' WHERE id=(SELECT MAX(id) FROM messages)")
        con.commit()
        con.close()
        add_msg(w.home, "s1", "assistant", "Zum Arzt: CANARY-ANSWER", t=w.t[0])
        w.step()
        left = everything(w.base)
        for canary in ("CANARY-TURN", "CANARY-ANSWER"):
            self.assertNotIn(canary, left)
        gone = w.rows("SELECT title, status FROM agenda WHERE id=?", mine[0]["id"])[0]
        self.assertEqual(gone, {"title": "(removed)", "status": "dropped"})
        self.assertEqual(w.rows("SELECT id, title FROM agenda WHERE id<=?", kept[-1]["id"]), kept)
        self.assertNotIn(mine[0]["title"], diary(w.base))
        self.assertIn(kept[0]["title"], diary(w.base))
        self.assertIn("(removed) [#%d" % mine[0]["id"], diary(w.base))

    def test_in_the_same_pulse_the_turn_never_becomes_text(self):
        w = World(self)
        add_msg(w.home, "s1", "user", "frueher, harmlos", t=w.t[0])
        add_msg(w.home, "s1", "assistant", "gern", t=w.t[0])
        w.say("CANARY-SAME bis Freitag?")
        add_msg(w.home, "s1", "assistant", "das ist privat", t=w.t[0])
        w.step()
        blob = everything(w.base) + json.dumps(w.model.calls)
        self.assertNotIn("CANARY-SAME", blob)
        self.assertIn("harmlos", blob)


class Hold(unittest.TestCase):
    def setUp(self):
        self.home = make_home()
        add_session(self.home, "s")
        add_session(self.home, "other")
        self.src = perception.HermesSource(self.home)
        _, self.wm, _ = self.src.read_state({})

    def read(self, sid, text, at, role="user"):
        add_msg(self.home, sid, role, text, t=at)
        events, self.wm, purged = self.src.read_state(self.wm)     # one pulse each: the hold is kept in wm
        self.wm = json.loads(json.dumps(self.wm))
        self.assertEqual(purged, [])
        return [e["category"] for e in events]

    def test_thirty_minutes_after_a_hit_and_each_new_hit_starts_again(self):
        t, h = 1_000_000.0, perception.HOLD_S
        self.assertEqual(h, 1800)
        self.assertEqual(self.read("s", "vorher", t), ["ok"])
        self.assertEqual(self.read("s", "das ist privat", t + 10), ["private"])
        self.assertEqual(self.read("s", "weiter", t + 10 + h - 1), ["private"])
        self.assertEqual(self.read("other", "andere Sitzung", t + 20 + h - 20), ["ok"])
        self.assertEqual(self.read("s", "Arzt am Montag", t + 600), ["private"])
        self.assertEqual(self.read("s", "noch gehalten", t + 600 + h), ["private"])
        self.assertEqual(self.read("s", "wieder frei", t + 601 + h), ["ok"])
        self.assertEqual(self.wm.get("excluded"), {})

    def test_a_hit_in_an_answer_and_a_work_hit_start_the_hold(self):
        t = 2_000_000.0
        self.assertEqual(self.read("s", "das klingt privat", t, role="assistant"), [])
        self.assertEqual(self.read("s", "ja genau", t + 5), ["private"])
        self.assertEqual(self.read("other", "Timesheet ausfuellen", t + 6), ["work"])
        events = self.read("other", "und danach", t + 7)
        self.assertEqual(events, ["work"])

    def test_held_events_carry_time_only(self):
        add_msg(self.home, "s", "user", HIT, t=10.0)
        add_msg(self.home, "s", "user", AFTER, t=11.0)
        events, _, _ = self.src.read_state(self.wm)
        for e in events:
            self.assertEqual((e["kind"], e["digest"], "session" in e, "text" in e, "sha" in e),
                             ("activity", "", False, False, False))
        self.assertNotIn("CANARY", repr(events))


class SessionTurnsPrivate(unittest.TestCase):
    def test_everything_derived_from_it_goes_other_sessions_stay(self):
        w = World(self)
        add_session(w.home, "keep", t=1.0, title="Garten")
        w.say("CANARY-OLD Bericht bis Freitag?", session="s1")
        w.step()
        w.t[0] += 3600
        w.say("Zaun streichen bis Montag?", session="keep")
        w.step()
        first = w.rows("SELECT * FROM agenda ORDER BY id")[0]
        meta = json.loads(first["meta"])
        # put recognisable text into every place a copy can live
        w.host.store.db.execute("UPDATE agenda SET title=?, body=? WHERE id=?",
                                ("CANARY-TITLE", "CANARY-BODY", first["id"]))
        w.host.store.db.execute("UPDATE candidates SET title='CANARY-CAND', why_now='CANARY-WHY' WHERE agenda_id=?",
                                (first["id"],))
        w.host.store.db.execute("UPDATE agenda_log SET change='CANARY-LOG' WHERE agenda_id=?", (first["id"],))
        mine = [r["id"] for r in w.rows("SELECT id FROM candidates WHERE agenda_id=?", first["id"])]
        did = w.host.store.add_delivery(mine, "nerveseed-group", "feed01", "CANARY-MSG", "CANARY-SHA",
                                        {"item": {"ref": first["id"], "title": "CANARY-META"},
                                         "handles": [meta["result_handle"]]})
        with open(os.path.join(w.base, "outbox", "feed01.json"), "w") as f:
            json.dump({"id": "feed01", "text": "CANARY-OUT"}, f)
        w.host.store.mark_sent(did, status="sent")
        ack = w.host.store.add_delivery([], "nerveseed-group", "feed02", "CANARY-ACK", "x",
                                        {"type": "ack", "refs": [first["id"]], "reply": True})
        work = [n for n in w.files("work") if meta["result_handle"] in n]
        self.assertEqual(len(work), 1)
        with open(os.path.join(w.base, "work", work[0]), "a") as f:
            f.write("CANARY-FILE")
        others = w.rows("SELECT * FROM agenda WHERE id<>?", first["id"])
        other_files = [n for n in w.files("work") if n not in work]
        self.assertTrue(others and other_files)
        before = diary(w.base)
        self.assertIn(first["title"], before)
        con = sqlite3.connect(os.path.join(w.home, "state.db"))
        con.execute("UPDATE sessions SET title='Privat: Abend' WHERE id='s1'")
        con.commit()
        con.close()
        w.say("noch eins", session="s1")
        w.host.perceive()
        self.assertEqual(w.rows("SELECT * FROM events WHERE ref LIKE 'default:s1:%'"), [])
        gone = w.rows("SELECT * FROM agenda WHERE id=?", first["id"])[0]
        self.assertEqual((gone["status"], gone["title"], gone["body"], gone["meta"]), ("dropped", "(removed)", "", "{}"))
        self.assertEqual(w.rows("SELECT * FROM agenda WHERE id<>?", first["id"]), others)
        self.assertEqual(w.files("work"), other_files)
        self.assertNotIn("feed01.json", w.files("outbox"))
        self.assertEqual(w.rows("SELECT status, text FROM deliveries WHERE id=?", did), [{"status": "purged",
                                                                                          "text": ""}])
        self.assertEqual(w.rows("SELECT status, text FROM deliveries WHERE id=?", ack), [{"status": "purged",
                                                                                          "text": ""}])
        left = everything(w.base)
        for name in ("TITLE", "BODY", "CAND", "WHY", "LOG", "MSG", "SHA", "META", "OUT", "FILE", "ACK"):
            self.assertNotIn("CANARY-" + name, left, name)
        self.assertNotIn("CANARY-OLD", left)
        after = diary(w.base)
        self.assertNotIn(first["title"], after)                          # its diary lines keep time and verb only
        self.assertIn("(removed) [#%d" % first["id"], after)
        self.assertIn(others[0]["title"], after)
        self.assertEqual(len(after.splitlines()) >= len(before.splitlines()), True)
        w.step()                                               # the loop goes on with what is left


if __name__ == "__main__":
    unittest.main()
