"""v1.1: actionable recommendations and continuity checkpoints (simulated: real CLI processes, synthetic data).

The validator used is session-handoff's real validate_handoff.py (vendored copy)."""
import concurrent.futures
import fcntl
import json
import os
import re
import shutil
import subprocess
import unittest

from helpers import Env, Session, ROOT, PY, T0

VENDOR_HANDOFF = os.path.join(ROOT, "vendor", "session-handoff")
NATIVE_COMMANDS = {"/compact", "/clear"}  # built into Claude Code 2.1.351 (verified in real sessions)

GOOD_DOC = """# Handoff: checkpoint

## Session Metadata
- Created: 2026-12-17 13:00:00
- Project: /proj

## Current State Summary
Implementing the v1.1 action line of the monitor; the renderer and the action mapping are done and tested.

## Important Context
The engine rules must not change; the overlay only turns PREPARE CHECKPOINT into CONTINUITY SAVED.

## Immediate Next Steps
1. Write the installer step for the new skill and run the full suite again afterwards.

## Architecture Overview
Hooks and status line feed per-session JSON state; engine evaluates; actions layer maps states to commands.

## Critical Files
chm/actions.py and chm/checkpoint.py hold the new logic.

## Files Modified
chm/render.py, chm/report.py.

## Decisions Made
Reuse session-handoff scripts instead of a new template, to avoid duplicating its validator.

## Assumptions Made
Skills are invoked explicitly by the user.

## Potential Gotchas
A fork copies its parent's transcript but not its checkpoint.
"""


