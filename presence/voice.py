"""Voice rules V1-V13 (plans/presence_design_v1.md §1): language detection, relative time phrases, link and markup
guard, message validator.

Everything here is local and deterministic (no LLM). The validator is the last gate before a text leaves the host:
a text with any problem is not sent; messages.compose() falls back to a deterministic template instead.
"""
import re
import time

_STOP = {
    "de": set("und der die das ich du nicht ist mit ein eine zu es auf für den dem ja nein mal noch schon "
              "aber wie was wir hab habe kannst bitte danke heute morgen".split()),
    "en": set("and the is i you not it with a an to on for of yes no this that what we have can please "
              "thanks today tomorrow".split()),
}
_WORD = re.compile(r"[a-zäöüß]+", re.I)


def detect_lang(texts, default="de"):
    """Majority language over the user's recent messages (V2). texts: iterable of str."""
    score = {"de": 0, "en": 0}
    for t in texts or ():
        words = _WORD.findall(str(t).lower())
        de = sum(w in _STOP["de"] for w in words) + 2 * sum(ch in str(t) for ch in "äöüß")
        en = sum(w in _STOP["en"] for w in words)
        if de > en:
            score["de"] += 1
        elif en > de:
            score["en"] += 1
    if score["de"] == score["en"]:
        return default
    return "de" if score["de"] > score["en"] else "en"


_WD = {"de": ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"],
       "en": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]}


def _part_of_day(h, lang):
    if lang == "de":
        return ("Nacht" if h < 5 else "Morgen" if h < 11 else "Mittag" if h < 14 else
                "Nachmittag" if h < 18 else "Abend" if h < 23 else "Nacht")
    return ("night" if h < 5 else "morning" if h < 11 else "midday" if h < 14 else
            "afternoon" if h < 18 else "evening" if h < 23 else "night")


