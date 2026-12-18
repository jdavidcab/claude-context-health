"""Operational actions for each recommendation, and the continuity-document overlays.

Deterministic and local: maps the engine's state (and its cause) to the command or skill the user should run,
and recognises this session's registered, still-valid /session-checkpoint and /session-handoff documents. It never
changes the engine's rules and never lowers its state: it only shows that the recommended action was done
(CONTINUITY SAVED, HANDOFF READY), that it must be redone (UPDATE HANDOFF), or what the next step is.
"""
import os

from . import config

CHECKPOINT_SKILL = "session-checkpoint"
HANDOFF_SKILL = "session-handoff"
SAVED = "CONTINUITY SAVED"
HANDOFF_READY = "HANDOFF READY"
UPDATE_HANDOFF = "UPDATE HANDOFF"
RESTORE = "/clear → /session-handoff resume"
CONTINUE_OR_RESTORE = "continue here, or " + RESTORE
WAIT_AGENTS = "wait for background agents to finish first"


def skill_available(name, cwd=None):
    """A personal skill, or a project skill in the session's cwd (both are invocable as /name)."""
    dirs = [os.path.join(config.claude_dir(), "skills", name)]
    if cwd:
        dirs.append(os.path.join(cwd, ".claude", "skills", name))
    return any(os.path.isfile(os.path.join(d, "SKILL.md")) for d in dirs)


def continuity(st, cfg, result=None, kind="checkpoint"):
    """Status of this session's continuity document of one kind (checkpoint | handoff): dict(status, reason, ck).

    status: none | fresh | stale | inherited. Only a document registered for this session counts; it stops
    counting when its file is gone or changed, after a later own compaction, or after the context grew
    >= <kind>_refresh_growth_pp of the auto-compact window since it was written. Time alone never ages it."""
    ck = st.get(kind)
    if not ck:
        inh = st.get("inherited_" + kind)
        if inh:
            return {"status": "inherited", "reason": "the parent session's %s is not this fork's" % kind, "ck": inh}
        return {"status": "none", "reason": "", "ck": None}
    try:
        s = os.stat(ck["path"])
        if s.st_size != ck.get("size") or s.st_mtime_ns != ck.get("mtime_ns"):
            return {"status": "stale", "reason": "%s file changed since validation" % kind, "ck": ck}
    except OSError:
        return {"status": "stale", "reason": "%s file missing" % kind, "ck": ck}
    ref = min(ck["ts"], ck.get("doc_ts") or ck["ts"])
    later = [c for c in st.get("compactions") or [] if not c.get("inherited") and c["ts"] > ref]
    if later:
        return {"status": "stale", "reason": "%d compaction(s) since the %s" % (len(later), kind), "ck": ck}
    sample = st.get("last_sample")
    ac = (result or {}).get("ac_window")
    if sample and ac and ck.get("ctx_tokens") and not (result or {}).get("stale"):
        grew = 100.0 * (sample["tokens"] - ck["ctx_tokens"]) / ac
        if grew >= cfg[kind + "_refresh_growth_pp"]:
            return {"status": "stale", "reason": "context +%d pp since the %s" % (round(grew), kind), "ck": ck}
    return {"status": "fresh", "reason": "", "ck": ck}


def backfill_checkpoint(st):
    """A document registered while the context measurement was stale (right after /compact) gets its baseline
    from the first fresh sample after it, so the growth rule still applies."""
    sample = st.get("last_sample")
    for kind in ("checkpoint", "handoff"):
        ck = st.get(kind)
        if ck and ck.get("ctx_tokens") is None and sample and sample["ts"] > ck["ts"] and not st.get("stale_since") \
                and not st.get("pending_compact"):
            ck["ctx_tokens"] = sample["tokens"]
            ck["ctx_source"] = "first status line sample after registration"


def _handoff_route(cwd):
    if skill_available(HANDOFF_SKILL, cwd):
        return "/session-handoff → /clear → /session-handoff resume"
    return "write a handoff note (/session-handoff not installed) → /clear"


def _handoff_cmd(cwd):
    return "/session-handoff" if skill_available(HANDOFF_SKILL, cwd) else \
        "write a handoff note (/session-handoff not installed)"


