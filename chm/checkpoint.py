"""Continuity documents: `context-health checkpoint info|done`, `context-health handoff done`, and the
PostToolUse hook that recognises a validated /session-handoff.

`checkpoint info` tells /session-checkpoint which slug and previous checkpoint (of this session) to use.
`register` validates a written document with session-handoff's own validator and, only if it passes, records it
in this session's state as its checkpoint or its handoff. Nothing is recorded on any failure. The document's text
is never stored.
"""
import hashlib
import os
import re
import subprocess
import sys
import time

from . import actions, collector, config, store, transcript

HANDOFF_DIR = os.path.join(".claude", "handoffs")
MAX_DOC_BYTES = 1024 * 1024


def _validator():
    return os.path.join(config.claude_dir(), "skills", actions.HANDOFF_SKILL, "scripts", "validate_handoff.py")


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def info(sid, cfg, now):
    if not store.valid_session_id(sid):
        print("checkpoint: invalid session id")
        return 1
    st = store.load(sid)
    print("slug: checkpoint-%s" % sid[:8])
    if not st:
        print("previous checkpoint of this session: none (session not tracked by the monitor yet)")
        return 0
    cont = actions.continuity(st, cfg, {"ac_window": collector.ac_window_estimate(st),
                                        "stale": bool(st.get("stale_since") or st.get("pending_compact"))})
    ck = st.get("checkpoint")
    if ck:
        print("previous checkpoint of this session: %s (%s%s)" % (
            os.path.basename(ck["path"]), cont["status"], (": " + cont["reason"]) if cont["reason"] else ""))
        print("continues-from: %s" % os.path.basename(ck["path"]))
    else:
        print("previous checkpoint of this session: none")
        if cont["status"] == "inherited":
            print("note: parent session checkpoint %s is inherited, not this session's"
                  % os.path.basename(cont["ck"].get("path") or "?"))
    print("compactions so far: %d" % len([c for c in st.get("compactions") or [] if not c.get("inherited")]))
    return 0


KINDS = ("checkpoint", "handoff")


def _validate(path, validator, timeout):
    """Run session-handoff's own validator. Returns (ok, score, verdict, report)."""
    try:
        proc = subprocess.run([sys.executable, "-I", validator, path], capture_output=True, timeout=timeout,
                              cwd=os.path.dirname(os.path.dirname(os.path.dirname(path))))
    except (OSError, subprocess.SubprocessError) as e:
        return False, None, "validator could not run: %s" % e, ""
    report = proc.stdout.decode("utf-8", "replace")
    m = re.search(r"Quality Score: (\d+)/100", report)
    verdict = re.search(r"Verdict: ([^\n]+)", report)
    return proc.returncode == 0, int(m.group(1)) if m else None, verdict.group(1).strip() if verdict else "unknown", \
        report


DEFER_MAX_S = 120   # how long the deferred registration waits for the validator's message to reach the transcript
DEFER_POLL_S = 0.5


