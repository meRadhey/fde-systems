#!/usr/bin/env python3
"""
Tailscale Mesh Bridge CLI (`tailscale-macbook` / `tailscape-macbook` / `tailscale-bridge`).
Coordinates bi-directional operations between Mac Mini (100.75.78.74) and MacBook Air (100.107.65.27):
- Smart auto-detection: When run on Mac Mini, targets MacBook Air. When run on MacBook Air, targets Mac Mini.
- SSH command execution (passwordless Ed25519)
- Screen Sharing (macOS VNC)
- Taildrop peer-to-peer file transfer
- Mesh health and latency monitoring across 4 devices
"""

import argparse
import os
import shutil
import socket
import subprocess
import sys

DEFAULT_USER = "vishaltuli"
NODE_MACMINI = {
    "name": "Mac Mini",
    "ip": "100.75.78.74",
    "node": "manishas-mac-mini",
    "user": DEFAULT_USER,
}
NODE_MACBOOK = {
    "name": "MacBook Air",
    "ip": "100.107.65.27",
    "node": "vishal-macbook-air",
    "user": DEFAULT_USER,
}
ALL_DEVICES = [
    ("Mac Mini", "100.75.78.74", "manishas-mac-mini"),
    ("MacBook Air", "100.107.65.27", "vishal-macbook-air"),
    ("iPhone 16 Pro Max", "100.101.150.98", "iphone172"),
    ("Galaxy S24 Ultra", "100.120.197.79", "radhey-vishal-s24-ultra"),
]


def find_tailscale_bin():
    """Finds available tailscale executable path."""
    candidates = [
        "tailscale",
        "/usr/local/bin/tailscale",
        "/opt/homebrew/bin/tailscale",
        "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
    ]
    for c in candidates:
        if shutil.which(c) or os.path.exists(c):
            return c
    return "tailscale"


