"""Simulated integration tests: real CLI processes, synthetic payloads and transcripts.
(These are SIMULATED. Real-session checks live in tests/e2e_real.py.)"""
import json
from concurrent.futures import ThreadPoolExecutor
import os
import unittest

from helpers import Env, Session, T0, CHM, PY  # noqa: F401


class Base(unittest.TestCase):
    def setUp(self):
        self.env = Env()

    def tearDown(self):
        self.env.close()

    def rec(self, s):
        return s.report()["recommendation"]


class T01NewSession(Base):
    def test_fresh_session_is_insufficient_data_then_continue(self):
        s = Session(self.env)
        s.hook("SessionStart", source="startup", model=s.model)
        out = s.statusline(null=True).stdout.decode()
        self.assertIn("INSUFFICIENT DATA", out)
        self.assertIn("no measurement yet", out)
        out = s.turn(60_000).stdout.decode()
        self.assertIn("CONTINUE", out)
        self.assertIn("Compacts 0", out)
        st = s.state()
        self.assertEqual(st["history"], "complete")
        self.assertEqual(st["origin"]["kind"], "startup")


class T01bStatuslineBeforeSessionStart(Base):
    def test_real_ordering_statusline_first_transcript_absent(self):
        """Observed in a real session: the status line runs before SessionStart and before the
        transcript file exists. History must still end up 'complete', not 'partial'."""
        s = Session(self.env)
        os.unlink(s.transcript)
        s.statusline(null=True)
        s.hook("SessionStart", source="startup")
        s.turn(40_000)
        self.assertEqual(s.state()["history"], "complete")


class T02ProgressiveGrowth(Base):
    def test_states_escalate_with_context(self):
        s = Session(self.env)
        s.hook("SessionStart", source="startup")
        seen = []
        for tokens in (60_000, 170_000, 225_000, 265_000, 345_000):
            out = s.turn(tokens).stdout.decode()
            seen.append(next(x for x in ("CRITICAL", "EVALUATE COMPACT", "PREPARE CHECKPOINT", "MONITOR", "CONTINUE")
                             if x in out))
        self.assertEqual(seen, ["CONTINUE", "MONITOR", "PREPARE CHECKPOINT", "EVALUATE COMPACT", "CRITICAL"])

    def test_hysteresis_prevents_flapping_around_threshold(self):
        s = Session(self.env)
        s.hook("SessionStart", source="startup")
        states = []
        for tokens in (161_000, 158_000, 162_000, 152_000, 145_000):  # 40%, 39.5%, 40.5%, 38%, 36%
            out = s.turn(tokens).stdout.decode()
            states.append("MONITOR" if "MONITOR" in out else "CONTINUE")
        # stays MONITOR until usage drops below 40 - 5 = 35%... 36% still MONITOR
        self.assertEqual(states, ["MONITOR"] * 5)
        out = s.turn(130_000).stdout.decode()  # 32.5%
        self.assertIn("CONTINUE", out)


class T03ManualCompaction(Base):
    def test_manual_compaction_counted_once_with_measured_residual(self):
        s = Session(self.env)
        s.hook("SessionStart", source="startup")
        s.turn(200_000)
        s.compact("manual", pre=201_000, post_summary=20_000, post_context=58_000)
        st = s.state()
        self.assertEqual(len(st["compactions"]), 1)
        c = st["compactions"][0]
        self.assertEqual(c["trigger"], "manual")
        self.assertEqual(c["kind"], "manual")
        self.assertEqual(c["pre_tokens"], 201_000)
        self.assertEqual(c["pre_source"], "transcript")
        self.assertEqual(c["post_context"], 58_000)
        self.assertEqual(sorted(c["sources"]), ["hook", "transcript"])
        self.assertIsNone(st["stale_since"])
        out = s.statusline(58_000).stdout.decode()
        self.assertIn("Compacts 1 (M1)", out)
        self.assertIn("last −71%", out)

    def test_compact_summary_and_instructions_never_persisted(self):
        s = Session(self.env)
        s.hook("SessionStart", source="startup")
        s.turn(100_000)
        s.now += 5
        s.hook("PreCompact", trigger="manual", custom_instructions="keep SECRET-INSTR")
        s.compact("manual", 100_000, 9_000, 40_000, advance=1)
        with open(os.path.join(self.env.state, "sessions", s.sid + ".json")) as f:
            raw = f.read()
        self.assertNotIn("SECRET", raw)


