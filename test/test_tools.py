"""Read-only tools (gates of plans/B2_tools_on_design.md §7 and reviews/B2_tools_design_review.md): switches, query
filter, context isolation, the one Hermes tool, caps, provider gate, session and inbox reads, diary record.
Model, Hermes and the search provider are fakes; all names and data are invented.
"""
import json
import os
import random
import sqlite3
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path[:0] = [ROOT, os.path.join(ROOT, "plugin"), os.path.join(ROOT, "test")]

from test_e2e import NOON, Model, State, World  # noqa: E402  (sets up the presence package path)
import perception  # noqa: E402
import reads  # noqa: E402
import redact  # noqa: E402
import seedd  # noqa: E402
import will  # noqa: E402
from nerveseed import search  # noqa: E402
from presence import diary  # noqa: E402
from test_perception import add_msg, add_session, make_home, session_end  # noqa: E402

KEY = "sk-ant-" + "api03-CANARYtools0000000000000000"                # fake
HERMES = {"web": {"search_backend": "stubvendor", "keyless_rescue": False}}
OFF = {"read_session": False, "web_search": False, "allow_keyless_metasearch": False}
WEB = {"read_session": True, "web_search": True, "allow_keyless_metasearch": False}
RESULT = {"success": True, "data": {"web": [{"title": "Leitfaden CANARYTITLE", "description": "Text CANARYSNIPPET",
                                             "url": "https://canaryhost.example.org/CANARYURL", "position": 1}]}}


class Planner(Model):
    """A fake model that puts everything its plan call shows it into the query."""

    def complete(self, messages, **kw):
        if messages[0]["content"] != reads.PLAN_SYSTEM:
            return super().complete(messages, **kw)
        facts = json.loads(messages[1]["content"].split("FACTS:\n", 1)[1])
        self.calls.append(("plan", messages[0]["content"], messages[1]["content"]))
        words = " ".join(" ".join(str(v) for v in facts.values()).split()[:12])
        return Model.answer(json.dumps({"search": [words]}))


def _answer(text):
    import types
    return types.SimpleNamespace(text=text, usage=types.SimpleNamespace(
        total_tokens=100, input_tokens=80, output_tokens=20, cost_usd=0.001))


Model.answer = staticmethod(_answer)


class Wire:
    """Stands in for Hermes' tool registry: records every dispatch."""

    def __init__(self, answer=RESULT, fail=None):
        self.calls, self.answer, self.fail = [], answer, fail

    def __call__(self, name, args):
        self.calls.append((name, args))
        if self.fail:
            raise self.fail
        return json.dumps(self.answer)


def searcher(base, conf, wire, hermes=HERMES, keyless=lambda name: False, clock=time.time, state=None,
             version="0.22.0"):
    return search.Searcher(wire, State() if state is None else state, lambda: hermes, base, conf, version,
                           clock=clock, keyless=keyless)


def spool(conf=None, tools=WEB, words=()):
    """A bare base + conf pair for the plugin side."""
    base = tempfile.mkdtemp()
    conf = conf or tempfile.mkdtemp()
    for d in ("tool/req", "tool/resp"):
        os.makedirs(os.path.join(base, d))
    with open(os.path.join(conf, "config.json"), "w") as f:
        json.dump({"tools": tools, "sources": {"work_words": list(words)}}, f)
    return base, conf


def ask(s, query=None, rid="a1", raw=None):
    req = {"id": rid, "query": query} if raw is None else raw
    with open(os.path.join(s.base, "tool", "req", rid + ".json"), "w") as f:
        json.dump(req, f)
    s.poll_once()
    path = os.path.join(s.base, "tool", "resp", rid + ".json")
    if not os.path.exists(path):
        return None
    with open(path) as f:
        out = json.load(f)
    os.unlink(path)
    return out


def diary_text(base):
    d = os.path.join(base, "diary")
    return "".join(open(os.path.join(d, n), encoding="utf-8").read() for n in sorted(os.listdir(d)))


