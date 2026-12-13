#!/usr/bin/env python3
# Copyright 2026 Google FDE Systems Authors. All rights reserved.
"""services/vqlake/zoho_invoice_engine.py
Autonomous Zoho Draft Invoice Engine + 4-Button Slack HELD Alert Builder.
"""

from __future__ import annotations

import time

from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import urllib.error
import urllib.request
from base.keychain_vault import get_secret
from base.trace import traced
from services.vqlake.circuit_breaker import OutboundCircuitBreaker, CircuitOpenError, slack_circuit_breaker, zoho_circuit_breaker
from typing import Any, Callable, Dict, List, Optional

from services.vqlake.models import WhatsAppOrderRecord
from services.vqlake.pincode_resolver import PincodeResolver
from services.vqlake.sku_resolver import DEFAULT_ZOHO_CATALOG_PATH, SKUResolver
from services.vqlake.ssot_store import SSOTStore

logger = logging.getLogger("vqlake.zoho_invoice_engine")

DEFAULT_ORG_ID = "60080222917"
DEFAULT_ZOHO_API_BASE = "https://www.zohoapis.in/books/v3"
DEFAULT_CHANNEL = "C0AD21EQZQB"
DEFAULT_HELD_STATE_PATH = Path.home() / ".vqlake" / "zoho_held_notified.json"
MAX_RETRIES = 2
_ZOHO_CONFIG_REL_PATHS: tuple[str, ...] = (".agents/zoho_config.json", ".citc/zoho_config.json")


