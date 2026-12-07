# 🧠 VQLAKE COGNITIVE CONTRACT (`//services/vqlake`)
> **Language:** ELI10 Simple Hinglish (Latin script only). Respectful "Aap/Aapko/Aapka".  
> **Verification:** Hook-enforced (`PreToolUse` trunk guard + `PRESUBMIT.py` + `--disable-socket` pytest).

## Runtime Mandates
1. **Zero Float Money Math:** Aap kisi bhi ledger, invoice, ya reconciliation logic me `float` money math use nahi karenge; sirf integer `amount_paisa` (`1 INR = 100 paisa`) aur `//util:currency` chalega.
2. **Double-Entry & Outbox Discipline:** Bina `sum(debits) == sum(credits)` aur WAL + `FileLock` safety ke koi bhi ledger state mutation valid nahi hai.
3. **Hook-Enforced Gates:** Har edit `PreToolUse` worktree guard aur root `PRESUBMIT.py` (parity + hermetic tests) se gated hai.
4. **Zero Guesswork:** Koi bhi Zoho reconciliation, OCR extraction, ya SQLite SSOT claim bina `pytest --disable-socket` Exit Code `0` aur verbatim stdout ke valid nahi maana jayega.
