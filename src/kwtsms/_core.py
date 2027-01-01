"""
kwtsms._core: kwtSMS API client logic.
Zero external dependencies. Python 3.8+
"""

import copy
import hashlib
import http.client
import json
import os
import re
import threading
import time
import unicodedata
from collections import OrderedDict
from datetime import datetime, timezone
from decimal import Decimal
from typing import List, Optional, Union
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, urlopen

BASE_URL = "https://www.kwtsms.com/API/"

# kwtSMS server runs at GMT+3 (Asia/Kuwait).
# unix-timestamp values in API responses are server time, not UTC.
SERVER_TIMEZONE = "Asia/Kuwait (GMT+3)"


# ── API error messages ─────────────────────────────────────────────────────────
# Maps every kwtSMS error code to a developer-friendly action message.
# Appended as result["action"] on any ERROR response so callers know what to do.

_API_ERRORS: dict = {
    "ERR001": "API is disabled on this account. Enable it at kwtsms.com → Account → API.",
    "ERR002": "A required parameter is missing. Check that username, password, sender, mobile, and message are all provided.",
    "ERR003": "Wrong API username or password. Check KWTSMS_USERNAME and KWTSMS_PASSWORD. These are your API credentials, not your account mobile number.",
    "ERR004": "This account does not have API access. Contact kwtSMS support to enable it.",
    # example number is the placeholder 965XXXXXXXX, not a real mobile.
    "ERR006": "No valid phone numbers. Make sure each number includes the country code (e.g., 965XXXXXXXX for Kuwait, not XXXXXXXX).",
    "ERR007": "Too many numbers in a single request (maximum 500). Split into smaller batches.",
    "ERR008": "This sender ID is banned or not found. Sender IDs are case sensitive (\"Kuwait\" is not the same as \"KUWAIT\"). Check your registered sender IDs at kwtsms.com.",
    "ERR009": "Message is empty. Provide a non-empty message text.",
    "ERR010": "Account balance is zero. Recharge credits at kwtsms.com.",
    "ERR011": "Insufficient balance for this send. Buy more credits at kwtsms.com.",
    "ERR012": "Message is too long (over 7 SMS pages). Shorten your message.",
    "ERR013": "Send queue is full (1000 messages). Wait a moment and try again.",
    "ERR019": "No delivery reports found for this message.",
    "ERR020": "Message ID does not exist. Make sure you saved the msg-id from the send response.",
    "ERR021": "No delivery report available for this message yet.",
    "ERR022": "Delivery reports are not ready yet. Try again after 24 hours.",
    "ERR023": "Unknown delivery report error. Contact kwtSMS support.",
    "ERR024": "Your IP address is not in the API whitelist. Add it at kwtsms.com → Account → API → IP Lockdown, or disable IP lockdown.",
    "ERR025": "Invalid phone number. Make sure the number includes the country code (e.g., 965XXXXXXXX for Kuwait, not XXXXXXXX).",
    "ERR026": "This country is not activated on your account. Contact kwtSMS support to enable the destination country.",
    "ERR027": "HTML tags are not allowed in the message. Remove any HTML content and try again.",
    # ERR028 text corrected, the window is opt-in and per account (10 s default), never a fixed 15 s.
    "ERR028": "Sent to the same number too soon. Duplicate SMS protection is on for this account, so the whole request was rejected and nothing was charged. Wait for the account's window (10 seconds by default) before resending.",
    "ERR029": "Message ID does not exist or is incorrect.",
    "ERR030": "Message is stuck in the send queue with an error. Delete it at kwtsms.com → Queue to recover credits.",
    "ERR031": "Message rejected: bad language detected.",
    "ERR032": "Message rejected: spam detected.",
    "ERR033": "No active coverage found. Contact kwtSMS support.",
    # ERR035 and ERR036 added from the API documentation (#sec-errors).
    "ERR035": "Daily international SMS limit reached.",
    "ERR036": "Emoji are not supported.",
    # ERR037 added (HTTPS required).
    "ERR037": "HTTPS required. Use https://www.kwtsms.com/API/ (HTTPS). Plain http is refused.",
    "ERR038": "The number does not accept SMS from kwtSMS. Nothing was charged. Do not send to this number again.",
    "ERR_INVALID_INPUT": "One or more phone numbers are invalid. See details above.",
}


def _env_flag(value: str) -> bool:
    """
    KWTSMS_TEST_MODE accepts 1, true, yes, on (case-insensitive, trimmed).
    Why: only "1" was accepted, so KWTSMS_TEST_MODE=true sent LIVE SMS.
    """
    return value.strip().lower() in ("1", "true", "yes", "on")


def _prefer_exact(data: dict) -> dict:
    """
    Prefer *-exact credit fields.
    Use the decimal *-exact credit fields when the API sends them (accounts with a
    credit factor above 1.00): the plain key then holds the exact value, the *-exact
    key is kept. Answers without *-exact keys are returned unchanged.
    """
    if not isinstance(data, dict):
        return data
    out = data
    for key in ("available", "purchased", "points-charged", "balance-after"):
        exact = data.get(key + "-exact")
        if isinstance(exact, (int, float)) and not isinstance(exact, bool):
            if out is data:
                out = dict(data)
            out[key] = exact
    return out


def _enrich_error(data: dict) -> dict:
    """
    Add an 'action' field to API error responses with developer-friendly guidance.
    Returns a new dict. Never mutates the original response.
    Has no effect on OK responses.
    """
    if data.get("result") != "ERROR":
        return data
    code = data.get("code", "")
    if code in _API_ERRORS:
        data = dict(data)
        data["action"] = _API_ERRORS[code]
    return data


# ── Phone validation rules by country code ───────────────────────────────────
# Validates local number length and mobile starting digits.
#
# Sources (verified across 3+ per country):
# [1] ITU-T E.164 / National Numbering Plans (itu.int)
# [2] Wikipedia "Telephone numbers in [Country]" articles
# [3] HowToCallAbroad.com country dialing guides
# [4] CountryCode.com country format pages
#
# localLengths: valid digit count(s) AFTER country code
#   e.g. Kuwait 965 + 8 local digits = 11 total digits
# mobileStartDigits: valid first character(s) of the local number
#   e.g. Kuwait ["4","5","6","9"] means 9xxxxxxx, 6xxxxxxx, 5xxxxxxx, 4xxxxxxx
#
# Countries not listed here pass through with generic E.164 validation (7-15 digits).

