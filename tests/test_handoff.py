"""v1.2: handoff lifecycle (simulated: real CLI processes, synthetic transcripts, the real vendored validator).

A /session-handoff counts only when this session's transcript shows it wrote the document, the document is under
.claude/handoffs/, newer than the session, and session-handoff's validator accepts it. Recognition comes from the
PostToolUse/PostToolUseFailure(Bash) hook that fires when the validator runs, or from `handoff done`."""
import concurrent.futures
import json
import os
import re
import uuid as uuidlib

from helpers import Env, Session, iso  # noqa: F401
from test_actions_checkpoint import Base, GOOD_DOC

HANDOFF_NAME = "2026-12-17-172018-delivery.md"


def _load(path):
    with open(path) as f:
        return json.load(f)


class HBase(Base):
    def write_handoff(self, s, name=HANDOFF_NAME, text=GOOD_DOC, tokens=None, write=True):
        """The session writes a handoff document: file on disk + its Write call in the session's transcript."""
        p = os.path.join(self.hdir, name)
        with open(p, "w") as f:
            f.write(text)
        os.utime(p, (s.now, s.now))
        if write:
            self.write_line(s, p, tokens)
        return p

    def bash_line(self, s, command, tool_use_id="toolu_y"):
        s._append({"parentUuid": None, "isSidechain": False, "type": "assistant", "timestamp": iso(s.now),
                   "sessionId": s.sid, "uuid": str(uuidlib.uuid4()),
                   "message": {"model": s.model, "role": "assistant",
                               "content": [{"type": "tool_use", "id": tool_use_id, "name": "Bash",
                                            "input": {"command": command}}]}})

    def write_line(self, s, p, tokens=None):
        """The assistant line of the session's Write call on p, as Claude Code persists it in the transcript."""
        s._append({"parentUuid": None, "isSidechain": False, "type": "assistant", "timestamp": iso(s.now),
                   "sessionId": s.sid, "uuid": str(uuidlib.uuid4()),
                   "message": {"model": s.model, "role": "assistant",
                               "content": [{"type": "tool_use", "id": "toolu_x", "name": "Write",
                                            "input": {"file_path": p, "content": "(not read by the monitor)"}}],
                               "usage": {"input_tokens": 2, "cache_creation_input_tokens": 1000,
                                         "cache_read_input_tokens": (tokens or 288_000) - 1002,
                                         "output_tokens": 7}}})

    def validated(self, s, command=None, event="PostToolUse", cwd=None, tool="Bash", agent=None, flushed=True,
                  tool_use_id="toolu_y"):
        """Claude Code's hook after the model ran session-handoff's validator (as the real skill does).
        flushed: the validator's own assistant message is already in the transcript (it is not when the same message
        also wrote the document: Claude Code persists the message after the tool round, hooks included)."""
        command = command or ('python3 "%s/skills/session-handoff/scripts/validate_handoff.py" '
                              '.claude/handoffs/%s 2>&1 | grep -E "Score|Verdict" | head -20'
                              % (self.env.dir, HANDOFF_NAME))
        if flushed:
            self.bash_line(s, command)
        else:  # what 2.1.352 writes when the tool starts, before the assistant message (names the same id)
            s._append({"type": "call-started", "sessionId": s.sid, "timestamp": iso(s.now), "toolUseId": "toolu_y",
                       "name": "Bash", "input": {"command": command}})
        payload = dict(s.base(), cwd=cwd or self.proj, hook_event_name=event, tool_name=tool,
                       tool_input={"command": command, "description": "validate"},
                       tool_response={"stdout": "", "stderr": "", "interrupted": False})
        if tool_use_id:
            payload["tool_use_id"] = tool_use_id
        if agent:
            payload["agent_id"] = agent
        r = self.env.run(["hook", event], payload, now=s.now)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout, b"", "the hook must not add text to the conversation")
        return r

    def handoff_state(self, s):
        """2 own compactions and context 72% -> PREPARE HANDOFF (the case reported from real use)."""
        self.two_compactions(s)
        out = s.turn(288_000).stdout.decode()
        self.assertIn("PREPARE HANDOFF", out)
        return out

    def hdone(self, s, path):
        return self.env.run(["handoff", "done", "--session", s.sid, "--file", path], now=s.now)


