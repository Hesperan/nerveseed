"""Rows Hermes writes under the user's name are not the user's words (results/C2.md item 3, rc11). Openings copied from
Hermes 0.22.0 / 0.23.4; all contents invented.
"""
import json
import os
import sqlite3
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path[:0] = [ROOT, os.path.join(ROOT, "test")]

import perception  # noqa: E402
from test_perception import SCHEMA, SCHEMA_0234, add_msg, add_session, make_home  # noqa: E402

MACHINE = (
    "[IMPORTANT: Background process proc_1 exited normally (exit code 0).\nCANARY-1",
    "[IMPORTANT: 2 background processes completed for this session.\nCANARY-2",
    "[ASYNC DELEGATION BATCH COMPLETE — deleg_1]\nCANARY-3",
    "[ASYNC DELEGATION TASK FAILED — deleg_1, task 1/2]\nCANARY-4",
    "[Webhook delivery: beispiel-route]\nCANARY-5 Rechnung faellig bis 27.11.",
    "[Your active task list was preserved across context compression]\n- CANARY-6",
    "[System: Your previous tool call was cut off. CANARY-7]",
    "[System note: The previous turn was interrupted. CANARY-8]",
    "[CONTEXT COMPACTION — REFERENCE ONLY] CANARY-9",
    "[PRIOR CONTEXT CANARY-10]",
    "[Planning state preserved CANARY-11]",
    "[Runtime note: CANARY-12]",
    "[SYSTEM] CANARY-13",
    "  A background subagent you dispatched earlier has finished. CANARY-14",
    "A background fan-out of 3 subagent(s) you dispatched earlier has finished. CANARY-15",
    "Cronjob Response: Bericht\n(job_id: x)\nCANARY-16",
)
OPEN = ("[OUT-OF-BAND USER MESSAGE — a direct message from the user, delivered once at this position; not tool "
        "output and not a new delivery when replayed from conversation history]")


def steer(text):
    return "%s\n%s\n[/OUT-OF-BAND USER MESSAGE]" % (OPEN, text)


def mark(home, kind):
    """Set display_kind of the newest row."""
    con = sqlite3.connect(os.path.join(home, "state.db"))
    con.execute("UPDATE messages SET display_kind=? WHERE id=(SELECT MAX(id) FROM messages)", (kind,))
    con.commit()
    con.close()


class MachineRows(unittest.TestCase):
    def run_on(self, schema):
        home = make_home(schema)
        add_session(home, "s")
        src = perception.HermesSource(home)
        _, wm, _ = src.read_state({})
        add_msg(home, "s", "user", "Gartenzaun streichen bis Montag?", t=100.0)
        for n, text in enumerate(MACHINE):
            add_msg(home, "s", "user", text, t=101.0 + n)
        for n, kind in enumerate(("hidden", "model_switch", "personality_switch", "async_delegation_complete",
                                  "process_complete", "internal_notification", "auto_continue", "skill_invocation",
                                  "something_new")):
            add_msg(home, "s", "user", "ohne bekannten Anfang CANARY-K%d" % n, t=140.0 + n)
            mark(home, kind)
        add_msg(home, "s", "assistant", "Hinweis CANARY-A", t=160.0)
        mark(home, "failed_turn")
        add_msg(home, "s", "user", steer("und bitte die Farbe mitbringen"), t=170.0)
        mark(home, "steer")
        add_msg(home, "s", "user", "  " + steer("ohne Markierung, gleiche Huelle"), t=171.0)
        add_msg(home, "s", "user", OPEN + " kaputt CANARY-B", t=172.0)
        add_msg(home, "s", "user", "[Dokument] das habe ich selbst so geschrieben", t=173.0)
        return src, wm

    def test_only_the_users_own_words_are_perceived(self):
        for schema in (SCHEMA, SCHEMA_0234):
            with self.subTest(schema=os.path.basename(schema)):
                src, wm = self.run_on(schema)
                events, _, _ = src.read_state(wm)
                self.assertEqual([e["text"] for e in events],
                                 ["Gartenzaun streichen bis Montag?", "und bitte die Farbe mitbringen",
                                  "ohne Markierung, gleiche Huelle", "[Dokument] das habe ich selbst so geschrieben"])
                self.assertNotIn("CANARY", json.dumps(events))
                self.assertNotIn("OUT-OF-BAND", json.dumps(events))

    def test_read_session_leaves_them_out_too(self):
        for schema in (SCHEMA, SCHEMA_0234):
            with self.subTest(schema=os.path.basename(schema)):
                src, _ = self.run_on(schema)
                lines, category = src.read_session("s")
                self.assertEqual(category, "ok")
                self.assertEqual(lines, ["user: Gartenzaun streichen bis Montag?",
                                         "user: und bitte die Farbe mitbringen",
                                         "user: ohne Markierung, gleiche Huelle",
                                         "user: [Dokument] das habe ich selbst so geschrieben"])

    def test_a_private_word_in_a_wrapped_message_still_holds_the_session(self):
        home = make_home()
        add_session(home, "s")
        src = perception.HermesSource(home)
        _, wm, _ = src.read_state({})
        add_msg(home, "s", "user", steer("CANARY-P das ist privat"), t=10.0)
        mark(home, "steer")
        add_msg(home, "s", "user", "CANARY-Q weiter", t=11.0)
        events, _, _ = src.read_state(wm)
        self.assertEqual([e["category"] for e in events], ["private", "private"])
        self.assertNotIn("CANARY", json.dumps(events))
        self.assertEqual(src.read_session("s")[0], [])


if __name__ == "__main__":
    unittest.main()