_PHONE_RULES: dict = {
    # GCC
    "965": {"localLengths": [8], "mobileStartDigits": ["4", "5", "6", "9"]},       # Kuwait
    "966": {"localLengths": [9], "mobileStartDigits": ["5"]},                       # Saudi Arabia
    "971": {"localLengths": [9], "mobileStartDigits": ["5"]},                       # UAE
    "973": {"localLengths": [8], "mobileStartDigits": ["3", "6"]},                  # Bahrain
    "974": {"localLengths": [8], "mobileStartDigits": ["3", "5", "6", "7"]},        # Qatar
    "968": {"localLengths": [8], "mobileStartDigits": ["7", "9"]},                  # Oman
    # Levant
    "962": {"localLengths": [9], "mobileStartDigits": ["7"]},                       # Jordan
    "961": {"localLengths": [7, 8], "mobileStartDigits": ["3", "7", "8"]},          # Lebanon
    "970": {"localLengths": [9], "mobileStartDigits": ["5"]},                       # Palestine
    "964": {"localLengths": [10], "mobileStartDigits": ["7"]},                      # Iraq
    "963": {"localLengths": [9], "mobileStartDigits": ["9"]},                       # Syria
    # Other Arab
    "967": {"localLengths": [9], "mobileStartDigits": ["7"]},                       # Yemen
    "20":  {"localLengths": [10], "mobileStartDigits": ["1"]},                      # Egypt
    "218": {"localLengths": [9], "mobileStartDigits": ["9"]},                       # Libya
    "216": {"localLengths": [8], "mobileStartDigits": ["2", "4", "5", "9"]},        # Tunisia
    "212": {"localLengths": [9], "mobileStartDigits": ["6", "7"]},                  # Morocco
    "213": {"localLengths": [9], "mobileStartDigits": ["5", "6", "7"]},             # Algeria
    "249": {"localLengths": [9], "mobileStartDigits": ["9"]},                       # Sudan
    # Non-Arab Middle East
    "98":  {"localLengths": [10], "mobileStartDigits": ["9"]},                      # Iran
    "90":  {"localLengths": [10], "mobileStartDigits": ["5"]},                      # Turkey
    "972": {"localLengths": [9], "mobileStartDigits": ["5"]},                       # Israel
    # South Asia
    "91":  {"localLengths": [10], "mobileStartDigits": ["6", "7", "8", "9"]},       # India
    "92":  {"localLengths": [10], "mobileStartDigits": ["3"]},                      # Pakistan
    "880": {"localLengths": [10], "mobileStartDigits": ["1"]},                      # Bangladesh
    "94":  {"localLengths": [9], "mobileStartDigits": ["7"]},                       # Sri Lanka
    "960": {"localLengths": [7], "mobileStartDigits": ["7", "9"]},                  # Maldives
    # East Asia
    "86":  {"localLengths": [11], "mobileStartDigits": ["1"]},                      # China
    "81":  {"localLengths": [10], "mobileStartDigits": ["7", "8", "9"]},            # Japan
    "82":  {"localLengths": [10], "mobileStartDigits": ["1"]},                      # South Korea
    "886": {"localLengths": [9], "mobileStartDigits": ["9"]},                       # Taiwan
    # Southeast Asia
    "65":  {"localLengths": [8], "mobileStartDigits": ["8", "9"]},                  # Singapore
    "60":  {"localLengths": [9, 10], "mobileStartDigits": ["1"]},                   # Malaysia
    "62":  {"localLengths": [9, 10, 11, 12], "mobileStartDigits": ["8"]},           # Indonesia
    "63":  {"localLengths": [10], "mobileStartDigits": ["9"]},                      # Philippines
    "66":  {"localLengths": [9], "mobileStartDigits": ["6", "8", "9"]},             # Thailand
    "84":  {"localLengths": [9], "mobileStartDigits": ["3", "5", "7", "8", "9"]},   # Vietnam
    "95":  {"localLengths": [9], "mobileStartDigits": ["9"]},                       # Myanmar
    "855": {"localLengths": [8, 9], "mobileStartDigits": ["1", "6", "7", "8", "9"]},# Cambodia
    "976": {"localLengths": [8], "mobileStartDigits": ["6", "8", "9"]},             # Mongolia
    # Europe
    "44":  {"localLengths": [10], "mobileStartDigits": ["7"]},                      # UK
    "33":  {"localLengths": [9], "mobileStartDigits": ["6", "7"]},                  # France
    "49":  {"localLengths": [10, 11], "mobileStartDigits": ["1"]},                  # Germany
    "39":  {"localLengths": [10], "mobileStartDigits": ["3"]},                      # Italy
    "34":  {"localLengths": [9], "mobileStartDigits": ["6", "7"]},                  # Spain
    "31":  {"localLengths": [9], "mobileStartDigits": ["6"]},                       # Netherlands
    "32":  {"localLengths": [9]},                                                    # Belgium
    "41":  {"localLengths": [9], "mobileStartDigits": ["7"]},                       # Switzerland
    "43":  {"localLengths": [10], "mobileStartDigits": ["6"]},                      # Austria
    "47":  {"localLengths": [8], "mobileStartDigits": ["4", "9"]},                  # Norway
    "48":  {"localLengths": [9]},                                                    # Poland
    "30":  {"localLengths": [10], "mobileStartDigits": ["6"]},                      # Greece
    "420": {"localLengths": [9], "mobileStartDigits": ["6", "7"]},                  # Czech Republic
    "46":  {"localLengths": [9], "mobileStartDigits": ["7"]},                       # Sweden
    "45":  {"localLengths": [8]},                                                    # Denmark
    "40":  {"localLengths": [9], "mobileStartDigits": ["7"]},                       # Romania
    "36":  {"localLengths": [9]},                                                    # Hungary
    "380": {"localLengths": [9]},                                                    # Ukraine
    # Americas
    "1":   {"localLengths": [10]},                                                   # USA/Canada
    "52":  {"localLengths": [10]},                                                   # Mexico
    "55":  {"localLengths": [11]},                                                   # Brazil
    "57":  {"localLengths": [10], "mobileStartDigits": ["3"]},                      # Colombia
    "54":  {"localLengths": [10], "mobileStartDigits": ["9"]},                      # Argentina
    "56":  {"localLengths": [9], "mobileStartDigits": ["9"]},                       # Chile
    "58":  {"localLengths": [10], "mobileStartDigits": ["4"]},                      # Venezuela
    "51":  {"localLengths": [9], "mobileStartDigits": ["9"]},                       # Peru
    "593": {"localLengths": [9], "mobileStartDigits": ["9"]},                       # Ecuador
    "53":  {"localLengths": [8], "mobileStartDigits": ["5", "6"]},                  # Cuba
    # Africa
    "27":  {"localLengths": [9], "mobileStartDigits": ["6", "7", "8"]},             # South Africa
    "234": {"localLengths": [10], "mobileStartDigits": ["7", "8", "9"]},            # Nigeria
    "254": {"localLengths": [9], "mobileStartDigits": ["1", "7"]},                  # Kenya
    "233": {"localLengths": [9], "mobileStartDigits": ["2", "5"]},                  # Ghana
    "251": {"localLengths": [9], "mobileStartDigits": ["7", "9"]},                  # Ethiopia
    "255": {"localLengths": [9], "mobileStartDigits": ["6", "7"]},                  # Tanzania
    "256": {"localLengths": [9], "mobileStartDigits": ["7"]},                       # Uganda
    "237": {"localLengths": [9], "mobileStartDigits": ["6"]},                       # Cameroon
    "225": {"localLengths": [10]},                                                   # Ivory Coast
    "221": {"localLengths": [9], "mobileStartDigits": ["7"]},                       # Senegal
    "252": {"localLengths": [9], "mobileStartDigits": ["6", "7"]},                  # Somalia
    "250": {"localLengths": [9], "mobileStartDigits": ["7"]},                       # Rwanda
    # Oceania
    "61":  {"localLengths": [9], "mobileStartDigits": ["4"]},                       # Australia
    "64":  {"localLengths": [8, 9, 10], "mobileStartDigits": ["2"]},                # New Zealand
}

