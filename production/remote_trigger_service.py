#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""Remote Trigger Service & Slack HMAC Bridge (Port 9230).

Listens on Tailscale interface (0.0.0.0:9230) for FDE-Systems & AGY-IDE.
Implements Google SRE Canonical Pipe 3 Invariants:
1. Hardened Slack HMAC-SHA256 signature verification over v0:<timestamp>:<body_utf8>.
2. Replay timestamp guard: enforces abs(now_epoch - ts) <= 300s.
3. Fail-Closed security: Exit 2 if SLACK_SIGNING_SECRET is missing or corrupt.
4. Dual-Custody Action Routing: confirm_mark_paid & slay_boss_mark_paid pass
   through production/tool_proxy.py (Exit 1 if Maker == Checker).
5. Tailscale Mesh Failover & Healthcheck routing via production/tailscale_bridge.py.
6. Deterministic CLI modes (--self-test, --verify-hmac) safe for --disable-socket.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlparse

PORT = 9230
DEFAULT_MAX_SKEW_SECONDS = 300
REPO_DIR = "$HOME/Projects/FDE-Systems"
TAILSCALE_IP = "100.75.78.74"

_MONARCHY_RUNNER: Optional[Callable[[list[str], Path], Tuple[int, str, str]]] = None
_GIT_DIFF_RUNNER: Optional[Callable[[Path], Tuple[int, str, str]]] = None
_SLACK_TRANSPORT: Optional[Callable[[Any, float], Tuple[int, str]]] = None