class THandoffRecognition(HBase):
    def test_prepare_handoff_then_ready_after_validated_handoff(self):
        s = Session(self.env)
        out = self.handoff_state(s)
        self.assertIn("Action: /session-handoff · then continue here or start fresh", out)
        s.now += 30
        self.write_handoff(s)
        s.now += 2
        self.validated(s)
        out = s.statusline(288_000).stdout.decode()
        lines = out.splitlines()
        self.assertIn("HANDOFF READY", lines[1])
        self.assertIn("saved 2s ago", lines[1])
        self.assertEqual(lines[2], "Action: continue here, or /clear → /session-handoff resume · "
                                   "wait for background agents to finish first")
        self.assertNotIn("/session-handoff ·", out)  # no longer asks for the same action
        st = s.state()
        self.assertEqual(st["handoff"]["source"], "hook")
        self.assertEqual(st["handoff"]["ctx_tokens"], 288_000)  # context of the call that wrote it
        self.assertEqual(st["handoff"]["compactions"], 2)
        self.assertEqual(st["handoff"]["verdict"], "READY for handoff")
        self.assertTrue(st["handoff_last_check"]["ok"])
        rep = s.report(as_json=False)
        self.assertIn("Handoff: fresh", rep)
        self.assertIn("restore it: /clear → /session-handoff resume", rep)
        self.assertIn("transition: not done yet", rep)
        j = s.report()["recommendation"]
        self.assertEqual((j["display_state"], j["state"], j["handoff"]["status"]),
                         ("HANDOFF READY", "PREPARE HANDOFF", "fresh"))

    def test_widths(self):
        s = Session(self.env)
        self.handoff_state(s)
        self.write_handoff(s)
        self.validated(s)
        mid = s.statusline(288_000, columns=80).stdout.decode().splitlines()
        self.assertIn("HANDOFF READY", mid[1])
        self.assertTrue(mid[2].startswith("→ continue here, or /clear → /session-handoff resume"))
        narrow = s.statusline(288_000, columns=50).stdout.decode()
        self.assertEqual(len(narrow.splitlines()), 1)
        self.assertIn("HANDOFF READY", narrow)

    def test_command_shapes_seen_in_real_sessions(self):
        from chm import checkpoint
        p = self.write_handoff(Session(self.env), write=False)
        v = "/home/u/.claude/skills/session-handoff/scripts/validate_handoff.py"
        for cmd, cwd in [
            ('python3 "%s" .claude/handoffs/%s 2>&1 | grep -E "Score" | head -20' % (v, HANDOFF_NAME), self.proj),
            ('cd %s && python3 %s .claude/handoffs/%s' % (self.proj, v, HANDOFF_NAME), "/elsewhere"),
            ("python3 %s '%s'" % (v, p), "/elsewhere"),
            ('python3 %s "%s"; echo done' % (v, p), None),
        ]:
            self.assertEqual(checkpoint.candidate_docs(cmd, cwd), [os.path.realpath(p)], cmd)
        self.assertEqual(checkpoint.candidate_docs("python3 %s notes/readme.md" % v, self.proj), [])

    def test_failures_are_not_registered(self):
        s = Session(self.env)
        self.handoff_state(s)
        # 1. validation fails (TODO placeholders left)
        self.write_handoff(s, text=GOOD_DOC.replace("Implementing", "[TODO: fill this] Implementing"))
        self.validated(s, event="PostToolUseFailure")
        st = s.state()
        self.assertNotIn("handoff", st)
        self.assertFalse(st["handoff_last_check"]["ok"])
        self.assertIn("validation failed", st["handoff_last_check"]["detail"])
        self.assertIn("Action: /session-handoff", s.statusline(288_000).stdout.decode())
        self.assertIn("NOT registered: validation failed", s.report(as_json=False))
        # 2. a valid document this session never wrote (no Write/Edit in its transcript)
        s.now += 60
        other = "2026-12-17-172500-not-mine.md"
        self.write_handoff(s, name=other, write=False)
        self.validated(s, command="python3 validate_handoff.py .claude/handoffs/%s" % other)
        self.assertNotIn("handoff", s.state())
        self.assertIn("no Write/Edit of this document", s.state()["handoff_last_check"]["detail"])
        # 3. not a validator call, another tool, a subagent's call, a checkpoint document: ignored, nothing recorded
        self.write_handoff(s)
        for kw in ({"command": "cat .claude/handoffs/%s" % HANDOFF_NAME}, {"tool": "Write"},
                   {"agent": "agent-1"}):
            self.validated(s, **kw)
            self.assertNotIn("handoff", s.state(), kw)
        ck = self.write_handoff(s, name="2026-12-17-130000-checkpoint-%s.md" % s.sid[:8])
        self.validated(s, command="python3 validate_handoff.py %s" % ck)
        self.assertNotIn("handoff", s.state())
        r = self.hdone(s, ck)
        self.assertIn("this is a checkpoint document", r.stdout.decode())
        # 4. CLI registration failures
        for path, why in [("/nope/.claude/handoffs/x.md", "file not found"),
                          (os.path.join(self.proj, "x.txt"), "must be a .md file")]:
            r = self.hdone(s, path)
            self.assertEqual(r.returncode, 1)
            self.assertIn(why, r.stdout.decode())
        # ...and then the real thing passes
        r = self.hdone(s, self.write_handoff(s))
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("registered: %s" % HANDOFF_NAME, r.stdout.decode())

    def test_old_or_other_sessions_document(self):
        a = Session(self.env)
        self.handoff_state(a)
        p = self.write_handoff(a)
        self.validated(a)
        self.assertIn("HANDOFF READY", a.statusline(288_000).stdout.decode())
        b = Session(self.env)  # concurrent session, same project: validates A's handoff (e.g. to review it)
        b.now = a.now + 600
        self.handoff_state(b)
        self.validated(b)
        self.assertNotIn("handoff", b.state())
        self.assertIn("Action: /session-handoff", b.statusline(b.state()["last_sample"]["tokens"]).stdout.decode())
        # a session started after the document was written (e.g. after /clear) cannot register it either
        c = Session(self.env)
        c.now = a.now + 7200
        c.hook("SessionStart", source="clear")
        c.turn(50_000)
        r = self.hdone(c, p)
        self.assertIn("predates this session", r.stdout.decode())


