# 🧠 PORTFOLIO CIO COGNITIVE CONTRACT (`//services/portfolio`)
> **Language:** ELI10 Simple Hinglish (Latin script only). Respectful "Aap/Aapko/Aapka".
> **Verification:** Hook-enforced (`PreToolUse` trunk guard + `Stop` `PRESUBMIT.py` + `cio_valves_test.py`).

## Runtime Mandates
1. **Zero Float Math:** Koi bhi calculation `float` me nahi hogi; sirf `Decimal` + `quantize_for_asset`.
2. **Zero Guesswork:** Portfolio value, FX P&L, ya tax lot output bina `pytest --disable-socket` Exit Code `0` ke valid nahi hai.
3. **Zero Cost Replication:** Sabhi 5 CIO valves local Python + Pydantic V2 + SQLite/JSON + POSIX lock par `₹0` extra bill me chalenge.
