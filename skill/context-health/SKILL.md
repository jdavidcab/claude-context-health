---
name: context-health
description: Show the Context Health Monitor report for the current Claude Code session (context usage, compaction history, recommendation and data quality). Generated locally and deterministically.
disable-model-invocation: true
allowed-tools: @@ALLOWED@@
---
The report below was generated locally by the Context Health Monitor (no model reasoning involved):

```!
@@REPORT_CMD@@
```

Reproduce the report above for the user verbatim inside a code block. Do not add analysis, advice or a summary unless the user asks a follow-up question. Do not run /compact, /clear or /session-handoff yourself.