def _paisa_to_rupee_str(paisa: int) -> str:
    """Converts integer paisa to exact 2-decimal rupee string without float math."""
    return str((Decimal(paisa) / Decimal(100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def strip_pincode_from_address(address: str, pincode: str) -> str:
    """Removes embedded 6-digit pincode and trailing separators from street address."""
    raw = (address or "").strip()
    pin = (pincode or "").strip()
    if not raw or not pin:
        return raw

    if len(pin) == 6 and pin.isdigit():
        pin_pattern = rf"{re.escape(pin[:3])}[\s\-]?{re.escape(pin[3:])}"
    else:
        pin_pattern = re.escape(pin)

    cleaned = re.sub(
        rf"(?i)(?:\b(?:pin\s*code|pincode|pin)\s*[:\-]?\s*)?\b{pin_pattern}\b",
        "",
        raw,
    )
    cleaned = re.sub(r"\(\s*\)", "", cleaned)
    cleaned = re.sub(r"\s*,\s*,+", ", ", cleaned)
    cleaned = re.sub(r"\s+-\s+-+", " - ", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    return cleaned.strip(" ,-\t\n\r")


def format_attention_with_phone(existing_attention: str, phone: str) -> str:
    """Preserves existing attention if non-empty ('<name> | Ph: <phone>'), else 'Ph: <phone>'."""
    att = (existing_attention or "").strip()
    ph = (phone or "").strip()
    if not ph:
        return att
    if not att:
        return f"Ph: {ph}"
    if ph in att:
        return f"Ph: {ph}" if att == ph else att
    return f"{att} | Ph: {ph}"


def build_canonical_zoho_address(
    address: str,
    pincode: str,
    state: str,
    phone: str,
    street2: str = "",
    city: str = "",
    existing_attention: str = "",
) -> Dict[str, str]:
    """Builds canonical Zoho Books billing/shipping address payload."""
    pin_clean = (pincode or "").strip()
    phone_clean = (phone or "").strip()
    return {
        "attention": format_attention_with_phone(existing_attention, phone_clean),
        "address": strip_pincode_from_address(address, pin_clean),
        "street2": strip_pincode_from_address(street2, pin_clean),
        "city": (city or "").strip(),
        "state": (state or "").strip(),
        "zip": pin_clean,
        "country": "India",
        "phone": phone_clean,
    }


def build_canonical_zoho_contact_payload(
    customer_name: str = "",
    phone: str = "",
    address: str = "",
    pincode: str = "",
    state: str = "",
    email: Optional[str] = None,
    street2: str = "",
    city: str = "",
    existing_attention: str = "",
    place_of_contact: str = "",
    contact_name: str = "",
) -> Dict[str, Any]:
    """Builds canonical Zoho Books POST /contacts payload."""
    name_clean = (customer_name or contact_name or "").strip()
    phone_clean = (phone or "").strip()
    pin_clean = (pincode or "").strip()
    state_clean = (state or "").strip()
    if not state_clean and (pin_clean or address):
        resolved_state = str(
            PincodeResolver.resolve(pincode=pin_clean or None, text=address or None).get("state") or ""
        ).strip()
        if resolved_state and resolved_state != "Unknown":
            state_clean = resolved_state
    resolved_place = (place_of_contact or state_clean).strip()

    billing_address = build_canonical_zoho_address(
        address=address,
        pincode=pin_clean,
        state=state_clean,
        phone=phone_clean,
        street2=street2,
        city=city,
        existing_attention=existing_attention,
    )
    return {
        "contact_name": name_clean,
        "contact_type": "customer",
        "customer_sub_type": "individual",
        "gst_treatment": "consumer",
        "place_of_contact": resolved_place,
        "billing_address": billing_address,
        "shipping_address": dict(billing_address),
        "contact_persons": [
            {
                "first_name": name_clean,
                "phone": phone_clean,
                "mobile": phone_clean,
                "email": (email or "").strip(),
                "is_primary_contact": True,
            }
        ],
    }


def _default_slack_thread_poster(
    channel: str,
    thread_ts: str,
    text: str,
    blocks: Optional[List[Dict[str, Any]]] = None,
) -> bool:
    token = (
        os.environ.get("RANCHO_SLACK_BOT_TOKEN")
        or os.environ.get("SLACK_BOT_TOKEN")
        or os.environ.get("META_SCUBA_SLACK_BOT_TOKEN")
        or ""
    )
    if not token or not thread_ts:
        return False
    payload: Dict[str, Any] = {
        "channel": channel,
        "thread_ts": thread_ts,
        "text": text,
    }
    if blocks:
        payload["blocks"] = blocks
    req = urllib.request.Request(
        "https://slack.com/api/chat.postMessage",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
        },
    )
    try:
        def _send() -> bool:
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                res = json.loads(resp.read().decode("utf-8"))
                return bool(res.get("ok"))

        return slack_circuit_breaker.execute(_send)
    except Exception as exc:
        logger.warning("Slack thread post failed: %s", exc)
        return False


def _find_repo_root(start_path: Optional[Path] = None) -> Path:
    curr = (start_path or Path(__file__)).resolve()
    for parent in [curr] + list(curr.parents):
        if (parent / ".citc").is_dir() or (parent / "WORKSPACE").is_file() or (parent / ".git").is_dir():
            return parent
    return curr


def _default_secret_getter(key_name: str) -> str:
    """Reads secret from env in pytest or macOS Keychain -> env in production."""
    if os.getenv("PYTEST_CURRENT_TEST"):
        return os.environ.get(key_name, "").strip()
    return get_secret(key_name).strip()


def _load_repo_zoho_config(repo_root: Optional[Path] = None) -> Dict[str, Any]:
    """Loads optional Zoho Books config from .agents/zoho_config.json or .citc/zoho_config.json."""
    root = Path(repo_root).resolve() if repo_root else _find_repo_root()
    for rel in _ZOHO_CONFIG_REL_PATHS:
        cfg_path = root / rel
        if not cfg_path.is_file():
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"Invalid Zoho config at {cfg_path}: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError(f"Invalid Zoho config at {cfg_path}: expected JSON object")
        return data
    return {}


def load_zoho_runtime_config(
    *,
    repo_root: Optional[Path] = None,
    organization_id: Optional[str] = None,
    access_token: Optional[str] = None,
    api_base: Optional[str] = None,
    secret_getter: Optional[Callable[[str], str]] = None,
) -> Dict[str, str]:
    """Resolves Zoho Books organization_id, api_base, and access_token; fails closed if missing."""
    root = Path(repo_root).resolve() if repo_root else _find_repo_root()
    get_kc = secret_getter or _default_secret_getter
    zoho_cfg = _load_repo_zoho_config(root)

    resolved_org_id = (organization_id or "").strip()
    if not resolved_org_id:
        for cfg_key in ("organization_id", "zoho_organization_id", "org_id"):
            val = zoho_cfg.get(cfg_key)
            if isinstance(val, str) and val.strip():
                resolved_org_id = val.strip()
                break
    if not resolved_org_id:
        for env_key in ("ZOHO_ORGANIZATION_ID", "ZOHO_ORG_ID"):
            val = os.environ.get(env_key, "").strip()
            if val:
                resolved_org_id = val
                break
    if not resolved_org_id:
        for kc_key in ("ZOHO_ORGANIZATION_ID", "ZOHO_ORG_ID"):
            val = get_kc(kc_key).strip()
            if val:
                resolved_org_id = val
                break
    if not resolved_org_id:
        raise ValueError(
            "Missing Zoho organization_id in .agents/zoho_config.json, .citc/zoho_config.json, env, or macOS Keychain"
        )

    resolved_api_base = str(
        api_base
        or zoho_cfg.get("api_base")
        or os.environ.get("ZOHO_API_BASE")
        or get_kc("ZOHO_API_BASE")
        or DEFAULT_ZOHO_API_BASE
    ).strip().rstrip("/")
    if not resolved_api_base.startswith("https://"):
        raise ValueError(f"Invalid Zoho API base (must be https://): {resolved_api_base!r}")

    resolved_token = (access_token or "").strip()
    if not resolved_token:
        for env_key in ("ZOHO_ACCESS_TOKEN", "ZOHO_OAUTH_TOKEN"):
            val = os.environ.get(env_key, "").strip()
            if val:
                resolved_token = val
                break
    if not resolved_token:
        for kc_key in ("ZOHO_ACCESS_TOKEN", "ZOHO_OAUTH_TOKEN"):
            val = get_kc(kc_key).strip()
            if val:
                resolved_token = val
                break
    if not resolved_token:
        raise ValueError("Missing Zoho access token in env or macOS Keychain for live execution")

    return {
        "organization_id": resolved_org_id,
        "api_base": resolved_api_base,
        "access_token": resolved_token,
    }


def _default_zoho_token_refresher() -> str:
    """Refreshes Zoho OAuth access token via Keychain/GCP Secret Manager and updates Keychain."""
    import subprocess
    import urllib.parse

    def _get_secret(name: str) -> str:
        for svc in (name, f"vqlake_{name}"):
            proc = subprocess.run(
                ["security", "find-generic-password", "-s", svc, "-w"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip()
        proc = subprocess.run(
            ["gcloud", "secrets", "versions", "access", "latest", "--secret", name, "--project=gen-lang-client-0538492463"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
        raise RuntimeError(f"Missing Zoho OAuth secret: {name}")

    client_id = _get_secret("vq-zoho-client-id")
    client_secret = _get_secret("vq-zoho-client-secret")
    refresh_token = _get_secret("vq-zoho-refresh-token")
    form = urllib.parse.urlencode(
        {
            "refresh_token": refresh_token,
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "refresh_token",
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        "https://accounts.zoho.in/oauth/v2/token",
        data=form,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15.0) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    new_token = str(data.get("access_token") or "").strip()
    if not new_token:
        raise RuntimeError(f"Zoho OAuth refresh returned no access_token: {data}")
    for kc_svc in ("vqlake_zoho_access_token", "ZOHO_ACCESS_TOKEN"):
        subprocess.run(
            ["security", "add-generic-password", "-U", "-a", "vqlake", "-s", kc_svc, "-w", new_token],
            capture_output=True,
            text=True,
            timeout=5,
        )
    return new_token


def _build_live_zoho_creator(
    *,
    api_base: str,
    organization_id: str,
    access_token: str,
    token_refresher: Optional[Callable[[], str]] = None,
) -> Callable[[Dict[str, Any]], Dict[str, Any]]:
    """Builds a circuit-breaker + MAX_RETRIES=2 guarded Zoho Books POST /invoices creator."""
    if not (organization_id or "").strip():
        raise ValueError("organization_id must be non-empty for live Zoho creator")
    if not (access_token or "").strip():
        raise ValueError("access_token must be non-empty for live Zoho creator")
    clean_base = api_base.strip().rstrip("/")
    if not clean_base.startswith("https://"):
        raise ValueError(f"Invalid Zoho API base: {api_base!r}")

    def _create(payload: Dict[str, Any]) -> Dict[str, Any]:
        url = f"{clean_base}/invoices?organization_id={organization_id}"
        body = json.dumps(payload).encode("utf-8")
        headers = {
            "Authorization": f"Zoho-oauthtoken {access_token}",
            "Content-Type": "application/json; charset=utf-8",
        }
        refreshed_once = False
        last_exc: Optional[Exception] = None
        for attempt in range(MAX_RETRIES + 1):
            try:
                def _send() -> Dict[str, Any]:
                    nonlocal refreshed_once
                    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
                    try:
                        with urllib.request.urlopen(req, timeout=15.0) as resp:
                            data = json.loads(resp.read().decode("utf-8"))
                            inv = data.get("invoice") if isinstance(data.get("invoice"), dict) else data
                            return dict(inv)
                    except urllib.error.HTTPError as exc:
                        if exc.code == 401 and token_refresher is not None and not refreshed_once:
                            refreshed_once = True
                            new_token = token_refresher().strip()
                            if not new_token:
                                raise RuntimeError("token_refresher returned empty token") from exc
                            headers["Authorization"] = f"Zoho-oauthtoken {new_token}"
                            retry_req = urllib.request.Request(url, data=body, headers=headers, method="POST")
                            with urllib.request.urlopen(retry_req, timeout=15.0) as resp:
                                data = json.loads(resp.read().decode("utf-8"))
                                inv = data.get("invoice") if isinstance(data.get("invoice"), dict) else data
                                return dict(inv)
                        raise

                return zoho_circuit_breaker.execute(_send)
            except (urllib.error.URLError, TimeoutError, ValueError) as exc:
                last_exc = exc
                if attempt >= MAX_RETRIES:
                    raise
        raise RuntimeError(f"Zoho invoice creation failed after {MAX_RETRIES + 1} attempts: {last_exc}")

    return _create


def build_live_zoho_invoice_engine(
    store: SSOTStore,
    *,
    repo_root: Optional[Path] = None,
    catalog_path: Optional[Path] = None,
    organization_id: Optional[str] = None,
    access_token: Optional[str] = None,
    api_base: Optional[str] = None,
    secret_getter: Optional[Callable[[str], str]] = None,
    slack_thread_poster: Optional[Callable[..., bool]] = None,
    held_state_path: Optional[Path] = None,
) -> "ZohoInvoiceEngine":
    """Instantiates ZohoInvoiceEngine with a verified live Zoho creator (never None)."""
    cfg = load_zoho_runtime_config(
        repo_root=repo_root,
        organization_id=organization_id,
        access_token=access_token,
        api_base=api_base,
        secret_getter=secret_getter,
    )
    creator = _build_live_zoho_creator(
        api_base=cfg["api_base"],
        organization_id=cfg["organization_id"],
        access_token=cfg["access_token"],
    )
    return ZohoInvoiceEngine(
        store=store,
        catalog_path=catalog_path,
        zoho_invoice_creator=creator,
        slack_thread_poster=slack_thread_poster,
        organization_id=cfg["organization_id"],
        held_state_path=held_state_path,
    )


class ZohoInvoiceEngine:
    """Resolves SKUs against Zoho catalog, creates Draft Invoices, or posts 4-button HELD alerts."""

    def __init__(
        self,
        store: SSOTStore,
        catalog_path: Optional[Path] = None,
        zoho_invoice_creator: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
        slack_thread_poster: Optional[Callable[..., bool]] = None,
        organization_id: str = DEFAULT_ORG_ID,
        held_state_path: Optional[Path] = None,
        invoice_number_provider: Optional[Callable[[], str]] = None,
    ) -> None:
        self.store = store
        self.catalog_path = catalog_path or DEFAULT_ZOHO_CATALOG_PATH
        self.zoho_invoice_creator = zoho_invoice_creator
        self.slack_thread_poster = slack_thread_poster or _default_slack_thread_poster
        self.organization_id = organization_id
        self.held_state_path = (
            Path(held_state_path) if held_state_path is not None else DEFAULT_HELD_STATE_PATH
        )
        self._held_notified: Dict[str, str] = self._load_held_state()
        self.invoice_number_provider = invoice_number_provider

    def _load_held_state(self) -> Dict[str, str]:
        """Loads persisted HELD Slack notification keys from disk."""
        if not self.held_state_path.exists():
            return {}
        try:
            raw = self.held_state_path.read_text(encoding="utf-8").strip()
            if not raw:
                return {}
            data = json.loads(raw)
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items()}
            if isinstance(data, list):
                return {str(k): "" for k in data}
        except Exception as exc:
            logger.warning("Failed to load HELD state from %s: %s", self.held_state_path, exc)
        return {}

    def _save_held_state(self) -> None:
        """Atomically persists HELD Slack notification keys to disk."""
        self.held_state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: Optional[Path] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(self.held_state_path.parent),
                prefix=".zoho_held_",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp_path = Path(tmp.name)
                json.dump(self._held_notified, tmp, indent=2, sort_keys=True)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_path, self.held_state_path)
        except Exception as exc:
            logger.warning("Failed to persist HELD state to %s: %s", self.held_state_path, exc)
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    def _post_held_once(
        self,
        channel: str,
        thread_ts: Optional[str],
        text: str,
        held_key: str,
        blocks: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        """Posts a HELD Slack thread alert at most once per (order_id, reason_key)."""
        if not thread_ts or held_key in self._held_notified:
            return
        if blocks is not None:
            posted = self.slack_thread_poster(channel, thread_ts, text, blocks=blocks)
        else:
            posted = self.slack_thread_poster(channel, thread_ts, text)
        if posted is not False:
            self._held_notified[held_key] = datetime.now(timezone.utc).isoformat()
            self._save_held_state()

    @staticmethod
    def build_held_blocks(order_id: str, unmapped_items: List[str]) -> List[Dict[str, Any]]:
        """Builds interactive Slack Block Kit payload with 4 exact operator actions."""
        items_str = ", ".join(f"`{it}`" for it in unmapped_items)
        return [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        f":warning: *Zoho HELD — {order_id}*\n"
                        f"[NEED] Unmapped item(s): {items_str} Zoho catalog mein nahi mila."
                    ),
                },
            },
            {
                "type": "actions",
                "block_id": f"held_actions_{order_id}",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "a) Add new Item by bot"},
                        "style": "primary",
                        "action_id": "held_bot_add_item",
                        "value": json.dumps({"order_id": order_id, "items": unmapped_items}),
                    },
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "b) manual add"},
                        "action_id": "held_manual_add_item",
                        "value": json.dumps({"order_id": order_id, "items": unmapped_items}),
                    },
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "c) open a pop-up to insert the item by Operator"},
                        "action_id": "held_open_modal",
                        "value": json.dumps({"order_id": order_id, "items": unmapped_items}),
                    },
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "d) Discard Invoice"},
                        "style": "danger",
                        "action_id": "held_discard_invoice",
                        "value": order_id,
                    },
                ],
            },
        ]

    @classmethod
    def build_zoho_invoice_payload(
        cls,
        order: WhatsAppOrderRecord,
        catalog_path: Optional[Path] = None,
        organization_id: str = DEFAULT_ORG_ID,
        store: Optional[Any] = None,
    ) -> tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
        """Builds a 1:1 Zoho Books POST /invoices payload or returns fail-closed hold diagnostics."""
        if not order.line_items:
            return None, {"status": "SKIPPED", "exit_code": 1, "reason": "no_line_items"}

        cat_file = catalog_path or DEFAULT_ZOHO_CATALOG_PATH
        resolved_lines: List[Dict[str, Any]] = []
        unmapped: List[str] = []

        for li in order.line_items:
            item_id, canonical = SKUResolver.resolve_zoho_item(
                li.name, catalog_path=cat_file, store=store
            )
            if not item_id:
                unmapped.append(li.name)
            else:
                resolved_lines.append({
                    "item_id": item_id,
                    "name": canonical,
                    "description": "",
                    "quantity": li.quantity,
                    "rate": _paisa_to_rupee_str(li.rate_paisa),
                })

        if unmapped:
            return None, {
                "status": "HELD",
                "exit_code": 1,
                "order_id": order.order_id,
                "unmapped_items": unmapped,
            }

        pin_info = PincodeResolver.resolve(pincode=order.pincode, text=order.address)
        resolved_pin = str(pin_info.get("pincode") or "").strip()
        resolved_state = str(pin_info.get("state") or "").strip()
        resolved_state_code = str(pin_info.get("state_code") or "").strip()
        missing_fields = []
        if not (order.address or "").strip():
            missing_fields.append("address")
        if not (order.phone or "").strip():
            missing_fields.append("phone")
        if not resolved_pin:
            missing_fields.append("pincode")

        if missing_fields:
            return None, {
                "status": "HELD",
                "exit_code": 1,
                "order_id": order.order_id,
                "missing_fields": missing_fields,
            }

        billing_addr = build_canonical_zoho_address(
            address=order.address,
            pincode=resolved_pin,
            state=resolved_state,
            phone=order.phone,
        )
        contact_payload = build_canonical_zoho_contact_payload(
            customer_name=order.customer_name,
            phone=order.phone,
            address=order.address,
            pincode=resolved_pin,
            state=resolved_state,
            email=order.email,
        )
        note_parts = []
        partner = getattr(order, "courier_partner", "UNKNOWN")
        if partner and partner != "UNKNOWN":
            note_parts.append(f"Courier: {partner}")
        elif order.courier_type:
            note_parts.append(f"Courier: {order.courier_type}")
        if getattr(order, "landmark", None):
            note_parts.append(f"Landmark: {order.landmark}")
        if getattr(order, "delivery_instructions", None):
            note_parts.append(f"Instructions: {order.delivery_instructions}")

        payload: Dict[str, Any] = {
            "endpoint": f"https://www.zohoapis.in/books/v3/invoices?organization_id={organization_id}",
            "contact_endpoint": f"https://www.zohoapis.in/books/v3/contacts?organization_id={organization_id}",
            "organization_id": organization_id,
            "order_id": order.order_id,
            "customer_name": order.customer_name,
            "phone": order.phone,
            "email": order.email,
            "address": order.address,
            "pincode": resolved_pin,
            "place_of_supply": resolved_state_code,
            "tax_type": pin_info.get("tax_type", "IGST"),
            "courier_partner": partner,
            "billing_address": billing_addr,
            "shipping_address": dict(billing_addr),
            "contact_payload": contact_payload,
            "line_items": resolved_lines,
            "shipping_charge": _paisa_to_rupee_str(order.courier_amount_paisa),
            "is_inclusive_tax": True,
            "allow_partial_payments": True,
            "reference_number": order.order_id,
        }
        if order.discount_amount_paisa > 0:
            payload["discount"] = _paisa_to_rupee_str(order.discount_amount_paisa)
        prev_pending = getattr(order, "previous_pending_paisa", 0)
        if prev_pending > 0:
            payload["adjustment"] = _paisa_to_rupee_str(prev_pending)
            payload["adjustment_description"] = "Previous Pending Balance"
        if note_parts:
            payload["notes"] = " | ".join(note_parts)

        return payload, {"status": "READY", "exit_code": 0}

    @traced("vqlake.zoho_invoice_engine.process_order")
    def process_order(self, order: WhatsAppOrderRecord) -> Dict[str, Any]:
        """Processes a POSTED_SLACK order: resolves SKUs, creates Draft Invoice, or posts HELD."""
        t0 = time.monotonic_ns()
        payload, meta = self.build_zoho_invoice_payload(
            order,
            catalog_path=self.catalog_path,
            organization_id=self.organization_id,
            store=self.store,
        )
        if payload is None:
            channel = order.slack_channel or DEFAULT_CHANNEL
            if meta.get("unmapped_items"):
                unmapped = meta["unmapped_items"]
                blocks = self.build_held_blocks(order.order_id, unmapped)
                text = f":warning: Zoho HELD — {order.order_id}. Unmapped item(s): {', '.join(unmapped)}"
                held_key = f"{order.order_id}:unmapped:{','.join(sorted(unmapped))}"
                self._post_held_once(channel, order.slack_ts, text, held_key, blocks=blocks)
                self.store.update_order_status(order.order_id, status="HELD", sync_outbox="HELD")
                self.store.enqueue_sync_outbox(
                    order_id=order.order_id,
                    target_system="ZOHO_BOOKS",
                    payload_json=json.dumps(meta),
                    status="HELD",
                )
                return meta
            if meta.get("missing_fields"):
                missing_fields = meta["missing_fields"]
                text = f":warning: Zoho HELD — {order.order_id}. Missing required field(s): {', '.join(missing_fields)}"
                held_key = f"{order.order_id}:missing:{','.join(sorted(missing_fields))}"
                self._post_held_once(channel, order.slack_ts, text, held_key)
                self.store.update_order_status(order.order_id, status="HELD", sync_outbox="HELD")
                self.store.enqueue_sync_outbox(
                    order_id=order.order_id,
                    target_system="ZOHO_BOOKS",
                    payload_json=json.dumps(meta),
                    status="HELD",
                )
                return meta
            return meta

        if not self.zoho_invoice_creator:
            return {"status": "SKIPPED", "exit_code": 0, "reason": "no_zoho_creator_configured", "zoho_payload": payload}

        channel = order.slack_channel or DEFAULT_CHANNEL
        outbox_id = self.store.enqueue_sync_outbox(
            order_id=order.order_id,
            target_system="ZOHO_BOOKS",
            payload_json=json.dumps(payload),
            status="PENDING",
        )
        if self.invoice_number_provider is not None and not str(payload.get("invoice_number") or "").strip():
            try:
                assigned_num = str(self.invoice_number_provider() or "").strip()
            except Exception as exc:
                self.store.update_sync_outbox_status(outbox_id, status="FAILED", error_message=str(exc), increment_retry=True)
                return {"status": "FAILED", "exit_code": 1, "order_id": order.order_id, "error": str(exc)}
            if not assigned_num:
                self.store.update_sync_outbox_status(outbox_id, status="FAILED", error_message="empty_invoice_number", increment_retry=True)
                return {"status": "FAILED", "exit_code": 1, "order_id": order.order_id, "error": "empty_invoice_number"}
            payload["invoice_number"] = assigned_num
        try:
            inv = self.zoho_invoice_creator(payload)
        except Exception as exc:
            self.store.update_sync_outbox_status(outbox_id, status="FAILED", error_message=str(exc), increment_retry=True)
            return {"status": "FAILED", "exit_code": 1, "order_id": order.order_id, "error": str(exc)}

        inv_id = str(inv.get("invoice_id") or "")
        inv_num = str(inv.get("invoice_number") or "")

        if not inv_id or not inv_num:
            self.store.update_sync_outbox_status(outbox_id, status="FAILED", error_message="empty_zoho_response", increment_retry=True)
            return {"status": "FAILED", "exit_code": 1, "order_id": order.order_id, "error": "empty_zoho_response"}

        self.store.update_sync_outbox_status(outbox_id, status="SYNCED")
        self.store.update_order_status(
            order.order_id,
            status="INVOICE_BUILT",
            zoho_invoice_id=inv_id,
            zoho_invoice_number=inv_num,
            sync_outbox="SYNCED",
        )

        if order.slack_ts:
            msg = f":white_check_mark: *Draft Invoice Created:* `{inv_num}` (Zoho ID: `{inv_id}`)"
            self.slack_thread_poster(channel, order.slack_ts, msg)

        return {
            "status": "INVOICE_BUILT",
            "exit_code": 0,
            "order_id": order.order_id,
            "invoice_id": inv_id,
            "invoice_number": inv_num,
            "zoho_payload": payload,
        }

    def process_backlog(self, limit: int = 50) -> List[Dict[str, Any]]:
        """Processes all POSTED_SLACK and HELD backlog orders."""
        posted = self.store.list_orders(status="POSTED_SLACK", limit=limit)
        held = self.store.list_orders(status="HELD", limit=limit)
        all_orders = (posted + held)[:limit]
        return [self.process_order(o) for o in all_orders]