class THookRobustness(HBase):
    """v1.2.1: shapes seen in real use (2026-12-18) that v1.2 missed."""
    V = "/home/u/.claude/skills/session-handoff/scripts/validate_handoff.py"

    def _same_message(self, s, with_write):
        """Write + validator in one assistant message: nothing of it is in the transcript while the hook runs; Claude
        Code appends it ~1 s later, after the tool round (observed in 2.1.352)."""
        import threading
        import time
        p = self.write_handoff(s, write=False)
        cmd = "python3 validate_handoff.py .claude/handoffs/%s" % HANDOFF_NAME

        def flush():
            if with_write:
                self.write_line(s, p)
            self.bash_line(s, cmd)
        late = threading.Timer(1.0, flush)
        late.start()
        t0 = time.monotonic()
        try:
            self.validated(s, command=cmd, flushed=False)
            self.assertLess(time.monotonic() - t0, 1.0, "the hook must not wait: Claude Code waits for it")
            lc = s.state()["handoff_last_check"]
            self.assertTrue(lc.get("pending"), lc)
            self.assertIn("pending: waiting for this message", s.report(as_json=False))
        finally:
            late.join()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and s.state()["handoff_last_check"].get("pending"):
            time.sleep(0.2)
        return s.state()

    def test_write_and_validation_in_the_same_message(self):
        s = Session(self.env)
        self.handoff_state(s)
        s.now += 30
        st = self._same_message(s, with_write=True)
        self.assertTrue(st["handoff_last_check"]["ok"], st["handoff_last_check"])
        self.assertEqual(st["handoff"]["source"], "hook (deferred)")
        self.assertIn("HANDOFF READY", s.statusline(288_000).stdout.decode())

    def test_same_message_without_a_write_is_still_refused(self):
        s = Session(self.env)
        self.handoff_state(s)
        st = self._same_message(s, with_write=False)
        self.assertNotIn("handoff", st)
        self.assertIn("no Write/Edit of this document", st["handoff_last_check"]["detail"])

    def test_rewrite_in_the_same_message_uses_the_new_write(self):
        """UPDATE HANDOFF flow: the session wrote the handoff earlier, then rewrites and validates it in one message.
        The earlier Write is already in the transcript; registering on it would keep the old baseline (independent
        review v1.2.1, finding 1). The hook defers and the registration uses the new Write."""
        s = Session(self.env)
        self.handoff_state(s)
        s.now += 30
        self.write_handoff(s, tokens=200_000)
        s.now += 3600
        st = self._same_message(s, with_write=True)
        self.assertEqual(st["handoff"]["source"], "hook (deferred)")
        self.assertEqual(st["handoff"]["doc_ts"], s.now)
        self.assertEqual(st["handoff"]["ctx_tokens"], 288_000)
        self.assertIn("HANDOFF READY", s.statusline(288_000).stdout.decode())

    def test_payload_without_tool_use_id_is_decided_at_once(self):
        s = Session(self.env)
        self.handoff_state(s)
        self.write_handoff(s, write=False)
        self.validated(s, command="python3 validate_handoff.py .claude/handoffs/%s" % HANDOFF_NAME, flushed=False,
                       tool_use_id=None)
        lc = s.state()["handoff_last_check"]
        self.assertFalse(lc.get("pending"), lc)
        self.assertIn("no Write/Edit of this document", lc["detail"])

    def test_deferred_records_why_it_could_not_finish(self):
        s = Session(self.env)
        self.handoff_state(s)
        p = self.write_handoff(s)
        os.remove(s.transcript)
        r = self.env.run(["handoff", "deferred", "--session", s.sid, "--file", p, "--tool-use-id", "toolu_y"],
                         now=s.now)
        self.assertEqual(r.returncode, 1)
        self.assertIn("transcript", s.state()["handoff_last_check"]["detail"])

    def test_path_held_in_a_shell_variable(self):
        from chm import checkpoint
        p = self.write_handoff(Session(self.env), write=False)
        rel = ".claude/handoffs/%s" % HANDOFF_NAME
        real = ("f=%s && sed -i '' -e 's/^### /## /' -e 's/2026-12-17-x-design.v4.approved.md/2026-12-17-y.md/' $f "
                "&& python3 \"%s\" $f 2>&1 | /usr/bin/grep -E \"Score|Verdict\"" % (rel, self.V))
        for cmd, cwd in [
            (real, self.proj),
            ('f="%s"; python3 %s "$f"' % (rel, self.V), self.proj),
            ("export DOC='%s' && python3 %s \"${DOC}\"" % (p, self.V), "/elsewhere"),
            ("cd %s && H=%s && python3 %s \"$H\"" % (self.proj, rel, self.V), "/elsewhere"),
        ]:
            self.assertEqual(checkpoint.candidate_docs(cmd, cwd), [os.path.realpath(p)], cmd)
        # end to end, with the command from the real session
        s = Session(self.env)
        self.handoff_state(s)
        s.now += 30
        self.write_handoff(s)
        self.validated(s, command=real)
        self.assertTrue(s.state()["handoff_last_check"]["ok"], s.state()["handoff_last_check"])
        self.assertIn("HANDOFF READY", s.statusline(288_000).stdout.decode())

    def test_validator_run_on_an_unidentified_document_is_reported(self):
        s = Session(self.env)
        self.handoff_state(s)
        self.write_handoff(s)
        # reading or searching the validator's source is not a validation: nothing recorded
        for cmd in ("grep -n Score %s" % self.V, "sed -n 1,40p %s" % self.V):
            self.validated(s, command=cmd)
            self.assertNotIn("handoff_last_check", s.state(), cmd)
        # the validator ran, but on nothing the hook can resolve: recorded and shown, not silently dropped
        self.validated(s, command='python3 %s "$DOC"' % self.V)
        lc = s.state()["handoff_last_check"]
        self.assertFalse(lc["ok"])
        self.assertIn("no handoff document", lc["detail"])
        self.assertIn("context-health handoff done", lc["detail"])
        self.assertIn("NOT registered: no handoff document", s.report(as_json=False))
        self.assertNotIn("handoff", s.state())


