# Context Health Monitor for Claude Code

A local, deterministic and **advisory** monitor for the context window and compaction history of every
Claude Code session. It shows the session's health in the status line, tells you when to keep going, save a
checkpoint, compact, prepare a handoff or start a fresh session, and explains why.

```
Opus 5.5 │ CTX ███████░░░ 71% (285k/~400k) · 28% of 1M model
Compacts 0 │ EVALUATE COMPACT · ctx 71% ≥ 65%
Action: /compact <what to keep> · at the next task boundary
```

It **never** runs `/compact`, `/clear`, handoffs, restarts or model calls on its own, never modifies your
projects, and never sends anything off your machine. You decide; it only recommends.

---

## Why

Long Claude Code sessions degrade quietly:

* **Auto-compaction replaces your conversation with a summary.** One compaction is usually fine. After two or
  three, the session runs on summaries of summaries: decisions, file paths and the reasons behind them start to
  disappear, and the model begins to repeat work or contradict earlier choices.
* **Nothing tells you this is happening.** Claude Code shows a context percentage, but not how many times the
  session has compacted, how much each compaction actually freed, whether the context left after each one is
  growing, or whether two auto-compactions happened ten minutes apart.
* **The right moment to act is easy to miss.** A checkpoint or a handoff is cheap when you write it at a natural
  pause with plenty of context left, and expensive (or impossible) once auto-compaction has already fired.

The Context Health Monitor measures all of this from data Claude Code already provides (status line payloads,
hooks and the local session transcript), applies a small set of explicit rules, and turns the result into one
clear state and one concrete next action.

## What it does

* **Status line.** Context usage against the auto-compaction window (with tokens and the share of the full model
  window), compaction count split into automatic / manual / idle / inherited, the effect of the last compaction,
  the current state, the main reason, and the exact action to take.
* **Compaction history per session.** Every compaction is recorded with its trigger, the tokens before it and the
  context left after it. Sessions created with `--fork-session` inherit their parent's compactions, because the
  forked context already contains those summaries.
