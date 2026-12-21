"""Channel-name helpers: turning driver channel names into driver names.

Driver channels are named like "22933_tymir-dewitt-au" or
"25929-christopher-holman-au": a leading 5-digit id, the driver's first
and last name, then a short market/region code (au, au2, au9+, amngs, chaura,
ch, eb, dt2, ...). This module extracts the driver name ("Tymir Dewitt")
so the pipeline can match it against [Name]-prefixed driver messages
(case-insensitively). Names are user-editable per channel in the UI.
"""
import re

# Leading number plus its separator: "22933_" or "25929-"
_LEADING_NUM = re.compile(r"^\d+\s*[_-]\s*")
# Exactly a 5-digit order/driver id at the start, not followed by more
# digits: "22933_..." matches; "2024-notes" (4 digits) and "229331_..."
# (6 digits) do not.
_FIVE_DIGIT_ID = re.compile(r"^\d{5}(?!\d)")
# A trailing market/region code: short, mostly lowercase, may end in digits
# and/or a '+': au, au2, au4, au9+, ch, eb, dt2, amngs, amongus, chaura.
_CODE_WORD = re.compile(r"^[a-z]{1,7}\d*\+?$")


def is_driver_channel_name(name: str) -> bool:
    """True when the channel name starts with a 5-digit number — the
    driver-channel convention (order/driver id first, e.g.
    "22933_tymir-dewitt-au"). Names led by any other number of digits
    (e.g. "2024-warehouse-notes" or a 6-digit id) are NOT driver
    channels and are never auto-added."""
    return bool(name) and bool(_FIVE_DIGIT_ID.match(name.strip()))


def extract_driver_name(name: str) -> str:
    """'22933_tymir-dewitt-au' -> 'Tymir Dewitt'.

    Rules:
      * strip the leading number and its separator,
      * split the rest on '-' and '_',
      * drop a trailing market code ONLY when at least two name words
        remain (so "12345_john-doe" keeps "John Doe" and the code-less
        forms are untouched),
      * title-case the words. Non-name junk (e.g. "365-truck-repair5")
        is left as-is — the user can edit any driver name in the UI.
    """
    if not name:
        return ""
    words = [w for w in re.split(r"[-_]+", _LEADING_NUM.sub("", name.strip()))
             if w]
    if len(words) >= 3 and _CODE_WORD.match(words[-1].lower()):
        words = words[:-1]
    if not words:
        return ""
    return " ".join(w[:1].upper() + w[1:] for w in words)
