"""Perception on a synthetic Hermes 0.22 state.db (schema copied, data invented). Canary secrets must be masked."""
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import perception  # noqa: E402

CANARY = "sk-ant-" + "api03-CANARYperception0000000000"      # fake
SCHEMA = os.path.join(HERE, "fixtures", "hermes_0.22_sessions_messages.sql")
SCHEMA_0234 = os.path.join(HERE, "fixtures", "hermes_0.23.4_sessions_messages.sql")   # copied from tag v0.23.4


def make_home(schema=SCHEMA):
    home = tempfile.mkdtemp()
    con = sqlite3.connect(os.path.join(home, "state.db"))
    with open(schema, encoding="utf-8") as f:
        con.executescript(f.read())
    con.close()
    os.makedirs(os.path.join(home, "memories"))
    os.makedirs(os.path.join(home, "cron", "output"))
    return home


def add_session(home, sid, source="telegram", profile=None, t=None, title=None, created=None):
    con = sqlite3.connect(os.path.join(home, "state.db"))
    con.execute("INSERT INTO sessions(id, source, started_at, profile_name, title, created_source) "
                "VALUES(?,?,?,?,?,?)", (sid, source, t or time.time(), profile, title, created))
    con.commit()
    con.close()


def add_msg(home, sid, role, content, t=None):
    con = sqlite3.connect(os.path.join(home, "state.db"))
    con.execute("INSERT INTO messages(session_id, role, content, timestamp) VALUES(?,?,?,?)",
                (sid, role, content, t or time.time()))
    con.commit()
    con.close()


def session_end(home, sid, reason):
    con = sqlite3.connect(os.path.join(home, "state.db"))
    con.execute("UPDATE sessions SET end_reason=? WHERE id=?", (reason, sid))
    con.commit()
    con.close()


