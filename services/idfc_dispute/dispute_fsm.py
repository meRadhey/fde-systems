#!/usr/bin/env python3
"""
Finite State Machine (FSM) Module for IDFC Dispute & Financial Reconciliation Engine.
Enforces strict 10 statutory states, parity gate (S6+ require rbi_parity_filed == True), and liveness checks.
"""

from datetime import datetime, timezone
import json
import os
from typing import Any, Dict, FrozenSet, List, Optional, Set, Tuple
from pathlib import Path
from services.idfc_dispute.dossier_schema import DisputeState

_base_dir = Path(__file__).resolve().parent
_state_candidate = _base_dir / "dispute_fsm_state.json"
if not _state_candidate.is_file() and _base_dir.parents[1].name.startswith("stream_"):
    _trunk_candidate = _base_dir.parents[3] / "services" / "idfc_dispute" / "dispute_fsm_state.json"
    if _trunk_candidate.is_file():
        _state_candidate = _trunk_candidate
STATE_FILE = str(_state_candidate)

VALID_STATES = [
    DisputeState.S0_PHYSICAL_LODGED,
    DisputeState.S1_STAFF_TARGET_ADMISSION,
    DisputeState.S2_OMBUDSMAN_REGISTERED,
    DisputeState.S3_OMBUDSMAN_CLAUSE14_ORDER,
    DisputeState.S4_STAGE1_BANK_DISPATCHED,
    DisputeState.S5_REGULATORY_PARITY_DOCKET,
    DisputeState.S6_ACTIVE_SETTLEMENT_WINDOW,
    DisputeState.S7_STAGE2_REBUTTAL_SQUEEZE,
    DisputeState.S8_PRE_LITIGATION_LEGAL_NOTICE,
    DisputeState.S9_ZERO_BALANCE_CLOSED_CLEAN
]

GATED_STATES: FrozenSet[DisputeState] = frozenset({
    DisputeState.S6_ACTIVE_SETTLEMENT_WINDOW,
    DisputeState.S7_STAGE2_REBUTTAL_SQUEEZE,
    DisputeState.S8_PRE_LITIGATION_LEGAL_NOTICE,
    DisputeState.S9_ZERO_BALANCE_CLOSED_CLEAN,
})