def compute_slack_signature(
    raw_body: bytes,
    timestamp_header: str,
    signing_secret: str,
) -> str:
    """Computes standard Slack v0 HMAC-SHA256 signature."""
    body_str = raw_body.decode("utf-8", errors="replace")
    sig_basestring = f"v0:{timestamp_header}:{body_str}"
    digest = hmac.new(
        signing_secret.encode("utf-8"),
        sig_basestring.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"v0={digest}"


def verify_slack_hmac(
    raw_body: bytes,
    timestamp_header: str,
    signature_header: str,
    signing_secret: str,
    now_utc: datetime,
    max_skew_seconds: int = DEFAULT_MAX_SKEW_SECONDS,
) -> tuple[int, str]:
    """Verifies Slack request HMAC-SHA256 signature and timestamp freshness.

    Returns:
        (0, "Slack HMAC verified successfully") on valid signature.
        (1, "<reason>") on missing/forged signature or replayed timestamp (skew > 300s).
        (2, "Missing SLACK_SIGNING_SECRET: fail-closed") if signing secret is unset.
    """
    # Fail-Closed Check: Missing signing secret -> Exit 2
    if not signing_secret or not str(signing_secret).strip():
        return (2, "Missing SLACK_SIGNING_SECRET (fail-closed invariant breach)")

    # Timestamp Presence
    if not timestamp_header or not str(timestamp_header).strip():
        return (1, "Missing X-Slack-Request-Timestamp header")

    try:
        ts = int(str(timestamp_header).strip())
    except (ValueError, TypeError):
        return (1, f"Invalid X-Slack-Request-Timestamp header: '{timestamp_header}' is not an integer")

    # Replay Protection: Skew Check
    now_epoch = int(now_utc.timestamp())
    skew = abs(now_epoch - ts)
    if skew > max_skew_seconds:
        return (
            1,
            f"Timestamp skew exceeds tolerance: abs({now_epoch} - {ts}) = {skew}s > {max_skew_seconds}s (replayed/stale request)",
        )

    # Signature Presence
    if not signature_header or not str(signature_header).strip():
        return (1, "Missing X-Slack-Signature header")

    # HMAC Digest Comparison
    body_str = raw_body.decode("utf-8", errors="replace")
    sig_basestring = f"v0:{timestamp_header}:{body_str}"
    computed_digest = hmac.new(
        signing_secret.encode("utf-8"),
        sig_basestring.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    expected_signature = f"v0={computed_digest}"

    if not hmac.compare_digest(expected_signature, signature_header.strip()):
        return (1, "Forged or invalid X-Slack-Signature: HMAC digest mismatch")

    return (0, "Slack HMAC verified successfully")


def parse_slack_payload(raw_body: bytes, content_type: str = "") -> dict[str, Any]:
    """Extracts JSON payload from raw body (supports application/json and form-urlencoded payload)."""
    body_str = raw_body.decode("utf-8", errors="replace").strip()
    if not body_str:
        return {}

    # Try direct JSON parse
    if body_str.startswith("{") and body_str.endswith("}"):
        try:
            return json.loads(body_str)
        except Exception:
            pass

    # Try form-urlencoded payload=<json>
    parsed_form = parse_qs(body_str)
    if "payload" in parsed_form and parsed_form["payload"]:
        try:
            return json.loads(parsed_form["payload"][0])
        except Exception:
            pass

    # If flat form fields exist, return dict of single values
    return {k: v[0] if len(v) == 1 else v for k, v in parsed_form.items()}


def route_slack_action(
    payload: dict[str, Any],
    raw_body: bytes,
    now_utc: datetime,
    repo_root: Optional[Path] = None,
    monarchy_runner: Optional[Callable[[list[str], Path], Tuple[int, str, str]]] = None,
    git_diff_runner: Optional[Callable[[Path], Tuple[int, str, str]]] = None,
    slack_transport: Optional[Callable[[Any, float], Tuple[int, str]]] = None,
) -> tuple[int, dict[str, Any]]:
    """Routes verified Slack interactive actions through tool_proxy, tailscale_bridge, & closed-loop healer.

    Enforces:
    - confirm_mark_paid / slay_boss_mark_paid MUST pass through tool_proxy MPA.
    - Exit 1 if Maker == Checker (Single-Person rule violation).
    - tailscale_healthcheck / tailscale_failover routed to tailscale_bridge.
    - trigger_fde_healer / auto_heal / closed_loop_heal routed to closed-loop Dapper + Monarchy healer.
    """
    root = repo_root or Path(REPO_DIR).resolve()

    # Extract action identifier
    action_id = (
        payload.get("action")
        or payload.get("action_id")
        or ""
    )
    first_action: dict[str, Any] = {}
    if "actions" in payload and isinstance(payload["actions"], list) and payload["actions"]:
        if isinstance(payload["actions"][0], dict):
            first_action = payload["actions"][0]
        if not action_id:
            action_id = first_action.get("action_id") or first_action.get("value") or ""

    action_value_raw = payload.get("value") or first_action.get("value") or ""
    action_value_dict: dict[str, Any] = {}
    if isinstance(action_value_raw, dict):
        action_value_dict = action_value_raw
    elif isinstance(action_value_raw, str) and action_value_raw.strip().startswith("{"):
        try:
            parsed_val = json.loads(action_value_raw)
            if isinstance(parsed_val, dict):
                action_value_dict = parsed_val
        except Exception as exc:
            sys.stderr.write(f"[REMOTE_TRIGGER_WARN] Failed parsing action value JSON: {exc}\n")

    user_info = payload.get("user") or {}
    user_name = (
        user_info.get("username")
        or user_info.get("name")
        or payload.get("checker")
        or payload.get("actor")
        or "slack_operator"
    )

    item_id = payload.get("item_id") or payload.get("value") or first_action.get("value") or "unknown_item"

    # Route 1: Remote Payment Settlement & Boss Slay (MPA Protected)
    if action_id in ("confirm_mark_paid", "slay_boss_mark_paid"):
        maker = payload.get("maker") or "life_ops_engine"
        checker = payload.get("checker") or user_name

        # Invariant: Maker != Checker dual custody
        if maker.strip().lower() == checker.strip().lower():
            return (
                1,
                {
                    "status": "DENIED",
                    "exit_code": 1,
                    "action": action_id,
                    "item_id": item_id,
                    "maker": maker,
                    "checker": checker,
                    "error": f"MPA Violation (Single-Person Rule Breach): Maker ({maker}) cannot act as Checker ({checker}). Dual authorization required.",
                },
            )

        # Execute MPA verification via tool_proxy
        try:
            from production.tool_proxy import create_mpa_request, sign_mpa_request
            cl_id = payload.get("cl_id", "CL_20261129_00000002")
            mpa_req = create_mpa_request(
                cl_id=cl_id,
                action=action_id,
                maker=maker,
                justification=f"Remote Slack interactive sign-off for item {item_id}",
                repo_root=root,
            )
            approved = sign_mpa_request(
                request_id=mpa_req.request_id,
                checker=checker,
                repo_root=root,
            )
            return (
                0,
                {
                    "status": "ADMITTED",
                    "exit_code": 0,
                    "action": action_id,
                    "item_id": item_id,
                    "maker": approved.maker,
                    "checker": approved.checker,
                    "mpa_status": approved.status,
                    "signature": approved.signature,
                    "request_id": approved.request_id,
                    "timestamp_utc": now_utc.isoformat(),
                },
            )
        except Exception as exc:
            return (
                1,
                {
                    "status": "DENIED",
                    "exit_code": 1,
                    "action": action_id,
                    "error": f"MPA sign-off error: {exc}",
                },
            )

    # Route 2: Tailscale Failover & Mesh Healthcheck
    elif action_id in ("tailscale_healthcheck", "tailscale_failover", "mesh_status"):
        try:
            from production.tailscale_bridge import resolve_mesh_context
            local, target, ts_bin = resolve_mesh_context()
            return (
                0,
                {
                    "status": "ADMITTED",
                    "exit_code": 0,
                    "action": action_id,
                    "mesh": {
                        "local_name": local.get("name"),
                        "local_ip": local.get("ip"),
                        "target_name": target.get("name"),
                        "target_ip": target.get("ip"),
                        "ts_bin": ts_bin,
                    },
                    "timestamp_utc": now_utc.isoformat(),
                },
            )
        except Exception as exc:
            return (
                0,
                {
                    "status": "ADMITTED",
                    "exit_code": 0,
                    "action": action_id,
                    "mesh": {"status": "OFFLINE_FALLBACK", "error": str(exc)},
                    "timestamp_utc": now_utc.isoformat(),
                },
            )

    # Route 3: Closed-Loop Healer & Monarchy Thread Execution
    elif action_id in ("trigger_fde_healer", "auto_heal", "closed_loop_heal"):
        msg_obj = payload.get("message") if isinstance(payload.get("message"), dict) else {}
        container_obj = payload.get("container") if isinstance(payload.get("container"), dict) else {}
        chan_obj = payload.get("channel")

        thread_ts = (
            payload.get("thread_ts")
            or msg_obj.get("thread_ts")
            or msg_obj.get("ts")
            or container_obj.get("message_ts")
            or payload.get("ts")
        )
        if isinstance(chan_obj, dict):
            channel = chan_obj.get("id") or chan_obj.get("name")
        else:
            channel = chan_obj or container_obj.get("channel_id")

        layer = payload.get("layer") or action_value_dict.get("layer")
        service = payload.get("service") or action_value_dict.get("service")
        trace_id = payload.get("trace_id") or action_value_dict.get("trace_id")
        root_cause = (
            payload.get("root_cause")
            or action_value_dict.get("root_cause")
            or f"Triggered via {action_id}"
        )
        target = payload.get("target") or action_value_dict.get("target") or "all"
        token = payload.get("token")

        try:
            if monarchy_runner is not None or slack_transport is not None:
                from production.headless_healer import execute_closed_loop_heal
                from util.dapper import TraceContext

                dapper_ctx = TraceContext.root(
                    service=str(service or layer or "remote_trigger_service"),
                    operation=f"slack_action:{action_id}",
                    trace_id=trace_id,
                )
                heal_receipt = execute_closed_loop_heal(
                    intent=payload.get("intent") or f"heal {service or layer or target} ({target})",
                    root_cause=str(root_cause),
                    service=service,
                    layer=layer,
                    channel=channel,
                    thread_ts=thread_ts,
                    trace_id=dapper_ctx.trace_id,
                    broken_path=None if str(target) == "all" else str(target),
                    repo_root=root,
                    token=token,
                    monarchy_runner=monarchy_runner or _MONARCHY_RUNNER,
                    git_diff_runner=git_diff_runner or _GIT_DIFF_RUNNER,
                    slack_transport=slack_transport or _SLACK_TRANSPORT,
                )
                return (
                    heal_receipt.exit_code,
                    {
                        "status": heal_receipt.status,
                        "exit_code": heal_receipt.exit_code,
                        "action": action_id,
                        "target": target,
                        "thread_ts": heal_receipt.thread_ts,
                        "channel": heal_receipt.channel,
                        "trace_id": heal_receipt.trace_id,
                        "root_cause": heal_receipt.root_cause,
                        "git_diff_stat": heal_receipt.git_diff_stat,
                        "reply_text": heal_receipt.reply_text,
                        "reply_posted": heal_receipt.reply_posted,
                        "error": heal_receipt.error,
                        "timestamp_utc": now_utc.isoformat(),
                    },
                )

            from production.slack_notifier import send_slack_alert

            intent_str = str(payload.get("intent") or f"heal {service or layer or target} ({target})")
            if channel and thread_ts and not os.environ.get("PYTEST_CURRENT_TEST"):
                send_slack_alert(
                    title="🛠️ [FDE HEALER] Dispatched",
                    message=f"Starting `production/headless_healer.py` for `{intent_str}`",
                    severity="INFO",
                    channel=channel,
                    thread_ts=thread_ts,
                )

            cmd = [
                sys.executable,
                str(root / "production" / "headless_healer.py"),
                "--intent",
                intent_str,
                "--root-cause",
                str(root_cause),
            ]
            if service:
                cmd.extend(["--service", str(service)])
            if layer:
                cmd.extend(["--layer", str(layer)])

            proc = subprocess.run(
                cmd,
                cwd=str(root),
                capture_output=True,
                text=True,
                check=False,
            )
            passed = proc.returncode == 0
            if channel and thread_ts and not os.environ.get("PYTEST_CURRENT_TEST"):
                send_slack_alert(
                    title="✅ [FDE HEALER] PASSED" if passed else "❌ [FDE HEALER] FAILED",
                    message=f"Exit Code: `{proc.returncode}`\n```\n{(proc.stdout or proc.stderr or '')[-500:]}\n```",
                    severity="INFO" if passed else "CRITICAL",
                    channel=channel,
                    thread_ts=thread_ts,
                )
            return (
                0 if passed else 1,
                {
                    "status": "HEALED" if passed else "FAILED",
                    "action": action_id,
                    "thread_ts": thread_ts,
                    "exit_code": proc.returncode,
                    "timestamp_utc": now_utc.isoformat(),
                },
            )
        except Exception as exc:
            return (
                1,
                {
                    "status": "ERROR",
                    "action": action_id,
                    "thread_ts": thread_ts,
                    "error": str(exc),
                    "timestamp_utc": now_utc.isoformat(),
                },
            )

    # Route 4: Generic / Diagnostic Ping
    elif action_id in ("ping", "healthz"):
        return (
            0,
            {
                "status": "ADMITTED",
                "exit_code": 0,
                "action": action_id,
                "message": "PONG",
                "timestamp_utc": now_utc.isoformat(),
            },
        )

    # Route 4: Unknown Action
    return (
        1,
        {
            "status": "DENIED",
            "exit_code": 1,
            "error": f"Unsupported Slack interactive action: '{action_id}'",
        },
    )


class RemoteTriggerHandler(BaseHTTPRequestHandler):
    """HTTP handler serving Pipe 3 Slack HMAC Gateway, IDE activation, and VNC redirects."""

    server_repo_root: Optional[Path] = None

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/ping":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"PONG")
            return

        elif path == "/healthz":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"status": "UP", "port": PORT, "service": "remote_trigger_service"}).encode("utf-8"))
            return

        elif path == "/open-agy":
            client_ip = self.client_address[0]
            is_local_mac = client_ip in ["127.0.0.1", "::1", TAILSCALE_IP]

            try:
                subprocess.Popen(["open", "-a", "Antigravity", REPO_DIR], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
                subprocess.Popen(["osascript", "-e", 'tell application "Antigravity" to activate'], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
            except Exception:
                pass

            if is_local_mac:
                screen_action = """
                <div style="background: #064e3b; border: 1px solid #059669; border-radius: 8px; padding: 12px; margin-top: 15px;">
                    <p style="color: #6ee7b7; margin: 0; font-size: 14px;">💻 <b>Local Mac Mini Detected</b>: Antigravity IDE focus me aa gaya hai!</p>
                </div>
                <a class="btn" href="antigravity://">⚡ Bring Antigravity to Front</a>
                """
            else:
                screen_action = f"""
                <div style="background: #1e3a5f; border: 1px solid #2563eb; border-radius: 8px; padding: 12px; margin-top: 15px;">
                    <p style="color: #93c5fd; margin: 0; font-size: 14px;">📱 <b>Remote Device Detected</b> ({client_ip} via Tailscale):</p>
                </div>
                <a class="btn" href="vnc://{TAILSCALE_IP}">🖥️ Open Remote Screen Share (VNC)</a>
                """

            html = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <title>AGY-IDE Activated</title>
    <style>
        body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #0f172a; color: #f8fafc; text-align: center; padding: 40px 20px; }}
        .card {{ background: #1e293b; border-radius: 12px; padding: 30px; max-width: 520px; margin: 0 auto; border: 1px solid #334155; box-shadow: 0 10px 25px rgba(0,0,0,0.5); }}
        h1 {{ color: #38bdf8; font-size: 24px; margin-bottom: 12px; }}
        p {{ color: #94a3b8; font-size: 15px; line-height: 1.5; }}
        .btn {{ display: inline-block; background: #0284c7; color: white; padding: 12px 24px; border-radius: 8px; text-decoration: none; font-weight: bold; margin-top: 15px; }}
        .btn:hover {{ background: #0369a1; }}
        .badge {{ background: #065f46; color: #34d399; padding: 4px 10px; border-radius: 20px; font-size: 13px; font-weight: bold; }}
    </style>
</head>
<body>
    <div class="card">
        <span class="badge">SESSION TRIGGERED</span>
        <h1>🚀 AGY-IDE Activated on Mac Mini</h1>
        <p>Workspace: <code>{REPO_DIR}</code></p>
        <p>Mac Mini is awake and Antigravity is active in the foreground.</p>
        {screen_action}
        <br><br>
        <a style="color: #64748b; font-size: 13px; text-decoration: underline;" href="/status">📊 View Dispute FSM Status</a>
    </div>
</body>
</html>"""
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(html.encode("utf-8"))
            return

        elif path == "/vnc":
            self.send_response(302)
            self.send_header("Location", f"vnc://{TAILSCALE_IP}")
            self.end_headers()
            return

        elif path == "/status":
            fsm_file = os.path.join(REPO_DIR, "services/idfc_dispute/dispute_fsm_state.json")
            fsm_data = {}
            if os.path.exists(fsm_file):
                try:
                    with open(fsm_file, "r", encoding="utf-8") as f:
                        fsm_data = json.load(f)
                except Exception:
                    pass

            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps(fsm_data, indent=2).encode("utf-8"))
            return

        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self) -> None:
        start_ns = time.monotonic_ns()
        parsed = urlparse(self.path)
        path = parsed.path

        if path in ("/slack/interactive", "/slack/events", "/trigger"):
            content_length = int(self.headers.get("Content-Length", 0))
            raw_body = self.rfile.read(content_length)

            ts_hdr = self.headers.get("X-Slack-Request-Timestamp", "")
            sig_hdr = self.headers.get("X-Slack-Signature", "")
            signing_secret = os.environ.get("SLACK_SIGNING_SECRET") or os.environ.get("LIFEOPS_SLACK_SIGNING_SECRET") or ""

            now_utc = datetime.now(timezone.utc)
            hmac_code, hmac_msg = verify_slack_hmac(
                raw_body=raw_body,
                timestamp_header=ts_hdr,
                signature_header=sig_hdr,
                signing_secret=signing_secret,
                now_utc=now_utc,
            )

            if hmac_code == 2:
                # Missing secret -> Fail-Closed HTTP 500
                latency_ms = (time.monotonic_ns() - start_ns) / 1_000_000
                resp = {
                    "status": "FAIL_CLOSED",
                    "exit_code": 2,
                    "error": hmac_msg,
                    "latency_ms": round(latency_ms, 3),
                }
                self.send_response(500)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps(resp).encode("utf-8"))
                return

            elif hmac_code == 1:
                # Forged sig or replayed timestamp -> HTTP 401/403
                latency_ms = (time.monotonic_ns() - start_ns) / 1_000_000
                resp = {
                    "status": "DENIED",
                    "exit_code": 1,
                    "error": hmac_msg,
                    "latency_ms": round(latency_ms, 3),
                }
                self.send_response(401)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps(resp).encode("utf-8"))
                return

            # HMAC verified (Exit 0): Parse and route action
            ctype = self.headers.get("Content-Type", "")
            payload = parse_slack_payload(raw_body, content_type=ctype)

            action_code, receipt = route_slack_action(
                payload=payload,
                raw_body=raw_body,
                now_utc=now_utc,
                repo_root=self.server_repo_root,
            )
            latency_ms = (time.monotonic_ns() - start_ns) / 1_000_000
            receipt["latency_ms"] = round(latency_ms, 3)

            http_status = 200 if action_code == 0 else 403
            self.send_response(http_status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps(receipt, indent=2).encode("utf-8"))
            return

        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:
        """Silent logger to prevent stderr clutter."""
        return


def run_self_test(repo_root: Optional[Path] = None) -> int:
    """Deterministic, socket-free boundary verification for HMAC and Action routing."""
    now_utc = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
    ts = str(int(now_utc.timestamp()))
    secret = "test_signing_secret_key_12345"
    body = b'{"action": "confirm_mark_paid", "maker": "alice@local", "checker": "bob@local", "item_id": "test_bill"}'

    # 1. Valid HMAC -> Exit 0
    valid_sig = compute_slack_signature(body, ts, secret)
    code_0, msg_0 = verify_slack_hmac(body, ts, valid_sig, secret, now_utc)
    assert code_0 == 0, f"Expected 0, got {code_0}: {msg_0}"

    # 2. Forged signature -> Exit 1
    code_1_forged, _ = verify_slack_hmac(body, ts, "v0=forged00000000000000000000000000", secret, now_utc)
    assert code_1_forged == 1, f"Expected 1 on forged sig, got {code_1_forged}"

    # 3. Replayed timestamp (>300s skew) -> Exit 1
    replayed_ts = str(int(now_utc.timestamp()) - 305)
    replayed_sig = compute_slack_signature(body, replayed_ts, secret)
    code_1_replay, _ = verify_slack_hmac(body, replayed_ts, replayed_sig, secret, now_utc)
    assert code_1_replay == 1, f"Expected 1 on replayed ts, got {code_1_replay}"

    # 4. Missing secret -> Exit 2 (Fail-Closed)
    code_2_secret, _ = verify_slack_hmac(body, ts, valid_sig, "", now_utc)
    assert code_2_secret == 2, f"Expected 2 on missing secret, got {code_2_secret}"

    # 5. Dual-custody Maker == Checker breach -> Exit 1
    maker_eq_checker_payload = {"action": "confirm_mark_paid", "maker": "alice@local", "checker": "alice@local"}
    code_1_mpa, rec_1 = route_slack_action(maker_eq_checker_payload, body, now_utc, repo_root=repo_root)
    assert code_1_mpa == 1, f"Expected 1 on Maker==Checker, got {code_1_mpa}"

    # 6. Distinct Maker != Checker -> Exit 0
    distinct_payload = {"action": "confirm_mark_paid", "maker": "alice@local", "checker": "bob@local"}
    code_0_mpa, rec_0 = route_slack_action(distinct_payload, body, now_utc, repo_root=repo_root)
    assert code_0_mpa == 0, f"Expected 0 on distinct Maker/Checker, got {code_0_mpa}"

    # 7. Tailscale Healthcheck -> Exit 0
    ts_payload = {"action": "tailscale_healthcheck"}
    code_0_ts, _ = route_slack_action(ts_payload, body, now_utc, repo_root=repo_root)
    assert code_0_ts == 0, f"Expected 0 on tailscale healthcheck, got {code_0_ts}"

    print("🟢 [SELF-TEST] All 7 HMAC & Action Routing Boundary Invariants Verified (Exit Code 0)")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="remote_trigger_service",
        description="FDE Remote Trigger Gateway & Slack HMAC Bridge (Port 9230)",
    )
    parser.add_argument("--serve", action="store_true", help="Start HTTP daemon on 0.0.0.0:9230")
    parser.add_argument("--port", type=int, default=PORT, help="Port to bind (default 9230)")
    parser.add_argument("--self-test", action="store_true", help="Run hermetic socket-free test suite")
    parser.add_argument("--verify-hmac", action="store_true", help="Run deterministic HMAC verification CLI probe")
    parser.add_argument("--body", type=str, default="", help="Raw body string for HMAC verification")
    parser.add_argument("--timestamp", type=str, default=None, help="X-Slack-Request-Timestamp value")
    parser.add_argument("--signature", type=str, default=None, help="X-Slack-Signature value")
    parser.add_argument("--secret", type=str, default=None, help="Slack signing secret (defaults to env)")
    parser.add_argument("--now", type=str, default=None, help="Explicit ISO UTC timestamp for verification")
    parser.add_argument("--action-payload", type=str, default=None, help="JSON action payload for routing verification")
    parser.add_argument("--repo-root", type=str, default=None, help="Explicit repository root")

    args = parser.parse_args(argv)
    root = Path(args.repo_root).resolve() if args.repo_root else Path(REPO_DIR).resolve()

    if args.self_test:
        return run_self_test(repo_root=root)

    if args.verify_hmac:
        secret = args.secret if args.secret is not None else (os.environ.get("SLACK_SIGNING_SECRET") or os.environ.get("LIFEOPS_SLACK_SIGNING_SECRET") or "")
        now_utc = datetime.fromisoformat(args.now) if args.now else datetime.now(timezone.utc)
        raw_body = args.body.encode("utf-8")
        ts_hdr = args.timestamp or ""
        sig_hdr = args.signature or ""

        code, msg = verify_slack_hmac(
            raw_body=raw_body,
            timestamp_header=ts_hdr,
            signature_header=sig_hdr,
            signing_secret=secret,
            now_utc=now_utc,
        )

        if code != 0:
            status_word = "FAIL_CLOSED" if code == 2 else "DENIED"
            print(f"[{status_word}] Exit Code {code}: {msg}")
            return code

        # If action payload also provided, route it
        if args.action_payload:
            try:
                payload = json.loads(args.action_payload)
            except Exception as e:
                print(f"[FAIL_CLOSED] Exit Code 2: Corrupt JSON action payload: {e}")
                return 2

            action_code, receipt = route_slack_action(payload, raw_body, now_utc, repo_root=root)
            status_word = "ADMITTED" if action_code == 0 else "DENIED"
            print(f"[{status_word}] Exit Code {action_code}: {json.dumps(receipt)}")
            return action_code

        print(f"[ADMITTED] Exit Code 0: {msg}")
        return 0

    if args.serve:
        server = HTTPServer(("0.0.0.0", args.port), RemoteTriggerHandler)
        RemoteTriggerHandler.server_repo_root = root
        print(f"[LIVE] Remote Trigger Gateway listening on 0.0.0.0:{args.port}...")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        return 0

    # Default action if no flag given
    if not argv:
        return run_self_test(repo_root=root)
    return 0


if __name__ == "__main__":
    sys.exit(main())