_COUNTRY_NAMES: dict = {
    # Middle East & North Africa
    "965": "Kuwait", "966": "Saudi Arabia", "971": "UAE", "973": "Bahrain",
    "974": "Qatar", "968": "Oman", "962": "Jordan", "961": "Lebanon",
    "970": "Palestine", "964": "Iraq", "963": "Syria", "967": "Yemen",
    "98": "Iran", "90": "Turkey", "972": "Israel", "20": "Egypt",
    "218": "Libya", "216": "Tunisia", "212": "Morocco", "213": "Algeria",
    "249": "Sudan",
    # Africa
    "27": "South Africa", "234": "Nigeria", "254": "Kenya", "233": "Ghana",
    "251": "Ethiopia", "255": "Tanzania", "256": "Uganda", "237": "Cameroon",
    "225": "Ivory Coast", "221": "Senegal", "252": "Somalia", "250": "Rwanda",
    # Europe
    "44": "UK", "33": "France", "49": "Germany", "39": "Italy", "34": "Spain",
    "31": "Netherlands", "32": "Belgium", "41": "Switzerland", "43": "Austria",
    "46": "Sweden", "47": "Norway", "45": "Denmark", "48": "Poland",
    "420": "Czech Republic", "30": "Greece", "40": "Romania", "36": "Hungary",
    "380": "Ukraine",
    # Americas
    "1": "USA/Canada", "52": "Mexico", "55": "Brazil", "57": "Colombia",
    "54": "Argentina", "56": "Chile", "58": "Venezuela", "51": "Peru",
    "593": "Ecuador", "53": "Cuba",
    # Asia
    "91": "India", "92": "Pakistan", "86": "China", "81": "Japan",
    "82": "South Korea", "886": "Taiwan", "65": "Singapore", "60": "Malaysia",
    "62": "Indonesia", "63": "Philippines", "66": "Thailand", "84": "Vietnam",
    "95": "Myanmar", "855": "Cambodia", "976": "Mongolia", "880": "Bangladesh",
    "94": "Sri Lanka", "960": "Maldives",
    # Oceania
    "61": "Australia", "64": "New Zealand",
}


# ── Phone normalization ────────────────────────────────────────────────────────

def find_country_code(normalized: str) -> Optional[str]:
    """
    Find the country code prefix from a normalized phone number.
    Tries 3-digit codes first, then 2-digit, then 1-digit (longest match wins).
    Returns None if no known country code matches.
    """
    if len(normalized) >= 3:
        cc3 = normalized[:3]
        if cc3 in _PHONE_RULES:
            return cc3
    if len(normalized) >= 2:
        cc2 = normalized[:2]
        if cc2 in _PHONE_RULES:
            return cc2
    if len(normalized) >= 1:
        cc1 = normalized[:1]
        if cc1 in _PHONE_RULES:
            return cc1
    return None


def validate_phone_format(normalized: str) -> tuple:
    """
    Validate a normalized phone number against country-specific format rules.
    Checks local number length and mobile starting digits.
    Numbers with no matching country rules pass through (generic E.164 only).

    Returns: (is_valid: bool, error: str | None)
    """
    cc = find_country_code(normalized)
    if cc is None:
        return True, None

    rule = _PHONE_RULES[cc]
    local = normalized[len(cc):]
    country = _COUNTRY_NAMES.get(cc, f"+{cc}")

    # Check local number length
    if local and len(local) not in rule["localLengths"]:
        expected = " or ".join(str(n) for n in rule["localLengths"])
        return False, (
            f"Invalid {country} number: expected {expected} digits "
            f"after +{cc}, got {len(local)}"
        )

    # Check mobile starting digits (if rules exist for this country)
    start_digits = rule.get("mobileStartDigits")
    if start_digits and local:
        if not any(local.startswith(d) for d in start_digits):
            return False, (
                f"Invalid {country} mobile number: after +{cc} "
                f"must start with {', '.join(start_digits)}"
            )

    return True, None


def normalize_phone(phone: str) -> str:
    """
    Normalize phone to kwtSMS format: digits only, no leading zeros,
    domestic trunk prefix stripped (e.g. 9660559... becomes 966559...).
    """
    # 1. Convert Arabic-Indic and Extended Arabic-Indic digits to Latin
    phone = phone.translate(str.maketrans('٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹', '01234567890123456789'))
    # 2. Strip every non-digit character (spaces, +, dashes, dots, brackets, etc.)
    #    ASCII only: the API does not accept digits of other scripts
    phone = re.sub(r'[^0-9]', '', phone)
    # 3. Strip leading zeros (handles 00 country code prefix)
    phone = phone.lstrip('0')
    # 4. Strip domestic trunk prefix (leading 0 after country code)
    #    e.g. 9660559... → 966559..., 97105x → 9715x, 20010x → 2010x
    cc = find_country_code(phone)
    # A local number of 9 digits or less can start like a foreign code: it keeps its 0
    if cc and len(phone) > 9:
        local = phone[len(cc):]
        # Some countries keep the 0 (Ivory Coast): a number that is good with it stays as it is
        if local.startswith("0") and not validate_phone_format(phone)[0]:
            phone = cc + local.lstrip("0")
    return phone


# ── Phone input validation ────────────────────────────────────────────────────

def validate_phone_input(phone: str) -> tuple:
    """
    Validate a raw phone number input before sending to the kwtSMS API.

    Returns: (is_valid: bool, error: str | None, normalized: str)

    Catches every common mistake without crashing:
    - Empty or blank input
    - Email address entered instead of a phone number
    - Non-numeric text with no digits (e.g. "abc", "---")
    - Too short after normalization (< 7 digits)
    - Too long after normalization (> 15 digits, E.164 maximum)
    - Wrong number of local digits for the country (e.g. Kuwait must be 8 after +965)
    - Invalid mobile prefix for the country (e.g. Kuwait must start with 4, 5, 6, or 9)

    Examples:
        validate_phone_input("+965XXXXXXXX")   → (True,  None,  "965XXXXXXXX")
        validate_phone_input("")               → (False, "Phone number is required", "")
        validate_phone_input("user@gmail.com") → (False, "'user@gmail.com' is an email address, not a phone number", "")
        validate_phone_input("abc")            → (False, "'abc' is not a valid phone number, no digits found", "")
        validate_phone_input("123")            → (False, "'123' is too short ...", "123")
        validate_phone_input("9660559123456")  → (True,  None,  "966559123456")  # trunk 0 stripped
    """
    raw = str(phone).strip()

    # 1. Empty / blank
    if not raw:
        return False, "Phone number is required", ""

    # 2. Email address entered by mistake
    if "@" in raw:
        return False, f"'{raw}' is an email address, not a phone number", ""

    # Dropping a digit of another script would change the number, so refuse it
    if any(c.isdecimal() and not ('0' <= c <= '9' or '\u0660' <= c <= '\u0669' or '\u06f0' <= c <= '\u06f9')
           for c in raw):
        return False, f"'{raw}' contains digits that are not supported. Use 0-9 or Arabic digits", ""

    # 3. Normalize (Arabic digits → Latin, strip non-digits, strip leading zeros,
    #    strip domestic trunk prefix after country code)
    normalized = normalize_phone(raw)

    # 4. No digits survived normalization (e.g. "abc", "---", "...")
    if not normalized:
        return False, f"'{raw}' is not a valid phone number, no digits found", ""

    # 5. Too short: any real phone number is at least 7 digits
    if len(normalized) < 7:
        return False, (
            f"'{raw}' is too short to be a valid phone number "
            f"({len(normalized)} digit{'s' if len(normalized) != 1 else ''}, minimum is 7)"
        ), normalized

    # 6. Too long: E.164 international standard allows a maximum of 15 digits
    if len(normalized) > 15:
        return False, (
            f"'{raw}' is too long to be a valid phone number "
            f"({len(normalized)} digits, maximum is 15)"
        ), normalized

    # 7. Country-specific format validation (length + mobile prefix)
    format_valid, format_error = validate_phone_format(normalized)
    if not format_valid:
        # A Kuwait number typed without 965 looks like the start of another country's number
        if (len(normalized) == 8 and normalized[0] in "4569"
                and "+" not in raw and not raw.startswith(("00", "\u0660\u0660", "\u06f0\u06f0"))):
            return False, (
                f"'{raw}' has no country code or is not complete. "
                "For a Kuwait number add 965 in front, for example 965XXXXXXXX"
            ), normalized
        return False, format_error, normalized

    return True, None, normalized


