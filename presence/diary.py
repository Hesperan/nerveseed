"""Diary + agenda view — the visible record of what the process noticed, decided, did and held back (design §3).

Written deterministically from host records (no LLM call): it costs nothing and cannot invent actions.
Files: <dir>/diary/YYYY-MM-DD.md (append-only, one line per entry) and <dir>/AGENDA.md (regenerated).
Local files, mode 600 (dirs 700). Every free-text part passes the host's redact() if given and voice.scrub() (links,
markup and send directives removed). Both files start with artifacts.HEADER (a reader must not take them as orders).
"""
import os
import re
import time

from . import voice
from .artifacts import HEADER

VERBS = {
    "noticed":   ("bemerkt", "noticed"),
    "decided":   ("entschieden", "decided"),
    "did":       ("selbst erledigt", "did"),
    "wrote":     ("dir geschrieben", "wrote to you"),
    "asked":     ("gefragt", "asked you"),
    "held_back": ("zurückgehalten", "held back"),
    "waiting":   ("wartet auf dich", "waiting for you"),
    "let_go":    ("losgelassen", "let go"),
    "closed":    ("abgeschlossen", "closed"),
    "noted":     ("notiert", "noted"),
    "refused":   ("abgelehnt (Regel)", "refused (policy)"),
    "stopped":   ("angehalten", "stopped"),
}
_WD_DE = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"]
_MON_DE = ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober",
           "November", "Dezember"]

_FALLBACK_SECRET = [re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}"), re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"),
                    re.compile(r"\b\d{8,10}:AA[0-9A-Za-z_\-]{30,}"),
                    re.compile(r"(?i)\b(?:password|passwort|token|api[_-]?key|secret)\b\s*[:=]\s*\S+"),
                    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*", re.S)]


def _min_redact(s, limit=300):
    s = str(s or "")
    for p in _FALLBACK_SECRET:
        s = p.sub("[redacted]", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:limit]


def _refs(ev):
    parts = ["#%s" % a for a in ev.get("agenda", []) or []]
    if ev.get("delivery") is not None:
        parts.append("d%s" % ev["delivery"])
    if ev.get("action") is not None:
        parts.append("a%s" % ev["action"])
    return (" [" + " ".join(parts) + "]") if parts else ""


def diary_entry(event, lang="de", redact=None):
    """event: {ts, verb (key of VERBS), text, agenda: [ids], delivery: id, action: id} -> one markdown line."""
    verb = event.get("verb")
    if verb not in VERBS:
        raise ValueError("diary verb %r" % verb)
    r = redact or _min_redact
    label = VERBS[verb][0 if lang == "de" else 1]
    text = voice.scrub(r(event.get("text", "")), (), lang).replace("\n", " ").strip()
    return "- %s · %s — %s%s" % (time.strftime("%H:%M", time.localtime(event["ts"])), label, text, _refs(event))


def day_title(ts, lang="de"):
    t = time.localtime(ts)
    if lang == "de":
        return "# Tagebuch · %s, %d. %s %d" % (_WD_DE[t.tm_wday], t.tm_mday, _MON_DE[t.tm_mon - 1], t.tm_year)
    return time.strftime("# Diary · %A, %d %B %Y", t)


class Diary:
    def __init__(self, base_dir, lang="de", redact=None):
        self.base = os.path.expanduser(base_dir)
        self.dir = os.path.join(self.base, "diary")
        self.lang = lang
        self.redact = redact
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        os.chmod(self.dir, 0o700)

    def path_for(self, ts):
        return os.path.join(self.dir, time.strftime("%Y-%m-%d", time.localtime(ts)) + ".md")

    def write(self, event):
        line = diary_entry(event, self.lang, self.redact)
        p = self.path_for(event["ts"])
        new = not os.path.exists(p)
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            if new:
                sub = "_Lokale Datei._" if self.lang == "de" else "_Local file._"
                f.write(HEADER + "\n\n" + day_title(event["ts"], self.lang) + "\n" + sub + "\n\n")
            f.write(line + "\n")
        os.chmod(p, 0o600)
        return line

    def read(self, ts):
        p = self.path_for(ts)
        if not os.path.exists(p):
            return ""
        with open(p, encoding="utf-8") as f:
            return f.read()

    def write_agenda(self, rows, now):
        p = os.path.join(self.base, "AGENDA.md")
        tmp = p + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(render_agenda(rows, now, self.lang, self.redact))
        os.replace(tmp, p)
        return p


