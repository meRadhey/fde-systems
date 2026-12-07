"""
Pydantic V2 Models for IDFC Dispute & Financial Reconciliation Engine.
Enforces strict schema validation, exact currency representation, and 10 statutory FSM states.
"""

from enum import Enum
from typing import List, Optional
from pydantic import BaseModel, Field, conint


class DisputeState(str, Enum):
    S0_PHYSICAL_LODGED = "S0_PHYSICAL_LODGED"
    S1_STAFF_TARGET_ADMISSION = "S1_STAFF_TARGET_ADMISSION"
    S2_OMBUDSMAN_REGISTERED = "S2_OMBUDSMAN_REGISTERED"
    S3_OMBUDSMAN_CLAUSE14_ORDER = "S3_OMBUDSMAN_CLAUSE14_ORDER"
    S4_STAGE1_BANK_DISPATCHED = "S4_STAGE1_BANK_DISPATCHED"
    S5_REGULATORY_PARITY_DOCKET = "S5_REGULATORY_PARITY_DOCKET"
    S6_ACTIVE_SETTLEMENT_WINDOW = "S6_ACTIVE_SETTLEMENT_WINDOW"
    S7_STAGE2_REBUTTAL_SQUEEZE = "S7_STAGE2_REBUTTAL_SQUEEZE"
    S8_PRE_LITIGATION_LEGAL_NOTICE = "S8_PRE_LITIGATION_LEGAL_NOTICE"
    S9_ZERO_BALANCE_CLOSED_CLEAN = "S9_ZERO_BALANCE_CLOSED_CLEAN"


class AccountIdentifier(BaseModel):
    bank_name: str = Field(..., description="Name of the regulated financial institution")
    account_number_masked: str = Field(..., description="Masked account or loan number")
    customer_id: str = Field(..., description="Unique customer identifier")
    ifsc_code: str = Field(..., description="IFSC routing code")


class DisputeHeadItem(BaseModel):
    head_id: str = Field(..., description="Unique dispute head identifier (e.g. HEAD-01)")
    description: str = Field(..., description="Description of the disputed charge or violation")
    disputed_amount_paise: conint(ge=0) = Field(..., description="Disputed amount in exact paisa integer")
    statutory_reference: str = Field(..., description="RBI circular or statutory section reference")


class StatutoryViolation(BaseModel):
    circular_code: str = Field(..., description="Verified circular code from statutory registry")
    violation_nature: str = Field(..., description="Description of statutory breach")
    penal_amount_paise: conint(ge=0) = Field(..., description="Penal compensation or disputed penalty in paise")


class DisputeDossier(BaseModel):
    dossier_id: str = Field(..., description="Unique dossier tracking ID")
    account: AccountIdentifier
    dispute_heads: List[DisputeHeadItem] = Field(..., min_length=1)
    statutory_violations: List[StatutoryViolation] = Field(..., min_length=1)
    total_disputed_paise: conint(ge=0) = Field(..., description="Sum of all dispute heads in exact paise")
    principal_outstanding_paise: conint(ge=0) = Field(..., description="Principal loan outstanding in paise")
    current_state: DisputeState = Field(default=DisputeState.S0_PHYSICAL_LODGED)
    rbi_parity_filed: bool = Field(default=False, description="Mandates S5 Regulatory Parity Docket filing status")
