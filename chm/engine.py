"""Deterministic, rule-based recommendation engine.

Every rule that fires contributes (severity, reason). The recommendation is the
highest severity that fired; all fired reasons are reported. No scores, no model
calls. Thresholds are local heuristics (see docs/DECISIONS.md), not Anthropic rules.
"""
from . import collector

STATES = [
    "INSUFFICIENT DATA",   # -1 handled separately
    "CONTINUE",
    "MONITOR",
    "PREPARE CHECKPOINT",
    "EVALUATE COMPACT",
    "PREPARE HANDOFF",
    "NEW SESSION ADVISED",
    "CRITICAL",
]
SEV = {name: i for i, name in enumerate(STATES)}
COLOR = {
    "INSUFFICIENT DATA": "grey", "CONTINUE": "green", "MONITOR": "yellow",
    "PREPARE CHECKPOINT": "orange", "EVALUATE COMPACT": "orange", "PREPARE HANDOFF": "orange",
    "NEW SESSION ADVISED": "red", "CRITICAL": "red",
}
ACTION = {
    "INSUFFICIENT DATA": "waiting for the first measured API response",
    "CONTINUE": "keep working",
    "MONITOR": "keep working; prefer finishing the current task in this session",
    "PREPARE CHECKPOINT": "at the next task boundary: commit or write down decisions/state",
    "EVALUATE COMPACT": "at the next task boundary: /compact <what to keep> (before auto-compact picks the moment)",
    "PREPARE HANDOFF": "run /session-handoff, then continue or start fresh "
                       "(let running background agents finish first: their results land in this session)",
    "NEW SESSION ADVISED": "run /session-handoff, then /clear (or a new session) and resume from it "
                           "(wait for running background agents first; the monitor cannot see them)",
    "CRITICAL": "auto-compact is imminent: finish the step, then /compact <focus> or /session-handoff",
}


def _band(pct, prev_band, cfg):
    thresholds = [cfg["monitor_pct"], cfg["checkpoint_pct"], cfg["evaluate_compact_pct"], cfg["critical_pct"]]
    raw = 0
    for i, t in enumerate(thresholds, start=1):
        if pct >= t:
            raw = i
    if prev_band and raw < prev_band and pct >= thresholds[prev_band - 1] - cfg["hysteresis_pp"]:
        return prev_band, thresholds
    return raw, thresholds


def reduction_pct(c):
    if c.get("pre_tokens") and c.get("post_context"):
        return round(100.0 * (1 - c["post_context"] / float(c["pre_tokens"])), 1)
    return None


def history_metrics(st):
    comps = st.get("compactions") or []
    own = [c for c in comps if not c.get("inherited")]
    inh = [c for c in comps if c.get("inherited")]
    m = {
        "total": len(comps), "own": len(own), "inherited": len(inh),
        "manual": sum(1 for c in comps if c.get("kind") == "manual"),
        "auto": sum(1 for c in comps if c.get("kind") == "auto"),
        "idle": sum(1 for c in comps if c.get("kind") == "idle"),
        "last": comps[-1] if comps else None,
        "last_reduction": reduction_pct(comps[-1]) if comps else None,
    }
    m["reductions"] = [reduction_pct(c) for c in comps]
    est = collector.ac_window_estimate(st)
    m["residuals"] = [
        c.get("post_pct") if c.get("post_pct") is not None
        else (round(c["post_context"] * 100.0 / est, 1) if est and c.get("post_context") else None)
        for c in comps
    ]
    m["intervals_min"] = [
        round((b["ts"] - a["ts"]) / 60.0, 1) for a, b in zip(own, own[1:]) if a.get("ts") and b.get("ts")
    ]
    return m


def _low_reduction_streak(comps, est, cfg):
    """Consecutive most-recent compactions that started large and still recovered too little."""
    streak = 0
    for c in reversed(comps):
        r = reduction_pct(c)
        if r is None or r >= cfg["min_reduction_pct"]:
            break
        if not est or c["pre_tokens"] * 100.0 / est < cfg["reduction_rule_min_pre_pct"]:
            break  # small-session compaction: overhead dominates, not evidence of thrashing
        streak += 1
    return streak