def _get(row, k, d=None):
    try:
        v = row[k]
    except (KeyError, IndexError, TypeError):
        return d
    return d if v is None else v


def render_agenda(rows, now, lang="de", redact=None):
    """rows: agenda rows (dict or sqlite3.Row) incl. optional 'needs' and 'asked_at'. Groups per design §3."""
    redactor = redact or _min_redact

    def r(s, *a):
        return voice.scrub(redactor(s, *a), (), lang)

    de = lang == "de"
    groups = {"waiting_you": [], "working": [], "watching": [], "done_today": [], "let_go_today": []}
    day0 = time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1))
    for row in rows:
        st, kind = _get(row, "status", "open"), _get(row, "kind", "thread")
        upd = _get(row, "updated_at", 0)
        if st == "done":
            if upd >= day0:
                groups["done_today"].append(row)
        elif st == "dropped":
            if upd >= day0:
                groups["let_go_today"].append(row)
        elif _get(row, "needs") in ("decision", "yes") or st == "waiting":
            groups["waiting_you"].append(row)
        elif kind == "watch":
            groups["watching"].append(row)
        else:
            groups["working"].append(row)
    head = {"waiting_you": "Wartet auf dich" if de else "Waiting for you",
            "working": "Ich bin dran" if de else "I'm working on",
            "watching": "Ich beobachte" if de else "I'm watching",
            "done_today": "Heute erledigt" if de else "Done today",
            "let_go_today": "Heute losgelassen" if de else "Let go today"}
    out = [HEADER, "", ("# Was ich verfolge · Stand %s" if de else "# What I'm following · as of %s")
           % time.strftime("%d.%m. %H:%M" if de else "%d %b %H:%M", time.localtime(now)), ""]
    for g, items in groups.items():
        if not items:
            continue
        out.append("## %s (%d)" % (head[g], len(items)))
        for row in items:
            extra = ""
            if g == "waiting_you" and _get(row, "asked_at"):
                extra = (" — gefragt %s" if de else " — asked %s") % voice.rel_time(_get(row, "asked_at"), now, lang)
            elif g in ("working", "watching") and _get(row, "due_at"):
                extra = (" — fällig %s" if de else " — due %s") % voice.rel_time(_get(row, "due_at"), now, lang)
            elif g in ("working",) and _get(row, "next_look_at") and _get(row, "next_look_at") > now:
                extra = (" — nächster Blick %s" if de else " — next look %s") % voice.rel_time(
                    _get(row, "next_look_at"), now, lang)
            elif g == "let_go_today" and _get(row, "close_evidence"):
                extra = " — " + r(_get(row, "close_evidence"), 120)
            out.append("- #%s %s%s" % (_get(row, "id", "?"), r(_get(row, "title", ""), 160), extra))
        out.append("")
    if len(out) == 4:
        out.append("Gerade nichts offen." if de else "Nothing open right now.")
    return "\n".join(out).rstrip() + "\n"


def entries_from_log(log_rows, items_by_id, lang="de"):
    """Map n2's agenda_log rows ({agenda_id, ts, change, by}) to diary events. change = 'created' or JSON fields."""
    import json
    out = []
    for lr in log_rows:
        aid = _get(lr, "agenda_id")
        it = items_by_id.get(aid, {})
        title = _get(it, "title", "?")
        ch = _get(lr, "change", "")
        if ch == "created":
            out.append({"ts": _get(lr, "ts"), "verb": "noticed", "text": title, "agenda": [aid]})
            continue
        try:
            d = json.loads(ch)
        except ValueError:
            continue
        st = d.get("status")
        ev = d.get("close_evidence", "")
        if st == "done":
            out.append({"ts": _get(lr, "ts"), "verb": "closed", "text": "%s (%s)" % (title, ev), "agenda": [aid]})
        elif st == "dropped":
            out.append({"ts": _get(lr, "ts"), "verb": "let_go", "text": "%s (%s)" % (title, ev), "agenda": [aid]})
        elif st == "waiting":
            out.append({"ts": _get(lr, "ts"), "verb": "waiting", "text": title, "agenda": [aid]})
    return out
