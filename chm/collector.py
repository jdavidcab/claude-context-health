"""Event and metric collection plus deterministic reconciliation.

Sources, in order of trust for each fact:
  * hooks (official): compaction started/finished, trigger, session lifecycle
  * status line JSON (official): current context, model, window size
  * transcript adapter (internal format): pre-compaction tokens, idle gaps,
    backfill of history from before installation, inherited (forked) history

Rules that keep counts honest:
  * PreCompact alone never counts as a compaction (it may be aborted).
  * A compaction is "completed" only on PostCompact or a transcript boundary.
  * A missing PostCompact is NOT a failure; it stays pending until the
    transcript confirms or a newer PreCompact supersedes it (then counted as
    an unconfirmed attempt, not as a failure).
  * Zero/null context samples are "no measurement", never "empty context".
"""
import glob
import json
import os
import time

from . import config, store, transcript

MATCH_WINDOW_S = 180
MAX_SAMPLES = 30


def _short_model(model_id, display):
    if isinstance(display, str) and display.strip():
        return display.strip()
    return model_id or "unknown"


def _note_hook(st, event, now):
    st["hooks_seen"][event] = now


def _new_compaction(trigger, now, source):
    return {
        "trigger": trigger, "kind": trigger, "kind_quality": "measured",
        "ts": now, "uuid": None, "pre_tokens": None, "pre_source": None,
        "post_context": None, "post_pct": None, "post_source": None,
        "post_summary_tokens": None, "duration_ms": None, "inherited": False,
        "inherited_quality": None, "sources": [source], "gap_s": None,
    }


def _pending_to_attempt(st):
    p = st.get("pending_compact")
    if p:
        st["unconfirmed_attempts"] = st.get("unconfirmed_attempts", 0) + 1
        st["attempt_ts"] = (st.get("attempt_ts") or [])[-19:] + [p["ts"]]
        st["pending_compact"] = None


def _undo_attempt_near(st, ts):
    """A later transcript boundary proves an 'unconfirmed' attempt actually completed."""
    for i, a in enumerate(st.get("attempt_ts") or []):
        if ts and -MATCH_WINDOW_S <= ts - a <= 1800:  # precomputed summaries may start well before
            st["attempt_ts"].pop(i)
            st["unconfirmed_attempts"] = max(0, st.get("unconfirmed_attempts", 0) - 1)
            return True
    return False


def _classify_idle(c, idle_gap_s, window=None, critical_pct=85):
    """Auto compaction after a long gap and well below the proactive threshold = idle (estimated).
    A user returning and pushing a near-full context over the threshold stays 'auto'."""
    if c["trigger"] != "auto" or c.get("gap_s") is None or c["gap_s"] < idle_gap_s:
        return
    if window and c.get("pre_tokens") and c["pre_tokens"] * 100.0 / window >= critical_pct:
        return
    c["kind"] = "idle"
    c["kind_quality"] = "estimated"


# ---------------------------------------------------------------- hooks

def on_session_start(st, payload, now, cfg):
    source = payload.get("source")
    _note_hook(st, "SessionStart", now)
    st.pop("ended", None)  # the session is active again (resume): a previous SessionEnd is no longer the last word
    st["cwd"] = payload.get("cwd") or st.get("cwd")
    st["transcript_path"] = payload.get("transcript_path") or st.get("transcript_path")
    if source in ("startup", "clear", "fork") and not st["origin"]["observed_start"]:
        st["origin"]["kind"] = source
        st["origin"]["observed_start"] = True
        if source == "fork":
            st["origin"]["fork_time"] = st["origin"].get("fork_time") or now
            for c in st["compactions"]:
                if c["ts"] < st["origin"]["fork_time"] - 1:
                    c["inherited"] = True
                    c["inherited_quality"] = "measured"
        if not st["compactions"] and st["history"] in ("unknown",):
            st["history"] = "complete"
    elif source == "resume":
        if st["history"] == "unknown":
            st["history"] = "reconstructed"
        ctx = payload.get("context_tokens")
        if isinstance(ctx, int) and ctx > 0:
            st["resume_context_tokens"] = ctx
    elif source == "compact":
        st["stale_since"] = st.get("stale_since") or now
    if isinstance(payload.get("model"), str):
        st["model_hint"] = payload["model"]