def _rising_residual(residuals, rise_pp):
    vals = [r for r in residuals if r is not None][-3:]
    if len(vals) < 3:
        return False
    return vals[0] < vals[1] < vals[2] and vals[2] - vals[0] >= rise_pp


def _rapid(st, minutes):
    # Only automatic (non-idle) compactions: manual ones are deliberate, idle ones are not pressure.
    own = [c for c in st.get("compactions") or [] if not c.get("inherited") and c.get("kind") == "auto"]
    if len(own) < 2:
        return 0
    window = minutes * 60
    if len(own) >= 3 and own[-1]["ts"] - own[-3]["ts"] <= 2 * window:
        return 3
    if own[-1]["ts"] - own[-2]["ts"] <= window:
        return 2
    return 0


def evaluate(st, cfg, now):
    """Return (result dict, engine memory dict). Pure function of state + config."""
    memory = dict(st.get("engine") or {})
    sample = st.get("last_sample")
    stale = bool(st.get("stale_since") or st.get("pending_compact"))
    h = history_metrics(st)
    fired = []

    def fire(state, short, detail):
        fired.append((SEV[state], state, short, detail))

    # ---- current context (relative to the auto-compact window)
    band = 0
    own_after = [c for c in st.get("compactions") or [] if not c.get("inherited") and sample and c["ts"] > sample["ts"]]
    invalidated = bool(sample and own_after)
    if invalidated:
        sample = None  # the last reading predates a compaction: it no longer describes the context
        stale = True
    if sample:
        pct = sample["pct"]
        band, thr = _band(pct, memory.get("ctx_band", 0), cfg)
        if band >= 4:
            fire("CRITICAL", "ctx %d%% ≥ %d%%" % (pct, thr[3]),
                 "context at %d%% of the auto-compact window (≥ %d%%): auto-compaction is imminent" % (pct, thr[3]))
        elif band == 3:
            if h["total"] >= cfg["compactions_checkpoint"]:
                fire("PREPARE HANDOFF", "ctx %d%% + %d compacts" % (pct, h["total"]),
                     "context at %d%% and %d prior compactions: the next one would stack another summary"
                     % (pct, h["total"]))
            else:
                fire("EVALUATE COMPACT", "ctx %d%% ≥ %d%%" % (pct, thr[2]),
                     "context at %d%% (≥ %d%%): a manual compact at a task boundary keeps control of what is kept"
                     % (pct, thr[2]))
        elif band == 2:
            fire("PREPARE CHECKPOINT", "ctx %d%% ≥ %d%%" % (pct, thr[1]),
                 "context at %d%% (≥ %d%%): checkpoint state before compaction becomes necessary" % (pct, thr[1]))
        elif band == 1:
            fire("MONITOR", "ctx %d%% ≥ %d%%" % (pct, thr[0]),
                 "context at %d%% of the auto-compact window (≥ %d%%)" % (pct, thr[0]))
    memory["ctx_band"] = band

    # ---- compaction history
    n = h["total"]
    r_est = collector.ac_window_estimate(st)
    inh_note = " (%d inherited from fork)" % h["inherited"] if h["inherited"] else ""
    low_streak = _low_reduction_streak(st.get("compactions") or [], r_est, cfg)
    rising = _rising_residual(h["residuals"], cfg["residual_rise_pp"])
    rapid = _rapid(st, cfg["rapid_recompact_minutes"])
    if n >= cfg["compactions_new_session"]:
        fire("NEW SESSION ADVISED", "%d compactions" % n,
             "%d compactions%s: every compaction re-summarises earlier summaries" % (n, inh_note))
    elif n >= cfg["compactions_handoff"]:
        corroborated = band >= 3 or low_streak or rising or rapid
        if corroborated:
            why = []
            if band >= 3:
                why.append("context ≥ %d%%" % cfg["evaluate_compact_pct"])
            if low_streak:
                why.append("low recovery")
            if rising:
                why.append("rising residual")
            if rapid:
                why.append("rapid recompaction")
            fire("NEW SESSION ADVISED", "%d compacts + %s" % (n, why[0]),
                 "%d compactions%s plus %s" % (n, inh_note, ", ".join(why)))
        else:
            fire("PREPARE HANDOFF", "%d compactions" % n,
                 "%d compactions%s: preserve state explicitly before more detail is summarised away" % (n, inh_note))
    elif n >= cfg["compactions_checkpoint"]:
        fire("PREPARE CHECKPOINT", "%d compactions" % n,
             "%d compactions%s: checkpoint decisions before the next one" % (n, inh_note))

    last = h["last"]
    if last and h["residuals"][-1] is not None:
        r = h["residuals"][-1]
        if r >= cfg["residual_handoff_pct"]:
            fire("PREPARE HANDOFF", "residual %d%%" % r,
                 "last compaction left %d%% of the window in use (≥ %d%%)" % (r, cfg["residual_handoff_pct"]))
        elif r >= cfg["residual_checkpoint_pct"]:
            fire("PREPARE CHECKPOINT", "residual %d%%" % r,
                 "last compaction left %d%% of the window in use (≥ %d%%)" % (r, cfg["residual_checkpoint_pct"]))
    if low_streak >= 2:
        fire("NEW SESSION ADVISED", "%d low-recovery compacts" % low_streak,
             "%d consecutive compactions recovered < %d%% (compaction thrashing)" % (low_streak, cfg["min_reduction_pct"]))
    elif low_streak == 1:
        fire("PREPARE HANDOFF", "last compact −%d%%" % max(0, h["last_reduction"]),
             "last compaction reduced context only %.0f%% (< %d%%)" % (h["last_reduction"], cfg["min_reduction_pct"]))
    if rising:
        fire("PREPARE HANDOFF", "residual rising",
             "residual context rose across the last 3 compactions (%s)"
             % " → ".join("%d%%" % v for v in [x for x in h["residuals"] if x is not None][-3:]))
    if rapid == 3:
        fire("NEW SESSION ADVISED", "3 compacts in %dm" % (2 * cfg["rapid_recompact_minutes"]),
             "3 automatic compactions within %d minutes" % (2 * cfg["rapid_recompact_minutes"]))
    elif rapid == 2:
        fire("PREPARE HANDOFF", "recompacted < %dm" % cfg["rapid_recompact_minutes"],
             "2 automatic compactions within %d minutes" % cfg["rapid_recompact_minutes"])
    if st.get("unconfirmed_attempts", 0) >= 2:
        fire("MONITOR", "%d unconfirmed compacts" % st["unconfirmed_attempts"],
             "%d compaction attempts started without a confirmed completion (not necessarily failures)"
             % st["unconfirmed_attempts"])

    # ---- data quality / decision
    notes = []
    if stale:
        notes.append("context measurement pending after compaction; showing last measured value")
    if st.get("history") in ("partial", "unknown"):
        notes.append("history %s: monitor did not observe this session from its start" % st.get("history"))
    if st.get("transcript_error"):
        notes.append(st["transcript_error"])
    if sample and sample["tokens"] >= cfg["idle_compact_min_tokens"]:
        notes.append("≥ %s tokens: eligible for idle compaction if you step away (~1 h observed)"
                     % "{:,}".format(cfg["idle_compact_min_tokens"]))

    if not st.get("last_sample") and n == 0:
        state = "INSUFFICIENT DATA"
        reasons = [("no measured context yet", "no measured context yet (fresh session or just cleared)")]
    elif not fired and invalidated:
        state = "INSUFFICIENT DATA"
        reasons = [("measuring after compaction",
                    "context not yet re-measured after the last compaction (Claude Code reports it on the next "
                    "API response); compaction history alone triggers no rule")]
    elif not fired:
        state = "CONTINUE"
        pct = sample["pct"] if sample else None
        reasons = [("ok", "context %s%% and %d compactions: no rule fired" % ("%d" % pct if pct is not None else "?", n))]
    else:
        fired.sort(key=lambda f: -f[0])
        state = fired[0][1]
        reasons = [(f[2], f[3]) for f in fired]
    memory["state"] = state
    if memory.get("last_state") != state:
        memory["since"] = now
        memory["last_state"] = state
    return {
        "state": state, "color": COLOR[state], "action": ACTION[state], "reasons": reasons,
        "notes": notes, "stale": stale, "invalidated": invalidated, "history": h, "band": band,
        "fired_states": [f[1] for f in fired],
        "ac_window": collector.ac_window_estimate(st),
    }, memory