class THandoffValidity(HBase):
    def ready(self, s, tokens=288_000):
        self.handoff_state(s)
        self.write_handoff(s, tokens=tokens)
        self.validated(s)
        self.assertIn("HANDOFF READY", s.statusline(tokens).stdout.decode())

    def test_growth_makes_it_outdated_but_small_growth_does_not(self):
        s = Session(self.env)
        self.ready(s)
        out = s.turn(300_000).stdout.decode()  # +3 pp: still ready (not every token increase counts)
        self.assertIn("HANDOFF READY", out)
        out = s.turn(330_000).stdout.decode()  # 82%: +10.5 pp of the window >= default 10 pp -> outdated
        self.assertIn("UPDATE HANDOFF", out)
        self.assertIn("Action: /session-handoff · update: context +10 pp since the handoff", out)
        self.env.write_config({"handoff_refresh_growth_pp": 20})  # configurable
        out = s.turn(340_000).stdout.decode()  # 85%: CRITICAL keeps its name; handoff fresh again under 20 pp
        self.assertIn("CRITICAL", out)
        self.assertIn("handoff ready", out)
        self.assertIn("Action: /clear → /session-handoff resume · wait for background agents", out)
        self.env.write_config({"handoff_refresh_growth_pp": 10})
        out = s.turn(340_000).stdout.decode()  # CRITICAL with an outdated handoff: write it again first
        self.assertIn("CRITICAL", out)
        self.assertIn("Action: /session-handoff → /clear → /session-handoff resume · wait for background agents", out)
        self.assertIn("handoff outdated: context +13 pp", out)

    def test_time_alone_does_not_age_it(self):
        s = Session(self.env)
        self.ready(s)
        s.now += 6 * 3600
        self.assertIn("HANDOFF READY", s.statusline(288_000).stdout.decode())

    def test_changed_or_deleted_document(self):
        s = Session(self.env)
        self.ready(s)
        p = s.state()["handoff"]["path"]
        with open(p, "a") as f:
            f.write("\nedited after validation\n")
        out = s.statusline(288_000).stdout.decode()
        self.assertIn("UPDATE HANDOFF", out)
        self.assertIn("update: handoff file changed since validation", out)
        os.unlink(p)
        self.assertIn("update: handoff file missing", s.statusline(288_000).stdout.decode())

    def test_new_compaction_after_the_handoff(self):
        s = Session(self.env)
        self.ready(s)
        s.turn(300_000, advance=1800)
        out = s.compact("auto", 301_000, 25_000, 60_000).stdout.decode()  # 3rd compaction -> PREPARE HANDOFF
        self.assertIn("UPDATE HANDOFF", out)
        self.assertIn("update: 1 compaction(s) since the handoff", out)

    def test_new_session_advised_with_ready_handoff(self):
        s = Session(self.env)
        self.two_compactions(s)
        s.turn(300_000, advance=3 * 3600)
        s.compact("auto", 301_000, 25_000, 60_000)
        out = s.turn(288_000).stdout.decode()
        self.assertIn("NEW SESSION ADVISED", out)
        self.assertIn("Action: /session-handoff → /clear → /session-handoff resume", out)
        self.write_handoff(s)
        self.validated(s)
        lines = s.statusline(288_000).stdout.decode().splitlines()
        self.assertIn("NEW SESSION ADVISED", lines[1])  # never suppressed
        self.assertIn("handoff ready 0s ago", lines[1])
        self.assertTrue(lines[2].startswith("Action: /clear → /session-handoff resume · wait for background agents"))
        narrow = s.statusline(288_000, columns=59).stdout.decode()  # never a bare "→ /clear"
        self.assertIn("→ /clear → /session-handoff resume", narrow)
        # the transition itself: /clear ends this session
        s.now += 60
        s.hook("SessionEnd", reason="clear")
        self.assertIn("transition: this session ended (clear)", s.report(as_json=False))

    def test_critical_compact_route_keeps_compact(self):
        """CRITICAL before 2 compactions still says /compact: a ready handoff does not avoid the auto-compact."""
        self.env.write_config({"handoff_refresh_growth_pp": 100})
        s = Session(self.env)
        s.hook("SessionStart", source="startup")
        s.turn(300_000)
        self.write_handoff(s, tokens=300_000)
        self.validated(s)
        out = s.turn(345_000).stdout.decode()
        self.assertIn("CRITICAL", out)
        self.assertIn("handoff ready", out)
        self.assertIn("Action: /compact <what to keep>", out)