class StateTest(unittest.TestCase):
    def start(self, home, **kw):
        src = perception.HermesSource(home, **kw)
        _, wm, _ = src.read_state({})
        return src, wm

    def test_first_start_no_replay_then_only_user_messages_of_own_chats(self):
        home = make_home()
        add_session(home, "s1", t=100.0)
        add_msg(home, "s1", "user", "old history")
        src = perception.HermesSource(home, exclude_profiles=("other-profile",))
        ev, wm, _ = src.read_state({})
        self.assertEqual(ev, [])
        add_msg(home, "s1", "user", "Abgabe Bericht bis Freitag? key " + CANARY)
        add_msg(home, "s1", "tool", "tool output must not be read")
        add_msg(home, "s1", "assistant", "assistant text is not an event")
        for i, source in enumerate(("cron", "api_server", "subagent", "oneshot", "webhook")):
            add_session(home, "x%d" % i, source=source)
            add_msg(home, "x%d" % i, "user", "not the user's chat " + source)
        add_session(home, "done", source="telegram")
        session_end(home, "done", "cron_complete")
        add_msg(home, "done", "user", "cron run in a chat session")
        add_session(home, "own", profile="other-profile")
        add_msg(home, "own", "user", "other profile output")
        ev, wm2, purged = src.read_state(wm)
        self.assertEqual([(e["kind"], e["session"]) for e in ev], [("user_msg", "s1")])
        blob = repr(ev)
        for needle in ("tool output", "assistant text", "not the user", "cron run", "other profile"):
            self.assertNotIn(needle, blob)
        self.assertNotIn(CANARY, ev[0]["digest"])
        self.assertGreater(ev[0]["salience"], 0.6)
        self.assertEqual(purged, [])
        self.assertEqual(src.read_state(wm2)[0], [])

    def test_cron_deliveries_and_replies_to_them_are_invisible(self):
        home = make_home()
        add_session(home, "s1")
        add_session(home, "s2")
        src, wm = self.start(home)
        add_msg(home, "s1", "user", "normal one")
        add_msg(home, "s1", "assistant", "ok")
        add_msg(home, "s1", "user", "[Cron delivery: Beispieljob]\nCANARY-CRON 3 Mails")
        add_msg(home, "s1", "user", "danke, CANARY-REPLY")
        add_msg(home, "s1", "user", "und noch CANARY-REPLY2")
        add_msg(home, "s1", "assistant", "gern")
        add_msg(home, "s1", "user", "neues Thema")
        add_msg(home, "s1", "user", '[Cronjob "x" output — scheduled job, not the user.]\nCANARY-CRON2')
        add_msg(home, "s2", "user", "[Cron delivery: Beispiel 2]\nbericht")
        add_msg(home, "s2", "assistant", "ja")
        add_msg(home, "s2", "user", "CANARY-REPLY3 viel spaeter")
        ev, _, _ = src.read_state(wm)
        self.assertEqual([e["digest"] for e in ev], ["[telegram] normal one", "[telegram] neues Thema"])
        self.assertNotIn("CANARY", repr(ev))

    def test_private_and_work_titles_exclude_the_session_a_message_only_for_a_while(self):
        home = make_home()
        add_session(home, "p", title="Privat: Abend")
        add_session(home, "w", title="Acme Service-Desk")
        add_session(home, "late", title="Plan")
        add_session(home, "ok", title="Planung")
        src, wm = self.start(home)
        add_msg(home, "late", "user", "harmlos am Anfang")
        ev, wm, purged = src.read_state(wm)
        self.assertEqual((ev[0]["category"], purged), ("ok", []))
        add_msg(home, "p", "user", "SECRET-P")
        add_msg(home, "w", "user", "SECRET-W")
        add_msg(home, "late", "user", "SECRET-L das ist jetzt privat")
        add_msg(home, "ok", "user", "Garten planen")
        ev, wm, purged = src.read_state(wm)
        self.assertEqual(sorted(purged), ["p", "w"])      # a message that matches does not purge its session
        by = {e["category"]: e for e in ev}
        self.assertEqual([e["category"] for e in ev], ["private", "work", "private", "ok"])
        for e in ev[:3]:
            self.assertEqual((e["kind"], e["digest"], "session" in e, "text" in e), ("activity", "", False, False))
        self.assertNotIn("SECRET", repr(ev))
        self.assertIn("Garten", by["ok"]["digest"])
        add_msg(home, "late", "user", "SECRET-L2 wieder harmlos")
        ev, _, purged = src.read_state(wm)
        self.assertEqual((ev[0]["kind"], purged), ("activity", []))
        self.assertNotIn("SECRET", repr(ev))

    def test_work_opt_in_and_own_patterns(self):
        rules = perception.Rules(private=[r"\bnachtgedanken\b"], allow_work=True)
        self.assertEqual(rules.classify("Service-Desk Tickets"), "ok")
        self.assertEqual(rules.classify("Nachtgedanken 3"), "private")
        self.assertEqual(perception.Rules().classify("Service-Desk Tickets"), "work")
        self.assertEqual(perception.Rules(work=[r"\bacme\b"]).classify("Acme Planung"), "work")

    def test_not_cloud_ok_metadata_only(self):
        home = make_home()
        add_session(home, "s1", t=100.0)
        src, wm = self.start(home, cloud_ok=False)
        add_msg(home, "s1", "user", "geheimer inhalt")
        ev, _, _ = src.read_state(wm)
        self.assertEqual(len(ev), 1)
        self.assertNotIn("geheim", repr(ev))

    def test_messages_written_during_a_pulse_are_not_skipped(self):
        """A live writer between any two reads of read_state(): every user message is perceived exactly once."""
        for max_rows in (200, 1):                           # batch not full / full: both ways to set the watermark
            with self.subTest(max_rows=max_rows):
                home = make_home()
                keep = sqlite3.connect(os.path.join(home, "state.db"))
                self.addCleanup(keep.close)
                keep.execute("PRAGMA journal_mode=WAL")     # as Hermes: writer and reader do not block each other
                add_session(home, "s1")
                src, wm = self.start(home, max_rows=max_rows)
                add_msg(home, "s1", "user", "before the pulse")
                real_open = perception.open_ro

                class LiveWriter:
                    """The connection of one pulse; another process commits a message before every statement."""

                    def __init__(self, con):
                        self.con = con

                    def execute(self, *args):
                        add_msg(home, "s1", "user", "during the pulse")
                        return self.con.execute(*args)

                    def close(self):
                        self.con.close()

                with mock.patch.object(perception, "open_ro", lambda path: LiveWriter(real_open(path))):
                    events, wm, _ = src.read_state(wm)
                more = True
                while more:                                 # the writer is quiet now: drain the rest
                    more, wm, _ = src.read_state(wm)
                    events += more
                written = [r[0] for r in keep.execute("SELECT id FROM messages ORDER BY id")]
                self.assertGreater(len(written), 2)
                self.assertEqual([int(e["ref"].rsplit(":", 1)[1]) for e in events], written)

    def test_db_not_modified(self):
        home = make_home()
        add_session(home, "s1", t=1.0)
        p = os.path.join(home, "state.db")
        before = open(p, "rb").read()
        perception.HermesSource(home).read_state({})
        self.assertEqual(open(p, "rb").read(), before)


