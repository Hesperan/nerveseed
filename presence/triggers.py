"""Initiative triggers (plans/presence_design_v1.md §4): pure predicates on agenda state.

A trigger makes an item *eligible* for contact or own work; the decider (mind / bandit) and the host's interruption
rules decide. No predicate uses the time of day — only item deadlines, gaps in the user's activity and agenda changes.
item: dict-like agenda row (+ optional fields). ctx: dict with now, present, gap_before_activity_s, away_s,
held_items, open_questions, anticipation_p, theta_a, thread_median_gap_s (per item id).
"""
import time

H = 3600.0
DAY = 86400.0


def _g(row, k, default=None):
    try:
        v = row[k]
    except (KeyError, IndexError, TypeError):
        return default
    return default if v is None else v


def lead_time(item, now):
    due = _g(item, "due_at")
    if due is None:
        return None
    same_day = time.localtime(due)[:3] == time.localtime(now)[:3]
    return 2 * H if same_day else DAY


def eligible(item, ctx):
    now = ctx["now"]
    st = _g(item, "status", "open")
    if st in ("done", "dropped"):
        return []
    out = []
    changed = _g(item, "updated_at", _g(item, "created_at", now))
    told = _g(item, "told_at")
    not_told_since_change = told is None or told < changed
    # Only the user's reply moves next_look_at later than the item's creation. "Not now" (snoozed): nothing until then.
    # "That is wrong" (not snoozed, replied after the last message): nothing until this item is told again.
    look = _g(item, "next_look_at", 0)
    if look > now or (st != "snoozed" and told is not None and look > told):
        return []
    # T1 due
    due = _g(item, "due_at")
    if due is not None and not_told_since_change:
        lt = lead_time(item, now)
        if due - now <= lt:
            out.append("T1")
    # T2 result ready
    if _g(item, "result_handle") and _g(item, "origin") == "user" and (told is None or told < _g(item, "result_at", changed)):
        out.append("T2")
    # T3 stalled user thread
    if _g(item, "origin") == "user" and _g(item, "kind") in ("thread", "commitment", "intention") and ctx.get("present"):
        med = (ctx.get("thread_median_gap_s") or {}).get(_g(item, "id"), DAY / 2)
        if now - changed > max(DAY, 2 * med) and (told is None or now - told > DAY):
            out.append("T3")
    # T4 watch matched
    if _g(item, "kind") == "watch" and _g(item, "matched_at") and (told is None or told < _g(item, "matched_at")):
        out.append("T4")
    # T5 blocked on the user: at most one open question/permission. A question is re-asked once after 24 h; a
    # permission is asked once only (0.1 cannot use a second answer).
    needs = _g(item, "needs")
    if needs in ("decision", "yes"):
        asked = _g(item, "asked_count", 0)
        last = _g(item, "asked_at")
        if asked == 0 and ctx.get("open_questions", 0) == 0:
            out.append("T5")
        elif needs == "decision" and asked == 1 and last is not None and now - last >= DAY \
                and ctx.get("open_questions", 0) <= 1:
            out.append("T5")
    # T8 anticipated need with a prepared result
    if _g(item, "kind") == "intention" and _g(item, "origin") == "anticipated" and _g(item, "result_handle") \
            and ctx.get("anticipation_p", {}).get(_g(item, "id"), 0.0) >= ctx.get("theta_a", 0.6):
        out.append("T8")
    return out


def session_triggers(ctx):
    """Triggers that concern the whole contact, not one item: T6 day start, T7 return."""
    out = []
    if ctx.get("gap_before_activity_s", 0) >= 5 * H and ctx.get("held_items", 0) >= 1 and ctx.get("present"):
        out.append("T6")
    if ctx.get("away_s", 0) >= 3 * H and ctx.get("own_results_while_away", 0) >= 1 and ctx.get("present"):
        out.append("T7")
    return out


TYPE_FOR = {"T1": "heads_up", "T2": "report", "T3": "follow_up", "T4": "heads_up", "T5": "question",
            "T6": "digest", "T7": "report", "T8": "report", "T9": "ack"}


def message_type(code, item=None):
    """Message kind for a trigger. An item that would need a yes becomes a permission message, not a question."""
    if code == "T5" and item is not None and _g(item, "needs") == "yes":
        return "permission"
    return TYPE_FOR[code]
