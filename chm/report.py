"""Detailed report, doctor checks and offline retrospective evaluation."""
import glob
import json
import os
import statistics
import time
from datetime import datetime

from . import actions, collector, config, engine, store, transcript
from .render import human

MARKER = "context-health/bin/chm.py"


def _ago(ts, now):
    if not ts:
        return "never"
    s = int(now - ts)
    if s < 90:
        return "%ds ago" % s
    if s < 5400:
        return "%dm ago" % (s // 60)
    if s < 172800:
        return "%.1fh ago" % (s / 3600.0)
    return "%dd ago" % (s // 86400)


def _dur(seconds):
    if seconds is None:
        return "?"
    m = int(seconds // 60)
    return "%dh%02dm" % (m // 60, m % 60) if m >= 60 else "%dm" % m


def _when(ts):
    return datetime.fromtimestamp(ts).strftime("%m-%d %H:%M") if ts else "?"


def resolve_session(explicit=None, cwd=None):
    for sid in (explicit, os.environ.get("CLAUDE_CODE_SESSION_ID"), os.environ.get("CLAUDE_SESSION_ID")):
        if sid and store.valid_session_id(sid) and store.load(sid):
            return sid
    cwd = cwd or os.getcwd()
    best = None
    for sid in store.list_sessions():
        st = store.load(sid)
        if st and st.get("cwd") == cwd and (not best or st["updated_at"] > best[1]):
            best = (sid, st["updated_at"])
    return best[0] if best else None


def build(sid, cfg, now):
    with store.session(sid, blocking=True, now=now) as st:
        if st is None:
            st = store.load(sid)
        else:
            collector.sync_transcript(st, cfg, now)
            collector.finalize_pending(st, now)
        result, memory = engine.evaluate(st, cfg, now)
        return st, result


def text_report(sid, cfg, warnings, now=None):
    now = now or time.time()
    st, r = build(sid, cfg, now)
    h = r["history"]
    out = []
    out.append("Context Health Report — session %s" % sid[:8])
    out.append("=" * 60)
    origin = st["origin"]["kind"]
    out.append("Origin: %s · history: %s · first seen %s · age %s" % (
        origin, st.get("history"), _when(st["created_at"]), _dur(now - st["created_at"])))
    m = st.get("model") or {}
    out.append("Model: %s (%s) · model window %s" % (m.get("display", "?"), m.get("id", "?"), human(m.get("window"))))
    s = st.get("last_sample")
    if s:
        ac = r["ac_window"]
        out.append("Context: %s tokens · %d%% of auto-compact window (%s) · %.0f%% of model window" % (
            human(s["tokens"]), s["pct"], ("~%s est." % human(ac)) if ac else "unknown",
            100.0 * s["tokens"] / s["window"] if s.get("window") else 0))
        out.append("  measured %s%s" % (_ago(s["ts"], now),
                   " — INVALIDATED by a later compaction; not used for recommendations" if r.get("invalidated")
                   else (" — STALE: awaiting post-compaction measurement" if r["stale"] else "")))
        if ac:
            out.append("  headroom to auto-compact window: ~%s tokens (compaction usually triggers a bit earlier)" % human(max(0, ac - s["tokens"])))
    else:
        out.append("Context: no measurement yet (fresh session, or just compacted/cleared)")
    if st.get("peak"):
        out.append("Peak: %s (%d%%) at %s" % (human(st["peak"]["tokens"]), st["peak"]["pct"], _when(st["peak"]["ts"])))
    samples = st.get("samples") or []
    if len(samples) >= 2:
        last_c = h["last"]["ts"] if h["last"] else 0
        seg = [x for x in samples if x[0] >= last_c] or samples
        if len(seg) >= 2 and seg[-1][0] > seg[0][0]:
            rate = (seg[-1][1] - seg[0][1]) / ((seg[-1][0] - seg[0][0]) / 3600.0)
            out.append("Growth since %s: %+.1fk tokens/hour" % ("last compaction" if last_c else "first sample", rate / 1000.0))
    out.append("")
    out.append("Compactions: %d total = %d own + %d inherited · manual %d · auto %d · idle %d (est.) · unconfirmed attempts %d"
               % (h["total"], h["own"], h["inherited"], h["manual"], h["auto"], h["idle"], st.get("unconfirmed_attempts", 0)))
    if st.get("pending_compact"):
        out.append("  pending: a compaction started %s and is not confirmed yet" % _ago(st["pending_compact"]["ts"], now))
    if h["total"]:
        out.append("  #  when         type     pre → post (residual)      reduction  gap    sources")
        for i, c in enumerate(st["compactions"], 1):
            res = h["residuals"][i - 1]
            red = engine.reduction_pct(c)
            kind = c["kind"] + ("*" if c.get("kind_quality") == "estimated" else "")
            if c.get("inherited"):
                kind += " (inh)"
            out.append("  %-2d %-12s %-8s %7s → %-7s (%s)   %9s  %-6s %s" % (
                i, _when(c["ts"]), kind, human(c.get("pre_tokens")), human(c.get("post_context")),
                ("%d%%" % res) if res is not None else "?", ("−%d%%" % red) if red is not None else "?",
                _dur(c.get("gap_s")) if c.get("gap_s") is not None else "-", "+".join(c["sources"])))
        if h["intervals_min"]:
            out.append("  intervals between own compactions: %s min" % ", ".join("%g" % x for x in h["intervals_min"]))
        out.append("  * idle = auto compaction after ≥ %d min without API activity (estimated)" % cfg["idle_gap_minutes"])
    out.append("")
    d = actions.decide(st, r, cfg, now)
    out.append("Recommendation: %s%s" % (d["state"], (" (engine: %s)" % r["state"]) if d["state"] != r["state"] else ""))
    if d["command"]:
        out.append("  Do: %s%s%s" % (d["command"], (" — " + d["when"]) if d["when"] else "",
                                     (" — " + d["extra"]) if d["extra"] else ""))
    out.append("  Reasons:")
    for short, detail in r["reasons"]:
        out.append("   - %s" % detail)
    out.append("")
    for label, cont, kind in (("Continuity checkpoint", d["continuity"], "checkpoint"),
                              ("Handoff", d["handoff"], "handoff")):
        ck = cont["ck"]
        if ck and cont["status"] != "inherited":
            out.append("%s: %s — %s%s" % (label, cont["status"], ck["path"],
                                          (" (%s)" % cont["reason"]) if cont["reason"] else ""))
            out.append("  registered %s%s · validation %s/100 %s · at %d compaction(s), context %s%s · sha256 %s" % (
                _ago(ck["ts"], now), (" by %s" % ck["source"]) if ck.get("source") else "", ck.get("score"),
                ck.get("verdict"), ck.get("compactions", 0), human(ck.get("ctx_tokens")),
                (" (%s)" % ck["ctx_source"]) if ck.get("ctx_source") else "", (ck.get("sha256") or "")[:12]))
            if kind == "handoff" and cont["status"] == "fresh":
                ended = st.get("ended") or {}
                out.append("  restore it: %s (in this project; name the file if newer handoffs exist)" % actions.RESTORE)
                out.append("  transition: %s" % (
                    "this session ended (%s) %s" % (ended.get("reason") or "?", _ago(ended.get("ts"), now))
                    if ended.get("ts", 0) > ck["ts"] else "not done yet: this session is still the active one"))
        elif ck:
            out.append("%s: none for this session (inherited from parent %s: %s)" % (label, ck["from"][:8], ck.get("path")))
        else:
            out.append("%s: none for this session" % label)
    lc = st.get("handoff_last_check")
    if lc:
        out.append("  last /session-handoff validation seen %s: %s — %s" % (
            _ago(lc["ts"], now), lc["file"], "registered" if lc["ok"] else
            ("pending: " if lc.get("pending") else "NOT registered: ") + lc["detail"]))
    out.append("")
    out.append("Data quality:")
    out.append("  current context ........ %s" % ("measured (status line)" + (", stale" if r["stale"] else "") if s else "unavailable"))
    out.append("  auto-compact window .... %s" % ("estimated from integer used_percentage" if r["ac_window"] else "unavailable"))
    out.append("  compaction count ....... %s" % ("measured (hooks + transcript)" if st.get("history") in ("complete", "reconstructed") else "partial"))
    out.append("  pre-compaction tokens .. measured by Claude Code in transcript when present; else last status line sample (lower bound)")
    out.append("  post-compaction context  first measured API call after compaction")
    out.append("  idle classification .... estimated (gap heuristic)")
    out.append("  infra/messages split ... unavailable (only /context shows it)")
    for n in r["notes"] + (st.get("notes") or [])[-3:] + warnings:
        out.append("  ! %s" % n)
    out.append("")
    nondefault = {k: v for k, v in cfg.items() if config.DEFAULTS.get(k) != v}
    out.append("Config: %s" % (json.dumps(nondefault) if nondefault else "defaults (%s)" % config.config_path()))
    out.append("Thresholds are local heuristics, not Anthropic guidance; a low % does not prove a healthy session.")
    return "\n".join(out)


def json_report(sid, cfg, now=None):
    now = now or time.time()
    st, r = build(sid, cfg, now)
    r = dict(r)
    r["history"] = {k: v for k, v in r["history"].items() if k != "last"}
    d = actions.decide(st, r, cfg, now)
    r["display_state"], r["command"], r["command_when"], r["command_extra"] = \
        d["state"], d["command"], d["when"], d["extra"]
    r["continuity"] = {"status": d["continuity"]["status"], "reason": d["continuity"]["reason"]}
    r["handoff"] = {"status": d["handoff"]["status"], "reason": d["handoff"]["reason"]}
    r["command_note"] = d["note"]
    return json.dumps({"session": st, "recommendation": r}, indent=2, default=str)


# ---------------------------------------------------------------- doctor

def doctor(cfg, warnings, settings_path=None):
    lines, ok = [], True
    cdir = config.claude_dir()
    settings_path = settings_path or os.path.join(cdir, "settings.json")
    try:
        with open(settings_path, encoding="utf-8") as f:
            settings = json.load(f)
    except (OSError, ValueError) as exc:
        return "settings.json unreadable: %s" % exc
    sl = settings.get("statusLine") or {}
    mine = MARKER in (sl.get("command") or "")
    lines.append(("OK " if mine else "!! ") + "statusLine: %s" % ("context-health" if mine else (sl.get("command") or "not set")))
    ok &= mine
    hooks = settings.get("hooks") or {}
    for ev in ("SessionStart", "SessionEnd", "PreCompact", "PostCompact", "PostToolUse", "PostToolUseFailure"):
        groups = hooks.get(ev) or []
        cmds = [h.get("command", "") for g in groups for h in g.get("hooks", [])]
        n_mine = sum(1 for c in cmds if MARKER in c)
        others = len(cmds) - n_mine
        good = n_mine == 1
        ok &= good
        lines.append(("OK " if good else "!! ") + "hook %-18s registered x%d, other hooks preserved: %d" % (ev, n_mine, others))
    if settings.get("disableAllHooks"):
        ok = False
        lines.append("!! disableAllHooks is true: hooks and the status line will not run")
    for mp in ("/Library/Application Support/ClaudeCode/managed-settings.json",):
        if os.path.exists(mp):
            lines.append("i  managed settings present: %s (may restrict hooks/status line)" % mp)
    hb = _read_json(os.path.join(config.state_dir(), "heartbeat.json")) or {}
    now = time.time()
    for ev in ("statusline", "SessionStart", "PreCompact", "PostCompact", "SessionEnd", "PostToolUse"):
        lines.append("i  last %-12s %s" % (ev, _ago(hb.get(ev), now)))
    sdir = config.state_dir()
    try:
        mode = oct(os.stat(sdir).st_mode & 0o777)
        good = mode == "0o700"
        ok &= good
        lines.append(("OK " if good else "!! ") + "state dir %s mode %s" % (sdir, mode))
    except OSError:
        lines.append("i  state dir not created yet")
    for skill in ("context-health", "session-handoff", "session-checkpoint"):
        p = os.path.join(cdir, "skills", skill, "SKILL.md")
        lines.append(("OK " if os.path.exists(p) else "!! ") + "skill /%s %s" % (skill, "installed" if os.path.exists(p) else "missing"))
    prov = os.path.join(cdir, "skills", "session-handoff", "PROVENANCE.md")
    if os.path.exists(prov):
        lines.append("i  session-handoff provenance: %s" % prov)
    errlog = os.path.join(sdir, "errors.log")
    if os.path.exists(errlog) and os.path.getsize(errlog):
        lines.append("!! errors logged: %s (last: %s)" % (errlog, _tail(errlog)))
    for w in warnings:
        ok = False
        lines.append("!! " + w)
    lines.append("RESULT: %s" % ("healthy" if ok else "attention needed"))
    return "\n".join(lines)


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _tail(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().strip().splitlines()[-1][:200]
    except (OSError, IndexError):
        return ""


# ---------------------------------------------------------------- retrospective

def retro(cfg, projects_dir=None, ac_window=400000, model_window=1000000):
    """Replay every main-session transcript through the engine (offline, read-only)."""
    projects_dir = projects_dir or os.path.join(config.claude_dir(), "projects")
    files = sorted(glob.glob(os.path.join(projects_dir, "*", "*.jsonl")))
    rows, residuals, reductions, idle, total_c = [], [], [], 0, 0
    seen_uuids = {}
    for path in files:
        st = store.new_state(os.path.basename(path)[:-6] if store.valid_session_id(os.path.basename(path)[:-6]) else "x", 0)
        st["history"] = "reconstructed"
        transitions, peak_state = [], "CONTINUE"
        awaiting = None
        n_events = 0
        for ev in transcript.timeline(path):
            n_events += 1
            if ev[0] == "boundary":
                b = ev[1]
                c = collector._new_compaction(b["trigger"] or "auto", b["ts"] or 0, "transcript")
                c.update(uuid=b["uuid"], pre_tokens=b["pre_tokens"], pre_source="transcript", gap_s=b["gap_s"],
                         post_summary_tokens=b["post_summary_tokens"])
                collector._classify_idle(c, cfg["idle_gap_minutes"] * 60)
                if b["uuid"] in seen_uuids and seen_uuids[b["uuid"]] != path:
                    c["inherited"] = True
                    c["inherited_quality"] = "estimated"
                seen_uuids.setdefault(b["uuid"], path)
                st["compactions"].append(c)
                awaiting = c
                st["engine"] = dict(st.get("engine") or {}, ctx_band=0)
                continue
            _, ts, tokens, model = ev
            pct = 100.0 * tokens / ac_window
            st["last_sample"] = {"ts": ts, "tokens": tokens, "pct": round(pct), "window": model_window, "model": model}
            st["ac_window"] = {"lo": ac_window, "hi": ac_window, "model": model}
            if awaiting is not None and awaiting["post_context"] is None:
                awaiting["post_context"] = tokens
                awaiting["post_pct"] = round(pct, 1)
                if not awaiting.get("inherited"):
                    residuals.append(pct)
                    red = engine.reduction_pct(awaiting)
                    if red is not None:
                        reductions.append(red)
                awaiting = None
            result, memory = engine.evaluate(st, cfg, ts)
            st["engine"] = memory
            if not transitions or transitions[-1][1] != result["state"]:
                transitions.append((ts, result["state"], result["reasons"][0][0]))
            if engine.SEV[result["state"]] > engine.SEV[peak_state]:
                peak_state = result["state"]
        if not n_events:
            continue
        own = [c for c in st["compactions"] if not c["inherited"]]
        total_c += len(own)
        idle += sum(1 for c in own if c["kind"] == "idle")
        rows.append((os.path.basename(path)[:8], os.path.basename(os.path.dirname(path))[-28:], len(own),
                     len(st["compactions"]) - len(own), peak_state, transitions))
    out = ["Retrospective evaluation (offline replay of %d transcripts)" % len(rows),
           "Assumes auto-compact window = %s for all samples (estimated)." % human(ac_window), ""]
    for sid, proj, own, inh, peak, trans in rows:
        if own == 0 and inh == 0 and peak in ("CONTINUE", "MONITOR"):
            continue
        out.append("%s %s own=%d inherited=%d peak=%s" % (sid, proj, own, inh, peak))
        for ts, state, why in trans:
            out.append("    %s  %-20s %s" % (_when(ts), state, why))
    quiet = sum(1 for r in rows if r[2] == 0 and r[3] == 0 and r[4] in ("CONTINUE", "MONITOR"))
    out.append("(%d sessions without compactions that never went past MONITOR are omitted)" % quiet)
    out.append("")
    out.append("Observed baseline (own compactions, n=%d): idle=%d" % (total_c, idle))
    if residuals:
        out.append("  residual after compaction: median %.0f%%, min %.0f%%, max %.0f%%" % (
            statistics.median(residuals), min(residuals), max(residuals)))
    if reductions:
        out.append("  reduction: median %.0f%%, min %.0f%%, max %.0f%%" % (
            statistics.median(reductions), min(reductions), max(reductions)))
    if total_c < 10:
        out.append("  sample too small (< 10) for personal-baseline rules; absolute thresholds remain in force")
    return "\n".join(out)
