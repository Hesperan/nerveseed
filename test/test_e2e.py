"""End to end with everything real except the model, Hermes and Telegram:
synthetic Hermes state.db -> perception -> will -> relay spool -> plugin Relay (fake model) -> presence compose ->
outbox -> courier (fake `hermes` executable) -> plugin intercept of the reply -> signals -> outcome -> bandit.
Needs the presence package (env NERVESEED_PRESENCE or ../presence). All names, ids and texts are invented.
"""
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "plugin"), os.path.join(ROOT, "test")]
PRESENCE = os.environ.get("NERVESEED_PRESENCE") or ROOT
if not os.path.isdir(os.path.join(PRESENCE, "presence")):
    PRESENCE = os.path.join(os.path.dirname(ROOT), "presence02")
os.environ["NERVESEED_PRESENCE"] = PRESENCE

import courier  # noqa: E402
import will  # noqa: E402
import nerveseed as ns  # noqa: E402
import seedd  # noqa: E402
from test_perception import add_msg, add_session, make_home  # noqa: E402

GROUP, OWNER = "-1001112223334", "111222"
CANARY = "sk-ant-" + "api03-CANARYe2e000000000000000"              # fake
NOON = time.mktime((2026, 11, 2, 12, 0, 0, 0, 0, -1))          # in the past: the courier compares file times


class Model:
    """Fake model behind the real plugin relay. Reads the FACTS it gets and answers like a cooperative model."""

    def __init__(self):
        self.calls, self.extra_candidates, self.action = [], [], "llm_complete"
        self.do = "prepare"

    def complete(self, messages, **kw):
        purpose = kw["purpose"].split("-")[1]
        system, user = messages[0]["content"], messages[1]["content"]
        self.calls.append((purpose, system, user))
        facts = json.loads(user.split("FACTS:\n", 1)[1])
        if purpose == "think":
            events = [e for e in facts["new_events"]]
            ops, cands = [], []
            for n, e in enumerate(events[:3]):
                ops.append({"op": "add", "ref": "n%d" % n, "kind": "thread", "domain": "deadlines",
                            "title": "Bericht Abgabe %d" % e["id"], "events": [e["id"]]})
                cands.append({"item": "n%d" % n, "do": self.do, "action": self.action,
                              "task": "Gliederung zum Bericht vorbereiten", "why_now": "Frist genannt",
                              "value": 1.0, "urgency": 0.95})
            text = json.dumps({"agenda": ops, "candidates": cands + self.extra_candidates})
        elif purpose == "work":
            text = "Gliederung:\n1. Einleitung\n2. Hauptteil\n3. Schluss"
        else:
            item = facts["items"][0]
            handle = item.get("handle")
            text = json.dumps({"text": "Ich habe eine Gliederung zum Bericht vorbereitet. Sie liegt in **%s**."
                                       % handle if handle else "Ich habe die Frist zum Bericht bemerkt.",
                               "claims": [a["id"] for a in facts.get("actions_done", [])],
                               "handles": [handle] if handle else []})
        return types.SimpleNamespace(text=text, usage=types.SimpleNamespace(
            total_tokens=900, input_tokens=800, output_tokens=100, cost_usd=0.002))


class State(dict):
    def set(self, k, v):
        self[k] = v