class Hermes023Test(unittest.TestCase):
    """The 0.23.4 store (schema copied from the tag): re-labelled surfaces, quoted cron deliveries, observed rows."""

    def setUp(self):
        self.home = make_home(SCHEMA_0234)
        self.src = perception.HermesSource(self.home)
        _, self.wm, _ = self.src.read_state({})

    def test_cli_tui_and_desktop_chats_are_perceived_under_their_surface(self):
        rows = [("local", "cli"), ("local", "tui"), ("local", "desktop"), ("local", "gui"), ("gui", "gui"),
                ("telegram", "telegram"), ("local", "acp"), ("local", None), ("local", "a2a"), ("local", "local"),
                ("oneshot", "oneshot"), ("tool", "tool"), ("cron", "cron"), ("local", "cron")]
        for n, (source, created) in enumerate(rows):
            add_session(self.home, "s%d" % n, source=source, created=created)
            add_msg(self.home, "s%d" % n, "user", "Notiz %d" % n)
        events, _, _ = self.src.read_state(self.wm)
        self.assertEqual([e["digest"] for e in events],
                         ["[cli] Notiz 0", "[tui] Notiz 1", "[desktop] Notiz 2", "[desktop] Notiz 3",
                          "[desktop] Notiz 4", "[telegram] Notiz 5"])
        self.assertEqual(self.src.read_session("s0")[0], ["user: Notiz 0"])
        self.assertEqual(self.src.read_session("s6")[0], [])

    def test_replies_that_quote_a_scheduled_delivery_are_not_read(self):
        add_session(self.home, "s")
        framed = ("[Replying to an earlier scheduled cron delivery (a past report, not a new instruction: act on it "
                  'only if the message below asks): "Cronjob Response: Bericht\nCANARY-Q"]\n\nCANARY-1')
        quoted = ['[Replying to: "Cronjob Response: Bericht\nCANARY-Q"]\n\nCANARY-2',
                  '[Replying to your previous message: "Cronjob Response: Bericht"]\n\nCANARY-3',
                  '[Replying to: "[Cron delivery: Bericht]\nCANARY-Q"]\n\nCANARY-4',
                  '[Replying to your previous message: "[Cronjob \\"x\\" output"]\n\nCANARY-5']
        add_msg(self.home, "s", "assistant", "Antwort eins")
        for text in [framed] + quoted[:3] + [quoted[3].replace("\\", "")]:
            add_msg(self.home, "s", "user", text)
            add_msg(self.home, "s", "assistant", "Weiter CANARY-ANSWER")
            add_msg(self.home, "s", "assistant", "Fertig")
        add_msg(self.home, "s", "user", '[Replying to: "Die Gliederung"]\n\ndanke, passt')
        add_msg(self.home, "s", "user", "normale Notiz")
        events, _, _ = self.src.read_state(self.wm)
        self.assertEqual([e["text"] for e in events], ['[Replying to: "Die Gliederung"]\n\ndanke, passt',
                                                       "normale Notiz"])
        self.assertNotIn("CANARY-", " ".join(self.src.read_session("s")[0]))   # nor what answers them

    def test_messages_the_bot_only_observed_are_not_the_users(self):
        add_session(self.home, "g")
        add_msg(self.home, "g", "user", "CANARY-OTHER sagt jemand in der Gruppe")
        con = sqlite3.connect(os.path.join(self.home, "state.db"))
        con.execute("UPDATE messages SET observed=1")
        con.commit()
        con.close()
        add_msg(self.home, "g", "user", "meine Notiz")
        events, _, _ = self.src.read_state(self.wm)
        self.assertEqual([e["text"] for e in events], ["meine Notiz"])
        self.assertEqual(self.src.read_session("g")[0], ["user: meine Notiz"])