class T04AutoCompaction(Base):
    def test_auto_compaction_hook_and_transcript_merge_without_duplicates(self):
        s = Session(self.env)
        s.hook("SessionStart", source="startup")
        s.turn(360_000)
        s.compact("auto", pre=368_119, post_summary=49_389, post_context=108_615)
        st = s.state()
        self.assertEqual(len(st["compactions"]), 1)
        self.assertEqual(st["compactions"][0]["kind"], "auto")
        self.assertEqual(st["unconfirmed_attempts"], 0)

    def test_statusline_runs_between_boundary_and_postcompact(self):
        """Transcript may be scanned before PostCompact arrives: still one record."""
        s = Session(self.env)
        s.hook("SessionStart", source="startup")
        s.turn(300_000)
        s.now += 30
        s.hook("PreCompact", trigger="auto", custom_instructions=None)
        s.now += 5
        s.t_boundary("auto", 301_000, 30_000)
        s.statusline(zero=True)  # scans transcript: boundary recorded from transcript
        s.hook("PostCompact", trigger="auto", compact_summary="x")
        s.turn(70_000, advance=10)
        st = s.state()
        self.assertEqual(len(st["compactions"]), 1)
        self.assertEqual(sorted(st["compactions"][0]["sources"]), ["hook", "transcript"])

    def test_idle_compaction_is_classified_as_estimated_idle(self):
        s = Session(self.env)
        s.hook("SessionStart", source="startup")
        s.turn(259_000)
        s.now += 55 * 60  # user away ~55 min (pattern observed in real transcripts)
        s.compact("auto", 258_979, 26_706, 63_000, advance=0)
        c = s.state()["compactions"][0]
        self.assertEqual(c["kind"], "idle")
        self.assertEqual(c["kind_quality"], "estimated")
        self.assertIn("I1", s.statusline(63_000).stdout.decode())


class T05Consecutive(Base):
    def test_counts_escalate_without_automatically_declaring_degradation(self):
        s = Session(self.env)
        s.hook("SessionStart", source="startup")
        for i in range(3):
            s.turn(340_000, advance=3600)
            s.compact("auto", 345_000, 25_000, 60_000)
        r = self.rec(s)
        # 3 healthy compactions (82% reduction, 15% residual, 1h apart, low context): handoff, not "new session"
        self.assertEqual(r["state"], "PREPARE HANDOFF")
        s.turn(170_000)  # 42%: three healthy compactions are not corroborated by moderate context
        self.assertEqual(self.rec(s)["state"], "PREPARE HANDOFF")
        s.turn(265_000)  # 66%: a fourth compaction is approaching
        self.assertEqual(self.rec(s)["state"], "NEW SESSION ADVISED")

    def test_two_compactions_checkpoint(self):
        s = Session(self.env)
        s.hook("SessionStart", source="startup")
        for _ in range(2):
            s.turn(340_000, advance=3600)
            s.compact("auto", 345_000, 25_000, 60_000)
        self.assertEqual(self.rec(s)["state"], "PREPARE CHECKPOINT")

    def test_rapid_recompaction(self):
        s = Session(self.env)
        s.hook("SessionStart", source="startup")
        s.turn(340_000)
        s.compact("auto", 345_000, 25_000, 60_000)
        s.turn(340_000, advance=300)
        s.compact("auto", 345_000, 25_000, 60_000)
        r = self.rec(s)
        self.assertEqual(r["state"], "PREPARE HANDOFF")
        self.assertTrue(any("within 30 minutes" in d for _, d in r["reasons"]))


