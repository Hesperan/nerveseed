"""Start `seedd` inside its sandbox. Runs no Nerveseed logic: it reads the user's config, builds the sandbox-exec
command line and replaces itself with it. Fails closed: no sandbox available -> seedd is not started.

  python3 sandbox/start.py [--print]        (macOS only in 0.1)
"""
import json
import os
import subprocess
import sys

APP = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
NONE = "/var/empty/nerveseed-none"
LINKS = 4


def real(path):
    return os.path.realpath(os.path.expanduser(path))


def links(path):
    """Every symlink met while resolving `path` (a venv interpreter goes through several); at most LINKS."""
    found, parts, current, steps = [], os.path.abspath(path).split(os.sep)[1:], os.sep, 0
    while parts and steps < 40:
        current, steps = os.path.join(current, parts.pop(0)), steps + 1
        if os.path.islink(current):
            found.append(current)
            target = os.path.normpath(os.path.join(os.path.dirname(current), os.readlink(current)))
            parts, current = target.split(os.sep)[1:] + parts, os.sep
    found = [p for p in found if p not in ("/var", "/tmp", "/etc")]
    if len(found) > LINKS:
        raise SystemExit("refusing: too many symlinks on the way to %s" % path)
    return found


def params(home, base, conf, config):
    """The sandbox parameters for this config. Opt-in paths stay NONE unless the config switches them on."""
    hermes = real(config.get("hermes_home") or "~/.hermes")
    src, optin, mind = config.get("sources") or {}, config.get("opt_in") or {}, config.get("mind") or {}
    p = {"HOME": real(home), "APP": APP, "BASE": real(base), "CONF": real(conf), "HERMES": hermes,
         "PY_PREFIX": os.path.realpath(sys.base_prefix), "MEMORY": NONE, "INBOX": NONE, "MIND_CODE": NONE,
         "MIND_PREFIX": NONE, "MIND_WEIGHTS": NONE}
    p.update({"MIND_LINK%d" % n: NONE for n in range(1, LINKS + 1)})
    if src.get("memory") is True:
        p["MEMORY"] = os.path.join(hermes, "memories")
    if src.get("inbox") and optin.get("other_sources") is True:
        p["INBOX"] = real(src["inbox"])
    if mind.get("enabled") is True and mind.get("python") and mind.get("worker"):
        p["MIND_CODE"] = os.path.dirname(real(mind["worker"]))
        probe = "import os,sys;print(os.path.realpath(sys.base_prefix))"
        p["MIND_PREFIX"] = subprocess.run([os.path.expanduser(mind["python"]), "-I", "-c", probe], check=True,
                                          capture_output=True, text=True, cwd="/").stdout.strip()
        for n, link in enumerate(links(os.path.expanduser(mind["python"])), 1):
            p["MIND_LINK%d" % n] = link
        if mind.get("weights"):
            p["MIND_WEIGHTS"] = real(mind["weights"])
    for name in ("INBOX", "MIND_CODE", "MIND_WEIGHTS", "MIND_PREFIX"):    # never the home or a parent of it
        if p[name] != NONE and (p["HOME"] + os.sep).startswith(p[name].rstrip(os.sep) + os.sep):
            raise SystemExit("refusing: %s would open %s" % (name, p[name]))
    return p


def command(p, argv):
    cmd = ["/usr/bin/sandbox-exec", "-f", os.path.join(APP, "sandbox", "seed.sb")]
    for key, value in sorted(p.items()):
        cmd += ["-D", "%s=%s" % (key, value)]
    return cmd + [os.path.realpath(sys.executable), "-I", "-B"] + argv


def main(argv):
    home = os.path.expanduser("~")
    base, conf = os.path.join(home, ".nerveseed"), os.path.join(home, ".config", "nerveseed")
    if sys.platform != "darwin" or not os.path.exists("/usr/bin/sandbox-exec"):
        raise SystemExit("no sandbox for this system: Nerveseed 0.1 runs on macOS only; not starting unsandboxed")
    try:
        with open(os.path.join(conf, "config.json"), encoding="utf-8") as f:
            config = json.load(f)
    except FileNotFoundError:
        raise SystemExit("no config yet: run `nerveseed setup` first")
    tmp = os.path.join(base, "run", "tmp")
    os.makedirs(tmp, mode=0o700, exist_ok=True)
    cmd = command(params(home, base, conf, config), [os.path.join(APP, "seedd.py"), "run"])
    if "--print" in argv:
        print("\n".join(cmd))
        return 0
    os.chdir("/")
    os.execve(cmd[0], cmd, {"HOME": home, "PATH": "/usr/bin:/bin", "TMPDIR": tmp, "LANG": "en_US.UTF-8"})


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