# ── Message cleaning helpers (module-level to avoid per-call redefinition) ────

# Hidden / invisible characters that break SMS delivery
_HIDDEN_CHARS: frozenset = frozenset({
    '\u200B',  # zero-width space
    '\u200C',  # zero-width non-joiner
    '\u200D',  # zero-width joiner
    '\u2060',  # word joiner
    '\u00AD',  # soft hyphen
    '\uFEFF',  # BOM / zero-width no-break space
    '\uFFFC',  # object replacement character
})


def _char_is_sms_safe(cp: int) -> bool:
    """Return False for emoji and pictographic codepoints that break SMS delivery."""
    return not (
        0x1F600 <= cp <= 0x1F64F    # emoticons
        or 0x1F300 <= cp <= 0x1F5FF # misc symbols and pictographs
        or 0x1F680 <= cp <= 0x1F6FF # transport and map
        or 0x1F700 <= cp <= 0x1F77F # alchemical symbols
        or 0x1F780 <= cp <= 0x1F7FF # geometric shapes extended
        or 0x1F800 <= cp <= 0x1F8FF # supplemental arrows-C
        or 0x1F900 <= cp <= 0x1F9FF # supplemental symbols and pictographs
        or 0x1FA00 <= cp <= 0x1FA6F # chess symbols
        or 0x1FA70 <= cp <= 0x1FAFF # symbols and pictographs extended-A
        or 0x2600 <= cp <= 0x26FF   # miscellaneous symbols
        or 0x2700 <= cp <= 0x27BF   # dingbats
        or 0xFE00 <= cp <= 0xFE0F   # variation selectors
        # Extended emoji ranges
        or 0x1F000 <= cp <= 0x1F0FF # mahjong tiles + playing cards
        or 0x1F1E0 <= cp <= 0x1F1FF # regional indicator symbols (country flags)
        or cp == 0x20E3             # combining enclosing keycap (1️⃣ 2️⃣ etc.)
        or 0x231A <= cp <= 0x231B   # watch, hourglass
        or 0x23E9 <= cp <= 0x23FA   # media buttons, clocks
        or 0x25FD <= cp <= 0x25FE   # small squares
        or 0x2B1B <= cp <= 0x2B1C   # large squares
        or cp in (0x2B50, 0x2B55)   # star, circle
        or 0xE0000 <= cp <= 0xE007F # tags block (subdivision flags e.g. 🏴󠁧󠁢󠁥󠁮󠁧󠁿)
    )


# ── Message cleaning ──────────────────────────────────────────────────────────

def _strip_tags(text: str) -> str:
    """
    Remove HTML tags in one pass.

    "<" opens a tag before a letter, "/" + letter, "!" or "?", so "1 < 2" is kept.
    Checked at every ">" on the text kept so far, so removing one tag cannot leave another.
    """
    out: list = []
    start = -1  # position in out of the first open tag
    for c in text:
        if c == '>' and start >= 0:
            del out[start:]
            start = -1
            continue
        out.append(c)
        if start < 0 and len(out) > 1:
            if c in '!?' and out[-2] == '<':
                start = len(out) - 2
            elif c.isascii() and c.isalpha():
                if out[-2] == '<':
                    start = len(out) - 2
                elif len(out) > 2 and out[-2] == '/' and out[-3] == '<':
                    start = len(out) - 3
    return ''.join(out)


def clean_message(text: str) -> str:
    """
    Clean SMS message text before sending to kwtSMS.

    Called automatically by KwtSMS.send(). No manual call needed.

    Strips content that silently breaks delivery:
    - Arabic-Indic / Extended Arabic-Indic digits → Latin digits
    - Emojis and pictographic symbols (silently stuck in queue), including:
      flags (regional indicators + tags block), keycap (U+20E3),
      mahjong/playing card tiles, and all standard emoji ranges
    - Hidden control characters: BOM, zero-width space, soft hyphen, etc.
    - HTML tags (causes ERR027)

    Does NOT strip Arabic letters. Arabic text is fully supported.
    Returns "" if the entire message was emoji or invisible characters.
    """
    # 1. Convert Arabic-Indic digits (٠١٢٣٤٥٦٧٨٩) and
    #    Extended Arabic-Indic / Persian digits (۰۱۲۳۴۵۶۷۸۹) to Latin
    text = text.translate(str.maketrans(
        '٠١٢٣٤٥٦٧٨٩'
        '۰۱۲۳۴۵۶۷۸۹',
        '01234567890123456789'
    ))

    text = text.replace('\r\n', '\n').replace('\r', '\n')

    # 2. Remove emojis and pictographic characters across major Unicode ranges
    text = ''.join(c for c in text if _char_is_sms_safe(ord(c)))

    # 3. Strip specific hidden / invisible characters by codepoint
    text = ''.join(c for c in text if c not in _HIDDEN_CHARS)

    # 4. Strip remaining Unicode control characters (Cc/Cf),
    #    preserving \n and \t which SMS supports
    text = ''.join(
        c for c in text
        if c in ('\n', '\t') or unicodedata.category(c) not in ('Cc', 'Cf')
    )

    # 5. Strip HTML tags last: a removed character can sit inside a tag
    return _strip_tags(text)


# ── Webhook parser ────────────────────────────────────────────────────────────

def parse_webhook(payload) -> dict:
    """
    Parse a kwtSMS delivery receipt webhook payload.

    kwtSMS POSTs delivery receipts to your webhook URL as a JSON body.
    Pass the parsed JSON dict to this function.

    Returns:
        ok=True:  {"ok": True, "msg_id": "...", "phone": "...",
                   "status": "DELIVERED", "delivered_at": 1700000000, "raw": {...}}
        ok=False: {"ok": False, "error": "..."}

    Known status values: DELIVERED, FAILED, PENDING, REJECTED
    """
    if not isinstance(payload, dict):
        return {"ok": False, "error": "Payload must be a JSON object (dict)"}

    required = ("msg-id", "status")
    for field in required:
        if field not in payload:
            return {"ok": False, "error": f"Missing required field: {field!r}"}

    return {
        "ok":           True,
        "msg_id":       payload.get("msg-id"),
        "phone":        payload.get("mobile", ""),
        "status":       payload.get("status"),
        "delivered_at": payload.get("delivered-at"),
        "raw":          payload,
    }