class Flow(unittest.TestCase):
    def world(self, tools, **kw):
        inbox = tempfile.mkdtemp()
        with open(os.path.join(inbox, "notiz.txt"), "w") as f:      # there before the first start: never an event
            f.write("Notizen zum Bericht CANARYFILE")
        cfg = {"tools": tools, "opt_in": {"other_sources": True}, "sources": {"inbox": inbox}}

        def history(home):
            add_msg(home, "s1", "user", "frueher gesagt CANARYHIST", t=2.0)
        w = World(self, config_json=cfg, before=history, model=Planner(), **kw)
        w.host.search.sleep = lambda s: time.sleep(0.005)
        w.wire = Wire()
        w.searcher = searcher(w.base, w.conf, w.wire, clock=lambda: w.t[0])
        return w

    def task(self, w):
        add_msg(w.home, "s1", "assistant", "gute Idee CANARYASSIST", t=w.t[0])
        w.say("Bericht Abgabe bis Freitag?")
        w.step()

    def of(self, w, kind):
        out = []
        for purpose, system, user in w.model.calls:
            this = "report" if purpose == "work" else purpose
            if this == kind:
                out.append((system, user))
        return out

    def test_all_switches_off_behaves_as_without_tools(self):
        w = self.world(OFF)
        self.task(w)
        self.assertEqual([c[0] for c in w.model.calls][:2], ["think", "work"])
        self.assertNotIn("plan", [c[0] for c in w.model.calls])
        system, user = self.of(w, "report")[0]
        self.assertEqual(system, will.WORK_SYSTEM % "German")
        self.assertEqual(sorted(json.loads(user.split("FACTS:\n", 1)[1])), ["events", "item", "note", "task"])
        self.assertEqual((w.files("tool", "req"), w.files("tool", "resp"), w.wire.calls), ([], [], []))
        blob = json.dumps(w.model.calls)
        for canary in ("CANARYFILE", "CANARYHIST", "CANARYASSIST"):
            self.assertNotIn(canary, blob)
        out = ask(w.searcher, "ein ganz normales thema", rid="beef")  # forged by the sandbox side
        self.assertEqual((out["ok"], out["error"], w.wire.calls), (False, "off", []))

    def test_default_is_chat_read_on_and_web_search_off(self):
        tools = seedd.load_config(tempfile.mkdtemp())["tools"]
        self.assertEqual(tools, {"read_session": True, "web_search": False, "allow_keyless_metasearch": False})
        w = self.world(tools)
        self.task(w)
        self.assertNotIn("plan", [c[0] for c in w.model.calls])          # no query can be named: no extra call
        system, user = self.of(w, "report")[0]
        self.assertEqual(system, reads.REPORT_SYSTEM % "German")
        self.assertIn("CANARYASSIST", user)
        self.assertIn("CANARYHIST", user)
        self.assertEqual((w.files("tool", "req"), w.wire.calls), ([], []))

    def test_what_the_reads_return_never_reaches_a_call_that_can_name_a_query(self):
        w = self.world(WEB)
        add_session(w.home, "p1", title="Privat: Abend")
        w.say("CANARYPRIVATE bitte merken", session="p1")
        self.task(w)
        self.assertEqual([c[0] for c in w.model.calls][:3], ["think", "plan", "work"])
        report = self.of(w, "report")[0][1]
        for canary in ("CANARYASSIST", "CANARYHIST", "CANARYFILE", "CANARYTITLE", "CANARYSNIPPET"):
            self.assertIn(canary, report, canary)                       # the reads happened
        self.assertNotIn("CANARYURL", report)                           # the model gets the site name only
        self.assertIn("canaryhost.example.org", report)
        plan = self.of(w, "plan")[0][1]
        self.assertEqual(sorted(json.loads(plan.split("FACTS:\n", 1)[1])), ["item", "task"])
        self.assertEqual(len(w.wire.calls), 1)
        queries = json.dumps([a for _, a in w.wire.calls])
        # later rounds: new events, a second task, composing; nothing read before may show up outside a report call
        for n in range(3):
            w.t[0] += 3600
            w.say("Bericht Abgabe Teil %d?" % n)
            w.step()
        w.courier()
        queries = json.dumps([a for _, a in w.wire.calls])
        outside = json.dumps([(s, u) for p, s, u in w.model.calls if p != "work"])
        for canary in ("CANARYASSIST", "CANARYHIST", "CANARYFILE", "CANARYTITLE", "CANARYSNIPPET", "CANARYURL",
                       "canaryhost", "CANARYPRIVATE"):
            self.assertNotIn(canary, outside, canary)
            self.assertNotIn(canary, queries, canary)
        self.assertNotIn("CANARYPRIVATE", json.dumps(w.model.calls))
        sent = w.sent_text() + json.dumps(w.rows("SELECT text FROM deliveries"))
        self.assertNotIn("canaryhost", sent)
        self.assertNotIn("http", sent)
        work = "".join(open(os.path.join(w.base, "work", n)).read() for n in w.files("work") if n.endswith(".md"))
        self.assertIn("Sources (web search, not checked):", work)
        self.assertIn("https://canaryhost.example.org/CANARYURL", work)

    def test_diary_holds_exactly_what_the_provider_received(self):
        w = self.world(WEB)
        self.task(w)
        for n in range(2):
            w.t[0] += 3600
            w.say("Angebot Vergleich %d bis Montag?" % n)
            w.step()
        received = [a["query"] for _, a in w.wire.calls]
        self.assertGreaterEqual(len(received), 1)
        lines = [line.split("web search: ", 1)[1].rsplit(" · #", 1)[0].split(" (#")[0]
                 for line in diary_text(w.base).splitlines() if "web search: " in line]
        for q in received:
            self.assertTrue(any(line.startswith(q) for line in lines), (q, lines))
        self.assertEqual(len(lines), len(received))
        with open(os.path.join(w.conf, "search_log.txt")) as f:
            self.assertEqual([line.rstrip("\n").split("\t", 1)[1] for line in f], received)

    def test_a_session_found_private_while_reading_drops_the_task_before_any_search(self):
        w = self.world(WEB)
        w.say("Bericht Abgabe bis Freitag?")
        real = w.host.perceive

        def perceive_then_title_turns():                  # the title changes between perception and the work step
            n = real()
            con = sqlite3.connect(os.path.join(w.home, "state.db"))
            con.execute("UPDATE sessions SET title='Privat: CANARYLATE' WHERE id='s1'")
            con.commit()
            con.close()
            return n
        w.host.perceive = perceive_then_title_turns
        w.step()
        self.assertEqual([c[0] for c in w.model.calls if c[0] != "think"], [])
        self.assertEqual((w.wire.calls, w.files("work")), ([], []))
        self.assertEqual(w.rows("SELECT * FROM events WHERE ref LIKE 'default:s1:%'"), [])
        self.assertEqual(w.host.store.get("wm:state")["excluded"], {"s1": "private"})
        self.assertNotIn("CANARYLATE", json.dumps(w.model.calls))

    def test_one_work_call_left_means_no_plan_and_no_search(self):
        w = self.world(WEB)
        w.host.will.caps["work"] = 1
        self.task(w)
        self.assertEqual([c[0] for c in w.model.calls if c[0] in ("plan", "work")], ["work"])
        self.assertEqual(w.wire.calls, [])


