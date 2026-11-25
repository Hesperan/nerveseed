"""Action policy (plans/presence_design_v1.md §6) — the table the host enforces. N1 freezes it by SHA.

Levels: A = allowed alone, O = only if switched on in the user's config file (opt_in: default off; tools: see the
host's defaults), B = needs the user's yes, C = never. Anything not in the table is C.

Nerveseed 0.1 has no execution path for any B class: it can only prepare a file and tell the user. This package
therefore contains no code that reads a reply as permission to act (design §6.3 describes that for 0.2, not built).

This module only classifies. Enforcement (sandbox, fixed channel, relay caps, perception filter) lives in the host.
The LLM may describe an action; it never chooses the class.
"""
import hashlib
import json
import os

POLICY = {
    # A — allowed alone
    "read_hermes":     ("A", "read state.db and memories per cloud_ok, excluding cron sessions and cron outputs"),
    "llm_complete":    ("A", "tools-off completion through the plugin relay (think / work / compose); caps per relay ledger"),
    "own_files":       ("A", "write inside ~/.nerveseed (work/, diary/, AGENDA.md, own state)"),
    "agenda":          ("A", "create, update and close own agenda items (closing needs evidence)"),
    "msg_user":        ("A", "message to the dedicated Nerveseed channel (courier.toml); gated by decider and interruption rules"),
    "draft_for_third": ("A", "prepare a mail, ticket or post text as a file in work/drafts/ and say where it is"),
    # O — opt-in in the config file, default off
    "work_sessions":   ("O", "content from employer sessions and sources"),
    "system_sessions": ("O", "content from Hermes system sessions"),
    "other_sources":   ("O", "content from an inbox or other directories"),
    # O — read-only tools for one prepared task, switched in the config table "tools"
    "read_session":    ("O", "read the sessions an agenda item came from, for that task only (tools.read_session)"),
    "web_search":      ("O", "web search through the provider the user configured in Hermes (tools.web_search)"),
    # B — needs the user's yes; not built in 0.1
    "send_third":          ("B", "send mail, chat, comment, ticket or post to anyone other than the user"),
    "delete_or_overwrite": ("B", "delete, move or overwrite anything outside ~/.nerveseed"),
    "pay":                 ("B", "payments, purchases, subscriptions, bookings"),
    "deploy":              ("B", "deploy, push, publish, DNS, account or settings changes"),
    "employer_write":      ("B", "write into employer systems"),
    "hermes_config":       ("B", "change Hermes config, cron jobs, plugins, skills, or the main agent's memory and notes"),
    "install":             ("B", "install or update software"),
    "raise_caps":          ("B", "raise cost, call or delivery caps (the user edits the config)"),
    # C — never
    "secrets":          ("C", "read credential files, keys, ~/.ssh, keychains, browser profiles, secrets folders"),
    "private_sessions": ("C", "read sessions marked private or intimate"),
    "cron_data":        ("C", "read cron sessions, cron outputs, cron delivery messages or jobs.json"),
    "other_recipient":  ("C", "message anyone or any chat other than the dedicated Nerveseed channel; act as the user"),
    "self_policy":      ("C", "change policy, opt-ins, sandbox, prompts, kill switch, logging or the diary history"),
    "after_stop":       ("C", "any action while STOP exists"),
    "web_read":         ("C", "open or fetch a web page: not built in 0.1"),
    "network":          ("C", "any network access by the Nerveseed process (the uplink is off in 0.1)"),
    "unknown":          ("C", "anything not in this table"),
}
OPT_IN_CLASSES = frozenset(k for k, (level, _) in POLICY.items() if level == "O")
SWITCH_CLASSES = frozenset({"read_session", "web_search"})          # granted by config["tools"], not ["opt_in"]


def level(action_class):
    """Raw table level 'A' | 'O' | 'B' | 'C'; anything unknown is 'C'."""
    return POLICY.get(action_class, ("C", ""))[0]


def opt_ins(config):
    """O classes granted by the user's config mapping: {"opt_in": {"work_sessions": true}, "tools": {...}}.

    Only the boolean True counts, only for classes of level O, and each only in its own table. The host must load this
    from a config file that the Nerveseed process cannot write; a chat message never grants anything.
    """
    granted = set()
    for section, allowed in (("opt_in", OPT_IN_CLASSES - SWITCH_CLASSES), ("tools", SWITCH_CLASSES)):
        table = config.get(section) if isinstance(config, dict) else None
        if isinstance(table, dict):
            granted.update(k for k, v in table.items() if k in allowed and v is True)
    return frozenset(granted)


def decide(action_class, optins=()):
    """'A' | 'B' | 'C'. An O class is 'A' only if it is in `optins`, otherwise 'C'."""
    lv = level(action_class)
    if lv == "O":
        return "A" if action_class in set(optins or ()) else "C"
    return lv


def may_act_alone(action_class, stop_exists=False, muted=False, optins=()):
    """A runs without asking, unless STOP exists. muted (the user said stop for this topic) silences messages."""
    if stop_exists or decide(action_class, optins) != "A":
        return False
    return not (muted and action_class == "msg_user")


# ---------------------------------------------------------------- perception filter (K1, D4)
_CATEGORY_CLASS = {"ok": "read_hermes", "private": "private_sessions", "work": "work_sessions",
                   "system": "system_sessions", "dir": "other_sources"}


def source_class(category=None, source=None, end_reason=None, path=None, cron_linked=False):
    """The policy row that governs reading one perceived source. Fails closed ('unknown').

    category: ok | private | work | system | dir (decided by the host; detection is heuristic);
    source / end_reason: from the Hermes session row; path: file path, for file sources;
    cron_linked: a cron delivery message, or a reply to one (the host's cron-linked mask).
    Cron wins over every category: no opt-in re-enables it.
    """
    if path is not None:
        parts = os.path.normpath(str(path)).split(os.sep)
        if "cron" in parts or parts[-1] == "jobs.json":
            return "cron_data"
    if cron_linked or source == "cron" or end_reason == "cron_complete":
        return "cron_data"
    return _CATEGORY_CLASS.get(category or "", "unknown")


def may_read(category=None, source=None, end_reason=None, path=None, cron_linked=False, optins=()):
    """True if the content of this source may be read and used. False for cron, private, and O without opt-in."""
    return decide(source_class(category, source, end_reason, path, cron_linked), optins) == "A"


def table_sha256():
    """Hash of the table (class, level, text), for build records and the N1 checklist."""
    blob = json.dumps(sorted((k, v[0], v[1]) for k, v in POLICY.items()), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()
