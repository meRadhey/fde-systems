"""Hermetic unit tests for production.subagent_schema_gate."""

from production.subagent_schema_gate import validate_and_heal_step


def test_valid_pydantic_v2_output_passes_exit_0() -> None:
    rc, parsed, err = validate_and_heal_step(
        {"lane": "builder", "status": "OK", "exit_code": 0, "artifacts": ["net/har_dom_gate.py"]}
    )
    assert rc == 0
    assert parsed is not None and parsed.lane == "builder"
    assert err is None


def test_malformed_output_fails_exit_1_without_healer() -> None:
    rc, parsed, err = validate_and_heal_step({"lane": "builder", "extra_bad_field": 123})
    assert rc == 1
    assert parsed is None
    assert err is not None


def test_healer_continuation_recovers_within_max_retries_2() -> None:
    calls: list[int] = []

    def fake_healer(_err: str, attempt: int) -> dict:
        calls.append(attempt)
        if attempt < 2:
            return {"lane": "builder"}  # still malformed
        return {"lane": "builder", "status": "OK", "exit_code": 0, "artifacts": []}

    rc, parsed, err = validate_and_heal_step({"lane": "builder"}, repair_fn=fake_healer)
    assert rc == 0
    assert parsed is not None
    assert err is None
    assert calls == [1, 2]


def test_healer_continuation_stops_at_max_retries_2_exit_1() -> None:
    calls: list[int] = []

    def always_bad_healer(_err: str, attempt: int) -> dict:
        calls.append(attempt)
        return {"lane": "builder"}

    rc, parsed, err = validate_and_heal_step({"lane": "builder"}, repair_fn=always_bad_healer)
    assert rc == 1
    assert parsed is None
    assert err is not None
    assert calls == [1, 2]
