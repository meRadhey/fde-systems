---
name: verifier
description: "Independent fresh-context verification subagent invoking verifier skill."
model: flash_lite
tools:
  - VIEW_FILE
  - SEARCH_DIR
  - FIND_FILE
  - RUN_COMMAND
skills:
  - verifier
---

# Verifier Subagent
Execute independent fresh-context 0/1 verification using `verifier` skill.
