"""Redaction of everything that may go to the LLM, and the output filter for drafts (N2 architecture §3, §5, §8).

Inbound (redact): secret-like strings are masked before an excerpt is stored or sent. Over-masking is accepted.
Outbound (check_draft): a draft that still contains a secret-like string is refused, and the caller sets STOP.
Patterns: API keys/tokens (incl. the prototype's sk-ant pattern), private-key blocks, bearer/basic auth headers,
JWT-like strings, password assignments, IBAN-like and card-like numbers, e-mail addresses.
"""
import re

MASK = "[redacted]"

SECRET_PATTERNS = [
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}"),                                  # Anthropic (wk.TOKEN_MUSTER)
    re.compile(r"nsproxy-[0-9a-f]{16,}"),                                      # our own proxy token
    re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"),                                   # OpenAI-style
    re.compile(r"\b(?:ghp|gho|ghs|ghu|github_pat)_[A-Za-z0-9_]{20,}"),         # GitHub
    re.compile(r"\bxox[abposr]-[A-Za-z0-9\-]{10,}"),                           # Slack
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),                                       # AWS access key id
    re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}"),                                  # Google API key
    re.compile(r"\b\d{8,10}:AA[0-9A-Za-z_\-]{30,}"),                           # Telegram bot token
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)", re.S),
    re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{5,}"),   # JWT
    re.compile(r"(?i)\b(?:authorization|bearer|basic)\s*[:=]?\s+[A-Za-z0-9._~+/=\-]{12,}"),
    re.compile(r"(?i)\b(?:password|passwort|passwd|pwd|secret|token|api[_-]?key)\b\s*[:=]\s*\S+"),
]
PERSONAL_PATTERNS = [
    re.compile(r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){3,7}(?:\s?[A-Z0-9]{1,3})?\b"),   # IBAN-like
    re.compile(r"\b(?:\d[ \-]?){13,19}\b"),                                         # card-like digit runs
    re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"),               # e-mail
]


def redact(text, limit=600, personal=True):
    """Mask secret-like (and by default personal) strings, collapse whitespace, cut to `limit` chars."""
    if not text:
        return ""
    s = str(text)
    for p in SECRET_PATTERNS:
        s = p.sub(MASK, s)
    if personal:
        for p in PERSONAL_PATTERNS:
            s = p.sub(MASK, s)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > limit:
        s = s[: max(0, limit - 1)] + "…"
    return s


def redact_lines(text, limit=4000):
    """Like redact() for a result file: secret-like strings masked, line breaks kept."""
    s = str(text or "")
    for p in SECRET_PATTERNS:
        s = p.sub(MASK, s)
    return s[:limit]


def has_secret(text):
    return any(p.search(text or "") for p in SECRET_PATTERNS)


# What the Hermes send path *interprets* in a message body (Hermes 0.22, tools/send_message_tool.py ->
# gateway/platforms/base.py extract_media, tools/send_message_senders.py _telegram_format, adapter format_message).
# A hit refuses the whole message. Same re.I semantics as Hermes (matches U+0130/U+0131/U+017F/U+212A too).
DIRECTIVES = [
    ("media attachment directive", re.compile(r"media\s*:", re.I)),          # MEDIA:<path> uploads a local file
    ("double-bracket directive", re.compile(r"\[\[")),                        # [[as_document]], [[audio_as_voice]]
    ("html parse mode", re.compile(r"<[a-zA-Z/!]")),                          # any tag switches Telegram to HTML
    ("markdown link", re.compile(r"\]\(")),                                   # hides the real URL behind a label
    ("control character", re.compile(r"[\x00-\x08\x0b-\x1f\x7f​-‏‪-‮⁦-⁩]")),
]
# Telegram turns these into links (and its servers may fetch a preview = an outbound channel for injected text).
LINKS = [
    ("url", re.compile(r"(?i)\b(?:[a-z][a-z0-9+.\-]{1,20}://|www\.|mailto:|tg:)\S*")),
    ("domain-like", re.compile(r"(?<=[^\W_])[.。．｡](?=[^\W\d_]{2})")),
    ("ip address", re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")),
]
ONE_DOT_LEADER = "․"                                                     # looks like a dot, never links


def defang(text):
    """For text composed from model output: drop URLs, make domain-like words and IPs non-clickable."""
    t = LINKS[0][1].sub("(link removed)", str(text or ""))
    t = LINKS[1][1].sub(ONE_DOT_LEADER, t)
    return LINKS[2][1].sub(lambda m: m.group(0).replace(".", ONE_DOT_LEADER), t)


def check_draft(text, limit=900):
    """Returns (ok, reason). Refuses secrets, empty / over-long text, shell commands, send-path directives and links."""
    t = (text or "").strip()
    if not t:
        return False, "empty"
    if has_secret(t):
        return False, "secret-like string in draft"
    if len(t) > limit:
        return False, "too long (%d > %d)" % (len(t), limit)
    if re.search(r"(?m)^\s*(?:\$ |sudo |curl |rm -|chmod |ssh )", t):
        return False, "shell command in draft"
    for name, p in DIRECTIVES + LINKS:
        if p.search(t):
            return False, name
    return True, ""