class T06IncompleteCompaction(Base):
    def test_precompact_without_completion_is_not_counted(self):
        s = Session(self.env)
        s.hook("SessionStart", source="startup")
        s.turn(300_000)
        s.now += 5
        s.hook("PreCompact", trigger="auto", custom_instructions=None)
        st = s.state()
        self.assertEqual(st["compactions"], [])
        self.assertIsNotNone(st["pending_compact"])
        s.now += 700  # no PostCompact, no boundary
        s.statusline(300_500)
        st = s.state()
        self.assertEqual(st["compactions"], [])
        self.assertEqual(st["unconfirmed_attempts"], 1)
        self.assertIsNone(st["pending_compact"])

    def test_superseded_precompact_then_success(self):
        """Observed for real: PreCompact(auto) at 0 tokens, then a second one that completed."""
        s = Session(self.env)
        s.hook("SessionStart", source="startup")
        s.hook("PreCompact", trigger="auto", custom_instructions=None)
        s.turn(88_000, advance=5)
        s.compact("auto", 88_074, 37_401, 55_000)
        st = s.state()
        self.assertEqual(len(st["compactions"]), 1)
        self.assertEqual(st["unconfirmed_attempts"], 1)

    def test_missing_postcompact_hook_is_recovered_from_transcript(self):
        s = Session(self.env)
        s.hook("SessionStart", source="startup")
        s.turn(300_000)
        s.now += 5
        s.hook("PreCompact", trigger="manual", custom_instructions=None)
        s.now += 5
        s.t_boundary("manual", 300_100, 20_000)  # PostCompact never delivered
        s.turn(55_000)
        st = s.state()
        self.assertEqual(len(st["compactions"]), 1)
        self.assertEqual(st["compactions"][0]["sources"], ["transcript"])
        self.assertEqual(st["unconfirmed_attempts"], 0)
        self.assertIn("compaction found in transcript without hooks", " ".join(st["notes"]))

    def test_late_transcript_confirmation_undoes_unconfirmed_attempt(self):
        s = Session(self.env)
        s.hook("SessionStart", source="startup")
        s.turn(300_000)
        s.now += 5
        s.hook("PreCompact", trigger="auto", custom_instructions=None)
        pre_ts = s.now
        s.now += 700
        s.statusline(300_000)  # pending -> unconfirmed attempt
        self.assertEqual(s.state()["unconfirmed_attempts"], 1)
        s.t_boundary("auto", 300_100, 20_000, ts=pre_ts + 20)
        s.turn(50_000)
        st = s.state()
        self.assertEqual(st["unconfirmed_attempts"], 0)
        self.assertEqual(len(st["compactions"]), 1)


class T07InsufficientReduction(Base):
    def test_low_reduction_on_large_session_flags(self):
        s = Session(self.env)
        s.hook("SessionStart", source="startup")
        s.turn(330_000)
        s.compact("auto", 335_000, 150_000, 210_000)  # 37% reduction
        r = self.rec(s)
        self.assertEqual(r["state"], "PREPARE HANDOFF")
        self.assertTrue(any("reduced context only" in d for _, d in r["reasons"]))
        s.turn(345_000, advance=3600)
        s.compact("auto", 348_000, 160_000, 220_000)
        r = self.rec(s)
        self.assertEqual(r["state"], "NEW SESSION ADVISED")
        self.assertTrue(any("thrashing" in d for _, d in r["reasons"]))

    def test_small_session_compaction_is_not_thrashing(self):
        """Real observation: 33.4k -> 34.7k in a fresh session (fixed overhead dominates)."""
        s = Session(self.env, model="claude-haiku-5-5", display="Haiku 5.5")
        s.hook("SessionStart", source="startup")
        s.turn(33_399)
        s.compact("manual", 33_403, 5_271, 34_668)
        s.turn(34_700, advance=60)
        s.compact("manual", 34_710, 5_300, 34_900)
        r = self.rec(s)
        self.assertNotIn(r["state"], ("NEW SESSION ADVISED", "PREPARE HANDOFF"))
        self.assertIn("last +", s.statusline(34_900).stdout.decode())