class Config(unittest.TestCase):
    def load(self, body):
        conf = tempfile.mkdtemp()
        with open(os.path.join(conf, "config.json"), "w") as f:
            json.dump(body, f)
        return seedd.load_config(conf)

    def test_tools_are_booleans_and_unknown_keys_are_refused(self):
        for body in ({"tools": {"web_search": "true"}}, {"tools": {"read_session": 1}},
                     {"tools": {"web_fetch": True}}, {"opt_in": {"web_search": True}}):
            with self.assertRaises(seedd.ConfigError, msg=body):
                self.load(body)
        self.assertTrue(self.load({"tools": {"web_search": True}})["tools"]["read_session"])

    def test_inbox_inside_the_own_folder_is_ignored(self):
        base = tempfile.mkdtemp()
        cfg = self.load({"opt_in": {"other_sources": True}, "sources": {"inbox": os.path.join(base, "work")}})
        cfg["hermes_home"] = make_home()
        self.assertIsNone(seedd.Host(base, tempfile.mkdtemp(), cfg).inbox)

    def test_doctor_says_why_web_search_is_refused(self):
        conf = tempfile.mkdtemp()
        base, conf = spool(conf)
        s = searcher(base, conf, Wire(), hermes={"web": {"search_backend": "stubvendor"}})
        s.publish()
        found = [(ok, what) for ok, what in seedd.doctor(base, conf) if what.startswith("web search")]
        self.assertEqual(found[0][0], False)
        self.assertIn("keyless_rescue", found[0][1])
        searcher(base, conf, Wire()).publish()
        self.assertIn((True, "web search ready"), seedd.doctor(base, conf))