def get_local_tailscale_ip(tailscale_bin):
    """Retrieves the local Tailscale IPv4 address."""
    try:
        res = subprocess.run([tailscale_bin, "ip", "-4"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=3)
        if res.returncode == 0:
            return res.stdout.strip().split("\n")[0].strip()
    except Exception:
        pass
    return ""


def resolve_mesh_context(override_target=None):
    """
    Determines local machine role and target peer.
    - If on Mac Mini (100.75.78.74): default target is MacBook Air.
    - If on MacBook Air (100.107.65.27): default target is Mac Mini.
    """
    ts_bin = find_tailscale_bin()
    local_ip = get_local_tailscale_ip(ts_bin)
    hostname = socket.gethostname().lower()

    if local_ip == NODE_MACMINI["ip"] or "mac-mini" in hostname or "mini" in hostname:
        local = NODE_MACMINI
        default_target = NODE_MACBOOK
    elif local_ip == NODE_MACBOOK["ip"] or "macbook" in hostname or "air" in hostname:
        local = NODE_MACBOOK
        default_target = NODE_MACMINI
    else:
        # Fallback default
        local = {"name": "Local Node", "ip": local_ip or "unknown", "node": hostname, "user": DEFAULT_USER}
        default_target = NODE_MACBOOK

    if override_target:
        target_str = override_target.lower()
        if "mini" in target_str or target_str == NODE_MACMINI["ip"]:
            target = NODE_MACMINI
        elif "book" in target_str or "air" in target_str or target_str == NODE_MACBOOK["ip"]:
            target = NODE_MACBOOK
        else:
            target = {"name": "Custom Target", "ip": override_target, "node": override_target, "user": DEFAULT_USER}
    else:
        target = default_target

    return local, target, ts_bin


def cmd_status(args):
    """Checks mesh health across all 4 devices and measures ping latencies."""
    local, target, ts_bin = resolve_mesh_context(args.target)
    print("=" * 80)
    print(f"       🌐 TAILSCALE 4-DEVICE MESH (Running on: {local['name']} | IP: {local['ip']})")
    print("=" * 80)
    try:
        res = subprocess.run([ts_bin, "status"], stdout=subprocess.PIPE, text=True, check=True)
        print(res.stdout.strip())
    except Exception as e:
        print(f"Error checking tailscale status: {e}")
        return 1

    print("\n[Direct Wire Ping Latencies from " + local["name"] + "]")
    for name, ip, node in ALL_DEVICES:
        if ip == local["ip"]:
            print(f"  • {name:<20} ({ip}): [THIS DEVICE / LOCALHOST]")
            continue
        try:
            ping_res = subprocess.run(
                [ts_bin, "ping", "-c", "1", ip],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=4,
            )
            out = ping_res.stdout.strip().split("\n")[-1]
            print(f"  • {name:<20} ({ip}): {out}")
        except Exception:
            print(f"  • {name:<20} ({ip}): Request Timed Out")

    print("=" * 80)
    return 0


def cmd_ssh(args):
    """Executes a command on the target peer via passwordless Tailscale SSH."""
    local, target, _ = resolve_mesh_context(args.target)
    remote_command = " ".join(args.command)
    remote_user = target["user"]
    remote_ip = target["ip"]

    if not remote_command:
        print(f"Connecting to interactive SSH session on {remote_user}@{remote_ip} ({target['name']})...")
        return subprocess.run(["ssh", f"{remote_user}@{remote_ip}"]).returncode

    print(f"⚡ [SSH: {local['name']} -> {target['name']}] Executing on {target['node']} ({remote_ip}): `{remote_command}`")
    ssh_cmd = [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=5",
        f"{remote_user}@{remote_ip}",
        remote_command,
    ]
    proc = subprocess.run(ssh_cmd)
    return proc.returncode


def cmd_vnc(args):
    """Launches macOS Screen Sharing connected to target peer."""
    local, target, _ = resolve_mesh_context(args.target)
    vnc_url = f"vnc://{target['ip']}"
    print(f"🖥️ [Screen Share: {local['name']} -> {target['name']}] Launching macOS Screen Sharing ({vnc_url})...")
    subprocess.Popen(["open", vnc_url], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    print(f"✅ Screen Sharing window to {target['name']} initiated.")
    return 0


def cmd_send(args):
    """Sends one or more files to the target peer using Taildrop."""
    local, target, ts_bin = resolve_mesh_context(args.target)
    files = args.files
    for f in files:
        if not os.path.exists(f):
            print(f"❌ Error: File not found: {f}")
            return 1

    print(f"📦 [Taildrop: {local['name']} -> {target['name']}] Pushing {len(files)} file(s) to {target['node']}...")
    cmd = [ts_bin, "file", "cp"] + files + [f"{target['node']}:"]
    proc = subprocess.run(cmd)
    if proc.returncode == 0:
        print(f"✅ Successfully transferred {len(files)} file(s) to {target['node']}.")
    return proc.returncode


def cmd_get(args):
    """Retrieves files sent to this machine via Taildrop."""
    _, _, ts_bin = resolve_mesh_context(args.target)
    dest = args.dir or os.path.expanduser("~/Downloads")
    os.makedirs(dest, exist_ok=True)
    print(f"📥 [Taildrop] Receiving files into {dest}...")
    cmd = [ts_bin, "file", "get", dest]
    proc = subprocess.run(cmd)
    return proc.returncode


def cmd_ping(args):
    """Executes a direct wire ping to the target peer."""
    local, target, ts_bin = resolve_mesh_context(args.target)
    print(f"📡 [Ping: {local['name']} -> {target['name']}] Pinging {target['node']} ({target['ip']})...")
    return subprocess.run([ts_bin, "ping", "-c", "3", target["ip"]]).returncode


def main():
    parser = argparse.ArgumentParser(
        description="Tailscale Mesh Bridge CLI (tailscale-macbook / tailscape-macbook)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Bi-Directional Auto-Detection:
  - When executed on Mac Mini: automatically connects to MacBook Air (100.107.65.27).
  - When executed on MacBook Air: automatically connects to Mac Mini (100.75.78.74).

Examples:
  tailscape-macbook status                # View 4-device mesh status & ping latencies
  tailscape-macbook ssh "uptime"          # Run command on target machine via SSH
  tailscape-macbook vnc                   # Launch macOS Screen Sharing to target machine
  tailscape-macbook send dossier.pdf      # Push file to target machine via Taildrop
  tailscape-macbook get                   # Download received files to ~/Downloads
  tailscape-macbook ping                  # Direct wire ping to target machine
""",
    )
    parser.add_argument("--target", default=None, help="Explicit target (macmini, macbook, or IP)")
    subparsers = parser.add_subparsers(dest="subcommand", help="Bridge action")

    # status
    p_status = subparsers.add_parser("status", help="Mesh status and ping latencies")
    p_status.set_defaults(func=cmd_status)

    # ssh
    p_ssh = subparsers.add_parser("ssh", help="Run command on target peer via SSH")
    p_ssh.add_argument("command", nargs=argparse.REMAINDER, help="Remote command to execute")
    p_ssh.set_defaults(func=cmd_ssh)

    # vnc
    p_vnc = subparsers.add_parser("vnc", help="Open macOS Screen Sharing to target peer")
    p_vnc.set_defaults(func=cmd_vnc)

    # send
    p_send = subparsers.add_parser("send", help="Send file(s) to target peer via Taildrop")
    p_send.add_argument("files", nargs="+", help="Files to send")
    p_send.set_defaults(func=cmd_send)

    # get
    p_get = subparsers.add_parser("get", help="Retrieve incoming files from Taildrop")
    p_get.add_argument("--dir", default=None, help="Destination directory (default: ~/Downloads)")
    p_get.set_defaults(func=cmd_get)

    # ping
    p_ping = subparsers.add_parser("ping", help="Ping target peer")
    p_ping.set_defaults(func=cmd_ping)

    args = parser.parse_args()
    if not args.subcommand:
        parser.print_help()
        sys.exit(0)

    code = args.func(args)
    sys.exit(code or 0)


if __name__ == "__main__":
    main()
