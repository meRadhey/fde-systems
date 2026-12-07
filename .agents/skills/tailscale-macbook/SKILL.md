---
name: tailscale-macbook
description: Bi-directional Tailscale remote control bridge between Mac Mini and MacBook Air (100.107.65.27). Enables instant SSH command execution, screen sharing (VNC), Taildrop peer-to-peer file transfer, and 4-device mesh health audits. Triggered by /tailscale-macbook or /tailscape-macbook.
metadata:
  icon: terminal
---

# `/tailscale-macbook` — Tailscale Remote Control & Mesh Bridge

Alias for `/tailscape-macbook`. See `.agents/skills/tailscape-macbook/SKILL.md`.

Execute via:
```bash
tailscale-macbook <status|ssh|vnc|send|get|ping>
```