def register(sid, path, kind, cfg, now, validator=None, source="cli", timeout=30):
    """Validate a continuity document and record it for the session. Returns (ok, message, record).

    checkpoint: the file name must carry this session's slug (checkpoint-<sid8>).
    handoff: this session's own transcript must show it wrote the file (Write/Edit/MultiEdit), and the name
    must not be a checkpoint's. Both: a .md under .claude/handoffs/, newer than the session, accepted by
    session-handoff's validator. Nothing is recorded on any failure; the document's text is never stored."""
    if kind not in KINDS:
        return False, "unknown document kind %r" % kind, None
    if not store.valid_session_id(sid):
        return False, "invalid session id", None
    if not path:
        return False, "missing --file", None
    path = os.path.realpath(path)
    name = os.path.basename(path)
    if not path.endswith(".md") or os.sep + HANDOFF_DIR + os.sep not in path:
        return False, "the document must be a .md file under %s/" % HANDOFF_DIR, None
    if not os.path.isfile(path):
        return False, "file not found: %s" % path, None
    if os.path.getsize(path) > MAX_DOC_BYTES:
        return False, "document larger than 1 MiB", None
    tracked = store.load(sid)
    if tracked is None:
        return False, "session %s is not tracked by the monitor" % sid[:8], None
    mtime = os.path.getmtime(path)
    if mtime < tracked.get("created_at", 0) - 1:
        return False, "the document predates this session; write a new %s" % kind, None
    evidence = None
    if kind == "checkpoint":
        if "checkpoint-%s" % sid[:8] not in name:
            return False, ("not this session's checkpoint: the file name must contain checkpoint-%s "
                           "(scaffold it with the slug from `checkpoint info`)" % sid[:8]), None
    else:
        if re.search(r"checkpoint-[0-9a-f]{8}", name):
            return False, "this is a checkpoint document; register it with `checkpoint done`", None
        tpath = tracked.get("transcript_path")
        evidence = transcript.doc_evidence(tpath, path, since_ts=tracked.get("created_at", 0) - 1) if tpath else None
        if not evidence:
            return False, ("no Write/Edit of this document by session %s found in its transcript: only a handoff "
                           "written in this session can be registered for it" % sid[:8]), None
    validator = validator or _validator()
    if not os.path.isfile(validator):
        return False, "session-handoff validator not found (%s); run: context-health install" % validator, None
    ok, score, verdict, report = _validate(path, validator, timeout)
    if not ok:
        return False, "validation failed (%s); fix the document and run this command again" % verdict, \
            {"report": report}
    s = os.stat(path)
    doc_ts = min(now, (evidence or {}).get("ts") or s.st_mtime)
    record = {
        "kind": kind, "ts": now, "doc_ts": doc_ts, "path": path, "sha256": _sha256(path), "size": s.st_size,
        "mtime_ns": s.st_mtime_ns, "score": score, "verdict": verdict, "source": source,
    }
    with store.session(sid, blocking=True, timeout=5.0, now=now) as st:
        if st is None:
            return False, "session state is busy; run this command again", None
        own = [c for c in st.get("compactions") or [] if not c.get("inherited")]
        record["compactions"] = len([c for c in own if c["ts"] <= doc_ts])
        sample = st.get("last_sample")
        if evidence and evidence.get("tokens"):
            record["ctx_tokens"], record["ctx_source"] = evidence["tokens"], "transcript (call that wrote it)"
        elif sample and not st.get("stale_since"):
            record["ctx_tokens"], record["ctx_source"] = sample["tokens"], "status line at registration"
        else:
            record["ctx_tokens"], record["ctx_source"] = None, None
        record["count"] = (st.get(kind) or {}).get("count", 0) + 1
        st[kind] = record
    return True, "registered: %s · score %s/100 · session %s · %d compaction(s) · %s" % (
        name, score if score is not None else "?", sid[:8], record["compactions"],
        time.strftime("%H:%M:%S", time.localtime(now))), record


def done(sid, path, cfg, now, kind="checkpoint", validator=None):
    ok, msg, extra = register(sid, path, kind, cfg, now, validator=validator)
    if not ok:
        if extra and extra.get("report"):
            print(extra["report"].strip()[-1500:])
        print("NOT registered: %s" % msg)
        return 1
    print(msg)
    print("The monitor now shows %s while it stays valid. %s" % (
        (actions.SAVED, "Keep working.") if kind == "checkpoint" else
        (actions.HANDOFF_READY, "Continue here, or /clear and then /session-handoff resume.")))
    return 0


_MD = re.compile(r"""(?:"([^"\n]+?\.md)"|'([^'\n]+?\.md)'|([^\s"'|;&<>()]+\.md))""")
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")  # f=.claude/handoffs/x.md && validate "$f"
_RUNS_VALIDATOR = re.compile(r"python[0-9.]*\b[^|;&\n]*validate_handoff\.py")
_CD = re.compile(r"""(?:^|[;&|]\s*)cd\s+(?:"([^"]+)"|'([^']+)'|([^\s;&|]+))""")


def candidate_docs(command, cwd):
    """Handoff documents named in a shell command, resolved against the session cwd and any `cd DIR`."""
    bases = [cwd] if cwd else []
    for m in _CD.finditer(command):
        d = os.path.expanduser(next(g for g in m.groups() if g))
        bases.append(d if os.path.isabs(d) else os.path.join(cwd or "", d))
    out = []
    for m in _MD.finditer(command):
        raw = next(g for g in m.groups() if g)
        for raw in [raw] + ([_ASSIGN.sub("", raw, count=1)] if _ASSIGN.match(raw) else []):
            raw = os.path.expanduser(raw)
            p = next((p for p in (os.path.realpath(raw if b is None else os.path.join(b, raw))
                                  for b in ([None] if os.path.isabs(raw) else bases))
                      if os.sep + HANDOFF_DIR + os.sep in p and os.path.isfile(p)), None)
            if p:
                if p not in out:
                    out.append(p)
                break
    return out


