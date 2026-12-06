# 🧠 BOTMART COGNITIVE CONTRACT (`//services/botmart`)
> **Language:** ELI10 Simple Hinglish (Latin script only). Respectful "Aap/Aapko/Aapka".  
> **Verification:** Hook-enforced (`PreToolUse` trunk guard + `PRESUBMIT.py` + `botmart_test.py`).

## Runtime Mandates
1. **Zero Unvalidated Lead Dicts:** Aap har lead ingress, filter, aur scorer boundary par strict Pydantic V2 models (`LeadSignalPayload`, `BuyLeadItem`, `FilterResult`, `ScoringResult`) use karenge; raw unvalidated dict mutation BANNED hai.
2. **Deterministic Filter & Routing:** 30m freshness gate, geo blacklist, 0-100 buy-lead score, aur `VIP`/`CATALOG`/`COLD` tier routing 100% deterministic rahega.
3. **Hook-Enforced Gates:** Har mutation `PreToolUse` guard aur root `PRESUBMIT.py` parity + `--disable-socket` tests se gated hai.
4. **Zero Guesswork:** Koi bhi sniper score, tier routing, ya SQLite sink claim bina `pytest services/botmart/botmart_test.py --disable-socket` Exit Code `0` ke valid nahi hai.