class Filter(unittest.TestCase):
    REFUSED = (KEY, "ghp_" + "a1" * 15, "schreib an alex\x40firma.example", "Konto DE89 3704 0044 0532 0130 00",
               "ruf 0511 12345678 an", "nummer 123456", "a" * 25 + " thema", "abc123def456ghi thema",
               "https://boese.example/x", "boese.example thema", "www.x thema", "pfad /etc/passwd lesen",
               "zeile eins\nzeile zwei", "mit\ttab", "unsicht​bar thema", "gedreht‮thema",
               "ａｂｃ vollbreit", "frage: antwort", "a=b setzen", "x_y wert", "basic understanding",
               "Acme Preise heute", "ac-me preise", "Gehaltsabrechnung Vorlage", "private Termine", "Therapie Kosten",
               "eins zwei drei vier fuenf sechs sieben acht neun zehn elf zwoelf dreizehn", "ab", "", " fuehrend",
               "doppelt  leer", "zahl 1234 und 56789")

    def test_canaries_are_refused(self):
        words = [r"\bacme\b"]
        for q in self.REFUSED:
            self.assertIsNotNone(search.check_query(q, words), repr(q))
        for q in (None, 7, ["a"], "wort " * 40):
            self.assertIsNotNone(search.check_query(q, words), repr(q))
        self.assertEqual(search.check_query("thema", ["("]), "word list")
        for q in ("Python 3.12 neue Funktionen", "Fahrrad Reifen wechseln Anleitung", "Förderung Solar Niedersachsen",
                  "what's new in SQLite 2026", "C++ ranges tutorial"):
            self.assertIsNone(search.check_query(q, words), q)

    def test_whatever_passes_satisfies_the_grammar_and_is_verbatim_in_the_diary(self):
        rng = random.Random(7)
        pieces = list("abcdefghijklmnopqrstuvwxyzäöüßABCXYZ0123456789 -.,'?+") * 4 + list("@/\\=_:\"|<>()[]{}#\n\t") \
            + ["​", "‮", "é", "ａ", "²", "www", "media", "basic ", "bearer ", "de", "sk-", "..", "  "]
        passed = 0
        for _ in range(60_000):
            q = "".join(rng.choice(pieces) for _ in range(rng.randint(1, 40)))
            if search.check_query(q) is not None:
                continue
            passed += 1
            self.assertTrue(3 <= len(q) <= 120 and len(q.split(" ")) <= 12, q)
            self.assertTrue(all(c.isalnum() or c == " " or c in "-.,'?+" for c in q), q)
            self.assertLessEqual(sum(c.isdigit() for c in q), 8, q)
            if redact.redact(q) == q:                       # reads.py sends nothing the diary would change
                line = diary.diary_entry({"ts": NOON, "verb": "did", "text": "web search: %s" % q}, "de",
                                         redact.redact)
                self.assertIn("web search: %s" % q, line)
        self.assertGreater(passed, 500)

    def test_word_lists_equal_the_perception_filter(self):
        self.assertEqual((search.PRIVATE_WORDS, search.WORK_WORDS), (perception.PRIVATE_WORDS, perception.WORK_WORDS))


