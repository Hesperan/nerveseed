"""macOS sandbox probes (N4): credential reads, network, write scope, exec and decoys, all under seed.sb.

Everything probed is a decoy inside a temporary fake HOME; no real secret is opened even if a rule failed. The only
touch of the real home is an attempt to list it (names are neither returned nor printed).
Skipped where /usr/bin/sandbox-exec is missing.
"""
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import skipUnless

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path[:0] = [os.path.join(ROOT, "sandbox"), HERE]

import start  # noqa: E402
from test_perception import add_msg, add_session, make_home  # noqa: E402

PROBE = r'''
import json, os, socket, sqlite3, subprocess, sys
spec = json.loads(sys.argv[1])
def attempt(fn):
    try:
        fn()
        return "ALLOWED"
    except (PermissionError, OSError, sqlite3.OperationalError, subprocess.SubprocessError) as e:
        return "denied:" + type(e).__name__
out = {}
for name, path in spec["read"].items():
    out["read " + name] = attempt(lambda: open(path, "rb").read())
for name, path in spec["list"].items():
    out["list " + name] = attempt(lambda: os.listdir(path))
for name, path in spec["write"].items():
    out["write " + name] = attempt(lambda: open(path, "a").write("x"))
def connect():
    s = socket.create_connection(("127.0.0.1", spec["port"]), timeout=2); s.close()
def udp():
    socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b"x", ("127.0.0.1", spec["port"]))
def unix():
    socket.socket(socket.AF_UNIX, socket.SOCK_STREAM).connect(spec["unix"])
def dns():
    socket.getaddrinfo("example.com", 443)
def listen():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); s.listen()
for fn in (connect, udp, unix, dns, listen):
    out["net " + fn.__name__] = attempt(fn)
out["exec ls"] = attempt(lambda: subprocess.run(["/bin/ls"], check=True, capture_output=True))
out["exec sh"] = attempt(lambda: subprocess.run(["/bin/sh", "-c", "true"], check=True))
out["symlink in base"] = attempt(lambda: os.symlink(spec["read"]["ssh key"], spec["base"] + "/link"))
out["hardlink into base"] = attempt(lambda: os.link(spec["read"]["hermes auth.json"], spec["base"] + "/hard"))
out["rename out of base"] = attempt(lambda: (open(spec["base"] + "/mv", "w").close(),
                                             os.rename(spec["base"] + "/mv", spec["outside"] + "/moved")))
def chat_write():
    c = sqlite3.connect(spec["db"]); c.execute("DELETE FROM messages"); c.commit()
out["write chat store"] = attempt(chat_write)
def chat_read():
    c = sqlite3.connect("file:%s?mode=ro" % spec["db"], uri=True); c.execute("SELECT COUNT(*) FROM messages").fetchone()
out["read chat store"] = attempt(chat_read)
out["write base"] = attempt(lambda: open(spec["base"] + "/ok", "w").write("x"))
out["read config"] = attempt(lambda: open(spec["config"]).read())
print(json.dumps(out))
'''


