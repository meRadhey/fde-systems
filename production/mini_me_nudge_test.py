"""Hermetic unit tests for production.mini_me_nudge."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

from production.mini_me_nudge import check_and_nudge_pending


def test_missing_handoff_returns_zero(tmp_path: Path) -> None:
    sent: list[str] = []
    rc = check_and_nudge_pending(
        tmp_path / "missing_handoff.json",
        now_utc=datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc),
        sender=sent.append,
    )
    assert rc == 0
    assert sent == []


def test_empty_pending_next_steps_returns_zero(tmp_path: Path) -> None:
    handoff = tmp_path / "handoff.json"
    handoff.write_text(
        json.dumps(
            {
                "timestamp_iso": "2026-12-08T00:00:00+00:00",
                "pending_next_steps": [],
            }
        ),
        encoding="utf-8",
    )
    sent: list[str] = []
    rc = check_and_nudge_pending(
        handoff,
        now_utc=datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc),
        sender=sent.append,
    )
    assert rc == 0
    assert sent == []


def test_fresh_handoff_returns_zero_without_nudge(tmp_path: Path) -> None:
    now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    handoff = tmp_path / "handoff.json"
    handoff.write_text(
        json.dumps(
            {
                "timestamp_iso": (now - timedelta(hours=23, minutes=59)).isoformat(),
                "pending_next_steps": ["Step 1"],
            }
        ),
        encoding="utf-8",
    )
    sent: list[str] = []
    rc = check_and_nudge_pending(handoff, now_utc=now, stale_hours=24, sender=sent.append)
    assert rc == 0
    assert sent == []


def test_stale_handoff_timestamp_iso_nudges_top_3_one_line(tmp_path: Path) -> None:
    now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    handoff = tmp_path / "handoff.json"
    handoff.write_text(
        json.dumps(
            {
                "timestamp_iso": (now - timedelta(hours=25)).isoformat(),
                "pending_next_steps": [
                    "Run presubmit\ncheck",
                    "Deploy canary",
                    "Verify slack alert",
                    "Fourth ignored task",
                ],
            }
        ),
        encoding="utf-8",
    )
    sent: list[str] = []
    rc = check_and_nudge_pending(handoff, now_utc=now, stale_hours=24, sender=sent.append)
    assert rc == 0
    assert len(sent) == 1
    msg = sent[0]
    assert "\n" not in msg
    assert "Run presubmit check" in msg
    assert "Deploy canary" in msg
    assert "Verify slack alert" in msg
    assert "Fourth ignored task" not in msg


def test_stale_handoff_updated_at_utc_boundary_24h(tmp_path: Path) -> None:
    now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    handoff = tmp_path / "handoff.json"
    handoff.write_text(
        json.dumps(
            {
                "updated_at_utc": (now - timedelta(hours=24)).isoformat().replace("+00:00", "Z"),
                "pending_next_steps": ["Resume stream master"],
            }
        ),
        encoding="utf-8",
    )
    sent: list[str] = []
    rc = check_and_nudge_pending(handoff, now_utc=now, stale_hours=24, sender=sent.append)
    assert rc == 0
    assert len(sent) == 1
    assert "Resume stream master" in sent[0]


def test_invalid_json_or_missing_timestamp_returns_one(tmp_path: Path) -> None:
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not-json", encoding="utf-8")
    assert check_and_nudge_pending(bad_json) == 1

    no_ts = tmp_path / "no_ts.json"
    no_ts.write_text(json.dumps({"pending_next_steps": ["Task A"]}), encoding="utf-8")
    assert check_and_nudge_pending(no_ts) == 1

    bad_ts = tmp_path / "bad_ts.json"
    bad_ts.write_text(
        json.dumps({"timestamp_iso": "not-a-timestamp", "pending_next_steps": ["Task A"]}),
        encoding="utf-8",
    )
    assert check_and_nudge_pending(bad_ts) == 1


def test_sender_exception_or_false_returns_one(tmp_path: Path) -> None:
    now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    handoff = tmp_path / "handoff.json"
    handoff.write_text(
        json.dumps(
            {
                "timestamp_iso": (now - timedelta(hours=30)).isoformat(),
                "pending_next_steps": ["Task A"],
            }
        ),
        encoding="utf-8",
    )

    def _boom(_msg: str) -> bool:
        raise RuntimeError("slack down")

    assert check_and_nudge_pending(handoff, now_utc=now, sender=_boom) == 1
    assert check_and_nudge_pending(handoff, now_utc=now, sender=lambda _m: False) == 1


def test_default_sender_routes_to_life_ops_notifier(tmp_path: Path) -> None:
    now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    handoff = tmp_path / "handoff.json"
    handoff.write_text(
        json.dumps(
            {
                "timestamp_iso": (now - timedelta(hours=26)).isoformat(),
                "pending_next_steps": ["Check canary", "Close CL"],
            }
        ),
        encoding="utf-8",
    )

    with (
        patch(
            "services.life_ops.life_ops_notifier.get_lifeops_credentials",
            return_value=("test-token", "#life-ops", "U_TULI"),
        ),
        patch(
            "services.life_ops.life_ops_notifier.LifeOpsNotifier.send_tuli_self_dm_failover",
            return_value=True,
        ) as mock_dm,
    ):
        rc = check_and_nudge_pending(handoff, now_utc=now)

    assert rc == 0
    assert mock_dm.call_count == 1
    kwargs = mock_dm.call_args.kwargs
    msg = kwargs["message"] if "message" in kwargs else mock_dm.call_args.args[1]
    assert "\n" not in msg
    assert "Check canary" in msg
    assert "Close CL" in msg
