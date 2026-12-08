"""FAR tracking-config and split-vs-measure rules for wipe-path master generation.

Ported from ``far-invoice-extractor`` (``app/models/asset.py``,
``app/core/rules_engine.py``, and ``app/services/asset_service.py``) and adapted
for standalone master-record generation:

1. **Single-Best Tracking Doctrine**:
   - ``AuditIndicator`` in ``{"Yes", "No", "Not defined"}``.
   - When ``AuditIndicator == "Yes"``, both ``TrackingMethod`` and ``AuditMethod``
     must be non-null and belong to the same tier (strict 1:1 tier pairing).
   - When ``AuditIndicator`` is ``"No"`` or ``"Not defined"``, both methods must be
     ``None``.
   - Any missing or invalid combination abstains to
     ``("Not defined", None, None)`` rather than inventing a generic default.
   - Wipe-path assignment does not trust that model guess. ``resolve_asset_tracking``
     picks the pair from the asset text in a fixed order (software, vehicle, installed
     plant, taggable default, and so on). End Point Management is a legal pair but is
     not assigned; a laptop or desktop keeps Barcode Audit.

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

# Canonical wire strings (exact match with far-invoice-extractor enums)
AUDIT_INDICATORS: tuple[str, ...] = (
    "Yes",
    "No",
    "Not defined",
)

TRACKING_METHODS: tuple[str, ...] = (
    "Manual Tracking",
    "Passive Tracking",
    "Active Tracking",
)

AUDIT_METHODS: tuple[str, ...] = (
    "Manual Audit",
    "Title Deed Verification",
    "Self Certification",
    "Barcode Audit",
    "RFID Audit",
    "GPS",
    "RTLS",
    "End Point Management",
)

# Strict 1:1 tier pairing — every AuditMethod belongs to exactly one TrackingMethod.
AUDIT_METHODS_BY_TIER: dict[str, frozenset[str]] = {
    "Manual Tracking": frozenset(
        {
            "Manual Audit",
            "Title Deed Verification",
            "Self Certification",
        }
    ),
    "Passive Tracking": frozenset(
        {
            "Barcode Audit",
            "RFID Audit",
        }
    ),
    "Active Tracking": frozenset(
        {
            "GPS",
            "RTLS",
            "End Point Management",
        }
    ),
}

_INDICATOR_BY_LOWER: dict[str, str] = {v.casefold(): v for v in AUDIT_INDICATORS}
_TRACKING_BY_LOWER: dict[str, str] = {v.casefold(): v for v in TRACKING_METHODS}
_AUDIT_BY_LOWER: dict[str, str] = {v.casefold(): v for v in AUDIT_METHODS}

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
    """Validate (AuditIndicator, TrackingMethod, AuditMethod) under Single-Best Doctrine."""
    if indicator not in AUDIT_INDICATORS:
        return False
    if indicator == "Yes":
        if tracking_method is None or audit_method is None:
            return False
        allowed = AUDIT_METHODS_BY_TIER.get(tracking_method, frozenset())
        return audit_method in allowed
    return tracking_method is None and audit_method is None


_BARCODE: tuple[str, str | None, str | None] = ("Yes", "Passive Tracking", "Barcode Audit")
_RFID: tuple[str, str | None, str | None] = ("Yes", "Passive Tracking", "RFID Audit")
_GPS: tuple[str, str | None, str | None] = ("Yes", "Active Tracking", "GPS")
_RTLS: tuple[str, str | None, str | None] = ("Yes", "Active Tracking", "RTLS")
_MANUAL: tuple[str, str | None, str | None] = ("Yes", "Manual Tracking", "Manual Audit")
_TITLE: tuple[str, str | None, str | None] = ("Yes", "Manual Tracking", "Title Deed Verification")
_SELF: tuple[str, str | None, str | None] = ("Yes", "Manual Tracking", "Self Certification")
_NO_AUDIT: tuple[str, str | None, str | None] = ("No", None, None)
_NOT_DEFINED: tuple[str, str | None, str | None] = ("Not defined", None, None)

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
    "network switch",
    "san switch",
    "ethernet switch",
    "server",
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
    specific gets Barcode Audit. End Point Management is never returned.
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
        return _TITLE
    if _has_any(text, _CONSUMABLE_TERMS):
        return _NO_AUDIT
    if _has_any(text, _RACK_IT_TERMS):
        return _RFID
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

    Any missing, unrecognised, or cross-tier-mismatched proposal abstains to
    ``("Not defined", None, None)``.
    """
    if not isinstance(raw, Mapping):
        return ("Not defined", None, None)

    ind_raw = _unwrap_scalar(
        raw.get("audit_indicator")
        if "audit_indicator" in raw
        else raw.get("AuditIndicator", raw.get("indicator"))
    )
    tm_raw = _unwrap_scalar(
        raw.get("tracking_method")
        if "tracking_method" in raw
        else raw.get("TrackingMethod", raw.get("tracking_methods"))
    )
    am_raw = _unwrap_scalar(
        raw.get("audit_method")
        if "audit_method" in raw
        else raw.get("AuditMethod", raw.get("audit_methods"))
    )

    if ind_raw is None:
        return ("Not defined", None, None)
    indicator = _INDICATOR_BY_LOWER.get(ind_raw.casefold())
    if indicator is None:
        return ("Not defined", None, None)

    tracking_method: str | None = None
    if tm_raw is not None:
        tracking_method = _TRACKING_BY_LOWER.get(tm_raw.casefold())
        if tracking_method is None:
            return ("Not defined", None, None)

    audit_method: str | None = None
    if am_raw is not None:
        audit_method = _AUDIT_BY_LOWER.get(am_raw.casefold())
        if audit_method is None:
            return ("Not defined", None, None)

    if not is_valid_tracking_config(indicator, tracking_method, audit_method):
        return ("Not defined", None, None)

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
