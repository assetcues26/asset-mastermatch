"""Stable product key for pending suggestions.

Case, punctuation, spec tokens, and trailing numbers collapse so
``HP Victus``, ``hp victus 15``, and ``HP VICTUS`` share one key.
A different product word (Victus vs Pavilion) stays a different key.
"""

from __future__ import annotations

import re
from typing import Any

from asset_master_match.utils.helpers import normalize_text

# Generic words that show up beside the same product and must not split the key.
_DROP_WORDS = frozenset(
    {
        "laptop",
        "laptops",
        "notebook",
        "notebooks",
        "series",
        "gaming",
        "new",
        "inch",
        "inches",
        "gb",
        "tb",
        "ram",
        "ssd",
        "hdd",
        "gen",
    }
)


def canonical_product_key(value: Any) -> str:
    """Return the normalized product family, or ``\"\"`` when the name is empty."""
    raw = normalize_text(value).casefold()
    if not raw:
        return ""
    tokens = re.sub(r"[^a-z0-9]+", " ", raw).split()
    kept = [tok for tok in tokens if _keep_token(tok)]
    if not kept:
        kept = [tok for tok in tokens if tok]
    return " ".join(kept)


def _keep_token(token: str) -> bool:
    if token in _DROP_WORDS:
        return False
    return not any(ch.isdigit() for ch in token)