class THandoffAndCheckpoint(HBase):
    def test_handoff_satisfies_a_checkpoint_but_not_the_reverse(self):
        s = Session(self.env)
        self.two_compactions(s)  # PREPARE CHECKPOINT
        self.write_handoff(s, tokens=164_000)
        self.validated(s)
        out = s.statusline(164_000).stdout.decode()
        self.assertIn("CONTINUITY SAVED", out)
        self.assertIn("Action: continue working", out)
        self.assertIn("Do: continue working — handoff saved", s.report(as_json=False))
        t = Session(self.env)
        self.two_compactions(t)
        self.assertEqual(self.done(t, self.doc()).returncode, 0)  # a checkpoint...
        out = t.turn(288_000).stdout.decode()  # ...then PREPARE HANDOFF: still asks for the handoff
        self.assertIn("PREPARE HANDOFF", out)
        self.assertIn("Action: /session-handoff", out)
        self.assertNotIn("HANDOFF READY", out)

    def test_checkpoint_flow_unchanged(self):
        s = Session(self.env)
        self.two_compactions(s)
        r = self.done(s, self.doc())
        self.assertEqual(r.returncode, 0)
        self.assertIn("CONTINUITY SAVED", s.statusline(164_000).stdout.decode())
        self.assertEqual(s.state()["checkpoint"]["kind"], "checkpoint")
        self.assertNotIn("handoff", s.state())