class DisputeFSM:
    VALID_TRANSITIONS: Dict[DisputeState, Set[DisputeState]] = {
        DisputeState.S0_PHYSICAL_LODGED: {DisputeState.S1_STAFF_TARGET_ADMISSION},
        DisputeState.S1_STAFF_TARGET_ADMISSION: {DisputeState.S2_OMBUDSMAN_REGISTERED},
        DisputeState.S2_OMBUDSMAN_REGISTERED: {DisputeState.S3_OMBUDSMAN_CLAUSE14_ORDER},
        DisputeState.S3_OMBUDSMAN_CLAUSE14_ORDER: {DisputeState.S4_STAGE1_BANK_DISPATCHED},
        DisputeState.S4_STAGE1_BANK_DISPATCHED: {DisputeState.S5_REGULATORY_PARITY_DOCKET, DisputeState.S6_ACTIVE_SETTLEMENT_WINDOW},
        DisputeState.S5_REGULATORY_PARITY_DOCKET: {DisputeState.S6_ACTIVE_SETTLEMENT_WINDOW, DisputeState.S7_STAGE2_REBUTTAL_SQUEEZE},
        DisputeState.S6_ACTIVE_SETTLEMENT_WINDOW: {DisputeState.S7_STAGE2_REBUTTAL_SQUEEZE, DisputeState.S9_ZERO_BALANCE_CLOSED_CLEAN},
        DisputeState.S7_STAGE2_REBUTTAL_SQUEEZE: {DisputeState.S8_PRE_LITIGATION_LEGAL_NOTICE, DisputeState.S9_ZERO_BALANCE_CLOSED_CLEAN},
        DisputeState.S8_PRE_LITIGATION_LEGAL_NOTICE: {DisputeState.S9_ZERO_BALANCE_CLOSED_CLEAN},
        DisputeState.S9_ZERO_BALANCE_CLOSED_CLEAN: set()
    }

    def __init__(self, initial_state: DisputeState = DisputeState.S0_PHYSICAL_LODGED, rbi_parity_filed: bool = False):
        if not isinstance(initial_state, DisputeState) or initial_state not in VALID_STATES:
            raise ValueError(f"Invalid initial state: {initial_state}")
        if not isinstance(rbi_parity_filed, bool):
            raise TypeError(f"rbi_parity_filed must be bool, got {type(rbi_parity_filed).__name__}")
        if initial_state in GATED_STATES and not rbi_parity_filed:
            raise ValueError(
                f"Parity Gate Block: Cannot initialize in {initial_state} without rbi_parity_filed=True"
            )
        self.state = initial_state
        self.rbi_parity_filed = rbi_parity_filed
        self.transition_history: List[Dict[str, Any]] = []

    def load_state_from_json(self, state_file: Optional[str] = None) -> Dict[str, Any]:
        target_file = state_file or STATE_FILE
        if not os.path.exists(target_file):
            return {"current_state": self.state.value, "rbi_parity_filed": self.rbi_parity_filed}
        with open(target_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        raw_state = data.get("current_state")
        if raw_state is not None:
            parsed_state = DisputeState(raw_state)
            parity = data.get("rbi_parity_filed", False)
            if not isinstance(parity, bool):
                raise ValueError(f"Invalid rbi_parity_filed in {target_file}: {parity!r}")
            if parsed_state in GATED_STATES and not parity:
                raise ValueError(
                    f"Parity Gate Block in {target_file}: {parsed_state.value} requires rbi_parity_filed=True"
                )
        return data

    @classmethod
    def from_json_file(cls, state_file: Optional[str] = None) -> "DisputeFSM":
        target_file = state_file or STATE_FILE
        if not os.path.exists(target_file):
            return cls()
        with open(target_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        raw_state = data.get("current_state", DisputeState.S0_PHYSICAL_LODGED.value)
        parsed_state = DisputeState(raw_state)
        parity = data.get("rbi_parity_filed", False)
        return cls(initial_state=parsed_state, rbi_parity_filed=parity)

    def _validate_transition(
        self,
        next_state: DisputeState,
        rbi_parity_filed: Optional[bool] = None,
        *,
        hold_expired: Optional[bool] = None,
        zero_balance_confirmed: Optional[bool] = None,
        noc_issued: Optional[bool] = None,
    ) -> Tuple[bool, str]:
        if not isinstance(next_state, DisputeState) or next_state not in VALID_STATES:
            return False, f"Invalid state target: {next_state}"

        if self.state == DisputeState.S9_ZERO_BALANCE_CLOSED_CLEAN:
            return False, (
                "Terminal State Lock: S9_ZERO_BALANCE_CLOSED_CLEAN is terminal; "
                f"cannot transition to {next_state}"
            )

        if next_state == self.state:
            return False, f"Self-transition forbidden: already in {self.state}"

        if rbi_parity_filed is not None:
            if not isinstance(rbi_parity_filed, bool):
                return False, f"rbi_parity_filed must be bool, got {type(rbi_parity_filed).__name__}"
            if self.rbi_parity_filed and not rbi_parity_filed:
                return False, "Parity Non-Regression Block: Cannot revoke rbi_parity_filed once filed"
            effective_parity = rbi_parity_filed
        else:
            effective_parity = self.rbi_parity_filed

        allowed = self.VALID_TRANSITIONS.get(self.state, set())
        if next_state not in allowed:
            return False, (
                f"Invalid FSM transition: Cannot transition from {self.state} to {next_state}. "
                f"Allowed: {allowed}"
            )

        if next_state in GATED_STATES and not effective_parity:
            return False, (
                f"Parity Gate Block: Cannot enter {next_state} without satisfying S5 "
                "(Regulatory Parity Docket filed)!"
            )

        if (
            self.state == DisputeState.S7_STAGE2_REBUTTAL_SQUEEZE
            and next_state == DisputeState.S8_PRE_LITIGATION_LEGAL_NOTICE
            and hold_expired is False
        ):
            return False, (
                "Hold-Fire Gate Block: Cannot escalate to S8_PRE_LITIGATION_LEGAL_NOTICE "
                "while bank hold is active"
            )

        if next_state == DisputeState.S9_ZERO_BALANCE_CLOSED_CLEAN:
            if zero_balance_confirmed is False:
                return False, (
                    "Closure Gate Block: Cannot enter S9_ZERO_BALANCE_CLOSED_CLEAN "
                    "without zero_balance_confirmed=True"
                )
            if noc_issued is False:
                return False, (
                    "Closure Gate Block: Cannot enter S9_ZERO_BALANCE_CLOSED_CLEAN "
                    "without noc_issued=True"
                )

        return True, "OK"

    def can_transition(
        self,
        next_state: DisputeState,
        rbi_parity_filed: Optional[bool] = None,
        *,
        hold_expired: Optional[bool] = None,
        zero_balance_confirmed: Optional[bool] = None,
        noc_issued: Optional[bool] = None,
    ) -> Tuple[bool, str]:
        """Non-mutating guard check returning (allowed, reason)."""
        return self._validate_transition(
            next_state,
            rbi_parity_filed=rbi_parity_filed,
            hold_expired=hold_expired,
            zero_balance_confirmed=zero_balance_confirmed,
            noc_issued=noc_issued,
        )

    def transition(
        self,
        next_state: DisputeState,
        rbi_parity_filed: Optional[bool] = None,
        *,
        hold_expired: Optional[bool] = None,
        zero_balance_confirmed: Optional[bool] = None,
        noc_issued: Optional[bool] = None,
    ) -> DisputeState:
        """
        Atomically attempts to transition FSM to next_state.
        Enforces parity gate (S6+ require rbi_parity_filed == True), terminal lock,
        parity non-regression, hold-fire guard, and zero-balance/NOC closure guards.
        """
        allowed, reason = self._validate_transition(
            next_state,
            rbi_parity_filed=rbi_parity_filed,
            hold_expired=hold_expired,
            zero_balance_confirmed=zero_balance_confirmed,
            noc_issued=noc_issued,
        )
        if not allowed:
            raise ValueError(reason)

        prev_state = self.state
        if rbi_parity_filed is not None:
            self.rbi_parity_filed = rbi_parity_filed
        self.state = next_state
        self.transition_history.append({
            "from_state": prev_state.value,
            "to_state": next_state.value,
            "rbi_parity_filed": self.rbi_parity_filed,
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        })
        return self.state

    def get_state(self) -> DisputeState:
        return self.state