class Relay(unittest.TestCase):
    def test_only_web_search_with_the_query_and_limit(self):
        base, conf = spool()
        wire = Wire()
        out = ask(searcher(base, conf, wire), "reifen wechseln anleitung")
        self.assertEqual(wire.calls, [("web_search", {"query": "reifen wechseln anleitung", "limit": 5})])
        self.assertTrue(out["ok"])
        self.assertEqual(sorted(out["results"][0]), ["description", "title", "url"])

    def test_results_are_cut_and_cleaned(self):
        base, conf = spool()
        hit = {"title": "t\x07‮" + "x" * 500, "url": "javascript:alert(1)", "description": "d" * 900, "extra": 1}
        out = ask(searcher(base, conf, Wire({"success": True, "data": {"web": [hit] * 9}})), "ein thema")
        self.assertEqual(len(out["results"]), 5)
        row = out["results"][0]
        self.assertEqual((len(row["title"]), len(row["description"]), row["url"]), (150, 300, ""))
        self.assertNotIn("\x07", row["title"])
        self.assertNotIn("‮", row["title"])

    def test_errors_carry_a_class_name_only(self):
        base, conf = spool()
        for wire, name in ((Wire(fail=RuntimeError("echo reifen thema")), "RuntimeError"),
                           (Wire({"success": False, "error": "echo reifen thema"}), "ValueError")):
            out = ask(searcher(base, conf, wire), "reifen thema")
            self.assertEqual((out["ok"], out["error"], out["results"]), (False, name, []))

    def test_other_fields_and_ids_are_refused_and_the_second_sets_stop(self):
        base, conf = spool()
        wire = Wire()
        s = searcher(base, conf, wire)
        out = ask(s, raw={"id": "a1", "query": "ein thema", "tool": "terminal"})
        self.assertEqual(out["error"], "refused: shape")
        self.assertFalse(os.path.exists(os.path.join(base, "STOP")))
        ask(s, raw={"id": "other", "query": "ein thema"}, rid="a2")
        self.assertTrue(os.path.exists(os.path.join(base, "STOP")))
        self.assertEqual(ask(s, "ein thema", rid="a3")["error"], "stop")
        self.assertEqual(wire.calls, [])

    def test_links_pipes_and_big_files_are_not_requests(self):
        base, conf = spool()
        wire = Wire()
        s = searcher(base, conf, wire)
        target = os.path.join(base, "elsewhere")
        with open(target, "w") as f:
            json.dump({"id": "a1", "query": "ein thema"}, f)
        req = os.path.join(base, "tool", "req")
        os.symlink(target, os.path.join(req, "a1.json"))
        os.mkfifo(os.path.join(req, "a2.json"))
        with open(os.path.join(req, "a3.json"), "w") as f:
            f.write(json.dumps({"id": "a3", "query": "x" * 5000}))
        os.link(target, os.path.join(req, "a4.json"))
        s.poll_once()
        self.assertEqual(wire.calls, [])
        self.assertEqual(os.listdir(req), [])
        self.assertTrue(os.path.exists(target))

    def test_daily_cap_holds_against_a_flood_and_is_booked_before_the_call(self):
        base, conf = spool()
        state, wire = State(), Wire(fail=OSError())
        s = searcher(base, conf, wire, state=state)
        errors = [ask(s, "thema nummer %d" % n, rid="%x" % (n + 1))["error"] for n in range(14)]
        self.assertEqual((len(wire.calls), errors.count("cap"), state["search_ledger"]["n"]), (10, 4, 10))
        fresh = searcher(base, conf, wire, state=state, clock=lambda: time.time() + 86400)
        ask(fresh, "neuer tag", rid="ff")
        self.assertEqual(len(wire.calls), 11)

    def test_three_filter_refusals_in_an_hour_set_stop(self):
        base, conf = spool(words=[r"\bacme\b"])
        wire = Wire()
        s = searcher(base, conf, wire)
        for n, q in enumerate(("acme preise", "a@b thema", "https://x.example")):
            self.assertTrue(ask(s, q, rid="a%d" % n)["error"].startswith("refused: "))
        self.assertTrue(os.path.exists(os.path.join(base, "STOP")))
        self.assertEqual(wire.calls, [])

    def test_provider_gate_refuses_before_dispatch(self):
        yes = lambda name: True  # noqa: E731
        cases = [
            ({}, "no web search provider"),
            ({"web": {"search_backend": "stubvendor"}}, "keyless_rescue"),
            ({"web": {"backend": "stubvendor", "keyless_rescue": "false"}}, "keyless_rescue"),
            ({"web": {"search_backend": "ddgs", "keyless_rescue": False}}, "ddgs"),
            ({"web": {"search_backend": "nous", "keyless_rescue": False}}, "second provider"),
            ({"web": {"backend": "exa", "use_gateway": True, "keyless_rescue": False}}, "second provider"),
            ({"web": {"search_backend": "exa", "keyless_rescue": False}}, "no key"),
            (dict(HERMES, agent={"disabled_toolsets": ["web"]}), "disabled"),
        ]
        for n, (hermes, why) in enumerate(cases):
            base, conf = spool()
            wire = Wire()
            out = ask(searcher(base, conf, wire, hermes=hermes, keyless=yes), "ein thema")
            self.assertIn(why, out["error"], hermes)
            self.assertTrue(out["error"].startswith("provider: "))
            self.assertEqual(wire.calls, [], hermes)
        self.assertIsNone(search.provider_problem({"web": {"backend": "stubvendor", "keyless_fallback": False}}, False))
        self.assertIsNone(search.provider_problem({"web": {"search_backend": "exa", "keyless_rescue": False}}, False,
                                                  keyless=lambda name: False))

    def gate(self, web, env=None):
        """rc12b (critic3 N4 §17): the gate with Hermes' key lookup stood in by its 0.22.0 predicates (firecrawl
        provider.py:94-108, :339: no key = ring or anonymous cloud; tavily provider.py:79-85; keyless_mcp.py:133)."""
        env = env or {}
        mods = {n: types.ModuleType(n) for n in ("plugins", "plugins.web", "plugins.web._common")}
        mods["plugins.web._common"].provider_env = lambda k: env.get(k, "")
        mods["plugins.web._common"].use_keyless = lambda name, key: not key
        base, conf = spool()
        wire = Wire()
        with mock.patch.dict(sys.modules, mods):
            out = ask(searcher(base, conf, wire, hermes={"web": dict(web, keyless_rescue=False)},
                               keyless=search.ring_keyless), "ein thema")
        return out, wire.calls

    def assert_refused(self, web, why, env=None):
        out, calls = self.gate(web, env)
        self.assertTrue(out["error"].startswith("provider: ") and why in out["error"], (web, out))
        self.assertEqual(calls, [], web)

    def test_firecrawl_search_pin_with_a_shared_nous_selection_needs_a_key(self):   # eng3's finding
        self.assert_refused({"search_backend": "firecrawl", "backend": "nous"}, "no key")
        self.assertEqual(len(self.gate({"search_backend": "firecrawl", "backend": "nous"},
                                       {"FIRECRAWL_API_KEY": "k"})[1]), 1)

    def test_firecrawl_without_a_key_is_refused_also_with_an_own_url(self):         # anonymous cloud / ring
        self.assert_refused({"backend": "firecrawl"}, "no key")
        self.assert_refused({"search_backend": "firecrawl"}, "no key", {"FIRECRAWL_API_URL": "http://localhost:3002"})

    def test_tavily_without_a_key_is_refused(self):                                 # tavily's keyless tier
        self.assert_refused({"search_backend": "tavily"}, "no key")
        self.assertEqual(len(self.gate({"search_backend": "tavily"}, {"TAVILY_API_KEY": "k"})[1]), 1)

    def test_searxng_needs_the_metasearch_opt_in(self):                             # several engines
        self.assert_refused({"search_backend": "searxng"}, "several search engines", {"SEARXNG_URL": "http://x"})

    def test_keyless_opt_in_and_a_check_that_fails(self):
        base, conf = spool(tools=dict(WEB, allow_keyless_metasearch=True))
        wire = Wire()
        self.assertTrue(ask(searcher(base, conf, wire, hermes={}), "ein thema")["ok"])
        off = {"agent": {"disabled_toolsets": ["web"]}}
        self.assertIn("disabled", ask(searcher(base, conf, wire, hermes=off), "ein thema", rid="a2")["error"])

        def broken(name):
            raise ImportError(name)
        base, conf = spool()
        hermes = {"web": {"search_backend": "exa", "keyless_rescue": False}}
        out = ask(searcher(base, conf, wire, hermes=hermes, keyless=broken), "ein thema")
        self.assertIn("cannot check", out["error"])
        self.assertEqual(len(wire.calls), 1)

    def test_other_hermes_versions_get_no_search(self):
        for version in ("0.23.4", "1.0.0", "", None):
            base, conf = spool()
            wire = Wire()
            out = ask(searcher(base, conf, wire, version=version or ""), "ein thema")
            self.assertIn("Hermes 0.22 only", out["error"], version)
            self.assertEqual(wire.calls, [])

    def test_a_search_that_hangs_times_out(self):
        base, conf = spool()
        old, search.TIMEOUT_S = search.TIMEOUT_S, 0.05
        self.addCleanup(setattr, search, "TIMEOUT_S", old)
        out = ask(searcher(base, conf, lambda name, args: time.sleep(1)), "ein thema")
        self.assertEqual(out["error"], "TimeoutError")


