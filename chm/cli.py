"""Command-line entry point. Hooks and the status line must never break Claude Code:
every path exits 0, hooks print nothing to stdout (SessionStart/PreCompact stdout
would be injected into the conversation), and errors go to a bounded log."""
import json
import os
import sys
import time
import traceback

from . import actions, checkpoint, collector, config, engine, render, report, store

ERRLOG_MAX = 64 * 1024


def _now():
    v = os.environ.get("CHM_NOW")  # test hook: deterministic clock
    try:
        return float(v) if v else time.time()
    except ValueError:
        return time.time()


def _log_error(where):
    try:
        store.ensure_dirs()
        path = os.path.join(config.state_dir(), "errors.log")
        if os.path.exists(path) and os.path.getsize(path) > ERRLOG_MAX:
            os.replace(path, path + ".1")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as f:
            f.write("%s %s %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%S"), where,
                                     traceback.format_exc().strip().splitlines()[-1]))
    except Exception:
        pass


def _heartbeat(event, now):
    path = os.path.join(config.state_dir(), "heartbeat.json")
    try:
        try:
            with open(path, encoding="utf-8") as f:
                hb = json.load(f)
        except (OSError, ValueError):
            hb = {}
        if now - hb.get(event, 0) < 30:
            return
        hb[event] = now
        store.write_atomic(path, hb)
    except Exception:
        pass


def _read_stdin():
    raw = sys.stdin.buffer.read() if not sys.stdin.isatty() else b""
    try:
        payload = json.loads(raw.decode("utf-8")) if raw else {}
    except ValueError:
        payload = {}
    return raw, payload if isinstance(payload, dict) else {}


def _env_overrides(cfg):
    v = os.environ.get("CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS")
    if v and v.isdigit():
        cfg["idle_compact_min_tokens"] = int(v)
    return cfg


def cmd_hook(event):
    now = _now()
    try:
        _, payload = _read_stdin()
        if event in ("PostToolUse", "PostToolUseFailure"):  # a validated /session-handoff document
            cfg, _ = config.load()
            checkpoint.on_tool_use(payload, cfg, now)
            _heartbeat("PostToolUse", now)
            return 0
        handler = collector.HOOKS.get(event)
        sid = payload.get("session_id")
        if not handler or not store.valid_session_id(sid):
            return 0
        cfg, _ = config.load()
        with store.session(sid, blocking=True, timeout=5.0, now=now) as st:
            if st is None:
                return 0
            first_sight = not st.get("hooks_seen") and not st.get("last_sample")
            if payload.get("transcript_path"):
                st["transcript_path"] = payload["transcript_path"]
            if event == "SessionStart" and payload.get("source") == "fork" and not st["origin"]["observed_start"]:
                st["origin"]["fork_time"] = now  # before sync, so copied boundaries count as inherited
            if event in ("PostCompact", "SessionEnd"):
                handler(st, payload, now, cfg)
                collector.sync_transcript(st, cfg, now)
            else:
                handler(st, payload, now, cfg)
                if event == "SessionStart":
                    collector.sync_transcript(st, cfg, now, cross_check=first_sight and
                                              payload.get("source") not in ("startup", "clear", "fork"))
        _heartbeat(event, now)
        if event == "SessionStart":
            store.prune(cfg["retention_days"], now)
    except Exception:
        _log_error("hook:%s" % event)
    return 0


def cmd_statusline():
    now = _now()
    raw = b""
    try:
        raw, payload = _read_stdin()
        cfg, warnings = config.load()
        _env_overrides(cfg)
        sid = payload.get("session_id")
        columns = int(os.environ.get("COLUMNS") or 0) or 120
        pre = render.passthrough(cfg.get("passthrough_command"), raw, cfg["passthrough_timeout_ms"])
        if not store.valid_session_id(sid):
            print(pre + ("\n" if pre else "") + "context-health: no session id")
            return 0
        with store.session(sid, blocking=False, now=now) as st:
            if st is None:  # a hook holds the lock: render read-only, never block the UI
                st = store.load(sid) or store.new_state(sid, now)
                collector.on_statusline(st, payload, now, cfg)
            else:
                first_sight = not st.get("hooks_seen") and not st.get("last_sample") and not st.get("transcript_scan")
                collector.on_statusline(st, payload, now, cfg)
                collector.sync_transcript(st, cfg, now, cross_check=first_sight, budget_s=0.4)
                collector.finalize_pending(st, now)
                actions.backfill_checkpoint(st)
                if first_sight and st["history"] == "unknown":
                    err = st.get("transcript_error") or ""
                    if not err:
                        st["history"] = "reconstructed"
                    elif "unavailable" not in err:
                        st["history"] = "partial"
                    # transcript not created yet (brand-new session): stay "unknown" until SessionStart
            result, memory = engine.evaluate(st, cfg, now)
            st["engine"] = memory
            text = render.render(st, result, cfg, columns, now)
        _heartbeat("statusline", now)
        print((pre + "\n" if pre else "") + text)
    except Exception:
        _log_error("statusline")
        print("context-health: error (run: context-health doctor)")
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        print(__doc__ or "", "\nusage: chm {statusline|hook EVENT|report|doctor|retro|sessions|checkpoint {info,done}|handoff done|install|uninstall}")
        return 2
    cmd, rest = argv[0], argv[1:]
    if cmd == "statusline":
        return cmd_statusline()
    if cmd == "hook":
        return cmd_hook(rest[0] if rest else "")
    cfg, warnings = config.load()
    _env_overrides(cfg)
    if cmd == "report":
        sid = None
        as_json = "--json" in rest
        if "--session" in rest:
            sid = rest[rest.index("--session") + 1]
        sid = report.resolve_session(sid)
        if not sid:
            print("No monitored session found for this directory yet. The status line records it on the next update.")
            return 1
        now = _now()
        print(report.json_report(sid, cfg, now) if as_json else report.text_report(sid, cfg, warnings, now))
        return 0
    if cmd == "doctor":
        print(report.doctor(cfg, warnings))
        return 0
    if cmd == "retro":
        print(report.retro(cfg))
        return 0
    if cmd in ("checkpoint", "handoff"):
        cfg, _ = config.load()
        if rest[:1] == ["deferred"]:  # detached, no stderr: errors go to the log like the hooks'
            try:
                return checkpoint.main(rest, cfg, _now(), kind=cmd)
            except Exception:
                _log_error("handoff:deferred")
                return 1
        return checkpoint.main(rest, cfg, _now(), kind=cmd)
    if cmd == "sessions":
        now = time.time()
        rows = []
        for sid in store.list_sessions():
            st = store.load(sid)
            if st:
                r, _ = engine.evaluate(st, cfg, now)
                rows.append((st["updated_at"], sid, r, st))
        for upd, sid, r, st in sorted(rows, reverse=True)[:30]:
            s = st.get("last_sample") or {}
            print("%s  %s  ctx %5s  compacts %d  %-20s %s" % (
                time.strftime("%m-%d %H:%M", time.localtime(upd)), sid[:8],
                (("~" if r["stale"] else "") + "%d%%" % s["pct"]) if s else "—", r["history"]["total"], actions.decide(st, r, cfg, now)["state"], st.get("cwd") or ""))
        return 0
    if cmd in ("install", "uninstall", "status", "restore-backup"):
        from . import install
        return install.main(cmd, rest)
    print("unknown command: %s" % cmd)
    return 2