def on_pre_compact(st, payload, now, cfg):
    _note_hook(st, "PreCompact", now)
    _pending_to_attempt(st)
    last = st.get("last_sample")
    st["pending_compact"] = {
        "trigger": payload.get("trigger") if payload.get("trigger") in ("manual", "auto") else None,
        "ts": now,
        "pre_sample_tokens": last["tokens"] if last else None,
        "has_custom_instructions": bool(payload.get("custom_instructions")),
        "gap_s": (now - st["last_activity_ts"]) if st.get("last_activity_ts") else None,
    }
    # custom_instructions text is deliberately not stored.


def on_post_compact(st, payload, now, cfg):
    prev_hook = st["hooks_seen"].get("PostCompact")
    _note_hook(st, "PostCompact", now)
    if not st.get("pending_compact") and prev_hook and 0 <= now - prev_hook < 10 and st["compactions"] \
            and "hook" in st["compactions"][-1]["sources"]:
        return  # duplicate delivery of the same PostCompact (e.g. hook registered twice)
    pending = st.get("pending_compact") or {}
    trigger = payload.get("trigger") if payload.get("trigger") in ("manual", "auto") else pending.get("trigger")
    for c in reversed(st["compactions"]):
        if "hook" not in c["sources"] and "transcript" in c["sources"] and abs(c["ts"] - now) <= MATCH_WINDOW_S \
                and trigger in (None, c["trigger"]):
            c["sources"].append("hook")  # transcript already recorded this compaction
            st["pending_compact"] = None
            st["stale_since"] = st.get("stale_since") or now
            return
    c = _new_compaction(trigger or "auto", now, "hook")
    if trigger is None:
        c["kind_quality"] = "estimated"
    if pending.get("pre_sample_tokens"):
        c["pre_tokens"] = pending["pre_sample_tokens"]
        c["pre_source"] = "statusline (last sample, lower bound)"
    c["gap_s"] = pending.get("gap_s")
    _classify_idle(c, cfg["idle_gap_minutes"] * 60, ac_window_estimate(st), cfg["critical_pct"])
    st["compactions"].append(c)
    st["pending_compact"] = None
    st["stale_since"] = st.get("stale_since") or now
    st["engine"] = dict(st.get("engine") or {}, ctx_band=0)  # legit context drop: reset band
    _trim(st, cfg)
    # compact_summary is deliberately ignored.


def on_session_end(st, payload, now, cfg):
    _note_hook(st, "SessionEnd", now)
    st["ended"] = {"ts": now, "reason": payload.get("reason")}


HOOKS = {
    "SessionStart": on_session_start,
    "PreCompact": on_pre_compact,
    "PostCompact": on_post_compact,
    "SessionEnd": on_session_end,
}


# ---------------------------------------------------------------- status line

