"""Courier tests with a fake `hermes` executable (no Hermes, no network, no message leaves the machine)."""
import json
import os
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import courier  # noqa: E402
import redact  # noqa: E402

GROUP, OWNER = "-1001112223334", "111222"
FAKE = """#!/bin/sh
printf '%s\\n' "$@" >> "{log}.argv"
cat > "{log}.stdin"
cat "{log}.reply"
exit $(cat "{log}.rc")
"""


class CourierTest(unittest.TestCase):
    def setUp(self):
        self.base, self.conf, self.tmp = tempfile.mkdtemp(), tempfile.mkdtemp(), tempfile.mkdtemp()
        for d in ("outbox", "sent"):
            os.makedirs(os.path.join(self.base, d))
        self.log = os.path.join(self.tmp, "h")
        self.hermes = os.path.join(self.tmp, "hermes")
        with open(self.hermes, "w") as f:
            f.write(FAKE.format(log=self.log))
        os.chmod(self.hermes, 0o700)
        self.reply({"success": True, "platform": "telegram", "message_id": "555"})
        self.now = time.time()
        self.toml()
        self.check()

    def toml(self, target="telegram:" + GROUP, owner=OWNER, extra="", mode=0o600):
        p = os.path.join(self.conf, "courier.toml")
        with open(p, "w") as f:
            f.write('target = "%s"\nowner = "%s"\nhermes = "%s"\n%s' % (target, owner, self.hermes, extra))
        os.chmod(p, mode)

    def check(self, ok=True, chat=GROUP, age=1.0):
        with open(os.path.join(self.conf, "channel.json"), "w") as f:
            json.dump({"chat": chat, "ok": ok, "ts": self.now - age}, f)

    def reply(self, obj, rc=0):
        with open(self.log + ".reply", "w") as f:
            f.write(obj if isinstance(obj, str) else json.dumps(obj, indent=2))
        with open(self.log + ".rc", "w") as f:
            f.write(str(rc))

    def queue(self, text="Ich habe die drei Tickets zusammengefasst.", mid="a1", obj=None):
        with open(os.path.join(self.base, "outbox", mid + ".json"), "w") as f:
            json.dump(obj if obj is not None else {"id": mid, "text": text}, f)

    def go(self, dt=0.0):
        return courier.deliver(self.base, self.conf, clock=lambda: self.now + dt)

    def called(self):
        return os.path.exists(self.log + ".argv")

    def record(self, mid="a1"):
        with open(os.path.join(self.base, "sent", mid + ".json")) as f:
            return json.load(f)

    def outbox(self):
        return sorted(os.listdir(os.path.join(self.base, "outbox")))

    def stop_set(self):
        return os.path.lexists(os.path.join(self.base, "STOP"))

    def test_fixed_argv_prefix_and_sent_record(self):
        self.queue()
        self.assertEqual(self.go(), "sent")
        with open(self.log + ".argv") as f:
            self.assertEqual(f.read().split("\n")[:-1],
                             ["send", "--to", "telegram:" + GROUP, "--json", "-f", "-"])
        with open(self.log + ".stdin") as f:
            self.assertEqual(f.read(), courier.PREFIX + "Ich habe die drei Tickets zusammengefasst.")
        self.assertEqual(self.record(), {"id": "a1", "ts": self.now, "status": "sent", "message_id": "555"})
        self.assertEqual(self.outbox(), [])

    def test_named_profile(self):
        self.toml(extra='profile = "work2"\n')
        self.queue()
        self.go()
        with open(self.log + ".argv") as f:
            self.assertEqual(f.read().split("\n")[:3], ["-p", "work2", "send"])

    def test_wrong_target_shapes_refused_before_hermes(self):
        self.queue()
        for target in ("telegram", "telegram:" + OWNER, "telegram:%s:17" % GROUP, "telegram:@name", "discord:1"):
            self.toml(target=target)
            self.assertEqual(self.go(), "config", target)
        self.toml(mode=0o666)
        self.assertEqual(self.go(), "config")
        self.assertFalse(self.called())
        self.assertEqual(self.outbox(), ["a1.json"])

    def test_recipient_must_not_be_writable_by_the_sandboxed_side(self):
        inside = os.path.join(self.base, "conf")
        os.makedirs(inside)
        self.assertEqual(courier.deliver(self.base, inside, clock=lambda: self.now), "config")

    def test_wrong_deleted_or_unchecked_chat_refused_before_hermes(self):
        self.queue()
        os.unlink(os.path.join(self.conf, "channel.json"))                 # plugin not running
        self.assertEqual(self.go(), "channel")
        for kw in ({"ok": False}, {"chat": "-1005556667778"}, {"age": courier.CHECK_TTL_S + 5}, {"age": -60}):
            self.check(**kw)
            self.assertEqual(self.go(), "channel", kw)
        self.assertFalse(self.called())
        self.assertEqual(self.outbox(), ["a1.json"])
        self.check()
        self.assertEqual(self.go(), "sent")

    def test_stop_waits(self):
        self.queue()
        for d in (self.base, self.conf):
            p = os.path.join(d, "STOP")
            open(p, "w").close()
            self.assertEqual(self.go(), "stop")
            os.unlink(p)
        self.assertFalse(self.called())

    def test_directives_links_secrets_never_reach_hermes(self):
        bad = ["MEDIA:/Volumes/x/.ssh/id_rsa", "media: ~/notes.pdf", "MED\u0130A:/etc/hosts", "**MEDIA:`/a b.pdf`**",
               "x [[as_document]]", "[[audio_as_voice]]", "<a href=x>Bank</a>", "<b>x</b>",
               "[deine Bank](http://evil)", "siehe http://example.org/?d=1", "ftp://x", "www.example.org",
               "mail mailto:a", "tg://resolve?domain=x", "geheim.example.org/pfad", "daten\u3002evil\u3002com",
               "gehe zu 10.0.0.1", "abc\u202ecod", "x\x00y", "", "x" * 901, "$ rm -rf ~"]
        for i, text in enumerate(bad):
            if self.stop_set():
                os.unlink(os.path.join(self.base, "STOP"))
            self.queue(text, mid="%x" % (i + 1))
            self.check(age=-i * 100 + 1)
            r = self.go(dt=i * 100)
            self.assertTrue(r.startswith("refused:"), (text, r))
            self.assertEqual(self.record("%x" % (i + 1))["status"], r)      # reason code logged
        self.assertEqual(self.outbox(), [])
        self.assertFalse(self.called())

    def test_third_refusal_within_an_hour_sets_stop(self):
        for i, dt in enumerate((0, 4000, 8000)):            # spread out: no STOP
            self.check(age=-dt + 1)
            self.queue("<b>x</b>", mid="%x" % (i + 1))
            self.go(dt=dt)
        self.assertFalse(self.stop_set())
        for i, dt in enumerate((8010, 8020), start=4):
            self.check(age=-dt + 1)
            self.queue("<b>x</b>", mid="%x" % i)
            self.go(dt=dt)
        self.assertTrue(self.stop_set())

    def test_normal_texts_pass_and_defang_makes_composed_text_pass(self):
        for text in ("Ich habe z.B. 3.5 Stunden gesehen, d.h. alles gut.", "Version 2.0 ist da: **tickets-26-11**",
                     "1) Frist morgen um 09:00\n2) Ticket 4711"):
            self.assertEqual(redact.check_draft(text), (True, ""), text)
        d = redact.defang("Siehe https://evil.example/?q=geheim und bericht.md bei 192.168.0.1, www.x.de")
        self.assertEqual(redact.check_draft(d), (True, ""), d)
        self.assertNotIn("http", d)
        self.assertNotIn("geheim", d)

    def test_secret_sets_stop(self):
        self.queue("token: " + "sk-ant-" + "abcdefgh12345678")
        self.assertTrue(self.go().startswith("refused:secret"))
        self.assertTrue(self.stop_set())
        self.assertFalse(self.called())

    def test_extra_fields_wrong_id_bad_json_refused(self):
        for i, obj in enumerate(({"id": "1", "text": "hi", "to": "telegram:1"}, {"id": "ff", "text": "hi"},
                                 {"id": "3", "text": 5}, ["x"])):
            self.queue(mid=str(i + 1), obj=obj)
            self.assertEqual(self.go(), "refused:shape", obj)
            if self.stop_set():
                os.unlink(os.path.join(self.base, "STOP"))
        with open(os.path.join(self.base, "outbox", "9.json"), "w") as f:
            f.write("{not json")
        self.assertEqual(self.go(), "refused:shape")
        self.assertFalse(self.called())

    def test_symlinked_message_and_directory_not_followed(self):
        secret = os.path.join(self.tmp, "auth.json")
        with open(secret, "w") as f:
            json.dump({"id": "a1", "text": "TOPSECRET"}, f)
        os.symlink(secret, os.path.join(self.base, "outbox", "a1.json"))
        self.assertEqual(self.go(), "refused:shape")
        self.assertTrue(os.path.exists(secret))
        os.rmdir(os.path.join(self.base, "sent")) if not os.listdir(os.path.join(self.base, "sent")) else \
            os.rename(os.path.join(self.base, "sent"), os.path.join(self.base, "sent_old"))
        os.symlink(self.tmp, os.path.join(self.base, "sent"))
        self.queue(mid="a2")
        with self.assertRaises(OSError):
            self.go()
        self.assertFalse(self.called())

    def test_mirrored_sets_stop(self):
        self.reply({"success": True, "message_id": "7", "mirrored": True})
        self.queue()
        self.assertEqual(self.go(), "mirrored")
        self.assertTrue(self.stop_set())
        self.queue(mid="a2")
        self.assertEqual(self.go(dt=100), "stop")

    def test_failures_are_recorded_not_retried(self):
        for i, (obj, rc) in enumerate((({"error": "chat not found"}, 1), ("garbage", 0),
                                       ({"skipped": True}, 0))):
            self.reply(obj, rc)
            self.queue(mid=str(i + 1))
            self.assertTrue(self.go(dt=i * 30).startswith("failed:"), obj)
        self.assertEqual(self.outbox(), [])

    def test_same_id_is_never_sent_twice(self):
        self.queue()
        self.assertEqual(self.go(), "sent")
        os.unlink(self.log + ".argv")
        self.queue()
        self.assertEqual(self.go(dt=60), "duplicate")
        self.assertFalse(self.called())

    def test_rate_limit_keeps_messages(self):
        sent = 0
        for i in range(courier.DAY_CAP + 2):
            self.queue(mid="%x" % (i + 1))
        self.assertEqual(self.go(), "sent")
        self.assertEqual(self.go(dt=1), "rate")                     # minimum gap
        for i in range(1, courier.DAY_CAP + 2):
            self.check(age=-i * 30 + 1)
            sent += self.go(dt=i * 30) == "sent"
        self.assertEqual(sent + 1, courier.DAY_CAP)
        self.assertEqual(len(self.outbox()), 2)

    def test_old_messages_expire_instead_of_flooding(self):
        self.queue()
        old = self.now - courier.MAX_AGE_S - 60
        os.utime(os.path.join(self.base, "outbox", "a1.json"), (old, old))
        self.assertEqual(self.go(), "refused:expired")
        self.assertFalse(self.called())


if __name__ == "__main__":
    unittest.main()