class Base(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        skills = os.path.join(self.env.dir, "skills")
        shutil.copytree(VENDOR_HANDOFF, os.path.join(skills, "session-handoff"))
        os.makedirs(os.path.join(skills, "session-checkpoint"))
        with open(os.path.join(skills, "session-checkpoint", "SKILL.md"), "w") as f:
            f.write("---\nname: session-checkpoint\n---\n")
        self.proj = os.path.join(self.env.dir, "proj")
        self.hdir = os.path.join(self.proj, ".claude", "handoffs")
        os.makedirs(self.hdir)
        self.env.write_config({"checkpoint_refresh_growth_pp": 20})

    def tearDown(self):
        self.env.close()

    def doc(self, name=None, text=GOOD_DOC, mtime=None):
        """A checkpoint document of the current session (self.cur), written 'now' on the simulated clock."""
        name = name or "2026-12-17-130000-checkpoint-%s.md" % self.cur.sid[:8]
        p = os.path.join(self.hdir, name)
        with open(p, "w") as f:
            f.write(text)
        t = mtime if mtime is not None else self.cur.now
        os.utime(p, (t, t))
        return p

    def two_compactions(self, s):
        """Healthy history: 2 own compactions, context 41% -> PREPARE CHECKPOINT · 2 compactions."""
        self.cur = s
        s.hook("SessionStart", source="startup")
        for _ in range(2):
            s.turn(300_000, advance=3 * 3600)
            s.compact("auto", 301_000, 25_000, 60_000)
        out = s.turn(164_000).stdout.decode()
        self.assertIn("PREPARE CHECKPOINT", out)
        return out

    def done(self, s, path):
        return self.env.run(["checkpoint", "done", "--session", s.sid, "--file", path], now=s.now)


class TActionMapping(Base):
    """Every engine state maps to the right command; /clear never precedes a handoff."""

    def decide(self, state, own=0, fired=(), cwd=None, total=None):
        total = own if total is None else total
        os.environ["CLAUDE_CONFIG_DIR"] = self.env.dir
        try:
            from chm import actions, config, engine
            cfg = dict(config.DEFAULTS)
            result = {"state": state, "color": engine.COLOR[state], "history": {"own": own, "total": total},
                      "fired_states": list(fired) or [state], "stale": False, "ac_window": 400_000}
            return actions.decide({"cwd": cwd}, result, cfg, 0)
        finally:
            os.environ.pop("CLAUDE_CONFIG_DIR", None)

    def test_all_states(self):
        from chm import engine
        expected = {
            "INSUFFICIENT DATA": None, "CONTINUE": None, "MONITOR": None,
            "PREPARE CHECKPOINT": "/session-checkpoint",
            "EVALUATE COMPACT": "/compact <what to keep>",
            "PREPARE HANDOFF": "/session-handoff",
            "NEW SESSION ADVISED": "/session-handoff → /clear → /session-handoff resume",
            "CRITICAL": "/compact <what to keep>",
        }
        self.assertEqual(set(expected), set(engine.STATES))
        for state, cmd in expected.items():
            self.assertEqual(self.decide(state)["command"], cmd, state)
        self.assertIn("wait for background agents", self.decide("NEW SESSION ADVISED")["extra"])

    def test_critical_depends_on_cause(self):
        self.assertEqual(self.decide("CRITICAL", own=0)["command"], "/compact <what to keep>")
        self.assertEqual(self.decide("CRITICAL", own=1)["command"], "/compact <what to keep>")
        after_many = self.decide("CRITICAL", own=2)
        self.assertTrue(after_many["command"].startswith("/session-handoff → /clear"))
        self.assertIn("wait for background agents", after_many["extra"])
        fork = self.decide("CRITICAL", own=0, total=2)  # inherited summaries count, as in the engine
        self.assertTrue(fork["command"].startswith("/session-handoff"))
        quality = self.decide("CRITICAL", own=1, fired=("CRITICAL", "PREPARE HANDOFF"))
        self.assertTrue(quality["command"].startswith("/session-handoff"))

    def test_clear_never_before_handoff(self):
        from chm import engine
        for state in engine.STATES:
            for own in (0, 3):
                cmd = self.decide(state, own=own)["command"] or ""
                if "/clear" in cmd:
                    self.assertLess(cmd.index("handoff"), cmd.index("/clear"), (state, cmd))

    def test_missing_skills_fall_back(self):
        shutil.rmtree(os.path.join(self.env.dir, "skills"))
        cp = self.decide("PREPARE CHECKPOINT")["command"]
        self.assertFalse(cp.startswith("/session-checkpoint"), cp)
        self.assertIn("not installed", cp)
        ho = self.decide("NEW SESSION ADVISED")["command"]
        self.assertIn("not installed", ho)
        self.assertLess(ho.index("handoff note"), ho.index("/clear"))
        # a project-level skill counts as available
        os.makedirs(os.path.join(self.proj, ".claude", "skills", "session-handoff"))
        with open(os.path.join(self.proj, ".claude", "skills", "session-handoff", "SKILL.md"), "w") as f:
            f.write("---\nname: session-handoff\n---\n")
        self.assertEqual(self.decide("PREPARE HANDOFF", cwd=self.proj)["command"], "/session-handoff")


class TStatusLineActions(Base):
    def test_action_line_only_when_actionable_and_width(self):
        s = Session(self.env)
        s.hook("SessionStart", source="startup")
        out = s.turn(60_000).stdout.decode()
        self.assertIn("CONTINUE", out)
        self.assertEqual(len(out.strip().splitlines()), 2)  # no instructions on CONTINUE
        out = self.two_compactions(Session(self.env))
        lines = out.strip().splitlines()
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[2].startswith("Action: /session-checkpoint"), lines)
        self.assertNotIn("/session-checkpoint", lines[1])  # command shown once, on the action line
        s2 = Session(self.env)
        self.two_compactions(s2)
        mid = s2.statusline(164_000, columns=80).stdout.decode().strip().splitlines()
        self.assertEqual(mid[2], "→ /session-checkpoint")
        for cols in (59, 50, 40):
            narrow = re.sub(r"\x1b\[[0-9;]*m", "", s2.statusline(164_000, columns=cols).stdout.decode().strip())
            self.assertEqual(len(narrow.splitlines()), 1)
            self.assertLessEqual(len(narrow), cols)
            self.assertIn("→ /session-checkpoint", narrow, cols)  # the command survives narrowing

    def test_after_compact_insufficient_data_has_no_action_but_history_rules_keep_it(self):
        s = Session(self.env)
        s.hook("SessionStart", source="startup")
        s.turn(352_000)
        s.now += 10
        s.hook("PreCompact", trigger="manual", custom_instructions=None)
        s.t_boundary("manual", 352_270, 30_000)
        s.hook("PostCompact", trigger="manual", compact_summary="x")
        out = s.statusline(zero=True).stdout.decode()
        self.assertIn("INSUFFICIENT DATA", out)
        self.assertNotIn("Action:", out)
        self.assertNotIn("CRITICAL", out)
        s2 = Session(self.env)
        s2.hook("SessionStart", source="startup")
        for _ in range(3):
            s2.turn(340_000, advance=3600)
            s2.compact("auto", 345_000, 25_000, 60_000)
        s2.turn(300_000, advance=3600)
        s2.now += 10
        s2.hook("PreCompact", trigger="manual", custom_instructions=None)
        s2.t_boundary("manual", 300_100, 25_000)
        s2.hook("PostCompact", trigger="manual", compact_summary="x")
        out = s2.statusline(zero=True).stdout.decode()
        self.assertIn("measuring after compaction", out)
        self.assertIn("PREPARE HANDOFF", out)
        self.assertIn("Action: /session-handoff", out)


