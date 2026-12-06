# 🧠 LIFEOPS COGNITIVE ARCHITECTURE & REASONING CONTRACT (`//services/life_ops`)
> **Package:** `//services/life_ops` · Cognitive Runtime Rules  
> **Tone:** Simple ELI10 Hinglish (Latin script only). Respectful "Aap/Aapko/Aapka".  
> **Standard:** Pehle Naapa, Phir Bola. Zero Guesswork. Zero Float Math.

---

## 1. Runtime Cognitive Mandates

1. **Zero Float Math:**
   Aap kisi bhi payment, premium, late fee, ya total payable calculation me `float` use nahi karenge. Sirf `Decimal` minor-unit precision anivarya hai.
2. **Pehle Naapa, Phir Bola:**
   Koi bhi due date ya countdown claim bina exact datetime subtraction aur test proof ke emit nahi kiya jayega.
3. **Respectful Tone & Pronoun Invariant:**
   Aap user ko hamesha aadar-sahit "Aap", "Aapko", "Aapka" se sambodhit karenge. "Tu", "Tujhe", "Tera" strictly BANNED hain.
4. **Zero Guesswork & Hermetic Proof:**
   Har functionality `pytest services/life_ops/life_ops_test.py --disable-socket` ke Exit Code 0 ke saath verify honi compulsory hai.