class T08RisingResidual(Base):
    def test_rising_residual_is_reported(self):
        s = Session(self.env)
        s.hook("SessionStart", source="startup")
        for post in (60_000, 90_000, 125_000):  # 15% -> 22.5% -> 31%
            s.turn(340_000, advance=3600)
            s.compact("auto", 345_000, 30_000, post)
        r = self.rec(s)
        self.assertTrue(any("rose across the last 3" in d for _, d in r["reasons"]))


class T09Clear(Base):
    def test_clear_starts_separate_session_and_keeps_old_history(self):
        a = Session(self.env)
        a.hook("SessionStart", source="startup")
        a.turn(200_000)
        a.compact("manual", 201_000, 20_000, 58_000)
        a.hook("SessionEnd", reason="clear")
        b = Session(self.env)  # /clear => new session_id (verified for real)
        b.now = a.now + 5
        b.hook("SessionStart", source="clear")
        out = b.statusline(null=True).stdout.decode()
        self.assertIn("Compacts 0", out)
        self.assertEqual(b.state()["origin"]["kind"], "clear")
        self.assertEqual(len(a.state()["compactions"]), 1)
        self.assertEqual(a.state()["ended"]["reason"], "clear")


class T10Resume(Base):
    def test_resume_keeps_counters_and_handles_provisional_percentage(self):
        s = Session(self.env, model="claude-haiku-5-5", display="Haiku 5.5")
        s.hook("SessionStart", source="startup")
        s.turn(200_000)
        s.compact("manual", 201_000, 20_000, 58_000)
        s.hook("SessionEnd", reason="prompt_input_exit")
        s.now += 3600
        # On resume, before the first call, Claude Code reports used_percentage relative to the
        # model window (observed: 34668 tokens -> 3% instead of 9%).
        out = s.statusline(58_000, pct=6).stdout.decode()  # 58k/1M = 5.8 -> 6
        s.hook("SessionStart", source="resume", context_tokens=58_000, seconds_since_last_response=3600)
        self.assertIn("Compacts 1", out)
        self.assertIn("14%", out)  # measured AC-relative 14% (58k/400k), not the model-relative 6%
        self.assertNotIn(" 6% (", out)
        self.assertEqual(len(s.state()["compactions"]), 1)


class T11Fork(Base):
    def _parent(self):
        p = Session(self.env)
        p.hook("SessionStart", source="startup")
        p.turn(300_000)
        uid_holder = {}
        p.now += 10
        p.hook("PreCompact", trigger="auto", custom_instructions=None)
        uid_holder["uid"] = p.t_boundary("auto", 301_000, 25_000)
        p.hook("PostCompact", trigger="auto", compact_summary="x")
        p.turn(62_000)
        return p, uid_holder["uid"]

    def _fork_transcript(self, p, uid, child_sid):
        path = os.path.join(self.env.projects, child_sid + ".jsonl")
        with open(p.transcript) as src, open(path, "w") as dst:
            for line in src:
                rec = json.loads(line)
                rec["sessionId"] = child_sid
                dst.write(json.dumps(rec) + "\n")
        return path

    def test_fork_observed_separates_inherited(self):
        p, uid = self._parent()
        child_sid = "11111111-2222-3333-4444-555555555555"
        path = self._fork_transcript(p, uid, child_sid)
        c = Session(self.env, sid=child_sid, transcript=path)
        c.now = p.now + 600
        c.hook("SessionStart", source="fork", context_tokens=62_000)
        c.turn(70_000)
        c.turn(330_000)
        c.compact("manual", 331_000, 22_000, 61_000)
        st = c.state()
        inh = [x for x in st["compactions"] if x["inherited"]]
        own = [x for x in st["compactions"] if not x["inherited"]]
        self.assertEqual((len(inh), len(own)), (1, 1))
        self.assertEqual(inh[0]["inherited_quality"], "measured")
        out = c.statusline(61_000).stdout.decode()
        self.assertIn("Compacts 2 (A1 M1; 1 inherited)", out)
        # parent unaffected
        self.assertEqual(len(p.state()["compactions"]), 1)

    def test_preinstall_fork_detected_by_sibling_transcript(self):
        p, uid = self._parent()
        child_sid = "66666666-2222-3333-4444-555555555555"
        path = self._fork_transcript(p, uid, child_sid)
        # monitor first sees the child mid-life (no SessionStart): pre-install session
        c = Session(self.env, sid=child_sid, transcript=path)
        c.now = p.now + 600
        c.turn(80_000)
        st = c.state()
        self.assertEqual(len(st["compactions"]), 1)
        self.assertTrue(st["compactions"][0]["inherited"])
        self.assertEqual(st["compactions"][0]["inherited_quality"], "estimated")