class THandoffSessions(HBase):
    def test_resume_keeps_it_and_fork_does_not_inherit_it(self):
        p = Session(self.env)
        self.handoff_state(p)
        self.write_handoff(p)
        self.validated(p)
        p.now += 600
        p.hook("SessionEnd", reason="prompt_input_exit")
        p.now += 600
        p.hook("SessionStart", source="resume", context_tokens=288_000)
        self.assertIn("HANDOFF READY", p.statusline(288_000).stdout.decode())
        rep = p.report(as_json=False)  # resumed and active again: the transition is not done
        self.assertIn("transition: not done yet", rep)
        self.assertNotIn("this session ended", rep)
        child = "11111111-2222-3333-4444-555555555555"
        path = os.path.join(self.env.projects, child + ".jsonl")
        with open(p.transcript) as src, open(path, "w") as dst:
            dst.write(src.read())  # the fork copies the Write call too...
            dst.write(json.dumps({"type": "derived-from", "sessions": [{"id": p.sid, "via": "fork"}]}) + "\n")
        c = Session(self.env, sid=child, transcript=path)
        c.now = p.now + 600
        c.hook("SessionStart", source="fork", context_tokens=288_000)
        out = c.turn(289_000).stdout.decode()
        self.assertIn("PREPARE HANDOFF", out)
        self.assertIn("update: the parent session's handoff is not this fork's", out)
        r = self.hdone(c, p.state()["handoff"]["path"])  # ...but the document predates the fork's own life
        self.assertIn("predates this session", r.stdout.decode())
        self.assertNotIn("handoff", c.state())
        self.assertIn("inherited from parent %s" % p.sid[:8], c.report(as_json=False))

    def test_concurrent_sessions_register_and_refresh(self):
        sessions = [Session(self.env) for _ in range(4)]
        for s in sessions:
            self.handoff_state(s)
        paths = {}
        for i, s in enumerate(sessions):
            paths[s.sid] = self.write_handoff(s, name="2026-12-17-17000%d-h%d.md" % (i, i))

        def hook(s, i):
            return self.validated(s, command="python3 validate_handoff.py %s" % paths[s.sid])

        with concurrent.futures.ThreadPoolExecutor(16) as ex:
            futs = [ex.submit(hook, s, i) for i, s in enumerate(sessions)]
            futs += [ex.submit(s.statusline, 288_000 + j) for s in sessions for j in range(3)]
            for f in futs:
                f.result()
        for s in sessions:
            st = s.state()
            self.assertEqual(st["handoff"]["path"], os.path.realpath(paths[s.sid]))
            self.assertIn("HANDOFF READY", s.statusline(288_000).stdout.decode())

    def test_late_manual_registration_uses_the_context_when_it_was_written(self):
        s = Session(self.env)
        self.handoff_state(s)
        p = self.write_handoff(s, tokens=288_000)
        s.turn(330_000)  # work went on (+10.5 pp) before the user registered it by hand
        r = self.hdone(s, p)
        self.assertEqual(r.returncode, 0, r.stdout)
        st = s.state()
        self.assertEqual((st["handoff"]["ctx_tokens"], st["handoff"]["source"]), (288_000, "cli"))
        self.env.write_config({"handoff_refresh_growth_pp": 10})
        self.assertIn("UPDATE HANDOFF", s.statusline(330_000).stdout.decode())


