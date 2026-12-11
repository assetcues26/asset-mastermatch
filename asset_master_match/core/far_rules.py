"""FAR tracking-config and split-vs-measure rules for wipe-path master generation.

Ported from ``far-invoice-extractor`` (``app/models/asset.py``,
``app/core/rules_engine.py``, and ``app/services/asset_service.py``) and adapted
for standalone master-record generation:

1. **Single-Best Tracking Doctrine**:
   - ``AuditIndicator`` is the indicator code ``YES``, ``NO``, or ``NOTDEFINED``.
   - ``TrackingMethod`` is the master name ``Indirect Tracking``, ``Direct Tracking``,
     or ``Active Tracking``.
   - ``AuditMethod`` is one audit-method code, never the display name. Each code
     belongs to exactly one tracking method, and a row carries at most one.
   - When ``AuditIndicator == "YES"``, both methods are set and the code belongs
     to that tracking method.
   - When ``AuditIndicator`` is ``NO`` or ``NOTDEFINED``, both methods are ``None``.
   - Any missing, cross-tier, or multi-method combination abstains to
     ``("NOTDEFINED", None, None)``.
   - Wipe-path assignment does not trust a model guess. ``resolve_asset_tracking``
     picks the pair from the asset text. ``END_MANAGEMENT`` is legal but is not
     assigned; a laptop or desktop keeps ``BARCODE``.

2. **Split-vs-Measure Doctrine**:
   - ``Split`` in ``{"Y", "N"}`` answers whether this asset/master type can be
     split into individual unit records (e.g. Laptops -> ``"Y"``, Sugar in KG -> ``"N"``),
     independent of whether the current request row has ``Count == 1``.
   - Measurable / continuous UOMs (``KG``, ``Litre``, ``Meter``, ``SQFT``, ``FT2``, ...)
     deterministically veto ``Split`` to ``"N"``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from asset_master_match.utils.helpers import normalize_text

# Wire values. Indicator and audit method are the stable codes. Tracking method
# has no code column, so the master name is sent as stored.
AUDIT_INDICATORS: tuple[str, ...] = (
    "YES",
    "NO",
    "NOTDEFINED",
)

TRACKING_INDIRECT = "Indirect Tracking"
TRACKING_DIRECT = "Direct Tracking"
TRACKING_ACTIVE = "Active Tracking"

TRACKING_METHODS: tuple[str, ...] = (
    TRACKING_INDIRECT,
    TRACKING_DIRECT,
    TRACKING_ACTIVE,
)

# One code per master row. Display names (QR, Self Certification, ...) are not sent.
AUDIT_METHODS: tuple[str, ...] = (
    "SELF_CERTIFICATION",
    "MANUAL",
    "BARCODE",
    "RFID",
    "BARCODE_RFID",
    "END_MANAGEMENT",
    "GPS",
    "RTLS",
)

# Each code belongs to exactly one tracking method. A YES row carries one of them.
AUDIT_METHOD_TRACKING: dict[str, str] = {
    "SELF_CERTIFICATION": TRACKING_INDIRECT,
    "MANUAL": TRACKING_DIRECT,
    "BARCODE": TRACKING_DIRECT,
    "RFID": TRACKING_DIRECT,
    "BARCODE_RFID": TRACKING_DIRECT,
    "END_MANAGEMENT": TRACKING_ACTIVE,
    "GPS": TRACKING_ACTIVE,
    "RTLS": TRACKING_ACTIVE,
}

AUDIT_METHODS_BY_TIER: dict[str, frozenset[str]] = {
    tracking: frozenset(
        code for code, owner in AUDIT_METHOD_TRACKING.items() if owner == tracking
    )
    for tracking in TRACKING_METHODS
}

_INDICATOR_ALIASES: dict[str, str] = {
    "yes": "YES",
    "y": "YES",
    "no": "NO",
    "n": "NO",
    "notdefined": "NOTDEFINED",
    "undefined": "NOTDEFINED",
}

_TRACKING_ALIASES: dict[str, str] = {
    "indirect tracking": TRACKING_INDIRECT,
    "direct tracking": TRACKING_DIRECT,
    "active tracking": TRACKING_ACTIVE,
    # Previous wire name for the barcode / RFID tier.
    "passive tracking": TRACKING_DIRECT,
}

# Compact (letters and digits only) so "QR+RFID" and "Self Certification" both resolve.
_AUDIT_ALIASES: dict[str, str] = {
    "selfcertification": "SELF_CERTIFICATION",
    "manual": "MANUAL",
    "manualaudit": "MANUAL",
    "barcode": "BARCODE",
    "barcodeaudit": "BARCODE",
    "qr": "BARCODE",
    "rfid": "RFID",
    "rfidaudit": "RFID",
    "barcoderfid": "BARCODE_RFID",
    "qrrfid": "BARCODE_RFID",
    "endmanagement": "END_MANAGEMENT",
    "endpointmanagement": "END_MANAGEMENT",
    "gps": "GPS",
    "rtls": "RTLS",
}

# Old "Manual Tracking" pairs that still name one current code.
_LEGACY_MANUAL_TRACKING_CODES: frozenset[str] = frozenset(
    {"SELF_CERTIFICATION", "MANUAL"}
)

# Discrete vs continuous UOM sets (ported from far-invoice-extractor asset_service.py).
# Matched case-insensitively after stripping non-alphanumerics ("Kg." -> "kg", "Sq. Ft" -> "sqft").
COUNTABLE_UOMS: frozenset[str] = frozenset(
    {
        # Each / piece
        "ea",
        "each",
        "nos",
        "no",
        "pc",
        "pcs",
        "pce",
        "piece",
        "pieces",
        "qty",
        "one",
        "st",
        "unit",
        "units",
        # Sets / packs
        "set",
        "sets",
        "box",
        "boxes",
        "bag",
        "bags",
        "pkt",
        "pack",
        "packs",
        "pair",
        "pairs",
        "dozen",
        "dz",
        "roll",
        "rolls",
    }
)

MEASURABLE_UOMS: frozenset[str] = frozenset(
    {
        # Mass
        "kg",
        "kgs",
        "kilogram",
        "kilograms",
        "kilo",
        "kilos",
        "g",
        "gm",
        "gms",
        "gram",
        "grams",
        "mg",
        "milligram",
        "milligrams",
        "t",
        "ton",
        "tons",
        "tonne",
        "tonnes",
        "mt",
        "lb",
        "lbs",
        "pound",
        "pounds",
        "oz",
        "ounce",
        "ounces",
        "qtl",
        "quintal",
        "quintals",
        # Volume (liquid / dry)
        "l",
        "lt",
        "ltr",
        "ltrs",
        "liter",
        "liters",
        "litre",
        "litres",
        "ml",
        "milliliter",
        "milliliters",
        "millilitre",
        "millilitres",
        "kl",
        "kiloliter",
        "kiloliters",
        "gal",
        "gallon",
        "gallons",
        "cc",
        # Length
        "m",
        "meter",
        "meters",
        "metre",
        "metres",
        "mtr",
        "mtrs",
        "cm",
        "centimeter",
        "centimeters",
        "centimetre",
        "centimetres",
        "mm",
        "millimeter",
        "millimeters",
        "millimetre",
        "millimetres",
        "km",
        "kilometer",
        "kilometers",
        "kilometre",
        "kilometres",
        "ft",
        "feet",
        "foot",
        "in",
        "inch",
        "inches",
        "yd",
        "yard",
        "yards",
        # Area
        "m2",
        "sqm",
        "sqmtr",
        "squaremeter",
        "squaremeters",
        "sqft",
        "squarefoot",
        "squarefeet",
        "sqfeet",
        "sqrft",
        "sqrfeet",
        "squareft",
        "ft2",
        "ftsq",
        "sqft2",
        "sft",
        "sf",
        "sqcm",
        "sqin",
        "sqinch",
        "acre",
        "acres",
        "hectare",
        "hectares",
        "ha",
        # Volume (3D)
        "m3",
        "cbm",
        "cubicmeter",
        "cubicmeters",
        "cft",
        "cubicfoot",
        "cubicfeet",
        # Time-based services
        "hr",
        "hrs",
        "hour",
        "hours",
        "min",
        "mins",
        "minute",
        "minutes",
        "sec",
        "secs",
        "second",
        "seconds",
        "day",
        "days",
        "wk",
        "week",
        "weeks",
        "mo",
        "month",
        "months",
        "yr",
        "yrs",
        "year",
        "years",
        # Energy / electrical
        "kwh",
        "kilowatthour",
        "kilowatthours",
        "mwh",
        "megawatthour",
        "megawatthours",
        "j",
        "joule",
        "joules",
        "kj",
        "kilojoule",
        "kilojoules",
        "btu",
    }
)


def _unwrap_scalar(value: Any) -> str | None:
    """Accept scalar string or legacy single-item list; treat blank/empty as None."""
    if isinstance(value, list):
        value = value[0] if value else None
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text or text.casefold() in {"null", "none"}:
        return None
    return text


def is_valid_tracking_config(
    indicator: str | None,
    tracking_method: str | None,
    audit_method: str | None,
) -> bool:
    """One indicator, and at most one audit-method code on its own tracking method."""
    if indicator not in AUDIT_INDICATORS:
        return False
    if indicator == "YES":
        if tracking_method is None or audit_method is None:
            return False
        return AUDIT_METHOD_TRACKING.get(audit_method) == tracking_method
    return tracking_method is None and audit_method is None


_BARCODE: tuple[str, str | None, str | None] = ("YES", TRACKING_DIRECT, "BARCODE")
_RFID: tuple[str, str | None, str | None] = ("YES", TRACKING_DIRECT, "RFID")
_BARCODE_RFID: tuple[str, str | None, str | None] = ("YES", TRACKING_DIRECT, "BARCODE_RFID")
_GPS: tuple[str, str | None, str | None] = ("YES", TRACKING_ACTIVE, "GPS")
_RTLS: tuple[str, str | None, str | None] = ("YES", TRACKING_ACTIVE, "RTLS")
_MANUAL: tuple[str, str | None, str | None] = ("YES", TRACKING_DIRECT, "MANUAL")
_SELF: tuple[str, str | None, str | None] = ("YES", TRACKING_INDIRECT, "SELF_CERTIFICATION")
_NO_AUDIT: tuple[str, str | None, str | None] = ("NO", None, None)
_NOT_DEFINED: tuple[str, str | None, str | None] = ("NOTDEFINED", None, None)

_TOO_MANY = object()

# First matching group wins. Short tokens use word boundaries so "car" does not hit "cartridge".
_SOFTWARE_TERMS: tuple[str, ...] = (
    "software",
    "saas",
    "subscription",
    "subscriptions",
    "licence",
    "license",
    "licences",
    "licenses",
    "microsoft 365",
    "office 365",
)
_VAGUE_TERMS: tuple[str, ...] = (
    "project salary",
    "salary",
    "salaries",
    "wage",
    "wages",
    "service fee",
    "professional fee",
    "consultancy fee",
    "consulting fee",
    "consultation fee",
)
_NOT_A_VEHICLE: tuple[str, ...] = (
    "car lift",
    "car washer",
    "car parking",
    "car shade",
    "car ramp",
    "bus bar",
    "busbar",
)
_VEHICLE_TERMS: tuple[str, ...] = (
    "land rover",
    "land cruiser",
    "yard forklift",
    "outdoor forklift",
    "car",
    "truck",
    "tractor",
    "excavator",
    "jeep",
    "motorcycle",
    "scooter",
    "minivan",
    "mini van",
    "van",
    "pickup",
    "suv",
    "ambulance",
    "vehicle",
    "vehicles",
    "lorry",
    "tempo",
    "dumper",
    "bulldozer",
    "passenger bus",
    "school bus",
    "mini bus",
    "minibus",
    "staff bus",
    "portable generator",
)
_INDOOR_MACHINE_TERMS: tuple[str, ...] = (
    "cnc",
    "forklift",
    "fork lift",
    "reach truck",
    "stacker",
    "agv",
    "industrial robot",
    "factory robot",
    "scissor lift",
    "pallet truck",
    "overhead crane",
    "eot crane",
)
_FUEL_PRODUCT_TERMS: tuple[str, ...] = ("furnace oil",)
_PLANT_TERMS: tuple[str, ...] = (
    "split ac",
    "cassette ac",
    "ducted ac",
    "ductable ac",
    "central ac",
    "central air",
    "vrv",
    "vrf",
    "hvac",
    "chiller",
    "air handling unit",
    "ahu",
    "elevator",
    "escalator",
    "passenger lift",
    "goods lift",
    "service lift",
    "lift",
    "diesel generator",
    "dg set",
    "generator set",
    "transformer",
    "furnace",
    "boiler",
    "cooling tower",
)
_LAND_TERMS: tuple[str, ...] = (
    "land",
    "plot",
    "building",
    "buildings",
    "civil structure",
    "civil work",
    "civil works",
    "building work",
    "building works",
    "leasehold",
)
_CONSUMABLE_TERMS: tuple[str, ...] = (
    "sugar",
    "cement",
    "sand",
    "rice",
    "flour",
    "stationery",
    "fastener",
    "screw",
    "screws",
    "bolt",
    "bolts",
    "nut",
    "nuts",
    "aggregate",
    "bitumen",
    "petrol",
    "diesel",
    "hsd",
    "solvent",
    "lubricant",
)
_RACK_IT_TERMS: tuple[str, ...] = (
    "rack server",
    "blade server",
    "storage array",
    "disk array",
    "core switch",
    "san switch",
)


def _tracking_text(*parts: Any) -> str:
    raw = " ".join(normalize_text(part) for part in parts if normalize_text(part))
    raw = raw.casefold().replace("&", " and ")
    raw = re.sub(r"[^a-z0-9]+", " ", raw)
    raw = re.sub(r"\ba c\b", "ac", raw)
    return re.sub(r"\s+", " ", raw).strip()


def _has_term(text: str, term: str) -> bool:
    return re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", text) is not None


def _has_any(text: str, terms: tuple[str, ...]) -> bool:
    return any(_has_term(text, term) for term in terms)


def _compact_token(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.casefold())


def _indicator_code(value: str) -> str | None:
    token = value.casefold().strip()
    return _INDICATOR_ALIASES.get(token) or _INDICATOR_ALIASES.get(_compact_token(token))


def _audit_code(value: str) -> str | None:
    return _AUDIT_ALIASES.get(_compact_token(value))


def _unwrap_one(value: Any) -> Any:
    """One text value, None, or ``_TOO_MANY`` when more than one method was sent."""
    if isinstance(value, list):
        kept = [text for item in value if (text := _unwrap_scalar(item)) is not None]
        if len(kept) > 1:
            return _TOO_MANY
        return kept[0] if kept else None
    return _unwrap_scalar(value)


def _tracking_matches(supplied: str, official: str, audit_code: str) -> bool:
    folded = supplied.casefold().strip()
    if folded in _TRACKING_ALIASES:
        return _TRACKING_ALIASES[folded] == official
    if folded == "manual tracking":
        return audit_code in _LEGACY_MANUAL_TRACKING_CODES
    return False


def infer_tracking_config(
    *,
    asset_name: Any = "",
    asset_description: Any = "",
    asset_class: Any = "",
    category: Any = "",
    uom: Any = None,
) -> tuple[str, str | None, str | None]:
    """Assign ``(AuditIndicator, TrackingMethod, AuditMethod)`` from the asset text.

    First matching group wins. A taggable physical asset that matches nothing more
    specific gets ``BARCODE``. ``END_MANAGEMENT`` is never returned. Land and
    buildings are certified, because title-deed verification is not a method.
    A rack server, blade, storage array, SAN switch, or core switch gets
    ``BARCODE_RFID``. A tower server or an office network switch stays ``BARCODE``.
    """
    # Name, class, and category decide software vs fees. Description is included
    # below so "DG set" or "split AC" still matches when it is not the title.
    identity = _tracking_text(asset_name, asset_class, category)
    text = _tracking_text(asset_name, asset_description, asset_class, category)
    if not text and not is_measurable_uom(uom):
        return _NOT_DEFINED
    if _has_any(identity, _SOFTWARE_TERMS):
        return _SELF
    if _has_any(identity, _VAGUE_TERMS):
        return _NOT_DEFINED
    if is_measurable_uom(uom):
        return _NO_AUDIT
    if _has_any(text, _VEHICLE_TERMS) and not _has_any(text, _NOT_A_VEHICLE):
        return _GPS
    if _has_any(text, _INDOOR_MACHINE_TERMS):
        return _RTLS
    if _has_any(text, _FUEL_PRODUCT_TERMS):
        return _NO_AUDIT
    if _has_any(text, _PLANT_TERMS):
        return _MANUAL
    if _has_any(text, _LAND_TERMS):
        return _SELF
    if _has_any(text, _CONSUMABLE_TERMS):
        return _NO_AUDIT
    if _has_any(text, _RACK_IT_TERMS):
        return _BARCODE_RFID
    if text:
        return _BARCODE
    return _NOT_DEFINED


def resolve_asset_tracking(
    raw: Mapping[str, Any] | None,
    *,
    asset_name: Any = "",
    asset_description: Any = "",
    asset_class: Any = "",
    category: Any = "",
    uom: Any = None,
) -> tuple[str, str | None, str | None]:
    """Prefer the asset-text rules over the model pair.

    ``raw`` is ignored when the asset text or UOM decides the triple. An empty
    asset falls back to ``resolve_tracking_config``.
    """
    text = _tracking_text(asset_name, asset_description, asset_class, category)
    if text or is_measurable_uom(uom):
        return infer_tracking_config(
            asset_name=asset_name,
            asset_description=asset_description,
            asset_class=asset_class,
            category=category,
            uom=uom,
        )
    return resolve_tracking_config(raw)


def resolve_tracking_config(
    raw: Mapping[str, Any] | None,
) -> tuple[str, str | None, str | None]:
    """Resolve and validate ``(AuditIndicator, TrackingMethod, AuditMethod)``.

    Display names are rewritten to codes. More than one audit method, or a code
    on the wrong tracking method, abstains to ``("NOTDEFINED", None, None)``.
    """
    if not isinstance(raw, Mapping):
        return _NOT_DEFINED

    ind_raw = _unwrap_one(
        raw.get("audit_indicator")
        if "audit_indicator" in raw
        else raw.get("AuditIndicator", raw.get("indicator"))
    )
    tm_raw = _unwrap_one(
        raw.get("tracking_method")
        if "tracking_method" in raw
        else raw.get("TrackingMethod", raw.get("tracking_methods"))
    )
    am_raw = _unwrap_one(
        raw.get("audit_method")
        if "audit_method" in raw
        else raw.get("AuditMethod", raw.get("audit_methods"))
    )
    if _TOO_MANY in (ind_raw, tm_raw, am_raw) or ind_raw is None:
        return _NOT_DEFINED

    indicator = _indicator_code(ind_raw)
    if indicator is None:
        return _NOT_DEFINED
    if indicator != "YES":
        if tm_raw is not None or am_raw is not None:
            return _NOT_DEFINED
        return (indicator, None, None)
    if tm_raw is None or am_raw is None:
        return _NOT_DEFINED

    audit_method = _audit_code(am_raw)
    if audit_method is None:
        return _NOT_DEFINED
    tracking_method = AUDIT_METHOD_TRACKING[audit_method]
    if not _tracking_matches(tm_raw, tracking_method, audit_method):
        return _NOT_DEFINED
    if not is_valid_tracking_config(indicator, tracking_method, audit_method):
        return _NOT_DEFINED
    return (indicator, tracking_method, audit_method)


def canonical_uom(uom_raw: Any) -> str | None:
    """Normalise a UOM string to a lowercase alphanumeric token, or ``None``."""
    if uom_raw is None or isinstance(uom_raw, bool):
        return None
    cleaned = "".join(ch for ch in str(uom_raw).lower() if ch.isalnum())
    return cleaned or None


def is_measurable_uom(uom_raw: Any) -> bool:
    """True when the UOM is a known continuous measure (KG, FT2, HOUR, ...)."""
    token = canonical_uom(uom_raw)
    return token is not None and token in MEASURABLE_UOMS


def is_countable_uom(uom_raw: Any) -> bool:
    """True when the UOM is a known discrete unit (NOS, PCS, EA, ...)."""
    token = canonical_uom(uom_raw)
    return token is not None and token in COUNTABLE_UOMS


def extract_uom_from_asset(asset: Mapping[str, Any] | None) -> str | None:
    """Extract caller-supplied UOM (case-insensitive key match) when present."""
    if not isinstance(asset, Mapping):
        return None
    for key, value in asset.items():
        if str(key).strip().casefold() == "uom":
            text = _unwrap_scalar(value)
            if text is not None:
                return text
    return None


def resolve_split_flag(raw_split: Any, *, uom: Any = None) -> str:
    """Resolve ``Split`` to ``"Y"`` or ``"N"``.

    Doctrine: **AI decides, rules validate.**
    1. Measurable / continuous UOM (``KG``, ``Litre``, ``Meter``, ``FT2``, ...)
       always vetoes to ``"N"``.
    2. Otherwise use the LLM's semantic ``split`` verdict (``Y``/``N``).
    3. When the LLM abstained or failed, fall back to the UOM heuristic
       (missing or countable UOM -> ``"Y"``; unknown non-empty UOM -> ``"N"``).
    """
    if is_measurable_uom(uom):
        return "N"

    if isinstance(raw_split, bool):
        return "Y" if raw_split else "N"

    scalar = _unwrap_scalar(raw_split)
    if scalar is not None:
        lowered = scalar.casefold()
        if lowered in {"y", "yes", "true", "1"}:
            return "Y"
        if lowered in {"n", "no", "false", "0"}:
            return "N"

    token = canonical_uom(uom)
    if token is None or token in COUNTABLE_UOMS:
        return "Y"
    return "N"