# ── .env loader ───────────────────────────────────────────────────────────────

def _load_env_file(env_file: str = ".env") -> dict:
    """Load key=value pairs from a .env file. Returns empty dict if not found."""
    env: dict = {}
    try:
        with open(env_file, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, _, value = line.partition("=")
                    val = value.strip()
                    # Strip one matching outer quote pair only (prevents mixed-quote corruption)
                    if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                        val = val[1:-1]
                    env[key.strip()] = val
    except FileNotFoundError:
        pass
    return env


# ── JSONL logger ──────────────────────────────────────────────────────────────

def _write_log(log_file: str, entry: dict) -> None:
    """Append a JSONL log entry. Never raises. Logging must not break main flow."""
    if not log_file:
        return
    try:
        with open(log_file, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


# ── User-Agent ────────────────────────────────────────────────────────────────

def _build_user_agent(app_name: str = "") -> str:
    """
    Build the User-Agent "[app token ]kwtsms-python/<version>".

    The app token is caller input: anything outside printable ASCII is removed
    (CR/LF would split the header, non-ASCII cannot be encoded in it), spaces
    become '-', leading/trailing '-' are trimmed, and it is cut to 64 characters.
    Added so kwtSMS can count accounts per integration.
    """
    from kwtsms import __version__  # late import: kwtsms/__init__.py imports this module
    app = re.sub(r"[^\x20-\x7e]+", "", app_name or "")
    app = re.sub(r"\s+", "-", app.strip()).strip("-")[:64]
    lib = "kwtsms-python/" + __version__
    return f"{app} {lib}" if app else lib


# Unknown outcome ---

UNKNOWN_OUTCOME_ACTION = (
    "The message may have been accepted. Check the Sending Queue or message "
    "reports in your kwtSMS account before you send it again."
)
CLIENT_REF_MAX_LEN = 128
CLIENT_REF_MAX_ENTRIES = 1000


class UnknownOutcomeError(RuntimeError):
    """A send failed after the request may have reached kwtSMS; it may have been accepted."""


# A reset while the request is being written: the server may already have it.
_MID_REQUEST_ERRORS = (ConnectionResetError, BrokenPipeError, ConnectionAbortedError)


def _unknown_outcome_result(description: str) -> dict:
    return {
        "result":      "ERROR",
        "code":        "UNKNOWN_OUTCOME",
        "description": description,
        "action":      UNKNOWN_OUTCOME_ACTION,
    }


def _network_result(description: str) -> dict:
    return {
        "result":      "ERROR",
        "code":        "NETWORK",
        "description": description,
        "action":      "Check your internet connection and try again.",
    }


def _reference_reused_result() -> dict:
    return {
        "result":      "ERROR",
        "code":        "REFERENCE_REUSED",
        "description": "This client reference was already used for a different message.",
        "action":      "Use a new reference for each new message.",
    }


def _content_hash(numbers: List[str], message: str, sender: str, test: str) -> str:
    """Fingerprint of what a send would deliver; number order and duplicates do not matter."""
    content = json.dumps([sorted(set(numbers)), message, sender, test])
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _is_verdict(data, status: int) -> bool:
    """True when the reply to a send says what happened. A redirect or a null result says nothing."""
    if not isinstance(data, dict) or data.get("result") is None or 300 <= status < 400:
        return False
    # A server error counts only when kwtSMS names it.
    return status < 500 or (data["result"] == "ERROR" and str(data.get("code", "")).startswith("ERR"))


def _failure_result(exc: RuntimeError) -> dict:
    """Map a request failure to the error result the caller sees."""
    if isinstance(exc, UnknownOutcomeError):
        return _unknown_outcome_result(str(exc))
    return _network_result(str(exc))


# ── HTTP request ──────────────────────────────────────────────────────────────

# user_agent parameter added, sent on every call.
def _request(endpoint: str, payload: dict, log_file: str = "", user_agent: str = "") -> dict:
    """
    POST to a kwtSMS REST/JSON API endpoint.

    - Always sets Content-Type and Accept: application/json
    - Strips password from log entry
    - Returns parsed JSON dict
    - Raises RuntimeError on network / HTTP / parse failure
    """
    url = BASE_URL + endpoint + "/"
    body = json.dumps(payload).encode("utf-8")
    req = Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            # kwtsms-python/<version>, app token first when given.
            "User-Agent": user_agent or _build_user_agent(),
        },
        method="POST",
    )
    if endpoint == "send":
        # Follow no redirect: urllib sees its redirect limit as reached and raises HTTPError instead.
        # Set on the request, so an opener installed by the application (a proxy) still applies.
        req.redirect_dict = {i: 1 for i in range(HTTPRedirectHandler.max_redirections)}

    safe_payload = {k: ("***" if k == "password" else v) for k, v in payload.items()}
    log_entry = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "endpoint": endpoint,
        "request": safe_payload,
        "response": None,
        "ok": False,
        "error": None,
    }

    try:
        with urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            data = json.loads(raw)
            log_entry["response"] = data
            # A gateway or proxy answer is not a verdict on a send; other calls only need an object.
            if not (_is_verdict(data, 200) if endpoint == "send" else isinstance(data, dict)):
                err = "Unexpected reply from kwtSMS API"
                log_entry["error"] = err
                _write_log(log_file, log_entry)
                raise (UnknownOutcomeError if endpoint == "send" else RuntimeError)(err)
            log_entry["ok"] = data.get("result") == "OK"
            _write_log(log_file, log_entry)
            return data

    except HTTPError as e:
        # kwtSMS returns JSON error details (e.g. ERR003) in the 4xx response body.
        # Try to parse it: if it succeeds, return the JSON dict like a normal error
        # response instead of raising, so callers get a consistent dict every time.
        try:
            if endpoint == "send" and 300 <= e.code < 400:
                raise ValueError("a redirect is not an answer to a send")
            err_body = e.read().decode("utf-8")
            data = json.loads(err_body)
            if _is_verdict(data, e.code) if endpoint == "send" else isinstance(data, dict):
                log_entry["response"] = data
                log_entry["ok"] = False
                _write_log(log_file, log_entry)
                return data
        except Exception:
            pass
        # Body was not a usable reply, fall back to a plain HTTP error
        err = f"HTTP {e.code}: {e.reason}"
        log_entry["error"] = err
        _write_log(log_file, log_entry)
        # A server answered a send without a usable body: the send may have been accepted.
        raise (UnknownOutcomeError if endpoint == "send" else RuntimeError)(err) from e

    except URLError as e:
        err = f"Network error: {e.reason}"
        log_entry["error"] = err
        _write_log(log_file, log_entry)
        # urllib wraps connect and request-write failures in URLError; only a reset mid-write is in doubt.
        if endpoint == "send" and isinstance(e.reason, _MID_REQUEST_ERRORS):
            raise UnknownOutcomeError(err) from e
        raise RuntimeError(err) from e

    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        err = f"Invalid JSON response: {e}"
        log_entry["error"] = err
        _write_log(log_file, log_entry)
        raise (UnknownOutcomeError if endpoint == "send" else RuntimeError)(err) from e

    except (OSError, http.client.HTTPException) as e:
        # Read timeout, reset or early close after the request was written: never let it escape.
        err = f"Network error: {type(e).__name__}: {e}"
        log_entry["error"] = err
        _write_log(log_file, log_entry)
        raise (UnknownOutcomeError if endpoint == "send" else RuntimeError)(err) from e


