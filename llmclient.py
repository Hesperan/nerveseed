"""seedd side of the relay spool: write a request, wait for the plugin's answer. No model access of its own.

The plugin (inside Hermes) is the only code that can call the model and the only keeper of the caps; what is checked
here is for tidiness, not for safety. A request that is not answered in time is withdrawn, so it is not run later.
Standard library only.
"""
import json
import os
import secrets
import time

PURPOSES = ("think", "work", "compose")
MAX_CHARS, MAX_TOKENS = 40_000, 1500


class LLMError(Exception):
    """reason: "stop" | "cap" | "timeout" | "refused" | "error"."""

    def __init__(self, reason, detail=""):
        super().__init__(("%s %s" % (reason, detail)).strip())
        self.reason = reason


class RelayClient:
    def __init__(self, base, timeout=200.0, clock=time.time, sleep=time.sleep, stopped=None, on_ledger=None):
        self.req, self.resp = os.path.join(base, "llm", "req"), os.path.join(base, "llm", "resp")
        self.timeout, self.clock, self.sleep = timeout, clock, sleep
        self.stopped = stopped or (lambda: False)
        self.on_ledger = on_ledger or (lambda ledger: None)
        for d in (self.req, self.resp):
            os.makedirs(d, mode=0o700, exist_ok=True)

    def sweep(self):
        """At start: withdraw old requests and drop old answers."""
        for d in (self.req, self.resp):
            for name in os.listdir(d):
                try:
                    os.unlink(os.path.join(d, name))
                except OSError:
                    pass

    def complete(self, purpose, system, user, max_tokens=800):
        """One tools-off completion. Returns the text. Raises LLMError."""
        if purpose not in PURPOSES:
            raise ValueError("purpose %r" % purpose)
        if self.stopped():
            raise LLMError("stop")
        system = system[: MAX_CHARS // 2]
        user = user[: MAX_CHARS - len(system)]
        rid = secrets.token_hex(8)
        req = {"id": rid, "purpose": purpose, "max_tokens": max(1, min(int(max_tokens), MAX_TOKENS)),
               "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        path, answer = os.path.join(self.req, rid + ".json"), os.path.join(self.resp, rid + ".json")
        tmp = os.path.join(self.req, "." + rid + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(req, f, ensure_ascii=False)
        os.replace(tmp, path)
        deadline = self.clock() + self.timeout
        while True:
            if os.path.exists(answer):
                break
            if self.stopped() or self.clock() >= deadline:
                try:
                    os.unlink(path)
                except OSError:
                    pass
                raise LLMError("stop" if self.stopped() else "timeout")
            self.sleep(0.5)
        try:
            with open(answer, encoding="utf-8") as f:
                out = json.load(f)
        except ValueError as e:
            raise LLMError("error", "unreadable answer") from e
        finally:
            os.unlink(answer)
        if isinstance(out.get("ledger"), dict):
            self.on_ledger(out["ledger"])
        if not out.get("ok"):
            err = str(out.get("error", "error"))
            raise LLMError(err if err in ("stop", "cap") else "refused" if err.startswith("refused") else "error", err)
        return str(out.get("text", ""))
