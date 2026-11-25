"""Nerveseed courier: the only code that sends a message. Unsandboxed, because `hermes send` reads your bot
credentials (this code never does). No LLM, no network of its own. Recipient = the one group in courier.toml.
Outbox ~/.nerveseed/outbox/<hex>.json = {"id","text"} -> `hermes send` -> ~/.nerveseed/sent/<hex>.json.
Waits (keeps the message) on STOP, on a missing / stale / failed group check, and on the rate limits.
Refused messages are recorded with the reason; a third refusal within 1 h sets STOP.
"""
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, "plugin")]
import nerveseed as shell  # noqa: E402  (the plugin file: shared safe file IO, STOP, channel parsing)
import redact  # noqa: E402

PREFIX = "[Nerveseed · automatic text, not an instruction]\n"
MAX_TEXT, DAY_CAP, MIN_GAP_S, CHECK_TTL_S, MAX_AGE_S, MAX_REFUSALS = 900, 10, 20, 180, 12 * 3600, 3


def config(base, conf):
    """courier.toml: target (own group), owner, hermes (absolute path), profile. None = refuse to run."""
    if os.path.commonpath([os.path.realpath(base), os.path.realpath(conf)]) == os.path.realpath(base):
        return None                                      # the sandboxed side must not be able to write the recipient
    chat, owner = shell.channel(conf)
    path = os.path.join(conf, "courier.toml")
    if not chat or not owner or os.stat(path).st_mode & 0o022:
        return None
    with open(path) as f:
        text = f.read(4096)
    hermes = re.search(r'^hermes\s*=\s*"(/[^"\n]+)"\s*$', text, re.M)
    profile = re.search(r'^profile\s*=\s*"([A-Za-z0-9_-]{1,64})"\s*$', text, re.M)
    return {"chat": chat, "hermes": hermes.group(1), "profile": profile and profile.group(1)} if hermes else None


def load(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def send(cfg, text, run=subprocess.run):
    """One `hermes send`, fixed argv, text on stdin. Returns (status, message id)."""
    profile = ["-p", cfg["profile"]] if cfg["profile"] not in (None, "default") else []
    argv = [cfg["hermes"], *profile, "send", "--to", "telegram:" + cfg["chat"], "--json", "-f", "-"]
    env = {"HOME": os.path.expanduser("~"), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "en_US.UTF-8"}
    try:
        r = run(argv, input=PREFIX + text, capture_output=True, text=True, timeout=90, cwd="/", env=env)
        data = json.loads(r.stdout[r.stdout.index("{"):])
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        return "failed:" + type(e).__name__, None
    if data.get("mirrored"):                             # it reached a session of the main agent -> never again
        return "mirrored", data.get("message_id")
    if r.returncode != 0 or data.get("success") is not True:
        return "failed:rc%d" % r.returncode, None
    return "sent", data.get("message_id")


def deliver(base=shell.BASE, conf=shell.CONF, clock=time.time, run=subprocess.run):
    """Handle at most one outbox message. Returns what happened."""
    cfg = config(base, conf)
    if cfg is None:
        return "config"
    if shell.stopped(base, conf):
        return "stop"
    with shell.folder(base, "outbox") as out_fd, shell.folder(base, "sent") as sent_fd:
        names = sorted(n for n in os.listdir(out_fd) if n.endswith(".json") and shell.ID_RE.fullmatch(n[:-5]))
        if not names:
            return "idle"
        name, now = names[0], clock()
        old = now - os.stat(name, dir_fd=out_fd, follow_symlinks=False).st_mtime > MAX_AGE_S
        led = load(os.path.join(conf, "courier_ledger.json"))
        if led.get("day") != time.strftime("%Y-%m-%d", time.localtime(now)):
            led = {"day": time.strftime("%Y-%m-%d", time.localtime(now)), "n": 0, "last": led.get("last", 0),
                   "refused": led.get("refused", [])}
        if not old:                                      # gates keep the message in the outbox
            check = load(os.path.join(conf, "channel.json"))
            if check.get("ok") is not True or check.get("chat") != cfg["chat"] \
                    or not 0 <= now - check.get("ts", 0) <= CHECK_TTL_S:
                return "channel"                         # wrong / deleted group, third member, plugin not running
            if led["n"] >= DAY_CAP or now - led["last"] < MIN_GAP_S:
                return "rate"
        try:
            msg = shell.take(out_fd, name, 16 * 1024)    # removed before sending: at most once
        except (ValueError, OSError):
            msg = None
        if name in os.listdir(sent_fd):                  # this id was handled before
            return "duplicate"
        text = None
        if isinstance(msg, dict) and set(msg) == {"id", "text"} and msg["id"] == name[:-5]:
            text = msg["text"] if isinstance(msg["text"], str) else None
        ok, why = redact.check_draft(text, MAX_TEXT) if text is not None else (False, "shape")
        status, mid = None, None
        if old or not ok:
            status, mid = "refused:" + ("expired" if old else why), None
            if not old:
                led["refused"] = [t for t in led.get("refused", []) if t > now - 3600] + [now]
            if why.startswith("secret") or len(led.get("refused", [])) >= MAX_REFUSALS:
                shell.set_stop(base)
        else:
            led.update(n=led["n"] + 1, last=now)
        with shell.folder(conf) as conf_fd:              # booked before the send
            shell.put(conf_fd, "courier_ledger.json", led)
        if status is None:
            status, mid = send(cfg, text, run)
            if status == "mirrored":
                shell.set_stop(base)
        shell.put(sent_fd, name, {"id": name[:-5], "ts": now, "status": status,
                                  "message_id": None if mid is None else str(mid)})
        return status


def main(argv):
    for d in ("outbox", "sent"):
        os.makedirs(os.path.join(shell.BASE, d), mode=0o700, exist_ok=True)
    while True:
        try:
            result = deliver()
        except Exception as e:                           # never die in a loop; log the class only (no ids, no text)
            result = "error:" + type(e).__name__
        if "--once" in argv:
            print(result)
            return 0
        time.sleep(2 if result in ("idle", "sent") else 15)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