def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def on_statusline(st, payload, now, cfg):
    """Ingest a status line payload. Returns the sample used for display (may be stale)."""
    st["cwd"] = payload.get("cwd") or st.get("cwd")
    if payload.get("transcript_path"):
        st["transcript_path"] = payload["transcript_path"]
    model = payload.get("model") if isinstance(payload.get("model"), dict) else {}
    cw = payload.get("context_window") if isinstance(payload.get("context_window"), dict) else {}
    model_id = model.get("id") if isinstance(model.get("id"), str) else None
    window = _num(cw.get("context_window_size"))
    if model_id:
        if st.get("model") and st["model"].get("id") != model_id:
            st["notes"] = (st.get("notes") or [])[-9:] + ["model changed %s -> %s" % (st["model"]["id"], model_id)]
            st["ac_window"] = None
        st["model"] = {"id": model_id, "display": _short_model(model_id, model.get("display_name")),
                       "window": window}
        if model_id not in st["models_seen"]:
            st["models_seen"].append(model_id)
    tokens = _num(cw.get("total_input_tokens"))
    pct = _num(cw.get("used_percentage"))
    usage = cw.get("current_usage")
    if not tokens or pct is None or usage is None or not window:
        # Not a measurement (fresh session, or just compacted). Keep the last one.
        if st.get("pending_compact") or st.get("stale_since"):
            st["stale_since"] = st.get("stale_since") or now
        return
    sample = {"ts": now, "tokens": int(tokens), "pct": float(pct), "window": int(window), "model": model_id}
    prev = st.get("last_sample")
    known = _known_window(st, model_id)
    inconsistent = known and abs(sample["pct"] - sample["tokens"] * 100.0 / known) > 2
    if _model_relative(sample) and (not prev or prev["tokens"] == sample["tokens"] or inconsistent):
        # Observed on resume/fork before the first API call: used_percentage is relative to the
        # model window, not the auto-compact window. Re-base it with a known estimate if any.
        est = _known_window(st, model_id)
        if est and abs(est - window) > window * 0.02:
            sample["pct"] = round(sample["tokens"] * 100.0 / est, 1)
            sample["pct_source"] = "rebased"
        else:
            sample["pct_source"] = "provisional"
    last = st.get("last_sample")
    changed = not last or last["tokens"] != sample["tokens"] or last.get("model") != model_id
    if changed:
        st["last_activity_ts"] = now
        st["samples"] = (st.get("samples") or [])[-(MAX_SAMPLES - 1):] + [[now, sample["tokens"]]]
    if not changed and sample.get("pct_source") and not last.get("pct_source"):
        sample = dict(last)  # same tokens, re-based/provisional pct: keep the measured one
    st["last_sample"] = sample
    if not sample.get("pct_source"):
        _update_ac_window(st, sample)
    if st.get("stale_since") and changed:
        # First fresh measurement after a compaction: the real residual context.
        for c in reversed(st["compactions"]):
            if c["post_context"] is None and not c["inherited"] and c["ts"] >= st["stale_since"] - MATCH_WINDOW_S:
                c["post_context"] = sample["tokens"]
                c["post_pct"] = sample["pct"]
                c["post_source"] = "statusline (first call after compaction)"
                break
        st["stale_since"] = None
    peak = st.get("peak")
    if not peak or sample["tokens"] > peak["tokens"]:
        st["peak"] = {"tokens": sample["tokens"], "pct": sample["pct"], "ts": now}


def _update_ac_window(st, sample):
    """Narrow the auto-compact window estimate from integer used_percentage samples."""
    pct, tokens = sample["pct"], sample["tokens"]
    if pct < 1:
        return
    lo = tokens * 100.0 / (pct + 0.5)
    hi = tokens * 100.0 / max(pct - 0.5, 0.01)
    cur = st.get("ac_window")
    if not cur:
        m = _load_models().get(sample["model"])
        if m:
            cur = {"lo": m["lo"], "hi": m["hi"], "model": sample["model"]}
    if cur and cur.get("model") == sample["model"]:
        nlo, nhi = max(cur["lo"], lo), min(cur["hi"], hi)
        if nlo > nhi:
            # Disjoint with what we know: either the window setting changed or this reading is odd.
            # Keep the old estimate for this session; never propagate it to the global cache.
            if not st.get("ac_window"):
                st["ac_window"] = dict(cur)
            st["ac_window_conflicts"] = st.get("ac_window_conflicts", 0) + 1
            if st["ac_window_conflicts"] >= 3:  # persistent: the setting really changed
                st["ac_window"] = {"lo": int(lo), "hi": int(hi), "model": sample["model"]}
                st["ac_window_conflicts"] = 0
            return
        lo, hi = nlo, nhi
    st["ac_window_conflicts"] = 0
    st["ac_window"] = {"lo": int(lo), "hi": int(hi), "model": sample["model"]}


    _save_model_window(st["ac_window"])


