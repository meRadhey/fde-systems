import re
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

def clean_currency_to_decimal(val) -> Decimal:
    """Sanitizes rupee string or float to exact 2-decimal Decimal."""
    if val is None:
        return Decimal("0.00")
    if isinstance(val, (int, float)):
        return Decimal(str(val)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    
    s = str(val).strip()
    # Remove currency symbol, commas, and whitespace
    s = re.sub(r"[₹Rs\s,]", "", s)
    if not s:
        return Decimal("0.00")
    return Decimal(s).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

def verify_line_item(qty: int, rate: Any, claimed_amount: Any) -> bool:
    """Asserts qty * rate == claimed_amount without floating point leak."""
    d_qty = Decimal(str(qty))
    d_rate = clean_currency_to_decimal(rate)
    d_claimed = clean_currency_to_decimal(claimed_amount)
    return (d_qty * d_rate).quantize(Decimal("0.01")) == d_claimed