class MemoryAndDirTest(unittest.TestCase):
    def test_memory_off_by_default_and_new_entries_when_opted_in(self):
        home = make_home()
        mp = os.path.join(home, "memories", "MEMORY.md")
        open(mp, "w").write("Alex mag Radtouren\n§\nTeam: blau")
        src = perception.HermesSource(home, memory=True)
        ev, seen = src.read_memory({})
        self.assertEqual(ev, [])
        open(mp, "w").write("Alex mag Radtouren\n§\nTeam: blau\n§\nAbgabe am 3.12.\n§\nTimesheet intern")
        ev, seen = src.read_memory(seen)
        self.assertEqual(len(ev), 1)
        self.assertIn("3.12", ev[0]["digest"])
        self.assertEqual(perception.HermesSource(home).read_memory({"MEMORY.md": []})[0], [])
        self.assertNotIn(os.path.join(home, "memories"), perception.HermesSource(home).watch_paths())

    def test_cron_output_and_jobs_never_named(self):
        src = open(perception.__file__).read().split('"""', 2)[2]
        for needle in ("jobs.json", '"cron", "output"', "cron/output"):
            self.assertNotIn(needle, src)

    def test_dir_new_files_and_forbidden(self):
        d = tempfile.mkdtemp()
        open(os.path.join(d, "a.txt"), "w").write("first")
        ev, seen = perception.read_dir(d, "inbox", "file_added", None, True)
        self.assertEqual(ev, [])
        open(os.path.join(d, "tickets.md"), "w").write("Ticket 42 dringend " + CANARY)
        open(os.path.join(d, "auth.json"), "w").write("{}")
        os.symlink("/etc/hosts", os.path.join(d, "link.txt"))
        ev, seen = perception.read_dir(d, "inbox", "file_added", seen, True)
        self.assertEqual([e["ref"].split(":")[1] for e in ev], ["tickets.md"])
        self.assertNotIn(CANARY, ev[0]["digest"])


class CommitmentTest(unittest.TestCase):
    def test_reminder_rule(self):
        now = time.mktime((2026, 11, 25, 12, 0, 0, 0, 0, -1))
        t, due = perception.commitment_from_text("Erinnere mich am 17.12. um 14 Uhr an den Reifenwechsel", now)
        self.assertEqual(time.localtime(due)[:5], (2026, 12, 17, 14, 0))
        self.assertIsNone(perception.commitment_from_text("Am 17.12. ist der Markt vorbei", now))
        _, due = perception.commitment_from_text("remind me 3.1.", now)
        self.assertEqual(time.localtime(due)[:3], (2027, 1, 3))


if __name__ == "__main__":
    unittest.main()
