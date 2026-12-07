---
name: tailscape-macbook
description: Bi-directional Tailscale remote control bridge between Mac Mini and MacBook Air (100.107.65.27). Enables instant SSH command execution, screen sharing (VNC), Taildrop peer-to-peer file transfer, and 4-device mesh health audits. Triggered by /tailscape-macbook or /tailscale-macbook.
metadata:
  icon: terminal
---

# `/tailscape-macbook` — Tailscale Remote Control & Mesh Bridge

Provides instantaneous, bi-directional remote control between **Mac Mini** (`100.75.78.74`) and **MacBook Air** (`100.107.65.27`), plus peer-to-peer file transfer across iPhone 16 Pro Max (`100.101.150.98`) and Galaxy S24 Ultra (`100.120.197.79`).

> 💡 **ELI10 Concept:**
> Jaise aapke paas ek magical remote control ho jisse Mac Mini par baithe-baithe aap MacBook Air ka terminal chala sakte hain, uski screen dekh sakte hain, aur bina kisi cloud ya email ke koi bhi file direct bhej sakte hain—waise hi `/tailscape-macbook` ek second me dono computers ko jod deta hai.

---

## 1. Universal Command Execution

Run directly in Antigravity chat:
```bash
/tailscape-macbook <action> [arguments]
```

Or execute from any terminal:
```bash
tailscape-macbook <action> [arguments]
# or
tailscale-macbook <action> [arguments]
```

---

## 2. Command Scopes & Capabilities

| Action | Command Syntax | Description |
| :--- | :--- | :--- |
| **`status`** | `/tailscape-macbook status` | 4-device mesh health check with real-time ping latencies. |
| **`ssh`** | `/tailscape-macbook ssh "<command>"` | Run any command on MacBook Air via passwordless Ed25519 SSH. |
| **`vnc`** | `/tailscape-macbook vnc` | Launch macOS Screen Sharing to MacBook Air (`vnc://100.75.78.74`). |
| **`send`** | `/tailscape-macbook send <file1> <file2>` | Instant peer-to-peer file/doc transfer via **Taildrop**. |
| **`get`** | `/tailscape-macbook get [--dir ~/path]` | Retrieve incoming files sent from other devices. |
| **`ping`** | `/tailscape-macbook ping` | Direct wire latency check to MacBook Air. |

---

## 3. Real-World Usage Examples

### A. Run Command on MacBook Air Remotely:
```bash
tailscape-macbook ssh "git status -s"
tailscape-macbook ssh "uptime"
```

### B. Launch Screen Sharing (Remote Desktop):
```bash
tailscape-macbook vnc
```

### C. Transfer Documents & Files via Taildrop:
```bash
tailscape-macbook send services/idfc_dispute/dispute_fsm_state.json
```

### D. Full Mesh Health Audit:
```bash
tailscape-macbook status
```
