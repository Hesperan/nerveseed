"""Local reply classifier (no LLM) + acks (plans/presence_design_v1.md §5).

Natural-language replies are the feedback channel ("lass das" is a signal, not a button). classify() gives a fine
intent + optional digest item number; to_signal_intent() maps it to the host's set
(positive | neutral | question | not_now | stop). ack() is the one-line answer that states the consequence.

A reply never authorises an action. An agreeing reply and a thank-you are the same signal ("positive"); 0.1 has no
code that could act on either.
"""
import re

from . import voice
from .messages import TOPICS

_ORD = {"erste": 1, "ersten": 1, "zweite": 2, "zweiten": 2, "dritte": 3, "dritten": 3, "vierte": 4, "vierten": 4,
        "fünfte": 5, "fünften": 5, "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5}

# precedence = order of this list
_RULES = [
    ("kill", r"\bstop+\s+nerveseed\b|\bnerveseed\s+stop+\b|\bnerveseed\s+aus\b"),
    ("status_request", r"\bwas\s+machst\s+du(?:\s+gerade)?\b|\bwas\s+hast\s+du\s+(?:heute\s+)?(?:gemacht|erledigt)\b|"
                       r"\bwhat\s+are\s+you\s+(?:doing|working\s+on)\b|\bwhat\s+did\s+you\s+do\b"),
    ("stop_domain", r"\bnie\s+wieder\b|\bhör\s+auf\s+mit\b|"
                    r"(?:^\s*(?:(?:bitte|ab\s+jetzt|ok|okay)[,\s]+)*|\bschick\w*\s+(?:mir\s+)?)"
                    r"keine\s+(?!(?:zeit|lust|ahnung|idee)\b)[\w\-]+(?:\s+[\w\-]+)?\s+mehr\b|"
                    r"\bnever\s+again\b|\bstop\s+sending\b|\bno\s+more\s+\w+"),
    ("stop_item", r"\blass\s+(?:das|es|mal)\b|\bnicht\s+das\b|\bbrauch(?:e)?\s+ich\s+nicht\b|\bnervt?\b|\bstop+\b|"
                  r"\bnot\s+that\b|\bdon'?t\s+need\b|\bunnötig\b|\bspar\s+dir\b"),
    ("done_already", r"\bhab(?:e)?\s+ich\s+(?:schon|bereits)\b|\bschon\s+(?:erledigt|gemacht|passiert)\b|"
                     r"\bist\s+(?:schon\s+)?erledigt\b|\balready\s+(?:done|did|handled)\b|\bdid\s+it\s+already\b"),
    # a question that starts with a question word is a question, even if it mentions "morgen" or "later"
    ("engage", r"^\s*(?:wieso|warum|weshalb|was|welche[rsmn]?|wann|wo|wie|wer|why|what|which|when|where|how|who)\b"
               r"[^\n]*\?\s*$"),
    ("not_now", r"\bspäter\b|\bnicht\s+jetzt\b|\bgleich\b|(?<!guten )(?<!heute )(?<!gestern )\bmorgen\b|"
                r"\bheute\s+abend\b|\blater\b|\bnot\s+now\b|\btomorrow\b"),
    ("correction", r"\bstimmt\s+nicht\b|\bfalsch\b|\bnicht\s+richtig\b|\bdas\s+ist\s+nicht\b|\bwrong\b|"
                   r"\bthat'?s\s+not\b|\bnot\s+correct\b"),
    ("decline", r"^\s*(?:nein|nö|ne|no|nope)\b|\blieber\s+nicht\b|\bauf\s+keinen\s+fall\b|\bbesser\s+nicht\b"),
    ("positive", r"^\s*(?:ja|jep|jo|klar|gerne?|passt|okay|ok|yes|yep|sure)\b(?![^\n]*\?)|"
                 r"\bdanke\b|\bsuper\b|\bperfekt\b|\btop\b|\bklasse\b|\bgut\s+zu\s+wissen\b|\bthanks?\b|\bgreat\b|"
                 r"\bnice\b|\bperfect\b|👍|🙏"),
]
_COMPILED = [(k, re.compile(p, re.I)) for k, p in _RULES]

SIGNAL = {"positive": "positive", "engage": "question", "status_request": "question", "not_now": "not_now",
          "stop_item": "stop", "stop_domain": "stop", "kill": "stop",
          "decline": "neutral", "done_already": "neutral", "correction": "neutral", "other": "neutral"}


def _item_number(t, n_items):
    if not n_items:
        return None
    m = re.match(r"^\s*(?:zu\s+|nr\.?\s*|punkt\s+|#)?(\d)\b", t) or re.search(r"\b(?:punkt|nr\.?|nummer|#)\s*(\d)\b", t)
    if m and 1 <= int(m.group(1)) <= n_items:
        return int(m.group(1))
    for w, n in _ORD.items():
        if re.search(r"\b%s\b" % w, t) and n <= n_items:
            return n
    return None


def classify(text, lang="de", n_items=0):
    """-> {intent, confidence, item_n}. Rule-based, DE+EN; confidence is a fixed per-rule prior, not a probability."""
    t = str(text or "").strip()
    low = t.lower()
    item_n = _item_number(low, n_items)
    if not t:
        return {"intent": "other", "confidence": 0.0, "item_n": None}
    for intent, rx in _COMPILED:
        if rx.search(low):
            conf = 0.8 if intent in ("kill", "stop_item", "stop_domain", "done_already", "status_request") else 0.6
            return {"intent": intent, "confidence": conf, "item_n": item_n}
    if "?" in t:
        return {"intent": "engage", "confidence": 0.5, "item_n": item_n}
    return {"intent": "other", "confidence": 0.3, "item_n": item_n}


def to_signal_intent(intent):
    return SIGNAL.get(intent, "neutral")


_ACK = {
    "de": {
        "positive_b": "Verstanden. Ausführen kann ich das in dieser Version nicht; der vorbereitete Schritt liegt in "
                      "{handle}.",
        "stop_item": "Okay, {what} schicke ich dir nicht mehr ungefragt.",
        "stop_domain": "Okay, zum Thema {domain} schreibe ich dir erst wieder, wenn du danach fragst.",
        "stop_domain_plain": "Okay, dazu schreibe ich dir erst wieder, wenn du danach fragst.",
        "done_already": "Gut, dann ist {what} zu.",
        "which": "Welche Nummer aus der Liste meinst du?",
        "stop_list": "Okay, die Punkte aus dieser Liste schicke ich dir nicht mehr ungefragt.",
        "not_now": "Ich komme {when} nochmal darauf zurück.",
        "correction": "Mein Fehler bei {what}. Ich prüfe das nochmal und schreibe nur, wenn sich etwas ergibt.",
        "decline": "Okay, dann lasse ich {what}.",
    },
    "en": {
        "positive_b": "Understood. This version cannot carry it out; the prepared step is in {handle}.",
        "stop_item": "Okay, I won't send you {what} unasked any more.",
        "stop_domain": "Okay, I'll only write about {domain} again when you ask.",
        "stop_domain_plain": "Okay, I'll only write about that again when you ask.",
        "done_already": "Good, then {what} is closed.",
        "which": "Which number from the list do you mean?",
        "stop_list": "Okay, I won't send you the items on that list unasked any more.",
        "not_now": "I'll come back to it {when}.",
        "correction": "My mistake on {what}. I'll re-check and only write if something comes of it.",
        "decline": "Okay, I'll leave {what}.",
    },
}


def ack(intent, item=None, lang="de", b_action=False, when=None):
    """One-line acknowledgement stating the consequence, or None.

    None: thanks / agreement (answering every thanks is noise), questions and status requests (answered with the
    "answer" / "status" message), "other", and "kill": nothing is sent while STOP exists.
    b_action: the reply refers to a permission message; then agreement gets the honest "cannot carry it out" line.
    item {"ambiguous": True}: a reply to a list without a number. stop_item then covers the whole list;
    done_already, decline and correction change nothing and are answered with "which number?".
    when: relative time phrase of the host's actual next look (voice.rel_time), if it has one.
    """
    table = _ACK.get(lang, _ACK["en"])
    key = "positive_b" if intent == "positive" and b_action else intent
    tpl = table.get(key)
    if not tpl:
        return None
    item = item or {}
    de = lang == "de"
    if item.get("ambiguous"):
        if intent in ("done_already", "decline", "correction"):
            return table["which"]
        if intent == "stop_item":
            return table["stop_list"]

    def clean(s):
        return voice.scrub(s, (), lang) if s else s

    what = clean(item.get("title")) or ("das" if de else "that")
    handle = clean(item.get("handle"))
    topic = TOPICS.get(item.get("domain") or "")
    label = clean(item.get("domain_label")) or (topic[0 if de else 1] if topic else clean(item.get("title")))
    if key == "stop_domain" and not label:
        tpl = table["stop_domain_plain"]
    return tpl.format(what=what, domain=label,
                      handle=("**%s**" % handle.strip("*")) if handle else
                      ("deinem Arbeitsordner" if de else "your workspace"),
                      when=when or ("später" if de else "later"))