# ── KwtSMS class ──────────────────────────────────────────────────────────────

class KwtSMS:
    """
    kwtSMS API client. Zero external dependencies. Python 3.8+

    Server timezone: Asia/Kuwait (GMT+3).
    unix-timestamp values in API responses are GMT+3 server time, not UTC.
    Log timestamps written by this client are always UTC ISO-8601.

    Quick start:
        sms = KwtSMS.from_env()
        ok, balance, err = sms.verify()
        result = sms.send("965XXXXXXXX", "Your OTP for MYAPP is: 123456")
        result = sms.send("965XXXXXXXX", "Hello", sender="OTHER-ID")
        report = sms.validate(["965XXXXXXXX", "+96512345678"])
        balance = sms.balance()
    """

    def __init__(
        self,
        username: str,
        password: str,
        sender_id: str = "KWT-SMS",
        test_mode: bool = False,
        log_file: str = "",
        app_name: str = "",
    ):
        """
        Args:
            username:  API username (not your account phone number).
            password:  API password.
            sender_id: Sender ID shown on recipient's phone. Defaults to "KWT-SMS"
                       which is fine for testing but MUST be replaced with your
                       private registered sender ID before going live.
            test_mode: When True, messages are queued but not delivered and no
                       credits are consumed. Safe for development. Default False.
            log_file:  Path to JSONL log file. Set to "" to disable logging.
            app_name:  Optional product token of the calling app or plugin, e.g.
                       "kwtsms-wordpress/3.5.2", sent before the library token
                       in the User-Agent.
        """
        if not username or not password:
            raise ValueError("username and password are required")
        # identify the caller to the API (name and version only, no personal data).
        self.user_agent = _build_user_agent(app_name)
        self.username = username
        self.password = password
        self.sender_id = sender_id
        self.test_mode = test_mode
        self.log_file = log_file
        self._cached_balance: Optional[float] = None
        self._cached_purchased: Optional[float] = None
        # In-process client_ref memory: ref -> (state, result, content hash). Never sent to the API.
        self._refs: "OrderedDict[str, tuple]" = OrderedDict()
        self._refs_lock = threading.Lock()

    def __repr__(self) -> str:
        return (
            f"KwtSMS(username={self.username!r}, password='***', "
            f"sender_id={self.sender_id!r}, test_mode={self.test_mode!r})"
        )

    @classmethod
    def from_env(cls, env_file: str = ".env") -> "KwtSMS":
        """
        Load credentials from environment variables, falling back to .env file.

        Required env vars:
            KWTSMS_USERNAME   : API username (not your account phone number)
            KWTSMS_PASSWORD   : API password

        Optional env vars:
            KWTSMS_SENDER_ID  : Sender ID (default: "KWT-SMS", fine for testing)
            KWTSMS_TEST_MODE  : "1" or "true" (also yes, on) to queue without delivering (default: "0")
            KWTSMS_LOG_FILE   : JSONL log path (default: empty, no log file)
        """
        file_env = _load_env_file(env_file)

        def get(key: str, default: str = "") -> str:
            # Use `is not None` so an explicit empty string (e.g. KWTSMS_LOG_FILE="")
            # is honored rather than falling through to the .env value or default.
            val = os.environ.get(key)
            if val is not None:
                return val
            val = file_env.get(key)
            if val is not None:
                return val
            return default

        username  = get("KWTSMS_USERNAME")
        password  = get("KWTSMS_PASSWORD")
        sender_id = get("KWTSMS_SENDER_ID", "KWT-SMS")
        test_mode = _env_flag(get("KWTSMS_TEST_MODE", "0"))  # was == "1"
        log_file  = get("KWTSMS_LOG_FILE", "")

        missing = [k for k, v in {
            "KWTSMS_USERNAME": username,
            "KWTSMS_PASSWORD": password,
        }.items() if not v]
        if missing:
            raise ValueError(f"Missing credentials: {', '.join(missing)}")

        return cls(username, password, sender_id, test_mode, log_file)

    @property
    def purchased(self) -> Optional[float]:
        """Purchased balance as returned by the last verify() or balance() call. None before first call."""
        return self._cached_purchased

    def _creds(self) -> dict:
        return {"username": self.username, "password": self.password}

    # ── verify ────────────────────────────────────────────────────────────────

    def verify(self) -> tuple:
        """
        Test credentials by calling /balance/.
        Returns: (ok: bool, balance: float | None, error: str | None)

        On failure, error includes both the API description and the action to take,
        e.g. "Authentication error... → Wrong API username or password. Check KWTSMS_..."
        """
        try:
            data = _prefer_exact(_request("balance", self._creds(), self.log_file, user_agent=self.user_agent))  # UA; prefer *-exact credit fields
            if data.get("result") == "OK":
                self._cached_balance = float(data.get("available", 0))
                self._cached_purchased = float(data.get("purchased", 0))
                return True, self._cached_balance, None
            data = _enrich_error(data)
            description = data.get("description", data.get("code", "Unknown error"))
            action = data.get("action")
            error = f"{description} → {action}" if action else description
            return False, None, error
        except RuntimeError as e:
            return False, None, str(e)

    # ── balance ───────────────────────────────────────────────────────────────

    def balance(self) -> Optional[float]:
        """
        Get current balance via /balance/ API call.
        Returns None on error (returns cached value if available).
        Also updated automatically after every successful send().
        """
        ok, bal, _ = self.verify()
        return bal if ok else self._cached_balance

    # ── status ────────────────────────────────────────────────────────────────

    def status(self, msg_id: str) -> dict:
        """
        Get delivery status for a sent message via /report/.

        Args:
            msg_id: The message ID returned by send() in result["msg-id"].

        Returns:
            OK:    {"result": "OK", "msg-id": "...", "status": "DELIVERED", ...}
            ERROR: {"result": "ERROR", "code": "ERR020", "description": "...", "action": "..."}

        Common error codes:
            ERR019: No delivery reports found
            ERR020: Message ID does not exist
            ERR021: Report not ready yet
            ERR022: Try again after 24 hours
        """
        try:
            data = _request("report", {**self._creds(), "msgid": msg_id}, self.log_file, user_agent=self.user_agent)  # UA
        except RuntimeError as e:
            return {"result": "ERROR", "code": "NETWORK", "description": str(e),
                    "action": "Check your internet connection and try again."}
        return _enrich_error(data)

    # ── senderids ─────────────────────────────────────────────────────────────

    def senderids(self) -> dict:
        """
        List sender IDs registered on this account via /senderid/.

        Returns a consistent dict. Never raises, never crashes.

        OK:    {"result": "OK",    "senderids": ["KWT-SMS", "MY-APP"]}
        ERROR: {"result": "ERROR", "code": "ERR003", "description": "...", "action": "..."}

        Example:
            result = sms.senderids()
            if result["result"] == "OK":
                print(result["senderids"])
            else:
                print(result["action"])
        """
        try:
            data = _request("senderid", self._creds(), self.log_file, user_agent=self.user_agent)  # UA
        except RuntimeError as e:
            return {"result": "ERROR", "code": "NETWORK", "description": str(e),
                    "action": "Check your internet connection and try again."}
        if data.get("result") == "OK":
            return {"result": "OK", "senderids": data.get("senderid", [])}
        return _enrich_error(data)

    # ── coverage ──────────────────────────────────────────────────────────────

    def coverage(self) -> dict:
        """
        List active country prefixes via /coverage/.

        Returns the full API response dict. On error the dict includes an
        'action' field with guidance (ERR033 = no active coverage).

        Example:
            result = sms.coverage()
            if result["result"] == "OK":
                print(result)  # country prefix data
            else:
                print(result["action"])
        """
        try:
            data = _request("coverage", self._creds(), self.log_file, user_agent=self.user_agent)  # UA
        except RuntimeError as e:
            return {"result": "ERROR", "code": "NETWORK", "description": str(e),
                    "action": "Check your internet connection and try again."}
        return _enrich_error(data)

    # ── validate ──────────────────────────────────────────────────────────────

    def validate(self, phones: List[str]) -> dict:
        """
        Validate and normalize phone numbers via /validate/.

        Numbers that fail local validation (empty, email, too short, too long, no digits)
        are rejected immediately with a clear error, before any API call is made.
        Numbers that pass local validation are sent to the kwtSMS /validate/ endpoint.

        Returns:
            {
                "ok":       [...],  # valid and routable (from API)
                "er":       [...],  # format error (from API + locally rejected)
                "nr":       [...],  # no route: country not activated on account
                "raw":      {...},  # full API response, or None if no API call was made
                "error":    None,   # set if the entire API call failed
                "rejected": [...],  # locally rejected numbers with specific error messages
                                    # e.g. [{"input": "abc", "error": "'abc' is not a valid..."}]
            }
        """
        valid_normalized: List[str] = []
        pre_rejected: List[dict] = []

        for raw in phones:
            is_valid, error, normalized = validate_phone_input(str(raw))
            if is_valid:
                valid_normalized.append(normalized)
            else:
                pre_rejected.append({"input": str(raw), "error": error})

        result: dict = {
            "ok":       [],
            "er":       [r["input"] for r in pre_rejected],
            "nr":       [],
            "raw":      None,
            "error":    None,
            "rejected": pre_rejected,
        }

        if not valid_normalized:
            result["error"] = (
                pre_rejected[0]["error"] if len(pre_rejected) == 1
                else f"All {len(pre_rejected)} phone numbers failed validation"
            )
            return result

        payload = {**self._creds(), "mobile": ",".join(valid_normalized)}
        try:
            data = _request("validate", payload, self.log_file, user_agent=self.user_agent)  # UA
            if data.get("result") == "OK":
                mobile = data.get("mobile", {})
                result["ok"]  = mobile.get("OK", [])
                result["er"]  = mobile.get("ER", []) + result["er"]
                result["nr"]  = mobile.get("NR", [])
                result["raw"] = data
            else:
                data = _enrich_error(data)
                result["er"]    = valid_normalized + result["er"]
                result["raw"]   = data
                result["error"] = data.get("description", data.get("code"))
                if data.get("action"):
                    result["error"] = f"{result['error']} → {data['action']}"
        except RuntimeError as e:
            result["er"]    = valid_normalized + result["er"]
            result["error"] = str(e)

        return result

    # ── send ──────────────────────────────────────────────────────────────────

    def send(
        self,
        mobile: Union[str, List[str]],
        message: str,
        sender: Optional[str] = None,
        client_ref: Optional[str] = None,
    ) -> dict:
        """
        Send SMS to one or more numbers.

        Args:
            mobile:  Phone number string or list of strings. Normalized automatically
                     (strips +, 00, spaces, dashes, Arabic/Hindi digits).
            message: SMS text. Cleaned automatically (strips emojis, hidden chars,
                     HTML, converts Arabic/Hindi digits to Latin).
            sender:  Optional Sender ID for this call only. Overrides self.sender_id.
                     Defaults to self.sender_id (from constructor / .env).
            client_ref: Optional reference (max 128 chars) for up to 500 numbers. A repeat of the same
                     reference in this process is not sent again. Never sent to the API.

        Returns for ≤500 numbers (raw API response):
            OK:    {"result":"OK", "msg-id":"...", "numbers":1,
                    "points-charged":1, "balance-after":180, "unix-timestamp":...}
            ERROR: {"result":"ERROR", "code":"ERR...", "description":"..."}

        Returns for >500 numbers (aggregated bulk result):
            OK:      {"result":"OK",      "bulk":True, "batches":2, "msg-ids":[...],
                      "numbers":950, "points-charged":950, "balance-after":175, "errors":[]}
            PARTIAL: {"result":"PARTIAL", "bulk":True, ...}
            ERROR:   {"result":"ERROR",   "bulk":True, ...}

        Note: result["unix-timestamp"] is GMT+3 server time. Log entries use UTC.
        """
        effective_sender = sender or self.sender_id

        if client_ref is not None and (not isinstance(client_ref, str) or not client_ref
                                       or len(client_ref) > CLIENT_REF_MAX_LEN):
            return _enrich_error({
                "result":      "ERROR",
                "code":        "ERR_INVALID_INPUT",
                "description": f"client_ref must be 1 to {CLIENT_REF_MAX_LEN} characters. Nothing was sent.",
            })

        raw_list = mobile if isinstance(mobile, list) else [mobile]

        valid_numbers: List[str] = []
        invalid: List[dict] = []

        for raw in raw_list:
            is_valid, error, normalized = validate_phone_input(str(raw))
            if is_valid:
                valid_numbers.append(normalized)
            else:
                invalid.append({"input": str(raw), "error": error})

        if not valid_numbers:
            # Every number failed local validation. Return a clear error, never crash
            description = (
                invalid[0]["error"] if len(invalid) == 1
                else f"All {len(invalid)} phone numbers are invalid"
            )
            return _enrich_error({
                "result":      "ERROR",
                "code":        "ERR_INVALID_INPUT",
                "description": description,
                "invalid":     invalid,
            })

        # Clean message before routing so both paths see the same cleaned text,
        # and so an emoji-only message is caught locally before any API call.
        cleaned_message = clean_message(message)
        if not cleaned_message:
            return _enrich_error({
                "result":      "ERROR",
                "code":        "ERR009",
                "description": "Message is empty after cleaning (contained only emojis or invisible characters).",
            })

        if client_ref is not None and len(valid_numbers) > 500:
            return _enrich_error({
                "result":      "ERROR",
                "code":        "ERR_INVALID_INPUT",
                "description": "client_ref works for at most 500 numbers per call. Nothing was sent.",
            })

        if len(valid_numbers) > 500:
            result = self._send_bulk(valid_numbers, cleaned_message, effective_sender)
        else:
            payload = {
                **self._creds(),
                "sender":  effective_sender,
                "mobile":  ",".join(valid_numbers),
                "message": cleaned_message,
                "test":    "1" if self.test_mode else "0",
            }
            if client_ref is not None:
                content = _content_hash(valid_numbers, cleaned_message, effective_sender, payload["test"])
                early = self._ref_begin(client_ref, content)
                if early is not None:
                    return early
            try:
                result = _prefer_exact(_request("send", payload, self.log_file, user_agent=self.user_agent))  # UA; prefer *-exact credit fields
            except RuntimeError as e:
                result = _failure_result(e)
                if client_ref is not None:
                    self._ref_end(client_ref, result)
                return result
            except BaseException:
                # Interrupted mid-send: the request may be out, so the reference must not stay running or go free.
                if client_ref is not None:
                    self._ref_end(client_ref, _unknown_outcome_result("The send was interrupted."))
                raise
            if result.get("result") == "OK" and "balance-after" in result:
                self._cached_balance = float(result["balance-after"])
            else:
                result = _enrich_error(result)
            if client_ref is not None:
                self._ref_end(client_ref, result)

        # If some numbers were skipped, attach them so the caller knows
        if invalid:
            result["invalid"] = invalid

        return result

    # client_ref memory ---

    def _ref_begin(self, ref: str, content: str) -> Optional[dict]:
        """Claim a reference. Returns a result to hand back (nothing is sent), or None to go ahead."""
        with self._refs_lock:
            entry = self._refs.get(ref)
            if entry is None:
                self._refs[ref] = ("pending", None, content)
                # Drop the oldest finished ones only: a running send must keep its reference.
                while len(self._refs) > CLIENT_REF_MAX_ENTRIES:
                    oldest = next((k for k, v in self._refs.items() if v[0] == "done"), None)
                    if oldest is None:
                        break
                    del self._refs[oldest]
                return None
            state, stored, first_content = entry
            if content != first_content:
                return _reference_reused_result()
            if state == "pending":
                return {
                    "result":      "ERROR",
                    "code":        "SEND_IN_PROGRESS",
                    "description": "A send with this client_ref is still running. Nothing was sent.",
                    "action":      "Wait for the first send to finish before you use this client_ref again.",
                }
            out = copy.deepcopy(stored)
            if out.get("result") == "OK":
                out["already_sent"] = True
                out["note"] = "Already sent with this client_ref. Nothing was sent again."
            return out

    def _ref_end(self, ref: str, result: dict) -> None:
        """Keep an OK or unknown result for the reference; forget it after any other error."""
        with self._refs_lock:
            if result.get("result") == "OK" or result.get("code") == "UNKNOWN_OUTCOME":
                if ref in self._refs:
                    self._refs[ref] = ("done", copy.deepcopy(result), self._refs[ref][2])
            else:
                self._refs.pop(ref, None)

    # ── send_with_retry ───────────────────────────────────────────────────────

    def send_with_retry(
        self,
        mobile: Union[str, List[str]],
        message: str,
        sender: Optional[str] = None,
        max_retries: int = 0,
        wait_seconds: float = 10,
    ) -> dict:
        """
        Send SMS, optionally retrying on ERR028 (duplicate SMS protection).

        ERR028 is opt-in per account (Duplicate SMS protection in the account's
        API settings). When it is on and any number in the request was sent the
        same message within the account's window (10 seconds by default,
        configurable per account), the whole request is rejected and nothing is
        charged. Retry is off by default: ERR028 is returned to the caller like
        any other error unless max_retries > 0. Set wait_seconds to your
        account's window. All other errors are returned immediately.

        Args:
            mobile:       phone number(s) to send to
            message:      message text
            sender:       Sender ID override (uses default if not given)
            max_retries:  ERR028 retries after the first attempt (default 0, no retry)
            wait_seconds: seconds to wait before each retry (default 10, the API default window)

        Returns:
            Same dict shape as send(). Never raises.
        """
        # retry off by default and wait is a parameter (default 10), was a
        # hardcoded 3 retries x 16 s. ERR028 is opt-in with a per-account window, not a fixed 15 s.
        result = self.send(mobile, message, sender=sender)
        retries = 0
        while result.get("code") == "ERR028" and retries < max_retries:
            time.sleep(wait_seconds)
            result = self.send(mobile, message, sender=sender)
            retries += 1
        return result

    # ── _send_bulk ────────────────────────────────────────────────────────────

    def _send_bulk(self, numbers: List[str], message: str, sender: str) -> dict:
        """
        Internal: send to >500 pre-normalized numbers in batches of 500.
        Called automatically by send(). Do not call directly.

        Rate: 0.5s between batches (≤ 2 req/sec, within kwtSMS safe limit).
        ERR013 (queue full): retries up to 3× with 30s / 60s / 120s backoff.
        """
        BATCH_SIZE   = 500
        BATCH_DELAY  = 0.5
        ERR013_WAIT  = [30, 60, 120]

        batches = [numbers[i:i + BATCH_SIZE] for i in range(0, len(numbers), BATCH_SIZE)]
        total_batches = len(batches)

        msg_ids:      List[str]  = []
        errors:       List[dict] = []
        blocked:      list = []
        total_nums   = 0
        total_pts    = Decimal(0)
        last_balance: Optional[float] = None

        for i, batch in enumerate(batches):
            payload = {
                **self._creds(),
                "sender":  sender,
                "mobile":  ",".join(batch),
                "message": message,
                "test":    "1" if self.test_mode else "0",
            }

            data = None
            for attempt, wait in enumerate([0] + ERR013_WAIT):
                if wait:
                    time.sleep(wait)
                try:
                    data = _prefer_exact(_request("send", payload, self.log_file, user_agent=self.user_agent))  # UA; prefer *-exact credit fields
                except RuntimeError as e:
                    # An unknown chunk is reported and never retried; the next chunk still goes.
                    code = "UNKNOWN_OUTCOME" if isinstance(e, UnknownOutcomeError) else "NETWORK"
                    errors.append({"batch": i + 1, "code": code, "description": str(e)})
                    data = None
                    break
                if data.get("code") != "ERR013" or attempt == len(ERR013_WAIT):
                    break

            if data and data.get("result") == "OK":
                msg_ids.append(data.get("msg-id", ""))
                total_nums += int(data.get("numbers", len(batch)))
                # float, the API may return decimal credits; int() cut 1.5 to 1
                # Decimal sum: float addition of fractional credits drifts (0.1 + 0.2).
                total_pts  += Decimal(str(data.get("points-charged", 0)))
                if isinstance(data.get("blocked-numbers"), list):
                    blocked.extend(data["blocked-numbers"])
                if "balance-after" in data:
                    last_balance = float(data["balance-after"])
                    self._cached_balance = last_balance
            elif data and data.get("result") == "ERROR":
                errors.append({
                    "batch":       i + 1,
                    "code":        data.get("code"),
                    "description": data.get("description"),
                })

            if i < total_batches - 1:
                time.sleep(BATCH_DELAY)

        ok_count = len(msg_ids)
        if ok_count == total_batches:
            overall = "OK"
        elif ok_count == 0:
            overall = "ERROR"
        else:
            overall = "PARTIAL"

        out = {
            "result":         overall,
            "bulk":           True,
            "batches":        total_batches,
            "numbers":        total_nums,
            # whole totals stay int as before
            "points-charged": int(total_pts) if total_pts == total_pts.to_integral_value() else float(total_pts),
            "balance-after":  last_balance,
            "msg-ids":        msg_ids,
            "errors":         errors,
        }
        # Nothing confirmed, but a lost batch may have been accepted: not a plain failure.
        if ok_count == 0:
            lost = next((e for e in errors if e["code"] == "UNKNOWN_OUTCOME"), None)
            if lost is not None:
                out.update(_unknown_outcome_result(lost["description"]))
        if blocked:
            out["blocked-numbers"] = blocked
        return out
