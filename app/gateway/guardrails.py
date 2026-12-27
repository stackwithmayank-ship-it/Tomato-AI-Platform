# Input and output safety guardrails for PII redaction and blocked topic detection.
# Masks email addresses, Indian PAN/Aadhaar numbers, and phone numbers before sending
# text to providers or returning streamed output, and flags forbidden policy phrases.
import re

EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
PAN = re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b", re.IGNORECASE)
AADHAAR = re.compile(r"(?<![\w-])[2-9]\d{3}[\s-]?\d{4}[\s-]?\d{4}(?![\w-])")


# Mask emails, PANs, Aadhaar numbers, and 10+ digit phone numbers, returning (cleaned_text, count).
def redact(text: str, phone_pattern: str) -> tuple[str, int]:
    hits = 0
    for pattern, label in ((EMAIL, "[EMAIL]"), (PAN, "[PAN]"), (AADHAAR, "[AADHAAR]")):
        text, n = pattern.subn(label, text)
        hits += n

    # Replace matched digit sequences with [PHONE] only when they contain at least 10 digits.
    def mask(m: re.Match) -> str:
        nonlocal hits
        if sum(c.isdigit() for c in m.group()) < 10:  # order IDs, dates, amounts
            return m.group()
        hits += 1
        return "[PHONE]"

    return re.sub(phone_pattern, mask, text), hits


# Check whether text contains any blocked phrase as a whole word (case-insensitive).
def blocked(text: str, phrases: list[str]) -> bool:
    return any(re.search(rf"(?<!\w){re.escape(p)}(?!\w)", text, re.IGNORECASE) for p in phrases if p)