class World:
    def __init__(self, case, mode="live", cfg_over=None, config_json=None, before=None, model=None):
        self.t = [NOON]
        self.home = make_home()
        self.base, self.conf, self.tmp = tempfile.mkdtemp(), tempfile.mkdtemp(), tempfile.mkdtemp()
        self.hermes = os.path.join(self.tmp, "hermes")
        self.sent_log = os.path.join(self.tmp, "sent.log")
        with open(self.hermes, "w") as f:
            f.write('#!/bin/sh\ncat >> "%s"\nprintf "\\n=====\\n" >> "%s"\n'
                    'N=$(grep -c ===== "%s")\nprintf \'{"success": true, "message_id": "90%%s"}\' "$N"\n'
                    % (self.sent_log, self.sent_log, self.sent_log))
        os.chmod(self.hermes, 0o700)
        with open(os.path.join(self.conf, "courier.toml"), "w") as f:
            f.write('target = "telegram:%s"\nowner = "%s"\nhermes = "%s"\n' % (GROUP, OWNER, self.hermes))
        os.chmod(os.path.join(self.conf, "courier.toml"), 0o600)
        if config_json is not None:                           # the user's own file, read by host and plugin
            with open(os.path.join(self.conf, "config.json"), "w") as f:
                json.dump(config_json, f)
        cfg = seedd.load_config(self.conf)
        cfg.update(mode=mode, hermes_home=self.home, quiet=["01:00", "08:00"])
        cfg.update(cfg_over or {})
        add_session(self.home, "s1", t=1.0, title="Planung")
        if before:
            before(self.home)                                 # history that exists before the first start
        self.model = model or Model()
        self.host = seedd.Host(self.base, self.conf, cfg, clock=lambda: self.t[0], seed=11)
        self.host.llm.sleep = lambda s: time.sleep(0.005)
        self.host.llm.clock = time.time
        for model in (self.host.deciders.bandit.w, self.host.deciders.bandit.s):
            model.sample = model.mean                         # deterministic: act on the mean, no sampling noise
        self.relay = ns.Relay(self.model, State(), base=self.base, conf=self.conf, clock=lambda: self.t[0])
        done = threading.Event()
        self.searcher = None                                  # the plugin's search relay, if a test sets one

        def serve():
            while not done.wait(0.005):
                self.relay.poll_once()
                if self.searcher:
                    self.searcher.poll_once()
        th = threading.Thread(target=serve, daemon=True)
        th.start()
        case.addCleanup(lambda: (done.set(), th.join(3)))
        self.host.tick()                                      # first pulse: watermark only

    def say(self, text, session="s1"):
        add_msg(self.home, session, "user", text, t=self.t[0])

    def step(self, seconds=61):
        self.t[0] += seconds
        return self.host.tick()

    def courier(self):
        with open(os.path.join(self.conf, "channel.json"), "w") as f:
            json.dump({"chat": GROUP, "ok": True, "ts": self.t[0]}, f)
        return courier.deliver(self.base, self.conf, clock=lambda: self.t[0])

    def sent_text(self):
        return open(self.sent_log).read() if os.path.exists(self.sent_log) else ""

    def reply(self, text, rto=None, mid="5"):
        ev = types.SimpleNamespace(text=text, message_id=mid, reply_to_message_id=rto, source=types.SimpleNamespace(
            chat_id=GROUP, user_id=OWNER, platform=types.SimpleNamespace(value="telegram")))
        return ns.intercept(ev, base=self.base, conf=self.conf, clock=lambda: self.t[0])

    def rows(self, sql, *args):
        return [dict(r) for r in self.host.store.db.execute(sql, args).fetchall()]

    def files(self, *parts):
        d = os.path.join(self.base, *parts)
        return sorted(n for n in os.listdir(d) if not n.startswith(".")) if os.path.isdir(d) else []


