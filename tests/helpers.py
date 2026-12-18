"""Test harness: drives the real CLI as subprocesses (like Claude Code does) with an
injected clock, isolated state/config dirs and synthetic transcripts whose line shapes
were copied from real Claude Code 2.1.351 transcripts (metadata only)."""
import json
import os
import subprocess
import sys
import tempfile
import uuid as uuidlib
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHM = os.path.join(ROOT, "bin", "chm.py")
PY = sys.executable
sys.path.insert(0, ROOT)
T0 = 1_800_000_000.0  # fixed epoch for deterministic tests


def iso(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class Env:
    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.state = os.path.join(self.dir, "state")
        self.projects = os.path.join(self.dir, "projects", "-proj")
        os.makedirs(self.projects)
        self.cfg = os.path.join(self.dir, "config.json")

    def env(self, now=None, extra=None):
        e = dict(os.environ)
        e.update({"CHM_STATE_DIR": self.state, "CHM_CONFIG": self.cfg, "CLAUDE_CONFIG_DIR": self.dir,
                  "COLUMNS": "140", "NO_COLOR": "1"})
        e.pop("CLAUDE_CODE_SESSION_ID", None)
        if now is not None:
            e["CHM_NOW"] = repr(now)
        if extra:
            e.update(extra)
        return e

    def run(self, args, payload=None, now=None, extra=None, raw=None):
        data = raw if raw is not None else (json.dumps(payload).encode() if payload is not None else b"")
        p = subprocess.run([PY, "-I", "-S", CHM] + args, input=data, capture_output=True,
                           env=self.env(now, extra), timeout=30)
        return p

    def write_config(self, obj):
        with open(self.cfg, "w") as f:
            f.write(obj if isinstance(obj, str) else json.dumps(obj))

    def close(self):
        self.tmp.cleanup()


class Session:
    """A simulated Claude Code session (one session_id, one transcript)."""

    def __init__(self, env, sid=None, model="claude-opus-5-5", display="Opus 5.5", window=1_000_000,
                 ac_window=400_000, transcript=None):
        self.env = env
        self.sid = sid or str(uuidlib.uuid4())
        self.model, self.display, self.window, self.ac = model, display, window, ac_window
        self.transcript = transcript or os.path.join(env.projects, self.sid + ".jsonl")
        if not os.path.exists(self.transcript):
            open(self.transcript, "w").close()
        self.now = T0

    # -- transcript writers (metadata-only lines, same shape as real ones)
    def _append(self, rec):
        with open(self.transcript, "a") as f:
            f.write(json.dumps(rec, separators=(",", ":")) + "\n")

    def t_assistant(self, tokens, ts=None, sidechain=False):
        ts = ts or self.now
        self._append({"parentUuid": None, "isSidechain": sidechain, "type": "assistant", "timestamp": iso(ts),
                      "sessionId": self.sid, "uuid": str(uuidlib.uuid4()),
                      "message": {"model": self.model, "role": "assistant", "content": [{"type": "text", "text": "x"}],
                                  "usage": {"input_tokens": 2, "cache_creation_input_tokens": 1000,
                                            "cache_read_input_tokens": tokens - 1002, "output_tokens": 7}}})

    def t_boundary(self, trigger, pre, post_summary, ts=None, uid=None, duration=30000):
        uid = uid or str(uuidlib.uuid4())
        self._append({"type": "system", "subtype": "compact_boundary", "content": "Conversation compacted",
                      "timestamp": iso(ts or self.now), "uuid": uid, "sessionId": self.sid, "level": "info",
                      "compactMetadata": {"trigger": trigger, "preTokens": pre, "postTokens": post_summary,
                                          "cumulativeDroppedTokens": pre - post_summary, "durationMs": duration}})
        return uid

    # -- official interfaces
    def base(self):
        return {"session_id": self.sid, "transcript_path": self.transcript, "cwd": "/proj"}

    def hook(self, event, **fields):
        p = dict(self.base(), hook_event_name=event, **fields)
        return self.env.run(["hook", event], p, now=self.now)

    def statusline(self, tokens=None, pct=None, window=None, null=False, zero=False, columns=None, extra=None):
        cw = {"context_window_size": window or self.window, "total_input_tokens": 0, "total_output_tokens": 0,
              "current_usage": None, "used_percentage": None, "remaining_percentage": None}
        if zero:
            cw.update(used_percentage=0, remaining_percentage=100)
        elif not null and tokens is not None:
            if pct is None:
                pct = int(round(tokens * 100.0 / self.ac))
            cw.update(total_input_tokens=tokens, used_percentage=pct, remaining_percentage=100 - pct,
                      current_usage={"input_tokens": 2, "output_tokens": 5, "cache_creation_input_tokens": 1000,
                                     "cache_read_input_tokens": tokens - 1002})
        p = dict(self.base(), model={"id": self.model, "display_name": self.display}, context_window=cw,
                 exceeds_200k_tokens=bool(tokens and tokens > 200000), version="2.1.351")
        e = {"COLUMNS": str(columns)} if columns else None
        if extra:
            e = dict(e or {}, **extra)
        return self.env.run(["statusline"], p, now=self.now, extra=e)

    def turn(self, tokens, advance=60):
        """One model API call: transcript usage line + status line refresh."""
        self.now += advance
        self.t_assistant(tokens)
        return self.statusline(tokens)

    def compact(self, trigger, pre, post_summary, post_context, hooks=True, advance=30, boundary=True):
        """Full compaction as observed in 2.1.351: PreCompact -> boundary -> SessionStart(compact) ->
        PostCompact -> zeroed status line -> first fresh call."""
        self.now += advance
        if hooks:
            self.hook("PreCompact", trigger=trigger, custom_instructions=None)
        self.now += 10
        if boundary:
            self.t_boundary(trigger, pre, post_summary)
        if hooks:
            self.hook("SessionStart", source="compact", model=self.model)
            self.hook("PostCompact", trigger=trigger, compact_summary="SECRET SUMMARY TEXT")
        self.statusline(zero=True)
        return self.turn(post_context, advance=20)

    def state(self):
        from chm import store  # noqa
        with open(os.path.join(self.env.state, "sessions", self.sid + ".json")) as f:
            return json.load(f)

    def report(self, as_json=True):
        args = ["report", "--session", self.sid] + (["--json"] if as_json else [])
        p = self.env.run(args, now=self.now)
        return json.loads(p.stdout) if as_json else p.stdout.decode()