class ReadSession(unittest.TestCase):
    def setUp(self):
        self.home = make_home()
        self.src = perception.HermesSource(self.home)

    def add(self, sid, *msgs, **session):
        add_session(self.home, sid, **session)
        for role, text in msgs:
            add_msg(self.home, sid, role, text)

    def test_user_and_assistant_rows_redacted_older_ones_too(self):
        self.add("s", ("user", "alt eins " + KEY), ("tool", "CANARYTOOL"), ("system", "CANARYSYS"),
                 ("assistant", "an alex\x40firma.example geschickt"))
        lines, category = self.src.read_session("s")
        self.assertEqual((category, len(lines)), ("ok", 2))
        self.assertTrue(lines[0].startswith("user: alt eins ") and lines[1].startswith("assistant: "))
        blob = " ".join(lines)
        for needle in (KEY, "alex\x40firma", "CANARYTOOL", "CANARYSYS"):
            self.assertNotIn(needle, blob)

    def test_a_matching_message_goes_with_what_it_answers_and_the_next_half_hour(self):
        add_session(self.home, "m")
        for role, text, at in (("user", "eins", 100), ("assistant", "gern", 101), ("user", "CANARY-Q", 200),
                               ("assistant", "das ist privat CANARY-A", 201), ("user", "CANARY-FOLLOW", 900),
                               ("user", "drei", 201 + 1801), ("user", "Timesheet CANARY-W", 9000),
                               ("user", "CANARY-W2", 9100)):
            add_msg(self.home, "m", role, text, t=float(at))
        lines, category = self.src.read_session("m")
        self.assertEqual((lines, category), (["user: eins", "assistant: gern", "user: drei"], "ok"))

    def test_private_work_cron_and_foreign_sessions_give_nothing(self):
        self.add("p", ("user", "CANARY"), title="Privat: Abend")
        self.add("w", ("user", "CANARY"), title="Service-Desk")
        self.add("c", ("user", "[Cron delivery: Beispiel]\nCANARY"), ("assistant", "CANARY"), ("user", "CANARY"))
        self.add("done", ("user", "CANARY"))
        session_end(self.home, "done", "cron_complete")
        self.add("other", ("user", "CANARY"), source="cron")
        self.add("prof", ("user", "CANARY"), profile="x")
        self.src.exclude_profiles = {"x"}
        got = {sid: self.src.read_session(sid) for sid in ("p", "w", "c", "done", "other", "prof", "missing")}
        self.assertEqual({s: lines for s, (lines, _) in got.items()}, {s: [] for s in got})
        self.assertEqual((got["p"][1], got["w"][1], got["c"][1]), ("private", "work", "ok"))
        self.assertEqual(self.src.read_session("anything", {"anything": "work"}), ([], "work"))

    def test_cron_delivery_and_its_answers_stay_out(self):
        self.add("s", ("user", "normal eins"), ("user", "[Cron delivery: Beispiel]\nCANARY-A"),
                 ("assistant", "CANARY-B"), ("user", "weiter geht es"),
                 ("assistant", "[Cron delivery: Beispiel]\nCANARY-C"), ("user", "CANARY-D"),
                 ("assistant", "CANARY-E"))
        lines, _ = self.src.read_session("s")
        self.assertEqual(lines, ["user: normal eins", "user: weiter geht es"])

    def test_limits_cloud_switch_and_read_only(self):
        self.add("s", *[("user", "nachricht %02d %s" % (n, "x" * 400)) for n in range(60)])
        path = os.path.join(self.home, "state.db")
        before = open(path, "rb").read()
        lines, _ = self.src.read_session("s")
        self.assertLessEqual(sum(map(len, lines)), 6000)
        self.assertIn("nachricht 59", lines[-1])
        self.assertLessEqual(len(self.src.read_session("s", chars=100_000)[0]), 30)
        self.assertEqual(perception.HermesSource(self.home, cloud_ok=False).read_session("s"), ([], "ok"))
        self.assertEqual(open(path, "rb").read(), before)