class T12ModelChange(Base):
    def test_model_switch_is_noted_and_window_estimate_resets(self):
        s = Session(self.env)
        s.hook("SessionStart", source="startup")
        s.turn(100_000)
        s.model, s.display, s.window, s.ac = "claude-sonnet-5-5", "Sonnet 5.5", 200_000, 167_000
        out = s.turn(100_000).stdout.decode()
        st = s.state()
        self.assertIn("Sonnet 5.5", out)
        self.assertIn("model changed", " ".join(st["notes"]))
        self.assertEqual(st["models_seen"], ["claude-opus-5-5", "claude-sonnet-5-5"])
        self.assertEqual(st["ac_window"]["model"], "claude-sonnet-5-5")


def _postcompact_worker(args):
    env_dir, sid, transcript, i = args
    import subprocess
    env = dict(os.environ, CHM_STATE_DIR=os.path.join(env_dir, "state"), CHM_CONFIG=os.path.join(env_dir, "c.json"),
               CHM_NOW=repr(T0 + i * 1000))
    payload = {"session_id": sid, "transcript_path": transcript, "hook_event_name": "PostCompact", "trigger": "manual"}
    subprocess.run([PY, "-I", "-S", CHM, "hook", "PostCompact"], input=json.dumps(payload).encode(), env=env,
                   timeout=60)


class T13Concurrency(Base):
    def test_concurrent_writers_on_one_session_lose_nothing(self):
        s = Session(self.env)
        n = 16
        # 16 separate hook processes hit the same session at once; each must be applied exactly once.
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(_postcompact_worker, [(self.env.dir, s.sid, s.transcript, i) for i in range(n)]))
        st = s.state()
        self.assertEqual(len(st["compactions"]), n)
        self.assertEqual(sorted(c["ts"] for c in st["compactions"]), [T0 + i * 1000 for i in range(n)])
        leftovers = [f for f in os.listdir(os.path.join(self.env.state, "sessions")) if ".tmp-" in f]
        self.assertEqual(leftovers, [])

    def test_parallel_sessions_do_not_mix(self):
        a, b = Session(self.env), Session(self.env)
        for s in (a, b):
            s.hook("SessionStart", source="startup")
        a.turn(300_000)
        b.turn(50_000)
        a.compact("manual", 301_000, 20_000, 60_000)
        self.assertEqual(len(a.state()["compactions"]), 1)
        self.assertEqual(len(b.state()["compactions"]), 0)
        self.assertEqual(b.state()["last_sample"]["tokens"], 50_000)


