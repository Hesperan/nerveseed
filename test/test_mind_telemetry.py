"""Third-party code and vendor telemetry in what ships.

The core (plugin, courier, seedd) uses only the standard library. The optional learner uses numpy, onnxruntime and
tokenizers; onnxruntime has vendor telemetry that is on by default, so ORT_DISABLE_TELEMETRY=1 must be set before it
is imported (disable_telemetry_events() alone is too late for the first event). The runtime check needs the learner's
own environment (env NERVESEED_MIND_PYTHON, else <learner>/.venv) and runs with the network denied in a fake home.
"""
import ast
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
MIND = next((d for d in (os.path.join(ROOT, "mind_worker"), os.path.join(os.path.dirname(ROOT), "mind01"))
             if os.path.isfile(os.path.join(d, "worker.py"))), None)
PY = os.environ.get("NERVESEED_MIND_PYTHON") or (MIND and os.path.join(MIND, ".venv", "bin", "python"))
GUARD = 'os.environ["ORT_DISABLE_TELEMETRY"] = "1"'
# plugin: Hermes' own modules (hermes_cli; tools = one read-only check of Hermes' keyless search routing, search.py)
ALLOWED_THIRD_PARTY = {"mind": {"numpy", "onnxruntime", "tokenizers"}, "plugin": {"hermes_cli", "plugins"}}


def shipped():
    """(group, path) of every Python file that ships."""
    out = []
    for folder, group in ((ROOT, "core"), (os.path.join(ROOT, "plugin", "nerveseed"), "plugin"),
                          (os.path.join(ROOT, "sandbox"), "core"), (os.path.join(ROOT, "tools"), "core"),
                          (os.path.join(ROOT, "presence"), "core")):
        if os.path.isdir(folder):
            out += [(group, os.path.join(folder, n)) for n in sorted(os.listdir(folder))
                    if n.endswith(".py") and n != "sandbox_api.py"]        # retired design file, never shipped
    if MIND:
        out.append(("mind", os.path.join(MIND, "worker.py")))
        for folder in (os.path.join(MIND, "mind"), os.path.join(MIND, "mind", "vendor")):
            out += [("mind", os.path.join(folder, n)) for n in sorted(os.listdir(folder)) if n.endswith(".py")]
    return out


def imports(path):
    with open(path, encoding="utf-8") as f:
        src = f.read()
    found = []
    for n in ast.walk(ast.parse(src)):
        if isinstance(n, ast.Import):
            found += [(a.name.split(".")[0], n.lineno) for a in n.names]
        elif isinstance(n, ast.ImportFrom) and n.level == 0 and n.module:
            found.append((n.module.split(".")[0], n.lineno))
    return src, found


class ThirdPartyTest(unittest.TestCase):
    @unittest.skipUnless(hasattr(sys, "stdlib_module_names"), "needs Python 3.10+")
    def test_only_the_listed_third_party_modules(self):
        files = shipped()
        local = {os.path.splitext(os.path.basename(p))[0] for _, p in files} | {"presence", "mind", "nerveseed"}
        local |= {n[:-3] for n in os.listdir(HERE) if n.endswith(".py")}      # the sweep tools reuse a test module
        for group, path in files:
            for name, line in imports(path)[1]:
                if name in sys.stdlib_module_names or name in local:
                    continue
                self.assertIn(name, ALLOWED_THIRD_PARTY.get(group, set()), "%s:%d imports %s" % (path, line, name))

    @unittest.skipUnless(MIND, "learner code not present")
    def test_no_runtime_telemetry_guard_precedes_every_import(self):
        users = 0
        for group, path in shipped():
            src, found = imports(path)
            lines = [line for name, line in found if name == "onnxruntime"]
            if not lines:
                continue
            users += 1
            self.assertEqual(group, "mind", path)
            guard = [n for n, text in enumerate(src.split("\n"), 1) if text.startswith(GUARD)]   # module level
            self.assertTrue(guard and guard[0] < min(lines), path)
        self.assertGreaterEqual(users, 1)
        src, found = imports(os.path.join(MIND, "worker.py"))
        first_local = min(line for name, line in found if name == "mind")
        self.assertTrue(any(t.startswith(GUARD) and n < first_local for n, t in enumerate(src.split("\n"), 1)))
        with open(os.path.join(ROOT, "decider.py"), encoding="utf-8") as f:
            self.assertIn('"ORT_DISABLE_TELEMETRY": "1"', f.read())          # the host sets it for the worker too

    @unittest.skipUnless(MIND and PY and os.path.exists(PY) and os.path.exists("/usr/bin/sandbox-exec"),
                         "needs macOS and the learner's environment")
    def test_no_runtime_telemetry(self):
        def run(code):
            home = os.path.realpath(tempfile.mkdtemp())
            os.makedirs(os.path.join(home, "Library", "Application Support"))
            p = subprocess.run(["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)(deny network*)", PY, "-I",
                                "-B", "-c", code], capture_output=True, text=True, timeout=120, cwd="/",
                               env={"HOME": home, "CFFIXED_USER_HOME": home, "PATH": "/usr/bin:/bin"})
            self.assertEqual(p.returncode, 0, p.stderr[-2000:])
            return [os.path.join(d, f) for d, _, fs in os.walk(home) for f in fs], p.stderr.lower()
        written, err = run("import sys; sys.path.insert(0, %r); import mind.embed; import onnxruntime as o; "
                           "o.disable_telemetry_events()" % MIND)
        self.assertEqual(written, [])
        self.assertNotIn("telemetry", err)


if __name__ == "__main__":
    unittest.main()
