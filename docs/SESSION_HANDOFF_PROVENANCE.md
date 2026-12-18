# session-handoff — provenance and local patch

| Field | Value |
|---|---|
| Upstream | https://github.com/softaworks/agent-toolkit (`skills/session-handoff`) |
| Upstream repo HEAD reviewed | `3027f20f3181758385a1bb8c022d4041dfb4de84` (2026-03-05) |
| Last upstream commit touching the skill | `ebb0419d8c5af11057b1d1ecf6641d8bae5dc5f4` (2026-01-19) |
| License | MIT (Copyright (c) 2026 Leonardo Flores), see `LICENSE` |
| Previously installed copy | a project-scope copy (`<project>/.agents/skills/session-handoff`, via skills-lock.json) — byte-identical to upstream |
| Installed by | Context Health Monitor installer (`~/.claude/context-health`) |
| Vendored snapshot | `~/.claude/context-health/vendor/session-handoff/` (+ `session-handoff.UPSTREAM` with sha256 of every file) |

## Security review (2026-12-17)

* Scripts use only the Python standard library.
* Subprocesses: only read-only `git` commands (`rev-parse`, `branch --show-current`, `log`, `diff --name-only`, `status`), argument lists (no shell), 10 s timeout.
* No network access, no `eval`/`exec`, no deletion. Writes only `.claude/handoffs/*.md` in the current project.

## Local patch (applied by the installer; upstream files are kept unmodified in `vendor/`)

1. `disable-model-invocation: true` in the frontmatter. The upstream description asks the model to
   trigger itself proactively ("context window approaches capacity", "major task milestone completed").
   The monitor's policy is that a handoff is an explicit user action, so the skill runs only when you
   type `/session-handoff`. Side effect: its description no longer occupies context in every session.
2. `python scripts/X.py` → `python3 "${CLAUDE_SKILL_DIR}/scripts/X.py"`. Upstream relies on `python`
   (absent on this Mac) and on a path relative to the skill, which breaks for a user-scope install.

## Precedence

Claude Code resolves same-name skills enterprise > personal > project, so this personal copy is the
one that runs in every project, including a project that still has an identical project copy.
No project files were modified.

## Update procedure

1. `git clone https://github.com/softaworks/agent-toolkit` into a scratch directory.
2. `diff -r <clone>/skills/session-handoff ~/.claude/context-health/vendor/session-handoff` and review the
   scripts (same checklist as above).
3. Replace `vendor/session-handoff/`, regenerate `vendor/session-handoff.UPSTREAM`, update this file.
4. `context-health install` (idempotent) and `context-health doctor`.

## Rollback

`context-health uninstall` removes this copy (and restores any copy that existed before installation,
from `~/.claude/context-health/backups/`). Any project copy then applies again in its project.