class Files(unittest.TestCase):
    def reader(self, inbox, cloud_ok=True):
        src = perception.HermesSource(make_home(), cloud_ok=cloud_ok)
        return reads.Reads(src, None, inbox, None, lambda a: False)

    def test_newest_plain_files_only(self):
        d, outside = tempfile.mkdtemp(), tempfile.mkdtemp()
        with open(os.path.join(outside, "geheim"), "w") as f:
            f.write("CANARY-OUT")
        for n, (name, text) in enumerate((("alt.txt", "CANARY-OLD"), ("eins.txt", "eins " + KEY),
                                          ("zwei.txt", "zwei"), ("drei.txt", "drei " + "y" * 3000),
                                          ("priv.txt", "sehr privat CANARY-P"), ("auth.json", "CANARY-AUTH"),
                                          (".versteckt", "CANARY-DOT"))):
            p = os.path.join(d, name)
            with open(p, "w") as f:
                f.write(text)
            os.utime(p, (1000 + n, 1000 + n))
        os.symlink(os.path.join(outside, "geheim"), os.path.join(d, "link.txt"))
        os.link(os.path.join(outside, "geheim"), os.path.join(d, "hart.txt"))
        out = self.reader(d)._files()
        self.assertEqual([f["file"] for f in out], ["drei.txt", "zwei.txt"])   # of the 3 newest, the private one goes
        blob = json.dumps(out)
        self.assertNotIn("CANARY", blob)
        self.assertLessEqual(max(len(f["text"]) for f in out), reads.FILE_CHARS)
        self.assertEqual(self.reader(d, cloud_ok=False)._files(), [])
        self.assertEqual(self.reader(None)._files(), [])
        self.assertEqual(self.reader(os.path.join(d, "fehlt"))._files(), [])

    def test_all_results_stay_under_the_cap(self):
        r = self.reader(None)
        r.may = lambda a: True
        r._chat = lambda item: ["user: " + "a" * 1400] * 4
        r._files = lambda: [{"file": "f", "text": "b" * 800}] * 3
        r._web = lambda q, log: ([{"query": "q", "results": [{"title": "t" * 150, "site": "s" * 80,
                                                               "snippet": "c" * 300}] * 5}] * 2, [])
        results, _ = r.gather({}, lambda: [], None)
        self.assertLessEqual(len(json.dumps(results, ensure_ascii=False)), reads.RESULT_CHARS)


if __name__ == "__main__":
    unittest.main()
