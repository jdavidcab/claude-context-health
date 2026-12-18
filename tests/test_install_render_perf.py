"""Installer, rendering, adapter-robustness and performance tests (simulated, isolated temp dirs)."""
import json
import os
import shutil
import statistics
import subprocess
import time
import unittest

from helpers import Env, Session, ROOT, PY, CHM, T0

REAL_LIKE_SETTINGS = {
    "env": {"CLAUDE_CODE_PLUGIN_DIRS": "/x/moshi-plugin"},
    "model": "opus",
    "hooks": {
        "SessionStart": [
            {"matcher": "*", "hooks": [{"type": "command", "command": "bash '/x/hooks/herdr-agent-state.sh' session",
                                        "timeout": 10}]},
            {"hooks": [{"type": "command", "command": "'/opt/homebrew/bin/moshi-hook' claude-hook", "async": True}]}],
        "SessionEnd": [{"hooks": [{"type": "command", "command": "'/opt/homebrew/bin/moshi-hook' claude-hook",
                                   "async": True}]}],
        "Stop": [{"hooks": [{"type": "command", "command": "'/opt/homebrew/bin/moshi-hook' claude-hook",
                             "async": True}]}],
    },
    "enabledPlugins": {"engram@engram": True},
    "tui": "fullscreen",
}


