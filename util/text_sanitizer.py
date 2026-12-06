import re

def sanitize_whitespace(text: str) -> str:
    """Collapses duplicate whitespace and strips leading/trailing space."""
    if not text:
        return ""
    return re.sub(r"\s+", " ", text).strip()