class TInstallToolHook(HBase):
    def test_settings_entry_is_filtered_and_removable(self):
        from test_actions_checkpoint import TInstallSkill
        t = TInstallSkill("test_no_handoff_without_scripts_skips_checkpoint_skill")
        t.setUp()
        try:
            t.run_cli("install")
            hooks = _load(t.settings)["hooks"]
            for ev in ("PostToolUse", "PostToolUseFailure"):
                mine = [(g.get("matcher"), h) for g in hooks[ev] for h in g["hooks"]
                        if "context-health/bin/chm.py" in h["command"]]
                self.assertEqual(len(mine), 1)
                self.assertEqual(mine[0][0], "Bash")
                self.assertEqual(mine[0][1]["if"], "Bash(*validate_handoff.py*)")
                self.assertTrue(mine[0][1]["command"].endswith("hook %s" % ev))
            t.run_cli("install")  # idempotent
            hooks = _load(t.settings)["hooks"]
            self.assertEqual(sum("chm.py" in h["command"] for g in hooks["PostToolUse"] for h in g["hooks"]), 1)
            t.run_cli("uninstall")
            hooks = _load(t.settings).get("hooks") or {}
            self.assertFalse(any("chm.py" in h.get("command", "") for gs in hooks.values() for g in gs
                                 for h in g.get("hooks", [])))
        finally:
            t.tearDown()


if __name__ == "__main__":
    import unittest
    unittest.main()