def on_tool_use(payload, cfg, now):
    """PostToolUse/PostToolUseFailure(Bash) hook: when session-handoff's validator was run on a handoff document
    in the main conversation, validate it again here and register it for this session if it passes. Silent:
    nothing is printed (the hook must not add text to the conversation); the outcome is kept in the state."""
    if payload.get("tool_name") != "Bash" or payload.get("agent_id"):
        return
    command = (payload.get("tool_input") or {}).get("command")
    sid = payload.get("session_id")
    if not isinstance(command, str) or "validate_handoff.py" not in command or not store.valid_session_id(sid):
        return
    named = candidate_docs(command, payload.get("cwd"))
    docs = [p for p in named if not re.search(r"checkpoint-[0-9a-f]{8}", os.path.basename(p))]  # `checkpoint done`
    if not named and _RUNS_VALIDATOR.search(command):
        # the validator ran on something the hook cannot resolve (e.g. a variable set elsewhere): say so
        with store.session(sid, blocking=True, timeout=3.0, now=now) as st:
            if st is not None:
                st["handoff_last_check"] = {
                    "ts": now, "file": "(no document identified)", "ok": False,
                    "detail": "no handoff document identified in the validator command; if it passed, run: "
                              "context-health handoff done --session %s --file <handoff.md>" % sid}
        return
    for path in docs[:1]:  # one validator call validates one document; bounded work inside the hook timeout
        tool_use_id = payload.get("tool_use_id")
        if tool_use_id and not _persisted(sid, tool_use_id):
            # The validator's own message is not in the transcript yet (Claude Code may persist it after the tool
            # round; observed in 2.1.352, timing varies), so a Write/Edit in that same message cannot be seen and an
            # older one would be taken instead. A detached process registers once the message is there; the hook
            # returns at once. Pending is recorded first so the process's outcome always comes after it.
            _last_check(sid, now, path, False, "waiting for this message to reach the transcript (Write/Edit and "
                                               "validator in the same message)", pending=True)
            if _spawn_deferred(sid, path, tool_use_id):
                continue
        ok, msg, _ = register(sid, path, "handoff", cfg, now, source="hook", timeout=8)
        _last_check(sid, now, path, ok, msg)


def _last_check(sid, now, path, ok, msg, pending=False):
    with store.session(sid, blocking=True, timeout=3.0, now=now) as st:
        if st is not None:
            st["handoff_last_check"] = dict({"ts": now, "file": os.path.basename(path), "ok": ok,
                                             "detail": "" if ok else msg[:200]}, **({"pending": True} if pending else {}))


def _persisted(sid, tool_use_id):
    """Has Claude Code already written the validator's own tool call to the transcript? Unknown counts as no."""
    tracked = store.load(sid) or {}
    return bool(tool_use_id) and transcript.tool_use_persisted(tracked.get("transcript_path"), tool_use_id)


def _spawn_deferred(sid, path, tool_use_id):
    args = [sys.executable, "-I", "-S", os.path.join(config.root_dir(), "bin", "chm.py"), "handoff", "deferred",
            "--session", sid, "--file", path] + (["--tool-use-id", tool_use_id] if tool_use_id else [])
    try:  # own session and no inherited pipes: Claude Code must not wait for it
        subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True, close_fds=True)
        return True
    except OSError:
        return False


def deferred(sid, path, tool_use_id, cfg, now):
    """Background half of the hook: wait until the validator's message is in the transcript (a Write/Edit in the same
    message is written before it), then register as the hook would have. Gives up waiting after DEFER_MAX_S."""
    tpath = (store.load(sid) or {}).get("transcript_path")
    t0 = time.monotonic()
    size = -1
    while time.monotonic() - t0 < DEFER_MAX_S:
        try:
            cur = os.path.getsize(tpath)
        except (OSError, TypeError):
            _last_check(sid, now, path, False, "deferred registration: the session transcript cannot be read")
            return 1
        if cur != size:
            size = cur
            if transcript.tool_use_persisted(tpath, tool_use_id):
                break
        time.sleep(DEFER_POLL_S)
    now += time.monotonic() - t0
    ok, msg, _ = register(sid, path, "handoff", cfg, now, source="hook (deferred)", timeout=30)
    _last_check(sid, now, path, ok, msg)
    return 0 if ok else 1


def main(args, cfg, now, kind="checkpoint"):
    sub = args[0] if args else ""
    sid = path = tool_use_id = None
    i = 1
    while i < len(args):
        if args[i] == "--session" and i + 1 < len(args):
            sid = args[i + 1]
            i += 2
        elif args[i] == "--file" and i + 1 < len(args):
            path = args[i + 1]
            i += 2
        elif args[i] == "--tool-use-id" and i + 1 < len(args):
            tool_use_id = args[i + 1]
            i += 2
        else:
            i += 1
    if sub == "info" and kind == "checkpoint":
        return info(sid, cfg, now)
    if sub == "done":
        return done(sid, path, cfg, now, kind=kind)
    if sub == "deferred" and kind == "handoff" and store.valid_session_id(sid) and path and tool_use_id:  # hook
        return deferred(sid, path, tool_use_id, cfg, now)
    print("usage: context-health checkpoint info --session ID | done --session ID --file PATH\n"
          "       context-health handoff done --session ID --file PATH")
    return 2
