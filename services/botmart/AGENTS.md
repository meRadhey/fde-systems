# 🏛️ BOTMART LEAD INGRESS & SNIPER CONSTITUTION (`//services/botmart`)
> **Owner:** Forward Deployed Engineer (FDE) · Big Tech SRE Standard  
> **Package:** `//services/botmart`  
> **Rule:** Strict Pydantic V2 Schemas. Zero Unvalidated Lead Dicts. Deterministic Sniper & Intent Routing.

> 💡 **ELI10 Concept:**
> Jaise cricket me wicketkeeper sirf wahi ball pakadta hai jo rule ke andar ho aur turant sahi fielder ko pass karta hai—waise hi `//services/botmart` har IndiaMART lead ko Pydantic V2 filter se check karke 0-100 score aur `VIP`/`CATALOG`/`COLD` tier me route karta hai.

---

## 1. Core Architectural Invariants

1. **Pydantic V2 Strict Models (`models.py`):**
   - Har ingress aur scoring boundary strictly typed Pydantic V2 models (`LeadSignalPayload`, `BuyLeadItem`, `FilterResult`, `ScoringResult`) enforce karti hai.
   - Raw unvalidated dicts ko direct business logic ya sink me pass karna strictly BANNED hai.
2. **30m Freshness Gate, Geo Blacklist & 0-100 Deterministic Score (`buylead_filter.py`):**
   - Har buy-lead `BLACKLIST_CITIES` geo filter aur `30m` freshness gate (`age_minutes`) se guzarta hai.
   - Eligible leads deterministic `0-100` score (`quantity_score`, `geo_score`, `product_score`) calculate karte hain.
3. **`pBuy` Intent & Tier Routing (`intent_scorer.py`):**
   - `IntentScorer` deterministic `pBuy` (`0.01-0.99`) calculate karke leads ko `VIP`, `CATALOG`, ya `COLD` tiers me route karta hai (commercial buyer name, GST, call attempted, aur junk sample filters ke saath).
4. **SQLite WAL + `base.locks.FileLock` (`lead_sink.py`):**
   - `indiamart_leads` SQLite repository `PRAGMA journal_mode=WAL;` aur `base.locks.file_lock` (`FileLock`) ke andar deduplication aur response latency tracking run karti hai.
5. **Live Ops Daemons:**
   - `com.botmart.push-puller`
   - `com.botmart.whatsapp-order-watcher`
   - `com.botmart.whatsapp-dispatcher`
   - `com.botmart.buylead-sniper`
   - `com.botmart.im-pull`
   - `com.botmart.slack-pulse`
   - `com.botmart.rill-dashboard`
6. **Hermetic Testing (`--disable-socket`):**
   - `botmart_test.py` offline `--disable-socket` mode me 100% hermetic pass hona compulsory hai.
7. **Deterministic Cost Receipt (`tools/cost_receipt.py`):**
   - Har agent task aur daemon cycle ke completion par `cost_receipt` (`latest_session_cost_receipt`) emit aur audit hona compulsory hai.