def _model_relative(sample):
    w = sample.get("window")
    if not w:
        return False
    return abs(sample["pct"] - round(sample["tokens"] * 100.0 / w)) < 1e-9


def _models_path():
    return os.path.join(config.state_dir(), "models.json")


def _load_models():
    try:
        with open(_models_path(), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_model_window(w):
    """Best-effort global cache of the auto-compact window per model (last writer wins)."""
    try:
        models = _load_models()
        cur = models.get(w["model"])
        new = {"lo": w["lo"], "hi": w["hi"], "updated": int(time.time())}
        if cur and cur.get("lo") == new["lo"] and cur.get("hi") == new["hi"]:
            return
        models[w["model"]] = new
        store.ensure_dirs()
        store.write_atomic(_models_path(), models)
    except (OSError, KeyError, TypeError):
        pass


def _known_window(st, model_id):
    w = st.get("ac_window")
    if w and w.get("model") == model_id:
        return (w["lo"] + w["hi"]) / 2.0
    m = _load_models().get(model_id)
    if m:
        return (m["lo"] + m["hi"]) / 2.0
    return None


def ac_window_estimate(st):
    w = st.get("ac_window")
    if not w:
        model = (st.get("model") or {}).get("id")
        k = _known_window(st, model) if model else None
        return int(round(k, -3)) if k else None
    return int(round((w["lo"] + w["hi"]) / 2.0, -3))


# ---------------------------------------------------------------- transcript

def _inherit_checkpoint(st, parents):
    """A fork copies its parent's transcript, not its continuity documents: remember the parent's checkpoint and
    handoff as inherited (informative only; they never count as this session's)."""
    if st["origin"]["kind"] != "fork":
        return
    for kind in ("checkpoint", "handoff"):
        if st.get(kind) or st.get("inherited_" + kind):
            continue
        for pid in parents[:3]:
            if pid == st.get("session_id") or not store.valid_session_id(pid):
                continue
            parent = store.load(pid) or {}
            ck = parent.get(kind)
            ft = st["origin"].get("fork_time")
            if ck and (ft is None or ck["ts"] <= ft):
                st["inherited_" + kind] = {"from": pid, "path": ck.get("path"), "ts": ck["ts"]}
                break


def sync_transcript(st, cfg, now, cross_check=False, budget_s=None):
    path = st.get("transcript_path")
    if not path:
        return None
    res, scan_state = transcript.scan(path, st.get("transcript_scan"), budget_s=budget_s)
    st["transcript_scan"] = scan_state
    if res.get("error"):
        st["transcript_error"] = res["error"]
        return res
    st.pop("transcript_error", None)
    if res["last_assistant_ts"] and not st.get("last_activity_ts"):
        st["last_activity_ts"] = res["last_assistant_ts"]
    if "fork" in res["derived_via"] and st["origin"]["kind"] == "unknown":
        st["origin"]["kind"] = "fork"
    _inherit_checkpoint(st, res.get("derived_from") or [])
    known = {c["uuid"] for c in st["compactions"] if c.get("uuid")}
    for b in res["boundaries"]:
        if b["uuid"] and b["uuid"] in known:
            continue
        match = _match_hook_record(st, b)
        if match is None:
            match = _new_compaction(b["trigger"] or "auto", b["ts"] or now, "transcript")
            match["gap_s"] = b.get("gap_s")
            p = st.get("pending_compact")
            if p and b["ts"] and abs(p["ts"] - b["ts"]) <= MATCH_WINDOW_S:
                if match["gap_s"] is None:
                    match["gap_s"] = p.get("gap_s")
                st["pending_compact"] = None
                st["stale_since"] = st.get("stale_since") or now
            else:
                _undo_attempt_near(st, b["ts"])
            st["compactions"].append(match)
            st["compactions"].sort(key=lambda c: c["ts"])
            if st.get("history") == "complete" and not _is_inherited_by_time(st, b):
                st["notes"] = (st.get("notes") or [])[-9:] + ["compaction found in transcript without hooks"]
        else:
            match["sources"].append("transcript")
            if match.get("gap_s") is None:
                match["gap_s"] = b.get("gap_s")
        match["uuid"] = b["uuid"]
        if b["pre_tokens"]:
            match["pre_tokens"] = b["pre_tokens"]
            match["pre_source"] = "transcript"
        match["post_summary_tokens"] = b["post_summary_tokens"]
        match["duration_ms"] = b["duration_ms"]
        if b["trigger"]:
            match["trigger"] = b["trigger"]
            match["kind"] = b["trigger"]
            match["kind_quality"] = "measured"
        if match["kind"] == "idle" and match.get("kind_quality") == "estimated":
            match["kind"] = match["trigger"]
        _classify_idle(match, cfg["idle_gap_minutes"] * 60, ac_window_estimate(st), cfg["critical_pct"])
        if _is_inherited_by_time(st, b):
            match["inherited"] = True
            match["inherited_quality"] = "measured"
        known.add(b["uuid"])
    for uuid, tokens in res["post_contexts"].items():
        for c in st["compactions"]:
            if c.get("uuid") == uuid and (c["post_context"] is None or
                                          (c.get("post_source") or "").startswith("statusline")):
                c["post_context"] = tokens
                c["post_source"] = "transcript (first API call after compaction)"
                w = ac_window_estimate(st)
                if w:
                    c["post_pct"] = round(tokens * 100.0 / w, 1)
    if cross_check and st["origin"]["kind"] in ("unknown", "fork") and st["origin"].get("fork_time") is None:
        _mark_inherited_by_siblings(st, path)
    _trim(st, cfg)
    return res


def _match_hook_record(st, b):
    for c in reversed(st["compactions"]):
        if c.get("uuid") or "hook" not in c["sources"]:
            continue
        if b["ts"] and abs(c["ts"] - b["ts"]) <= MATCH_WINDOW_S and (b["trigger"] in (None, c["trigger"])):
            return c
    return None


def _is_inherited_by_time(st, b):
    ft = st["origin"].get("fork_time")
    return bool(ft and b["ts"] and b["ts"] < ft - 1)


def _mark_inherited_by_siblings(st, path):
    """For sessions not observed from their start: a boundary uuid that also exists in an
    older transcript of the same project was copied by a fork (estimated)."""
    pending = [c for c in st["compactions"] if c.get("uuid") and not c["inherited"]]
    if not pending:
        return
    my_first = transcript.first_timestamp(path)
    siblings = sorted(glob.glob(os.path.join(os.path.dirname(path), "*.jsonl")),
                      key=lambda p: os.path.getmtime(p), reverse=True)[:15]
    for sib in siblings:
        if os.path.abspath(sib) == os.path.abspath(path):
            continue
        sib_first = transcript.first_timestamp(sib)
        if my_first and sib_first and sib_first > my_first:
            continue  # a younger session cannot be our parent
        keys = transcript.boundary_keys(sib)
        for c in pending:
            if c["uuid"] in keys:
                c["inherited"] = True
                c["inherited_quality"] = "estimated"
                if st["origin"]["kind"] == "unknown":
                    st["origin"]["kind"] = "fork"
    st["origin"]["sibling_check"] = True


def _trim(st, cfg):
    cap = cfg["max_compactions_per_session"]
    if len(st["compactions"]) > cap:
        st["dropped_compactions"] = st.get("dropped_compactions", 0) + len(st["compactions"]) - cap
        st["compactions"] = st["compactions"][-cap:]


def finalize_pending(st, now, max_age_s=600):
    """A PreCompact with no completion after max_age is an unconfirmed attempt (not a failure)."""
    p = st.get("pending_compact")
    if p and now - p["ts"] > max_age_s:
        _pending_to_attempt(st)