class T14IncompletePayloads(Base):
    def test_garbage_and_missing_fields_never_crash_or_print_from_hooks(self):
        for raw in (b"", b"not json", b"[]", b'{"session_id": "../../etc/passwd"}', b'{"session_id": 5}'):
            for ev in ("SessionStart", "PreCompact", "PostCompact", "SessionEnd"):
                p = self.env.run(["hook", ev], raw=raw)
                self.assertEqual(p.returncode, 0)
                self.assertEqual(p.stdout, b"")  # stdout of SessionStart/PreCompact would reach the model
            p = self.env.run(["statusline"], raw=raw)
            self.assertEqual(p.returncode, 0)
            self.assertTrue(p.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.env.dir, "etc")))

    def test_statusline_without_model_or_context(self):
        s = Session(self.env)
        p = self.env.run(["statusline"], {"session_id": s.sid}, now=T0)
        self.assertEqual(p.returncode, 0)
        self.assertIn("INSUFFICIENT DATA", p.stdout.decode())


class T15NullAndZero(Base):
    def test_zero_after_compaction_is_not_empty_context(self):
        s = Session(self.env)
        s.hook("SessionStart", source="startup")
        s.turn(250_000)
        s.now += 10
        s.hook("PreCompact", trigger="manual", custom_instructions=None)
        out = s.statusline(zero=True).stdout.decode()
        self.assertIn("~62%", out)  # last measured value, marked stale
        self.assertIn("updating", out)
        out = s.statusline(null=True).stdout.decode()
        self.assertIn("~62%", out)
        self.assertEqual(s.state()["last_sample"]["tokens"], 250_000)


class T16CorruptState(Base):
    def test_corrupt_state_is_quarantined(self):
        s = Session(self.env)
        s.hook("SessionStart", source="startup")
        s.turn(100_000)
        path = os.path.join(self.env.state, "sessions", s.sid + ".json")
        with open(path, "w") as f:
            f.write("{ truncated")
        out = s.turn(110_000).stdout.decode()
        self.assertIn("CTX", out)
        st = s.state()
        self.assertEqual(st["history"], "partial")
        self.assertTrue(any(n.startswith(s.sid + ".json.corrupt") for n in os.listdir(os.path.dirname(path))))
        self.assertEqual(oct(os.stat(path).st_mode & 0o777), "0o600")


class T17InvalidConfig(Base):
    def test_invalid_values_are_ignored_with_warnings(self):
        self.env.write_config({"monitor_pct": "high", "critical_pct": 150, "color": "yes", "bogus": 1,
                               "compactions_handoff": 4})
        from chm import config
        os.environ["CHM_CONFIG"] = self.env.cfg
        try:
            cfg, warnings = config.load()
        finally:
            del os.environ["CHM_CONFIG"]
        self.assertEqual(cfg["monitor_pct"], 40)
        self.assertEqual(cfg["critical_pct"], 85)
        self.assertEqual(cfg["compactions_handoff"], 4)
        self.assertEqual(len(warnings), 4)

    def test_unparseable_config_falls_back_to_defaults(self):
        self.env.write_config("{nope")
        s = Session(self.env)
        out = s.turn(100_000).stdout.decode()
        self.assertIn("CONTINUE", out)
        self.assertIn("config.json ignored", s.report(as_json=False))

    def test_non_ascending_thresholds_rejected(self):
        self.env.write_config({"monitor_pct": 70, "checkpoint_pct": 50})
        s = Session(self.env)
        self.assertIn("MONITOR", s.turn(170_000).stdout.decode())


class T18DuplicateDelivery(Base):
    def test_duplicate_postcompact_is_ignored(self):
        s = Session(self.env)
        s.hook("SessionStart", source="startup")
        s.turn(300_000)
        s.now += 5
        s.hook("PreCompact", trigger="auto", custom_instructions=None)
        s.hook("PostCompact", trigger="auto", compact_summary="x")
        s.now += 1
        s.hook("PostCompact", trigger="auto", compact_summary="x")  # same handler registered twice
        self.assertEqual(len(s.state()["compactions"]), 1)


class T19Restart(Base):
    def test_state_survives_process_restart_and_reboot(self):
        s = Session(self.env)
        s.hook("SessionStart", source="startup")
        s.turn(300_000)
        s.compact("auto", 301_000, 20_000, 60_000)
        s.hook("SessionEnd", reason="other")
        s2 = Session(self.env, sid=s.sid, transcript=s.transcript)  # new process, same session id
        s2.now = s.now + 86400
        s2.hook("SessionStart", source="resume", context_tokens=60_000)
        s2.turn(61_000)
        st = s2.state()
        self.assertEqual(len(st["compactions"]), 1)
        self.assertEqual(st["origin"]["kind"], "startup")