* **Recommendations with reasons.** Eleven states, from `CONTINUE` to `CRITICAL`, chosen by deterministic rules with
  hysteresis (see [Recommendation policy](#recommendation-policy)).
* **Continuity documents.**
  * `/session-checkpoint` saves a continuity document and keeps the session going.
  * `/session-handoff` prepares a document that a fresh session can resume from.

  When the document validates, the monitor recognises it on its own and the status line switches to
  `CONTINUITY SAVED` or `HANDOFF READY`. If the work moves on far enough that the document no longer describes it,
  the state changes to `UPDATE HANDOFF`.
* **Reports without using the model.**
  * `! context-health report`: a detailed report for the current session.
  * `context-health sessions`: every session the monitor has seen.
  * `context-health retro`: a retrospective of past sessions.
  * `context-health doctor`: checks the installation.
* **Data quality is explicit.** Every value is labelled as *measured* (reported by Claude Code) or *estimated*
  (inferred, for example the size of the auto-compaction window). Fields that Claude Code does not expose are
  never invented.

### Design guarantees

| Guarantee | How |
|---|---|
| Advisory only | Hooks and the status line only read and record. No hook ever runs `/compact`, `/clear`, a handoff or a model call. |
| Local only | Python standard library, no network access, no telemetry. State lives in `~/.claude/context-health/state/` (mode 0700). |
| Minimal data | From the transcript it reads only numeric metadata (token usage, compaction markers) and, to recognise a handoff, whether this session wrote that file. Conversation text is not stored. |
| Never breaks Claude Code | Every entry point exits 0, hooks print nothing, and errors go to a bounded `state/errors.log`. A status line render takes about 50 ms. |
| Touches only what it owns | The installer merges into `settings.json` idempotently, keeps every other hook, backs up the previous file and restores your old status line on uninstall. |

## How it works

```
Claude Code ──stdin JSON──► chm.py statusline ──► collector ─┐
            ──stdin JSON──► chm.py hook <Event> ─► collector ─┼─► state/sessions/<id>.json (flock + atomic write)
local transcript (JSONL) ──► incremental scan (numeric only) ─┘                │
                                                                              ▼
                                         engine (pure rules + hysteresis) ─► actions ─► status line / report

/session-handoff ─ runs validate_handoff.py ─► PostToolUse hook ─► "did this session write it, and is it READY?" ─► state
/session-checkpoint ─► context-health checkpoint done ─► validator ─► state
```

* **Hooks installed:**
  * `SessionStart`, `SessionEnd`, `PreCompact` and `PostCompact` track the session lifecycle and compactions.
  * `PostToolUse` and `PostToolUseFailure` fire only for Bash commands that run `validate_handoff.py`. They are
    how a handoff gets recognised.
* **The status line command** records every measurement and renders the state.
* **Only `chm/transcript.py` knows the internal transcript format.** If a Claude Code update changes that format,
  this file is the only one that needs adapting.

Full details, including the data source and quality of every metric and the Claude Code lifecycle verified in
real sessions, are in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) (in Spanish).

## Requirements

* **Claude Code ≥ 2.1.336.** That release changed the meaning of `used_percentage` in the status line. Tested
  with 2.1.351 and 2.1.352.
* **Python ≥ 3.8**, standard library only. Tested with 3.9 and 3.13.
* **macOS or Linux.** It uses `fcntl` for file locking; Windows is not supported.

## Installation

The directory **must be named `context-health`**: the installer recognises its own hooks by the path
`context-health/bin/chm.py`. The recommended location is `~/.claude/context-health`.

```sh
git clone https://github.com/jdavidcab/claude-context-health.git ~/.claude/context-health
cd ~/.claude/context-health

# optional: run the test suite (about 1 minute)
python3 -I -W ignore -m unittest discover -s tests

# preview the exact settings.json diff without touching anything
python3 -I -S bin/chm.py install --dry-run

# install (idempotent: safe to run again at any time)
python3 -I -S bin/chm.py install

# verify hooks, status line, skills and permissions
python3 -I -S bin/chm.py doctor
```

Always run the entry point with `python3 -I -S`, as the installed hooks do. Without isolated mode the `bin/`
directory can shadow the `chm` package.

Then **start a new Claude Code session** (or restart the current one). The status line appears at once. The
context percentage shows up after the first model response.

### What `install` changes

| Where | What |
|---|---|
| `~/.claude/settings.json` | Sets `statusLine` and adds hooks for `SessionStart`, `SessionEnd`, `PreCompact`, `PostCompact`, `PostToolUse` and `PostToolUseFailure`. Hooks from other tools are kept. A full backup goes to `~/.claude/context-health/backups/` first. |
| `~/.claude/skills/context-health` | `/context-health`: shows the detailed report inside the conversation. |
| `~/.claude/skills/session-handoff` | `/session-handoff`: a vendored copy of the upstream skill with a small documented patch (see [Credits](#credits)). If you already have a copy, it is backed up and restored on uninstall. |
| `~/.claude/skills/session-checkpoint` | `/session-checkpoint`: saves a continuity checkpoint and keeps the session going. |
| `~/.local/bin/context-health` | CLI wrapper. Created only if `~/.local/bin` already exists. |

If you had a status line before, its command is saved as `passthrough_command` in `config.json`, and its output is
printed above the monitor's lines. Uninstalling puts it back.

If `~/.local/bin` is not on your `PATH`, replace `context-health` in the commands below with
`python3 -I -S ~/.claude/context-health/bin/chm.py`.

## Using it in Claude Code

### Reading the status line

```
Opus 5.5 │ CTX ████░░░░░░ 43% (172k/~400k) · 17% of 1M model
Compacts 3 (A1 M1 I1; 1 inherited) │ last −72% → 16% │ PREPARE HANDOFF · 3 compactions
Action: /session-handoff · then continue here or start fresh
```

* `CTX 43%`: share of the **auto-compaction window**, the value Claude Code reports as `used_percentage`.
  * `(172k/~400k)`: current tokens over the estimated window.
  * `17% of 1M model`: the same tokens against the model's full context window.
* `~43% updating`: a compaction has started and is not confirmed yet. The last value still applies.
* `CTX — measuring after compaction (was 88%)`: the compaction finished. Claude Code reports the new size after
  the next model response.
* `Compacts 3 (A1 M1 I1; 1 inherited)`: **A**utomatic, **M**anual and **I**dle compactions. Idle means an
  auto-compaction after at least 20 minutes without API calls; this is an estimate. Inherited compactions come
  from a forked parent session.
* `last −72% → 16%`: how much the last compaction freed, and the context left after it.
* `Action: …`: the exact command or skill to run, when to run it, and any warnings (for example, wait for
  background agents before `/clear`). This line appears only when there is something to do.

Colours:

* Green: `CONTINUE`, `CONTINUITY SAVED`, `HANDOFF READY`.
* Yellow: `MONITOR`.
* Orange: `PREPARE CHECKPOINT`, `EVALUATE COMPACT`, `PREPARE HANDOFF`, `UPDATE HANDOFF`.
* Red: `NEW SESSION ADVISED`, `CRITICAL`.
* Grey: `INSUFFICIENT DATA`.

`NO_COLOR=1` or `"color": false` turns colours off. In terminals narrower than 100 columns the detail is dropped.
Below 60 columns everything fits on one line, which always keeps `→ command`.

### What to do in each state

| State | Meaning | Do |
|---|---|---|
| `CONTINUE` | All good | Nothing. |
| `MONITOR` | Context ≥ 40% | Nothing yet. Finish the current task. |
| `INSUFFICIENT DATA` | No valid measurement (new session, `/clear`, just compacted) | Wait for the next response. |
| `PREPARE CHECKPOINT` | Save state before detail is lost | At the next natural pause, run `/session-checkpoint`, then keep working. |
| `CONTINUITY SAVED` | This session's checkpoint is still current | Keep working. |
| `EVALUATE COMPACT` | Compact yourself, at a good moment, before auto-compaction does it | `/compact <what to keep>` when the current step is done. |
| `PREPARE HANDOFF` | Continuity is starting to depend on summaries | Run `/session-handoff`. |
| `HANDOFF READY` | This session's handoff is written, validated and current | Keep going here, or start clean: wait for background agents, then `/clear`, then `/session-handoff resume`. |
| `UPDATE HANDOFF` | The handoff no longer reflects the current state | Run `/session-handoff` again; the new document chains to the previous one. |
| `NEW SESSION ADVISED` | Continuing here costs more than starting clean | 1. Wait for background agents. 2. `/session-handoff`. 3. `/clear`. 4. `/session-handoff resume`. |
| `CRITICAL` | Auto-compaction is imminent (≥ 85%) | With little history, `/compact` now. With a compaction history, follow the new-session path. |

The monitor never suggests `/clear` before a handoff has been validated. A current handoff never hides
`NEW SESSION ADVISED` or `CRITICAL`; it only changes the next step. A detailed guide (in Spanish), covering when a
checkpoint or handoff counts as current, is in [docs/GUIA-ACCIONES.md](docs/GUIA-ACCIONES.md).

### Commands

| I want to… | Run | Context cost |
|---|---|---|
| See the state | the status line (always visible) | 0 tokens |
| Get a detailed report, without a model turn | `! context-health report` in the prompt | ~1.5k input tokens |
| Get the detailed report through a skill | `/context-health` | ~1.5k input tokens + the model repeats it |
| Save a continuity checkpoint and keep working | `/session-checkpoint` | a model turn (explicit action) |
| Prepare a handoff | `/session-handoff` | a model turn (explicit action) |
| Resume from a handoff in a new session | `/session-handoff resume` | a model turn (explicit action) |
| Register a handoff by hand | `context-health handoff done --session <id> --file <path>` | 0 |
| List all sessions / look back over past sessions | `context-health sessions` / `context-health retro` (terminal) | 0 |

The skills are installed with `disable-model-invocation: true`, so they run only when you type them. Claude
never starts a checkpoint or handoff on its own.

### How handoffs are recognised

`/session-handoff` writes a document in `.claude/handoffs/` and ends by running its own validator,
`validate_handoff.py`. A `PostToolUse` hook watches for that command. It registers the handoff only if both of
these hold:

1. The validator reports `READY`.
2. The session's transcript shows that **this session** wrote or edited that exact file.

Sometimes Claude Code writes the transcript entry only after the hooks have run, for example when the file is
written and validated in the same message. In that case, a detached background process waits for the entry (up
to 120 s) and then registers the handoff. If the hook cannot work out which file the command validated,
`context-health report` says so, and you can register it with `context-health handoff done`.

## Recommendation policy

Percentages are of the auto-compaction window. The most severe state triggered by any rule wins.

| Rule | State |
|---|---|
| context ≥ 40% | MONITOR |
| context ≥ 55% | PREPARE CHECKPOINT |
| context ≥ 65% with < 2 compactions | EVALUATE COMPACT |
| context ≥ 65% with ≥ 2 compactions | PREPARE HANDOFF |
| context ≥ 85% | CRITICAL |
| ≥ 2 compactions | PREPARE CHECKPOINT |
| ≥ 3 compactions | PREPARE HANDOFF |
| ≥ 3 compactions + (context ≥ 65%, low recovery, rising residual or rapid re-compaction) | NEW SESSION ADVISED |
| ≥ 5 compactions | NEW SESSION ADVISED |
| context left after a compaction ≥ 30% / ≥ 45% | PREPARE CHECKPOINT / PREPARE HANDOFF |
| last compaction (started at ≥ 40%) freed < 50%; twice in a row | PREPARE HANDOFF; NEW SESSION ADVISED |
| residual rising across the last 3 compactions (≥ +5 points) | PREPARE HANDOFF |
| 2 auto-compactions in < 30 min; 3 in < 60 min | PREPARE HANDOFF; NEW SESSION ADVISED |

**Hysteresis:** a context band is left only after dropping 5 points below its threshold, so the state does not
flicker. These rules are **local heuristics, not Anthropic guidance**. The reasoning behind each one is in
[docs/DECISIONS.md](docs/DECISIONS.md) (in Spanish).

## Configuration

Create `~/.claude/context-health/config.json` with only the keys you want to change. The keys and their defaults
are in [`chm/config.py`](chm/config.py).

```json
{ "monitor_pct": 45, "compactions_handoff": 4, "color": true }
```

Useful keys:

* **Thresholds:** `monitor_pct`, `checkpoint_pct`, `evaluate_compact_pct`, `critical_pct`, `hysteresis_pp`.
* **Compaction counts:** `compactions_checkpoint`, `compactions_handoff`, `compactions_new_session`.
* **When a checkpoint or handoff stops counting:** `checkpoint_refresh_growth_pp` / `handoff_refresh_growth_pp`
  (20 / 10). This is how much the context may grow, in points of the window, before the document stops counting.
  It also stops counting after a later compaction or when its file changes. Time alone does not make it stale.
* **Display:** `color`, `bar_width`, `show_reason`, `passthrough_command`.
* **Housekeeping:** `retention_days` (90).

Invalid values are ignored with a warning, which appears in `context-health doctor` and in the report. Context
thresholds that do not increase in order are rejected.

## Update, disable, uninstall

```sh
cd ~/.claude/context-health
git pull && python3 -I -W ignore -m unittest discover -s tests && context-health install   # update

context-health uninstall                  # remove hooks, status line, skills and CLI; keep the state
context-health uninstall --purge          # also delete the recorded state
context-health install                    # re-enable
context-health restore-backup <file>      # restore a complete settings.json from backups/
```

Uninstall removes only what the installer added, restores your previous status line and skills, and leaves every
other hook alone.

## Verifying it works

* `context-health doctor` lists:
  * each registered hook and how many hooks from other tools were kept;
  * the last time each hook and the status line ran;
  * the state directory permissions and installed skills;
  * any errors that were logged.
* To watch real executions, run `claude --debug-file /tmp/cc.log` and search the log for `chm.py`. Every hook
  should finish with `status 0`.
* `VERIFIED.sha256` holds the SHA-256 of every file in the verified release. To check your copy:

  ```sh
  sed '$d' VERIFIED.sha256 | shasum -a 256 -c --quiet
  ```

## Tests

```sh
python3 -I -W ignore -m unittest discover -s tests
```

There are 104 **simulated** tests. Each one runs the real CLI as a separate process, fed with synthetic payloads
and transcripts shaped like real ones. They cover:

* the policy and its hysteresis;
* compaction tracking, inheritance and idle detection;
* checkpoints and handoffs, including same-message writes and paths held in shell variables;
* the installer's merge, backup and uninstall;
* status line rendering and performance.

The **real** end-to-end tests drive disposable interactive Claude Code sessions through a pseudo-terminal. They use
Haiku and cost a few calls per run. They live in [`tests/e2e/`](tests/e2e/README.md).

## Limitations

* **Background subagents are not visible.** Claude Code does not report them to the status line or hooks.
  `/compact` does not stop them, so let them finish before `/clear` or a handoff.
* **The size of the auto-compaction window is estimated** from successive measurements. Claude Code reports only
  the percentage.
* **The transcript is an internal Claude Code format.** A future release may change it; the adapter in
  `chm/transcript.py` is the single place to fix.
* **Idle compactions and unconfirmed compaction attempts are estimates.** Claude Code has no hook for a failed
  compaction.
* **The thresholds are heuristics,** tuned from real usage. Adjust them in `config.json` if they do not fit your
  workflow.

## Documentation

All of these are in Spanish:

* [Architecture](docs/ARCHITECTURE.md): data flow, components, data sources and quality, and the Claude Code
  lifecycle verified in real sessions.
* [Decisions](docs/DECISIONS.md): the reasoning behind every rule and design choice.
* [Action guide](docs/GUIA-ACCIONES.md): what to do in each state, and when a checkpoint or handoff counts.
* [Troubleshooting](docs/TROUBLESHOOTING.md).
* [session-handoff provenance](docs/SESSION_HANDOFF_PROVENANCE.md): the upstream source, security review and local
  patch.
* Design notes: [v1.1 actions](docs/DESIGN-v1.1-actions.md), [v1.2 handoff lifecycle](docs/DESIGN-v1.2-handoff.md).

## Credits

The `session-handoff` skill is vendored unmodified in `vendor/session-handoff/` from
[softaworks/agent-toolkit](https://github.com/softaworks/agent-toolkit). It is MIT-licensed, © 2026 Leonardo
Flores; see `vendor/session-handoff.LICENSE`. When the installer copies it into your skills directory it makes two
changes:

1. It sets `disable-model-invocation: true`, so the skill runs only when you type it.
2. It calls its scripts as `python3 "${CLAUDE_SKILL_DIR}/scripts/…"` instead of `python scripts/…`.

Both changes are documented in [docs/SESSION_HANDOFF_PROVENANCE.md](docs/SESSION_HANDOFF_PROVENANCE.md).

## License

[MIT](LICENSE).