class InstallerTest(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        self.root = os.path.join(self.env.dir, "x", "context-health")
        shutil.copytree(ROOT, self.root, ignore=shutil.ignore_patterns("state", "backups", "install-manifest.json",
                                                                        "__pycache__", "config.json"))
        self.settings = os.path.join(self.env.dir, "settings.json")
        self.skills = os.path.join(self.env.dir, "skills")
        self.bin = os.path.join(self.env.dir, "bin")
        os.makedirs(self.bin)
        with open(self.settings, "w") as f:
            f.write(json.dumps(REAL_LIKE_SETTINGS, indent=2) + "\n")
        self.original = open(self.settings).read()

    def tearDown(self):
        self.env.close()

    def run_cli(self, *args):
        e = dict(os.environ, CHM_ROOT=self.root, CLAUDE_CONFIG_DIR=self.env.dir,
                 CHM_CONFIG=os.path.join(self.root, "config.json"), CHM_STATE_DIR=os.path.join(self.root, "state"))
        p = subprocess.run([PY, "-I", "-S", os.path.join(self.root, "bin", "chm.py")] + list(args) +
                           ["--settings-file", self.settings, "--skills-dir", self.skills, "--bin-dir", self.bin,
                            "--python", PY],
                           capture_output=True, env=e, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr.decode())
        return p.stdout.decode()

    def load(self):
        with open(self.settings) as f:
            return json.load(f)

    def test_install_preserves_existing_hooks_and_is_idempotent(self):
        self.run_cli("install")
        first = open(self.settings).read()
        s = self.load()
        # existing handlers untouched and still first
        self.assertEqual(s["hooks"]["SessionStart"][:2], REAL_LIKE_SETTINGS["hooks"]["SessionStart"])
        self.assertEqual(s["hooks"]["Stop"], REAL_LIKE_SETTINGS["hooks"]["Stop"])
        for k in ("env", "model", "enabledPlugins", "tui"):
            self.assertEqual(s[k], REAL_LIKE_SETTINGS[k])
        for ev in ("SessionStart", "SessionEnd", "PreCompact", "PostCompact"):
            mine = [h for g in s["hooks"][ev] for h in g["hooks"] if "context-health/bin/chm.py" in h["command"]]
            self.assertEqual(len(mine), 1, ev)
        self.assertIn("chm.py\" statusline", s["statusLine"]["command"])
        # repeated install: byte-identical settings, no duplicate hooks
        out = self.run_cli("install")
        self.assertIn("already up to date", out)
        self.assertEqual(open(self.settings).read(), first)
        self.assertTrue(os.path.exists(os.path.join(self.skills, "context-health", "SKILL.md")))
        sh = open(os.path.join(self.skills, "session-handoff", "SKILL.md")).read()
        self.assertIn("disable-model-invocation: true", sh)
        self.assertIn('python3 "${CLAUDE_SKILL_DIR}/scripts/create_handoff.py"', sh)
        self.assertNotIn("python scripts/", sh)
        self.assertTrue(os.access(os.path.join(self.bin, "context-health"), os.X_OK))

    def test_duplicate_hook_entries_are_collapsed(self):
        self.run_cli("install")
        s = self.load()
        s["hooks"]["PreCompact"].append(s["hooks"]["PreCompact"][0])  # simulate a manual duplicate
        with open(self.settings, "w") as f:
            json.dump(s, f, indent=2)
        self.run_cli("install")
        s = self.load()
        self.assertEqual(len(s["hooks"]["PreCompact"]), 1)

    def test_uninstall_restores_original_settings_exactly(self):
        self.run_cli("install")
        self.run_cli("uninstall")
        self.assertEqual(json.loads(open(self.settings).read()), json.loads(self.original))
        self.assertFalse(os.path.exists(os.path.join(self.skills, "context-health")))
        self.assertFalse(os.path.exists(os.path.join(self.skills, "session-handoff")))
        self.assertFalse(os.path.exists(os.path.join(self.bin, "context-health")))

    def test_existing_statusline_and_skill_are_preserved_and_restored(self):
        s = self.load()
        s["statusLine"] = {"type": "command", "command": "echo PREVIOUS-STATUS"}
        with open(self.settings, "w") as f:
            json.dump(s, f, indent=2)
        os.makedirs(os.path.join(self.skills, "session-handoff"))
        with open(os.path.join(self.skills, "session-handoff", "SKILL.md"), "w") as f:
            f.write("---\nname: session-handoff\ndescription: user's own\n---\n")
        self.run_cli("install")
        cfg = json.load(open(os.path.join(self.root, "config.json")))
        self.assertEqual(cfg["passthrough_command"], "echo PREVIOUS-STATUS")
        # status line output chains the previous one above the monitor
        sess = Session(self.env)
        payload = dict(sess.base(), model={"id": "claude-opus-5-5", "display_name": "Opus 5.5"},
                       context_window={"context_window_size": 1000000, "total_input_tokens": 77700,
                                       "used_percentage": 19, "current_usage": {"input_tokens": 1}})
        e = dict(os.environ, CHM_ROOT=self.root, CHM_CONFIG=os.path.join(self.root, "config.json"),
                 CHM_STATE_DIR=os.path.join(self.root, "state"), NO_COLOR="1", COLUMNS="140")
        out = subprocess.run([PY, "-I", "-S", os.path.join(self.root, "bin", "chm.py"), "statusline"],
                             input=json.dumps(payload).encode(), capture_output=True, env=e).stdout.decode()
        self.assertTrue(out.startswith("PREVIOUS-STATUS\nOpus 5.5"), out)
        self.run_cli("uninstall")
        s = self.load()
        self.assertEqual(s["statusLine"]["command"], "echo PREVIOUS-STATUS")
        self.assertIn("user's own", open(os.path.join(self.skills, "session-handoff", "SKILL.md")).read())

    def test_removed_statusline_is_not_resurrected(self):
        s = self.load()
        s["statusLine"] = {"type": "command", "command": "echo OLD"}
        with open(self.settings, "w") as f:
            json.dump(s, f, indent=2)
        self.run_cli("install")
        self.run_cli("uninstall")
        s = self.load()
        del s["statusLine"]  # user removes it
        with open(self.settings, "w") as f:
            json.dump(s, f, indent=2)
        self.run_cli("install")
        cfg = json.load(open(os.path.join(self.root, "config.json")))
        self.assertNotIn("passthrough_command", cfg)
        self.run_cli("install")  # reinstall over our own status line keeps nothing stale either
        self.run_cli("uninstall")
        self.assertNotIn("statusLine", self.load())

    def test_null_hook_event_tolerated(self):
        s = self.load()
        s["hooks"]["SessionStart"] = None
        with open(self.settings, "w") as f:
            json.dump(s, f, indent=2)
        self.run_cli("install")
        self.assertEqual(len(self.load()["hooks"]["SessionStart"]), 1)

    def test_dry_run_changes_nothing(self):
        out = self.run_cli("install", "--dry-run")
        self.assertIn("+  \"statusLine\"", out)
        self.assertEqual(open(self.settings).read(), self.original)
        self.assertFalse(os.path.exists(self.skills))

    def test_restore_backup(self):
        self.run_cli("install")
        manifest = json.load(open(os.path.join(self.root, "install-manifest.json")))
        backup = manifest["settings_backups"][0]
        self.assertEqual(open(backup).read(), self.original)
        self.assertEqual(oct(os.stat(backup).st_mode & 0o777), "0o600")
        self.run_cli("restore-backup", backup)
        self.assertEqual(open(self.settings).read(), self.original)

    def test_doctor_reports_healthy_after_install(self):
        self.run_cli("install")
        out = self.run_cli("status")
        for ev in ("PreCompact", "PostToolUse", "PostToolUseFailure"):
            self.assertRegex(out, r"OK hook %s +registered x1" % ev)
        self.assertIn("other hooks preserved: 2", out)  # herdr + moshi on SessionStart


class RenderTest(unittest.TestCase):
    def setUp(self):
        self.env = Env()

    def tearDown(self):
        self.env.close()

    def test_width_adaptation_and_no_color(self):
        s = Session(self.env)
        s.hook("SessionStart", source="startup")
        s.turn(170_000)
        wide = s.statusline(170_000, columns=140).stdout.decode()
        mid = s.statusline(170_000, columns=80).stdout.decode()
        narrow = s.statusline(170_000, columns=45).stdout.decode()
        self.assertIn("of 1M model", wide)
        self.assertNotIn("of 1M model", mid)
        self.assertEqual(len(narrow.strip().splitlines()), 1)
        self.assertLessEqual(len(narrow.strip()), 45)
        self.assertNotIn("\x1b[", wide)

    def test_colors_follow_state(self):
        s = Session(self.env)
        s.hook("SessionStart", source="startup")
        out = s.statusline(60_000, extra={"NO_COLOR": "", "CHM_COLOR": "1"}).stdout.decode()
        self.assertIn("\x1b[32mCONTINUE", out)
        out = s.statusline(350_000, extra={"NO_COLOR": "", "CHM_COLOR": "1"}).stdout.decode()
        self.assertIn("\x1b[1;31mCRITICAL", out)
        out = Session(self.env).statusline(null=True, extra={"NO_COLOR": "", "CHM_COLOR": "1"}).stdout.decode()
        self.assertIn("\x1b[90mINSUFFICIENT DATA", out)


class AdapterRobustnessTest(unittest.TestCase):
    def setUp(self):
        self.env = Env()

    def tearDown(self):
        self.env.close()

    def test_unknown_transcript_format_degrades_to_hooks_only(self):
        s = Session(self.env)
        with open(s.transcript, "w") as f:
            f.write('{"kind":"future-format","x":1}\n' * 50)
        s.hook("SessionStart", source="startup")
        s.turn(300_000)
        s.compact("auto", 301_000, 20_000, 60_000, boundary=False)
        st = s.state()
        self.assertEqual(len(st["compactions"]), 1)
        self.assertEqual(st["compactions"][0]["sources"], ["hook"])
        self.assertEqual(st["compactions"][0]["pre_source"], "statusline (last sample, lower bound)")

    def test_missing_transcript_is_reported_not_fatal(self):
        s = Session(self.env)
        os.unlink(s.transcript)
        out = s.statusline(100_000).stdout.decode()
        self.assertIn("CONTINUE", out)
        self.assertIn("transcript unavailable", s.report(as_json=False))

    def test_partial_last_line_is_not_consumed(self):
        s = Session(self.env)
        s.hook("SessionStart", source="startup")
        s.turn(300_000)
        with open(s.transcript, "a") as f:
            f.write('{"type":"system","subtype":"compact_boundary","uuid":"u1","timestamp":"2027-01-15T08:00:00.000Z",'
                    '"compactMetadata":{"trigger":"auto","preTo')
        s.statusline(300_000)
        self.assertEqual(s.state()["compactions"], [])
        with open(s.transcript, "a") as f:
            f.write('kens":301000,"postTokens":20000,"durationMs":1}}\n')
        s.statusline(300_000)
        self.assertEqual(len(s.state()["compactions"]), 1)


class PerformanceTest(unittest.TestCase):
    """Latency of the status line path (the only hot path). Budget: p95 < 150 ms on this machine."""

    def setUp(self):
        self.env = Env()

    def tearDown(self):
        self.env.close()

    def test_statusline_latency(self):
        s = Session(self.env)
        s.hook("SessionStart", source="startup")
        # ~8 MB transcript with 40 compactions, like a long real session
        filler = "y" * 4000
        with open(s.transcript, "a") as f:
            for i in range(2000):
                f.write(json.dumps({"type": "user", "timestamp": "2027-01-15T08:00:00.000Z",
                                    "message": {"content": filler}}, separators=(",", ":")) + "\n")
        for i in range(40):
            s.turn(300_000, advance=4000)
            s.compact("auto", 301_000, 20_000, 60_000)
        times = []
        for i in range(30):
            s.now += 5
            t = time.perf_counter()
            s.statusline(60_000 + i * 100)
            times.append((time.perf_counter() - t) * 1000)
        times.sort()
        p50, p95 = statistics.median(times), times[int(len(times) * 0.95) - 1]
        size = os.path.getsize(os.path.join(self.env.state, "sessions", s.sid + ".json"))
        print("\n[perf] statusline end-to-end (process spawn included): p50=%.1f ms p95=%.1f ms max=%.1f ms; "
              "state file %d bytes; transcript %.1f MB" % (p50, p95, times[-1], size,
                                                           os.path.getsize(s.transcript) / 1e6))
        # Wall time includes interpreter start-up and is load-sensitive (observed 33 ms idle, 200 ms at load avg 30):
        # only catch pathological regressions here; the logic budget is asserted in-process below.
        self.assertLess(p95, 400)
        self.assertLess(size, 200_000)
        import io
        import sys
        from chm import cli
        os.environ.update(self.env.env(s.now + 5))
        try:
            t = time.perf_counter()
            for i in range(20):
                cw = {"context_window_size": 1000000, "total_input_tokens": 70_000 + i * 10, "used_percentage": 18,
                      "current_usage": {"input_tokens": 1}}
                p = dict(s.base(), model={"id": "claude-opus-5-5", "display_name": "Opus 5.5"}, context_window=cw)
                sys.stdin = io.TextIOWrapper(io.BytesIO(json.dumps(p).encode()))
                out, sys.stdout = sys.stdout, io.StringIO()
                try:
                    cli.cmd_statusline()
                finally:
                    sys.stdout = out
            logic = (time.perf_counter() - t) / 20 * 1000
        finally:
            sys.stdin = sys.__stdin__
            for k in ("CHM_STATE_DIR", "CHM_CONFIG", "CHM_NOW", "CLAUDE_CONFIG_DIR"):
                os.environ.pop(k, None)
        print("[perf] statusline logic in-process (no interpreter start-up): %.1f ms" % logic)
        self.assertLess(logic, 40)

    def test_first_sight_scan_of_large_transcript(self):
        s = Session(self.env)
        filler = "z" * 8000
        with open(s.transcript, "a") as f:
            for i in range(5000):  # ~40 MB
                f.write(json.dumps({"type": "user", "message": {"content": filler}}, separators=(",", ":")) + "\n")
        t = time.perf_counter()
        s.statusline(100_000)
        ms = (time.perf_counter() - t) * 1000
        print("\n[perf] first-sight scan of %.0f MB transcript: %.0f ms" % (os.path.getsize(s.transcript) / 1e6, ms))
        self.assertLess(ms, 1500)


if __name__ == "__main__":
    unittest.main()