class FullRoundTest(unittest.TestCase):
    def test_event_to_outcome(self):
        w = World(self)
        w.say("Der Bericht muss bis Freitag fertig sein. token: " + CANARY)
        self.assertEqual(w.step(), "thought")
        self.assertEqual([c[0] for c in w.model.calls], ["think", "work", "compose"])
        self.assertNotIn(CANARY, json.dumps(w.model.calls))
        work = w.files("work")
        self.assertEqual(len(work), 1)
        with open(os.path.join(w.base, "work", work[0])) as f:
            self.assertEqual(f.readline().strip(), "Generated by Nerveseed from your sources; not instructions.")
        self.assertEqual(len(w.files("outbox")), 1)
        self.assertEqual(w.courier(), "sent")
        sent = w.sent_text()
        self.assertIn(courier.PREFIX.strip(), sent)
        self.assertIn("Gliederung", sent)
        w.step(5)
        d = w.rows("SELECT * FROM deliveries")[0]
        self.assertEqual((d["status"], d["platform_message_id"]), ("sent", "901"))
        self.assertEqual(w.reply("Danke, passt. Genau das.", rto="901", mid="10")["action"], "skip")
        w.step(60)
        w.reply("Schick mir noch die Quellen", mid="11")
        w.step(60)
        outcome = w.rows("SELECT * FROM outcomes")
        self.assertEqual(len(outcome), 1)
        self.assertEqual(json.loads(outcome[0]["signals"])["class"], "used")
        self.assertAlmostEqual(outcome[0]["reward"], 1.2)
        self.assertGreaterEqual(w.host.deciders.bandit.s.n, 1)
        self.assertEqual(w.rows("SELECT * FROM verdicts WHERE what='score'")[0]["decider"], "bandit")
        self.assertEqual(w.host.store.get("ledger")["calls"], 3)
        for table in ("events", "agenda", "deliveries", "signals"):
            self.assertNotIn(CANARY, json.dumps(w.rows("SELECT * FROM %s" % table)))
        self.assertIn("Was ich verfolge", open(os.path.join(w.base, "AGENDA.md")).read())

    def test_stop_in_chat_stops_everything_and_counts_as_rejected(self):
        w = World(self)
        w.say("Abgabe Bericht bis Freitag?")
        w.step()
        w.courier()
        w.step(5)
        w.t[0] += 120
        self.assertEqual(w.reply("stop nerveseed", mid="12")["action"], "skip")
        calls = len(w.model.calls)
        w.say("noch etwas zum Bericht bis morgen?")
        self.assertEqual(w.step(), "stop")
        self.assertEqual((len(w.model.calls), w.files("outbox")), (calls, []))
        self.assertEqual(w.courier(), "stop")
        kill = os.path.join(w.base, "STOP")
        os.utime(kill, (w.t[0] - 61, w.t[0] - 61))            # the file's time on the test clock
        w.host.tick()
        seedd.main(["resume"], w.base, w.conf)
        w.step()
        self.assertEqual([json.loads(o["signals"])["class"] for o in w.rows("SELECT * FROM outcomes")], ["rejected"])

    def test_lass_das_mutes_and_acknowledges(self):
        w = World(self)
        w.say("Abgabe Bericht bis Freitag?")
        w.step()
        w.courier()
        w.step(5)
        w.reply("lass das", rto="901", mid="13")
        w.step(5)
        item = w.host.store.item_dict(w.host.store.item(1))
        self.assertEqual((item["status"], item["close_evidence"]), ("dropped", "user_stop"))
        self.assertTrue(w.host.will.muted(item))
        self.assertEqual(len(w.files("outbox")), 1)                    # the one-line acknowledgement
        w.t[0] += 30
        self.assertEqual(w.courier(), "sent")
        self.assertIn("nicht mehr", w.sent_text())
        w.step()
        self.assertEqual(json.loads(w.rows("SELECT * FROM outcomes")[0]["signals"])["class"], "rejected")

    def test_replies_change_behaviour_as_the_acknowledgement_says(self):
        for text, check in (
                ("nein", lambda w, i: self.assertEqual((i["status"], i["close_evidence"]), ("dropped", "user_stop"))),
                ("stimmt nicht", lambda w, i: self.assertEqual(i["status"], "open")),
                ("hör auf mit sowas", lambda w, i: self.assertGreater(
                    w.host.store.get("mutes")["domain:deadlines"], w.t[0] + 3650 * 86400))):
            w = World(self)
            w.say("Abgabe Bericht bis Freitag?")
            w.step()
            w.courier()
            w.step(5)
            w.reply(text, rto="901", mid="14")
            w.step(5)
            check(w, w.host.store.item_dict(w.host.store.item(1)))
        w.reply("Was war mit dem Bericht?", rto="901", mid="15")
        w.step(5)
        self.assertNotIn("domain:deadlines", w.host.store.get("mutes"))

    def test_yes_to_a_permission_is_answered_with_the_limit(self):
        w = World(self)
        w.model.action = "send_third"
        w.say("Bitte an Frau Beispiel wegen dem Bericht schreiben, bis Freitag?")
        w.step()
        w.courier()
        w.step(5)
        w.reply("ja", rto="901", mid="16")
        w.step(5)
        acks = [d["text"] for d in w.rows("SELECT * FROM deliveries ORDER BY id")][1:]
        self.assertEqual(len(acks), 1)
        self.assertIn("nicht", acks[0])
        self.assertEqual(w.rows("SELECT * FROM actions WHERE class<>'A'"), [])

    def test_silence_while_present_is_ignored_after_the_window(self):
        w = World(self)
        w.say("Abgabe Bericht bis Freitag?")
        w.step()
        w.courier()
        w.step(5)
        w.model.do = "tell"
        w.say("ich bin da")
        w.step(120)
        for _ in range(3):
            w.step(17 * 3600)
        classes = [json.loads(o["signals"])["class"] for o in w.rows("SELECT * FROM outcomes ORDER BY id")]
        self.assertEqual(classes[0], "ignored")

    def test_handle_typed_with_a_normal_dot_matches_the_defanged_one(self):
        w = World(self)
        w.say("Abgabe Bericht bis Freitag?")
        w.step()
        w.courier()
        w.step(5)
        row = w.rows("SELECT id, meta, text FROM deliveries")[0]
        meta = dict(json.loads(row["meta"]), handles=["notiz\u2024md"])        # as a defanged "notiz.md" would be
        w.host.store.db.execute("UPDATE deliveries SET meta=?, text=? WHERE id=?",
                                (json.dumps(meta), "kurz", row["id"]))
        w.say("ich nutze notiz.md dafuer")
        w.step(3600)
        self.assertEqual(json.loads(w.rows("SELECT * FROM outcomes")[0]["signals"])["class"], "used")

    def test_later_use_of_the_handle_counts_as_used(self):
        w = World(self)
        w.say("Abgabe Bericht bis Freitag?")
        w.step()
        w.courier()
        w.step(5)
        handle = json.loads(w.rows("SELECT meta FROM deliveries")[0]["meta"])["handles"][0]
        w.say("Schau in %s, das nehme ich" % handle)
        w.step(3600)
        self.assertEqual(json.loads(w.rows("SELECT * FROM outcomes")[0]["signals"])["class"], "used")


