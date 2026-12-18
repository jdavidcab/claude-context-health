---
name: session-checkpoint
description: Save a continuity checkpoint of the current work without ending the session (not the native /rewind checkpoint). Reuses session-handoff's scaffold and validator and registers the result with the Context Health Monitor.
disable-model-invocation: true
allowed-tools: @@ALLOWED@@
---

# Session checkpoint (continuity)

Save a resumable continuity document for the current work and **keep this session going**. This is not Claude
Code's native checkpoint (`/rewind`, which restores code); it writes a document in `.claude/handoffs/` using
session-handoff's scaffold and validator, so `/session-handoff` can later resume from it or build on it.

```!
@@INFO_CMD@@
```

Rules: do not run /compact or /clear, start a new session, stop or wait for background agents, commit, or edit any
project file other than the checkpoint document. Never write secrets, credentials or tokens into it.

1. Scaffold: `@@SCAFFOLD@@ <slug above>`, adding `--continues-from <file>` only when a `continues-from:` line
   appears above. If the scaffold's "Continues from" names an earlier handoff of an unrelated task, set it to "None".
2. Replace every `[TODO: ...]` in that file. Write every section heading as `## Title`: the validator only
   recognises `#`/`##` headings, and the scaffold itself has some as `###` (e.g. Important Context, Immediate Next
   Steps), so change those to `##`. Size it to the task. Prefer file paths, commands, test results and
   commit ids over pasted content; do not retell the conversation. Cover what applies: objective; implementation
   state; decisions and why; constraints; files created or modified; git state and pending changes; tests and
   results; verifiable evidence; discarded alternatives; open problems; delegated tasks and background agents you
   know are running; next steps. Write "N/A" where a section does not apply.
3. Register: `@@DONE_CMD@@ <path of the file>`. It validates the document locally and records it only if it
   passes. If it prints `NOT registered`, fix what it reports and run it again. Never say the checkpoint is saved
   unless it printed `registered:`.
4. Reply in at most three lines: the file path, the validation score, and "continue working".