class T24WindowSizes(Base):
    def test_windows(self):
        for model, disp, window, ac, tokens, expect in (
                ("claude-sonnet-5-5", "Sonnet 5.5", 200_000, 167_000, 100_000, "60%"),
                ("claude-opus-5-5", "Opus 5.5", 1_000_000, 400_000, 77_700, "19%"),
                ("claude-haiku-5-5", "Haiku 5.5", 1_000_000, 100_000, 33_414, "33%")):
            s = Session(self.env, model=model, display=disp, window=window, ac_window=ac)
            s.hook("SessionStart", source="startup")
            for t in (tokens - 3000, tokens - 1200, tokens):
                out = s.turn(t).stdout.decode()
            self.assertIn(expect, out, out)
            est = s.report()["recommendation"]["ac_window"]
            self.assertAlmostEqual(est, ac, delta=ac * 0.04)


class TReviewRegressions(Base):
    """Regressions for defects found by the independent review."""

    def test_stale_reading_does_not_drive_recommendation_after_compaction(self):
        s = Session(self.env)
        s.hook("SessionStart", source="startup")
        s.turn(360_000)  # 90%: CRITICAL
        s.now += 10
        s.hook("PreCompact", trigger="manual", custom_instructions=None)
        s.t_boundary("manual", 360_100, 20_000)
        s.hook("PostCompact", trigger="manual", compact_summary="x")
        s.now += 3600
        out = s.statusline(zero=True).stdout.decode()
        self.assertNotIn("CRITICAL", out)
        self.assertIn("Compacts 1", out)
        # transitional state must reflect metric quality: no stale % presented as current, no green CONTINUE
        self.assertIn("measuring after compaction (was 90%)", out)
        self.assertNotIn("~90%", out)
        self.assertIn("INSUFFICIENT DATA", out)
        self.assertNotIn("CONTINUE", out)

    def test_user_reported_sequence_88pct_manual_compact(self):
        """Real integration report (2026-12-17): 88% -> /compact -> status line refreshes with zeros
        (a background subagent kept running) -> first call 26%. Before the fix: CRITICAL after compaction."""
        s = Session(self.env)
        s.hook("SessionStart", source="startup")
        for t in (300_000, 340_000, 351_000):
            s.turn(t)
        s.now += 10
        s.hook("PreCompact", trigger="manual", custom_instructions=None)
        pending = s.statusline(zero=True).stdout.decode()
        self.assertIn("CRITICAL", pending)  # compaction not confirmed yet: the 88% reading is still valid
        s.now += 8
        s.t_boundary("manual", 352_270, 30_000)
        s.hook("SessionStart", source="compact")
        s.hook("PostCompact", trigger="manual", compact_summary="x")
        for _ in range(3):  # several refreshes while the subagent works, no main-thread API call
            s.now += 60
            out = s.statusline(zero=True).stdout.decode()
            self.assertNotIn("CRITICAL", out)
            self.assertIn("INSUFFICIENT DATA", out)
            self.assertIn("Compacts 1 (M1)", out)
        out = s.turn(105_000).stdout.decode()
        self.assertIn("26%", out)
        self.assertIn("CONTINUE", out)
        self.assertIn("last −70%", out)
        self.assertEqual(len(s.state()["compactions"]), 1)

    def test_history_rules_still_apply_while_measuring(self):
        s = Session(self.env)
        s.hook("SessionStart", source="startup")
        for _ in range(3):
            s.turn(340_000, advance=3600)
            s.compact("auto", 345_000, 25_000, 60_000)
        s.turn(300_000, advance=3600)
        s.now += 10
        s.hook("PreCompact", trigger="manual", custom_instructions=None)
        s.t_boundary("manual", 300_100, 25_000)
        s.hook("PostCompact", trigger="manual", compact_summary="x")
        out = s.statusline(zero=True).stdout.decode()
        self.assertIn("measuring after compaction", out)
        self.assertIn("PREPARE HANDOFF", out)  # 4 compactions: history-based rules remain valid while measuring

    def test_transcript_post_value_beats_late_statusline(self):
        s = Session(self.env)
        s.hook("SessionStart", source="startup")
        s.turn(300_000)
        s.now += 10
        s.hook("PreCompact", trigger="auto", custom_instructions=None)
        s.t_boundary("auto", 345_000, 25_000)
        s.hook("PostCompact", trigger="auto", compact_summary="x")
        s.now += 5
        s.t_assistant(60_000)  # first call after compaction (mid-turn)
        s.now += 120
        s.t_assistant(130_000)
        s.statusline(130_000)  # status line only refreshes later
        c = s.state()["compactions"][0]
        self.assertEqual(c["post_context"], 60_000)

    def test_model_relative_reading_with_prior_sample_is_not_trusted(self):
        s = Session(self.env)
        s.hook("SessionStart", source="startup")
        for t in (280_000, 285_000, 290_000):
            s.turn(t)
        out = s.statusline(300_000, pct=30).stdout.decode()  # 300k/1M: model-relative
        self.assertNotIn("(300k/~1M)", out)
        self.assertIn("~75%", out)
        self.assertAlmostEqual(s.report()["recommendation"]["ac_window"], 400_000, delta=12_000)

    def test_fork_where_statusline_runs_before_sessionstart(self):
        p = Session(self.env)
        p.hook("SessionStart", source="startup")
        p.turn(300_000)
        p.compact("auto", 301_000, 25_000, 62_000)
        child = Session(self.env, sid="77777777-2222-3333-4444-555555555555",
                        transcript=os.path.join(self.env.dir, "elsewhere.jsonl"))  # parent not a sibling
        with open(p.transcript) as src, open(child.transcript, "w") as dst:
            dst.write(src.read())
        child.now = p.now + 600
        child.statusline(62_000)
        child.hook("SessionStart", source="fork", context_tokens=62_000)
        st = child.state()
        self.assertTrue(st["compactions"][0]["inherited"])
        self.assertEqual(st["compactions"][0]["inherited_quality"], "measured")

    def test_returning_user_near_threshold_is_auto_not_idle(self):
        s = Session(self.env)
        s.hook("SessionStart", source="startup")
        for t in (300_000, 330_000, 350_000):
            s.turn(t)
        s.now += 40 * 60  # away 40 min, then prompts and pushes the context over the threshold
        s.compact("auto", 368_000, 30_000, 70_000, advance=0)
        self.assertEqual(s.state()["compactions"][0]["kind"], "auto")


class T25PreInstallSession(Base):
    def test_history_reconstructed_from_transcript(self):
        s = Session(self.env)
        # history written before the monitor existed (real numbers from a 2026-12-16 session)
        s.t_assistant(294_381, ts=T0)
        s.t_boundary("auto", 295_684, 23_618, ts=T0 + 3300)
        s.t_assistant(63_897, ts=T0 + 5400)
        s.t_assistant(201_413, ts=T0 + 20000)
        s.t_boundary("auto", 202_443, 23_635, ts=T0 + 23300)
        s.t_assistant(63_529, ts=T0 + 60000)
        s.now = T0 + 60100
        out = s.statusline(65_000).stdout.decode()  # first time the monitor sees it
        st = s.state()
        self.assertEqual(st["history"], "reconstructed")
        self.assertEqual(len(st["compactions"]), 2)
        self.assertEqual([c["kind"] for c in st["compactions"]], ["idle", "idle"])
        self.assertEqual(st["compactions"][0]["post_context"], 63_897)
        self.assertIn("Compacts 2 (I2)", out)


if __name__ == "__main__":
    unittest.main()