def rel_time(ts, now=None, lang="de"):
    """Natural relative time phrase for continuity (V3), computed locally so the LLM cannot get it wrong."""
    now = time.time() if now is None else now
    a, b = time.localtime(ts), time.localtime(now)
    day_a = time.mktime((a.tm_year, a.tm_mon, a.tm_mday, 0, 0, 0, 0, 0, -1))
    day_b = time.mktime((b.tm_year, b.tm_mon, b.tm_mday, 0, 0, 0, 0, 0, -1))
    ddays = round((day_a - day_b) / 86400)
    hm = time.strftime("%H:%M", a)
    de = lang == "de"
    d = ts - now
    if abs(d) < 120:
        return "gerade eben" if de else "just now"
    if -3600 < d < 0:
        m = int(-d // 60)
        return ("vor %d Minuten" % m) if de else ("%d minutes ago" % m)
    if 0 < d < 3600:
        m = int(d // 60) + 1
        return ("in %d Minuten" % m) if de else ("in %d minutes" % m)
    if ddays == 0:
        return ("heute um %s" % hm) if de else ("today at %s" % hm)
    if ddays == -1:
        return ("gestern " + _part_of_day(a.tm_hour, lang)) if de else ("yesterday " + _part_of_day(a.tm_hour, lang))
    if ddays == 1:
        return ("morgen um %s" % hm) if de else ("tomorrow at %s" % hm)
    wd = _WD[lang if lang in _WD else "en"][a.tm_wday]
    if -6 <= ddays < 0:
        return ("am %s" % wd) if de else ("on %s" % wd)
    if 0 < ddays <= 6:
        return ("am %s um %s" % (wd, hm)) if de else ("on %s at %s" % (wd, hm))
    return ("am %d.%d." % (a.tm_mday, a.tm_mon)) if de else time.strftime("on %d %b", a)


# ---------------------------------------------------------------- links, markup, send directives (V13)
# Hermes 0.22 interprets in outgoing text: `MEDIA:<path>` (attaches a local file), `[[audio_as_voice]]` /
# `[[as_document]]`, anything that looks like an HTML tag (switches Telegram to HTML mode) and Markdown links (both
# can hide a link target). None of them may appear in a message.
_TLD = r"(?:xn--[a-z0-9\-]+|[^\W\d_]{2,24})"
_FILE_EXT = r"(?:md|txt|json|jsonl|py|pyc|sh|toml|yaml|yml|db|sqlite|csv|log|pdf|png|jpg|jpeg|docx|xlsx|ini|cfg|lock)"
_HOST = r"(?<![^\W_])(?<![@.\-])(?<![^\W_]/)(?:[^\W_](?:[\w\-]*[^\W_])?\.)+"
URL = re.compile(
    r"[a-z][a-z0-9+.\-]{1,15}://\S"                                   # any scheme://
    r"|\b(?:mailto|tel|javascript|data):\S"
    r"|(?<![^\W_])www\.\S"
    r"|" + _HOST + _TLD + r"(?=[/?#]|:\d)"                              # host followed by a path or port
    r"|" + _HOST + r"(?!" + _FILE_EXT + r"(?![\w\-]))" + _TLD + r"(?![^\W_]|-)"   # bare host (file names are not links)
    r"|(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?=:\d|/)", re.I)
_LEAD = "([{<\"'`*_~„“‚‘«»‹›"
_TRAIL = ".,;:!?…)]}>\"'`*”“’‘»«›‹"
_MEDIA = re.compile(r"media\s*:", re.I)             # any case, as the host refuses it
_CONTROL = re.compile("[\x00-\x08\x0b-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069]")
_BRACKETS = re.compile(r"\[\[")
_HTML = re.compile(r"<(?=[a-zA-Z/!])")
_MDLINK = re.compile(r"\](?=\()")


def _core(word):
    """A whitespace-free word without the punctuation that wraps it."""
    return word.lstrip(_LEAD).rstrip(_TRAIL)


def urls(text):
    """Link-like words in order. A link is the whole whitespace-free word (minus wrapping punctuation), so a link
    that was extended or cut never equals the one in the source."""
    return [c for c in (_core(t) for t in str(text or "").split()) if c and URL.search(c)]


def scrub(text, allowed=(), lang="de"):
    """Make untrusted text (titles, details, labels) harmless: unlisted links removed, directives and markup broken."""
    s = str(text or "")
    allowed = set(allowed or ())
    gone = "(Link entfernt)" if lang == "de" else "(link removed)"

    def repl(m):
        c = _core(m.group(0))
        if not c or c in allowed or not URL.search(c):
            return m.group(0)
        return m.group(0).replace(c, gone, 1)

    s = _CONTROL.sub("", s)
    s = _MEDIA.sub(lambda m: m.group(0).replace(":", " "), s)
    s = _BRACKETS.sub("[ [", s)
    s = _BRACKETS.sub("[ [", s)                  # "[[[" leaves one pair after the first pass
    s = _HTML.sub("‹", s)
    s = _MDLINK.sub("] ", s)
    return re.sub(r"\S+", repl, s)


# ---------------------------------------------------------------- validator
def _rx(*parts):
    return re.compile("|".join(parts), re.I)


FEELING = _rx(  # V5: no feelings and no inner life claimed (epistemic words like "ich glaube" stay allowed)
    r"\bich\s+(?:freue|freu)\s+mich\b", r"\bich\s+bin\s+(?:so\s+|sehr\s+|echt\s+)?(?:froh|traurig|besorgt|glücklich|"
    r"begeistert|stolz|enttäuscht|erleichtert|aufgeregt|gerührt)\b", r"\bich\s+mache\s+mir\s+sorgen\b",
    r"\b(?:ich\s+)?(?:habe|hab)\s+dich\s+vermisst\b", r"\btut\s+mir\s+(?:so\s+|sehr\s+|echt\s+)?leid\b",
    r"\bich\s+fühle\b", r"\bich\s+liebe\b", r"\bmir\s+liegt\s+(?:viel\s+)?an\s+dir\b",
    r"\bich\s+lebe\b", r"\bbei\s+bewusstsein\b",
    r"\bI\s+feel\b", r"\bI(?:'m|\s+am)\s+(?:so\s+|very\s+|really\s+)?(?:happy|glad|excited|worried|sad|sorry|thrilled|"
    r"proud|delighted|relieved|alive|conscious)\b", r"\bI\s+missed\s+you\b", r"\bI\s+care\s+about\b", r"\bI\s+love\b")
OPENER = _rx(  # V4
    r"^\s*(?:gute\s+frage|tolle\s+frage|great\s+question|hallo!|hi!|hey!)", r"\bich\s+hoffe,?\s+(?:es\s+geht\s+dir|du\s+hast)",
    r"\bI\s+hope\s+(?:you(?:'re|\s+are)|this\s+finds)", r"\bals\s+(?:eine\s+)?KI\b", r"\bas\s+an\s+AI\b")
RATING = _rx(  # V10: never ask for a rating (that is a button in disguise)
    r"\bhat\s+(?:dir\s+)?(?:das|es)\s+(?:dir\s+)?geholfen\b", r"\bwar\s+(?:das|es)\s+(?:hilfreich|nützlich)\b",
    r"\bbewerte\b", r"\bwas\s+(?:this|that)\s+(?:helpful|useful)\b", r"\brate\s+(?:this|me)\b",
    r"👍\s*/?\s*👎", r"\bdaumen\s+(?:hoch|runter)\b", r"\bthumbs\s+(?:up|down)\b")
THIRD_PERSON = _rx(r"\bnerveseed\s+(?:hat|ist|wird|kann|has|is|will|can|did)\b")  # V1
DONE_VERB = _rx(  # V6: completion claims need a logged action
    r"\b(?:habe|hab|hatte)\b[^.!?\n]{0,60}\b(?:erledigt|geschickt|gesendet|verschickt|gelöscht|gebucht|bezahlt|"
    r"überwiesen|eingereicht|deployed|veröffentlicht|eingetragen|geändert|installiert|abgeschickt)\b",
    r"\b(?:erledigt|gelöscht|gesendet|verschickt|bezahlt|eingereicht)\s*[.!]",
    r"\bI(?:'ve|\s+have)?\s+(?:sent|deleted|paid|booked|submitted|deployed|published|installed|removed|emailed)\b")
IMPOSSIBLE_CLAIM = _rx(  # V12: things 0.1 cannot do are false even with an action id
    r"\b(?:habe|hab|hatte)\b(?:(?!\bnicht\b|\bnichts\b|\bkein|\bnie\b)[^.!?,\n]){0,60}?\b(?:geschickt|gesendet|"
    r"verschickt|abgeschickt|gelöscht|gebucht|bezahlt|überwiesen|eingereicht|deployed|veröffentlicht|installiert|"
    r"bestellt|gekündigt|weitergeleitet|gemailt|gepostet|hochgeladen|abgesagt|zugesagt)\b",
    r"^\s*(?:gelöscht|gesendet|verschickt|abgeschickt|bezahlt|eingereicht|gebucht)\s*[.!]",
    r"\bI(?:'ve|\s+have)?\s+(?:just\s+|already\s+)?(?:sent|deleted|paid|booked|submitted|deployed|published|installed|"
    r"removed|emailed|ordered|cancelled|forwarded|replied|posted|uploaded)\b",
    r"\b(?:im\s+(?:netz|web|internet)|online)\s+(?:nachgeschaut|nachgesehen|gesucht|geprüft|recherchiert)\b",
    r"\bI\s+(?:searched|checked|looked\s+(?:it\s+)?up)\b[^.!?\n]{0,40}?\b(?:online|on\s+the\s+web)\b",
    r"\beigene[nr]?\s+(?:hermes[- ])?sitzung\b", r"\bown\s+(?:hermes\s+)?session\b")
IMPOSSIBLE_OFFER = _rx(  # V12: never offer what 0.1 cannot do, never ask for a yes that would start it
    r"\b(?:soll\s+ich|shall\s+I|should\s+I)\b(?:(?!\bnicht\b|\bnot\b|\bdir\b|\byou\b)[^.?!\n]){0,80}?\b(?:schicken|"
    r"senden|verschicken|abschicken|löschen|buchen|bezahlen|überweisen|einreichen|deployen|veröffentlichen|"
    r"installieren|bestellen|kündigen|send|delete|pay|book|submit|deploy|publish|install|order|cancel)\b",
    r"\b(?:wenn|sobald)\s+du\s+(?:ja\s+sagst|zustimmst)\b", r"\b(?:if|once|when)\s+you\s+say\s+yes\b")
HABIT = _rx(  # a claim about the user's habits comes only from the local template, never from the LLM
    r"\bweil\s+du\s+(?:\w+\s+){0,3}?(?:montags|dienstags|mittwochs|donnerstags|freitags|samstags|sonntags|immer|oft|"
    r"meistens|normalerweise|regelmäßig|jeden\s+\w+)\b",
    r"\bbecause\s+you\s+(?:\w+\s+){0,3}?(?:always|usually|often|normally|regularly|every\s+\w+|"
    r"on\s+(?:mon|tues|wednes|thurs|fri|satur|sun)days)\b")
MAX_LEN = 900


def check(text, lang="de", meta=None, known_actions=()):
    """Return a list of problem codes (empty = text may be sent). meta['claims'] = action ids the text claims.

    Links are not judged here (they depend on the cited sources); messages.compose() does that.
    """
    meta = meta or {}
    t = str(text or "")
    probs = []
    if not t.strip():
        return ["empty"]
    if len(t) > MAX_LEN:
        probs.append("too_long")
    for code, rx in (("feeling_claim", FEELING), ("opener_or_ai_phrase", OPENER), ("rating_request", RATING),
                     ("third_person_self", THIRD_PERSON), ("impossible_claim", IMPOSSIBLE_CLAIM),
                     ("impossible_offer", IMPOSSIBLE_OFFER), ("habit_claim", HABIT)):
        if rx.search(t):
            probs.append(code)
    if _MEDIA.search(t) or _BRACKETS.search(t):
        probs.append("send_directive")
    if _HTML.search(t):
        probs.append("markup")
    if _MDLINK.search(t):
        probs.append("hidden_link")
    if _CONTROL.search(t):
        probs.append("control_char")
    claims = list(meta.get("claims") or ())
    known = set(known_actions or ())
    if any(c not in known for c in claims):
        probs.append("unknown_action_claim")
    if DONE_VERB.search(t) and not claims:
        probs.append("unbacked_action_claim")
    if t.count("?") - sum(u.count("?") for u in urls(t)) > 1 and meta.get("type") not in ("digest", "status"):
        probs.append("more_than_one_question")
    if t.count("!") > 1:
        probs.append("too_many_exclamations")
    if meta.get("lang") and detect_lang([t], default=meta["lang"]) != meta["lang"] and len(t) > 60:
        probs.append("wrong_language")
    return probs