def decide(st, result, cfg, now):
    """Return dict(state, color, command, when, extra, note, continuity, handoff) for display and reports.

    command: what to type (None when nothing to do); when: short qualifier; extra: an additional caution;
    note: a short status-line tag (e.g. "handoff ready 2m ago"). Overlays never lower the engine's state:
    PREPARE CHECKPOINT -> CONTINUITY SAVED (own fresh checkpoint or handoff), PREPARE HANDOFF -> HANDOFF READY
    (own fresh handoff) or UPDATE HANDOFF (own handoff outdated). NEW SESSION ADVISED and CRITICAL keep their
    name; a fresh handoff only changes their next step to restoring it."""
    state = result["state"]
    cwd = st.get("cwd")
    cont = continuity(st, cfg, result, "checkpoint")
    hand = continuity(st, cfg, result, "handoff")
    out = {"state": state, "color": result["color"], "command": None, "when": "", "extra": "", "note": "",
           "continuity": cont, "handoff": hand}
    ready = hand["status"] == "fresh" and skill_available(HANDOFF_SKILL, cwd)
    h_age = _short_age(max(0, now - _saved_at(hand["ck"]))) if hand["status"] == "fresh" else ""
    if state == "PREPARE CHECKPOINT":
        if cont["status"] == "fresh" or hand["status"] == "fresh":
            which = "checkpoint" if cont["status"] == "fresh" else "handoff"
            age = _short_age(max(0, now - _saved_at((cont if which == "checkpoint" else hand)["ck"])))
            out.update(state=SAVED, color="green", command="continue working",
                       when="%s saved %s ago" % (which, age), note="%s ago" % age)
        elif skill_available(CHECKPOINT_SKILL, cwd):
            out["command"] = "/session-checkpoint"
            out["when"] = ("update: " + cont["reason"]) if cont["status"] in ("stale", "inherited") \
                else "at the next task boundary, then keep working"
        else:
            out["command"] = "write decisions/state down (/session-checkpoint not installed)"
    elif state == "EVALUATE COMPACT":
        out["command"] = "/compact <what to keep>"
        out["when"] = "at the next task boundary"
    elif state == "PREPARE HANDOFF":
        if ready:
            out.update(state=HANDOFF_READY, color="green", command=CONTINUE_OR_RESTORE, extra=WAIT_AGENTS,
                       when="handoff saved %s ago" % h_age, note="saved %s ago" % h_age)
        elif hand["status"] == "stale":
            out.update(state=UPDATE_HANDOFF, command=_handoff_cmd(cwd), when="update: " + hand["reason"])
        else:
            out["command"] = _handoff_cmd(cwd)
            out["when"] = ("update: " + hand["reason"]) if hand["status"] == "inherited" \
                else "then continue here or start fresh"
    elif state == "NEW SESSION ADVISED":
        _route(out, cwd, hand, ready, h_age, "validate the handoff before /clear")
    elif state == "CRITICAL":
        fired = set(result.get("fired_states") or ())
        total = result["history"]["total"]  # inherited summaries count, as in the engine's band-3 rule
        if total >= cfg["compactions_checkpoint"] or fired & {"PREPARE HANDOFF", "NEW SESSION ADVISED"}:
            _route(out, cwd, hand, ready, h_age, "auto-compact imminent")
        else:
            out["command"] = "/compact <what to keep>"
            out["when"] = "now: auto-compact imminent"
            if ready:
                out["note"] = "handoff ready %s ago" % h_age
    return out


def _route(out, cwd, hand, ready, h_age, when):
    """Start-fresh route: restore the handoff when this session's own handoff is ready, else write it first."""
    out["extra"] = WAIT_AGENTS
    if ready:
        out.update(command=RESTORE, when="handoff saved %s ago" % h_age, note="handoff ready %s ago" % h_age)
    else:
        out["command"] = _handoff_route(cwd)
        if hand["status"] == "stale":  # short: it follows the route and the agents caution on one line
            out["when"] = "handoff outdated: " + hand["reason"].replace(" since the handoff", "")
        elif hand["status"] == "inherited":
            out["when"] = "the handoff is the parent session's"
        else:
            out["when"] = when


def _saved_at(ck):
    """When the document was written (its last own write), not when it was registered."""
    return min(ck["ts"], ck.get("doc_ts") or ck["ts"])


def _short_age(s):
    if s < 60:
        return "%ds" % s
    if s < 3600:
        return "%dm" % (s // 60)
    if s < 86400:
        return "%dh" % (s // 3600)
    return "%dd" % (s // 86400)
