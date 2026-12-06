---
description: Bi-directional Tailscale remote control bridge between Mac Mini and MacBook Air (100.107.65.27). Enables instant SSH, screen sharing (VNC), Taildrop file transfer, and 4-device mesh health audits.
---

Execute `$HOME/.local/bin/tailscape-macbook` with the provided arguments.

Available subcommands:
- `status`: Check 4-device mesh health and ping latencies.
- `ssh "<cmd>"`: Run remote command on MacBook Air via Ed25519 SSH.
- `vnc`: Launch macOS Screen Sharing to MacBook Air (`vnc://100.75.78.74`).
- `send <file>`: Send files via Taildrop peer-to-peer.
- `get [--dir <path>]`: Retrieve incoming files.
- `ping`: Ping MacBook Air.
