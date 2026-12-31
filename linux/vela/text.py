"""Make text from the directory, a stream, or a file safe to show."""

from __future__ import annotations

import unicodedata

# Characters that reorder the text around them, so a name can pass for another.
_BIDI = set("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
_CONTROL = ("Cc", "Cs", "Zl", "Zp")


def has_control(value):
    """True for control characters and lone surrogates."""
    return any(unicodedata.category(ch) in _CONTROL for ch in value)


def clean(value):
    """Controls become spaces, bidi overrides go. A terminal acts on some of them."""
    return "".join(
        " " if unicodedata.category(ch) in _CONTROL else ch for ch in value if ch not in _BIDI
    )


def whole(value):
    """A count such as a bitrate. Zero for anything that is not one, infinity included."""
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0
