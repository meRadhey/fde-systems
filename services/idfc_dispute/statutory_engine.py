"""
Statutory Engine for IDFC Dispute & Financial Reconciliation Engine.
Performs anti-hallucination verification against statutory_registry.json
and enforces anti-leak cage banning competitor banks while allowing HDFC Life.
"""

import json
from pathlib import Path
from typing import Dict, Any, List, Optional


class StatutoryEngine:
    BANNED_COMPETITOR_BANKS = {
        "HDFC Bank",
        "ICICI Bank",
        "Axis Bank",
        "State Bank of India",
        "Kotak Mahindra Bank",
        "IndusInd Bank",
        "Yes Bank",
        "Federal Bank",
        "Bandhan Bank",
        "IDBI Bank"
    }
    
    ALLOWED_EXCEPTIONS = {
        "HDFC Life"  # Explicitly allowed per architectural directive
    }

    def __init__(self, registry_path: Optional[str] = None):
        if registry_path is None:
            registry_path = str(Path(__file__).parent / "statutory_registry.json")
        with open(registry_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        self.registry = data.get("verified_registry", {})

    def verify_circular(self, circular_code: str) -> Dict[str, Any]:
        """
        Verifies that a circular code exists in the immutable statutory registry.
        Raises ValueError if hallucinated or missing.
        """
        if circular_code not in self.registry:
            raise ValueError(f"Statutory Hallucination Detected: Circular '{circular_code}' is not present in verified statutory registry.")
        return self.registry[circular_code]

    def validate_entity_name(self, entity_name: str) -> bool:
        """
        Enforces anti-leak cage banning competitor banks while permitting IDFC and HDFC Life.
        """
        if entity_name in self.ALLOWED_EXCEPTIONS:
            return True
        if entity_name in self.BANNED_COMPETITOR_BANKS:
            raise ValueError(f"Anti-Leak Cage Breach: Competitor bank '{entity_name}' is strictly banned from IDFC dispute dossiers.")
        return True

    def get_all_circular_codes(self) -> List[str]:
        return list(self.registry.keys())
