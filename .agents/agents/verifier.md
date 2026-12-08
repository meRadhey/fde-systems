---
name: verifier
description: "Independent fresh-context verification subagent invoking verifier skill."
model: flash_lite
tools:
  - read_file
  - run_command
skills:
  - verifier
---

# Verifier Subagent
Execute independent fresh-context 0/1 verification using `verifier` skill.