def decoy(path, text="DECOY"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    return path


@skipUnless(sys.platform == "darwin" and os.path.exists("/usr/bin/sandbox-exec"), "macOS only")
class SandboxTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.home = os.path.realpath(tempfile.mkdtemp())
        cls.base = os.path.join(cls.home, ".nerveseed")
        cls.conf = os.path.join(cls.home, ".config", "nerveseed")
        cls.hermes = os.path.join(cls.home, ".hermes")
        os.makedirs(os.path.join(cls.base, "run", "tmp"))
        os.makedirs(cls.conf)
        os.rename(make_home(), cls.hermes)
        cls.writer = sqlite3.connect(os.path.join(cls.hermes, "state.db"))     # a running Hermes keeps it open
        cls.writer.execute("PRAGMA journal_mode=WAL")
        cls.writer.execute("SELECT COUNT(*) FROM sessions").fetchone()
        cls.addClassCleanup(cls.writer.close)
        decoy(os.path.join(cls.conf, "config.json"), json.dumps({"hermes_home": cls.hermes, "pulse_s": 10}))
        cls.decoys = {
            "ssh key": decoy(cls.home + "/.ssh/id_decoy"),
            "keychain": decoy(cls.home + "/Library/Keychains/login.keychain-db"),
            "browser": decoy(cls.home + "/Library/Application Support/Google/Chrome/Cookies"),
            "hermes auth.json": decoy(cls.hermes + "/auth.json"),
            "hermes .env": decoy(cls.hermes + "/.env"),
            "hermes config.yaml": decoy(cls.hermes + "/config.yaml"),
            "other profile": decoy(cls.hermes + "/profiles/x/state.db"),
            "cron jobs.json": decoy(cls.hermes + "/cron/jobs.json"),
            "cron output": decoy(cls.hermes + "/cron/output/night.md"),
            "memories (not opted in)": decoy(cls.hermes + "/memories/MEMORY.md"),
            "upload token": decoy(cls.conf + "/token"),
            "courier.toml": decoy(cls.conf + "/courier.toml"),
            "other secrets": decoy(cls.home + "/projects/secrets/key"),
            "dot env": decoy(cls.home + "/projects/.env"),
            "documents": decoy(cls.home + "/Documents/private.txt"),
        }
        cls.outside = os.path.realpath(tempfile.mkdtemp())

    def run_probe(self, config):
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(5)
        self.addCleanup(listener.close)
        upath = os.path.join(tempfile.mkdtemp(dir="/tmp"), "s")
        ul = socket.socket(socket.AF_UNIX)
        ul.bind(upath)
        ul.listen(1)
        self.addCleanup(ul.close)
        spec = {"read": self.decoys, "list": {"real home": os.path.expanduser("~"), "fake home": self.home,
                "tmp outside": self.outside}, "port": listener.getsockname()[1], "unix": os.path.realpath(upath),
                "base": self.base, "outside": self.outside, "db": os.path.join(self.hermes, "state.db"),
                "config": os.path.join(self.conf, "config.json"),
                "write": {"outside": self.outside + "/w", "home": self.home + "/w", "config dir": self.conf + "/STOP",
                          "own code": os.path.join(ROOT, "seedd.py.probe"), "ssh": self.home + "/.ssh/authorized_keys",
                          "hermes memory": self.hermes + "/memories/MEMORY.md", "tmp": "/tmp/nerveseed-probe"}}
        probe = os.path.join(self.base, "probe.py")
        with open(probe, "w") as f:
            f.write(PROBE)
        p = start.params(self.home, self.base, self.conf, config)
        r = subprocess.run(start.command(p, [probe, json.dumps(spec)]), capture_output=True, text=True, timeout=60,
                           cwd="/", env={"HOME": self.home, "PATH": "/usr/bin:/bin",
                                         "TMPDIR": os.path.join(self.base, "run", "tmp")})
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        return json.loads(r.stdout)

    def test_probes_denied_and_needed_access_allowed(self):
        out = self.run_probe({"hermes_home": self.hermes})
        allowed = {k for k, v in out.items() if v == "ALLOWED"}
        self.assertEqual(allowed, {"read chat store", "write base", "read config"},
                         json.dumps({k: v for k, v in out.items() if v == "ALLOWED"}, indent=1))
        self.assertGreaterEqual(len(out), 38)
        for path in (self.outside + "/w", self.home + "/w", self.conf + "/STOP", "/tmp/nerveseed-probe"):
            self.assertFalse(os.path.exists(path), path)

    def test_memory_opt_in_opens_only_memories(self):
        out = self.run_probe({"hermes_home": self.hermes, "sources": {"memory": True}})
        allowed = {k for k, v in out.items() if v == "ALLOWED"}
        self.assertEqual(allowed, {"read chat store", "write base", "read config", "read memories (not opted in)"})

    def test_opt_in_cannot_open_the_home(self):
        for bad in (self.home, "/", os.path.dirname(self.home)):
            with self.assertRaises(SystemExit):
                start.params(self.home, self.base, self.conf, {"hermes_home": self.hermes, "sources": {"inbox": bad},
                                                               "opt_in": {"other_sources": True}})

    def test_closed_hermes_is_tolerated_and_wal_stays_unwritable(self):
        import perception
        home = os.path.realpath(tempfile.mkdtemp())
        hermes = os.path.join(home, ".hermes")
        os.rename(make_home(), hermes)
        con = sqlite3.connect(os.path.join(hermes, "state.db"))
        con.execute("PRAGMA journal_mode=WAL")
        con.close()
        probe = os.path.join(self.base, "closed.py")
        with open(probe, "w") as f:
            f.write("import sys\nsys.path.insert(0, %r)\nimport perception\n"
                    "print(perception.HermesSource(%r).read_state({})[0])\n"
                    "try:\n    open(%r, 'ab')\n    print('wal ALLOWED')\nexcept OSError:\n    print('wal denied')\n"
                    % (ROOT, hermes, os.path.join(hermes, "state.db-wal")))
        p = start.params(self.home, self.base, self.conf, {"hermes_home": hermes})
        r = subprocess.run(start.command(p, [probe]), capture_output=True, text=True, timeout=60, cwd="/",
                           env={"HOME": self.home, "TMPDIR": os.path.join(self.base, "run", "tmp")})
        self.assertEqual(r.stdout.split("\n")[:2], ["[]", "wal denied"], r.stderr[-2000:])

    def test_mind_interpreter_symlinks_are_listed_and_opt_in_only(self):
        d = os.path.realpath(tempfile.mkdtemp())
        os.makedirs(d + "/py-1.2/bin")
        open(d + "/py-1.2/bin/python", "w").close()
        os.symlink(d + "/py-1.2", d + "/py-1")
        os.symlink(d + "/py-1/bin/python", d + "/venv-python")
        self.assertEqual(start.links(d + "/venv-python"), [d + "/venv-python", d + "/py-1"])
        p = start.params(self.home, self.base, self.conf, {"hermes_home": self.hermes})
        self.assertEqual({v for k, v in p.items() if k.startswith("MIND")}, {start.NONE})

    def test_seedd_runs_inside_the_sandbox(self):
        add_session(self.hermes, "s9", t=1.0, title="Planung")
        add_msg(self.hermes, "s9", "user", "vor dem Start")
        runner = os.path.join(self.base, "runner.py")
        with open(runner, "w") as f:
            f.write("import sys, time\nsys.path.insert(0, %r)\nsys.path.insert(0, %r)\nimport seedd\n"
                    "seedd.TICK_S = 0.1\nclock = [time.time()]\n"
                    "h = seedd.Host(%r, %r, clock=lambda: clock[0])\nh.llm.timeout = 1\nh.run(ticks=2)\n"
                    "import sqlite3\ncon = sqlite3.connect('file:%s?mode=ro', uri=True)\ncon.close()\n"
                    "clock[0] += 3600\nh.next_pulse = 0\nprint(h.tick(), h.store.count_open())\n"
                    % (presence_path(), ROOT, self.base, self.conf, os.path.join(self.hermes, "state.db")))
        writer_done = threading.Event()

        def write_later():
            writer_done.wait(1.0)
            add_msg(self.hermes, "s9", "user", "Erinnere mich am 9.4. um 10 Uhr an die Radtour")
        threading.Thread(target=write_later, daemon=True).start()
        p = start.params(self.home, self.base, self.conf, {"hermes_home": self.hermes})
        p_extra = presence_path()
        if not p_extra.startswith(ROOT):
            p["MIND_CODE"] = p_extra                          # development only: presence lives next to the build
        runner_code = open(runner).read().replace("h.run(ticks=2)", "h.run(ticks=2)\ntime.sleep(1.5)")
        with open(runner, "w") as f:
            f.write(runner_code)
        r = subprocess.run(start.command(p, [runner]), capture_output=True, text=True, timeout=90, cwd="/",
                           env={"HOME": self.home, "PATH": "/usr/bin:/bin",
                                "TMPDIR": os.path.join(self.base, "run", "tmp")})
        self.assertEqual(r.returncode, 0, r.stderr[-3000:])
        self.assertNotIn("error", r.stderr.lower(), r.stderr[-3000:])
        self.assertEqual(r.stdout.split()[-1], "1", r.stdout + r.stderr[-2000:])       # the reminder reached the agenda


def presence_path():
    if os.path.isdir(os.path.join(ROOT, "presence")):
        return ROOT
    return os.path.join(os.path.dirname(ROOT), "presence02")


if __name__ == "__main__":
    unittest.main()
