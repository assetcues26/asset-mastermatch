"""Small shared helpers — no secrets, no I/O."""

from __future__ import annotations

import re
from typing import Any

_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# Tokens that contain a run of 6+ digits (serials / invoice ids), not short specs like 12V / 65AH.
_LONG_DIGIT_TOKEN = re.compile(r"\S*\d{6,}\S*")


def to_int_or_none(value: Any) -> int | None:
    """Parse an id-like value. Pinecone metadata numbers often arrive as floats (12.0)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return int(number) if number.is_integer() else None


def normalize_text(value: Any) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def texts_match(a: Any, b: Any) -> bool:
    return normalize_text(a).casefold() == normalize_text(b).casefold()


_HIERARCHY_INVARIANT_WORDS = frozenset(
    {
        "ups",
        "gps",
        "pos",
        "cms",
        "ims",
        "cssd",
        "apst",
        "others",
        "series",
        "species",
        "chassis",
        "works",
        "goods",
        "premises",
        "glass",
        "wireless",
        "stainless",
        "business",
        "process",
        "access",
        "express",
        "address",
        "mattress",
        "compress",
        "apparatus",
        "status",
    }
)
_SHORT_PLURALS = {
    "cars": "car",
    "vans": "van",
    "fans": "fan",
    "beds": "bed",
    "leds": "led",
    "pcs": "pc",
    "acs": "ac",
}


def singularize_hierarchy_token(token: str) -> str:
    """Normalize common plural nouns in AssetClass/Category/SubCategory tokens."""
    tok = token.strip().casefold()
    if not tok or tok in _HIERARCHY_INVARIANT_WORDS:
        return tok
    if tok in _SHORT_PLURALS:
        return _SHORT_PLURALS[tok]
    if len(tok) >= 6 and tok.endswith("ies"):
        return f"{tok[:-3]}y"
    if len(tok) >= 6 and tok.endswith(("ches", "shes", "xes", "zes")):
        return tok[:-2]
    if len(tok) >= 5 and tok.endswith("s") and not tok.endswith(("ss", "us", "is", "os")):
        return tok[:-1]
    return tok


def normalize_hierarchy_label(value: Any) -> str:
    """Canonicalize AssetClass / Category / SubCategory labels for case/punctuation/plural-safe matching."""
    if value is None or isinstance(value, bool):
        return ""
    text = str(value).replace("&", " and ")
    text = re.sub(r"[^a-zA-Z0-9]+", " ", text)
    raw_tokens = re.sub(r"\s+", " ", text).strip().casefold().split()
    return " ".join(singularize_hierarchy_token(tok) for tok in raw_tokens if tok)


def hierarchy_labels_match(a: Any, b: Any) -> bool:
    """True when two non-empty hierarchy labels represent the same class/category/subcategory."""
    na = normalize_hierarchy_label(a)
    nb = normalize_hierarchy_label(b)
    return bool(na and nb and na == nb)


def _toggle_trailing_plural(text: str) -> str | None:
    """Flip trailing noun between singular and plural (e.g. 'Office Equipment' <-> 'Office Equipments')."""
    m = re.match(r"^(.*?)([A-Za-z]{4,})(\.?)$", text)
    if not m:
        return None
    prefix, word, dot = m.groups()
    low = word.casefold()
    if low in _HIERARCHY_INVARIANT_WORDS:
        return None
    if low.endswith("ies") and len(word) >= 6:
        stem = word[:-3]
        rep = f"{stem}Y" if word.isupper() else f"{stem}y"
        return f"{prefix}{rep}{dot}"
    if low.endswith("y") and len(word) >= 5 and low[-2] not in "aeiou":
        stem = word[:-1]
        rep = f"{stem}IES" if word.isupper() else f"{stem}ies"
        return f"{prefix}{rep}{dot}"
    if low.endswith(("ches", "shes", "xes")) and len(word) >= 6:
        return f"{prefix}{word[:-2]}{dot}"
    if low.endswith(("ch", "sh", "x")) and len(word) >= 4:
        rep = f"{word}ES" if word.isupper() else f"{word}es"
        return f"{prefix}{rep}{dot}"
    if low.endswith("s") and not low.endswith(("ss", "us", "is", "os")):
        return f"{prefix}{word[:-1]}{dot}"
    if not low.endswith("s"):
        rep = f"{word}S" if word.isupper() else f"{word}s"
        return f"{prefix}{rep}{dot}"
    return None


def pinecone_text_variants(value: Any, *, max_variants: int = 32) -> list[str]:
    """Generate casing, trailing-dot, '&'/'and', hyphen, and plural variants for Pinecone ``$in``."""
    raw = safe_str(value)
    if not raw:
        return []
    collapsed = normalize_text(raw)
    no_dot = collapsed.rstrip(".").strip()
    seeds: list[str] = []
    for s in (raw, collapsed, no_dot):
        if s and s not in seeds:
            seeds.append(s)

    bases: list[str] = []

    def _push_base(candidate: str) -> None:
        if candidate and candidate not in bases:
            bases.append(candidate)

    for seed in seeds:
        _push_base(seed)
        if "&" in seed:
            _push_base(re.sub(r"\s*&\s*", " & ", seed))
            _push_base(re.sub(r"\s*&\s*", "&", seed))
            _push_base(re.sub(r"\s*&\s*", " and ", seed))
        elif re.search(r"\band\b", seed, flags=re.IGNORECASE):
            _push_base(re.sub(r"\s+\band\b\s+", " & ", seed, flags=re.IGNORECASE))
            _push_base(re.sub(r"\s+\band\b\s+", "&", seed, flags=re.IGNORECASE))
        if "-" in seed:
            _push_base(re.sub(r"\s*-\s*", " - ", seed))
            _push_base(re.sub(r"\s*-\s*", "-", seed))

    for base in list(bases):
        toggled = _toggle_trailing_plural(base)
        if toggled:
            _push_base(toggled)

    out: list[str] = []

    def _add(candidate: str) -> None:
        if candidate and candidate not in out and len(out) < max_variants:
            out.append(candidate)

    for base in bases:
        _add(base)
        _add(base.upper())
        _add(base.lower())
        _add(base.title())
    for base in bases:
        clean = base.rstrip(".").strip()
        if clean:
            _add(f"{clean}.")
            _add(f"{clean.upper()}.")
            _add(f"{clean.title()}.")
    return out


def safe_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text if text else None


def sanitize_prompt_field(value: Any, max_length: int) -> str:
    """Normalize, strip control chars, and truncate for untrusted prompt data."""
    text = normalize_text(value)
    if not text:
        return ""
    text = _CONTROL_CHARS.sub("", text)
    if max_length > 0 and len(text) > max_length:
        return text[:max_length]
    return text


def sanitize_make_model(value: Any, max_length: int) -> str:
    """Sanitize LLM-proposed MakeModel text before returning to callers."""
    return sanitize_prompt_field(value, max_length)


def clean_description_for_embed(
    description: Any,
    *,
    max_length: int = 100,
) -> str:
    """Clean AssetDescription for Pinecone embed only (not for LLM prompts).

    Order: normalize → strip serial/long-digit tokens → collapse whitespace →
    truncate to ``max_length``. Keeps short measurement numbers (12V, 65AH, 30).
    """
    text = normalize_text(description)
    if not text:
        return ""
    text = _LONG_DIGIT_TOKEN.sub(" ", text)
    text = normalize_text(text)
    if max_length > 0 and len(text) > max_length:
        text = text[:max_length].rstrip()
    return text


def build_embed_query(
    asset_name: Any,
    description: Any = None,
    *,
    max_description_length: int = 800,
    max_embed_query_length: int = 1000,
) -> str:
    """Build the text embedded for Pinecone search.

    AssetName is primary and is preserved when applying the combined length cap.
    AssetDescription is optional enrichment (truncated, then appended).
    """
    name = normalize_text(asset_name)
    if not name:
        return ""

    desc = normalize_text(description)
    if not desc:
        if max_embed_query_length > 0 and len(name) > max_embed_query_length:
            return name[:max_embed_query_length]
        return name

    if max_description_length > 0 and len(desc) > max_description_length:
        desc = desc[:max_description_length]

    combined = f"{name}\n{desc}"
    if max_embed_query_length <= 0 or len(combined) <= max_embed_query_length:
        return combined

    # Keep name intact; fill remaining budget with description after a newline.
    if len(name) >= max_embed_query_length:
        return name[:max_embed_query_length]
    budget = max_embed_query_length - len(name) - 1
    if budget <= 0:
        return name
    return f"{name}\n{desc[:budget]}"
