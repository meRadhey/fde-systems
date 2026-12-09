"""Strict Pydantic V2 JSON output schema gate with bounded headless healer continuation."""

from __future__ import annotations

import json
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

MAX_HEAL_RETRIES = 2


class SubagentStepOutput(BaseModel):
    """Strict Pydantic V2 contract for every subagent/workflow step output."""

    model_config = ConfigDict(extra="forbid")

    lane: Literal["researcher", "cdp_agent", "builder", "submitter", "healer"]
    status: Literal["OK", "FAILED"]
    exit_code: Literal[0, 1]
    artifacts: list[str] = Field(default_factory=list)


RepairCallback = Callable[[str, int], str | dict[str, Any]]


def validate_and_heal_step(
    raw_payload: str | dict[str, Any],
    retry_count: int = 0,
    max_retries: int = MAX_HEAL_RETRIES,
    repair_fn: RepairCallback | None = None,
) -> tuple[int, SubagentStepOutput | None, str | None]:
    """Validates subagent output; on Exit 1 triggers bounded healer continuation up to max_retries."""
    current_payload: str | dict[str, Any] = raw_payload
    attempts = retry_count

    while True:
        try:
            if isinstance(current_payload, str):
                data = json.loads(current_payload)
            else:
                data = current_payload
            parsed = SubagentStepOutput.model_validate(data)
            return 0, parsed, None
        except (json.JSONDecodeError, ValidationError, TypeError) as exc:
            error_msg = str(exc)
            if repair_fn is None or attempts >= max_retries:
                return 1, None, error_msg
            attempts += 1
            current_payload = repair_fn(error_msg, attempts)