class TCheckpoint(Base):
    def test_before_and_after_registration(self):
        s = Session(self.env)
        self.two_compactions(s)
        info = self.env.run(["checkpoint", "info", "--session", s.sid], now=s.now).stdout.decode()
        self.assertIn("slug: checkpoint-%s" % s.sid[:8], info)
        self.assertIn("previous checkpoint of this session: none", info)
        p = self.done(s, self.doc())
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertIn("registered:", p.stdout.decode())
        ck = s.state()["checkpoint"]
        self.assertEqual((ck["compactions"], ck["verdict"][:5], ck["ctx_tokens"]), (2, "READY", 164_000))
        self.assertNotIn("Current State Summary", json.dumps(s.state()))  # document text is never stored
        s.now += 120
        out = s.statusline(165_000).stdout.decode()
        self.assertIn("CONTINUITY SAVED · 2 compactions · 2m ago", out)
        self.assertIn("Action: continue working", out)
        self.assertNotIn("PREPARE CHECKPOINT", out)
        rep = s.report(as_json=False)
        self.assertIn("Recommendation: CONTINUITY SAVED (engine: PREPARE CHECKPOINT)", rep)
        self.assertIn("Continuity checkpoint: fresh", rep)
        info = self.env.run(["checkpoint", "info", "--session", s.sid], now=s.now).stdout.decode()
        self.assertIn("continues-from: 2026-12-17-130000-checkpoint-%s.md" % s.sid[:8], info)

    def test_failed_validation_is_not_registered(self):
        s = Session(self.env)
        self.two_compactions(s)
        bad = self.doc(text=GOOD_DOC.replace("Implementing the v1.1", "[TODO: summary] Implementing"))
        p = self.done(s, bad)
        self.assertEqual(p.returncode, 1)
        self.assertIn("NOT registered: validation failed", p.stdout.decode())
        self.assertNotIn("checkpoint", s.state())
        self.assertIn("Action: /session-checkpoint", s.statusline(164_000).stdout.decode())
        secret = self.doc(name="2026-12-17-130001-checkpoint-%s.md" % s.sid[:8],
                          text=GOOD_DOC + "\napi_key = 'abcdefghijklmnopqrstuvwxyz'\n")
        self.assertEqual(self.done(s, secret).returncode, 1)
        self.assertNotIn("checkpoint", s.state())

    def test_registration_failures(self):
        s = Session(self.env)
        self.two_compactions(s)
        outside = os.path.join(self.proj, "notes.md")
        with open(outside, "w") as f:
            f.write(GOOD_DOC)
        cases = [
            (["--session", s.sid, "--file", outside], "must be a .md file under"),
            (["--session", s.sid, "--file", os.path.join(self.hdir, "missing.md")], "file not found"),
            (["--session", "../../etc", "--file", self.doc()], "invalid session id"),
            (["--session", "aaaaaaaa-0000-0000-0000-000000000000", "--file", self.doc()], "not tracked"),
        ]
        for args, msg in cases:
            p = self.env.run(["checkpoint", "done"] + args, now=s.now)
            self.assertEqual(p.returncode, 1, args)
            self.assertIn(msg, p.stdout.decode(), args)
        shutil.rmtree(os.path.join(self.env.dir, "skills", "session-handoff"))
        p = self.done(s, self.doc())
        self.assertIn("validator not found", p.stdout.decode())
        self.assertNotIn("checkpoint", s.state())

    def test_only_this_sessions_new_document_can_be_registered(self):
        """Review defect 1: any READY doc under any .claude/handoffs/ used to register for any session."""
        a = Session(self.env)
        self.two_compactions(a)
        a_doc = self.doc()
        b = Session(self.env)
        self.two_compactions(b)
        p = self.done(b, a_doc)  # another session's checkpoint
        self.assertEqual(p.returncode, 1)
        self.assertIn("not this session's checkpoint", p.stdout.decode())
        old_handoff = self.doc(name="2026-12-16-090000-auth-work.md")  # an earlier handoff of another task
        self.assertIn("not this session's checkpoint", self.done(b, old_handoff).stdout.decode())
        stale_doc = self.doc(mtime=T0 - 86400)  # right name, written before the session existed
        p = self.done(b, stale_doc)
        self.assertIn("predates this session", p.stdout.decode())
        self.assertNotIn("checkpoint", b.state())
        self.assertIn("Action: /session-checkpoint", b.statusline(164_000).stdout.decode())

    def test_checkpoint_registered_while_measuring_gets_a_baseline(self):
        """Review defect 2: registered right after /compact (no fresh sample) skipped the growth rule forever."""
        s = Session(self.env)
        self.two_compactions(s)
        s.turn(300_000, advance=3 * 3600)
        s.now += 30
        s.hook("PreCompact", trigger="manual", custom_instructions=None)
        s.now += 10
        s.t_boundary("manual", 301_000, 25_000)
        s.hook("PostCompact", trigger="manual", compact_summary="x")
        s.statusline(zero=True)
        self.assertEqual(self.done(s, self.doc()).returncode, 0)
        self.assertIsNone(s.state()["checkpoint"]["ctx_tokens"])
        s.turn(60_000)
        self.assertEqual(s.state()["checkpoint"]["ctx_tokens"], 60_000)
        s.turn(150_000)  # +22 pp of the window since the baseline
        cont = s.report()["recommendation"]["continuity"]
        self.assertEqual(cont["status"], "stale")
        self.assertIn("context +", cont["reason"])

    def test_registration_fails_when_state_is_busy(self):
        s = Session(self.env)
        self.two_compactions(s)
        lock = os.path.join(self.env.state, "sessions", s.sid + ".json.lock")
        with open(lock, "a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            p = self.done(s, self.doc())
        self.assertEqual(p.returncode, 1)
        self.assertIn("busy", p.stdout.decode())
        self.assertNotIn("checkpoint", s.state())

    def test_deleted_or_changed_document_needs_update(self):
        s = Session(self.env)
        self.two_compactions(s)
        path = self.doc()
        self.assertEqual(self.done(s, path).returncode, 0)
        with open(path, "a") as f:
            f.write("\nedited later\n")
        out = s.statusline(164_000).stdout.decode()
        self.assertIn("PREPARE CHECKPOINT", out)
        self.assertIn("update: checkpoint file changed since validation", out)
        os.unlink(path)
        out = s.statusline(164_000).stdout.decode()
        self.assertIn("update: checkpoint file missing", out)

    def test_stale_after_growth_or_compaction_and_never_suppresses_higher_alerts(self):
        s = Session(self.env)
        self.two_compactions(s)
        self.assertEqual(self.done(s, self.doc()).returncode, 0)
        out = s.turn(245_000).stdout.decode()  # +20 pp of the ~400k window
        self.assertIn("PREPARE CHECKPOINT", out)
        self.assertIn("update: context +20 pp since the checkpoint", out)
        # a later compaction: 3 compactions -> PREPARE HANDOFF is shown, not CONTINUITY SAVED
        s.turn(300_000, advance=3 * 3600)
        out = s.compact("auto", 301_000, 25_000, 60_000).stdout.decode()
        self.assertIn("PREPARE HANDOFF", out)
        self.assertIn("Action: /session-handoff", out)
        self.assertNotIn("CONTINUITY SAVED", out)

    def test_critical_is_not_suppressed_by_fresh_checkpoint(self):
        self.env.write_config({"checkpoint_refresh_growth_pp": 100})
        s = Session(self.env)
        self.two_compactions(s)
        self.assertEqual(self.done(s, self.doc()).returncode, 0)
        out = s.turn(350_000).stdout.decode()
        self.assertIn("CRITICAL", out)
        self.assertIn("Action: /session-handoff → /clear → /session-handoff resume", out)
        self.assertIn("wait for background agents", out)

    def test_other_session_and_resume(self):
        a = Session(self.env)
        self.two_compactions(a)
        self.assertEqual(self.done(a, self.doc()).returncode, 0)
        b = Session(self.env)  # concurrent session in the same project
        out = self.two_compactions(b)
        self.assertIn("Action: /session-checkpoint", out)
        a.now += 3600
        a.hook("SessionEnd", reason="prompt_input_exit")
        a.now += 3600
        a.hook("SessionStart", source="resume", context_tokens=164_000, seconds_since_last_response=7200)
        out = a.statusline(164_000).stdout.decode()
        self.assertIn("CONTINUITY SAVED", out)

    def test_fork_sees_parent_checkpoint_as_inherited(self):
        p = Session(self.env)
        self.two_compactions(p)
        self.assertEqual(self.done(p, self.doc()).returncode, 0)
        child = "11111111-2222-3333-4444-555555555555"
        path = os.path.join(self.env.projects, child + ".jsonl")
        with open(p.transcript) as src, open(path, "w") as dst:
            dst.write(src.read())
            dst.write(json.dumps({"type": "derived-from", "sessions": [{"id": p.sid, "via": "fork"}]}) + "\n")
        c = Session(self.env, sid=child, transcript=path)
        c.now = p.now + 600
        c.hook("SessionStart", source="fork", context_tokens=164_000)
        out = c.turn(166_000).stdout.decode()
        self.assertIn("PREPARE CHECKPOINT", out)
        self.assertIn("update: the parent session's checkpoint is not this fork's", out)
        rep = c.report(as_json=False)
        self.assertIn("inherited from parent %s" % p.sid[:8], rep)
        self.assertNotIn("checkpoint", c.state())

    def test_concurrent_registrations_and_refreshes(self):
        s = Session(self.env)
        self.two_compactions(s)
        paths = [self.doc(name="2026-12-17-13000%d-checkpoint-%s.md" % (i, s.sid[:8])) for i in range(6)]
        with concurrent.futures.ThreadPoolExecutor(12) as ex:
            futs = [ex.submit(self.done, s, p) for p in paths]
            futs += [ex.submit(s.statusline, 164_000 + i) for i in range(12)]
            results = [f.result() for f in futs]
        self.assertTrue(all(r.returncode == 0 for r in results[:6]), [r.stdout for r in results[:6]])
        st = s.state()
        self.assertEqual(st["checkpoint"]["count"], 6)
        self.assertIn(st["checkpoint"]["path"], [os.path.realpath(p) for p in paths])


class TInstallSkill(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        self.root = os.path.join(self.env.dir, "x", "context-health")
        shutil.copytree(ROOT, self.root, ignore=shutil.ignore_patterns("state", "backups", "install-manifest.json",
                                                                        "__pycache__", "config.json", ".git"))
        self.settings = os.path.join(self.env.dir, "settings.json")
        self.skills = os.path.join(self.env.dir, "skills")
        self.bin = os.path.join(self.env.dir, "bin")
        os.makedirs(self.bin)
        with open(self.settings, "w") as f:
            f.write("{}\n")

    def tearDown(self):
        self.env.close()

    def run_cli(self, *args):
        e = dict(os.environ, CHM_ROOT=self.root, CLAUDE_CONFIG_DIR=self.env.dir,
                 CHM_CONFIG=os.path.join(self.root, "config.json"), CHM_STATE_DIR=os.path.join(self.root, "state"))
        p = subprocess.run([PY, "-I", "-S", os.path.join(self.root, "bin", "chm.py")] + list(args) +
                           ["--settings-file", self.settings, "--skills-dir", self.skills, "--python", PY,
                            "--bin-dir", self.bin],  # never touch the real ~/.local/bin
                           capture_output=True, env=e, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr.decode())
        return p.stdout.decode()

    def test_suggested_commands_exist_after_install_and_uninstall_removes_them(self):
        self.run_cli("install")
        from chm import actions, engine  # noqa
        names = {}
        for d in os.listdir(self.skills):
            m = re.search(r"^name: (\S+)$", open(os.path.join(self.skills, d, "SKILL.md")).read(), re.M)
            names[m.group(1)] = d
        os.environ["CLAUDE_CONFIG_DIR"] = self.env.dir
        try:
            from chm import config
            cfg = dict(config.DEFAULTS)
            for state in engine.STATES:
                for own in (0, 3):
                    r = {"state": state, "color": "x", "history": {"own": own, "total": own},
                         "fired_states": [state],
                         "stale": False, "ac_window": None}
                    cmd = actions.decide({}, r, cfg, 0)["command"] or ""
                    self.assertNotIn("not installed", cmd)
                    for word in re.findall(r"(/[a-z-]+)", cmd):
                        self.assertTrue(word in NATIVE_COMMANDS or word[1:] in names, (state, word))
        finally:
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
        skill = open(os.path.join(self.skills, "session-checkpoint", "SKILL.md")).read()
        self.assertIn("disable-model-invocation: true", skill)
        self.assertNotIn("@@", skill)
        self.assertIn('checkpoint done --session ${CLAUDE_SESSION_ID} --file', skill)
        self.assertIn(os.path.join(self.skills, "session-handoff", "scripts", "create_handoff.py"), skill)
        self.run_cli("install")
        self.run_cli("uninstall")
        self.assertFalse(os.path.exists(os.path.join(self.skills, "session-checkpoint")))

    def test_no_handoff_without_scripts_skips_checkpoint_skill(self):
        out = self.run_cli("install", "--no-handoff")
        self.assertIn("skipped /session-checkpoint", out)
        self.assertFalse(os.path.exists(os.path.join(self.skills, "session-checkpoint")))


if __name__ == "__main__":
    unittest.main()