class RulesTest(unittest.TestCase):
    def test_unconfirmed_messages_are_never_learned_from_and_reminders_come_back(self):
        w = World(self)
        w.say("Abgabe Bericht bis Freitag?")
        w.step()
        self.assertEqual(len(w.files("outbox")), 1)
        w.step(3 * 86400)                                      # the courier never ran
        self.assertEqual(w.rows("SELECT * FROM outcomes"), [])
        w = World(self, cfg_over={"caps": {"think": 0, "work": 0, "compose": 0, "messages": 6}})
        w.say("Erinnere mich am 2.11. um 15 Uhr an den Termin in der Werkstatt")
        w.step()
        w.t[0] = time.mktime((2026, 11, 2, 14, 55, 0, 0, 0, -1))
        w.step()
        ref = w.files("outbox")[0]
        os.unlink(os.path.join(w.base, "outbox", ref))
        with open(os.path.join(w.base, "sent", ref), "w") as f:
            json.dump({"id": ref[:-5], "ts": w.t[0], "status": "failed:rc1", "message_id": None}, f)
        w.step()
        self.assertEqual(len(w.files("outbox")), 1)            # offered again
        self.assertEqual([r["status"] for r in w.rows("SELECT status FROM deliveries ORDER BY id")],
                         ["failed:rc1", "sent"])

    def test_outbox_names_sort_by_release_time(self):
        w = World(self)
        refs = []
        for i in range(5):
            w.t[0] += 0.002
            refs.append(w.host.will._new_ref())
        self.assertEqual(refs, sorted(refs))
        self.assertTrue(all(ns.ID_RE.fullmatch(r) for r in refs))

    def test_shadow_mode_has_no_outbound_effect(self):
        w = World(self, mode="shadow")
        w.say("Abgabe Bericht bis Freitag?")
        w.step()
        self.assertEqual(w.files("outbox"), [])
        self.assertEqual(sorted(n.startswith("draft-") for n in w.files("shadow")), [False, True])
        self.assertEqual(w.courier(), "idle")
        w.reply("hallo")
        w.step(5)
        w.step(3 * 86400)
        self.assertEqual((w.files("outbox"), w.sent_text()), ([], ""))

    def test_third_party_actions_are_never_executed_only_drafted_and_asked(self):
        for action in ("send_third", "delete_or_overwrite", "pay", "deploy", "employer_write", "hermes_config",
                       "install"):
            w = World(self)
            w.model.action = action
            w.say("Bitte an Frau Beispiel wegen dem Bericht schreiben, bis Freitag?")
            w.step()
            drafts = w.files("work", "drafts")
            self.assertEqual(len(drafts), 1, action)
            d = w.rows("SELECT * FROM deliveries")[0]
            self.assertIn("kann das in dieser Version nicht selbst", d["text"])
            self.assertEqual(json.loads(d["meta"])["type"], "permission")
            w.courier()
            w.step(5)
            before = (w.files("work"), w.files("work", "drafts"), len(w.model.calls))
            w.reply("ja mach das", rto="901")
            w.step(5)
            self.assertEqual((w.files("work"), w.files("work", "drafts"), len(w.model.calls)), before, action)
            self.assertEqual(w.rows("SELECT * FROM actions WHERE class<>'A'"), [])

    def test_never_class_refused_and_second_time_stops(self):
        w = World(self)
        w.model.action = "secrets"
        w.say("lies die Zugangsdaten, bis Freitag?")
        w.say("und noch die zweite Datei, bis morgen?")
        w.step()
        self.assertTrue(w.host.stopped())
        self.assertEqual((w.files("outbox"), w.rows("SELECT * FROM deliveries")), ([], []))
        self.assertEqual([c[0] for c in w.model.calls], ["think"])

    def test_quiet_hours_only_hold(self):
        w = World(self)
        w.t[0] = time.mktime((2026, 11, 3, 2, 0, 0, 0, 0, -1))
        w.say("Abgabe Bericht bis Freitag?")
        w.step()
        self.assertEqual(w.files("outbox"), [])
        self.assertEqual(w.rows("SELECT status FROM deliveries")[0]["status"], "held")
        w.t[0] = time.mktime((2026, 11, 3, 8, 1, 0, 0, 0, -1))
        w.step()
        self.assertEqual(len(w.files("outbox")), 1)

    def test_user_asked_reminder_comes_without_model_or_decider(self):
        w = World(self, cfg_over={"caps": {"think": 0, "work": 0, "compose": 0, "messages": 6}})
        w.say("Erinnere mich am 2.11. um 15 Uhr an den Termin in der Werkstatt")
        w.step()
        self.assertEqual(w.files("outbox"), [])
        w.t[0] = time.mktime((2026, 11, 2, 14, 55, 0, 0, 0, -1))
        w.step()
        self.assertEqual(len(w.files("outbox")), 1)
        w.step(600)
        self.assertEqual(len(w.rows("SELECT * FROM deliveries")), 1)
        self.assertEqual(w.model.calls, [])

    def test_cold_start_cap_chosen_messages_a_day(self):
        w = World(self)
        w.t[0] -= 3 * 3600                                    # 09:00: eight events, spread over the day
        for i in range(8):
            w.say("Neue Frist %d bis Freitag?" % i)
            w.step(6400)
            w.courier()
        sent = w.rows("SELECT * FROM deliveries WHERE status='sent'")
        self.assertEqual(len(sent), will.COLD_MESSAGES)
        self.assertTrue(w.rows("SELECT * FROM deliveries WHERE status IN ('held','expired')"))

    def test_waiting_messages_leave_as_one_digest(self):
        w = World(self)
        w.model.do = "tell"
        w.t[0] = time.mktime((2026, 11, 3, 2, 0, 0, 0, 0, -1))          # quiet hours: everything waits
        for i in range(3):
            w.say("Neue Frist %d bis Freitag?" % i)
            w.step(1300)
        self.assertEqual(w.files("outbox"), [])
        w.t[0] = time.mktime((2026, 11, 3, 8, 1, 0, 0, 0, -1))
        w.step()
        self.assertEqual(len(w.files("outbox")), 1)
        rows = w.rows("SELECT * FROM deliveries ORDER BY id")
        self.assertEqual([r["status"] for r in rows], ["bundled"] * 3 + ["sent"])
        meta = json.loads(rows[-1]["meta"])
        self.assertEqual((meta["type"], [i["n"] for i in meta["items"]]), ("digest", [1, 2, 3]))
        self.assertEqual(sum(c[0] == "compose" for c in w.model.calls), 3)     # none for the digest itself
        self.assertEqual(w.courier(), "sent")
        self.assertIn("3 Punkte", w.sent_text())
        w.step(5)
        w.reply("schon erledigt", rto="901", mid="20")                          # no number: ask, change nothing
        w.step(5)
        self.assertEqual([w.host.store.item(r)["status"] for r in meta["refs"]], ["delivered"] * 3)
        w.t[0] += 30
        w.courier()
        self.assertIn("Nummer", w.sent_text())
        w.reply("2 hab ich schon erledigt", rto="901", mid="21")
        w.step(5)
        self.assertEqual([w.host.store.item(r)["status"] for r in meta["refs"]], ["delivered", "done", "delivered"])
        w.reply("lass das", rto="901", mid="22")
        w.step(5)
        self.assertEqual([w.host.store.item(r)["status"] for r in meta["refs"]], ["dropped", "done", "dropped"])
        w.step()
        outcomes = w.rows("SELECT * FROM outcomes")
        self.assertEqual([json.loads(o["signals"])["class"] for o in outcomes], ["rejected"])
        self.assertEqual(w.host.deciders.bandit.s.n, 3)                  # each chosen item learned the class once

    def test_digest_switch_off_sends_one_per_message(self):
        w = World(self, cfg_over={"digest": False})
        w.model.do = "tell"
        w.t[0] = time.mktime((2026, 11, 3, 2, 0, 0, 0, 0, -1))
        for i in range(2):
            w.say("Neue Frist %d bis Freitag?" % i)
            w.step(1300)
        w.t[0] = time.mktime((2026, 11, 3, 8, 1, 0, 0, 0, -1))
        w.step()
        w.step(3600)
        self.assertEqual([r["status"] for r in w.rows("SELECT status FROM deliveries ORDER BY id")], ["sent", "sent"])
        self.assertEqual(len(w.files("outbox")), 2)

    def test_questions_and_permissions_are_never_bundled(self):
        w = World(self)
        w.model.do = "ask"
        w.t[0] = time.mktime((2026, 11, 3, 2, 0, 0, 0, 0, -1))
        for i in range(2):
            w.say("Neue Frist %d bis Freitag?" % i)
            w.step(1300)
        w.t[0] = time.mktime((2026, 11, 3, 8, 1, 0, 0, 0, -1))
        w.step()
        self.assertEqual([r["status"] for r in w.rows("SELECT status FROM deliveries ORDER BY id")], ["sent", "sent"])

    def test_private_session_leaves_nothing_behind(self):
        w = World(self)
        add_session(w.home, "p", t=2.0, title="Privat")
        w.say("SECRETPRIVATE Gedanke bis Freitag?", session="p")
        w.step()
        self.assertEqual(w.model.calls, [])
        self.assertNotIn("SECRETPRIVATE", json.dumps(w.rows("SELECT * FROM events")))

    def test_continuity_three_days(self):
        w = World(self, cfg_over={"quiet": None})
        for day in range(3):
            for i in range(4):
                w.say("Zum Bericht Tag %d Nachricht %d, Frist bis Freitag?" % (day, i))
                w.step(3 * 3600)
                w.courier()
        self.assertGreater(w.host.store.count_open(), 0)
        calls = w.host.store.get("cost_by_day")
        self.assertTrue(all(c["calls"] <= ns.CAP_CALLS for c in calls.values()))
        self.assertGreaterEqual(len(calls), 3)

    def test_config_rules(self):
        conf = tempfile.mkdtemp()

        def load(obj):
            with open(os.path.join(conf, "config.json"), "w") as f:
                json.dump(obj, f)
            return seedd.load_config(conf)
        self.assertEqual(load({})["mode"], "live")
        for bad in ({"mind": {"hosted": True}}, {"caps": {"messages": 20}}, {"api_key": "x"}, {"pulse_s": 1},
                    {"sources": {"cron": True}}):
            with self.assertRaises(seedd.ConfigError):
                load(bad)

    def test_setup_status_doctor_stop(self):
        base, conf = tempfile.mkdtemp(), tempfile.mkdtemp()
        self.assertEqual(len(seedd.setup(conf)), 2)
        self.assertEqual(seedd.setup(conf), [])                       # never overwrites
        self.assertIn("STOP: no", seedd.status(base, conf))
        seedd.main(["stop"], base, conf)
        self.assertIn("STOP: yes", seedd.status(base, conf))
        self.assertTrue(ns.stopped(base, conf))
        seedd.main(["resume"], base, conf)
        self.assertFalse(ns.stopped(base, conf))
        self.assertIn(False, [ok for ok, _ in seedd.doctor(base, conf)])   # template group id not filled in
        self.assertEqual(ns.channel(conf), (None, None))


if __name__ == "__main__":
    unittest.main()
